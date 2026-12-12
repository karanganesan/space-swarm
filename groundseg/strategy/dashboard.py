"""Local SQLite operational dashboard ($0 DSN cost).

Assembles a single operational picture purely from persisted stream packets,
cold-recovery snapshots, and public market snapshots. Never makes network calls.
"""
from __future__ import annotations

import json
import time
from typing import Any

from ..daemon.world import build_world
from ..db import GroundDB
from .markets import analyze_macro_curves, orderbook_summary
from .revenue import nev_report
from .rfps import list_open_rfps


def classify_thermal_status(bus_temp_k: float | None) -> str:
    """Classify spacecraft bus temperature according to `physics.md` §5 limits."""
    if bus_temp_k is None:
        return "unknown"
    t = float(bus_temp_k)
    if t < 218.0:
        return "freeze"
    if t < 238.0:
        return "cold_derate"
    if t <= 345.0:
        return "nominal"
    if t <= 395.0:
        return "thermal_throttle"
    return "thermal_runaway"


def score_geoscan_cell(cell: dict[str, Any], commodity: str | None = None) -> float:
    """Score a geoscan surface site by resource grade, sunlight, low slope, and low boulder hazard."""
    grades = cell.get("grades") or {}
    if commodity:
        grade_score = float(grades.get(commodity) or 0.0) * 100.0
    else:
        weights = {
            "pgms": 140.0,
            "thorium_isotopes": 120.0,
            "rare_earths": 90.0,
            "water_ice": 80.0,
            "metals": 40.0,
            "silicon": 30.0,
            "regolith": 5.0,
        }
        grade_score = sum(float(v) * weights.get(k, 25.0) for k, v in grades.items() if isinstance(v, (int, float)))

    slope = float(cell.get("terrain_slope_deg") or 0.0)
    boulder = float(cell.get("boulder_hazard") or 0.0)
    sun = float(cell.get("horizon_sun_mask") if cell.get("horizon_sun_mask") is not None else 0.5)
    slope_penalty = max(0.0, slope - 10.0) * 1.2 + (50.0 if slope > 28.0 else 0.0)
    boulder_penalty = boulder * 15.0
    sun_bonus = sun * 10.0
    return round(grade_score + sun_bonus - slope_penalty - boulder_penalty, 4)


