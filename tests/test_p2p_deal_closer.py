"""Tests for scripts/p2p_deal_closer.py (dry-run isolation, P2P filtering, ApprovalGate enforcement)."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg import actions as A
from groundseg.approval import ApprovalGate
from scripts import p2p_deal_closer as pdc


class FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, list[dict], object, float]] = []

    def post_actions(self, actions, key, *, approval=None, estimated_usd=0.0):
        self.posts.append((key, actions, approval, float(estimated_usd)))
        return {"ok": True, "queued": len(actions), "deduplicated": False}


def _seed_live_like_db(db, snapshot):
    snap = copy.deepcopy(snapshot)
    snap["tick"] = 4540
    snap["cash"] = 60_000.0
    snap["cash_usd"] = 60_000.0
    snap["credit_debt"] = 1_200_000.0
    snap["company"]["cash"] = 60_000.0
    snap["company"]["credit_debt"] = 1_200_000.0
    snap["inventories"] = {
        "leo_return": {
            "avionics": 0.585,
            "structural_parts": 0.12,
            "metals": 10.0,
        }
    }
    snap["company"]["inventories"] = copy.deepcopy(snap["inventories"])
    snap["assemblies"] = {
        "asm-41250": {"assembly_id": "asm-41250", "node_id": "leo_return", "health": 0.54},
        "asm-41261": {"assembly_id": "asm-41261", "node_id": "leo_return", "health": 0.54},
        "asm-41281": {"assembly_id": "asm-41281", "node_id": "leo_return", "health": 0.54},
    }
    snap["company"]["assemblies"] = copy.deepcopy(snap["assemblies"])
    db.save_state_snapshot(4540, True, snap)
    db.set_meta("company_id", "co-36917")
    db.set_meta("home_spaceport_id", "earth_jiuquan")
    db.record_epoch_reset(1, None, 0, 4540, "test")

    # Incoming P2P contracts: 1 profitable software_license, 1 deliverable commodity_delivery,
    # 1 undeliverable commodity_delivery, 1 lowball software_license, 1 expired
    db.save_p2p_contracts(
        [
            {
                "id": "p2p-ok-fsw",
                "status": "proposed",
                "proposer_id": "co-36931",
                "counterparty_id": "co-36917",
                "payment": 12_000.0,
                "deadline_tick": 4800,
                "terms": {"kind": "software_license", "program_id": "gnc-38384"},
            },
            {
                "id": "p2p-ok-metals",
                "status": "proposed",
                "proposer_id": "co-38349",
                "counterparty_id": "co-36917",
                "payment": 25_000.0,
                "deadline_tick": 4700,
                "terms": {"kind": "commodity_delivery", "node_id": "leo_return", "commodity": "metals", "quantity": 5.0},
            },
            {
                "id": "p2p-no-stock",
                "status": "proposed",
                "proposer_id": "co-38349",
                "counterparty_id": "co-36917",
                "payment": 50_000.0,
                "deadline_tick": 4700,
                "terms": {"kind": "commodity_delivery", "node_id": "leo_return", "commodity": "avionics", "quantity": 2.0},
            },
            {
                "id": "p2p-lowball",
                "status": "proposed",
                "proposer_id": "co-99999",
                "counterparty_id": "co-36917",
                "payment": 100.0,
                "deadline_tick": 4700,
                "terms": {"kind": "software_license", "program_id": "gnc-41202"},
            },
            {
                "id": "p2p-expired",
                "status": "proposed",
                "proposer_id": "co-99999",
                "counterparty_id": "co-36917",
                "payment": 20_000.0,
                "deadline_tick": 4500,
                "terms": {"kind": "software_license", "program_id": "gnc-41202"},
            },
        ],
        tick=4540,
    )

    # Leaderboard: 2 active zero-booster teams + 1 with boosters + 1 recently DM'd
    db.save_market_snapshot(
        4540,
        "leaderboard",
        {
            "tick": 4540,
            "leaderboard": [
                {"rank": 1, "score": {"company_id": "co-36927", "name": "Banjo", "net_economic_value": 59_000_000.0, "earth_orbit_achieved": True, "booster_recovered_count": 0}},
                {"rank": 2, "score": {"company_id": "co-36931", "name": "Starbound", "net_economic_value": 43_000_000.0, "earth_orbit_achieved": True, "booster_recovered_count": 0}},
                {"rank": 3, "score": {"company_id": "co-36918", "name": "Foundry", "net_economic_value": 24_000_000.0, "earth_orbit_achieved": True, "booster_recovered_count": 6}},
                {"rank": 4, "score": {"company_id": "co-37003", "name": "Atlantis", "net_economic_value": 21_000_000.0, "earth_orbit_achieved": True, "booster_recovered_count": 0}},
            ],
        },
    )

    # Inbound buyer DM + recent outbound DM to co-36931 (should trigger cooldown filter)
    db.ingest_packets(
        1,
        [
            {"seq": 1, "tick": 4530, "kind": "dm_received", "data": {"id": "dm-1", "tick": 4530, "sender_id": "co-36927", "recipient_id": "co-36917", "topic": "banjo-acquisition", "body": "Banjo would like to buy a blueprint_license for asm-39851."}},
            {"seq": 2, "tick": 4535, "kind": "dm_received", "data": {"id": "dm-2", "tick": 4535, "sender_id": "co-36917", "recipient_id": "co-36931", "topic": "offer", "body": "Recent DM"}},
        ],
        "ws",
    )

    # Orderbook & macro
    db.save_market_snapshot(
        4540,
        "orderbook",
        {
            "tick": 4540,
            "orders": [
                {"id": "ord-parts-1", "company_id": "co-36918", "node_id": "leo_return", "commodity": "structural_parts", "side": "sell", "limit_price": 3000.0, "remaining_qty": 90.0},
            ],
        },
    )
    db.save_market_snapshot(
        4540,
        "macro",
        {
            "tick": 4540,
            "sectors": {
                "beamed_energy": {"clearing_price_usd": 162.0, "saturation_ratio": 3.02},
                "orbital_compute": {"clearing_price_usd": 87.0, "saturation_ratio": 9.41},
                "zero_g_manufacturing": {"clearing_price_usd": 175_000.0, "saturation_ratio": 0.0},
                "rare_metals": {"clearing_price_usd": 105_000.0, "saturation_ratio": 0.0},
            },
        },
    )


def test_dry_run_plan_is_readonly_filters_contracts_and_detects_leo_supply(db, snapshot, catalog):
    _seed_live_like_db(db, snapshot)
    plan = pdc.build_deal_closer_plan(db.path, catalog, remaining_ticks=1100)

    # Zero DB writes in read-only plan
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0

    # Contracts: only p2p-ok-fsw and p2p-ok-metals accepted; lowball, no-stock, expired filtered out
    acc_ids = [c["contract_id"] for c in plan["incoming_contracts"] if c["acceptable"]]
    assert set(acc_ids) == {"p2p-ok-fsw", "p2p-ok-metals"}

    # Zero-booster targets: excludes Banjo co-36927 (withdrawn), co-36918 (bst=6), and co-36931 (recently DM'd)
    target_ids = [t["company_id"] for t in plan["zero_booster_targets"]]
    assert target_ids == ["co-37003"]
    assert "co-36927" not in target_ids
    for t in plan["zero_booster_targets"]:
        assert A.validate_action(t["action"]) == []

    # Banjo co-36927 DM excluded after t4598 withdrawal
    assert not any(dm["sender_id"] == "co-36927" for dm in plan["buyer_dm_leads"])

    # LEO repair supply: avionics covered (0.585 >= 0.51), parts deficit covered by ord-parts-1 @ $3,000/t
    rep = plan["leo_repair_supply"]
    assert rep["leo_avionics_deficit_t"] == pytest.approx(0.0)
    assert rep["avionics_seller_at_leo_return"] is False
    assert rep["leo_parts_deficit_t"] == pytest.approx(0.83, abs=0.01)
    assert len(rep["recommended_orders"]) == 1
    assert rep["recommended_orders"][0]["commodity"] == "structural_parts"
    assert A.validate_action(rep["recommended_orders"][0]["action"]) == []

    # Remaining-ticks ROI includes top play
    assert plan["remaining_ticks_roi"]["top_play"] is not None
    assert plan["remaining_ticks_roi"]["debt_interest_remaining_usd"] > 150_000.0


def test_live_cli_refuses_without_i_understand_live_and_dry_run_exits_zero(db, snapshot, capsys):
    _seed_live_like_db(db, snapshot)
    assert pdc.main(["--db", str(db.path), "--live"]) == 2
    assert pdc.main(["--db", str(db.path), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "dry_run_readonly"
    assert out["execution"] == []


def test_execute_enforces_approval_gate_and_blocks_unauthorized_spend(db, snapshot, catalog):
    _seed_live_like_db(db, snapshot)
    plan = pdc.build_deal_closer_plan(db.path, catalog)
    client = FakeClient()
    gate = ApprovalGate(db)

    # 1. Dry-run never calls client
    dry_res = pdc.execute_deal_closer_plan(db, client, plan, live=False, approval_gate=gate)
    assert dry_res and all(r["status"] == "dry_run" for r in dry_res)
    assert client.posts == []

    # 2. Live mode WITHOUT Navasini/Karan approval: spend batches (`accept_contracts`, `buy_repair_supply`)
    #    MUST pause on `awaiting_approval` with zero client spend!
    live_blocked = pdc.execute_deal_closer_plan(
        db,
        client,
        plan,
        live=True,
        approval_gate=gate,
        allowed_kinds={"accept_contracts", "buy_repair_supply"},
    )
    assert len(live_blocked) == 2
    assert all(r["status"] == "awaiting_approval" for r in live_blocked)
    assert client.posts == []

    # Unauthorized approvers rejected
    for bad in ("agent", "claude", "jalaj"):
        with pytest.raises(PermissionError):
            gate.issue_grant(approver=bad, scopes=("spend",), max_usd=100_000.0)

    # 3. Navasini approves pending spend requests -> execution succeeds via Dispatcher!
    pending = gate.list_requests(status="pending")
    assert len(pending) == 2
    for req in pending:
        gate.issue_grant(approver="navasini", scopes=("spend",), request_id=req["id"], reason="Approved P2P closer")

    live_ok = pdc.execute_deal_closer_plan(
        db,
        client,
        plan,
        live=True,
        approval_gate=gate,
        allowed_kinds={"accept_contracts", "buy_repair_supply"},
    )
    assert all(r["status"] == "queued" for r in live_ok)
    assert len(client.posts) == 2
    assert all(p[2].approver == "navasini" for p in client.posts)


def test_avionics_deficit_rationale_and_blueprint_license_contracts(db, snapshot, catalog):
    _seed_live_like_db(db, snapshot)
    # Force avionics shortage (0.081 t < 0.51 t) matching live t4977 state
    snap = db.latest_state_snapshot()
    snap["inventories"]["leo_return"]["avionics"] = 0.081
    snap["company"]["inventories"]["leo_return"]["avionics"] = 0.081
    db.save_state_snapshot(4541, True, snap)

    # Add incoming blueprint_license contracts for active listings bp-42652 ($3900), bp-39366 ($25k), bp-41677 ($12k)
    db.save_p2p_contracts(
        [
            {
                "id": "p2p-bp-hybrid-ok",
                "status": "proposed",
                "proposer_id": "co-37003",
                "counterparty_id": "co-36917",
                "payment": 3_900.0,
                "deadline_tick": 4800,
                "terms": {"kind": "blueprint_license", "blueprint_id": "bp-42652"},
            },
            {
                "id": "p2p-bp-yard-ok",
                "status": "proposed",
                "proposer_id": "co-37003",
                "counterparty_id": "co-36917",
                "payment": 25_000.0,
                "deadline_tick": 4800,
                "terms": {"kind": "blueprint_license", "blueprint_id": "bp-39366"},
            },
            {
                "id": "p2p-bp-heavy-lowball",
                "status": "proposed",
                "proposer_id": "co-37003",
                "counterparty_id": "co-36917",
                "payment": 5_000.0,  # below $12,000 floor for bp-41677
                "deadline_tick": 4800,
                "terms": {"kind": "blueprint_license", "blueprint_id": "bp-41677"},
            },
            {
                "id": "p2p-bp-heavy-ok",
                "status": "proposed",
                "proposer_id": "co-37003",
                "counterparty_id": "co-36917",
                "payment": 12_000.0,
                "deadline_tick": 4800,
                "terms": {"kind": "blueprint_license", "blueprint_id": "bp-41677"},
            },
            {
                "id": "p2p-bp-expired",
                "status": "proposed",
                "proposer_id": "co-37003",
                "counterparty_id": "co-36917",
                "payment": 25_000.0,
                "deadline_tick": 4540,  # expired at tick 4541
                "terms": {"kind": "blueprint_license", "blueprint_id": "bp-39366"},
            },
        ],
        tick=4541,
    )

    plan = pdc.build_deal_closer_plan(db.path, catalog, remaining_ticks=800)

    # Fix (b): avionics shortage prints '<' / 'AVIONICS SHORTAGE', NEVER '0.081t >= 0.51t'
    repair_play = next(p for p in plan["remaining_ticks_roi"]["ranked_plays"] if p["play_id"] == "repair_leo_solar_sats")
    assert "AVIONICS SHORTAGE" in repair_play["rationale"]
    assert "0.081t < 0.51t" in repair_play["rationale"]
    assert ">=" not in repair_play["rationale"]

    # Fix (c): exact blueprint_license acceptance & deadline/floor enforcement
    acc_ids = {c["contract_id"] for c in plan["incoming_contracts"] if c["acceptable"]}
    assert {"p2p-bp-hybrid-ok", "p2p-bp-yard-ok", "p2p-bp-heavy-ok"}.issubset(acc_ids)
    assert "p2p-bp-heavy-lowball" not in acc_ids
    assert "p2p-bp-expired" not in acc_ids
