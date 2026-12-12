"""Project the local ground log onto a small, read-only browser API.

Keep credentials, action payloads, raw state, grant records and private messages
out of the overview. Each request reads one coherent SQLite snapshot.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from groundseg.strategy.dashboard import classify_thermal_status
from groundseg.strategy.intel import redact_display
from groundseg.strategy.markets import MACRO_CURVES

HISTORY_LIMIT = 120
SCAN_LIMIT = 2500
APPROVERS = ("navasini", "karan")


@contextmanager
def readonly(path: Path):
    # GroundDB.__init__ installs a schema and enables WAL. Never call it here.
    # Avoid immutable=1 because new rows in a live WAL must remain visible.
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("BEGIN")
        yield con
    finally:
        con.close()


def _load(raw, default=None):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _leaderboard(con):
    rows = con.execute(
        "SELECT tick,data FROM market_snapshots WHERE kind='leaderboard' ORDER BY at_wall DESC,tick DESC LIMIT ?",
        (HISTORY_LIMIT,),
    ).fetchall()
    frames = {}
    newest = rows[0]["tick"] if rows else None
    for row in reversed(rows):
        if row["tick"] > newest:
            continue
        payload = _load(row["data"])
        if isinstance(payload, dict):
            entries = payload.get("leaderboard")
            tick = _number(payload.get("tick"))
        else:
            entries, tick = payload, None
        if not isinstance(entries, list):
            continue
        # Ingest may sample the endpoint one tick after the stream heartbeat.
        frame = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            sc = entry.get("score")
            if not isinstance(sc, dict):
                sc = entry
            cid = sc.get("company_id") or entry.get("company_id")
            if not cid:
                continue
            nev = _number(sc.get("net_economic_value", sc.get("nev")))
            frame[str(cid)] = {
                "name": redact_display(str(sc.get("name") or entry.get("name") or cid)),
                "rank": _number(entry.get("rank")),
                "nev": nev,
            }
        frames[row["tick"] if tick is None else tick] = frame
    ticks = sorted(frames)
    companies = []
    if ticks:
        for cid, info in frames[ticks[-1]].items():
            history = [frames[t].get(cid, {}).get("nev") for t in ticks]
            companies.append({"id": cid, **info, "values": history})
        companies.sort(key=lambda x: (x["rank"] is None, x["rank"], x["name"]))
    return {"ticks": ticks, "companies": companies}


def _macro(con):
    row = con.execute(
        "SELECT tick,data FROM market_snapshots WHERE kind='macro' ORDER BY at_wall DESC,tick DESC LIMIT 1"
    ).fetchone()
    payload = _load(row["data"]) if row else None
    if not isinstance(payload, dict):
        return {"tick": None, "sectors": []}
    macro = payload.get("macro_economy")
    if not isinstance(macro, dict):
        macro = {}
    sectors = payload.get("sectors") or macro.get("sectors") or payload.get("curves") or payload
    if not isinstance(sectors, dict):
        return {"tick": None, "sectors": []}
    output = []
    for key, default in MACRO_CURVES.items():
        data = sectors.get(key)
        if not isinstance(data, dict):
            continue
        supply = _number(data.get("tick_world_supply", data.get("q_world")))
        cap = _number(data.get("demand_capacity", data.get("q_cap")))
        sat = _number(data.get("saturation_ratio"))
        if supply is not None and cap is not None and cap > 0:
            sat = supply / cap
        output.append({
            "id": key, "supply": supply, "capacity": cap, "ratio": sat,
            "price": _number(data.get("clearing_price_usd")),
            "unit": str(data.get("unit_label") or default["unit"]),
        })
    return {"tick": payload.get("tick", row["tick"]), "sectors": output}


def _fleet(con, pulse):
    if pulse is None:
        return []
    # Assembly history is keyed by tick and ID only. Restrict it to the
    # current heartbeat so vanished stages do not reappear after a rollback.
    packet = con.execute(
        "SELECT data FROM packets WHERE stream_epoch=? AND seq=? AND kind='telemetry_pulse'",
        (pulse["stream_epoch"], pulse["seq"]),
    ).fetchone()
    ids = None
    if packet:
        source = _load(packet["data"], {})
        ids = {a.get("assembly_id") for a in source.get("assemblies") or [] if isinstance(a, dict)}

    rows = con.execute("""
        SELECT a.assembly_id, a.tick, a.node_id, a.label, a.link_tier, a.health, a.bus_temp_k,
               a.battery_kwh, a.fuel_t, a.power_ratio, a.has_fault, a.next_pass_tick, a.in_transit
        FROM assembly_telemetry a
        WHERE a.tick=?
        ORDER BY a.has_fault DESC, a.health ASC, a.assembly_id
    """, (pulse["tick"],))
    return [{**dict(row), "thermal": classify_thermal_status(row["bus_temp_k"])} for row in rows
            if ids is None or row["assembly_id"] in ids]


def _approvals(con, demo):
    pending = []
    for row in con.execute("""
        SELECT id,scopes,intent,summary,estimated_usd,created_at,actions
        FROM approval_requests WHERE status='pending' ORDER BY created_at,id
    """):
        request = dict(row)
        actions = _load(request.pop("actions", None), [])
        if isinstance(actions, list) and any(
            isinstance(a, dict) and a.get("kind") == "accept_p2p_contract"
            and isinstance(a.get("contract_id"), str)
            and con.execute("SELECT 1 FROM p2p_contracts WHERE id=? AND status<>'proposed'",
                            (a["contract_id"],)).fetchone()
            for a in actions
        ):
            continue  # A different operator already closed this request.
        for key in ("intent", "summary"):
            request[key] = redact_display(str(request[key] or ""))
        scopes = _load(row["scopes"], [])
        request["scopes"] = [s for s in scopes if isinstance(s,str)] if isinstance(scopes,list) else []
        # Only literal identifiers produced by ApprovalGate can enter a shell command.
        request["commands"] = {}
        if not demo and re.fullmatch(r"req-[0-9a-f]{8}", str(row["id"])):
            request["commands"] = {who: f"gs approve {row['id']} --by {who}" for who in APPROVERS}
        pending.append(request)
    return pending


def _scans(con):
    rows = con.execute("""
        SELECT body_id,lat_deg,lon_deg,scanned_tick,grades,noise_sigma,terrain_slope_deg,
               boulder_hazard,horizon_sun_mask
        FROM geoscan_cells
        JOIN (SELECT body_id,lat_deg,lon_deg,MAX(scanned_tick) AS scanned_tick
              FROM geoscan_cells GROUP BY body_id,lat_deg,lon_deg)
        USING(body_id,lat_deg,lon_deg,scanned_tick)
        ORDER BY scanned_tick DESC,body_id,lat_deg DESC,lon_deg LIMIT ?
    """, (SCAN_LIMIT+1,)).fetchall()
    cells = []
    for row in rows[:SCAN_LIMIT]:
        grades = _load(row["grades"], {})
        if not isinstance(grades, dict):
            continue
        cells.append({**dict(row), "grades": {k:v for k,v in grades.items() if _number(v) is not None}})
    return {"cells": cells, "truncated": len(rows)>SCAN_LIMIT}


def _income(con, pulse):
    """Per-tick cash and retained value changes over actual, same-epoch observations."""
    if pulse is None:
        return None
    rows = con.execute("""
        SELECT tick, cash, credit_debt, beamed_power_revenue_usd, orbital_compute_revenue_usd
        FROM telemetry_pulses WHERE stream_epoch=? AND tick BETWEEN ? AND ?
        ORDER BY tick, seq
    """, (pulse["stream_epoch"], pulse["tick"] - 24, pulse["tick"])).fetchall()
    if len(rows) < 2 or rows[0]["tick"] == rows[-1]["tick"]:
        return None
    first, last = rows[0], rows[-1]
    dt = last["tick"] - first["tick"]

    def delta(field):
        if _number(last[field]) is None or _number(first[field]) is None:
            return None
        return Decimal(str(last[field])) - Decimal(str(first[field]))

    def rate(v):
        return float((v / dt).quantize(Decimal(".01"))) if v is not None else None

    cash, debt = delta("cash"), delta("credit_debt")
    change = cash - debt if cash is not None and debt is not None else None
    return {"ticks": dt, "start": first["tick"], "end": last["tick"],
            "solar": rate(delta("beamed_power_revenue_usd")), "compute": rate(delta("orbital_compute_revenue_usd")),
            "cash": rate(cash), "debt": rate(debt), "cash_less_debt": rate(change)}


def _exchange(con, company, tick):
    """Keep our open quantities separate from actual trade executions."""
    row = con.execute(
        "SELECT tick,data FROM market_snapshots WHERE kind='orderbook' "
        "ORDER BY at_wall DESC,tick DESC LIMIT 1"
    ).fetchone()
    book_tick = row["tick"] if row else None
    result = {"book_tick": book_tick, "open_orders": [], "fills": []}
    if not company:
        return result
    book = _load(row["data"]) if row else None
    orders = book.get("orders") if isinstance(book, dict) else None
    now = max(book_tick or 0, tick or 0)
    for order in orders if isinstance(orders, list) else ():
        if not isinstance(order, dict) or order.get("company_id") != company:
            continue
        qty = _number(order.get("remaining_qty"))
        price = _number(order.get("limit_price"))
        expiry = _number(order.get("expires_tick"))
        if (order.get("side") not in ("buy", "sell") or not qty or qty < 0
                or price is None or price < 0 or expiry is None or expiry <= now):
            continue
        result["open_orders"].append({k: order.get(k) for k in
            ("id", "node_id", "side", "commodity", "remaining_qty", "limit_price", "expires_tick")})
    result["open_orders"].sort(key=lambda order: order["expires_tick"])

    # Replayed stream packets can repeat a fill after a reconnect.
    seen = set()
    for at, raw in con.execute(
            "SELECT tick,data FROM packets WHERE kind='order_fill' ORDER BY stream_epoch DESC,seq DESC"):
        trade = _load(raw)
        if not isinstance(trade, dict):
            continue
        key = trade.get("id")
        buy, sell = trade.get("buyer_id") == company, trade.get("seller_id") == company
        qty, price = _number(trade.get("quantity")), _number(trade.get("price"))
        if (not isinstance(key, str) or not key or key in seen or buy == sell
                or not qty or qty < 0 or price is None or price < 0):
            continue
        gross = float(Decimal(str(qty)) * Decimal(str(price)))
        if not math.isfinite(gross):
            continue
        seen.add(key)
        result["fills"].append({"id": key, "tick": at, "side": "buy" if buy else "sell",
            "commodity": trade.get("commodity"), "node_id": trade.get("node_id"),
            "quantity": qty, "price": price, "gross_usd": gross})
        if len(seen) == 20:
            break
    return result


def _commercial(con, company, tick):
    """Show incoming proposals separately from settled contract and order history."""
    offers, incoming, cleared = [], [], []
    row = con.execute(
        "SELECT tick, data FROM market_snapshots WHERE kind='p2p_listings' ORDER BY at_wall DESC,tick DESC LIMIT 1"
    ).fetchone()
    payload = _load(row["data"], {}) if row else {}
    listings = payload.get("listings", []) if isinstance(payload, dict) else []
    for item in listings:
        if not isinstance(item, dict) or not company or item.get("company_id") != company:
            continue
        offers.append({k: item.get(k) for k in
                       ("id", "node_id", "service_kind", "unit_price", "description", "updated_tick")})
    for r in con.execute("SELECT id,status,data FROM p2p_contracts ORDER BY updated_tick DESC"):
        item = _load(r["data"], {})
        if not company or not isinstance(item, dict) or item.get("counterparty_id") != company:
            continue
        terms = item.get("terms") or {}
        if not isinstance(terms, dict):
            continue
        end = _number(item.get("deadline_tick"))
        contract = {"id": r["id"], "buyer": item.get("proposer_id"), "payment": _number(item.get("payment")),
                    "deadline_tick": end, "kind": terms.get("kind"),
                    "asset": terms.get("program_id") or terms.get("blueprint_id") or terms.get("commodity")}
        if r["status"] == "proposed" and (tick is None or end is None or end > tick):
            incoming.append(contract)
        elif r["status"] == "completed" and contract["payment"] is not None:
            cleared.append(contract)
    settled = {}
    if cleared:
        for at, raw in con.execute(
                "SELECT tick, data FROM packets WHERE kind='event' AND data LIKE '% settled:%' "
                "ORDER BY stream_epoch,seq"):
            event = _load(raw, {})
            if not isinstance(event, dict):
                continue
            msg = event.get("message") or ""
            match = re.fullmatch(r"P2P contract ([\w-]+) settled: ([\w-]+) paid ([\w-]+) \$[0-9.,]+", str(msg))
            if match and match[3] == company:
                settled[(match[1], match[2])] = at
    for entry in cleared:
        entry["settled_tick"] = settled.get((entry["id"], entry["buyer"]))
    cleared.sort(key=lambda r: r["settled_tick"] or -1, reverse=True)
    total = sum((Decimal(str(r["payment"])) for r in cleared), Decimal(0))
    return {**_exchange(con, company, tick),
            "listing_tick": row["tick"] if row else None, "ads": offers,
            "proposals": incoming, "completed": cleared, "total_usd": float(total)}


def snapshot(con, *, demo=False, now=None):
    now = time.time() if now is None else now
    meta = {r["key"]: _load(r["value"]) for r in con.execute(
        "SELECT key,value FROM meta WHERE key IN ('last_ingest_wall','company_id','home_spaceport_id','stream_epoch')"
    )}
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    pulse = con.execute(
        "SELECT stream_epoch,seq,tick,cash,credit_debt,home_spaceport_id FROM telemetry_pulses "
        "WHERE stream_epoch = ? ORDER BY tick DESC,seq DESC LIMIT 1", (meta.get("stream_epoch"),)
    ).fetchone() if meta.get("stream_epoch") is not None else con.execute(
        "SELECT stream_epoch,seq,tick,cash,credit_debt,home_spaceport_id FROM telemetry_pulses ORDER BY stream_epoch DESC,seq DESC LIMIT 1"
    ).fetchone()
    last = _number(meta.get("last_ingest_wall"))
    age = max(0, now-last) if last is not None else None
    latest_market = con.execute(
        "SELECT tick, at_wall FROM market_snapshots ORDER BY at_wall DESC,tick DESC LIMIT 1"
    ).fetchone()
    if demo:
        status = "demo"
    elif age is None:
        status = "markets only" if latest_market else "waiting"
    else:
        status = "live" if age < 15 else "stale"
    return {
        "status": status,
        "company_id": meta.get("company_id"),
        "home": meta.get("home_spaceport_id") or (pulse["home_spaceport_id"] if pulse else None),
        "age_s": age,
        "market_age_s": max(0, now-latest_market["at_wall"]) if latest_market else None,
        "market_tick": latest_market["tick"] if latest_market else None,
        "pulse": dict(pulse) if pulse else None,
        "board": _leaderboard(con),
        "macro": _macro(con),
        "fleet": _fleet(con, pulse),
        "income": _income(con, pulse),
        "sales": _commercial(con, meta.get("company_id"), pulse["tick"] if pulse else None),
        "approvals": _approvals(con,demo) if "approval_requests" in tables else None,
        "scans": _scans(con),
    }
