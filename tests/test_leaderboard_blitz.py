from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from groundseg.approval import ApprovalGate
from groundseg.daemon.control import Dispatcher
from scripts.leaderboard_blitz import build_blitz_plan, dispatch_blitz_plan


class _FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, list[dict]]] = []

    def post_actions(self, actions, key, *, approval=None, estimated_usd=0.0):
        self.posts.append((key, list(actions)))
        return {"queued": True, "idempotency_key": key}


def test_build_blitz_plan_shapes_and_zero_earth_spot_buys():
    groups = build_blitz_plan()
    assert len(groups) == 4
    scopes = [g["scope"] for g in groups]
    assert any(s.startswith("shipyard_undercut:asm-39851") for s in scopes)
    assert any(s.startswith("register_1tx_bp:") for s in scopes)
    assert any(s.startswith("p2p_feedstock_bids:leo_return") for s in scopes)
    assert any(s.startswith("comms_deal_blitz:leo_return") for s in scopes)

    all_actions = [a for g in groups for a in g["batch"]]
    assert all(a["kind"] != "spot_trade" for a in all_actions)

    # Shipyard undercut + listing
    tariff_act, listing_act = groups[0]["batch"]
    assert tariff_act["kind"] == "set_utility_tariff"
    assert tariff_act["assembly_id"] == "asm-39851"
    assert tariff_act["tariff"]["shipyard_fee_per_t"] == 2500.0
    assert listing_act["kind"] == "publish_service_listing"
    assert listing_act["node_id"] == "leo_return"

    # 1x TX blueprint
    bp_act = groups[1]["batch"][0]
    assert bp_act["kind"] == "register_blueprint"
    assert bp_act["name"] == "albion-sbs-leo-1tx"
    assert bp_act["modules"] == ["solar_power_transmitter", "radiator", "battery_bank"]

    # P2P bids notional + 50 bps clearing fee
    bid_grp = groups[2]
    assert bid_grp["estimated_usd"] == round((135_000.0 * 2.5 + 10_000.0 * 8.0) * 1.005, 2)
    assert [a["commodity"] for a in bid_grp["batch"]] == ["refined_rare", "water_ice"]
    assert all(a["side"] == "buy" and a["node_id"] == "leo_return" for a in bid_grp["batch"])

    # Comms broadcast + 5 targeted DMs
    comms = groups[3]["batch"]
    assert len(comms) == 6
    assert comms[0]["recipient_id"] is None
    assert {c["recipient_id"] for c in comms[1:]} == {
        "co-36931",
        "co-36927",
        "co-37003",
        "co-36899",
        "co-36897",
    }


def test_leaderboard_blitz_cli_dry_run_exits_cleanly():
    script = Path(__file__).resolve().parents[1] / "scripts" / "leaderboard_blitz.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["mode"] == "dry_run"
    assert len(payload["groups"]) == 4
    assert payload["total_estimated_usd"] > 400_000.0


def test_dispatch_blitz_plan_enforces_approval_gate_and_cash_floor(db):
    groups = build_blitz_plan()
    client = _FakeClient()
    gate = ApprovalGate(db)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)

    # Without a grant, paid P2P bids MUST pause with awaiting_approval (zero unauthorized spend)
    res_no_grant = dispatch_blitz_plan(dx, groups, tick=3550, cash_usd=3_100_000.0)
    bid_res = next(r for r in res_no_grant if r["scope"].startswith("p2p_feedstock_bids:"))
    assert bid_res["status"] == "awaiting_approval"
    assert bid_res.get("request_id")
    assert all(a["kind"] != "post_market_order" for _, batch in client.posts for a in batch)

    # With low cash below floor, paid P2P bids are skipped even with a grant
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=1_000_000.0, reason="Test blitz")
    res_low_cash = dispatch_blitz_plan(dx, groups, tick=3551, cash_usd=900_000.0)
    bid_low = next(r for r in res_low_cash if r["scope"].startswith("p2p_feedstock_bids:"))
    assert bid_low["status"] == "skipped_cash_floor"

    # With Navasini grant + sufficient cash, P2P bids queue cleanly
    res_ok = dispatch_blitz_plan(dx, groups, tick=3552, cash_usd=3_100_000.0)
    bid_ok = next(r for r in res_ok if r["scope"].startswith("p2p_feedstock_bids:"))
    assert bid_ok["status"] == "queued"
    assert any(a["kind"] == "post_market_order" for _, batch in client.posts for a in batch)
