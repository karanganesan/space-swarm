"""Offline market intelligence and human-gated quotes for Space Race.

Run `python -m groundseg.strategy.market_maker --help` for the read-only preview.
Only dispatch_market_maker() submits to an existing Dispatcher. A market order
reserves capital or inventory and a delivery proposal escrows its payment.

The book clears at one price per node and tick. Spread estimates require fills
in different auctions. Freight estimates require separate acquisition, transfer,
and resale decisions. Neither a catalog mid nor a service listing is a firm bid.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping

from .. import actions as A
from ..config import ROOT
from ..daemon.control import (
    EARTH_SPOT_INPUTS,
    MANUFACTURING_COMMODITIES,
    PROPELLANT_COMMODITIES,
    Dispatcher,
    load_catalog,
)
from ..db import GroundDB
from .markets import (
    DEFAULT_ORDER_TTL_TICKS,
    DEFAULT_SPREAD,
    MAX_ORDER_TONNES,
    MAX_RESTING_ORDERS,
    P2P_CLEARING_FEE_BPS,
    spot_buy_cost,
    spot_sell_revenue,
)

# spacerace-docs/actions.md §§1, 4.3, 4.6-7 and physics.md §6
FREIGHT_USD_PER_T_KM = 0.08
MIN_TRANSIT_TICKS = 2
MAX_PROPOSALS = 16
DB = GroundDB | sqlite3.Connection | None
Pair = tuple[str, str]


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return default


def _lot(value: float) -> float:
    # Match the four-decimal action builders without rounding up past book depth.
    return float(Decimal(str(value)).quantize(Decimal(".0001"), rounding=ROUND_DOWN))


def _identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _rows(data: Any, *keys: str) -> list[dict]:
    if isinstance(data, dict):
        data = next((data[k] for k in keys if k in data), data if not keys else [])
    if isinstance(data, dict):
        return [{"id": key, **row} for key, row in data.items() if isinstance(row, dict)]
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _owner(row: dict) -> str | None:
    return _identifier(row.get("company_id") or row.get("owner_company_id") or row.get("provider_id"))


def _order_id(row: dict) -> str | None:
    return _identifier(row.get("id") or row.get("order_id"))


def _contract_id(row: dict) -> str | None:
    return _identifier(row.get("id") or row.get("contract_id"))


def _remaining(row: dict) -> float:
    return _number(row.get("remaining_qty", row.get("remaining_quantity", row.get("quantity"))))


def _active(row: dict, tick: int) -> bool:
    return (row.get("status", "open") not in ("filled", "cancelled", "canceled", "expired", "closed")
            and _number(row.get("expires_tick"), math.inf) > tick)


@dataclass
class _Snapshot:
    tick: int = 0
    epoch: int | None = None
    identity_conflict: bool = False
    orders_known: bool = False
    redacted: set[str] = field(default_factory=set)
    company_id: str | None = None
    home: str | None = None
    cash: float = 0.0
    cash_tick: int | None = None
    inventory: dict = field(default_factory=dict)
    state_tick: int | None = None
    own: list[dict] = field(default_factory=list)
    proposals: list[dict] = field(default_factory=list)
    proposals_tick: int | None = None
    markets: dict = field(default_factory=dict)
    ticks: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def node(self, node_id: str | None) -> str | None:
        return self.home if node_id == "earth" and self.home else node_id


def _read(db: DB) -> _Snapshot:
    """Accept either the daemon DB or an ordinary read-only SQLite connection."""
    s = _Snapshot()
    if db is None:
        s.warnings.append("No local database. Showing catalog references only.")
        return s
    conn = db.conn if isinstance(db, GroundDB) else db
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    since = 0.0
    if "epochs" in tables:
        reset = conn.execute("SELECT at_wall FROM epochs WHERE prev_epoch IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if reset:
            since = reset[0]
    if "market_snapshots" in tables:
        for kind in ("orderbook", "p2p_listings", "p2p_contracts", "rfps"):
            clause = " AND at_wall>=?" if since else ""
            row = conn.execute("SELECT tick, data FROM market_snapshots WHERE kind=?" + clause +
                               " ORDER BY tick DESC LIMIT 1", (kind, since) if since else (kind,)).fetchone()
            if row:
                try:
                    data = json.loads(row[1])
                except (TypeError, ValueError):
                    s.warnings.append(f"Unreadable {kind} snapshot at tick {row[0]}.")
                    continue
                s.markets[kind] = data
                s.ticks[kind] = int(_number(data.get("tick"), row[0]) if isinstance(data, dict) else row[0])
                s.tick = max(s.tick, row[0], s.ticks[kind])
    if "meta" in tables:
        meta = {k: json.loads(v) for k, v in conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('company_id', 'home_spaceport_id', 'last_hello','stream_epoch')"
        )}
        s.company_id, s.home = _identifier(meta.get("company_id")), _identifier(meta.get("home_spaceport_id"))
        s.epoch = meta.get("stream_epoch")
        hello = meta.get("last_hello") or {}
        if hello.get("stream_epoch") in (None, s.epoch):
            s.tick = max(s.tick, int(_number(hello.get("current_tick"))))
    if "state_snapshots" in tables:
        row = conn.execute("SELECT tick, data FROM state_snapshots WHERE at_wall>=? ORDER BY id DESC LIMIT 1",
                           (since,)).fetchone()
        if row:
            snap = json.loads(row[1])
            state = {**(snap.get("company") or {}), **snap}
            s.state_tick = int(row[0])
            s.tick = max(s.tick, s.state_tick)
            s.identity_conflict = bool(s.company_id and state.get("company_id") not in (None, s.company_id))
            s.company_id = _identifier(state.get("company_id")) or s.company_id
            s.home = _identifier(state.get("home_spaceport_id")) or s.home
            s.cash = _number(state.get("cash", state.get("cash_usd")))
            s.cash_tick = s.state_tick
            s.inventory = state.get("inventories") or {}
            s.redacted = set(state.get("redacted_inventory_nodes") or [])
            s.orders_known = isinstance(state.get("resting_orders"), (list, dict))
            s.own = _rows(state.get("resting_orders"))
            s.proposals = _rows(state.get("p2p_contracts"))
            if isinstance(state.get("p2p_contracts"), (list, dict)):
                s.proposals_tick = s.state_tick
    if "telemetry_pulses" in tables:
        row = conn.execute("SELECT tick, cash, home_spaceport_id FROM telemetry_pulses "
                           "WHERE (? IS NULL OR stream_epoch=?) ORDER BY tick DESC, seq DESC LIMIT 1",
                           (s.epoch, s.epoch)).fetchone()
        if row and row[0] >= (s.state_tick or 0):
            s.tick = max(s.tick, row[0])
            if row[1] is not None:
                s.cash, s.cash_tick = _number(row[1]), row[0]
            s.home = _identifier(row[2]) or s.home
    if s.ticks.get("p2p_contracts", -1) >= (s.state_tick or 0):
        contracts = s.markets["p2p_contracts"]
        if isinstance(contracts, dict):
            contracts = contracts.get("contracts", contracts.get("p2p_contracts", contracts))
        s.proposals = _rows(contracts)
        if isinstance(contracts, (list, dict)):
            s.proposals_tick = s.ticks["p2p_contracts"]
    elif "p2p_contracts" in tables:
        known = {_contract_id(p): p for p in s.proposals if _contract_id(p)}
        for (data,) in conn.execute("SELECT data FROM p2p_contracts WHERE updated_tick >= ?", (s.state_tick or 0,)):
            contract = json.loads(data)
            known[_contract_id(contract)] = contract
        s.proposals = list(known.values()) + [p for p in s.proposals if not _contract_id(p)]
    s.proposals = [p for p in s.proposals if _active(p, s.tick)
                   and p.get("status", "open") in ("pending", "proposed", "open", "awaiting_acceptance")]
    own_ids = {_order_id(o) for o in s.own if _order_id(o)}
    for order in _rows(s.markets.get("orderbook"), "orders", "resting_orders", "book"):
        oid = _order_id(order)
        if s.company_id and _owner(order) == s.company_id and oid not in own_ids:
            s.own.append(order)
            if oid:
                own_ids.add(oid)
    s.own = [o for o in s.own if _active(o, s.tick)
             and (not _owner(o) or _owner(o) == s.company_id)
             and (_remaining(o) > 0 or not {"quantity", "remaining_qty", "remaining_quantity"} & o.keys())]
    return s


def _catalog_prices(catalog: dict, ports: dict) -> dict[Pair, float]:
    prices = {(node, com): float(mid)
              for node, table in (catalog.get("spot_prices_by_hub") or {}).items()
              for com, mid in table.items() if _number(mid) > 0}
    base = catalog.get("spot_prices_earth") or (catalog.get("spot_prices_by_hub") or {}).get("earth", {})
    for com, mid in base.items():
        if _number(mid) <= 0:
            continue
        prices.setdefault(("earth", com), mid)
        for node, port in ports.items():
            # Per-port catalog mids already include the regional multiplier.
            mult = 1.0
            if com in PROPELLANT_COMMODITIES:
                mult = _number(port.get("propellant_cost_mult"), 1.0)
            elif com in MANUFACTURING_COMMODITIES:
                mult = _number(port.get("manufacturing_cost_mult"), 1.0)
            if mult > 0:
                prices.setdefault((node, com), mid * mult)
    return prices


def _books(s: _Snapshot, *, bid_delay: int = 0) -> dict[Pair, dict]:
    books: dict[Pair, dict] = defaultdict(dict)
    own_ids = {_order_id(o) for o in s.own if _order_id(o)}
    for o in _rows(s.markets.get("orderbook"), "orders", "resting_orders", "book"):
        side = {"buy": "bid", "bid": "bid", "sell": "ask", "ask": "ask"}.get(str(o.get("side")).lower())
        if (s.company_id and _owner(o) == s.company_id) or _order_id(o) in own_ids:
            continue
        if not _active(o, s.tick + (bid_delay if side == "bid" else 0)):
            continue
        price = _number(o.get("limit_price", o.get("price")))
        qty = _remaining(o)
        if not (_identifier(o.get("node_id")) and _identifier(o.get("commodity")) and side and price > 0 and qty > 0):
            continue
        b = books[s.node(o["node_id"]), o["commodity"]]
        if side not in b or (price > b[side] if side == "bid" else price < b[side]):
            b[side] = price
            b[side + "_depth_t"] = 0.0
        if price == b[side]:
            b[side + "_depth_t"] += qty
    return books


def _distance_km(a: dict, b: dict, radius_km: float) -> float | None:
    coords = [_number(p.get(k), math.nan) for p in (a, b) for k in ("lat_deg", "lon_deg")]
    if not all(abs(v) <= limit for v, limit in zip(coords, (90, 180, 90, 180))):
        return None
    lat1, lon1, lat2, lon2 = map(math.radians, coords)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * radius_km * math.asin(math.sqrt(min(1.0, max(0.0, h))))


def _rail(ports: dict, prices: dict, books: dict, radius: float, spread: float, fee: float,
          lot: float, minimum: float) -> tuple[list[dict], list[dict], int]:
    """Compare every directed Earth port pair. Each route is an alternative."""
    inputs, outputs = defaultdict(dict), defaultdict(dict)
    for node, com in sorted(set(prices) | set(books)):
        if node not in ports:
            continue
        mid = prices.get((node, com))
        book = books.get((node, com), {})
        buys, sells = [], []
        if mid and com in EARTH_SPOT_INPUTS:
            buys.append(("spot", spot_buy_cost(mid, lot, com, spread=spread), lot))
            sells.append(("scrap", spot_sell_revenue(mid, 1.0), lot))
        if "ask" in book:
            buys.append(("ask", book["ask"] * (1 + fee) * lot, book["ask_depth_t"]))
        if "bid" in book:
            sells.append(("bid", book["bid"] * (1 - fee), book["bid_depth_t"]))
        if buys:
            inputs[node][com] = buys
        if sells:
            outputs[node][com] = sells
    routes, savings = [], {}
    evaluated = 0
    for source, supply in inputs.items():
        for dest, demand in outputs.items():
            if source == dest:
                continue
            km = _distance_km(ports[source], ports[dest], radius)
            if km is None:
                continue
            for com in supply.keys() & demand.keys():
                evaluated += 1
                best = None
                for buy, cost, available in supply[com]:
                    for sell, unit, depth in demand[com]:
                        qty = min(lot, available, depth)
                        freight = qty * km * FREIGHT_USD_PER_T_KM
                        paid = cost * qty / lot
                        if qty < lot and buy == "spot":
                            paid = spot_buy_cost(prices[source, com], qty, com, spread=spread)
                        net = round(unit * qty - paid - freight, 4)
                        if net <= 0 or net < minimum or (best and net <= best["net_profit_usd"]):
                            continue
                        best = dict(node_id=dest, from_spaceport=source, to_spaceport=dest, commodity=com,
                                    distance_km=round(km, 4), quantity_t=qty, freight_usd=round(freight, 4),
                                    buy_source=buy, sell_source=sell, cost_usd=round(paid, 4),
                                    revenue_usd=round(unit * qty, 4), net_profit_usd=net)
                if best:
                    routes.append(best)
                # A lower landed cost is useful even when buying to resell loses money.
                if com in EARTH_SPOT_INPUTS and (source, com) in prices and (dest, com) in prices:
                    local = inputs[dest][com][0][1]
                    shipping = lot * km * FREIGHT_USD_PER_T_KM
                    landed = supply[com][0][1] + shipping
                    saving = round(local - landed, 4)
                    if saving > savings.get((dest, com), {}).get("savings_usd", 0) and saving >= minimum:
                        savings[dest, com] = dict(node_id=dest, from_spaceport=source, to_spaceport=dest,
                                                  distance_km=round(km, 4), freight_usd=round(shipping, 4),
                                                  commodity=com, quantity_t=lot, landed_usd=round(landed, 4),
                                                  local_usd=round(local, 4), savings_usd=saving)
    routes.sort(key=lambda r: (-r["net_profit_usd"], r["from_spaceport"], r["to_spaceport"], r["commodity"]))
    return routes, sorted(savings.values(), key=lambda r: (-r["savings_usd"], r["node_id"], r["commodity"])), evaluated


def _scan(s: _Snapshot, catalog: dict, quantity_t: float, min_profit_usd: float,
          listing_commodities: Mapping[str, str]) -> dict:
    if _number(quantity_t) < 0.0001 or _number(min_profit_usd, -1) < 0:
        raise ValueError("quantity_t must be finite and >= 0.0001 and min_profit_usd finite and >= 0")
    lot = _lot(min(MAX_ORDER_TONNES, quantity_t))
    if quantity_t > MAX_ORDER_TONNES:
        s.warnings.append("Preview clipped to one 500 t lot per opportunity.")
    ports = {p["id"]: p for p in catalog.get("earth_spaceports", [])}
    earth = next((n for n in catalog.get("nodes", []) if n.get("id") == "earth"), {})
    radius = _number(earth.get("radius_km"), 6371.0)
    spread = _number((catalog.get("economy") or {}).get("market", {}).get("bid_ask_spread"), DEFAULT_SPREAD)
    raw = s.markets.get("orderbook") or {}
    bps = raw.get("clearing_fee_bps", P2P_CLEARING_FEE_BPS) if isinstance(raw, dict) else P2P_CLEARING_FEE_BPS
    if not 0 <= _number(bps, -1) < 10000 or spread < 0 or radius <= 0:
        raise ValueError("Invalid market fee, spread or Earth radius")
    fee = bps / 10000
    prices, books = _catalog_prices(catalog, ports), _books(s)
    hubs = set(ports) | set(catalog.get("spot_prices_by_hub") or {})
    hubs.update(n["id"] for n in catalog.get("nodes", []) if n.get("is_market_hub"))
    pair_set = set(prices) | set(books)
    for order in s.own:
        if _identifier(order.get("node_id")) and _identifier(order.get("commodity")):
            pair_set.add((s.node(order["node_id"]), order["commodity"]))
    # A trade can reveal an otherwise empty hub, but it cannot supply a live bid.
    trades = {}
    if isinstance(raw, dict):
        for trade in _rows(raw, "recent_trades", "trades"):
            node, com = _identifier(trade.get("node_id")), _identifier(trade.get("commodity"))
            price, tick = _number(trade.get("price")), _number(trade.get("tick"), -1)
            if not node or not com or price <= 0 or not 0 <= tick <= s.tick:
                continue
            pair = s.node(node), com
            pair_set.add(pair)
            if pair not in trades or tick >= trades[pair][0]:
                trades[pair] = (tick, price)
    spreads, contracts, unassigned = [], [], []
    depots: dict[Pair, dict] = defaultdict(dict)
    for (node, com), book in sorted(books.items()):
        if "bid" not in book or "ask" not in book:
            continue
        qty = _lot(min(lot, book["bid_depth_t"], book["ask_depth_t"]))
        net = round(qty * (book["ask"] * (1 - fee) - book["bid"] * (1 + fee)), 4)
        if net > 0 and net >= min_profit_usd:
            spreads.append(dict(node_id=node, commodity=com, best_bid=book["bid"], best_ask=book["ask"],
                                quantity_t=qty, net_profit_usd=net))
    for u in _rows(s.markets.get("rfps"), "public_utilities"):
        tariff = u.get("tariff") or {}
        if not _identifier(u.get("node_id")) or not isinstance(tariff, dict) or tariff.get("public_access") is not True:
            continue
        if s.company_id and _owner(u) == s.company_id:
            continue
        for com, price in (tariff.get("depot_price_per_t") or {}).items():
            if _number(price, -1) >= 0:
                d = depots[s.node(u["node_id"]), com]
                if price < d.get("tariff_usd_per_t", math.inf):
                    d.update(tariff_usd_per_t=price, assembly_id=u.get("assembly_id"))
    listings = _rows(s.markets.get("p2p_listings"), "listings", "service_listings")
    for listing in listings:
        if not _identifier(listing.get("node_id")) or not _active(listing, s.tick):
            continue
        node = s.node(listing["node_id"])
        hubs.add(node)
        kind = listing.get("service_kind")
        if kind not in ("commodity_supply", "depot_fuel") or (s.company_id and _owner(listing) == s.company_id):
            continue
        lid = _identifier(listing.get("id") or listing.get("listing_id"))
        price, cap = _number(listing.get("unit_price"), -1), _number(listing.get("capacity"))
        if price < 0 or cap <= 0:
            continue
        terms = listing.get("terms")
        typed = terms.get("commodity") if isinstance(terms, dict) else None
        com = _identifier(listing.get("commodity") or typed or listing_commodities.get(lid))
        if not com:
            unassigned.append(dict(node_id=node, listing_id=lid, service_kind=kind, unit_price=price, capacity=cap))
            continue
        pair_set.add((node, com))
        if kind == "depot_fuel":
            d = depots[node, com]
            d["listing_usd_per_t"] = min(price, d.get("listing_usd_per_t", math.inf))
            continue
        b = books.get((node, com), {})
        if "bid" in b and _owner(listing):
            qty = _lot(min(lot, cap, b["bid_depth_t"]))
            payment = round(qty * price, 2)
            net = round(qty * b["bid"] * (1 - fee) - payment, 4)
            if net > 0 and net >= min_profit_usd and (price == 0 or payment > 0):
                contracts.append(dict(node_id=node, commodity=com, counterparty_id=_owner(listing), listing_id=lid,
                                      quantity_t=qty, payment=payment, best_bid=b["bid"], net_profit_usd=net))
    pair_set.update(depots)
    hubs.update(n for n, c in pair_set)
    depot_prices = []
    for node, com in sorted(pair_set):
        if node in ports or node == "earth" or com not in PROPELLANT_COMMODITIES:
            continue
        d = depots.get((node, com), {})
        b = books.get((node, com), {})
        refs = {**d, "ask": b.get("ask")}
        quotes = [(refs[k], k) for k in ("tariff_usd_per_t", "listing_usd_per_t", "ask") if refs.get(k) is not None]
        mid = prices.get((node, com))
        last_tick, last_price = trades.get((node, com), (None, None))
        if quotes:
            reference, basis = min(quotes)
        elif last_price is not None:
            reference, basis = last_price, "last_trade"
        elif mid is not None:
            reference, basis = mid, "catalog_mid"
        else:
            reference, basis = b.get("bid"), "bid" if "bid" in b else None
        depot_prices.append(dict(node_id=node, commodity=com, catalog_mid_usd_per_t=mid, best_bid=b.get("bid"),
                                 last_trade_tick=last_tick, last_trade_usd_per_t=last_price,
                                 best_ask=b.get("ask"), reference_usd_per_t=reference, basis=basis, **d))
    rail_books = _books(s, bid_delay=MIN_TRANSIT_TICKS)
    routes, savings, evaluated = _rail(ports, prices, rail_books, radius, spread, fee, lot, min_profit_usd)
    if s.ticks.get("orderbook") != s.tick:
        s.warnings.append("Missing or stale orderbook. No new quotes or contracts can be submitted.")
    if s.ticks.get("p2p_listings") != s.tick:
        s.warnings.append("Missing or stale listings. No new delivery proposals can be submitted.")
    if unassigned:
        s.warnings.append("Unspecified listing commodities require an explicit listing ID to commodity mapping.")
    return dict(tick=s.tick, orderbook_tick=s.ticks.get("orderbook"), listings_tick=s.ticks.get("p2p_listings"),
                tariffs_tick=s.ticks.get("rfps"), clearing_fee_bps=bps, quantity_t=lot, hubs=sorted(hubs),
                commodities=sorted({c for n, c in pair_set}), earth_spaceports=len(ports), pairs_scanned=len(pair_set),
                rail_pairs_scanned=evaluated, listing_count=len(listings), unassigned_listings=unassigned,
                books=[dict(node_id=n, commodity=c, **b) for (n, c), b in sorted(books.items())],
                spreads=sorted(spreads, key=lambda r: -r["net_profit_usd"]), rail_arbitrage=routes,
                rail_savings=savings, depot_prices=depot_prices,
                contracts=sorted(contracts, key=lambda r: -r["net_profit_usd"]), warnings=s.warnings,
                assumptions=[
                    "Spreads assume separate fills at the quoted limits, charging the clearing fee on both sides.",
                    "Rail/sea costs $0.08 per tonne-km and takes 2–10 ticks. Prices and availability may change.",
                    "Earth spot buys include the spread and AMM impact. Resale assumes a 50% scrap haircut.",
                    "Rail savings compare delivered inputs with a local purchase. Depot mids are reference prices.",
                    "Contracts require counterparty acceptance, delivery and a subsequent sale at the observed bid.",
                ])


def scan_markets(db: DB, catalog: dict | None = None, *, quantity_t: float = 1.0,
                 min_profit_usd: float = 0.0, listing_commodities: Mapping[str, str] | None = None) -> dict:
    """Scan the full local book and catalog without writes, network calls or credentials."""
    return _scan(_read(db), load_catalog() if catalog is None else catalog, quantity_t,
                 min_profit_usd, listing_commodities or {})


def plan_market_maker(db: DB, catalog: dict | None = None, *, quantity_t: float = 1.0,
                      min_profit_usd: float = 0.0, ttl_ticks: int = DEFAULT_ORDER_TTL_TICKS,
                      cancel_order_ids: Iterable[str] = (),
                      listing_commodities: Mapping[str, str] | None = None) -> dict:
    """Return one validated preview batch. Explicit cancellations form a separate batch.

    A two-sided quote needs available stock at that node. Without stock only the
    bid can be posted. No proceeds, deliveries, cancel refunds or slots released
    by unconfirmed actions are counted. Rail routes are analysis only.
    """
    if type(ttl_ticks) is not int or not 1 <= ttl_ticks <= 1000:
        raise ValueError("ttl_ticks must be an integer in 1..1000")
    s = _read(db)
    report = _scan(s, load_catalog() if catalog is None else catalog, quantity_t,
                   min_profit_usd, listing_commodities or {})
    fee = report["clearing_fee_bps"] / 10000
    slots = max(0, MAX_RESTING_ORDERS - len(s.own))
    capacity = max(0, MAX_PROPOSALS - len(s.proposals))
    report.update(company_id=s.company_id, resting_orders=len(s.own), available_slots=slots,
                  open_proposals=len(s.proposals), available_proposals=capacity)
    batch: list[dict] = []
    spend = 0.0
    cancel = sorted(set(cancel_order_ids))
    if cancel:
        owned = {_order_id(o) for o in s.own}
        if s.state_tick != s.tick:
            # Historical private orders can still count against the cap, but
            # require current ownership evidence before proposing cancellation.
            current_book = s.markets.get("orderbook") if report["orderbook_tick"] == s.tick else None
            owned &= {_order_id(o) for o in _rows(current_book, "orders", "resting_orders", "book")
                      if _owner(o) == s.company_id and _active(o, s.tick) and _remaining(o) > 0}
        if not s.company_id or not all(oid and oid in owned for oid in cancel):
            raise ValueError("Can only cancel confirmed, active company orders")
        batch = [A.cancel_market_order(oid) for oid in cancel]
    elif not s.company_id:
        s.warnings.append("Company identity unavailable. All opportunities are informational.")
    elif report["orderbook_tick"] == s.tick:
        if s.state_tick != s.tick:
            s.warnings.append("Current node inventory unavailable. Sell quotes are withheld.")
        if s.cash_tick != s.tick or s.cash <= 0:
            s.cash = 0.0
            s.warnings.append("No confirmed cash available for bids or escrow.")
        busy = {(s.node(o.get("node_id")), o.get("commodity")) for o in s.own}
        for p in s.proposals:
            terms = p.get("terms") or {}
            busy.add((s.node(terms.get("node_id")), terms.get("commodity")))
        candidates = report["spreads"].copy()
        if report["listings_tick"] == s.tick and s.proposals_tick == s.tick:
            candidates.extend(report["contracts"])
        elif report["contracts"]:
            s.warnings.append("Delivery proposals require current listings and a current open contract count.")
        for row in sorted(candidates, key=lambda r: -r["net_profit_usd"]):
            node, com = row["node_id"], row["commodity"]
            if (node, com) in busy or com not in A.enums()["commodities"]:
                continue
            qty = row["quantity_t"]
            if qty <= 0:
                continue
            before = len(batch)
            if "counterparty_id" in row:
                payment = row["payment"]
                if capacity and spend + payment <= s.cash:
                    terms = dict(kind="commodity_delivery", node_id=node, commodity=com, quantity=qty)
                    batch.append(A.propose_p2p_contract(row["counterparty_id"], terms, payment, ttl_ticks))
                    capacity -= 1
                    spend += payment
            else:
                reserve = qty * row["best_bid"] * (1 + fee)
                if slots and spend + reserve <= s.cash:
                    batch.append(A.post_market_order(node, com, "buy", row["best_bid"], qty, ttl_ticks=ttl_ticks))
                    spend += reserve
                    slots -= 1
                inv = s.inventory.get(node, s.inventory.get("earth") if node == s.home else None)
                if isinstance(inv, dict):
                    inv = inv.get("items", inv)
                available = _number(inv.get(com)) if s.state_tick == s.tick and isinstance(inv, dict) else 0
                if slots and available >= qty:
                    batch.append(A.post_market_order(node, com, "sell", row["best_ask"], qty, ttl_ticks=ttl_ticks))
                    slots -= 1
            if len(batch) > before:
                busy.add((node, com))
    if batch:
        errors = A.validate_batch(batch)
        if errors:
            raise ValueError("Invalid market batch: " + ", ".join(errors))
    report.update(actions=batch, estimated_usd=math.ceil(spend * 100) / 100)
    return report


def dispatch_market_maker(
    dispatcher: Dispatcher, catalog: dict | None = None, **options: Any,
) -> tuple[str | None, str]:
    """Recompute from the dispatcher's database, then submit through its normal approval gate.

    The CLI never invokes this function. A live Dispatcher without a valid grant
    records an awaiting_approval request. While the operator reviews a request,
    unchanged, still-valid actions can reuse its key on a subsequent tick.
    """
    if not dispatcher.require_human_approval:
        raise PermissionError("Market actions require the Navasini/Karan approval gate")
    plan = plan_market_maker(dispatcher.db, catalog, **options)
    batch, tick = plan["actions"], plan["tick"]
    if not batch:
        return None, "no_actions"
    prefix = f"market-maker-{plan['company_id']}-"
    scope = f"{prefix}{tick}"
    intent = f"Market maker tick {tick}, {len(batch)} actions"
    grant = None
    if dispatcher.live:
        # Recompute the exact key instead of trusting a historical action list.
        # A changed payload or company always has a distinct approval request.
        for pending_tick, pending_key in dispatcher.db.conn.execute(
            "SELECT tick, idempotency_key FROM outbox WHERE status='awaiting_approval' "
            "AND intent LIKE 'Market maker tick %' AND tick <= ? ORDER BY tick DESC", (tick,)
        ):
            prior = f"{prefix}{pending_tick}"
            if A.idempotency_key(prior, batch, salt="attempt0") == pending_key:
                scope = prior
                break
        key = A.idempotency_key(scope, batch, salt="attempt0")
        # A queued batch has already committed resources absent from the local
        # book. Do not replace it or allocate its slots and cash a second time.
        outstanding = dispatcher.db.conn.execute(
            "SELECT idempotency_key, status, batch FROM outbox WHERE "
            "(tick >= ? OR updated_at >= (SELECT at_wall FROM market_snapshots "
            "WHERE kind='orderbook' ORDER BY tick DESC LIMIT 1)) "
            "AND status IN ('queued','deduplicated','ambiguous') ORDER BY idempotency_key", (tick,)
        ).fetchall()
        for other_key, status, actions in outstanding:
            if other_key == key:
                return key, status
            if any(a["kind"] in ("post_market_order", "propose_p2p_contract", "cancel_market_order")
                   for a in json.loads(actions)):
                return None, "awaiting_market_refresh"
        # A cancellation itself has no spend classification in the base Dispatcher.
        # Require a verified spend grant before even a cancellation-only batch.
        gate = dispatcher.approval_gate
        grant = gate.find_valid_grant(("spend",), estimated_usd=plan["estimated_usd"], idempotency_key=key)
        if grant and grant.approver not in ("navasini", "karan"):
            raise PermissionError("Only Navasini or Karan may authorize market actions")
        if batch[0]["kind"] == "cancel_market_order" and grant is None:
            request = gate.record_request(scopes=("spend",), intent=intent, summary="Cancel own resting orders",
                                          actions=batch, idempotency_key=key)
            dispatcher.db.outbox_put(key, tick, intent, batch, "awaiting_approval", response={
                "request_id": request, "scopes": ["spend"], "estimated_usd": 0,
                "approve_command": f"gs approve {request} --by navasini|karan",
            })
            return key, "awaiting_approval"
    return dispatcher.submit(scope, batch, tick, intent, estimated_usd=plan["estimated_usd"], approval=grant)


# Operator-supplied budget bands, not market prices. The catalog still determines
# actual recipe quantities and node membership. Bids never assume an eventual fill.
FEEDSTOCK_BANDS = {"refined_rare": (70_000, 95_000), "water_ice": (8_000, 15_000)}
FEEDSTOCK_HUBS = ("leo_return", "leo_freeflyer", "llo_depot")


def _quantity(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("expected a finite nonnegative quantity")
    v = Decimal(str(value))
    if not v.is_finite() or v < 0:
        raise ValueError("expected a finite nonnegative quantity")
    return v


def plan_feedstock_bids(db: DB, catalog: dict | None = None, *, batches: int = 12,
                        hubs: Iterable[str] = FEEDSTOCK_HUBS, ttl_ticks: int = 60,
                        cash_floor_usd: float = 750_000, budget_usd: float = 450_000) -> dict:
    """Build a finite buy basket. One plant target, shared across all selected depots.

    Keep at least twice the passive weight at the destination versus either
    transfer depot. A competing higher bid is not supply. A positive catalog
    mark does not make an export purchasable on the Earth NPC market.
    """
    cat = load_catalog() if catalog is None else catalog
    hubs = tuple(dict.fromkeys(hubs))
    known = {r["id"] for r in cat["nodes"]}
    if not hubs or not set(hubs) <= known.intersection(FEEDSTOCK_HUBS):
        raise ValueError("choose catalogued feedstock hubs")
    if type(batches) is not int or batches <= 0 or type(ttl_ticks) is not int or not 1 <= ttl_ticks <= 1000:
        raise ValueError("positive integer batches and TTL in 1..1000 required")
    recipe = next((r for r in cat["recipes"] if r["id"] == "zero_g_biopharma"), {})
    inputs = recipe.get("inputs") or {}
    if not FEEDSTOCK_BANDS.keys() <= inputs.keys() or recipe.get("required_module") != "shipyard_core":
        raise ValueError("verify current shipyard recipe")
    s = _read(db)
    book = s.markets.get("orderbook") or {}
    bps = _quantity(book.get("clearing_fee_bps", P2P_CLEARING_FEE_BPS))
    if bps >= 10000:
        raise ValueError("invalid clearing fee")
    factor = Decimal(1) + bps / 10000
    quotes = _books(s)
    holds, notes, candidates = [], [], []
    slots = max(0, MAX_RESTING_ORDERS - len(s.own))
    if not s.company_id:
        holds.append("company identity unavailable")
    if s.state_tick is None or not 0 <= s.tick - s.state_tick <= 1 or s.cash_tick != s.tick:
        holds.append("need current private inventory, order count and cash")
    if s.ticks.get("orderbook") is None or not 0 <= s.tick - s.ticks["orderbook"] <= 5:
        holds.append("order book unavailable or more than five ticks old")
    if not slots:
        holds.append("no free order slots")
    if set(FEEDSTOCK_HUBS).intersection(s.redacted):
        holds.append("inventory redacted at a sourcing node")
    if not s.orders_known:
        holds.append("private order list unavailable")
    if s.identity_conflict:
        holds.append("stream and snapshot company mismatch")
    if not isinstance(s.inventory, dict):
        raise ValueError("invalid inventories")
    inventories = {}
    for hub in FEEDSTOCK_HUBS:
        data = s.inventory.get(hub, {})
        if not isinstance(data, dict) or not isinstance(data.get("items", data), dict):
            raise ValueError("invalid depot inventory")
        inventories[hub] = data.get("items", data)
    budget = min(_quantity(budget_usd), max(Decimal(0), _quantity(s.cash) - _quantity(cash_floor_usd)))
    budget = budget.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    step = Decimal("0.0001")
    output = _quantity(recipe["outputs"]["zero_g_biopharma"])
    if not output:
        raise ValueError("missing biopharma yield")
    finished = _quantity(inventories["leo_return"].get("zero_g_biopharma", 0))
    remaining_batches = max(Decimal(0), Decimal(batches) - finished / output)
    targets = {k: _quantity(v) * remaining_batches for k, v in inputs.items()}
    gaps, at_plant, remote = {}, {}, {}
    for k, required in targets.items():
        at_plant[k] = _quantity(inventories["leo_return"].get(k, 0))
        remote[k] = sum((_quantity(values.get(k, 0)) for h, values in inventories.items()
                         if h != "leo_return"), Decimal(0))
        if remote[k]:
            notes.append(f"{remote[k]} t {k} away from leo_return still requires physical transport")
        committed = Decimal(0)
        for order in s.own:
            if order.get("node_id") not in FEEDSTOCK_HUBS or order.get("commodity") != k:
                continue
            if order.get("side") in ("buy", "bid"):
                qty = _remaining(order)
                if not qty:
                    holds.append(f"unconfirmed pending quantity of {k}")
                committed += _quantity(qty)
        gaps[k] = max(Decimal(0), required - at_plant[k] - remote[k] - committed)
    if gaps.get("silicon", 0):
        notes.append("Silicon needs a separate delivery. No silicon purchase included.")
    if any((p.get("terms") or {}).get("commodity") in FEEDSTOCK_BANDS for p in s.proposals):
        holds.append("review pending supply contract before overlapping bids")

    for k, (low, high) in FEEDSTOCK_BANDS.items():
        remaining = gaps[k].quantize(step, rounding=ROUND_DOWN)
        choices = []
        for hub in hubs:
            if any(o.get("node_id") == hub and o.get("commodity") == k for o in s.own):
                continue
            price = quotes.get((hub, k), {})
            bid = _quantity(price.get("bid", 0))
            ask = _quantity(price.get("ask", 0))
            if bid >= high:
                notes.append(f"{hub} {k} best bid {bid} at or above ceiling {high}, skipped")
                continue
            limit = max(Decimal(low), (bid + Decimal("0.01")).quantize(Decimal("0.01"), rounding=ROUND_DOWN))
            if ask and ask <= high:
                limit = max(limit, ask.quantize(Decimal("0.01"), rounding=ROUND_CEILING))
            limit = min(limit, Decimal(high))
            choices.append((hub, limit, 2 if hub == "leo_return" else 1, ask))
        weight = sum(r[2] for r in choices)
        if remaining and not choices:
            notes.append(f"no eligible venue for {k}")
        for hub, limit, w, ask in choices:
            size = min(Decimal(str(MAX_ORDER_TONNES)), (remaining * w / weight).quantize(step, rounding=ROUND_DOWN))
            weight -= w
            remaining -= size
            if size <= 0:
                continue
            candidates.append(dict(node_id=hub, commodity=k, limit_price=float(limit), quantity=float(size),
                                   requires_transfer=hub != "leo_return",
                                   visible_ask_in_range=bool(ask and ask <= limit)))
    # Scale uniformly when capital is tight. Quantize down, reserve the fee
    # and round the total exposure up to a cent. Never spend the cash floor.
    candidates.sort(key=lambda r: (r["requires_transfer"], not r["visible_ask_in_range"], r["node_id"]))
    if len(candidates) > slots:
        notes.append("order capacity limits this basket")
    selected = candidates[:slots]
    total = sum((_quantity(c["limit_price"]) * _quantity(c["quantity"]) * factor
                 for c in selected), Decimal(0))
    scale = min(Decimal(1), budget / total) if total else Decimal(0)
    if scale < 1 and selected:
        notes.append("quantities reduced for cash floor and budget")
    actions, spend = [], Decimal(0)
    if not holds:
        for c in selected:
            size = (_quantity(c["quantity"]) * scale).quantize(step, rounding=ROUND_DOWN)
            if size:
                actions.append(A.post_market_order(c["node_id"], c["commodity"], "buy",
                                                   c["limit_price"], float(size), ttl_ticks=ttl_ticks))
                spend += _quantity(c["limit_price"]) * size * factor
    spend = spend.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    if spend > budget or (actions and A.validate_batch(actions)):
        raise ValueError("invalid or over-budget feedstock batch")
    return dict(tick=s.tick, company_id=s.company_id, state_tick=s.state_tick, epoch=s.epoch,
                orderbook_tick=s.ticks.get("orderbook"), warnings=s.warnings + notes, holds=holds,
                target_batches=batches, output_target_t=float(output * batches), available_slots=slots,
                stock_at_plant_t={k: float(v) for k, v in at_plant.items()},
                sourcing_gap_t={k: float(v) for k, v in gaps.items()},
                indicative_only=candidates, actions=actions, estimated_usd=float(spend),
                budget_usd=float(budget), clearing_fee_bps=float(bps))


def dispatch_feedstock_bids(dispatcher: Dispatcher, catalog: dict | None = None, **options: Any):
    """Recompute and gate one batch. An ambiguous or unobserved post blocks replacement."""
    if not dispatcher.require_human_approval:
        raise PermissionError("feedstock purchases require human approval")
    plan = plan_feedstock_bids(dispatcher.db, catalog, **options)
    if not plan["actions"]:
        return None, "hold" if plan["holds"] else "no_actions"
    batch = plan["actions"]
    prefix = f"feedstock-{plan['company_id']}-{plan['epoch']}"
    scope = f"{prefix}-{plan['tick']}"
    if dispatcher.live:
        import time
        now = time.time()
        if plan["epoch"] is None:
            return None, "missing_stream_epoch"
        fresh = dispatcher.db.conn.execute(
            "SELECT at_wall FROM state_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if (not fresh or not 0 <= now - fresh[0] <= 15
                or not 0 <= now - (dispatcher.db.get_meta("last_ingest_wall") or 0) <= 15):
            return None, "stale_telemetry"
        rows = dispatcher.db.conn.execute(
            "SELECT idempotency_key, tick, status, batch, updated_at, intent FROM outbox "
            "WHERE status IN ('queued','deduplicated','ambiguous','transport_error','awaiting_approval') "
            "ORDER BY updated_at DESC"
        )
        for key, tick, status, prior, stamp, intent in rows:
            if not any(a.get("kind") in ("post_market_order", "cancel_market_order", "propose_p2p_contract")
                       for a in json.loads(prior)):
                continue
            if status == "awaiting_approval":
                if not intent.startswith("Orbital feedstock "):
                    continue
                previous = f"{prefix}-{tick}"
                if A.idempotency_key(previous, batch, salt="attempt0") != key:
                    return None, "changed_plan_review_pending"
                scope = previous
            elif (status in ("ambiguous", "transport_error") or stamp >= fresh[0]
                  or tick >= min(plan["orderbook_tick"], plan["state_tick"])):
                return None, "awaiting_market_refresh"
    return dispatcher.submit(scope, batch, plan["tick"], f"Orbital feedstock {plan['tick']}, {len(batch)} bids",
                             estimated_usd=plan["estimated_usd"])


def _text(report: dict) -> str:
    lines = [f"PREVIEW ONLY   tick {report['tick']}   {len(report['hubs'])} hubs   "
             f"{len(report['commodities'])} commodities   {report['rail_pairs_scanned']} rail comparisons"]
    for label, key in (("Quoted spreads", "spreads"), ("Rail/sea resale", "rail_arbitrage"),
                       ("Delivered input savings", "rail_savings"), ("Potential delivery contracts", "contracts")):
        rows = report[key]
        lines.append(f"{label}   {len(rows)}")
        for r in rows[:5]:
            route = f"{r['from_spaceport']} -> " if "from_spaceport" in r else ""
            usd = r.get("net_profit_usd", r.get("savings_usd"))
            detail = ""
            if key == "spreads":
                detail = f"bid ${r['best_bid']:,.4f}, ask ${r['best_ask']:,.4f}   "
            elif key in ("rail_arbitrage", "rail_savings"):
                detail = f"freight ${r['freight_usd']:,.2f}   "
            elif key == "contracts":
                detail = f"escrow ${r['payment']:,.2f}   "
            lines.append(f"  {route}{r['node_id']}  {r['quantity_t']:g} t {r['commodity']}  {detail}${usd:,.2f}")
    lines.append(f"Off-Earth depot references   {len(report['depot_prices'])}")
    for d in sorted(report["depot_prices"], key=lambda r: r["basis"] == "catalog_mid")[:5]:
        lines.append(f"  {d['node_id']}  {d['commodity']}  {d['reference_usd_per_t']} USD/t  {d['basis']}")
    lines.extend(report["assumptions"] + report["warnings"])
    lines.append(f"{len(report['actions'])} proposed actions   ${report['estimated_usd']:,.2f} cash exposure")
    lines.extend(json.dumps(a, sort_keys=True) for a in report["actions"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preview market opportunities from local SQLite and catalog data.")
    parser.add_argument("--db", type=Path, help="SQLite database opened read-only (defaults to SPACERACE_DB)")
    parser.add_argument("--feedstock-bids", action="store_true", help="preview a single shared biopharma input basket")
    parser.add_argument("--hub", action="append", choices=FEEDSTOCK_HUBS, help="source markets, repeatable")
    parser.add_argument("--batches", type=int, default=12, help="biopharma recipe batches including existing stock")
    parser.add_argument("--bid-budget", type=float, default=450000, help="total cap including the clearing fee")
    parser.add_argument("--cash-floor", type=float, default=750000)
    parser.add_argument("--submit-feedstock", action="store_true",
                        help="operator only: request approval or submit an already approved basket")
    parser.add_argument("--i-understand-live", action="store_true")
    docs = Path(os.getenv("SPACERACE_DOCS", ROOT / "spacerace-docs"))
    parser.add_argument("--catalog", type=Path, default=docs / "catalog.json")
    parser.add_argument("--quantity-t", type=float, default=1.0, help="Tonnes per candidate, capped at 500")
    parser.add_argument("--min-profit-usd", type=float, default=0.0)
    parser.add_argument("--ttl-ticks", type=int, default=DEFAULT_ORDER_TTL_TICKS)
    parser.add_argument("--cancel-order-id", action="append", default=[], help="Preview cancellations only, repeatable")
    parser.add_argument("--listing-commodity", action="append", default=[], metavar="ID=COMMODITY",
                        help="Assign a commodity to an untyped service listing, repeatable")
    parser.add_argument("--json", action="store_true", help="Output all opportunities and exact preview actions")
    args = parser.parse_args(argv)
    if args.submit_feedstock and (not args.feedstock_bids or not args.i_understand_live
                                  or args.db is not None or args.catalog != ROOT / "spacerace-docs/catalog.json"):
        parser.error("submission requires --feedstock-bids --i-understand-live and the operator DB/catalog")
    if args.feedstock_bids and (args.cancel_order_id or args.listing_commodity):
        parser.error("do not combine feedstock bids with other market operations")
    path = args.db or Path(os.getenv("SPACERACE_DB", ROOT / "data" / "groundseg.sqlite3"))
    try:
        mappings = dict(v.split("=", 1) for v in args.listing_commodity)
        if not set(mappings.values()) <= A.enums()["commodities"]:
            raise ValueError("Unrecognized listing commodity")
        options = dict(quantity_t=args.quantity_t, min_profit_usd=args.min_profit_usd,
                       ttl_ticks=args.ttl_ticks, cancel_order_ids=args.cancel_order_id,
                       listing_commodities=mappings)
        catalog = json.loads(args.catalog.read_text())
        if args.feedstock_bids:
            options = dict(hubs=args.hub or FEEDSTOCK_HUBS, batches=args.batches, ttl_ticks=args.ttl_ticks,
                           cash_floor_usd=args.cash_floor, budget_usd=args.bid_budget)
            if args.submit_feedstock:
                from ..client import SpaceRaceClient
                from ..config import load_config
                cfg = load_config()
                with closing(GroundDB(cfg.db_path)) as db:
                    dx = Dispatcher(db, SpaceRaceClient(cfg), live=True)
                    key, status = dispatch_feedstock_bids(dx, catalog, **options)
                    result = {"status": status}
                    if key and status == "awaiting_approval":
                        row = db.conn.execute("SELECT id FROM approval_requests WHERE idempotency_key=?", (key,)).fetchone()
                        if row:
                            result["request_id"] = row[0]
                print(json.dumps(result))
                return 0 if status in ("awaiting_approval", "queued", "deduplicated", "no_actions") else 1
            if args.db or path.exists():
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                    report = plan_feedstock_bids(conn, catalog, **options)
            else:
                report = plan_feedstock_bids(None, catalog, **options)
            print(json.dumps(report, indent=2, allow_nan=False))
            return 0
        if args.db or path.exists():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                report = plan_market_maker(conn, catalog, **options)
        else:
            report = plan_market_maker(None, catalog, **options)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, allow_nan=False) if args.json else _text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
