#!/usr/bin/env python3
"""Approval-gated Heavy-Lift Beamed-Solar Constellation launcher (`albion-heavy-mk1`).

FlightTwin-verified (existing `gnc-38384` ascent + Codex 600/600 `gnc-41202` booster):
  * `earth_vandenberg -> sso_polar` (az=189.26, exact=True, $400 public pad):
      3x `albion-sbs-lite-1tx` (7.8 t each = 23.4 t, 1.26 MWe, 2x LEO coupling*sunlight)
      -> 391x403 km, rem=8.1 t, booster ASDS touchdown 1.41 m/s!
  * Automatic fallback: `earth_jiuquan -> leo_return` (az=124.73, exact=True, $0 pad, 0.84x mfg):
      4x `albion-sbs-lite-1tx` (7.8 t each = 31.2 t, 1.68 MWe per launch!)
      -> 399x422 km, rem=6.2 t, booster ASDS touchdown 1.42 m/s!

Strictly routes every live action through `Dispatcher` + `ApprovalGate`.
Default mode is read-only dry-run JSON preview. Pass `--live --i-understand-live`
to execute with an active Navasini/Karan grant.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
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
GUARDIAN_ID = "edge-40637"
HEAVY_BP_NAME = "albion-heavy-mk1"
LITE_SAT_BP_NAME = "albion-sbs-lite-1tx"
DEFAULT_CASH_FLOOR_USD = 500_000.0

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approval-gated Heavy-Lift Beamed-Solar Constellation launcher")
    parser.add_argument("--live", action="store_true", help="Submit live via Dispatcher + ApprovalGate")
    parser.add_argument("--i-understand-live", action="store_true", help="Confirm live execution")
    parser.add_argument("--waves", type=int, default=5, help="Number of Heavy launches (3-4 sats each)")
    parser.add_argument("--start-wave", type=int, default=1, help="Starting wave number")
    parser.add_argument("--route", choices=("sso_vandenberg", "sso_saxavord", "leo_jiuquan"), default="sso_vandenberg")
    parser.add_argument("--draw-credit", type=float, default=2_500_000.0, help="Venture credit to draw first ($0 to skip)")
    parser.add_argument("--cash-floor", type=float, default=DEFAULT_CASH_FLOOR_USD, help="Minimum liquid cash floor ($)")
    args = parser.parse_args(argv)

    if args.live and not args.i_understand_live:
        parser.error("--live requires --i-understand-live")

    route_cfg = ROUTES[args.route]
    if not args.live:
        print(json.dumps({
            "mode": "dry_run",
            "route": args.route,
            "route_cfg": route_cfg,
            "fallback_route": "leo_jiuquan",
            "waves": args.waves,
            "total_sats": args.waves * route_cfg["sats_per_launch"],
            "draw_credit_usd": args.draw_credit,
            "cash_floor_usd": args.cash_floor,
        }, indent=2))
        return 0

    from groundseg.client import SpaceRaceClient
    from groundseg.config import load_config
    from groundseg.daemon.control import Dispatcher
    from groundseg.daemon.world import build_world
    from groundseg.db import GroundDB
    from groundseg.fsw import registry

    cfg = load_config()
    with closing(GroundDB(cfg.db_path)) as db:
        dx = Dispatcher(db, SpaceRaceClient(cfg), live=True)
        pa = registry.get("albion-ascent")
        pb = registry.get("albion-booster")
        pg = registry.get("albion-site-guardian")
        booster_id = _latest_created(db, pb.version_name, "gnc-") or BOOSTER_ID

        # 0. Upload fixed full-duty site_guardian ($0) and immediately rebind all 4 existing LEO solar sats (4x revenue jump!)
        w = build_world(db)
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
        guardian_id = guardian_id or GUARDIAN_ID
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
            print(f"[guardian] upgraded to {guardian_id} & rebound 4 LEO sats ({st_rb}) -> 4x revenue unlocked!", flush=True)

        # 1. Setup: draw credit (optional), design albion-heavy-mk1, register albion-sbs-lite-1tx
        heavy_bp_id = _latest_created(db, HEAVY_BP_NAME, "bp-")
        lite_bp_id = _latest_created(db, LITE_SAT_BP_NAME, "bp-")
        setup_batch: list[dict[str, Any]] = [A.set_peering_policy(250.0, 5000.0)]
        est_setup_usd = 0.0
        debt = float((w.score or {}).get("credit_debt") or 0.0)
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

        # 1. Heavy waves loop (auto-fallback from sso_vandenberg -> leo_jiuquan if foreign pad build rejected)
        active_route_name = args.route
        for k in range(args.waves):
            wnum = args.start_wave + k
            rc = ROUTES[active_route_name]
            sp = rc["spaceport"]
            dest = rc["dest"]
            az = rc["azimuth_deg"]
            n_sats = rc["sats_per_launch"]

            w = build_world(db)
            cash = float(w.cash or 0.0)
            if cash - rc["est_wave_usd"] < args.cash_floor:
                print(f"[heavy {wnum}] stopping: cash ${cash:,.0f} near floor ${args.cash_floor:,.0f}", flush=True)
                break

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
            if (lif_rec is None or not lif_rec["ok"]) and active_route_name == "sso_vandenberg":
                print(f"[heavy {wnum}] {sp} build failed ({lif_rec}); auto-switching to leo_jiuquan (4 sats/rocket)!", flush=True)
                active_route_name = "leo_jiuquan"
                rc = ROUTES[active_route_name]
                sp, dest, az, n_sats = rc["spaceport"], rc["dest"], rc["azimuth_deg"], rc["sats_per_launch"]
                lif_label = f"albion-heavy-leo-{wnum}"
                sat_labels = [f"albion-hsbs-{wnum}-{j+1}" for j in range(n_sats)]
                w = build_world(db)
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
                    f"fallback build {n_sats}x {LITE_SAT_BP_NAME} + {lif_label} + 870t fuel at {sp}",
                    0,
                    estimated_usd=rc["est_wave_usd"],
                )
                if st_b not in ("queued", "deduplicated"):
                    return 1
                lif_rec = _wait_receipt(db, after_seq=seq_b, summary_like=lif_label, created_prefix="asm-", timeout_s=25.0)

            lif_id = (lif_rec["created_id"] if lif_rec and lif_rec["ok"] else None) or _latest_created(db, lif_label, "asm-")
            kit_ids: list[str] = []
            for sl in sat_labels:
                kr = _wait_receipt(db, after_seq=seq_b, summary_like=sl, created_prefix="kit-", timeout_s=15.0)
                kid = (kr["created_id"] if kr and kr["ok"] else None) or _latest_created(db, sl, "kit-")
                if kid:
                    kit_ids.append(kid)
            if not lif_id or not kit_ids:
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
            _wait_receipt(db, after_seq=seq_p, summary_like=f"refueled {lif_id}", timeout_s=20.0)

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
            _wait_arrival(db, lif_id, dest, timeout_s=25.0)

            # Deploy ALL kits + protect lifter
            w = build_world(db)
            seq_d = _max_seq(db)
            dep_batch = [A.deploy_kit(kid, label=sl) for kid, sl in zip(kit_ids, sat_labels)] + [
                pg.bind_action(lif_id, guardian_id),
            ]
            dx.submit(
                f"heavy_blitz:deploy_{lif_id}",
                dep_batch,
                w.tick,
                f"deploy {len(kit_ids)} sats at {dest} + protect {lif_id}",
                0,
                estimated_usd=0.0,
            )
            sat_ids: list[str] = []
            for sl in sat_labels:
                sr = _wait_receipt(db, after_seq=seq_d, summary_like=sl, created_prefix="asm-", timeout_s=20.0)
                sid = (sr["created_id"] if sr and sr["ok"] else None) or _latest_created(db, sl, "asm-")
                if sid:
                    sat_ids.append(sid)
            if sat_ids:
                w = build_world(db)
                dx.submit(
                    f"heavy_blitz:guard_{lif_id}",
                    [pg.bind_action(sid, guardian_id) for sid in sat_ids],
                    w.tick,
                    f"bind guardian {guardian_id} to {len(sat_ids)} deployed sats",
                    0,
                    estimated_usd=0.0,
                )
                print(f"[heavy {wnum}] ✅ DEPLOYED & PROTECTED {len(sat_ids)} sats at {dest}: {sat_ids}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
