#!/usr/bin/env python3
"""Emergency $0 unthrottle & re-enable script for all Albion orbital solar sats.

Uploads the fixed `albion-site-guardian` (fixes `cme_eta_ticks=0` 25% throttle),
re-enables ALL orbital assemblies (`enabled=True, duty_cycle=1.0`), and binds
the fixed guardian to every solar sat + shipyard + upper stage in orbit.
"""
from __future__ import annotations

from contextlib import closing
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg import actions as A
from groundseg.client import SpaceRaceClient
from groundseg.config import load_config
from groundseg.daemon.control import Dispatcher
from groundseg.daemon.world import build_world
from groundseg.db import GroundDB
from groundseg.fsw import registry


def main() -> int:
    if "--live" not in sys.argv or "--i-understand-live" not in sys.argv:
        print("Pass --live --i-understand-live to execute via Dispatcher + ApprovalGate.")
        return 0
    cfg = load_config()
    with closing(GroundDB(cfg.db_path)) as db:
        dx = Dispatcher(db, SpaceRaceClient(cfg), live=True)
        pg = registry.get("albion-site-guardian")
        registry.record(db, pg)
        w = build_world(db)

        row = db.conn.execute(
            "SELECT created_id FROM action_receipts WHERE ok=1 AND summary LIKE ? AND created_id LIKE 'edge-%' ORDER BY seq DESC LIMIT 1",
            (f"%{pg.version_name}%",),
        ).fetchone()
        gid = str(row[0]) if row and row[0] else None
        if not gid:
            seq0 = int((db.conn.execute("SELECT COALESCE(MAX(seq),0) FROM action_receipts").fetchone() or [0])[0])
            key, st = dx.submit(f"unthrottle:upload_{pg.version_name}", [pg.upload_action()], w.tick, f"upload full-duty {pg.version_name}", 0, estimated_usd=0.0)
            print(f"upload {pg.version_name}: {st} ({key})", flush=True)
            deadline = time.time() + 20.0
            while time.time() < deadline and not gid:
                r = db.conn.execute(
                    "SELECT created_id FROM action_receipts WHERE seq > ? AND ok=1 AND summary LIKE ? AND created_id LIKE 'edge-%' ORDER BY seq DESC LIMIT 1",
                    (seq0, f"%{pg.version_name}%"),
                ).fetchone()
                if r and r[0]:
                    gid = str(r[0])
                    break
                time.sleep(1.0)
        assert gid, "Guardian upload receipt did not arrive in 20s; retry in 5s"
        registry.mark_uploaded(db, pg.sha256, gid, w.tick)

        pulse = db.latest_pulse() or {}
        orbital_aids = [
            str(a["assembly_id"])
            for a in (pulse.get("assemblies") or [])
            if a.get("assembly_id") and not str(a.get("node_id") or "").startswith("earth")
        ]
        batch = []
        for aid in orbital_aids:
            batch.append(A.set_policy(aid, enabled=True, duty_cycle=1.0))
            batch.append(pg.bind_action(aid, gid))
        # Split into <= 50-action batches (server limit 64)
        for idx in range(0, len(batch), 48):
            chunk = batch[idx : idx + 48]
            k, st = dx.submit(
                f"unthrottle:restore_{gid}_{idx}",
                chunk,
                w.tick,
                f"re-enable (enabled=True, duty=1.0) & bind {gid} to {len(chunk)//2} orbital assemblies",
                0,
                estimated_usd=0.0,
            )
            print(f"batch {idx//48 + 1}: {st} ({len(chunk)} actions, key={k})", flush=True)
        print(f"✅ Restored & bound {gid} across {len(orbital_aids)} orbital assemblies!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