def top_geoscan_sites(
    db: GroundDB,
    *,
    body_id: str | None = None,
    commodity: str | None = None,
    max_slope_deg: float | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Query and rank persisted `geoscan_cells` from local SQLite."""
    clauses: list[str] = []
    params: list[Any] = []
    if body_id is not None:
        clauses.append("body_id = ?")
        params.append(body_id)
    if max_slope_deg is not None:
        clauses.append("(terrain_slope_deg IS NULL OR terrain_slope_deg <= ?)")
        params.append(float(max_slope_deg))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.conn.execute(
        f"SELECT body_id, lat_deg, lon_deg, scanned_tick, noise_sigma, grades, "
        f"terrain_slope_deg, boulder_hazard, horizon_sun_mask, co2_atm_available "
        f"FROM geoscan_cells {where}",
        params,
    ).fetchall()

    # Keep freshest scan per (body_id, lat_deg, lon_deg)
    latest_by_coord: dict[tuple[str, float, float], dict[str, Any]] = {}
    for r in rows:
        key = (str(r["body_id"]), float(r["lat_deg"]), float(r["lon_deg"]))
        prev = latest_by_coord.get(key)
        if prev is not None and int(r["scanned_tick"]) <= int(prev["scanned_tick"]):
            continue
        grades = json.loads(r["grades"]) if r["grades"] else {}
        cell = {
            "body_id": r["body_id"],
            "lat_deg": float(r["lat_deg"]),
            "lon_deg": float(r["lon_deg"]),
            "scanned_tick": int(r["scanned_tick"]),
            "noise_sigma": float(r["noise_sigma"]) if r["noise_sigma"] is not None else None,
            "grades": grades,
            "terrain_slope_deg": float(r["terrain_slope_deg"]) if r["terrain_slope_deg"] is not None else None,
            "boulder_hazard": float(r["boulder_hazard"]) if r["boulder_hazard"] is not None else None,
            "horizon_sun_mask": float(r["horizon_sun_mask"]) if r["horizon_sun_mask"] is not None else None,
            "co2_atm_available": bool(r["co2_atm_available"]) if r["co2_atm_available"] is not None else None,
        }
        cell["score"] = score_geoscan_cell(cell, commodity=commodity)
        latest_by_coord[key] = cell

    ranked = sorted(latest_by_coord.values(), key=lambda c: (-c["score"], -c["scanned_tick"]))
    return ranked[: max(1, int(limit))]


def fleet_health_matrix(db: GroundDB) -> dict[str, Any]:
    """Build fleet health, link-tier, thermal, and fault matrix from SQLite."""
    world = build_world(db)
    # Latest per-assembly telemetry row from `assembly_telemetry`
    rows = db.conn.execute(
        "SELECT a.* FROM assembly_telemetry a "
        "JOIN (SELECT assembly_id, MAX(tick) AS max_tick FROM assembly_telemetry GROUP BY assembly_id) m "
        "ON a.assembly_id = m.assembly_id AND a.tick = m.max_tick "
        "ORDER BY a.assembly_id"
    ).fetchall()
    telem_by_id = {str(r["assembly_id"]): r for r in rows}

    all_ids = sorted(set(world.assemblies) | set(telem_by_id))
    assemblies: list[dict[str, Any]] = []
    counts = {
        "total": len(all_ids),
        "in_transit": 0,
        "high_gain_pass": 0,
        "low_rate_beacon": 0,
        "occluded_blackout": 0,
        "faulted": 0,
        "thermal_alerts": 0,
        "low_health": 0,
    }

    for aid in all_ids:
        wv = world.assemblies.get(aid)
        tr = telem_by_id.get(aid)
        raw_t = json.loads(tr["data"]) if (tr and tr["data"]) else {}

        label = (tr["label"] if tr and tr["label"] else None) or (wv.label if wv else None)
        node_id = (tr["node_id"] if tr and tr["node_id"] else None) or (wv.node_id if wv else None)
        in_transit = bool(tr["in_transit"]) if (tr and tr["in_transit"] is not None) else (wv.in_transit if wv else False)
        link_tier = (tr["link_tier"] if tr and tr["link_tier"] else None) or (wv.link_tier if wv else None)
        health = float(tr["health"]) if (tr and tr["health"] is not None) else (wv.health if wv else None)
        battery_kwh = float(tr["battery_kwh"]) if (tr and tr["battery_kwh"] is not None) else None
        fuel_t = float(tr["fuel_t"]) if (tr and tr["fuel_t"] is not None) else (wv.fuel_total_t if wv else None)
        power_ratio = float(tr["power_ratio"]) if (tr and tr["power_ratio"] is not None) else None
        bus_temp_k = float(tr["bus_temp_k"]) if (tr and tr["bus_temp_k"] is not None) else None
        has_fault = bool(tr["has_fault"]) if (tr and tr["has_fault"] is not None) else False
        next_pass_tick = int(tr["next_pass_tick"]) if (tr and tr["next_pass_tick"] is not None) else None
        thermal_status = classify_thermal_status(bus_temp_k)

        if in_transit:
            counts["in_transit"] += 1
        if link_tier in counts:
            counts[link_tier] += 1
        if has_fault:
            counts["faulted"] += 1
        if thermal_status in ("freeze", "cold_derate", "thermal_throttle", "thermal_runaway"):
            counts["thermal_alerts"] += 1
        if health is not None and health < 0.80:
            counts["low_health"] += 1

        assemblies.append(
            {
                "assembly_id": aid,
                "label": label,
                "node_id": node_id,
                "in_transit": in_transit,
                "link_tier": link_tier,
                "health": round(health, 4) if health is not None else None,
                "health_bucket": raw_t.get("health_bucket"),
                "battery_kwh": round(battery_kwh, 2) if battery_kwh is not None else None,
                "fuel_t": round(fuel_t, 4) if fuel_t is not None else None,
                "power_ratio": round(power_ratio, 4) if power_ratio is not None else None,
                "bus_temp_k": round(bus_temp_k, 2) if bus_temp_k is not None else None,
                "thermal_status": thermal_status,
                "has_fault": has_fault,
                "next_pass_tick": next_pass_tick,
                "telem_tick": int(tr["tick"]) if tr else None,
            }
        )

    return {
        "tick": world.tick,
        "summary": counts,
        "assemblies": assemblies,
    }


def build_dashboard(db: GroundDB, catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a complete local-only ($0 DSN) operational dashboard from SQLite."""
    world = build_world(db)
    epoch, last_seq = db.cursor()
    packet_counts = db.counts()

    gaps_count = int(db.conn.execute("SELECT COUNT(*) FROM gaps").fetchone()[0])
    epochs_count = int(db.conn.execute("SELECT COUNT(*) FROM epochs").fetchone()[0])
    outbox_pending = int(
        db.conn.execute("SELECT COUNT(*) FROM outbox WHERE status IN ('planned', 'queued', 'ambiguous')").fetchone()[0]
    )

    # Latest weather row (preferring home spaceport)
    weather = world.weather
    if weather is None:
        wrow = db.conn.execute("SELECT * FROM weather ORDER BY tick DESC LIMIT 1").fetchone()
        if wrow:
            weather = dict(wrow)

    fleet = fleet_health_matrix(db)
    finance = nev_report(db)
    macro = analyze_macro_curves(db)
    orderbook = orderbook_summary(db)
    open_rfps = list_open_rfps(db, current_tick=world.tick)

    # Active transits from latest state snapshot + command queue from commands_queued
    snap = db.latest_state_snapshot() or {}
    snap_transits = snap.get("transits") or []
    queued_rows = db.conn.execute(
        "SELECT command_id, target_node, queued_tick, queued_for_pass_tick, execute_tick "
        "FROM commands_queued ORDER BY queued_tick DESC LIMIT 20"
    ).fetchall()
    queued_commands = [dict(r) for r in queued_rows]

    # Recent fills
    fill_rows = db.conn.execute(
        "SELECT id, tick, node_id, commodity, buyer_id, seller_id, price, quantity "
        "FROM order_fills ORDER BY tick DESC LIMIT 10"
    ).fetchall()
    recent_fills = [dict(r) for r in fill_rows]

    # Recon: geoscan cells & assays
    geoscan_count = int(db.conn.execute("SELECT COUNT(*) FROM geoscan_cells").fetchone()[0])
    top_sites = top_geoscan_sites(db, limit=8)
    assays_count = int(db.conn.execute("SELECT COUNT(*) FROM assays").fetchone()[0])
    assay_rows = db.conn.execute(
        "SELECT tick, node_id, survey_level, direct_survey, revealed_deposits, discovered_quirk "
        "FROM assays ORDER BY tick DESC, seq DESC LIMIT 8"
    ).fetchall()
    recent_assays = [
        {
            "tick": int(r["tick"]),
            "node_id": r["node_id"],
            "survey_level": r["survey_level"],
            "direct_survey": bool(r["direct_survey"]) if r["direct_survey"] is not None else None,
            "revealed_deposits": json.loads(r["revealed_deposits"]) if r["revealed_deposits"] else {},
            "discovered_quirk": r["discovered_quirk"],
        }
        for r in assay_rows
    ]

    # Flights
    flight_total = int(db.conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0])
    flight_success = int(db.conn.execute("SELECT COUNT(*) FROM flights WHERE outcome='success'").fetchone()[0])
    flight_rows = db.conn.execute(
        "SELECT id, tick, assembly_id, phase, outcome, from_node, to_node, diagnostic, "
        "flight_time_s, peak_q_pa, peak_g_load, booster_recovered, propellant_remaining_t "
        "FROM flights ORDER BY tick DESC LIMIT 10"
    ).fetchall()
    recent_flights = [
        {
            **dict(r),
            "booster_recovered": bool(r["booster_recovered"]) if r["booster_recovered"] is not None else None,
        }
        for r in flight_rows
    ]

    # Events & DMs
    event_rows = db.conn.execute(
        "SELECT tick, severity, category, message FROM events ORDER BY tick DESC, seq DESC LIMIT 15"
    ).fetchall()
    recent_events = [dict(r) for r in event_rows]
    dm_rows = db.conn.execute(
        "SELECT id, tick, sender_id, recipient_id, topic, body FROM dms ORDER BY tick DESC LIMIT 10"
    ).fetchall()
    recent_dms = [dict(r) for r in dm_rows]

    # Top RFP opportunities (highest ceiling among open RFPs)
    top_rfps = sorted(
        open_rfps,
        key=lambda r: -float(r.get("ceiling_payout", r.get("max_payout", r.get("payout_ceiling", 0.0))) or 0.0),
    )[:5]

    return {
        "generated_at_wall": round(time.time(), 2),
        "dsn_cost_usd": 0.0,
        "meta": {
            "tick": world.tick,
            "company_id": world.company_id,
            "home_spaceport_id": world.home_spaceport_id,
            "stream_epoch": epoch,
            "last_seq": last_seq,
            "ingest_age_s": round(world.ingest_age_s, 2) if world.ingest_age_s is not None else None,
            "stale": world.stale,
            "snapshot_tick": world.snapshot_tick,
            "pulse_tick": world.pulse_tick,
            "packet_counts": packet_counts,
            "gaps_count": gaps_count,
            "epoch_resets_count": epochs_count,
            "outbox_pending": outbox_pending,
            "catalog_nodes_count": len(catalog.get("nodes", [])) if isinstance(catalog, dict) else None,
        },
        "finance": finance,
        "weather": weather,
        "fleet": fleet,
        "operations": {
            "in_transit_count": fleet["summary"]["in_transit"],
            "active_transits": snap_transits,
            "command_queue_len": world.command_queue_len if world.command_queue_len is not None else len(queued_commands),
            "queued_commands": queued_commands,
        },
        "markets": {
            "macro": macro,
            "orderbook": orderbook,
            "recent_fills": recent_fills,
        },
        "rfps": {
            "open_count": len(open_rfps),
            "top_opportunities": top_rfps,
        },
        "recon": {
            "geoscan_cell_count": geoscan_count,
            "top_geoscan_sites": top_sites,
            "assays_count": assays_count,
            "recent_assays": recent_assays,
        },
        "flights": {
            "total_count": flight_total,
            "success_count": flight_success,
            "failure_count": flight_total - flight_success,
            "recent_flights": recent_flights,
        },
        "comms": {
            "recent_events": recent_events,
            "recent_dms": recent_dms,
        },
    }


