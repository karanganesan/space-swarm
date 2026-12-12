"""Tests for scripts/final_nev_rescue.py (read-only ROI comparison, stage builders, ApprovalGate)."""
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
from scripts import final_nev_rescue as fnr


class FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, list[dict], object, float]] = []

    def post_actions(self, actions, key, *, approval=None, estimated_usd=0.0):
        self.posts.append((key, actions, approval, float(estimated_usd)))
        return {"ok": True, "queued": len(actions), "deduplicated": False}


def _seed_rescue_db(
    db,
    snapshot,
    *,
    tick: int = 4970,
    cash: float = 181_000.0,
    debt: float = 1_300_000.0,
    recovered_boosters_earth: int = 2,
    shipyard_hp: float = 0.05,
    sat_hp: float = 0.13,
    include_rescue_lifter: bool = False,
):
    snap = copy.deepcopy(snapshot)
    snap["tick"] = tick
    snap["cash"] = cash
    snap["cash_usd"] = cash
    snap["credit_debt"] = debt
    snap["company"]["cash"] = cash
    snap["company"]["credit_debt"] = debt
    snap["company"]["recovered_boosters_earth"] = recovered_boosters_earth
    snap["inventories"] = {
        "earth_jiuquan": {"lox": 2.0, "lch4": 1.4, "lh2": 1.2},
        "leo_return": {"avionics": 0.081, "structural_parts": 1.41},
    }
    snap["company"]["inventories"] = copy.deepcopy(snap["inventories"])
    asms = {
        "asm-41201": {"assembly_id": "asm-41201", "node_id": "leo_return", "health": sat_hp, "cost_basis": 106_680.0},
        "asm-41250": {"assembly_id": "asm-41250", "node_id": "leo_return", "health": sat_hp, "cost_basis": 106_680.0},
        "asm-41261": {"assembly_id": "asm-41261", "node_id": "leo_return", "health": sat_hp, "cost_basis": 106_680.0},
        "asm-41281": {"assembly_id": "asm-41281", "node_id": "leo_return", "health": sat_hp, "cost_basis": 106_680.0},
        "asm-39851": {"assembly_id": "asm-39851", "node_id": "leo_return", "health": shipyard_hp, "cost_basis": 105_840.0},
    }
    if include_rescue_lifter:
        asms["asm-rescue-99"] = {
            "assembly_id": "asm-rescue-99",
            "label": fnr.RESCUE_LABEL,
            "blueprint_id": fnr.RESCUE_BLUEPRINT_ID,
            "node_id": "earth_jiuquan",
            "in_transit": False,
            "health": 1.0,
        }
    snap["assemblies"] = asms
    snap["company"]["assemblies"] = copy.deepcopy(asms)
    db.save_state_snapshot(tick, True, snap)
    db.set_meta("home_spaceport_id", "earth_jiuquan")
    db.record_epoch_reset(1, None, 0, tick, "test")

    db.save_market_snapshot(
        tick,
        "macro",
        {"tick": tick, "sectors": {"beamed_energy": {"clearing_price_usd": 159.3, "saturation_ratio": 3.1}}},
    )
    db.save_market_snapshot(tick, "orderbook", {"tick": tick, "orders": []})


def test_analyze_final_nev_rescue_readonly_compares_a_b_c_with_booster_discount(db, snapshot, catalog):
    _seed_rescue_db(db, snapshot, tick=4970, cash=181_000.0, debt=1_300_000.0, recovered_boosters_earth=2, shipyard_hp=0.05)

    res = fnr.analyze_final_nev_rescue(db.path, catalog, target_tick=5760)
    assert res["remaining_ticks"] == 790
    assert {o["option"] for o in res["options"]} == {"A", "B", "C"}
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0

    opt_a = next(o for o in res["options"] if o["option"] == "A")
    bd = opt_a["breakdown"]
    # Reused Stage-1 booster (-62% S1 discount) drops Jiuquan Starter Lifter well below full $167k
    assert 80_000.0 <= bd["lifter_build_usd"] <= 115_000.0
    assert bd["fuel_cost_usd"] > 50_000.0
    assert bd["avionics_cargo_t"] == pytest.approx(2.0)
    assert bd["parts_cargo_t"] == pytest.approx(9.5)
    assert bd["shipyard_repairable"] is False  # hp == 0.05 wreck threshold
    assert len(bd["alive_solar_sats"]) == 4
    assert opt_a["cash_shortfall_usd"] == pytest.approx(max(0.0, opt_a["cash_needed_usd"] - 181_000.0), abs=0.02)

    # When cash clears threshold, ETA is 0 ticks / READY NOW
    _seed_rescue_db(db, snapshot, tick=4975, cash=400_000.0, recovered_boosters_earth=2)
    res_ready = fnr.analyze_final_nev_rescue(db.path, catalog, target_tick=5760)
    opt_a2 = next(o for o in res_ready["options"] if o["option"] == "A")
    assert opt_a2["cash_shortfall_usd"] == 0.0
    assert opt_a2["eta_ticks"] == 0 and opt_a2["eta_minutes"] == 0.0


