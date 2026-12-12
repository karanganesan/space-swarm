#!/usr/bin/env python3
"""Approval-gated Heavy-Lift Beamed-Solar Constellation launcher (`albion-heavy-mk1`).

Use heavy_flight_check.py for the independent, offline twin comparison.
A failed batch can execute partially, so never switch sites or retry on timeout.
Every wave must also pass `wave_gate`: no Kessler collision at the destination
within `KESSLER_LOOKBACK_TICKS`, cash above `--cash-floor`, and beamed_energy at or
above `--min-beamed-price`. If the first wave fails, nothing at all is sent.
Waves are spaced `--pause-ticks` apart so the spaceport LOX AMM can mean-revert.
Strictly routes every live action through `Dispatcher` + `ApprovalGate`.
Default mode is read-only dry-run JSON preview. Pass `--live --i-understand-live`
to execute with an active Navasini/Karan grant.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg import actions as A

ASCENT_ID = "gnc-38384"
BOOSTER_ID = "gnc-41202"
GUARDIAN_ID = "edge-41664"  # t4131 receipt, version e8ed7a35
HEAVY_BP_NAME = "albion-heavy-mk1"
LITE_SAT_BP_NAME = "albion-sbs-lite-1tx"
DEFAULT_CASH_FLOOR_USD = 500_000.0
# Stop launching PowerSats once beamed energy clears below this ($/MWh).
DEFAULT_MIN_BEAMED_PRICE_USD = 135.0
# Ticks to wait between waves so the spaceport's LOX AMM price can mean-revert.
DEFAULT_PAUSE_TICKS = 35
# Refuse a destination that had a Kessler collision within this many ticks
# (t4265-4293: every uncontrolled Albion asset at sso_polar was shattered).
KESSLER_LOOKBACK_TICKS = 500
PEERING_RELAY_FEE = 250.0
PEERING_PAD_FEE = 5000.0

# Exact VehicleModel.from_blueprint(heavy_bp).propellant_order(1.0)
HEAVY_PROP_LOX = 695.54
HEAVY_PROP_LCH4 = 143.0
HEAVY_PROP_LH2 = 31.46

HEAVY_STAGES: list[dict[str, Any]] = [
    {
        "name": "Booster-S1",
        "propellant": "methalox",
        "propellant_mass_t": 650.0,
        "engine_count": 15,
        "thrust_per_engine_kn": 1000.0,
        "nozzle_expansion_ratio": 16.0,
        "reusable": True,
        "dry_mass_t": 0.0,
    },
    {
        "name": "Upper-S2",
        "propellant": "hydrolox",
        "propellant_mass_t": 220.0,
        "engine_count": 3,
        "thrust_per_engine_kn": 700.0,
        "nozzle_expansion_ratio": 80.0,
        "reusable": False,
        "dry_mass_t": 0.0,
    },
]
HEAVY_FAIRING: dict[str, Any] = {
    "diameter_m": 6.0,
    "length_m": 16.0,
    "mass_t": 2.2,
    "max_q_pa": 54000.0,
}

ROUTES: dict[str, dict[str, Any]] = {
    "sso_vandenberg": {
        "spaceport": "earth_vandenberg",
        "dest": "sso_polar",
        "azimuth_deg": 189.26,
        "sats_per_launch": 3,
        "est_wave_usd": 790_000.0,
    },
    "sso_saxavord": {
        "spaceport": "earth_saxavord",
        "dest": "sso_polar",
        "azimuth_deg": -15.75,
        "sats_per_launch": 3,
        "est_wave_usd": 775_000.0,
    },
    "leo_jiuquan": {
        "spaceport": "earth_jiuquan",
        "dest": "leo_return",
        "azimuth_deg": 124.73,
        "sats_per_launch": 4,
        "est_wave_usd": 815_000.0,
    },
}


def sector_price(macro: dict | None, sector: str) -> float | None:
    """`clearing_price_usd` of one macro sector from `GET /v1/market/macro`."""
    m = macro or {}
    sectors = (m.get("macro_economy") or {}).get("sectors") or m.get("sectors") or {}
    if isinstance(sectors, list):
        sectors = {str(s.get("sector_id")): s for s in sectors if isinstance(s, dict)}
    price = (sectors.get(sector) or {}).get("clearing_price_usd")
    return float(price) if price is not None else None


def kessler_hits(messages: list[tuple[int, str]], dest: str, since_tick: int) -> list[str]:
    """Kessler collision messages at `dest` on or after `since_tick`."""
    tag = f"at {dest}:"
    return [f"t{t} {m}" for t, m in messages
            if t >= since_tick and "KESSLER" in m.upper() and tag in m]


def db_event_messages(db: Any, since_tick: int) -> list[tuple[int, str]]:
    rows = db.conn.execute(
        "SELECT tick, message FROM events WHERE tick >= ? ORDER BY tick", (int(since_tick),)
    ).fetchall()
    return [(int(t or 0), str(m or "")) for t, m in rows]


def live_event_messages(client: Any) -> list[tuple[int, str]]:
    """The server's free 16-tick event catch-up feed as (tick, message) pairs."""
    feed = client.events() or {}
    out: list[tuple[int, str]] = []
    for e in feed.get("events") or []:
        if isinstance(e, dict):
            out.append((int(e.get("tick") or 0), str(e.get("message") or e.get("summary") or "")))
    return out