def _fmt_usd(v: float | None) -> str:
    if v is None:
        return "n/a"
    return f"${v:,.0f}"


def format_dashboard_text(report: dict[str, Any]) -> str:
    """Render a concise human-readable terminal summary of `build_dashboard()`."""
    m = report.get("meta") or {}
    f = report.get("finance") or {}
    w = report.get("weather") or {}
    fl = report.get("fleet") or {}
    fs = fl.get("summary") or {}
    ops = report.get("operations") or {}
    mk = report.get("markets") or {}
    macro = mk.get("macro") or {}
    ob = mk.get("orderbook") or {}
    rfps = report.get("rfps") or {}
    recon = report.get("recon") or {}
    flights = report.get("flights") or {}
    comms = report.get("comms") or {}

    lines: list[str] = []
    age = f"{m['ingest_age_s']:.1f}s" if m.get("ingest_age_s") is not None else "never"
    stale_tag = " [STALE]" if m.get("stale") else " [LIVE]"
    lines.append(
        f"=== Ground Segment Dashboard | tick={m.get('tick')} | company={m.get('company_id')} "
        f"| port={m.get('home_spaceport_id')} | cursor=({m.get('stream_epoch')},{m.get('last_seq')}) "
        f"| age={age}{stale_tag} ==="
    )

    rank_str = (
        f"#{f['leaderboard_rank']}/{f.get('leaderboard_total_companies') or '?'}"
        if f.get("leaderboard_rank") is not None
        else "n/a"
    )
    lines.append(
        f"FINANCE : cash={_fmt_usd(f.get('cash_usd'))}  debt={_fmt_usd(f.get('credit_debt_usd'))}  "
        f"NEV={_fmt_usd(f.get('leaderboard_nev'))} (rank {rank_str}, delta={_fmt_usd(f.get('nev_delta'))})  "
        f"beamed={_fmt_usd(f.get('beamed_power_revenue_usd'))}  compute={_fmt_usd(f.get('orbital_compute_revenue_usd'))}"
    )

    if w:
        lines.append(
            f"WEATHER : {w.get('spaceport_id')} clearance={w.get('clearance')}  "
            f"shear={w.get('wind_shear_ms')} m/s  clouds={w.get('cloud_cover')}  "
            f"lightning={w.get('lightning_risk')}  clear_eta={w.get('next_clear_eta_ticks')}t"
        )
    else:
        lines.append("WEATHER : no telemetry yet")

    lines.append(
        f"FLEET   : total={fs.get('total', 0)}  transit={fs.get('in_transit', 0)}  "
        f"tier(HG/LR/BO)={fs.get('high_gain_pass', 0)}/{fs.get('low_rate_beacon', 0)}/{fs.get('occluded_blackout', 0)}  "
        f"faults={fs.get('faulted', 0)}  thermal_alerts={fs.get('thermal_alerts', 0)}  "
        f"cmd_queue={ops.get('command_queue_len', 0)}"
    )
    for a in (fl.get("assemblies") or [])[:8]:
        t_str = f"{a['bus_temp_k']:.0f}K({a['thermal_status']})" if a.get("bus_temp_k") is not None else "n/a"
        h_str = f"{a['health']*100:.0f}%" if a.get("health") is not None else "n/a"
        flag = " [FAULT]" if a.get("has_fault") else ""
        lines.append(
            f"  - {a['assembly_id']} ({a.get('label') or '-'}) @ {a.get('node_id')} "
            f"tier={a.get('link_tier')} hp={h_str} temp={t_str} fuel={a.get('fuel_t')}t{flag}"
        )

    curves = macro.get("curves") or {}
    if curves:
        c_parts = [
            f"{k}={_fmt_usd(v.get('clearing_price_usd'))}({v.get('saturation_ratio', 0)*100:.0f}%)"
            for k, v in curves.items()
        ]
        lines.append(f"MARKETS : macro[{', '.join(c_parts)}] | orderbook={ob.get('total_resting_orders', 0)} orders, {ob.get('total_recent_trades', 0)} trades")
    else:
        lines.append(f"MARKETS : macro=n/a | orderbook={ob.get('total_resting_orders', 0)} orders")

    top_rfps = rfps.get("top_opportunities") or []
    rfp_hint = ""
    if top_rfps:
        r0 = top_rfps[0]
        rfp_hint = f" (top: {r0.get('rfp_id') or r0.get('id')} ceiling={_fmt_usd(r0.get('ceiling_payout') or r0.get('max_payout'))})"
    lines.append(f"RFPS    : open={rfps.get('open_count', 0)}{rfp_hint}")

    sites = recon.get("top_geoscan_sites") or []
    site_hint = ""
    if sites:
        s0 = sites[0]
        site_hint = f" (best: {s0['body_id']} {s0['lat_deg']:.1f},{s0['lon_deg']:.1f} score={s0['score']})"
    lines.append(f"RECON   : geoscans={recon.get('geoscan_cell_count', 0)} cells, assays={recon.get('assays_count', 0)}{site_hint}")

    lines.append(
        f"FLIGHTS : total={flights.get('total_count', 0)}  ok={flights.get('success_count', 0)}  "
        f"fail={flights.get('failure_count', 0)}"
    )
    for flt in (flights.get("recent_flights") or [])[:3]:
        lines.append(f"  - [{flt.get('outcome')}] t={flt.get('tick')} {flt.get('assembly_id')} {flt.get('phase')} {flt.get('from_node')}->{flt.get('to_node')}")

    evts = comms.get("recent_events") or []
    dms = comms.get("recent_dms") or []
    lines.append(f"COMMS   : recent_events={len(evts)}  recent_dms={len(dms)}")
    for e in evts[:3]:
        lines.append(f"  - [{e.get('severity')}/{e.get('category')}] t={e.get('tick')}: {e.get('message')}")
    for dm in dms[:2]:
        lines.append(f"  - [DM from {dm.get('sender_id')}] t={dm.get('tick')} ({dm.get('topic')}): {dm.get('body')}")

    return "\n".join(lines)
