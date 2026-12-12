"""Terrestrial AMM spot pricing, civilizational macro export curves, and P2P orderbook analytics.

All market models follow `spacerace-docs/physics.md` §6 and `spacerace-docs/actions.md` §4.6.
Read-only queries inspect local SQLite (`market_snapshots`) with $0 DSN cost.
"""
from __future__ import annotations

import json
import math
from typing import Any

from ..actions import validate_action
from ..db import GroundDB

CHEMICAL_PROPELLANTS = frozenset({"lox", "lh2", "rp1", "lch4"})
AMM_K_CHEMICAL = 0.00026
AMM_K_OTHER = 0.0052
DEFAULT_SPREAD = 0.14
SCRAP_HAIRCUT = 0.50

MAX_ORDER_TONNES = 500.0
MAX_RESTING_ORDERS = 32
DEFAULT_ORDER_TTL_TICKS = 240
P2P_CLEARING_FEE_BPS = 50

MACRO_ELASTICITY = 0.65
MACRO_CURVES: dict[str, dict[str, Any]] = {
    "beamed_energy": {
        "base_price_usd": 480.0,
        "q_cap_initial": 115.0,
        "unit": "MWh",
    },
    "orbital_compute": {
        "base_price_usd": 620.0,
        "q_cap_initial": 90.0,
        "unit": "PFLOP-tick",
    },
    "zero_g_manufacturing": {
        "base_price_usd": 175_000.0,
        "q_cap_initial": 62.0,
        "unit": "tonne",
    },
    "rare_metals": {
        "base_price_usd": 105_000.0,
        "q_cap_initial": 135.0,
        "unit": "tonne",
    },
}


def amm_impact_k(commodity: str) -> float:
    """Exponential AMM price-impact coefficient `k` per tonne."""
    return AMM_K_CHEMICAL if commodity in CHEMICAL_PROPELLANTS else AMM_K_OTHER


def spot_buy_cost(
    mid_price: float,
    tonnes: float,
    commodity: str,
    regional_mult: float = 1.0,
    spread: float = DEFAULT_SPREAD,
) -> float:
    """Total USD cost to buy `tonnes` on the terrestrial AMM spot market.

    Integrates continuous path-independent exponential AMM impact from 0 to `tonnes`:
        ask_0 = mid_price * (1 + spread / 2) * regional_mult
        cost  = integral_0^Q ask_0 * exp(k * q) dq = ask_0 * (exp(k * Q) - 1) / k
    """
    if tonnes < 0:
        raise ValueError(f"tonnes must be non-negative, got {tonnes}")
    if mid_price < 0:
        raise ValueError(f"mid_price must be non-negative, got {mid_price}")
    if regional_mult <= 0:
        raise ValueError(f"regional_mult must be positive, got {regional_mult}")
    if spread < 0:
        raise ValueError(f"spread must be non-negative, got {spread}")
    if tonnes == 0:
        return 0.0

    ask_0 = float(mid_price) * (1.0 + float(spread) / 2.0) * float(regional_mult)
    k = amm_impact_k(commodity)
    if k == 0.0:
        return ask_0 * float(tonnes)
    return ask_0 * (math.expm1(k * float(tonnes)) / k)


def spot_sell_revenue(
    mid_price: float,
    tonnes: float,
    is_provenance_export: bool = False,
) -> float:
    """Total USD revenue from selling `tonnes` into the terrestrial spot market.

    Non-export goods returned/sold back to Earth take a 0.50x scrap haircut.
    Provenance-backed off-Earth exports settle at full clearing price (1.00x).
    """
    if tonnes < 0:
        raise ValueError(f"tonnes must be non-negative, got {tonnes}")
    if mid_price < 0:
        raise ValueError(f"mid_price must be non-negative, got {mid_price}")
    mult = 1.0 if is_provenance_export else SCRAP_HAIRCUT
    return float(mid_price) * float(tonnes) * mult


def macro_export_price(
    curve_name: str,
    q_world: float,
    q_cap: float,
    p_base: float | None = None,
) -> float:
    """Clearing price along one of the 4 civilizational export demand curves.

        P(Q_world) = P_base / (1.0 + 0.65 * (Q_world / Q_cap))
    """
    if p_base is None:
        if curve_name not in MACRO_CURVES:
            raise ValueError(f"unknown macro curve {curve_name!r}; expected one of {sorted(MACRO_CURVES)}")
        p_base = float(MACRO_CURVES[curve_name]["base_price_usd"])
    if q_cap <= 0:
        raise ValueError(f"q_cap must be positive, got {q_cap}")
    if q_world < 0:
        raise ValueError(f"q_world must be non-negative, got {q_world}")
    return float(p_base) / (1.0 + MACRO_ELASTICITY * (float(q_world) / float(q_cap)))


def _latest_market_snapshot(db: GroundDB, kind: str) -> tuple[int | None, dict[str, Any] | None]:
    row = db.conn.execute(
        "SELECT tick, data FROM market_snapshots WHERE kind=? ORDER BY tick DESC LIMIT 1",
        (kind,),
    ).fetchone()
    if not row:
        return None, None
    return int(row[0]), json.loads(row[1])


