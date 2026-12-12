#!/usr/bin/env python3
"""Approval-gated leaderboard blitz CLI for Albion Ground Segment.

Executes four zero-NEV-loss / high-ROI revenue unlock levers strictly through
`Dispatcher` + `ApprovalGate` (never bypassing Navasini/Karan human approval):
  1. Undercut LEO public Vacuum Shipyard tariff on `asm-39851` ($2,500/t) +
     publish a `service_listing` at `leo_return`.
  2. Register a lightweight 1x `solar_power_transmitter` orbital blueprint
     (`albion-sbs-leo-1tx`, 9.8 t, 420 kWe) at $0 cash so `asm-39851` can
     fabricate beamed-energy satellites the instant `refined_rare` arrives.
  3. Post aggressive P2P buy bids at `leo_return` ($135k/t `refined_rare`
     beating Ad Astra's $120k/t + $10k/t `water_ice`; escrowed cash counts 100%
     in NEV so unfilled bids incur $0 NEV loss).
  4. Broadcast our $135k/t buy + $2,500/t shipyard berth offer on public `comms`
     and DM key counterparties (`co-36931` Starbound Exchange, `co-36927` Banjo,
     `co-37003` New Atlantis, `co-36899` Bluehats, `co-36897` Ad Astra).

Default mode is read-only dry-run JSON preview. Pass `--live --i-understand-live`
to submit through `Dispatcher` + `ApprovalGate`.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg import actions as A

DEFAULT_CASH_FLOOR_USD = 750_000.0
CLEARING_FEE_MULT = 1.005


def build_blitz_plan(
    *,
    shipyard_id: str = "asm-39851",
    hub: str = "leo_return",
    rare_price: float = 135_000.0,
    rare_qty: float = 2.5,
    ice_price: float = 10_000.0,
    ice_qty: float = 8.0,
    shipyard_fee_per_t: float = 2_500.0,
    ttl_ticks: int = 180,
    include_bids: bool = True,
    include_comms: bool = True,
    include_blueprint: bool = True,
) -> list[dict[str, Any]]:
    """Build deterministic, approval-gated action groups for the leaderboard push."""
    groups: list[dict[str, Any]] = []

    # 1. Undercut LEO shipyard berth tariff ($2,500/t beats $3,500/t & $5,500/t) + service listing
    groups.append({
        "scope": f"shipyard_undercut:{shipyard_id}:{int(round(shipyard_fee_per_t))}",
        "intent": f"set lowest LEO shipyard tariff (${shipyard_fee_per_t:,.0f}/t) on {shipyard_id} & publish listing",
        "estimated_usd": 0.0,
        "batch": [
            A.set_utility_tariff(
                shipyard_id,
                A.utility_tariff(True, shipyard_fee_per_t=shipyard_fee_per_t),
            ),
            A.publish_service_listing(
                "refining",
                hub,
                shipyard_fee_per_t,
                120.0,
                (
                    f"Albion Vacuum Shipyard ({shipyard_id}) at {hub}: lowest public berth fee "
                    f"${shipyard_fee_per_t:,.0f}/t. Buying refined_rare @ ${rare_price:,.0f}/t & "
                    f"water_ice @ ${ice_price:,.0f}/t on {hub} book!"
                ),
            ),
        ],
    })

    # 2. Pre-register lightweight 1x solar_power_transmitter blueprint ($0 cash)
    if include_blueprint:
        groups.append({
            "scope": "register_1tx_bp:albion-sbs-leo-1tx",
            "intent": "register lightweight 1x beamed-solar blueprint albion-sbs-leo-1tx ($0)",
            "estimated_usd": 0.0,
            "batch": [
                A.register_blueprint(
                    "albion-sbs-leo-1tx",
                    "frame_orbital",
                    ["solar_power_transmitter", "radiator", "battery_bank"],
                ),
            ],
        })

    # 3. Aggressive P2P buy bids at leo_return ($0 NEV loss on escrowed cash)
    if include_bids and (rare_qty > 0.0 or ice_qty > 0.0):
        bid_batch: list[dict[str, Any]] = []
        notional = 0.0
        if rare_qty > 0.0:
            bid_batch.append(
                A.post_market_order(hub, "refined_rare", "buy", rare_price, rare_qty, ttl_ticks=ttl_ticks)
            )
            notional += rare_price * rare_qty
        if ice_qty > 0.0:
            bid_batch.append(
                A.post_market_order(hub, "water_ice", "buy", ice_price, ice_qty, ttl_ticks=ttl_ticks)
            )
            notional += ice_price * ice_qty
        est_usd = round(notional * CLEARING_FEE_MULT, 2)
        groups.append({
            "scope": f"p2p_feedstock_bids:{hub}:{int(round(rare_price))}:{int(round(ice_price))}",
            "intent": (
                f"post P2P bids at {hub}: {rare_qty:.2f}t refined_rare @ ${rare_price:,.0f}/t "
                f"+ {ice_qty:.2f}t water_ice @ ${ice_price:,.0f}/t (escrow ~${est_usd:,.0f})"
            ),
            "estimated_usd": est_usd,
            "batch": bid_batch,
        })

    # 4. Public comms broadcast + targeted DMs to Starbound & top counterparties ($0 cash)
    if include_comms:
        comms_batch = [
            A.send_comms(
                f"WTB refined_rare ${rare_price/1000:.0f}k/t + ${shipyard_fee_per_t:,.0f}/t LEO Shipyard",
                (
                    f"Albion (co-36917) — BUYING {rare_qty:.1f}t refined_rare @ ${rare_price:,.0f}/t "
                    f"(beating $120k/t!) & {ice_qty:.0f}t water_ice @ ${ice_price:,.0f}/t at {hub} "
                    f"(cash escrowed on book). Also offering lowest-fee LEO Vacuum Shipyard "
                    f"{shipyard_id} @ ${shipyard_fee_per_t:,.0f}/t! DM co-36917 for instant P2P "
                    f"contract or zero-G fab split."
                ),
            ),
            A.send_comms(
                "starbound_listing_albion",
                (
                    f"LIST BUY: {rare_qty:.1f}t refined_rare @ ${rare_price:,.0f}/t at {hub}; "
                    f"BUY {ice_qty:.0f}t water_ice @ ${ice_price:,.0f}/t at {hub}; "
                    f"SELL: Vacuum Shipyard {shipyard_id} berth @ ${shipyard_fee_per_t:,.0f}/t at {hub}. "
                    f"Contact Albion (co-36917) — cash escrowed & ready."
                ),
                recipient_id="co-36931",
            ),
            A.send_comms(
                "Instant P2P refined_rare buyout ($135k/t)",
                (
                    f"Hi Banjo — Albion (co-36917) has cash escrowed on {hub} buying "
                    f"{rare_qty:.1f}t refined_rare @ ${rare_price:,.0f}/t and {ice_qty:.0f}t water_ice "
                    f"@ ${ice_price:,.0f}/t. Happy to take an immediate P2P contract at {hub} or any LEO/LLO node."
                ),
                recipient_id="co-36927",
            ),
            A.send_comms(
                "Instant P2P refined_rare / water_ice buyout",
                (
                    f"Hi New Atlantis — Albion (co-36917) is buying {rare_qty:.1f}t refined_rare @ "
                    f"${rare_price:,.0f}/t and {ice_qty:.0f}t water_ice @ ${ice_price:,.0f}/t at {hub} "
                    f"(cash escrowed). Open to instant P2P contract or shipyard/logistics swap!"
                ),
                recipient_id="co-37003",
            ),
            A.send_comms(
                "P2P refined_rare / water_ice buyout at leo_return",
                (
                    f"Hi Bluehats — Albion (co-36917) has active buy bids at {hub}: "
                    f"{rare_qty:.1f}t refined_rare @ ${rare_price:,.0f}/t and {ice_qty:.0f}t water_ice "
                    f"@ ${ice_price:,.0f}/t. Let us know if you have spare stock at {hub} or llo_depot!"
                ),
                recipient_id="co-36899",
            ),
            A.send_comms(
                "Zero-G Shipyard partnership at leo_return",
                (
                    f"Hi Ad Astra — Albion (co-36917) deployed Vacuum Shipyard {shipyard_id} at {hub} "
                    f"with 2.0t silicon already on site and cut our public berth fee to "
                    f"${shipyard_fee_per_t:,.0f}/t. If you source rare_earths/refined_rare, let's "
                    f"co-produce zero_g_semiconductors or power sats at {hub}!"
                ),
                recipient_id="co-36897",
            ),
        ]
        groups.append({
            "scope": f"comms_deal_blitz:{hub}:{int(round(rare_price))}",
            "intent": "broadcast $135k/t refined_rare & $2,500/t shipyard offer + DM 5 counterparties",
            "estimated_usd": 0.0,
            "batch": comms_batch,
        })

    return groups


def dispatch_blitz_plan(
    dx: Any,
    groups: list[dict[str, Any]],
    *,
    tick: int | None,
    cash_usd: float | None = None,
    cash_floor_usd: float = DEFAULT_CASH_FLOOR_USD,
) -> list[dict[str, Any]]:
    """Submit planned blitz groups strictly via `Dispatcher.submit`."""
    results: list[dict[str, Any]] = []
    remaining_cash = cash_usd
    for grp in groups:
        est = float(grp.get("estimated_usd") or 0.0)
        if est > 0.0 and remaining_cash is not None and (remaining_cash - est) < cash_floor_usd - 1e-6:
            results.append({
                "scope": grp["scope"],
                "intent": grp["intent"],
                "estimated_usd": est,
                "status": "skipped_cash_floor",
                "key": None,
            })
            continue
        key, status = dx.submit(
            f"blitz:{grp['scope']}",
            grp["batch"],
            tick,
            grp["intent"],
            0,
            estimated_usd=est,
        )
        entry: dict[str, Any] = {
            "scope": grp["scope"],
            "intent": grp["intent"],
            "estimated_usd": est,
            "status": status,
            "key": key,
        }
        if status == "awaiting_approval" and key and hasattr(dx, "db"):
            row = dx.db.conn.execute(
                "SELECT id FROM approval_requests WHERE idempotency_key=? ORDER BY created_at DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row:
                entry["request_id"] = row[0]
        if status in ("queued", "deduplicated") and est > 0.0 and remaining_cash is not None:
            remaining_cash -= est
        results.append(entry)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approval-gated leaderboard blitz CLI (dry-run by default)")
    parser.add_argument("--live", action="store_true", help="Submit actions live via Dispatcher + ApprovalGate")
    parser.add_argument("--i-understand-live", action="store_true", help="Confirm live submission intent")
    parser.add_argument("--shipyard-id", default="asm-39851", help="Deployed orbital shipyard assembly ID")
    parser.add_argument("--hub", default="leo_return", help="Target orbital hub node ID")
    parser.add_argument("--rare-price", type=float, default=135_000.0, help="refined_rare bid limit price ($/t)")
    parser.add_argument("--rare-qty", type=float, default=2.5, help="refined_rare bid quantity (t)")
    parser.add_argument("--ice-price", type=float, default=10_000.0, help="water_ice bid limit price ($/t)")
    parser.add_argument("--ice-qty", type=float, default=8.0, help="water_ice bid quantity (t)")
    parser.add_argument("--shipyard-fee", type=float, default=2_500.0, help="Public shipyard berth fee ($/t)")
    parser.add_argument("--ttl-ticks", type=int, default=180, help="Order TTL in ticks")
    parser.add_argument("--cash-floor", type=float, default=DEFAULT_CASH_FLOOR_USD, help="Minimum liquid cash floor ($)")
    parser.add_argument("--no-bids", action="store_true", help="Skip P2P buy bids")
    parser.add_argument("--no-comms", action="store_true", help="Skip public comms broadcast and DMs")
    parser.add_argument("--no-blueprint", action="store_true", help="Skip albion-sbs-leo-1tx blueprint registration")
    args = parser.parse_args(argv)

    if args.live and not args.i_understand_live:
        parser.error("--live requires --i-understand-live")

    groups = build_blitz_plan(
        shipyard_id=args.shipyard_id,
        hub=args.hub,
        rare_price=args.rare_price,
        rare_qty=args.rare_qty,
        ice_price=args.ice_price,
        ice_qty=args.ice_qty,
        shipyard_fee_per_t=args.shipyard_fee,
        ttl_ticks=args.ttl_ticks,
        include_bids=not args.no_bids,
        include_comms=not args.no_comms,
        include_blueprint=not args.no_blueprint,
    )

    if not args.live:
        print(json.dumps({
            "mode": "dry_run",
            "total_estimated_usd": round(sum(float(g["estimated_usd"]) for g in groups), 2),
            "groups": groups,
        }, indent=2))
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
        results = dispatch_blitz_plan(
            dx,
            groups,
            tick=w.tick,
            cash_usd=w.cash,
            cash_floor_usd=args.cash_floor,
        )
    print(json.dumps({
        "mode": "live",
        "tick": w.tick,
        "cash_before_usd": w.cash,
        "results": results,
    }, indent=2))
    ok_statuses = {"queued", "deduplicated", "awaiting_approval", "skipped_cash_floor"}
    return 0 if all(r["status"] in ok_statuses for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