def wave_gate(
    *,
    cash: float | None,
    est_wave_usd: float,
    cash_floor: float,
    beamed_price: float | None,
    min_beamed_price: float,
    kessler: list[str],
) -> str | None:
    """Reason a PowerSat wave must not start, or None when every gate passes."""
    if kessler:
        return f"Kessler debris at destination ({len(kessler)} collisions, latest: {kessler[-1][:120]})"
    if cash is None:
        return "cash unknown (no fresh telemetry)"
    if cash - est_wave_usd < cash_floor:
        return f"cash ${cash:,.0f} - wave ${est_wave_usd:,.0f} would break the ${cash_floor:,.0f} floor"
    if beamed_price is None:
        return "beamed_energy clearing price unknown"
    if beamed_price < min_beamed_price:
        return f"beamed_energy clears ${beamed_price:,.2f}/MWh < ${min_beamed_price:,.2f}/MWh stop price"
    return None


def peering_already_set(w: Any, db: Any) -> bool:
    relay, pad = getattr(w, "max_auto_relay_fee", None), getattr(w, "max_auto_pad_fee", None)
    if relay is not None and pad is not None:
        return abs(float(relay) - PEERING_RELAY_FEE) <= 1.0 and abs(float(pad) - PEERING_PAD_FEE) <= 1.0
    row = db.conn.execute(
        "SELECT 1 FROM action_receipts WHERE ok = 1 AND lower(summary) LIKE '%peering%' LIMIT 1"
    ).fetchone()
    return row is not None


def wait_ticks(client: Any, n_ticks: int, label: str) -> None:
    """Block until the server tick advances `n_ticks` (bounded at 3x the nominal wall time)."""
    if n_ticks <= 0:
        return
    health = client.health() or {}
    start = int(health.get("tick") or 0)
    tick_s = float(health.get("tick_ms") or 2500) / 1000.0
    deadline = time.time() + n_ticks * tick_s * 3.0
    print(f"[{label}] pausing {n_ticks} ticks from t{start} so spaceport LOX can mean-revert", flush=True)
    while time.time() < deadline:
        time.sleep(min(10.0, tick_s * 2))
        if int((client.health() or {}).get("tick") or 0) - start >= n_ticks:
            return


def _max_seq(db: Any) -> int:
    row = db.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM action_receipts").fetchone()
    return int(row[0] or 0) if row else 0


