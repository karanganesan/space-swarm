#!/usr/bin/env python3
"""Post ONE P2P limit order at an orbital hub through Dispatcher + ApprovalGate.

Built for buying structural_parts at leo_return (terminator/co-37699 sell at ~$3,000/t) to feed the
daemon's off-Earth robotic repairs and SpaceY's parts contract. Dry-run JSON by default.
`--live --i-understand-live` submits; without a human grant the order pauses as `awaiting_approval`
and this prints the exact `gs approve <id> --by karan|navasini` line for the operator.

Run from the checkout that holds `.env` and `data/` (it reads the local ground DB there):
  cd ~/Desktop/space-swarm && .venv/bin/python ~/Desktop/space-swarm-claude/scripts/orbital_buy.py \\
     --commodity structural_parts --qty 8 --price 3050
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg import actions as A

CLEARING_FEE_MULT = 1.005  # clearing_fee_bps 50


def build_order(hub: str, commodity: str, side: str, qty: float, price: float, ttl: int) -> dict:
    if qty <= 0 or price <= 0:
        raise ValueError("qty and price must be positive")
    est = round(qty * price * CLEARING_FEE_MULT, 2) if side == "buy" else 0.0
    return {
        "scope": f"orbital_order:{hub}:{commodity}:{side}:{qty:g}@{price:g}",
        "intent": f"{side} {qty:g}t {commodity} @ <= ${price:,.0f}/t at {hub}",
        "batch": [A.post_market_order(hub, commodity, side, price, qty, ttl_ticks=ttl)],
        "estimated_usd": est,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hub", default="leo_return")
    ap.add_argument("--commodity", default="structural_parts")
    ap.add_argument("--side", choices=("buy", "sell"), default="buy")
    ap.add_argument("--qty", type=float, required=True)
    ap.add_argument("--price", type=float, required=True, help="limit $/t")
    ap.add_argument("--ttl-ticks", type=int, default=60)
    ap.add_argument("--max-usd", type=float, default=60_000.0, help="refuse buys above this notional")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--i-understand-live", action="store_true")
    a = ap.parse_args(argv)
    if a.live and not a.i_understand_live:
        ap.error("--live requires --i-understand-live")
    order = build_order(a.hub, a.commodity, a.side, a.qty, a.price, a.ttl_ticks)
    if order["estimated_usd"] > a.max_usd:
        ap.error(f"notional ${order['estimated_usd']:,.0f} exceeds --max-usd ${a.max_usd:,.0f}")
    if not a.live:
        print(json.dumps({"mode": "dry_run", **order}, indent=2))
        return 0

    from groundseg.client import SpaceRaceClient
    from groundseg.config import load_config
    from groundseg.daemon.control import Dispatcher
    from groundseg.daemon.world import build_world
    from groundseg.db import GroundDB

    cfg = load_config()
    with closing(GroundDB(cfg.db_path)) as db:
        w = build_world(db)
        dx = Dispatcher(db, SpaceRaceClient(cfg), live=True)
        key, status = dx.submit(order["scope"], order["batch"], w.tick, order["intent"], 0,
                                estimated_usd=order["estimated_usd"])
        out = {"mode": "live", "tick": w.tick, "status": status, "key": key, **order}
        if status == "awaiting_approval":
            row = db.conn.execute("SELECT id FROM approval_requests WHERE idempotency_key=? "
                                  "ORDER BY created_at DESC LIMIT 1", (key,)).fetchone()
            if row:
                out["request_id"] = row[0]
                out["operator_command"] = f"gs approve {row[0]} --by karan"
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
