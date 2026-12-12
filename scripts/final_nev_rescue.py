#!/usr/bin/env python3
"""Final NEV Rescue Planner & One-Command Gated Executor (~3:00 PM PT / t5760).

Strictly read-only (`file:...?mode=ro`, `$0` DSN, zero DB mutations) in default `--dry-run` mode.
In `--live --i-understand-live --stage prep|launch|repair` mode, routes 100% of mutations strictly
through `groundseg.daemon.control.Dispatcher` + Navasini/Karan's `ApprovalGate`.

Compares three legal NEV strategies for remaining ticks before `target_tick` (default `5760`):
  (A) Reused Stage-1 Starter Lifter (`earth_jiuquan -> leo_return`) carrying `2.0 t avionics`
      + `9.5 t structural_parts` (`11.5 t <= 13.5 t` cap) to repair alive LEO solar sats
      (`asm-41201/41250/41261/41281` + `asm-39851` if `health > 0.05`) to 100%.
  (B) Pure Venture Credit debt paydown (`repay_credit`, avoiding `0.00015/tick` interest).
  (C) Waiting for a P2P `avionics` orderbook fill at `leo_return`.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg import actions as A
from groundseg.approval import ApprovalGate
from groundseg.astro.azimuth import solve_azimuth
from groundseg.daemon.control import (
    Dispatcher,
    estimate_spot_buy_cost,
    load_catalog,
)
from groundseg.db import GroundDB
from groundseg.strategy.revenue import CREDIT_INTEREST_PER_TICK
from groundseg.twin.vehicle import VehicleModel

RESCUE_BLUEPRINT_ID = "bp_starter_lifter_mk1"
RESCUE_LABEL = "albion-nev-rescue-1"
ASCENT_PROGRAM_ID = "gnc-38384"
BOOSTER_PROGRAM_ID = "gnc-41202"
LEO_SOLAR_SATS = ("asm-41201", "asm-41250", "asm-41261", "asm-41281")
LEO_SHIPYARD_ID = "asm-39851"
DEFAULT_CARGO_AVIONICS_T = 2.0
DEFAULT_CARGO_PARTS_T = 9.5
BOOSTER_S1_REUSE_DISCOUNT = 0.62
DEFAULT_S_PER_TICK = 2.50


def open_readonly_db(db_path: Path | str) -> sqlite3.Connection:
    p = Path(db_path).resolve()
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _node_inv(inventories: dict[str, Any], node_id: str) -> dict[str, float]:
    raw = inventories.get(node_id) or {}
    if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
        raw = raw["items"]
    return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))}


def _measure_s_per_tick(conn: sqlite3.Connection) -> float:
    rows = conn.execute(
        "SELECT tick, received_at FROM packets WHERE kind='telemetry_pulse' ORDER BY tick DESC, seq DESC LIMIT 20"
    ).fetchall()
    if len(rows) >= 2:
        dt_t = int(rows[0]["tick"]) - int(rows[-1]["tick"])
        dt_s = float(rows[0]["received_at"]) - float(rows[-1]["received_at"])
        if dt_t > 0 and 0.2 <= (dt_s / dt_t) <= 30.0:
            return round(dt_s / dt_t, 3)
    return DEFAULT_S_PER_TICK


def _trailing_solar_rate(conn: sqlite3.Connection, latest_tick: int) -> float:
    rows = conn.execute(
        "SELECT tick, beamed_power_revenue_usd FROM telemetry_pulses WHERE tick >= ? ORDER BY tick ASC, seq ASC",
        (max(0, latest_tick - 25),),
    ).fetchall()
    if len(rows) >= 2:
        dt = int(rows[-1]["tick"]) - int(rows[0]["tick"])
        if dt > 0 and rows[-1]["beamed_power_revenue_usd"] is not None and rows[0]["beamed_power_revenue_usd"] is not None:
            return round(
                max(0.0, (float(rows[-1]["beamed_power_revenue_usd"]) - float(rows[0]["beamed_power_revenue_usd"])) / dt),
                2,
            )
    return 0.0


def _load_rescue_context(conn: sqlite3.Connection, catalog: dict[str, Any]) -> dict[str, Any]:
    sn_row = conn.execute("SELECT tick, data FROM state_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    snap = json.loads(sn_row["data"]) if sn_row else {}
    snap_tick = int(sn_row["tick"]) if sn_row else 0

    p_row = conn.execute(
        "SELECT tick, cash, credit_debt, beamed_power_revenue_usd FROM telemetry_pulses ORDER BY tick DESC, seq DESC LIMIT 1"
    ).fetchone()
    p_pkt = conn.execute(
        "SELECT data FROM packets WHERE kind='telemetry_pulse' ORDER BY tick DESC, seq DESC LIMIT 1"
    ).fetchone()
    pulse_data = json.loads(p_pkt["data"]) if p_pkt else {}

    pulse_tick = int(p_row["tick"]) if p_row else None
    tick = max([t for t in (pulse_tick, snap_tick) if t is not None], default=0)
    pulse_fresher = pulse_tick is not None and pulse_tick >= snap_tick

    if pulse_fresher and p_row is not None:
        cash = float(p_row["cash"]) if p_row["cash"] is not None else float(snap.get("cash") or 0.0)
        debt = float(p_row["credit_debt"]) if p_row["credit_debt"] is not None else float(snap.get("credit_debt") or 0.0)
    else:
        cash = float(snap.get("cash") or 0.0)
        debt = float(snap.get("credit_debt") or 0.0)

    home_sp = (
        (pulse_data.get("home_spaceport_id") if pulse_fresher else None)
        or snap.get("home_spaceport_id")
        or (snap.get("company") or {}).get("home_spaceport_id")
        or "earth_jiuquan"
    )

    # Merge assembly health (fresher pulse wins!)
    assemblies = dict(snap.get("assemblies") or (snap.get("company") or {}).get("assemblies") or {})
    if pulse_fresher:
        for pa in pulse_data.get("assemblies") or []:
            aid = pa.get("assembly_id")
            if not aid:
                continue
            cur = dict(assemblies.get(aid) or {"assembly_id": aid})
            for k in ("node_id", "health", "bus_temp_k", "in_transit", "label", "fuel_t", "has_fault"):
                if pa.get(k) is not None:
                    cur[k] = pa[k]
            assemblies[aid] = cur

    blueprints = dict(snap.get("blueprints") or (snap.get("company") or {}).get("blueprints") or {})
    inventories = dict(snap.get("inventories") or (snap.get("company") or {}).get("inventories") or {})
    rec_list = snap.get("recovered_boosters") or (snap.get("company") or {}).get("recovered_boosters") or []
    rec_earth_cnt = int((snap.get("company") or {}).get("recovered_boosters_earth") or len(rec_list) or 0)

    m_row = conn.execute("SELECT data FROM market_snapshots WHERE kind='macro' ORDER BY tick DESC LIMIT 1").fetchone()
    macro = json.loads(m_row["data"]) if m_row else {}
    sectors = macro.get("sectors") or (macro.get("macro_economy") or {}).get("sectors") or {}
    beamed_price = float((sectors.get("beamed_energy") or {}).get("clearing_price_usd", 159.0))
    beamed_sat = float((sectors.get("beamed_energy") or {}).get("saturation_ratio", 3.1))

    ob_row = conn.execute("SELECT data FROM market_snapshots WHERE kind='orderbook' ORDER BY tick DESC LIMIT 1").fetchone()
    ob = json.loads(ob_row["data"]) if ob_row else {}
    orders = ob.get("orders") if isinstance(ob, dict) else (ob if isinstance(ob, list) else [])
    leo_avionics_asks = [
        o for o in (orders or [])
        if isinstance(o, dict)
        and o.get("node_id") == "leo_return"
        and o.get("commodity") == "avionics"
        and str(o.get("side") or "").lower() in ("sell", "ask")
        and float(o.get("remaining_qty", o.get("quantity", 0.0)) or 0.0) > 0.0
    ]

    return {
        "tick": tick,
        "cash_usd": round(cash, 2),
        "credit_debt_usd": round(debt, 2),
        "home_spaceport_id": str(home_sp),
        "recovered_boosters_earth": rec_earth_cnt,
        "assemblies": assemblies,
        "blueprints": blueprints,
        "inventories": inventories,
        "beamed_price_mwh": round(beamed_price, 2),
        "beamed_sat": round(beamed_sat, 3),
        "leo_avionics_asks": leo_avionics_asks,
        "s_per_tick": _measure_s_per_tick(conn),
        "trailing_solar_per_tick": _trailing_solar_rate(conn, tick),
    }


def _reused_starter_lifter_cost(catalog: dict[str, Any], bp: dict[str, Any] | None, home_sp: str, has_recovered: bool) -> float:
    mfg_mult = 1.0
    for p in catalog.get("earth_spaceports") or []:
        if isinstance(p, dict) and p.get("id") == home_sp:
            mfg_mult = float(p.get("manufacturing_cost_mult", 1.0))
            break
    raw_import = float((bp or {}).get("import_cost") or 199_088.90)
    full_cost = raw_import * mfg_mult
    if not has_recovered:
        return round(full_cost, 2)
    stages = (bp or {}).get("stages") or []
    if stages and all(isinstance(s, dict) for s in stages):
        s1_dry = float(stages[0].get("dry_mass_t") or 0.0)
        tot_dry = sum(float(s.get("dry_mass_t") or 0.0) for s in stages)
        s1_share = max(0.35, min(0.85, (s1_dry / tot_dry) if tot_dry > 0 else 0.76))
    else:
        s1_share = 0.76
    return round(full_cost * (1.0 - s1_share * BOOSTER_S1_REUSE_DISCOUNT), 2)


def analyze_final_nev_rescue(
    db_path: Path | str,
    catalog: dict[str, Any] | None = None,
    *,
    target_tick: int = 5760,
    cargo_avionics_t: float = DEFAULT_CARGO_AVIONICS_T,
    cargo_parts_t: float = DEFAULT_CARGO_PARTS_T,
    cash_reserve_usd: float = 15_000.0,
) -> dict[str, Any]:
    """Pure read-only (`?mode=ro`) comparison of Options (A) Rescue Lift, (B) Debt Paydown, (C) Wait P2P."""
    cat = catalog if catalog is not None else load_catalog()
    conn = open_readonly_db(db_path)
    try:
        ctx = _load_rescue_context(conn, cat)
    finally:
        conn.close()

    tick = int(ctx["tick"])
    rem_ticks = max(1, int(target_tick) - tick)
    s_per_tick = float(ctx["s_per_tick"])
    rem_minutes = round((rem_ticks * s_per_tick) / 60.0, 1)
    cash = float(ctx["cash_usd"])
    debt = float(ctx["credit_debt_usd"])
    home_sp = ctx["home_spaceport_id"]
    beamed_p = float(ctx["beamed_price_mwh"])

    bp = ctx["blueprints"].get(RESCUE_BLUEPRINT_ID)
    has_booster = int(ctx["recovered_boosters_earth"]) > 0
    lifter_build_usd = _reused_starter_lifter_cost(cat, bp, home_sp, has_booster)

    # Exact propellant order via VehicleModel (minus on-hand home spaceport propellants)
    if bp:
        prop_need = VehicleModel.from_blueprint(bp).propellant_order(1.0)
    else:
        prop_need = {"lox": 414.07, "lch4": 90.2, "lh2": 15.73}
    sp_inv = _node_inv(ctx["inventories"], home_sp)
    prop_buy_qty: dict[str, float] = {}
    fuel_cost_usd = 0.0
    for com, need_t in sorted(prop_need.items()):
        deficit = max(0.0, float(need_t) - sp_inv.get(com, 0.0))
        if deficit > 0.01:
            q = math.ceil(deficit * 1.002 * 100) / 100
            prop_buy_qty[com] = q
            fuel_cost_usd += estimate_spot_buy_cost(cat, home_sp, com, q)
    fuel_cost_usd = round(fuel_cost_usd, 2)

    av_cost_usd = round(estimate_spot_buy_cost(cat, home_sp, "avionics", float(cargo_avionics_t)), 2)
    parts_cost_usd = round(estimate_spot_buy_cost(cat, home_sp, "structural_parts", float(cargo_parts_t)), 2)
    cargo_cost_usd = round(av_cost_usd + parts_cost_usd, 2)
    total_launch_cash_usd = round(lifter_build_usd + fuel_cost_usd + cargo_cost_usd, 2)

    shortfall_usd = round(max(0.0, total_launch_cash_usd - cash), 2)
    net_cash_rate = float(ctx["trailing_solar_per_tick"])
    if shortfall_usd <= 1e-6:
        eta_ticks: int | None = 0
        eta_minutes: float | None = 0.0
        eta_note = "READY NOW — liquid cash clears total launch threshold"
    elif net_cash_rate > 1.0:
        eta_ticks = int(math.ceil(shortfall_usd / net_cash_rate))
        eta_minutes = round((eta_ticks * s_per_tick) / 60.0, 1)
        eta_note = f"~{eta_ticks} ticks (~{eta_minutes:.1f} min) at trailing ${net_cash_rate:,.1f}/tick"
    else:
        eta_ticks = None
        eta_minutes = None
        eta_note = f"NEEDS ${shortfall_usd:,.0f} bridge (P2P sale or credit draw; trailing solar currently ${net_cash_rate:.1f}/tick)"

    # Inspect alive vs wrecked LEO assets for exact Option A NEV impact
    alive_solar: list[dict[str, Any]] = []
    for aid in LEO_SOLAR_SATS:
        a = ctx["assemblies"].get(aid) or {}
        hp = float(a.get("health") if a.get("health") is not None else 0.42)
        cb = float(a.get("cost_basis") or 106_680.0)
        if hp > 0.05:
            alive_solar.append({"assembly_id": aid, "health": round(hp, 4), "cost_basis": cb})

    yard = ctx["assemblies"].get(LEO_SHIPYARD_ID) or {}
    yard_hp = float(yard.get("health") if yard.get("health") is not None else 0.05)
    yard_repairable = yard_hp > 0.0501
    yard_cb = float(yard.get("cost_basis") or 105_840.0)

    # Option (A) NEV Delta over remaining ticks (post-launch transit + repair ~ 6 ticks)
    active_ticks_a = max(1, rem_ticks - 6)
    # Single-TX bp-40419 LEO sat beams 0.420 * 8.64 * 0.62 * 0.66 = 1.485 MWh/tick at 100% health
    mwh_per_sat_tick = 0.420 * 8.64 * 0.62 * 0.66
    restored_solar_rev_a = round(len(alive_solar) * mwh_per_sat_tick * beamed_p * active_ticks_a, 2)
    # Infrastructure NEV appraisal recovery (health -> 1.00 * 1.10x off-Earth active multiplier)
    appraisal_gain_a = sum(s["cost_basis"] * max(0.0, 1.0 - s["health"]) * 1.10 for s in alive_solar)
    if yard_repairable:
        appraisal_gain_a += yard_cb * max(0.0, 1.0 - yard_hp) * 1.10
    appraisal_gain_a = round(appraisal_gain_a, 2)
    # Salvage/asset value retained from newly built Starter Lifter (0.80x salvage + recovered S1) + leftover LEO cargo
    retained_vehicle_nev = round(lifter_build_usd * 0.80, 2)
    # Cargo consumed by repairs (approx 0.17t av + 0.95t parts per 25% increment * 3 increments * alive sats)
    av_used = min(float(cargo_avionics_t), len(alive_solar) * 0.51 + (0.20 if yard_repairable else 0.0))
    parts_used = min(float(cargo_parts_t), len(alive_solar) * 2.85 + (1.14 if yard_repairable else 0.0))
    leftover_cargo_nev = round(
        max(0.0, float(cargo_avionics_t) - av_used) * 30_000.0 * 0.85
        + max(0.0, float(cargo_parts_t) - parts_used) * 3_570.0 * 0.85,
        2,
    )
    nev_delta_a = round(
        restored_solar_rev_a + appraisal_gain_a + retained_vehicle_nev + leftover_cargo_nev - total_launch_cash_usd,
        2,
    )
    roi_a = round(nev_delta_a / max(1.0, total_launch_cash_usd), 3)

    # Option (B) Pure Venture Credit Debt Paydown
    repay_amt_b = round(max(0.0, min(debt, cash - float(cash_reserve_usd))), 2)
    interest_saved_b = round(repay_amt_b * CREDIT_INTEREST_PER_TICK * rem_ticks, 2)
    # Opportunity cost: cash -> debt reduction is NEV-neutral on principal, positive on interest avoided
    nev_delta_b = interest_saved_b
    roi_b = round(interest_saved_b / max(1.0, repay_amt_b), 4)

    # Option (C) Wait for P2P Avionics Fill at leo_return
    leo_asks_n = len(ctx["leo_avionics_asks"])
    if leo_asks_n > 0:
        best_av_p = min(float(o.get("limit_price", 38_000.0)) for o in ctx["leo_avionics_asks"])
        p2p_av_cost = round(2.0 * best_av_p * 1.005, 2)
        p2p_fill_prob = 0.85
        wait_delay_t = 4
    else:
        p2p_av_cost = round(2.0 * 38_000.0, 2)
        p2p_fill_prob = 0.15  # Previous $26.6k bid expired unfilled after ~300 ticks
        wait_delay_t = 250
    c_active_ticks = max(0, rem_ticks - wait_delay_t)
    c_if_filled_nev = round(
        len(alive_solar) * mwh_per_sat_tick * beamed_p * c_active_ticks + appraisal_gain_a - p2p_av_cost,
        2,
    )
    nev_delta_c = round(p2p_fill_prob * c_if_filled_nev, 2)

    options = [
        {
            "option": "A",
            "name": "Reused Stage-1 Starter Lifter Rescue (earth_jiuquan -> leo_return)",
            "cash_needed_usd": total_launch_cash_usd,
            "cash_shortfall_usd": shortfall_usd,
            "eta_ticks": eta_ticks,
            "eta_minutes": eta_minutes,
            "eta_note": eta_note,
            "expected_nev_delta_usd": nev_delta_a,
            "roi_ratio": roi_a,
            "breakdown": {
                "lifter_build_usd": lifter_build_usd,
                "recovered_boosters_earth": ctx["recovered_boosters_earth"],
                "fuel_cost_usd": fuel_cost_usd,
                "propellant_buy_t": prop_buy_qty,
                "avionics_cargo_t": float(cargo_avionics_t),
                "avionics_cost_usd": av_cost_usd,
                "parts_cargo_t": float(cargo_parts_t),
                "parts_cost_usd": parts_cost_usd,
                "alive_solar_sats": alive_solar,
                "shipyard_asm_39851_hp": round(yard_hp, 4),
                "shipyard_repairable": yard_repairable,
                "restored_solar_rev_usd": restored_solar_rev_a,
                "appraisal_gain_usd": appraisal_gain_a,
                "retained_vehicle_nev_usd": retained_vehicle_nev,
            },
        },
        {
            "option": "B",
            "name": "Pure Venture Credit Debt Paydown",
            "cash_needed_usd": repay_amt_b,
            "cash_shortfall_usd": 0.0,
            "eta_ticks": 0,
            "eta_minutes": 0.0,
            "eta_note": "IMMEDIATE — risk-free debt interest reduction",
            "expected_nev_delta_usd": nev_delta_b,
            "roi_ratio": roi_b,
            "breakdown": {
                "repay_amount_usd": repay_amt_b,
                "interest_rate_per_tick": CREDIT_INTEREST_PER_TICK,
                "interest_saved_usd": interest_saved_b,
            },
        },
        {
            "option": "C",
            "name": "Wait for P2P Avionics Fill at leo_return",
            "cash_needed_usd": p2p_av_cost,
            "cash_shortfall_usd": round(max(0.0, p2p_av_cost - cash), 2),
            "eta_ticks": wait_delay_t if leo_asks_n > 0 else None,
            "eta_minutes": round((wait_delay_t * s_per_tick) / 60.0, 1) if leo_asks_n > 0 else None,
            "eta_note": (
                f"{leo_asks_n} LEO avionics seller(s) live now"
                if leo_asks_n > 0
                else "0 LEO avionics sellers on book (prior $26.6k bid expired unfilled t4849)"
            ),
            "expected_nev_delta_usd": nev_delta_c,
            "roi_ratio": round(nev_delta_c / max(1.0, p2p_av_cost), 3),
            "breakdown": {
                "leo_avionics_sellers": leo_asks_n,
                "fill_probability": p2p_fill_prob,
                "nev_if_filled_usd": c_if_filled_nev,
            },
        },
    ]
    options_ranked = sorted(options, key=lambda x: -float(x["expected_nev_delta_usd"]))

    return {
        "tick": tick,
        "target_tick": int(target_tick),
        "remaining_ticks": rem_ticks,
        "remaining_minutes": rem_minutes,
        "s_per_tick": s_per_tick,
        "home_spaceport_id": home_sp,
        "cash_usd": cash,
        "credit_debt_usd": debt,
        "beamed_energy_price_mwh": beamed_p,
        "beamed_energy_saturation": ctx["beamed_sat"],
        "trailing_solar_per_tick": ctx["trailing_solar_per_tick"],
        "recommended_option": options_ranked[0]["option"],
        "options": options,
        "options_ranked": options_ranked,
    }


# --------------------------------------------------------------------------- Gated Stage Execution (Dispatcher + ApprovalGate)
def build_stage_batches(
    analysis: dict[str, Any],
    conn: sqlite3.Connection,
    catalog: dict[str, Any],
    *,
    stage: str,
    assembly_id: str | None = None,
) -> list[dict[str, Any]]:
    """Build validated action batches for `--stage prep|launch|repair`."""
    ctx = _load_rescue_context(conn, catalog)
    home_sp = ctx["home_spaceport_id"]
    opt_a = next(o for o in analysis["options"] if o["option"] == "A")
    bd = opt_a["breakdown"]
    batches: list[dict[str, Any]] = []

    if stage == "prep":
        build_act = A.build_assembly(RESCUE_BLUEPRINT_ID, home_sp, label=RESCUE_LABEL)
        batches.append({
            "scope": f"final_nev_rescue:prep_build:{RESCUE_LABEL}",
            "intent": f"build reused Stage-1 Starter Lifter {RESCUE_LABEL} at {home_sp} (est ${bd['lifter_build_usd']:,.0f})",
            "estimated_usd": float(bd["lifter_build_usd"]),
            "actions": [build_act],
        })
        spot_acts: list[dict[str, Any]] = []
        for com, qty in sorted((bd["propellant_buy_t"] or {}).items()):
            spot_acts += A.spot_buy_split("earth", com, float(qty))
        spot_acts += A.spot_buy_split("earth", "avionics", float(bd["avionics_cargo_t"]))
        spot_acts += A.spot_buy_split("earth", "structural_parts", float(bd["parts_cargo_t"]))
        spot_cost = round(float(bd["fuel_cost_usd"]) + float(bd["avionics_cost_usd"]) + float(bd["parts_cost_usd"]), 2)
        if spot_acts:
            batches.append({
                "scope": f"final_nev_rescue:prep_spot:{RESCUE_LABEL}",
                "intent": f"buy rescue propellant + 2.0t avionics + 9.5t parts at {home_sp} (est ${spot_cost:,.0f})",
                "estimated_usd": spot_cost,
                "actions": spot_acts,
            })
        return batches

    if stage == "launch":
        aid = assembly_id
        if not aid:
            for k, a in sorted(ctx["assemblies"].items()):
                if a.get("label") == RESCUE_LABEL and a.get("node_id") == home_sp and not a.get("in_transit"):
                    aid = k
                    break
        if not aid:
            raise ValueError(f"no idle rescue lifter with label {RESCUE_LABEL!r} found at {home_sp} (pass --assembly-id)")

        bp = ctx["blueprints"].get(RESCUE_BLUEPRINT_ID)
        prop_need = VehicleModel.from_blueprint(bp).propellant_order(1.0) if bp else {"lox": 414.07, "lch4": 90.2, "lh2": 15.73}
        prep_acts = [
            A.refuel(aid, **prop_need),
            A.bind_flight_software(aid, "ascent", ASCENT_PROGRAM_ID),
            A.bind_flight_software(aid, "booster_landing", BOOSTER_PROGRAM_ID),
        ]
        batches.append({
            "scope": f"final_nev_rescue:launch_prep:{aid}",
            "intent": f"refuel & bind {ASCENT_PROGRAM_ID}/{BOOSTER_PROGRAM_ID} on {aid}",
            "estimated_usd": 0.0,
            "actions": prep_acts,
        })

        port = next(p for p in catalog["earth_spaceports"] if p["id"] == home_sp)
        dest_oe = next(n for n in catalog["nodes"] if n["id"] == "leo_return")["orbital_elements"]
        az = solve_azimuth(
            port["lat_deg"],
            float(dest_oe["inc_deg"]),
            port["min_azimuth_deg"],
            port["max_azimuth_deg"],
            float(dest_oe["a"]),
        )
        launch_act = A.launch_earth(
            aid,
            "leo_return",
            az.azimuth_deg,
            cargo={
                "avionics": float(bd["avionics_cargo_t"]),
                "structural_parts": float(bd["parts_cargo_t"]),
            },
        )
        batches.append({
            "scope": f"final_nev_rescue:launch:{aid}",
            "intent": f"launch {aid} -> leo_return (az {az.azimuth_deg:.2f}) with 2.0t avionics + 9.5t parts",
            "estimated_usd": 0.0,
            "actions": [launch_act],
        })
        return batches

    if stage == "repair":
        repair_acts: list[dict[str, Any]] = []
        policy_acts: list[dict[str, Any]] = []
        targets = list(LEO_SOLAR_SATS) + [LEO_SHIPYARD_ID]
        for aid in targets:
            a = ctx["assemblies"].get(aid)
            if not isinstance(a, dict) or a.get("in_transit"):
                continue
            hp = float(a.get("health") if a.get("health") is not None else 1.0)
            if 0.05 < hp < 0.99:
                repair_acts.append(A.repair_assembly(aid))
                if aid in LEO_SOLAR_SATS:
                    policy_acts.append(A.set_policy(aid, duty_cycle=1.0, enabled=True))
        if repair_acts:
            batches.append({
                "scope": f"final_nev_rescue:repair:{'+'.join(a['assembly_id'] for a in repair_acts)}",
                "intent": f"repair {len(repair_acts)} alive LEO revenue asset(s) (sats before shipyard)",
                "estimated_usd": 0.0,
                "actions": repair_acts,
            })
        if policy_acts:
            batches.append({
                "scope": f"final_nev_rescue:reenable:{'+'.join(a['assembly_id'] for a in policy_acts)}",
                "intent": f"re-enable duty_cycle=1.0 on {len(policy_acts)} repaired LEO solar sat(s)",
                "estimated_usd": 0.0,
                "actions": policy_acts,
            })
        return batches

    raise ValueError(f"unsupported stage {stage!r}; expected prep, launch, or repair")


def execute_rescue_stage(
    db: GroundDB,
    client: Any,
    batches: list[dict[str, Any]],
    *,
    tick: int,
    live: bool = False,
    approval_gate: ApprovalGate | None = None,
) -> list[dict[str, Any]]:
    """Submit rescue stage batches strictly via `Dispatcher` + Navasini/Karan `ApprovalGate`."""
    dx = Dispatcher(
        db,
        client,
        live=live,
        approval_gate=approval_gate,
        require_human_approval=True,
    )
    out: list[dict[str, Any]] = []
    for b in batches:
        key, status = dx.submit(
            b["scope"],
            b["actions"],
            tick,
            b["intent"],
            estimated_usd=float(b.get("estimated_usd") or 0.0),
        )
        out.append({
            "intent": b["intent"],
            "key": key,
            "status": status,
            "estimated_usd": float(b.get("estimated_usd") or 0.0),
            "action_count": len(b["actions"]),
        })
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Final NEV Rescue Analyzer & Gated Executor (dry-run by default)")
    ap.add_argument("--db", default=str(ROOT / "data" / "groundseg.sqlite3"), help="Path to groundseg SQLite DB")
    ap.add_argument("--target-tick", type=int, default=5760, help="Target judging tick (~3:00 PM PT)")
    ap.add_argument("--stage", choices=("prep", "launch", "repair"), default=None, help="Execution stage for --live")
    ap.add_argument("--assembly-id", default=None, help="Explicit rescue lifter assembly_id for --stage launch")
    ap.add_argument("--live", action="store_true", help="Submit stage via Dispatcher + Navasini/Karan ApprovalGate")
    ap.add_argument("--i-understand-live", action="store_true", help="Required alongside --live")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = ap.parse_args(argv)

    if args.live and not args.i_understand_live:
        print("Refusing live execution without --live --i-understand-live (and Navasini/Karan approval).", file=sys.stderr)
        return 2
    if args.live and not args.stage:
        print("Specify --stage prep|launch|repair alongside --live --i-understand-live.", file=sys.stderr)
        return 2

    cat = load_catalog()
    analysis = analyze_final_nev_rescue(args.db, cat, target_tick=args.target_tick)

    exec_results: list[dict[str, Any]] = []
    stage_preview: list[dict[str, Any]] = []
    if args.stage:
        conn = open_readonly_db(args.db)
        try:
            stage_preview = build_stage_batches(analysis, conn, cat, stage=args.stage, assembly_id=args.assembly_id)
        finally:
            conn.close()
        if args.live:
            from groundseg.client import SpaceRaceClient
            from groundseg.config import load_config

            cfg = load_config()
            db = GroundDB(args.db)
            try:
                client = SpaceRaceClient(cfg, require_human_approval=True)
                exec_results = execute_rescue_stage(db, client, stage_preview, tick=analysis["tick"], live=True)
            finally:
                db.close()

    if args.as_json:
        print(
            json.dumps(
                {
                    "mode": "live" if args.live else "dry_run_readonly",
                    "analysis": analysis,
                    "stage_batches": stage_preview,
                    "execution": exec_results,
                },
                indent=2,
                default=str,
            )
        )
        return 0

    print(f"=== Albion Final NEV Rescue ({'LIVE' if args.live else 'DRY-RUN READ-ONLY'}) @ t{analysis['tick']} -> t{analysis['target_tick']} ===")
    print(
        f"Remaining: {analysis['remaining_ticks']} ticks (~{analysis['remaining_minutes']:.1f} min @ {analysis['s_per_tick']:.2f}s/t) | "
        f"Home: {analysis['home_spaceport_id']}"
    )
    print(
        f"Cash: ${analysis['cash_usd']:,.2f} | Debt: ${analysis['credit_debt_usd']:,.2f} | "
        f"Beamed Solar: ${analysis['beamed_energy_price_mwh']:.2f}/MWh ({analysis['beamed_energy_saturation']:.0%} sat) | "
        f"Trailing Solar: ${analysis['trailing_solar_per_tick']:,.2f}/t"
    )
    print("\nStrategy Comparison (ranked by expected NEV delta):")
    for o in analysis["options_ranked"]:
        print(
            f"  [{o['option']}] {o['name']}\n"
            f"      Cash Needed: ${o['cash_needed_usd']:,.2f} | Shortfall: ${o['cash_shortfall_usd']:,.2f} | "
            f"Exp NEV Delta: ${o['expected_nev_delta_usd']:+,.2f} (ROI {o['roi_ratio']:.2f}x)\n"
            f"      ETA: {o['eta_note']}"
        )
    opt_a_bd = next(o["breakdown"] for o in analysis["options"] if o["option"] == "A")
    print(
        f"\nOption (A) Exact Breakdown ({opt_a_bd['recovered_boosters_earth']} recovered Earth S1 booster(s)):\n"
        f"  Lifter build (-62% S1): ${opt_a_bd['lifter_build_usd']:,.2f} | Fuel: ${opt_a_bd['fuel_cost_usd']:,.2f} | "
        f"Cargo (2.0t av ${opt_a_bd['avionics_cost_usd']:,.0f} + 9.5t parts ${opt_a_bd['parts_cost_usd']:,.0f})\n"
        f"  Alive LEO solar sats: {len(opt_a_bd['alive_solar_sats'])} | "
        f"Shipyard asm-39851 hp={opt_a_bd['shipyard_asm_39851_hp']:.2f} "
        f"({'repairable' if opt_a_bd['shipyard_repairable'] else 'wreck <=0.05'})"
    )
    if exec_results:
        print(f"\nLive Stage '{args.stage}' Results (via Dispatcher + ApprovalGate):")
        for r in exec_results:
            print(f"  - {r['intent']} -> {r['status']} (key={r['key']})")
    else:
        print("\n[DRY-RUN] Zero DB writes & zero live calls. One-command gated stages: --live --i-understand-live --stage prep|launch|repair")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