def _latest_created(db: Any, like_pat: str, prefix: str) -> str | None:
    row = db.conn.execute(
        "SELECT created_id FROM action_receipts WHERE ok=1 AND summary LIKE ? "
        "AND created_id LIKE ? ORDER BY seq DESC LIMIT 1",
        (f"%{like_pat}%", f"{prefix}%"),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _wait_receipt(
    db: Any,
    *,
    after_seq: int,
    summary_like: str,
    created_prefix: str = "",
    timeout_s: float = 25.0,
) -> dict[str, Any] | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        rows = db.conn.execute(
            "SELECT seq, tick, ok, created_id, summary FROM action_receipts "
            "WHERE seq > ? ORDER BY seq ASC",
            (after_seq,),
        ).fetchall()
        for seq, tick, ok, cid, summary in rows:
            s = str(summary or "")
            if summary_like.lower() in s.lower():
                if not created_prefix or (cid and str(cid).startswith(created_prefix)) or not ok:
                    return {
                        "seq": int(seq),
                        "tick": int(tick),
                        "ok": bool(ok),
                        "created_id": cid,
                        "summary": s,
                    }
        time.sleep(1.0)
    return None


def _wait_arrival(db: Any, assembly_id: str, dest_node: str, timeout_s: float = 25.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        pulse = db.latest_pulse() or {}
        for a in pulse.get("assemblies") or []:
            if a.get("assembly_id") == assembly_id and a.get("node_id") == dest_node and not a.get("in_transit"):
                return True
        time.sleep(1.0)
    return False


def _preflight_preview(args: Any, route_cfg: dict[str, Any]) -> dict[str, Any]:
    """$0 reads (whoami, leaderboard, macro, 16-tick events, local DB events) for the dry run."""
    try:
        from groundseg.client import SpaceRaceClient
        from groundseg.config import load_config
        from groundseg.db import GroundDB

        cfg = load_config()
        client = SpaceRaceClient(cfg)
        who = client.whoami() or {}
        tick = int((client.health() or {}).get("tick") or 0)
        debt = None
        for row in (client.leaderboard() or {}).get("leaderboard") or []:
            score = row.get("score") or {}
            if score.get("company_id") == who.get("company_id"):
                debt = score.get("credit_debt")
        macro = client.market_macro()
        price = sector_price(macro, "beamed_energy")
        since = tick - KESSLER_LOOKBACK_TICKS
        messages = live_event_messages(client)
        if Path(cfg.db_path).exists():
            with closing(GroundDB(cfg.db_path)) as db:
                messages += db_event_messages(db, since)
        hits = kessler_hits(messages, route_cfg["dest"], since)
        cash = who.get("cash_usd")
        reason = wave_gate(cash=cash, est_wave_usd=route_cfg["est_wave_usd"], cash_floor=args.cash_floor,
                           beamed_price=price, min_beamed_price=args.min_beamed_price, kessler=hits)
        return {
            "tick": tick,
            "cash_usd": cash,
            "credit_debt_usd": debt,
            "net_economic_value_usd": who.get("net_economic_value"),
            "beamed_energy_usd_per_mwh": price,
            "orbital_compute_usd_per_pflop_tick": sector_price(macro, "orbital_compute"),
            "kessler_collisions_at_dest": hits,
            "first_wave_gate": reason or "pass",
            "would_launch_first_wave": reason is None,
        }
    except Exception as exc:  # preview must never fail the dry run
        return {"error": f"live preflight unavailable: {exc}"}


def _low_price_action(args: Any, dx: Any, w: Any, macro: dict | None) -> None:
    """Beamed energy is below the stop price: report, and optionally queue an approval-gated repay."""
    compute = sector_price(macro, "orbital_compute")
    print(f"[low-price] orbital_compute clears ${compute or 0:,.2f}/PFLOP-tick; check its saturation "
          "before moving cash into compute sats", flush=True)
    debt = float(w.credit_debt or 0.0)
    surplus = max(0.0, float(w.cash or 0.0) - args.cash_floor)
    amount = round(min(debt, surplus), 2)
    if amount < 10_000.0:
        print(f"[low-price] no surplus to repay (cash above floor ${surplus:,.0f}, debt ${debt:,.0f})", flush=True)
        return
    if not args.repay_surplus:
        print(f"[low-price] suggest repay_credit ${amount:,.0f} (rerun with --repay-surplus to queue it)", flush=True)
        return
    _, st = dx.submit(
        f"heavy_blitz:repay_surplus_t{int(w.tick or 0)}",
        [A.repay_credit(amount)],
        w.tick,
        f"repay ${amount:,.0f} of credit (beamed energy below stop price)",
        0,
        estimated_usd=amount,
    )
    print(f"[low-price] repay_credit ${amount:,.0f}: {st}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approval-gated Heavy-Lift Beamed-Solar Constellation launcher")
    parser.add_argument("--live", action="store_true", help="Submit live via Dispatcher + ApprovalGate")
    parser.add_argument("--i-understand-live", action="store_true", help="Confirm live execution")
    parser.add_argument("--waves", type=int, default=5, help="Number of Heavy launches (3-4 sats each)")
    parser.add_argument("--start-wave", type=int, default=1, help="Starting wave number")
    parser.add_argument("--route", choices=("sso_vandenberg", "sso_saxavord", "leo_jiuquan"), default="sso_vandenberg")
    parser.add_argument("--draw-credit", type=float, default=0.0, help="Venture credit to draw first ($0 to skip)")
    parser.add_argument("--cash-floor", type=float, default=DEFAULT_CASH_FLOOR_USD, help="Minimum liquid cash floor ($)")
    parser.add_argument("--min-beamed-price", type=float, default=DEFAULT_MIN_BEAMED_PRICE_USD,
                        help="Stop launching PowerSats once beamed_energy clears below this $/MWh")
    parser.add_argument("--pause-ticks", type=int, default=DEFAULT_PAUSE_TICKS,
                        help="Ticks to wait between waves for the LOX AMM to mean-revert")
    parser.add_argument("--repay-surplus", action="store_true",
                        help="When beamed_energy is below the stop price, queue repay_credit of cash above the floor")
    parser.add_argument("--preflight", action="store_true",
                        help="Dry run: also read live cash, prices and destination debris ($0 reads)")
    args = parser.parse_args(argv)

    if args.live and not args.i_understand_live:
        parser.error("--live requires --i-understand-live")

    if not 1 <= args.waves <= 7 or not 1 <= args.start_wave:
        parser.error("require 1..7 waves and a positive start wave")
    if not 0 <= args.draw_credit <= 2_500_000 or 0 < args.draw_credit < 50_000:
        parser.error("invalid draw")
    if not math.isfinite(args.cash_floor) or args.cash_floor < DEFAULT_CASH_FLOOR_USD:
        parser.error("invalid or below minimum reserve")
    if not math.isfinite(args.min_beamed_price) or args.min_beamed_price < 0 or not 0 <= args.pause_ticks <= 200:
        parser.error("invalid stop price or pause")
    route_cfg = ROUTES[args.route]
    if not args.live:
        print(json.dumps({
            "mode": "dry_run",
            "route": args.route,
            "route_cfg": route_cfg,
            "fallback_route": None,
            "setup_peering": A.set_peering_policy(250, 5000),
            "payload_t": round(7.8 * route_cfg["sats_per_launch"], 2),
            "credit_fee_usd": round(args.draw_credit * 0.02, 2),
            "estimated_total_usd": args.waves * route_cfg["est_wave_usd"],
            "waves": args.waves,
            "total_sats": args.waves * route_cfg["sats_per_launch"],
            "draw_credit_usd": args.draw_credit,
            "cash_floor_usd": args.cash_floor,
            "min_beamed_price_usd": args.min_beamed_price,
            "pause_ticks": args.pause_ticks,
            **({"preflight": _preflight_preview(args, route_cfg)} if args.preflight else {}),
        }, indent=2))
        return 0

    from groundseg.client import SpaceRaceClient
    from groundseg.config import load_config
    from groundseg.daemon.control import Dispatcher
    from groundseg.daemon.world import build_world
    from groundseg.db import GroundDB
    from groundseg.fsw import registry

    cfg = load_config()
    client = SpaceRaceClient(cfg)

    def gate_for(db: Any, w: Any, rc: dict[str, Any]) -> tuple[str | None, float | None, dict]:
        macro = client.market_macro()
        price = sector_price(macro, "beamed_energy")
        since = int(w.tick or 0) - KESSLER_LOOKBACK_TICKS
        hits = kessler_hits(db_event_messages(db, since) + live_event_messages(client), rc["dest"], since)
        reason = wave_gate(cash=w.cash, est_wave_usd=rc["est_wave_usd"], cash_floor=args.cash_floor,
                           beamed_price=price, min_beamed_price=args.min_beamed_price, kessler=hits)
        return reason, price, macro

    with closing(GroundDB(cfg.db_path)) as db:
        dx = Dispatcher(db, client, live=True)
        pa = registry.get("albion-ascent")
        pb = registry.get("albion-booster")
        pg = registry.get("albion-site-guardian")
        booster_id = _latest_created(db, pb.version_name, "gnc-") or BOOSTER_ID

        # 0. Upload fixed full-duty site_guardian ($0) and immediately rebind all 4 existing LEO solar sats (4x revenue jump!)
        w = build_world(db)
        if w.stale or w.tick is None or w.cash is None or w.credit_debt is None:
            print("HOLD: missing or stale telemetry")
            return 1
        if args.draw_credit and w.credit_debt > 0:
            print("HOLD: active debt, review receipts and rerun without draw")
            return 1
        for wn in range(args.start_wave, args.start_wave + args.waves):
            if _latest_created(db, f"albion-hsbs-{wn}-", "kit-") or any(
                _latest_created(db, f"albion-heavy-{tag}-{wn}", "asm-") for tag in ("sso", "leo")
            ):
                print(f"HOLD: wave {wn} already started, reconcile existing hardware")
                return 1
        # If the first wave cannot fly, send nothing (no guardian upload/rebind, peering or credit).
        reason0, price0, macro0 = gate_for(db, w, route_cfg)
        if reason0:
            print(f"HOLD: not starting wave {args.start_wave}: {reason0}", flush=True)
            if price0 is not None and price0 < args.min_beamed_price:
                _low_price_action(args, dx, w, macro0)
            return 2
        registry.record(db, pg)
        guardian_id = _latest_created(db, pg.version_name, "edge-")
        if not guardian_id:
            seq_g = _max_seq(db)
            _, st_g = dx.submit(
                f"heavy_blitz:upload_{pg.version_name}",
                [pg.upload_action()],
                w.tick,
                f"upload fixed full-duty {pg.version_name} (removes 75% LEO throttle)",
                0,
                estimated_usd=0.0,
            )
            if st_g in ("queued", "deduplicated"):
                rg = _wait_receipt(db, after_seq=seq_g, summary_like=pg.version_name, created_prefix="edge-", timeout_s=20.0)
                guardian_id = (rg["created_id"] if rg and rg["ok"] else None) or _latest_created(db, pg.version_name, "edge-")
        if not guardian_id:
            print("HOLD: no matching guardian upload receipt")
            return 1
        if guardian_id != GUARDIAN_ID:
            registry.mark_uploaded(db, pg.sha256, guardian_id, w.tick)
            rebind_aids = ["asm-41201", "asm-41250", "asm-41261", "asm-41281", "asm-39851"]
            _, st_rb = dx.submit(
                f"heavy_blitz:rebind_full_duty_{guardian_id}",
                [pg.bind_action(aid, guardian_id) for aid in rebind_aids],
                w.tick,
                f"rebind full-duty {guardian_id} to 4 LEO solar sats + shipyard (4x revenue!)",
                0,
                estimated_usd=0.0,
            )
            print(f"[guardian] {guardian_id} rebind status {st_rb}", flush=True)
            if st_rb not in ("queued", "deduplicated"):
                return 1

        # 1. Setup: draw credit (optional), design albion-heavy-mk1, register albion-sbs-lite-1tx
        heavy_bp_id = _latest_created(db, HEAVY_BP_NAME, "bp-")
        lite_bp_id = _latest_created(db, LITE_SAT_BP_NAME, "bp-")
        setup_batch: list[dict[str, Any]] = []
        if not peering_already_set(w, db):
            setup_batch.append(A.set_peering_policy(PEERING_RELAY_FEE, PEERING_PAD_FEE))
        est_setup_usd = 0.0
        debt = w.credit_debt
        if args.draw_credit > 0.0 and debt < 100_000.0:
            draw_amt = min(float(args.draw_credit), max(0.0, 2_500_000.0 - debt))
            if draw_amt >= 50_000.0:
                setup_batch.append(A.draw_credit(draw_amt))
                est_setup_usd += round(draw_amt * 0.02, 2)
        if not heavy_bp_id:
            setup_batch.append(
                A.design_parametric_vehicle(
                    HEAVY_BP_NAME,
                    frame="frame_launcher",
                    stages=HEAVY_STAGES,
                    fairing=HEAVY_FAIRING,
                    cargo_capacity_t=36.0,
                )
            )
        if not lite_bp_id:
            setup_batch.append(
                A.register_blueprint(
                    LITE_SAT_BP_NAME,
                    "frame_orbital",
                    ["solar_power_transmitter", "radiator"],
                )
            )
        if setup_batch:
            seq0 = _max_seq(db)
            _, st0 = dx.submit(
                "heavy_blitz:setup_v1",
                setup_batch,
                w.tick,
                f"draw credit + design {HEAVY_BP_NAME} & {LITE_SAT_BP_NAME}",
                0,
                estimated_usd=est_setup_usd,
            )
            print(f"[setup] status={st0}", flush=True)
            if st0 not in ("queued", "deduplicated"):
                return 1
            if not heavy_bp_id:
                r_h = _wait_receipt(db, after_seq=seq0, summary_like=HEAVY_BP_NAME, created_prefix="bp-", timeout_s=25.0)
                heavy_bp_id = (r_h["created_id"] if r_h and r_h["ok"] else None) or _latest_created(db, HEAVY_BP_NAME, "bp-")
            if not lite_bp_id:
                r_l = _wait_receipt(db, after_seq=seq0, summary_like=LITE_SAT_BP_NAME, created_prefix="bp-", timeout_s=25.0)
                lite_bp_id = (r_l["created_id"] if r_l and r_l["ok"] else None) or _latest_created(db, LITE_SAT_BP_NAME, "bp-")
        if not heavy_bp_id or not lite_bp_id:
            print(f"[setup] missing heavy_bp={heavy_bp_id} or lite_bp={lite_bp_id}", flush=True)
            return 1
        print(f"[setup] ready: heavy_bp={heavy_bp_id} lite_bp={lite_bp_id} booster={booster_id}", flush=True)

        # Keep the chosen site fixed even on ambiguous or partial receipts.
        active_route_name = args.route
        for k in range(args.waves):
            wnum = args.start_wave + k
            rc = ROUTES[active_route_name]
            sp = rc["spaceport"]
            dest = rc["dest"]
            az = rc["azimuth_deg"]
            n_sats = rc["sats_per_launch"]

            if k > 0:
                wait_ticks(client, args.pause_ticks, f"heavy {wnum}")
            w = build_world(db)
            cash = float(w.cash or 0.0)
            if w.stale or not math.isfinite(cash) or cash - rc["est_wave_usd"] < args.cash_floor:
                print(f"[heavy {wnum}] stopping: cash ${cash:,.0f} near floor ${args.cash_floor:,.0f}", flush=True)
                return 1
            reason, price, macro = gate_for(db, w, rc)
            if reason:
                print(f"[heavy {wnum}] stopping: {reason}", flush=True)
                if price is not None and price < args.min_beamed_price:
                    _low_price_action(args, dx, w, macro)
                return 1

            lif_label = f"albion-heavy-{active_route_name[:3]}-{wnum}"
            sat_labels = [f"albion-hsbs-{wnum}-{j+1}" for j in range(n_sats)]

            seq_b = _max_seq(db)
            build_batch = (
                [A.build_assembly(lite_bp_id, sp, label=sl, packed=True) for sl in sat_labels]
                + [A.build_assembly(heavy_bp_id, sp, label=lif_label)]
                + A.spot_buy_split(sp, "lox", HEAVY_PROP_LOX + 1.0)
                + A.spot_buy_split(sp, "lch4", HEAVY_PROP_LCH4 + 0.5)
                + A.spot_buy_split(sp, "lh2", HEAVY_PROP_LH2 + 0.5)
            )
            _, st_b = dx.submit(
                f"heavy_blitz:build_{active_route_name}_{wnum}",
                build_batch,
                w.tick,
                f"build {n_sats}x {LITE_SAT_BP_NAME} + {lif_label} + 870t fuel at {sp}",
                0,
                estimated_usd=rc["est_wave_usd"],
            )
            print(f"[heavy {wnum}] build at {sp} ({n_sats} sats): {st_b}", flush=True)
            if st_b not in ("queued", "deduplicated"):
                return 1

            lif_rec = _wait_receipt(db, after_seq=seq_b, summary_like=lif_label, created_prefix="asm-", timeout_s=25.0)
            lif_id = lif_rec["created_id"] if lif_rec and lif_rec["ok"] else None
            kit_ids: list[str] = []
            for sl in sat_labels:
                kr = _wait_receipt(db, after_seq=seq_b, summary_like=sl, created_prefix="kit-", timeout_s=15.0)
                kid = (kr["created_id"] if kr and kr["ok"] else None)
                if kid:
                    kit_ids.append(kid)
            if not lif_id or len(set(kit_ids)) != n_sats:
                print(f"[heavy {wnum}] missing lif_id={lif_id} or kits={kit_ids}", flush=True)
                return 1
            print(f"[heavy {wnum}] built lifter={lif_id} kits={kit_ids}", flush=True)

            # Bind GNC + refuel 870 t
            w = build_world(db)
            seq_p = _max_seq(db)
            prep_batch = [
                pa.bind_action(lif_id, ASCENT_ID),
                pb.bind_action(lif_id, booster_id),
                A.refuel(lif_id, lox=HEAVY_PROP_LOX, lch4=HEAVY_PROP_LCH4, lh2=HEAVY_PROP_LH2),
            ]
            _, st_p = dx.submit(
                f"heavy_blitz:prep_{lif_id}",
                prep_batch,
                w.tick,
                f"bind GNC + refuel {lif_id} (870t)",
                0,
                estimated_usd=0.0,
            )
            if st_p not in ("queued", "deduplicated"):
                return 1
            fuel = _wait_receipt(db, after_seq=seq_p, summary_like=f"refueled {lif_id} ", timeout_s=20.0)
            if not fuel or not fuel["ok"] or "870.00t total" not in fuel["summary"]:
                print("HOLD: no confirmed full fuel load")
                return 1
            for ident in (ASCENT_ID, booster_id):
                bound = _wait_receipt(db, after_seq=seq_p, summary_like=f"({ident}) to {lif_id}", timeout_s=5)
                if not bound or not bound["ok"]:
                    print("HOLD: missing GNC binding")
                    return 1

            # Launch Heavy!
            w = build_world(db)
            seq_l = _max_seq(db)
            _, st_l = dx.submit(
                f"heavy_blitz:launch_{lif_id}",
                [A.launch_earth(lif_id, dest, az, kits=kit_ids)],
                w.tick,
                f"launch {lif_id} ({len(kit_ids)}x 420kWe) {sp}->{dest}",
                0,
                surface_launches=1,
                estimated_usd=0.0,
            )
            print(f"[heavy {wnum}] launch {lif_id} {sp}->{dest} ({len(kit_ids)} kits): {st_l}", flush=True)
            if st_l not in ("queued", "deduplicated"):
                return 1
            orb_rec = _wait_receipt(db, after_seq=seq_l, summary_like="orbit achieved", timeout_s=25.0)
            print(f"[heavy {wnum}] flight: {orb_rec['summary'] if orb_rec else 'pending'}", flush=True)
            if not orb_rec or not orb_rec["ok"] or not _wait_arrival(db, lif_id, dest, timeout_s=25.0):
                print("HOLD: orbit and arrival must both be confirmed")
                return 1

            # Deploy ALL kits + protect lifter
            w = build_world(db)
            seq_d = _max_seq(db)
            dep_batch = [A.deploy_kit(kid, label=sl) for kid, sl in zip(kit_ids, sat_labels)] + [
                pg.bind_action(lif_id, guardian_id),
            ]
            _, deployed = dx.submit(
                f"heavy_blitz:deploy_{lif_id}",
                dep_batch,
                w.tick,
                f"deploy {len(kit_ids)} sats at {dest} + protect {lif_id}",
                0,
                estimated_usd=0.0,
            )
            if deployed not in ("queued", "deduplicated"):
                return 1
            sat_ids: list[str] = []
            for sl in sat_labels:
                sr = _wait_receipt(db, after_seq=seq_d, summary_like=sl, created_prefix="asm-", timeout_s=20.0)
                sid = (sr["created_id"] if sr and sr["ok"] else None)
                if sid:
                    sat_ids.append(sid)
            if sat_ids:
                w = build_world(db)
                _, guarded = dx.submit(
                    f"heavy_blitz:guard_{lif_id}",
                    [pg.bind_action(sid, guardian_id) for sid in sat_ids],
                    w.tick,
                    f"bind guardian {guardian_id} to {len(sat_ids)} deployed sats",
                    0,
                    estimated_usd=0.0,
                )
                print(f"[heavy {wnum}] deployed {sat_ids} at {dest}, guardian status {guarded}")
                if guarded not in ("queued", "deduplicated"):
                    return 1
            if len(set(sat_ids)) != n_sats:
                return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
