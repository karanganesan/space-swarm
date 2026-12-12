#!/usr/bin/env python3
"""Approval-gated Beamed-Solar Constellation launcher for Albion Ground Segment.

Strictly routes every live action through `Dispatcher` + `ApprovalGate`
(never bypassing Navasini/Karan human approval).

Usage:
  1. Dry-run preview (default, read-only):
       .venv/bin/python scripts/power_constellation.py --count 4
  2. Live execution (requires active human grant + explicit flags):
       .venv/bin/python scripts/power_constellation.py --live --i-understand-live --count 4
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

GUARDIAN_ID = "edge-40637"
ASCENT_ID = "gnc-38384"
FALLBACK_BOOSTER_ID = "gnc-38386"
DUAL_TX_BP = "bp-40900"
SINGLE_TX_BP = "bp-40419"
LAUNCH_AZIMUTH_DEG = 124.73
DEFAULT_CASH_FLOOR_USD = 750_000.0


def _wait_receipt(
    db: Any,
    *,
    after_seq: int,
    summary_like: str,
    created_prefix: str = "",
    timeout_s: float = 25.0,
) -> dict[str, Any] | None:
    """Poll local read-only SQLite `action_receipts` until matching receipt arrives."""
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


def _max_receipt_seq(db: Any) -> int:
    row = db.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM action_receipts").fetchone()
    return int(row[0] or 0) if row else 0


def _latest_created_id(db: Any, summary_like: str, created_prefix: str) -> str | None:
    row = db.conn.execute(
        "SELECT created_id FROM action_receipts WHERE ok=1 AND summary LIKE ? "
        "AND created_id LIKE ? ORDER BY seq DESC LIMIT 1",
        (f"%{summary_like}%", f"{created_prefix}%"),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _wait_arrival(db: Any, assembly_id: str, dest_node: str = "leo_return", timeout_s: float = 25.0) -> bool:
    """Wait until telemetry_pulse shows assembly arrived at `dest_node` with `in_transit=False`."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        pulse = db.latest_pulse() or {}
        for a in pulse.get("assemblies") or []:
            if a.get("assembly_id") == assembly_id and a.get("node_id") == dest_node and not a.get("in_transit"):
                return True
        time.sleep(1.0)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approval-gated beamed-solar constellation launcher")
    parser.add_argument("--live", action="store_true", help="Execute live via Dispatcher + ApprovalGate")
    parser.add_argument("--i-understand-live", action="store_true", help="Confirm live execution")
    parser.add_argument("--count", type=int, default=4, help="Number of new satellites to build & launch")
    parser.add_argument("--start-index", type=int, default=2, help="Starting satellite number (default: 2)")
    parser.add_argument("--cash-floor", type=float, default=DEFAULT_CASH_FLOOR_USD, help="Minimum liquid cash floor ($)")
    parser.add_argument("--skip-bootstrap", action="store_true", help="Skip deploying kit-40745 / protecting asm-40901")
    args = parser.parse_args(argv)

    if args.live and not args.i_understand_live:
        parser.error("--live requires --i-understand-live")

    if not args.live:
        print(json.dumps({
            "mode": "dry_run",
            "bootstrap": not args.skip_bootstrap,
            "waves": [f"albion-sbs-{args.start_index + k}" for k in range(args.count)],
            "preferred_blueprint": DUAL_TX_BP,
            "fallback_blueprint": SINGLE_TX_BP,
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
        pb = registry.get("albion-booster")
        pa = registry.get("albion-ascent")
        pg = registry.get("albion-site-guardian")
        registry.record(db, pb)

        # 0. Bootstrap: deploy kit-40745 (albion-sbs-1), protect asm-40901, upload 600/600 booster
        booster_id = _latest_created_id(db, pb.version_name, "gnc-")
        if not args.skip_bootstrap:
            w = build_world(db)
            seq0 = _max_receipt_seq(db)
            boot_batch: list[dict[str, Any]] = []
            if not _latest_created_id(db, "deployed kit kit-40745", "asm-"):
                boot_batch.append(A.deploy_kit("kit-40745", label="albion-sbs-1"))
            boot_batch.append(pg.bind_action("asm-40901", GUARDIAN_ID))
            if not booster_id:
                boot_batch.append(pb.upload_action())
            key, status = dx.submit(
                "constellation:bootstrap_sbs1",
                boot_batch,
                w.tick,
                "deploy albion-sbs-1 (420kWe) + protect asm-40901 + upload 600/600 booster",
                0,
                estimated_usd=0.0,
            )
            print(f"[bootstrap] status={status} key={key}", flush=True)
            if status not in ("queued", "deduplicated"):
                return 1
            sbs1_rec = _wait_receipt(db, after_seq=seq0, summary_like="albion-sbs-1", created_prefix="asm-", timeout_s=20.0)
            if not booster_id:
                b_rec = _wait_receipt(db, after_seq=seq0, summary_like=pb.version_name, created_prefix="gnc-", timeout_s=20.0)
                if b_rec and b_rec["ok"] and b_rec["created_id"]:
                    booster_id = str(b_rec["created_id"])
                    registry.mark_uploaded(db, pb.sha256, booster_id, b_rec["tick"])
            sbs1_id = (sbs1_rec["created_id"] if sbs1_rec and sbs1_rec["ok"] else None) or _latest_created_id(db, "albion-sbs-1", "asm-")
            if sbs1_id:
                w = build_world(db)
                _, bstat = dx.submit(
                    f"constellation:guard_{sbs1_id}",
                    [pg.bind_action(sbs1_id, GUARDIAN_ID)],
                    w.tick,
                    f"bind guardian {GUARDIAN_ID} to {sbs1_id}",
                    0,
                    estimated_usd=0.0,
                )
                print(f"[bootstrap] albion-sbs-1={sbs1_id} LIVE! guardian bind={bstat}", flush=True)

        booster_id = booster_id or _latest_created_id(db, pb.version_name, "gnc-") or FALLBACK_BOOSTER_ID
        print(f"[constellation] using ascent={ASCENT_ID} booster={booster_id} guardian={GUARDIAN_ID}", flush=True)

        # 1. Wave loop: build -> bind/refuel -> launch -> deploy -> protect
        active_bp = DUAL_TX_BP
        for offset in range(args.count):
            idx = args.start_index + offset
            sat_label = f"albion-sbs-{idx}"
            lif_label = f"albion-power-lifter-{idx}"

            w = build_world(db)
            cash = float(w.cash or 0.0)
            if cash - 420_000.0 < args.cash_floor:
                print(f"[wave {idx}] stopping: cash ${cash:,.0f} near floor ${args.cash_floor:,.0f}", flush=True)
                break

            # Build sat kit + lifter + propellant
            seq_b = _max_receipt_seq(db)
            build_batch = (
                [
                    A.build_assembly(active_bp, "earth_jiuquan", label=sat_label, packed=True),
                    A.build_assembly("bp_starter_lifter_mk1", "earth_jiuquan", label=lif_label),
                ]
                + A.spot_buy_split("earth", "lox", 414.5)
                + A.spot_buy_split("earth", "lch4", 90.5)
                + A.spot_buy_split("earth", "lh2", 16.0)
            )
            _, st_b = dx.submit(
                f"constellation:build_{idx}_{active_bp}",
                build_batch,
                w.tick,
                f"build {sat_label} ({active_bp}) + {lif_label} + 520t fuel",
                0,
                estimated_usd=420_000.0,
            )
            print(f"[wave {idx}] build ({active_bp}): {st_b}", flush=True)
            if st_b not in ("queued", "deduplicated"):
                return 1

            kit_rec = _wait_receipt(db, after_seq=seq_b, summary_like=sat_label, created_prefix="kit-", timeout_s=25.0)
            if kit_rec is None or not kit_rec["ok"]:
                # Check if dual-tx blueprint was rejected as vacuum_only; fall back to proven 1xTX bp-40419!
                if active_bp == DUAL_TX_BP:
                    print(f"[wave {idx}] {DUAL_TX_BP} rejected ({kit_rec}); falling back to {SINGLE_TX_BP}!", flush=True)
                    active_bp = SINGLE_TX_BP
                    seq_fb = _max_receipt_seq(db)
                    w = build_world(db)
                    _, st_fb = dx.submit(
                        f"constellation:build_kit_{idx}_{active_bp}",
                        [A.build_assembly(active_bp, "earth_jiuquan", label=sat_label, packed=True)],
                        w.tick,
                        f"fallback build {sat_label} ({active_bp})",
                        0,
                        estimated_usd=130_000.0,
                    )
                    if st_fb not in ("queued", "deduplicated"):
                        return 1
                    kit_rec = _wait_receipt(db, after_seq=seq_fb, summary_like=sat_label, created_prefix="kit-", timeout_s=25.0)
            lif_rec = _wait_receipt(db, after_seq=seq_b, summary_like=lif_label, created_prefix="asm-", timeout_s=25.0)
            kit_id = (kit_rec["created_id"] if kit_rec and kit_rec["ok"] else None) or _latest_created_id(db, sat_label, "kit-")
            lif_id = (lif_rec["created_id"] if lif_rec and lif_rec["ok"] else None) or _latest_created_id(db, lif_label, "asm-")
            if not kit_id or not lif_id:
                print(f"[wave {idx}] missing kit_id={kit_id} or lif_id={lif_id}, stopping", flush=True)
                return 1
            print(f"[wave {idx}] ready: kit={kit_id} lifter={lif_id}", flush=True)

            # Bind FSW + refuel
            w = build_world(db)
            seq_p = _max_receipt_seq(db)
            prep_batch = [
                pa.bind_action(lif_id, ASCENT_ID),
                pb.bind_action(lif_id, booster_id),
                A.refuel(lif_id, lox=414.07, lch4=90.2, lh2=15.73),
            ]
            _, st_p = dx.submit(
                f"constellation:prep_{lif_id}",
                prep_batch,
                w.tick,
                f"bind GNC + refuel {lif_id}",
                0,
                estimated_usd=0.0,
            )
            if st_p not in ("queued", "deduplicated"):
                print(f"[wave {idx}] prep status={st_p}", flush=True)
                return 1
            _wait_receipt(db, after_seq=seq_p, summary_like=f"refueled {lif_id}", timeout_s=20.0)

            # Launch to leo_return!
            w = build_world(db)
            seq_l = _max_receipt_seq(db)
            _, st_l = dx.submit(
                f"constellation:launch_{lif_id}",
                [A.launch_earth(lif_id, "leo_return", LAUNCH_AZIMUTH_DEG, kits=[kit_id])],
                w.tick,
                f"launch {lif_id} carrying {sat_label} ({kit_id}) to leo_return",
                0,
                surface_launches=1,
                estimated_usd=0.0,
            )
            print(f"[wave {idx}] launch {lif_id} -> leo_return: {st_l}", flush=True)
            if st_l not in ("queued", "deduplicated"):
                return 1
            orb_rec = _wait_receipt(db, after_seq=seq_l, summary_like="orbit achieved", timeout_s=25.0)
            print(f"[wave {idx}] flight: {orb_rec['summary'] if orb_rec else 'no receipt yet'}", flush=True)
            _wait_arrival(db, lif_id, "leo_return", timeout_s=25.0)

            # Deploy kit + protect lifter immediately
            w = build_world(db)
            seq_d = _max_receipt_seq(db)
            _, st_d = dx.submit(
                f"constellation:deploy_{kit_id}",
                [A.deploy_kit(kit_id, label=sat_label), pg.bind_action(lif_id, GUARDIAN_ID)],
                w.tick,
                f"deploy {sat_label} ({kit_id}) + protect {lif_id}",
                0,
                estimated_usd=0.0,
            )
            sat_rec = _wait_receipt(db, after_seq=seq_d, summary_like=sat_label, created_prefix="asm-", timeout_s=20.0)
            sat_id = (sat_rec["created_id"] if sat_rec and sat_rec["ok"] else None) or _latest_created_id(db, sat_label, "asm-")
            if sat_id:
                w = build_world(db)
                _, st_g = dx.submit(
                    f"constellation:guard_{sat_id}",
                    [pg.bind_action(sat_id, GUARDIAN_ID)],
                    w.tick,
                    f"bind guardian {GUARDIAN_ID} to {sat_id}",
                    0,
                    estimated_usd=0.0,
                )
                print(f"[wave {idx}] ✅ {sat_label} ({sat_id}) DEPLOYED & PROTECTED ({st_g})!", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