def analyze_macro_curves(db: GroundDB) -> dict[str, Any]:
    """Analyze the latest `macro` snapshot from local SQLite `market_snapshots`."""
    tick, snap = _latest_market_snapshot(db, "macro")
    if snap is None:
        return {
            "available": False,
            "tick": None,
            "curves": {},
            "batch_clearing_interval_ticks": 1,
            "clearing_fee_bps": P2P_CLEARING_FEE_BPS,
        }

    raw_sectors = (
        snap.get("sectors")
        or (snap.get("macro_economy") or {}).get("sectors")
        or snap.get("curves")
        or {}
    )
    if not raw_sectors and any(k in snap for k in MACRO_CURVES):
        raw_sectors = {k: snap[k] for k in MACRO_CURVES if k in snap}

    curves: dict[str, dict[str, Any]] = {}
    for name, defaults in MACRO_CURVES.items():
        s = raw_sectors.get(name) if isinstance(raw_sectors, dict) else None
        if not isinstance(s, dict):
            continue
        p_base = float(s.get("base_price_usd", defaults["base_price_usd"]))
        q_cap = float(s.get("demand_capacity", s.get("q_cap", defaults["q_cap_initial"])))
        q_world = float(s.get("tick_world_supply", s.get("q_world", 0.0)))
        computed_price = macro_export_price(name, q_world, q_cap, p_base=p_base)
        clearing_price = float(s.get("clearing_price_usd", computed_price))
        sat = q_world / q_cap if q_cap > 0 else 0.0
        marginal_plus_10pct = macro_export_price(name, q_world + 0.10 * q_cap, q_cap, p_base=p_base)
        curves[name] = {
            "base_price_usd": p_base,
            "clearing_price_usd": round(clearing_price, 4),
            "model_price_usd": round(computed_price, 4),
            "q_world": round(q_world, 4),
            "q_cap": round(q_cap, 4),
            "saturation_ratio": round(sat, 4),
            "headroom": round(max(0.0, q_cap - q_world), 4),
            "price_ratio": round(clearing_price / p_base, 4) if p_base > 0 else 0.0,
            "marginal_price_plus_10pct_cap": round(marginal_plus_10pct, 4),
            "unit": s.get("unit_label", defaults["unit"]),
        }

    return {
        "available": True,
        "tick": int(snap.get("tick", tick)) if snap.get("tick") is not None else tick,
        "curves": curves,
        "batch_clearing_interval_ticks": int(snap.get("batch_clearing_interval_ticks", 1)),
        "clearing_fee_bps": int(snap.get("clearing_fee_bps", P2P_CLEARING_FEE_BPS)),
    }


def _norm_side(raw: Any) -> str | None:
    s = str(raw or "").strip().lower()
    if s in ("buy", "bid"):
        return "buy"
    if s in ("sell", "ask"):
        return "sell"
    return None