def test_rescue_stages_validate_and_enforce_navasini_karan_approval_gate(db, snapshot, catalog, capsys):
    _seed_rescue_db(db, snapshot, tick=4970, cash=400_000.0, shipyard_hp=0.05, include_rescue_lifter=True)

    # CLI guardrails
    assert fnr.main(["--db", str(db.path), "--live", "--stage", "prep"]) == 2
    assert fnr.main(["--db", str(db.path), "--live", "--i-understand-live"]) == 2
    assert fnr.main(["--db", str(db.path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "dry_run_readonly" and payload["execution"] == []

    analysis = fnr.analyze_final_nev_rescue(db.path, catalog, target_tick=5760)
    client = FakeClient()
    gate = ApprovalGate(db)

    conn = fnr.open_readonly_db(db.path)
    try:
        prep_batches = fnr.build_stage_batches(analysis, conn, catalog, stage="prep")
        launch_batches = fnr.build_stage_batches(analysis, conn, catalog, stage="launch")
        repair_batches = fnr.build_stage_batches(analysis, conn, catalog, stage="repair")
    finally:
        conn.close()

    # Validate every generated action batch against server schema
    for blist in (prep_batches, launch_batches, repair_batches):
        assert blist
        for b in blist:
            assert A.validate_batch(b["actions"]) == []

    # Repair skips wrecked asm-39851 (hp <= 0.05) and targets the 4 alive solar sats
    repaired_ids = [a["assembly_id"] for a in repair_batches[0]["actions"]]
    assert set(repaired_ids) == set(fnr.LEO_SOLAR_SATS)
    assert "asm-39851" not in repaired_ids

    # Live prep MUST pause on awaiting_approval without Navasini/Karan grant (zero spend!)
    res_blocked = fnr.execute_rescue_stage(db, client, prep_batches, tick=4970, live=True, approval_gate=gate)
    assert all(r["status"] == "awaiting_approval" for r in res_blocked)
    assert client.posts == []

    # Launch batch MUST pause on awaiting_approval (launch scope!)
    res_launch_blocked = fnr.execute_rescue_stage(db, client, launch_batches, tick=4970, live=True, approval_gate=gate)
    assert res_launch_blocked[-1]["status"] == "awaiting_approval"

    # Navasini approves pending requests -> prep and launch execute cleanly via Dispatcher!
    for req in gate.list_requests(status="pending"):
        gate.issue_grant(approver="navasini", scopes=tuple(req["scopes"]), request_id=req["id"], reason="Approved rescue")

    res_prep_ok = fnr.execute_rescue_stage(db, client, prep_batches, tick=4971, live=True, approval_gate=gate)
    assert all(r["status"] == "queued" for r in res_prep_ok)

    res_launch_ok = fnr.execute_rescue_stage(db, client, [launch_batches[-1]], tick=4971, live=True, approval_gate=gate)
    assert res_launch_ok[0]["status"] == "queued"
    launch_act = client.posts[-1][1][0]
    assert launch_act["kind"] == "launch_transit"
    assert launch_act["destination_node"] == "leo_return"
    assert launch_act["cargo"] == {"avionics": 2.0, "structural_parts": 9.5}
    assert client.posts[-1][2].approver == "navasini"