def orderbook_summary(
    db: GroundDB,
    node_id: str | None = None,
    commodity: str | None = None,
) -> dict[str, Any]:
    """Summarize the latest P2P `orderbook` snapshot (best bid/ask, mid, spread, depth, recent trades)."""
    tick, snap = _latest_market_snapshot(db, "orderbook")
    if snap is None:
        return {
            "available": False,
            "tick": None,
            "filter": {"node_id": node_id, "commodity": commodity},
            "books": {},
            "total_resting_orders": 0,
            "total_recent_trades": 0,
            "best_bid": None,
            "best_ask": None,
            "mid": None,
            "spread": None,
            "bid_depth_t": 0.0,
            "ask_depth_t": 0.0,
            "recent_trades": [],
        }

    raw_orders = snap.get("orders")
    if raw_orders is None:
        raw_orders = snap.get("resting_orders") or snap.get("book") or []
    raw_trades = snap.get("recent_trades")
    if raw_trades is None:
        raw_trades = snap.get("trades") or []

    grouped_orders: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for o in raw_orders:
        if not isinstance(o, dict):
            continue
        nid = o.get("node_id")
        com = o.get("commodity")
        if node_id is not None and nid != node_id:
            continue
        if commodity is not None and com != commodity:
            continue
        if not nid or not com:
            continue
        grouped_orders.setdefault((str(nid), str(com)), []).append(o)

    grouped_trades: dict[tuple[str, str], list[dict[str, Any]]] = {}
    filtered_trades: list[dict[str, Any]] = []
    for t in raw_trades:
        if not isinstance(t, dict):
            continue
        nid = t.get("node_id")
        com = t.get("commodity")
        if node_id is not None and nid != node_id:
            continue
        if commodity is not None and com != commodity:
            continue
        filtered_trades.append(t)
        if nid and com:
            grouped_trades.setdefault((str(nid), str(com)), []).append(t)

    all_keys = sorted(set(grouped_orders) | set(grouped_trades))
    books: dict[str, dict[str, Any]] = {}
    total_orders = 0

    for key in all_keys:
        nid, com = key
        orders = grouped_orders.get(key, [])
        trades = grouped_trades.get(key, [])
        total_orders += len(orders)

        bids: list[tuple[float, float]] = []
        asks: list[tuple[float, float]] = []
        for o in orders:
            side = _norm_side(o.get("side"))
            price = o.get("limit_price", o.get("price"))
            qty = o.get("remaining_quantity", o.get("quantity", 0.0))
            if side is None or price is None:
                continue
            p, q = float(price), float(qty)
            if q <= 0:
                continue
            if side == "buy":
                bids.append((p, q))
            else:
                asks.append((p, q))

        best_bid = max((p for p, _ in bids), default=None)
        best_ask = min((p for p, _ in asks), default=None)
        mid = (best_bid + best_ask) / 2.0 if (best_bid is not None and best_ask is not None) else None
        spread = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None
        spread_bps = (spread / mid * 10_000.0) if (spread is not None and mid and mid > 0) else None
        bid_depth = sum(q for _, q in bids)
        ask_depth = sum(q for _, q in asks)

        trades_sorted = sorted(trades, key=lambda x: int(x.get("tick") or 0))
        trade_vol = sum(float(t.get("quantity") or 0.0) for t in trades_sorted)
        trade_notional = sum(float(t.get("price") or 0.0) * float(t.get("quantity") or 0.0) for t in trades_sorted)
        vwap = (trade_notional / trade_vol) if trade_vol > 0 else None
        last_trade_price = float(trades_sorted[-1]["price"]) if trades_sorted and trades_sorted[-1].get("price") is not None else None

        books[f"{nid}:{com}"] = {
            "node_id": nid,
            "commodity": com,
            "best_bid": round(best_bid, 4) if best_bid is not None else None,
            "best_ask": round(best_ask, 4) if best_ask is not None else None,
            "mid": round(mid, 4) if mid is not None else None,
            "spread": round(spread, 4) if spread is not None else None,
            "spread_bps": round(spread_bps, 2) if spread_bps is not None else None,
            "bid_depth_t": round(bid_depth, 4),
            "ask_depth_t": round(ask_depth, 4),
            "bid_orders": len(bids),
            "ask_orders": len(asks),
            "recent_trades_count": len(trades_sorted),
            "recent_volume_t": round(trade_vol, 4),
            "vwap": round(vwap, 4) if vwap is not None else None,
            "last_trade_price": round(last_trade_price, 4) if last_trade_price is not None else None,
        }

    single = next(iter(books.values())) if len(books) == 1 else None
    return {
        "available": True,
        "tick": int(snap.get("tick", tick)) if snap.get("tick") is not None else tick,
        "filter": {"node_id": node_id, "commodity": commodity},
        "books": books,
        "total_resting_orders": total_orders,
        "total_recent_trades": len(filtered_trades),
        "best_bid": single["best_bid"] if single else None,
        "best_ask": single["best_ask"] if single else None,
        "mid": single["mid"] if single else None,
        "spread": single["spread"] if single else None,
        "bid_depth_t": single["bid_depth_t"] if single else round(sum(b["bid_depth_t"] for b in books.values()), 4),
        "ask_depth_t": single["ask_depth_t"] if single else round(sum(b["ask_depth_t"] for b in books.values()), 4),
        "recent_trades": filtered_trades[-20:],
    }


def plan_limit_orders(
    node_id: str,
    commodity: str,
    side: str,
    total_tonnes: float,
    limit_price: float,
    existing_resting_count: int = 0,
    ttl_ticks: int = DEFAULT_ORDER_TTL_TICKS,
) -> list[dict[str, Any]]:
    """Split a P2P order into `<= 500 t` chunks respecting the `<= 32` resting order cap.

    Every returned dict is a validated `post_market_order` action.
    """
    if total_tonnes <= 0 or not math.isfinite(total_tonnes):
        raise ValueError(f"total_tonnes must be positive and finite, got {total_tonnes}")
    if limit_price <= 0 or not math.isfinite(limit_price):
        raise ValueError(f"limit_price must be positive and finite, got {limit_price}")
    if existing_resting_count < 0:
        raise ValueError(f"existing_resting_count must be non-negative, got {existing_resting_count}")
    if not (1 <= int(ttl_ticks) <= 1000):
        raise ValueError(f"ttl_ticks must be in [1, 1000], got {ttl_ticks}")

    available_slots = max(0, MAX_RESTING_ORDERS - int(existing_resting_count))
    if available_slots == 0:
        return []

    orders: list[dict[str, Any]] = []
    remaining = float(total_tonnes)
    while remaining > 1e-6 and len(orders) < available_slots:
        chunk = min(MAX_ORDER_TONNES, remaining)
        action: dict[str, Any] = {
            "kind": "post_market_order",
            "node_id": str(node_id),
            "commodity": str(commodity),
            "side": str(side),
            "limit_price": round(float(limit_price), 4),
            "quantity": round(chunk, 4),
            "ttl_ticks": int(ttl_ticks),
        }
        errs = validate_action(action)
        if errs:
            raise ValueError(f"invalid post_market_order: {'; '.join(errs)}")
        orders.append(action)
        remaining -= chunk

    return orders
