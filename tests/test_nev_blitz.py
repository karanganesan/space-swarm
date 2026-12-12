"""Comprehensive tests for Track C: NEV Blitz & RFP Sniper automation profile.

Covers:
  1. Dry-run isolation & pure read-only `plan_nev_blitz()` preview
  2. `RfpSniperMission`: open/unbid/deadline/profitability filtering, persistent DB meta dedup,
     cash floor & max_rfp_bids_per_tick caps, and exact 10% bond `estimated_usd`
  3. `RevenueFleetMission`: beamed solar power & orbital compute ROI ranking, downlink bandwidth
     & thermal sizing, macro saturation responsiveness, and `albion-site-guardian` binding
  4. Recovered booster utilization (`w.recovered_boosters` -> -62% Stage 1 build discount)
  5. Venture Credit scaling guardrails (post-orbit only, <= $2.5M cap, net-NEV positive, exact 2% fee)
  6. Utility tariff & peering optimization (`set_peering_policy`, `set_utility_tariff`, `set_earth_pad_tariff`)
  7. Live execution safety with `ApprovalGate`: clean `awaiting_approval` pause when unapproved,
     unblocking once Navasini or Karan approves, and zero direct `SpaceRaceClient` bypasses.
"""
from __future__ import annotations

import copy
import inspect
import json
from pathlib import Path

import pytest

from groundseg import actions as A
from groundseg.approval import ApprovalGate
from groundseg.daemon import nev_blitz as nb
from groundseg.daemon.control import Dispatcher
from groundseg.daemon.nev_blitz import (
    BOOSTER_STAGE1_REUSE_DISCOUNT,
    NevBlitzConfig,
    RevenueFleetMission,
    RfpSniperMission,
    TollboothIntelMission,
    ZeroGReturnMission,
    analyze_recovered_boosters,
    blueprint_bom,
    build_nev_blitz_scheduler,
    design_compute_satellite_option,
    design_power_satellite_option,
    plan_nev_blitz,
    rank_revenue_options,
    requires_orbital_fabrication,
)
from groundseg.daemon.world import build_world


class FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, list[dict], object, float]] = []

    def post_actions(self, actions, key, *, approval=None, estimated_usd=0.0):
        self.posts.append((key, actions, approval, float(estimated_usd)))
        return {"ok": True, "queued": len(actions), "deduplicated": False}


def seed_world(
    db,
    snapshot,
    *,
    tick: int = 10,
    cash: float = 4_000_000.0,
    credit_debt: float = 0.0,
    earth_orbit_achieved: bool = False,
    recovered_boosters: list | None = None,
    extra_assemblies: dict | None = None,
    extra_blueprints: dict | None = None,
    peering_configured: bool = False,
    pad_public: bool = False,
):
    snap = copy.deepcopy(snapshot)
    snap["tick"] = tick
    snap["cash"] = cash
    snap["cash_usd"] = cash
    snap["credit_debt"] = credit_debt
    snap.setdefault("company", {})["cash"] = cash
    snap["company"]["credit_debt"] = credit_debt
    snap["company"]["earth_orbit_achieved"] = earth_orbit_achieved
    snap.setdefault("score", {})["earth_orbit_achieved"] = earth_orbit_achieved
    if recovered_boosters is not None:
        snap["recovered_boosters"] = list(recovered_boosters)
        snap["company"]["recovered_boosters"] = list(recovered_boosters)
    if extra_assemblies:
        snap.setdefault("assemblies", {}).update(extra_assemblies)
        snap["company"].setdefault("assemblies", {}).update(extra_assemblies)
    if extra_blueprints:
        snap.setdefault("blueprints", {}).update(extra_blueprints)
        snap["company"].setdefault("blueprints", {}).update(extra_blueprints)
    if peering_configured:
        snap["max_auto_relay_fee"] = 250.0
        snap["max_auto_pad_fee"] = 25_000.0
        snap["company"]["max_auto_relay_fee"] = 250.0
        snap["company"]["max_auto_pad_fee"] = 25_000.0
    if pad_public and "earth_jiuquan" in snap.get("earth_pads", {}):
        snap["earth_pads"]["earth_jiuquan"]["public_access"] = True
        snap["company"]["earth_pads"]["earth_jiuquan"]["public_access"] = True

    db.save_state_snapshot(tick, True, snap)
    db.set_meta("home_spaceport_id", "earth_jiuquan")
    db.set_meta("company_id", "co-36917")
    db.record_epoch_reset(1, None, 0, tick, "test_boot")
    return snap


def emit_receipt(db, seq: int, tick: int, summary: str, *, ok: bool = True, created_id: str | None = None):
    db.ingest_packets(
        1,
        [{
            "seq": seq,
            "tick": tick,
            "kind": "action_receipt",
            "data": {"ok": ok, "summary": summary, "created_id": created_id, "tick": tick},
        }],
        "ws",
    )


def seed_rfps(db, tick: int, rfps: list[dict]):
    db.save_market_snapshot(tick, "rfps", {"tick": tick, "rfps": rfps})


# --------------------------------------------------------------------------- 1. Safety & Dry-run isolation
def test_nev_blitz_never_imports_or_bypasses_client():
    src = Path(inspect.getsourcefile(nb)).read_text()
    assert "SpaceRaceClient" not in src or all(
        line.strip().startswith(("#", '"', "'", "*")) or "NEVER" in line
        for line in src.splitlines()
        if "SpaceRaceClient" in line
    )
    assert "post_actions(" not in src


def test_plan_nev_blitz_is_pure_read_only_and_complete(db, snapshot, catalog):
    seed_world(
        db,
        snapshot,
        tick=100,
        cash=3_200_000.0,
        earth_orbit_achieved=True,
        recovered_boosters=[{"id": "bst-1", "blueprint_id": "bp_starter_lifter_mk1"}],
    )
    seed_rfps(
        db,
        100,
        [{
            "id": "rfp-leo-1",
            "title": "Deliver 8t LOX to LEO",
            "status": "open",
            "ceiling_payout": 450_000.0,
            "bid_deadline_tick": 140,
            "bid_count": 1,
            "commodity": "lox",
            "quantity": 8.0,
            "node_id": "leo_return",
        }],
    )

    plan = plan_nev_blitz(db, catalog)
    assert plan["tick"] == 100
    assert plan["earth_orbit_achieved"] is True
    assert plan["recovered_boosters"]["recovered_count"] == 1
    assert plan["recovered_boosters"]["discount_rate"] == pytest.approx(0.62)
    assert len(plan["revenue_options"]) >= 2
    assert len(plan["rfp_recommendations"]) == 1
    assert plan["rfp_recommendations"][0]["eligible"] is True
    assert "recommendation" in plan["credit_recommendation"]
    assert "playbook" in plan and len(plan["playbook"]["ranked_plays"]) >= 4
    assert [a["mission"] for a in plan["next_queued_actions"]] == [
        "first_orbit",
        "rfp_sniper",
        "revenue_fleet",
        "zero_g_return",
        "tollbooth_intel",
    ]

    # Must NEVER mutate outbox, live/dryrun mission meta, or approval requests
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0
    assert db.get_meta("mission:rfp_sniper") is None
    assert db.get_meta("mission:revenue_fleet") is None


def test_dry_run_scheduler_never_posts_and_isolates_state(db, snapshot, catalog):
    seed_world(db, snapshot, tick=100, cash=3_500_000.0, earth_orbit_achieved=True)
    seed_rfps(
        db,
        100,
        [{
            "id": "rfp-dry-1",
            "status": "open",
            "ceiling_payout": 500_000.0,
            "bid_deadline_tick": 130,
            "bid_count": 0,
        }],
    )
    client = FakeClient()
    dx = Dispatcher(db, client, live=False)
    sched = build_nev_blitz_scheduler(db, dx, catalog, blitz_cfg=NevBlitzConfig(allow_unqualified=True))
    res = sched.tick(build_world(db))

    assert client.posts == []
    assert "dry_run" in res["rfp_sniper"]
    assert "dry_run" in res["revenue_fleet"]
    assert db.get_meta("mission:first_orbit") is None
    assert db.get_meta("mission:rfp_sniper") is None
    assert db.get_meta("mission:revenue_fleet") is None
    statuses = [r[0] for r in db.conn.execute("SELECT status FROM outbox").fetchall()]
    assert statuses and all(s == "dry_run" for s in statuses)


# --------------------------------------------------------------------------- 2. RFP Sniper dedup, deadline, bond
def test_rfp_sniper_filters_deadlines_profitability_caps_and_dedups(db, snapshot, catalog):
    seed_world(db, snapshot, tick=100, cash=1_000_000.0, earth_orbit_achieved=True)
    seed_rfps(
        db,
        100,
        [
            {
                "id": "rfp-expired",
                "status": "open",
                "ceiling_payout": 600_000.0,
                "bid_deadline_tick": 99,
                "bid_count": 0,
            },
            {
                "id": "rfp-too-far",
                "status": "open",
                "ceiling_payout": 600_000.0,
                "bid_deadline_tick": 400,  # > 120 tick snipe window
                "bid_count": 0,
            },
            {
                "id": "rfp-unprofitable",
                "status": "open",
                "ceiling_payout": 100_000.0,
                "estimated_cost_usd": 120_000.0,
                "bid_deadline_tick": 115,
                "bid_count": 0,
            },
            {
                "id": "rfp-already-bid-server",
                "status": "open",
                "ceiling_payout": 500_000.0,
                "bid_deadline_tick": 115,
                "bid_count": 1,
                "my_bid": 450_000.0,
            },
            {
                "id": "rfp-good-1",
                "status": "open",
                "ceiling_payout": 600_000.0,
                "estimated_cost_usd": 200_000.0,
                "bid_deadline_tick": 120,
                "bid_count": 1,
            },
            {
                "id": "rfp-good-2",
                "status": "open",
                "ceiling_payout": 500_000.0,
                "estimated_cost_usd": 180_000.0,
                "bid_deadline_tick": 125,
                "bid_count": 2,
            },
            {
                "id": "rfp-good-3",
                "status": "open",
                "ceiling_payout": 400_000.0,
                "estimated_cost_usd": 150_000.0,
                "bid_deadline_tick": 130,
                "bid_count": 0,
            },
        ],
    )

    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("spend",), max_usd=500_000.0, reason="RFP test")
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    cfg = NevBlitzConfig(cash_floor_usd=750_000.0, max_rfp_bids_per_tick=2, rfp_snipe_window_ticks=120)
    sniper = RfpSniperMission(cfg, db, dx, catalog)

    out = sniper.tick(build_world(db))
    assert "queued" in out
    assert len(client.posts) == 1
    _, batch, _, est_usd = client.posts[0]
    assert len(batch) == 2
    bid_ids = [a["rfp_id"] for a in batch]
    assert bid_ids == ["rfp-good-1", "rfp-good-2"]
    assert A.validate_batch(batch) == []

    expected_bond = round(sum(0.10 * a["ask_payout"] for a in batch), 2)
    assert est_usd == pytest.approx(expected_bond, abs=0.01)

    # Confirm receipts -> persisted in DB meta
    emit_receipt(db, 1, 101, "Submitted bid on rfp-good-1")
    emit_receipt(db, 2, 101, "Submitted bid on rfp-good-2")
    assert "confirmed RFP bids" in sniper.tick(build_world(db))

    saved_meta = db.get_meta("mission:rfp_sniper")
    assert "rfp-good-1" in saved_meta["bid_rfp_ids"]
    assert "rfp-good-2" in saved_meta["bid_rfp_ids"]

    # Restart simulation: brand-new RfpSniperMission must NEVER re-bid rfp-good-1 or rfp-good-2
    sniper2 = RfpSniperMission(cfg, db, dx, catalog)
    out2 = sniper2.tick(build_world(db))
    assert "queued" in out2
    _, batch2, _, _ = client.posts[-1]
    assert [a["rfp_id"] for a in batch2] == ["rfp-good-3"]


# --------------------------------------------------------------------------- 3. Power & Compute ROI planning
def test_beamed_power_and_compute_roi_designs_and_sizing(db, snapshot, catalog):
    seed_world(db, snapshot, tick=50, cash=4_000_000.0, earth_orbit_achieved=True)
    w = build_world(db)

    geo = design_power_satellite_option("geo_ring", catalog, spaceport_id="earth_jiuquan", tx_count=2)
    sso = design_power_satellite_option("sso_polar", catalog, spaceport_id="earth_jiuquan", tx_count=2)
    leo = design_power_satellite_option("leo_return", catalog, spaceport_id="earth_jiuquan", tx_count=2)

    # Blueprint must contain all required hardened modules & pass schema validation
    for opt in (geo, sso, leo):
        mods = set(opt["modules"])
        assert {"solar_power_transmitter", "solar_array", "radiator", "battery_bank"}.issubset(mods)
        assert A.validate_action(opt["blueprint_action"]) == []
        assert opt["site_autonomy_program"] == "albion-site-guardian"

    # GEO has highest coupling (1.00) & duty (0.98) -> fastest payback
    assert geo["payback_ticks"] < sso["payback_ticks"] < leo["payback_ticks"]

    # Compute cluster sizing adapts to downlink bandwidth
    w_low_bw = copy.deepcopy(w)
    w_low_bw.node_links["geo_ring"] = {"pass_bandwidth_kbps": 6_000.0, "tier": "high_gain_pass"}
    comp_low = design_compute_satellite_option("geo_ring", catalog, w_low_bw, spaceport_id="earth_jiuquan")
    assert comp_low["roi"]["cluster_count"] == 1
    assert comp_low["frame"] == "frame_orbital"
    assert A.validate_action(comp_low["blueprint_action"]) == []

    w_high_bw = copy.deepcopy(w)
    w_high_bw.node_links["leo_return"] = {"pass_bandwidth_kbps": 150_000.0, "tier": "high_gain_pass"}
    comp_high = design_compute_satellite_option("leo_return", catalog, w_high_bw, spaceport_id="earth_jiuquan")
    assert comp_high["roi"]["cluster_count"] >= 2
    assert comp_high["revenue_per_tick_usd"] > comp_low["revenue_per_tick_usd"]

    # Macro saturation shifts rankings dynamically
    db.save_market_snapshot(
        50,
        "macro",
        {
            "tick": 50,
            "sectors": {
                "beamed_energy": {"base_price_usd": 480.0, "demand_capacity": 100.0, "tick_world_supply": 500.0},
                "orbital_compute": {"base_price_usd": 620.0, "demand_capacity": 100.0, "tick_world_supply": 0.0},
            },
        },
    )
    ranked = rank_revenue_options(db, w, catalog, NevBlitzConfig())
    assert ranked[0]["category"] == "orbital_compute"


def test_revenue_fleet_builds_satellite_and_binds_site_guardian(db, snapshot, catalog):
    # Phase B: operational orbital shipyard_core + off-Earth BOM at leo_return unlocks local fabrication of solar_power_transmitter
    snap = seed_world(
        db,
        snapshot,
        tick=50,
        cash=3_500_000.0,
        earth_orbit_achieved=True,
        peering_configured=True,
        pad_public=True,
        extra_blueprints={
            "bp_leo_yard": {
                "id": "bp_leo_yard",
                "name": "albion-leo-shipyard",
                "frame": "frame_orbital",
                "modules": ["shipyard_core", "solar_array", "radiator", "battery_bank"],
                "shipyard_capacity_t": 120.0,
            }
        },
        extra_assemblies={
            "asm_leo_yard": {
                "assembly_id": "asm_leo_yard",
                "label": "LEO Shipyard",
                "blueprint_id": "bp_leo_yard",
                "node_id": "leo_return",
                "in_transit": False,
                "policy": {},
                "utility_tariff": {},
            }
        },
    )
    snap["inventories"]["leo_return"] = {
        "structural_parts": 30.0,
        "avionics": 10.0,
        "refined_rare": 5.0,
        "zero_g_semiconductors": 5.0,
    }
    snap["company"]["inventories"]["leo_return"] = dict(snap["inventories"]["leo_return"])
    db.save_state_snapshot(50, True, snap)

    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="karan", scopes=("all",), max_usd=2_000_000.0, reason="Fleet build")
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    cfg = NevBlitzConfig(
        enable_power_fleet=True,
        enable_compute_fleet=False,
        enable_utility_optimization=False,
        target_power_node="geo_ring",
        max_power_sats=1,
        allow_unqualified=True,
    )
    rev = RevenueFleetMission(cfg, db, dx, catalog)

    # 1. Register blueprint
    assert "queued" in rev.tick(build_world(db))
    bp_act = client.posts[-1][1][0]
    assert bp_act["kind"] == "register_blueprint"
    assert "solar_power_transmitter" in bp_act["modules"]
    assert "solar_array" in bp_act["modules"]
    assert "radiator" in bp_act["modules"]
    assert "battery_bank" in bp_act["modules"]
    emit_receipt(db, 1, 51, f"Registered {bp_act['name']}", created_id="bp-sbs-1")
    assert rev.tick(build_world(db)) == "confirmed"

    # 2. Fabricate power satellite in orbit via use_local_fabrication=True ($0 cash!)
    assert "queued" in rev.tick(build_world(db))
    build_act = client.posts[-1][1][0]
    assert build_act["kind"] == "build_assembly"
    assert build_act["blueprint_id"] == "bp-sbs-1"
    assert build_act["node_id"] == "leo_return"
    assert build_act["use_local_fabrication"] is True
    assert client.posts[-1][3] == pytest.approx(0.0)
    emit_receipt(db, 2, 52, f"Built {build_act['label']}", created_id="asm-sbs-1")
    assert rev.tick(build_world(db)) == "confirmed"

    # Put built satellite into world snapshot so autonomy upload + bind triggers
    snap = db.latest_state_snapshot()
    snap["assemblies"]["asm-sbs-1"] = {
        "assembly_id": "asm-sbs-1",
        "label": build_act["label"],
        "blueprint_id": "bp-sbs-1",
        "node_id": "leo_return",
        "in_transit": False,
        "site_autonomy_program_id": None,
        "policy": {},
        "utility_tariff": {},
    }
    snap["tick"] = 53
    db.save_state_snapshot(53, True, snap)

    # 3. Upload albion-site-guardian
    assert "queued" in rev.tick(build_world(db))
    up_act = client.posts[-1][1][0]
    assert up_act["kind"] == "upload_site_autonomy"
    emit_receipt(db, 3, 54, f"Compiled {up_act['name']}", created_id="edge-guardian-1")
    assert rev.tick(build_world(db)) == "confirmed"

    # 4. Bind albion-site-guardian to asm-sbs-1
    assert "queued" in rev.tick(build_world(db))
    bind_act = client.posts[-1][1][0]
    assert bind_act == {
        "kind": "bind_site_autonomy",
        "assembly_id": "asm-sbs-1",
        "program_id": "edge-guardian-1",
    }
    emit_receipt(db, 4, 55, "Bound site autonomy to asm-sbs-1")
    assert rev.tick(build_world(db)) == "confirmed"


# --------------------------------------------------------------------------- 4. Recovered booster awareness
def test_recovered_booster_utilization_applies_62pct_stage1_discount(db, snapshot, catalog):
    seed_world(
        db,
        snapshot,
        tick=60,
        cash=3_000_000.0,
        earth_orbit_achieved=True,
        recovered_boosters=[{"id": "booster-core-1", "blueprint_id": "bp_starter_lifter_mk1"}],
        peering_configured=True,
        pad_public=True,
    )
    w = build_world(db)
    info = analyze_recovered_boosters(w, catalog)
    assert info["recovered_count"] == 1
    assert info["discount_rate"] == pytest.approx(BOOSTER_STAGE1_REUSE_DISCOUNT)
    best = info["best_blueprint"]
    assert best is not None
    assert best["blueprint_id"] == "bp_starter_lifter_mk1"
    assert best["savings_usd"] > 0.0
    assert best["discounted_build_cost_usd"] < best["full_build_cost_usd"]
    expected_savings = best["full_build_cost_usd"] * best["stage1_cost_share"] * 0.62
    assert best["savings_usd"] == pytest.approx(expected_savings, rel=1e-3)
    assert best["discounted_build_cost_usd"] == pytest.approx(
        best["full_build_cost_usd"] - best["savings_usd"], abs=0.02
    )

    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("spend",), max_usd=1_000_000.0)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    rev = RevenueFleetMission(
        NevBlitzConfig(enable_utility_optimization=False),
        db,
        dx,
        catalog,
    )
    out = rev.tick(w)
    assert "reusing recovered booster" in out and "queued" in out
    _, batch, _, est_usd = client.posts[-1]
    assert batch[0]["kind"] == "build_assembly"
    assert batch[0]["blueprint_id"] == "bp_starter_lifter_mk1"
    assert est_usd == pytest.approx(best["discounted_build_cost_usd"], abs=0.05)


# --------------------------------------------------------------------------- 5. Venture Credit scaling guardrails
def test_credit_scaling_post_orbit_only_cap_and_origination_fee(db, snapshot, catalog):
    # Pre-orbit: must wait and never draw credit
    seed_world(db, snapshot, tick=20, cash=800_000.0, credit_debt=0.0, earth_orbit_achieved=False)
    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="karan", scopes=("all",), max_usd=1_000_000.0)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    cfg = NevBlitzConfig(
        cash_floor_usd=750_000.0,
        enable_power_fleet=True,
        enable_compute_fleet=False,
        enable_utility_optimization=False,
        enable_credit_scaling=True,
    )
    rev = RevenueFleetMission(cfg, db, dx, catalog)
    assert "waiting for earth_orbit_achieved" in rev.tick(build_world(db))
    assert client.posts == []

    # Post-orbit with tight cash: register blueprint first, then draw credit with exact 2% origination fee
    seed_world(db, snapshot, tick=30, cash=800_000.0, credit_debt=0.0, earth_orbit_achieved=True)
    # Register blueprint
    assert "queued" in rev.tick(build_world(db))
    bp_name = client.posts[-1][1][0]["name"]
    emit_receipt(db, 1, 31, f"Registered {bp_name}", created_id="bp-sbs-credit")
    assert rev.tick(build_world(db)) == "confirmed"

    # Now cash is $800k, floor is $750k -> spendable $50k, build costs ~$179k -> shortfall ~$129k -> draw_credit!
    out = rev.tick(build_world(db))
    assert "draw Venture Credit" in out and "queued" in out
    _, batch, _, est_usd = client.posts[-1]
    assert batch[0]["kind"] == "draw_credit"
    draw_amt = float(batch[0]["amount"])
    assert 0.0 < draw_amt <= 2_500_000.0
    assert est_usd == pytest.approx(round(0.02 * draw_amt, 2), abs=0.01)

    # Cap check: if debt is already $2.48M and shortfall is ~$129k, must decline (never exceed $2.5M)
    emit_receipt(db, 2, 32, f"Drew credit {draw_amt}")
    assert rev.tick(build_world(db)) == "confirmed"
    seed_world(db, snapshot, tick=35, cash=800_000.0, credit_debt=2_480_000.0, earth_orbit_achieved=True)
    out_cap = rev.tick(build_world(db))
    assert "credit scaling declined" in out_cap

    # Repay credit when fleet targets are satisfied and surplus cash exists above cash_floor_usd
    seed_world(db, snapshot, tick=40, cash=1_500_000.0, credit_debt=200_000.0, earth_orbit_achieved=True)
    rev_repay = RevenueFleetMission(
        NevBlitzConfig(
            cash_floor_usd=750_000.0,
            enable_power_fleet=False,
            enable_compute_fleet=False,
            enable_utility_optimization=False,
            enable_credit_scaling=True,
        ),
        db,
        dx,
        catalog,
    )
    out_repay = rev_repay.tick(build_world(db))
    assert "repay Venture Credit" in out_repay and "queued" in out_repay
    assert client.posts[-1][1][0] == {"kind": "repay_credit", "amount": 200_000.0}
    assert client.posts[-1][3] == pytest.approx(200_000.0, abs=0.01)


def test_rfp_sniper_respects_cash_floor_and_orbital_assembly_unlocks_revenue_fleet(db, snapshot, catalog):
    # Cash at floor ($750k) -> RFP sniper must refuse bond even if RFP is profitable
    seed_world(db, snapshot, tick=100, cash=750_000.0, earth_orbit_achieved=False)
    seed_rfps(
        db,
        100,
        [{
            "id": "rfp-floor-test",
            "status": "open",
            "ceiling_payout": 500_000.0,
            "estimated_cost_usd": 100_000.0,
            "bid_deadline_tick": 120,
            "bid_count": 0,
        }],
    )
    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=500_000.0)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    sniper = RfpSniperMission(NevBlitzConfig(cash_floor_usd=750_000.0), db, dx, catalog)
    out = sniper.tick(build_world(db))
    assert "no eligible" in out or "insufficient cash" in out
    assert client.posts == []

    # Assembly already in orbit (leo_return) unlocks RevenueFleetMission even if score flag is False
    seed_world(
        db,
        snapshot,
        tick=105,
        cash=3_000_000.0,
        earth_orbit_achieved=False,
        extra_assemblies={
            "asm_in_leo": {
                "assembly_id": "asm_in_leo",
                "label": "LEO Tug",
                "blueprint_id": "bp_starter_lifter_mk1",
                "node_id": "leo_return",
                "in_transit": False,
                "policy": {},
                "utility_tariff": {},
            }
        },
        peering_configured=True,
        pad_public=True,
    )
    rev = RevenueFleetMission(
        NevBlitzConfig(enable_utility_optimization=False, enable_compute_fleet=False),
        db,
        dx,
        catalog,
    )
    out_rev = rev.tick(build_world(db))
    assert "blueprint" in out_rev and "queued" in out_rev


# --------------------------------------------------------------------------- 6. Utility & peering optimization
def test_utility_tariff_and_peering_optimization(db, snapshot, catalog):
    extra_bp = {
        "bp_relay_depot": {
            "id": "bp_relay_depot",
            "name": "Orbital Relay & Depot",
            "frame": "frame_orbital",
            "modules": ["comms_relay", "power_beamer", "propellant_tank"],
            "comms_bandwidth": 125.0,
            "beam_capacity_kw": 140.0,
        }
    }
    extra_asm = {
        "asm_depot_1": {
            "assembly_id": "asm_depot_1",
            "label": "LEO Depot 1",
            "blueprint_id": "bp_relay_depot",
            "node_id": "leo_return",
            "in_transit": False,
            "fuel_lox_t": 20.0,
            "utility_tariff": {"public_access": False},
            "policy": {},
        }
    }
    seed_world(
        db,
        snapshot,
        tick=80,
        cash=3_500_000.0,
        earth_orbit_achieved=True,
        extra_blueprints=extra_bp,
        extra_assemblies=extra_asm,
    )
    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=500_000.0)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    rev = RevenueFleetMission(
        NevBlitzConfig(enable_power_fleet=False, enable_compute_fleet=False, enable_utility_optimization=True),
        db,
        dx,
        catalog,
    )

    # 1. set_peering_policy
    assert "queued" in rev.tick(build_world(db))
    assert client.posts[-1][1][0]["kind"] == "set_peering_policy"
    emit_receipt(db, 1, 81, "Updated peering policy")
    assert rev.tick(build_world(db)) == "confirmed"

    # 2. set_utility_tariff on asm_depot_1
    assert "queued" in rev.tick(build_world(db))
    tariff_act = client.posts[-1][1][0]
    assert tariff_act["kind"] == "set_utility_tariff"
    assert tariff_act["assembly_id"] == "asm_depot_1"
    assert tariff_act["tariff"]["public_access"] is True
    assert tariff_act["tariff"]["power_price_per_kwh"] > 0
    assert tariff_act["tariff"]["relay_price_per_cmd"] > 0
    emit_receipt(db, 2, 82, "Set utility tariff on asm_depot_1")
    assert rev.tick(build_world(db)) == "confirmed"

    # 3. set_earth_pad_tariff on earth_jiuquan
    assert "queued" in rev.tick(build_world(db))
    pad_act = client.posts[-1][1][0]
    assert pad_act["kind"] == "set_earth_pad_tariff"
    assert pad_act["spaceport_id"] == "earth_jiuquan"
    assert pad_act["public_access"] is True


# --------------------------------------------------------------------------- 7. Human Approval Gatekeeper (Navasini / Karan)
def test_live_rfp_and_revenue_pause_on_awaiting_approval_until_navasini_or_karan_approves(db, snapshot, catalog):
    seed_world(
        db,
        snapshot,
        tick=100,
        cash=3_500_000.0,
        earth_orbit_achieved=True,
        peering_configured=True,
        pad_public=True,
    )
    seed_rfps(
        db,
        100,
        [{
            "id": "rfp-gate-1",
            "title": "Lunar LOX Supply",
            "status": "open",
            "ceiling_payout": 500_000.0,
            "estimated_cost_usd": 150_000.0,
            "bid_deadline_tick": 130,
            "bid_count": 0,
        }],
    )

    client = FakeClient()
    gate = ApprovalGate(db)
    dx = Dispatcher(db, client, live=True, approval_gate=gate, require_human_approval=True)
    cfg = NevBlitzConfig(
        enable_rfp_sniper=True,
        enable_power_fleet=True,
        enable_compute_fleet=False,
        enable_utility_optimization=False,
        max_power_sats=1,
    )
    sniper = RfpSniperMission(cfg, db, dx, catalog)
    rev = RevenueFleetMission(cfg, db, dx, catalog)

    # Unauthorized approvers (agent, jalaj) must be rejected by ApprovalGate
    for bad_who in ("agent", "claude", "jalaj"):
        with pytest.raises(PermissionError):
            gate.issue_grant(approver=bad_who, scopes=("spend",), max_usd=500_000.0)

    # A. RFP sniper pauses cleanly on awaiting_approval without burning retries or marking RFP as bid
    for _ in range(5):
        out = sniper.tick(build_world(db))
        assert "awaiting_approval" in out
    assert client.posts == []
    assert sniper.state.get("halted") is None
    assert sniper.state.get("attempt", 0) == 0
    assert "rfp-gate-1" not in (sniper.state.get("bid_rfp_ids") or {})

    pending = gate.list_requests(status="pending")
    assert len(pending) == 1
    rfp_req = pending[0]
    assert "spend" in rfp_req["scopes"]
    # Exact 10% bond recorded on approval request
    assert rfp_req["estimated_usd"] == pytest.approx(0.10 * 480_000.0, abs=1.0)

    # Navasini approves the exact pending RFP request -> next tick executes immediately
    gate.issue_grant(approver="navasini", scopes=("spend",), request_id=rfp_req["id"], reason="Approved RFP bond")
    out_after = sniper.tick(build_world(db))
    assert "queued" in out_after
    assert len(client.posts) == 1
    assert client.posts[0][1][0]["kind"] == "submit_rfp_bid"
    assert client.posts[0][1][0]["rfp_id"] == "rfp-gate-1"
    assert client.posts[0][2].approver == "navasini"

    # B. RevenueFleetMission: register_blueprint is $0/non-gated so succeeds; build_assembly pauses on awaiting_approval
    assert "queued" in rev.tick(build_world(db))
    bp_name = client.posts[-1][1][0]["name"]
    assert client.posts[-1][1][0]["kind"] == "register_blueprint"
    emit_receipt(db, 10, 101, f"Registered {bp_name}", created_id="bp-sbs-gate")
    assert rev.tick(build_world(db)) == "confirmed"

    # build_assembly requires human spend approval -> pauses cleanly across multiple ticks
    posts_before = len(client.posts)
    for _ in range(4):
        out_b = rev.tick(build_world(db))
        assert "awaiting_approval" in out_b
    assert len(client.posts) == posts_before
    assert rev.state.get("halted") is None
    assert rev.state.get("attempt", 0) == 0

    build_reqs = gate.list_requests(status="pending")
    assert len(build_reqs) == 1
    build_req = build_reqs[0]
    assert "spend" in build_req["scopes"]
    assert build_req["estimated_usd"] == pytest.approx(105_840.0, abs=10.0)  # albion-leo-shipyard kit is built first

    # Karan approves the build request -> next tick immediately executes build_assembly!
    gate.issue_grant(approver="karan", scopes=("spend",), request_id=build_req["id"], reason="Approved SBS build")
    out_b2 = rev.tick(build_world(db))
    assert "queued" in out_b2
    assert len(client.posts) == posts_before + 1
    assert client.posts[-1][1][0]["kind"] == "build_assembly"
    assert client.posts[-1][2].approver == "karan"


# --------------------------------------------------------------------------- 8. Scheduler wiring
def test_build_nev_blitz_scheduler_wires_priorities_and_fault_responder(db, snapshot, catalog):
    seed_world(db, snapshot, tick=10, cash=4_000_000.0, earth_orbit_achieved=False)
    dx = Dispatcher(db, FakeClient(), live=False)
    sched = build_nev_blitz_scheduler(db, dx, catalog)

    assert sched.fault_responder is not None
    ordered = [(prio, m.name) for prio, _, m in sched._ordered_missions()]
    assert ordered == [
        (10, "first_orbit"),
        (20, "rfp_sniper"),
        (30, "revenue_fleet"),
        (40, "zero_g_return"),
        (50, "tollbooth_intel"),
    ]
    w = build_world(db)
    res = sched.tick(w)
    assert set(res) == {"fault_responder", "first_orbit", "rfp_sniper", "revenue_fleet", "zero_g_return", "tollbooth_intel"}
    status = sched.fleet_status(w)
    assert [m["name"] for m in status["missions"]] == [
        "first_orbit",
        "rfp_sniper",
        "revenue_fleet",
        "zero_g_return",
        "tollbooth_intel",
    ]

    # Toggling off zero_g_return & tollbooth_intel works cleanly
    sched_min = build_nev_blitz_scheduler(
        db,
        dx,
        catalog,
        blitz_cfg=NevBlitzConfig(enable_zero_g_return=False, enable_tollbooth_intel=False),
    )
    assert [(p, m.name) for p, _, m in sched_min._ordered_missions()] == [
        (10, "first_orbit"),
        (20, "rfp_sniper"),
        (30, "revenue_fleet"),
    ]


# --------------------------------------------------------------------------- 9. ZeroGReturnMission & ApprovalGate
def test_zero_g_return_mission_configures_lab_and_pauses_launch_until_navasini_approves(db, snapshot, catalog):
    extra_bp = {
        "bp_zg_lab": {
            "id": "bp_zg_lab",
            "name": "albion_biopharma_lab",
            "frame": "frame_orbital",
            "modules": ["shipyard_core", "solar_array", "radiator", "battery_bank", "cargo_bay"],
        },
        # Live catalog: zero_g_biopharma requires shipyard_core, so this must be skipped.
        "bp_fab_only": {
            "id": "bp_fab_only",
            "name": "albion-leo-fab",
            "frame": "frame_orbital",
            "modules": ["fabricator", "solar_array", "radiator", "battery_bank"],
        },
        "bp_capsule": {
            "id": "bp_capsule",
            "name": "albion_return_capsule",
            "frame": "frame_orbital",
            "modules": ["radiator"],
            "dry_mass_t": 5.8,
            "cargo_capacity_t": 6.0,
            "heatshield": {"diameter_m": 3.6, "ablator_mass_t": 0.85, "lift_to_drag": 0.35, "has_chutes": True},
        },
    }
    extra_asm = {
        "asm_aa_fab": {
            "assembly_id": "asm_aa_fab",
            "label": "LEO Fab (no shipyard_core)",
            "blueprint_id": "bp_fab_only",
            "node_id": "leo_return",
            "in_transit": False,
            "policy": {"recipe": None, "enabled": True},
            "utility_tariff": {},
        },
        "asm_zg_lab": {
            "assembly_id": "asm_zg_lab",
            "label": "LEO Biopharma Lab",
            "blueprint_id": "bp_zg_lab",
            "node_id": "leo_return",
            "in_transit": False,
            "policy": {"recipe": None, "enabled": True},
            "utility_tariff": {},
        },
        "asm_capsule": {
            "assembly_id": "asm_capsule",
            "label": "Return Capsule 1",
            "blueprint_id": "bp_capsule",
            "node_id": "leo_return",
            "in_transit": False,
            "fuel_lox_t": 2.1,
            "fuel_lh2_t": 0.4,
            "flight_programs": {},
            "policy": {},
            "utility_tariff": {},
        },
    }
    snap = seed_world(
        db,
        snapshot,
        tick=150,
        cash=3_000_000.0,
        earth_orbit_achieved=True,
        extra_blueprints=extra_bp,
        extra_assemblies=extra_asm,
    )
    snap["inventories"]["leo_return"] = {"zero_g_biopharma": 8.0}
    snap["company"]["inventories"]["leo_return"] = {"zero_g_biopharma": 8.0}
    db.save_state_snapshot(150, True, snap)

    client = FakeClient()
    gate = ApprovalGate(db)
    dx = Dispatcher(db, client, live=True, approval_gate=gate, require_human_approval=True)
    zg = ZeroGReturnMission(NevBlitzConfig(allow_unqualified=True), db, dx, catalog)

    # 1. Configure fabricator recipe -> zero_g_biopharma ($0 policy action, passes without spend/launch approval)
    assert "queued" in zg.tick(build_world(db))
    pol_act = client.posts[-1][1][0]
    assert pol_act["kind"] == "set_policy" and pol_act["recipe"] == "zero_g_biopharma"
    assert pol_act["assembly_id"] == "asm_zg_lab"  # fabricator-only asm_aa_fab sorts first but is skipped
    emit_receipt(db, 1, 151, "Updated policy on asm_zg_lab")
    assert zg.tick(build_world(db)) == "confirmed"

    # Update world snapshot with configured policy
    snap["assemblies"]["asm_zg_lab"]["policy"]["recipe"] = "zero_g_biopharma"
    snap["tick"] = 152
    db.save_state_snapshot(152, True, snap)

    # 2. Upload albion-capsule FSW ($0)
    assert "queued" in zg.tick(build_world(db))
    up_act = client.posts[-1][1][0]
    assert up_act["kind"] == "upload_flight_software" and up_act["phase"] == "atmospheric_reentry"
    emit_receipt(db, 2, 153, f"Compiled {up_act['name']}", created_id="gnc-cap-1")
    assert zg.tick(build_world(db)) == "confirmed"

    # 3. Bind albion-capsule FSW ($0)
    assert "queued" in zg.tick(build_world(db))
    bind_act = client.posts[-1][1][0]
    assert bind_act == {
        "kind": "bind_flight_software",
        "assembly_id": "asm_capsule",
        "phase": "atmospheric_reentry",
        "program_id": "gnc-cap-1",
    }
    emit_receipt(db, 3, 154, "Bound program to asm_capsule")
    assert zg.tick(build_world(db)) == "confirmed"

    snap["assemblies"]["asm_capsule"]["flight_programs"]["atmospheric_reentry"] = "gnc-cap-1"
    snap["tick"] = 155
    db.save_state_snapshot(155, True, snap)

    # 4. Launch Earth-return capsule -> MUST pause on awaiting_approval (launch scope!)
    posts_before = len(client.posts)
    for _ in range(3):
        out = zg.tick(build_world(db))
        assert "awaiting_approval" in out
    assert len(client.posts) == posts_before
    assert zg.state.get("halted") is None and zg.state.get("attempt", 0) == 0

    reqs = gate.list_requests(status="pending")
    assert len(reqs) == 1 and "launch" in reqs[0]["scopes"]

    # Navasini approves -> capsule launches with cargo strictly sized to <= 14.0 t chute limit!
    gate.issue_grant(approver="navasini", scopes=("launch",), request_id=reqs[0]["id"], reason="Approved reentry")
    assert "queued" in zg.tick(build_world(db))
    launch_act = client.posts[-1][1][0]
    assert launch_act["kind"] == "launch_transit"
    assert launch_act["destination_node"] == "earth"
    cargo_t = float(launch_act["cargo"]["zero_g_biopharma"])
    # 5.8 dry + 2.5 fuel + cargo <= 14.0 t!
    assert 5.8 + 2.5 + cargo_t <= 14.0 + 1e-6
    assert client.posts[-1][2].approver == "navasini"


# --------------------------------------------------------------------------- 10. TollboothIntelMission & 4-Curve Rotation
def test_tollbooth_intel_mission_publishes_and_dedups_and_revenue_rotates_on_saturation(db, snapshot, catalog):
    extra_bp = {
        "bp_tb": {
            "id": "bp_tb",
            "name": "albion_relay_tollbooth",
            "frame": "frame_orbital",
            "modules": ["comms_relay", "sensor_suite", "solar_array", "battery_bank", "radiator"],
            "comms_bandwidth": 125.0,
        }
    }
    extra_asm = {
        "asm_relay_1": {
            "assembly_id": "asm_relay_1",
            "label": "Farside Relay",
            "blueprint_id": "bp_tb",
            "node_id": "farside_relay",
            "in_transit": False,
            "utility_tariff": {"public_access": False},
            "policy": {},
        }
    }
    seed_world(
        db,
        snapshot,
        tick=200,
        cash=3_000_000.0,
        earth_orbit_achieved=True,
        extra_blueprints=extra_bp,
        extra_assemblies=extra_asm,
        peering_configured=True,
        pad_public=True,
    )
    db.ingest_packets(
        1,
        [{
            "seq": 1,
            "tick": 200,
            "kind": "recon_geoscan",
            "data": {
                "body_id": "moon",
                "cells": [{
                    "body_id": "moon",
                    "lat_deg": -89.2,
                    "lon_deg": 40.0,
                    "scanned_tick": 200,
                    "noise_sigma": 0.03,
                    "grades": {"water_ice": 0.90},
                    "terrain_slope_deg": 3.0,
                    "boulder_hazard": 0.1,
                    "horizon_sun_mask": 0.95,
                    "co2_atm_available": False,
                }],
            },
        }],
        "ws",
    )

    client = FakeClient()
    gate = ApprovalGate(db)
    dx = Dispatcher(db, client, live=True, approval_gate=gate, require_human_approval=True)
    tb = TollboothIntelMission(NevBlitzConfig(), db, dx, catalog)

    assert "queued" in tb.tick(build_world(db))
    batch = client.posts[-1][1]
    assert A.validate_batch(batch) == []
    kinds = {a["kind"] for a in batch}
    assert {"set_utility_tariff", "publish_service_listing"}.issubset(kinds)

    for idx, act in enumerate(batch, start=10):
        term = act.get("assembly_id") or act.get("service_kind") or "ok"
        emit_receipt(db, idx, 201, f"Applied {term} at {act.get('node_id', '')}")
    assert tb.tick(build_world(db)) == "confirmed"

    # Restart simulation: already-published keys persisted -> no duplicate listings
    tb2 = TollboothIntelMission(NevBlitzConfig(), db, dx, catalog)
    assert "no new utility tariffs" in tb2.tick(build_world(db))

    # 4-curve diversification in RevenueFleetMission: saturate beamed_energy & orbital_compute -> selects zero_g_manufacturing!
    db.save_market_snapshot(
        205,
        "macro",
        {
            "tick": 205,
            "sectors": {
                "beamed_energy": {"base_price_usd": 480.0, "demand_capacity": 100.0, "tick_world_supply": 500.0},
                "orbital_compute": {"base_price_usd": 620.0, "demand_capacity": 90.0, "tick_world_supply": 450.0},
                "zero_g_manufacturing": {"base_price_usd": 175_000.0, "demand_capacity": 62.0, "tick_world_supply": 0.0},
                "rare_metals": {"base_price_usd": 105_000.0, "demand_capacity": 135.0, "tick_world_supply": 0.0},
            },
        },
    )
    rev = RevenueFleetMission(
        NevBlitzConfig(enable_utility_optimization=False, enable_zero_g_return=True),
        db,
        dx,
        catalog,
    )
    chosen = rev._select_next_revenue_option(build_world(db))
    assert chosen is not None
    assert chosen["category"] == "zero_g_manufacturing"
    assert chosen["blueprint_name"] == "albion_biopharma_lab_v2"
    assert "shipyard_core" in chosen["blueprint_action"]["modules"]
    w = build_world(db)
    w.score["earth_orbit_achieved"] = True
    w.recovered_boosters = []
    w.blueprints["old"] = {"name": "albion_biopharma_lab", "modules": ["fabricator"]}
    rev.state["registered_blueprints"] = {"albion_biopharma_lab": "old"}
    assert rev.plan(w)[1][1] == [chosen["blueprint_action"]]
    w.blueprints["new"] = {"name": chosen["blueprint_name"], "frame": chosen["frame"], "modules": ["fabricator"]}
    assert rev.plan(w)[0] == "wait"
    w.blueprints["new"]["modules"] = chosen["modules"]
    build = rev.plan(w)[1][1][0]
    assert build["kind"] == "build_assembly" and build["packed"] and build["blueprint_id"] == "new"


# --------------------------------------------------------------------------- 11. Orbital Tech-Tree (Phase A / Phase B / Failed Receipt Match)
def test_orbital_tech_tree_phase_a_kits_public_shipyard_commission_and_failed_receipt_match(db, snapshot, catalog):
    # Catalog BOM gate accurately distinguishes orbital-fab-only vs Earth cash-buildable modules
    assert requires_orbital_fabrication(catalog, "frame_orbital", ["solar_power_transmitter", "radiator"]) is True
    assert requires_orbital_fabrication(catalog, "frame_orbital", ["compute_cluster", "radiator"]) is True
    assert requires_orbital_fabrication(catalog, "frame_orbital", ["fabricator", "solar_array", "radiator", "battery_bank"]) is False
    assert requires_orbital_fabrication(catalog, "frame_orbital", ["shipyard_core", "solar_array", "radiator", "battery_bank"]) is False
    bom = blueprint_bom(catalog, "frame_orbital", ["solar_power_transmitter", "radiator"])
    assert bom["refined_rare"] == pytest.approx(0.40) and bom["zero_g_semiconductors"] == pytest.approx(0.45)

    # Phase A: no orbital shipyard yet -> builds albion-leo-fab & albion-leo-shipyard as packed Earth PayloadKits,
    # NEVER issues Earth cash build_assembly for solar_power_transmitter or compute_cluster!
    seed_world(db, snapshot, tick=300, cash=3_500_000.0, earth_orbit_achieved=True, peering_configured=True, pad_public=True)
    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=2_000_000.0)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    rev = RevenueFleetMission(
        NevBlitzConfig(enable_power_fleet=True, enable_compute_fleet=True, enable_utility_optimization=False),
        db,
        dx,
        catalog,
    )

    seq = 1
    for expected_kit in ("albion-leo-shipyard", "albion-leo-fab"):  # shipyard first: zero-G recipes need shipyard_core
        assert "queued" in rev.tick(build_world(db))
        bp_act = client.posts[-1][1][0]
        assert bp_act["kind"] == "register_blueprint" and bp_act["name"] == expected_kit
        emit_receipt(db, seq, 300 + seq, f"Registered {expected_kit}", created_id=f"bp-{expected_kit}")
        seq += 1
        assert rev.tick(build_world(db)) == "confirmed"

        assert "queued" in rev.tick(build_world(db))
        b_act = client.posts[-1][1][0]
        assert b_act["kind"] == "build_assembly" and b_act["packed"] is True and b_act["label"] == expected_kit
        emit_receipt(db, seq, 300 + seq, f"Built kit {expected_kit}", created_id=f"kit-{expected_kit}")
        seq += 1
        assert rev.tick(build_world(db)) == "confirmed"

    # After Phase A kits are built without an orbital shipyard + BOM, MUST wait (never cash-build solar_power_transmitter on Earth!)
    wait_msg = rev.tick(build_world(db))
    assert "waiting for orbital shipyard_core + off-Earth BOM" in wait_msg

    # Phase B via public rival shipyard (`asm-37670` @ `leo_return`, $3,500/t in `/v1/rfps` `public_utilities`)
    db.save_market_snapshot(
        310,
        "rfps",
        {
            "tick": 310,
            "rfps": [],
            "public_utilities": [{
                "assembly_id": "asm-37670",
                "company_id": "co-rival-yard",
                "node_id": "leo_return",
                "shipyard_capacity_t": 240.0,
                "utility_tariff": {"public_access": True, "shipyard_fee_per_t": 3500.0},
            }],
        },
    )
    snap = db.latest_state_snapshot()
    snap["inventories"]["leo_return"] = {
        "structural_parts": 40.0,
        "avionics": 10.0,
        "refined_rare": 5.0,
        "zero_g_semiconductors": 5.0,
    }
    snap["company"]["inventories"]["leo_return"] = dict(snap["inventories"]["leo_return"])
    snap["tick"] = 310
    db.save_state_snapshot(310, True, snap)

    # Register power/compute blueprint then commission at rival shipyard `asm-37670`!
    assert "queued" in rev.tick(build_world(db))
    bp_sat = client.posts[-1][1][0]
    assert bp_sat["kind"] == "register_blueprint"
    emit_receipt(db, seq, 311, f"Registered {bp_sat['name']}", created_id="bp-sat-orb")
    seq += 1
    assert rev.tick(build_world(db)) == "confirmed"

    assert "queued" in rev.tick(build_world(db))
    comm_act = client.posts[-1][1][0]
    assert comm_act["kind"] == "commission_shipyard_build"
    assert comm_act["shipyard_assembly_id"] == "asm-37670"
    assert comm_act["max_fee_per_t"] == pytest.approx(3500.0)
    assert client.posts[-1][3] > 0.0

    # Verify failed receipt mentioning ONLY `blueprint_name` (not `label`) is matched IMMEDIATELY (no timeout stall!)
    emit_receipt(db, seq, 312, f"Shipyard build rejected for {bp_sat['name']}: berth busy", ok=False)
    fail_out = rev.tick(build_world(db))
    assert "receipt failure" in fail_out and bp_sat["name"] in fail_out
    assert rev.state.get("pending") is None and rev.state.get("attempt") == 1


# --------------------------------------------------------------------------- 12. Live bugfixes: tariff discovery, dedup outbox recovery, Phase A2 shuttle & deploy
def test_discover_orbital_shipyards_parses_live_tariff_schema(db, snapshot):
    seed_world(db, snapshot, tick=400, earth_orbit_achieved=True)
    db.save_market_snapshot(
        400,
        "rfps",
        {
            "tick": 400,
            "rfps": [],
            "public_utilities": [
                {
                    "assembly_id": "asm-37117",
                    "company_id": "co-36899",
                    "node_id": "leo_return",
                    "tariff": {"public_access": True, "shipyard_fee_per_t": 5500.0},
                },
                {
                    "assembly_id": "asm-37670",
                    "company_id": "co-36905",
                    "node_id": "leo_return",
                    "tariff": {"public_access": True, "shipyard_fee_per_t": 3500.0},
                },
                {
                    "assembly_id": "asm-priv",
                    "company_id": "co-other",
                    "node_id": "leo_return",
                    "tariff": {"public_access": False, "shipyard_fee_per_t": 100.0},
                },
            ],
        },
    )
    yards = nb.discover_orbital_shipyards(db, build_world(db))
    assert [y["assembly_id"] for y in yards] == ["asm-37670", "asm-37117"]
    assert yards[0]["fee_per_t"] == pytest.approx(3500.0)


def test_revenue_fleet_recovers_from_prior_tick_dedup_outbox_and_runs_phase_a2_kit_launch_and_deploy(db, snapshot, catalog):
    snap = seed_world(
        db,
        snapshot,
        tick=2189,
        cash=3_800_000.0,
        earth_orbit_achieved=True,
        peering_configured=True,
        pad_public=False,
    )
    pad_act = nb.earth_pad_tariff_plan("earth_jiuquan", public_access=True, launch_fee_usd=15_000.0, dish_peering_fee_usd=180.0)
    prior_key = A.idempotency_key("revenue_fleet:earth_pad_tariff:earth_jiuquan", [pad_act], salt="attempt0")
    # Prior-tick queued outbox entry (as left behind after a DB reset at tick 2189!)
    db.outbox_put(prior_key, 2189, "publish earth pad tariff on earth_jiuquan", [pad_act], "queued")
    snap["tick"] = 2500
    snap["assemblies"] = {
        "asm_starter_lifter_1": {
            "assembly_id": "asm_starter_lifter_1",
            "blueprint_id": "bp_starter_lifter_mk1",
            "node_id": "leo_return",
            "in_transit": False,
        }
    }
    snap["payload_kits"] = {
        "kit-yard-1": {"kit_id": "kit-yard-1", "label": "albion-leo-shipyard", "node_id": "earth_jiuquan", "mass_t": 11.05},
    }
    db.save_state_snapshot(2500, True, snap)
    db.set_meta("mission:revenue_fleet", {
        "step": "watching",
        "attempt": 0,
        "registered_blueprints": {},
        "built_phase_a_kits": [
            {"name": "albion-leo-fab", "label": "albion-leo-fab", "kit_id": "kit-fab-1"},
            {"name": "albion-leo-shipyard", "label": "albion-leo-shipyard", "kit_id": "kit-yard-1"},
        ],
        "built_power_sats": [],
        "built_compute_sats": [],
        "built_zero_g_labs": [],
        "reused_booster_builds": [],
        "peering_configured": True,
        "tariffed_assemblies": [],
        "tariffed_pads": [],
        "deployed_kits": [],
        "shuttle_launches": [],
        "credit_draws": [],
        "history": [],
    })

    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=2_000_000.0, reason="Live blitz")
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    rev = RevenueFleetMission(NevBlitzConfig(enable_power_fleet=True, enable_compute_fleet=False), db, dx, catalog)

    # 1. Recover past old-tick outbox earth_pad_tariff WITHOUT hanging or re-POSTing
    out1 = rev.tick(build_world(db))
    assert "idempotent outbox recovery" in out1
    assert "earth_jiuquan" in rev.state["tariffed_pads"]
    assert client.posts == []

    # 2. Next tick starts Phase A2 Earth->LEO delivery: builds shuttle lifter on Earth!
    out2 = rev.tick(build_world(db))
    assert "albion-shuttle-lifter" in out2 and "queued" in out2
    assert client.posts[-1][1][0]["kind"] == "build_assembly"
    assert client.posts[-1][1][0]["node_id"] == "earth_jiuquan"
    emit_receipt(db, 10, 2501, "Built albion-shuttle-lifter-1", created_id="asm-shuttle-1")
    assert rev.tick(build_world(db)) == "confirmed"

    # Put shuttle lifter fueled + FSW-bound at earth_jiuquan -> next steps buy any deficit / refuel / launch!
    from groundseg.twin.vehicle import VehicleModel
    veh = VehicleModel.from_blueprint(snap["blueprints"]["bp_starter_lifter_mk1"])
    full_tanks = veh.propellant_order(1.0)
    snap["tick"] = 2502
    snap["assemblies"]["asm-shuttle-1"] = {
        "assembly_id": "asm-shuttle-1",
        "blueprint_id": "bp_starter_lifter_mk1",
        "node_id": "earth_jiuquan",
        "in_transit": False,
        **{f"fuel_{k}_t": v for k, v in full_tanks.items()},
        "flight_programs": {
            "ascent": "albion-ascent",
            "booster_landing": "albion-booster",
        },
        "policy": {},
        "utility_tariff": {},
    }
    snap["inventories"]["earth_jiuquan"] = {"lox": 500.0, "rp1": 200.0, "lh2": 40.0}
    snap["company"]["inventories"] = dict(snap["inventories"])
    snap["flight_software"] = {"albion-ascent": "albion-ascent", "albion-booster": "albion-booster"}
    db.save_state_snapshot(2502, True, snap)

    # Clear FSW upload & bind checks -> buys ONLY silicon (never refined_rare/water_ice!) then launches with kits=['kit-yard-1']!
    from groundseg.fsw import registry
    for pn in ("albion-ascent", "albion-booster"):
        p = registry.get(pn)
        registry.record(db, p)
        registry.mark_uploaded(db, p.sha256, p.version_name, 2501)
        snap["assemblies"]["asm-shuttle-1"]["flight_programs"][p.phase] = p.version_name
    db.save_state_snapshot(2502, True, snap)
    rev.cfg.allow_unqualified = True
    out_buy = rev.tick(build_world(db))
    assert "queued" in out_buy
    buy_batch = client.posts[-1][1]
    assert all(a["kind"] == "spot_trade" for a in buy_batch)
    assert all(a["commodity"] not in nb.EARTH_NON_BUYABLE_COMMODITIES for a in buy_batch)
    emit_receipt(db, 105, 2502, "bought 2.00t silicon at earth_jiuquan")
    assert rev.tick(build_world(db)) == "confirmed"

    snap["inventories"]["earth_jiuquan"]["silicon"] = 2.0
    snap["company"]["inventories"] = dict(snap["inventories"])
    db.save_state_snapshot(2503, True, snap)

    out3 = rev.tick(build_world(db))
    assert "queued" in out3
    launch_act = client.posts[-1][1][0]
    assert launch_act["kind"] == "launch_transit"
    assert launch_act["destination_node"] == "leo_return"
    assert launch_act["kits"] == ["kit-yard-1"]
    assert launch_act["cargo"] == {"silicon": 2.0}
    emit_receipt(db, 11, 2503, "Launched asm-shuttle-1 to leo_return")
    assert rev.tick(build_world(db)) == "confirmed"

    # 3. Once shuttle arrives at leo_return (publishes depot utility tariff if excess fuel, then deploys kit-yard-1!)
    snap["tick"] = 2505
    snap["payload_kits"]["kit-yard-1"]["node_id"] = "leo_return"
    snap["assemblies"]["asm-shuttle-1"]["node_id"] = "leo_return"
    snap["assemblies"]["asm-shuttle-1"]["utility_tariff"] = {"public_access": True}
    db.save_state_snapshot(2505, True, snap)
    out4 = rev.tick(build_world(db))
    assert "deploy off-Earth PayloadKit" in out4 and "queued" in out4
    assert client.posts[-1][1][0] == {"kind": "deploy_kit", "kit_id": "kit-yard-1", "label": "albion-leo-shipyard"}


def test_revenue_fleet_skips_earth_autonomy_bind_and_packs_biopharma_lab(db, snapshot, catalog):
    snap = seed_world(
        db,
        snapshot,
        tick=500,
        cash=3_500_000.0,
        earth_orbit_achieved=True,
        peering_configured=True,
        pad_public=True,
    )
    # Saturate beamed_energy & orbital_compute so albion_biopharma_lab is chosen
    db.save_market_snapshot(
        500,
        "macro",
        {
            "tick": 500,
            "sectors": {
                "beamed_energy": {"base_price_usd": 480.0, "demand_capacity": 100.0, "tick_world_supply": 500.0},
                "orbital_compute": {"base_price_usd": 620.0, "demand_capacity": 90.0, "tick_world_supply": 450.0},
                "zero_g_manufacturing": {"base_price_usd": 175_000.0, "demand_capacity": 62.0, "tick_world_supply": 0.0},
                "rare_metals": {"base_price_usd": 105_000.0, "demand_capacity": 135.0, "tick_world_supply": 0.0},
            },
        },
    )
    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=2_000_000.0)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    rev = RevenueFleetMission(
        NevBlitzConfig(enable_power_fleet=True, enable_compute_fleet=True, enable_zero_g_return=True, enable_utility_optimization=False),
        db,
        dx,
        catalog,
    )
    # Pre-seed an unpacked Earth biopharma assembly (asm-earth-bio) in history: must NEVER try to bind site_autonomy on Earth!
    snap["blueprints"]["bp-bio-1"] = {
        "id": "bp-bio-1",
        "name": "albion_biopharma_lab",
        "frame": "frame_orbital",
        "modules": ["shipyard_core", "solar_array", "radiator", "battery_bank", "cargo_bay"],
    }
    snap["assemblies"]["asm-earth-bio"] = {
        "assembly_id": "asm-earth-bio",
        "label": "albion-biopharma-leo_return-0",
        "blueprint_id": "bp-bio-1",
        "node_id": "earth_jiuquan",
        "in_transit": False,
        "site_autonomy_program_id": None,
        "policy": {},
        "utility_tariff": {},
    }
    db.save_state_snapshot(500, True, snap)

    # Next build for albion_biopharma_lab on Earth MUST use packed=True!
    out = rev.tick(build_world(db))
    assert "queued" in out
    act = client.posts[-1][1][0]
    assert act["kind"] == "build_assembly"
    assert act["blueprint_id"] == "bp-bio-1"
    assert act["packed"] is True


def test_revenue_fleet_stale_pulse_shuttle_launch_and_auto_deploy(db, snapshot, catalog):
    from groundseg.fsw import registry

    snap = seed_world(
        db,
        snapshot,
        tick=3196,
        cash=3_295_000.0,
        earth_orbit_achieved=True,
        peering_configured=True,
        pad_public=True,
    )
    snap["weather"] = {"clearance": "clear", "spaceport_id": "earth_jiuquan"}
    snap["assemblies"] = {
        "asm_starter_lifter_1": {
            "assembly_id": "asm_starter_lifter_1",
            "blueprint_id": "bp_starter_lifter_mk1",
            "node_id": "leo_return",
            "in_transit": False,
        },
        "asm-39148": {
            "assembly_id": "asm-39148",
            "label": "albion-reused-lifter-1",
            "blueprint_id": "bp_starter_lifter_mk1",
            "node_id": "earth_jiuquan",
            "in_transit": False,
            "fuel_lox_t": 0.0,
            "fuel_lh2_t": 0.0,
            "fuel_lch4_t": 0.0,
            "fuel_rp1_t": 0.0,
            "fuel_xenon_t": 0.0,
            "flight_programs": {},
            "policy": {},
            "utility_tariff": {},
        },
    }
    snap["payload_kits"] = {
        "kit-39371": {"kit_id": "kit-39371", "label": "albion-leo-shipyard", "node_id": "earth_jiuquan", "mass_t": 11.05},
        "kit-39377": {"kit_id": "kit-39377", "label": "albion-leo-fab", "node_id": "earth_jiuquan", "mass_t": 10.35},
    }
    snap["inventories"]["earth_jiuquan"] = {"silicon": 2.6}
    snap["company"]["inventories"] = dict(snap["inventories"])

    fsw_map = {}
    for pn, fid in (("albion-ascent", "gnc-38384"), ("albion-booster", "gnc-38386")):
        p = registry.get(pn)
        registry.record(db, p)
        registry.mark_uploaded(db, p.sha256, fid, 2180)
        fsw_map[fid] = {"id": fid, "name": p.version_name, "phase": p.phase}
    snap["flight_software"] = fsw_map
    db.save_state_snapshot(3196, True, snap)

    # Fresh telemetry pulse shows 520 t fuel, while snapshot still shows 0 t and {} flight_programs
    db.ingest_packets(
        1,
        [{
            "seq": 3964,
            "tick": 3201,
            "kind": "telemetry_pulse",
            "data": {
                "tick": 3201,
                "cash": 3_295_000.0,
                "weather": {"clearance": "clear", "spaceport_id": "earth_jiuquan"},
                "assemblies": [{
                    "assembly_id": "asm-39148",
                    "node_id": "earth_jiuquan",
                    "in_transit": False,
                    "fuel_t": 520.0,
                    "health": 1.0,
                    "has_fault": False,
                }],
            },
        }],
        "ws",
    )

    client = FakeClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=2_000_000.0, reason="Live blitz")
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    rev = RevenueFleetMission(
        NevBlitzConfig(enable_power_fleet=True, enable_compute_fleet=False, allow_unqualified=True),
        db,
        dx,
        catalog,
    )
    rev.state["built_phase_a_kits"] = [
        {"name": "albion-leo-shipyard", "label": "albion-leo-shipyard", "kit_id": "kit-39371"},
        {"name": "albion-leo-fab", "label": "albion-leo-fab", "kit_id": "kit-39377"},
    ]
    rev.state["tariffed_pads"] = ["earth_jiuquan"]
    rev.save()

    # 1. Skips spot_trade and refuel_assembly; binds albion-ascent first
    out1 = rev.tick(build_world(db))
    assert "bind" in out1 and "queued" in out1
    act1 = client.posts[-1][1][0]
    assert act1["kind"] == "bind_flight_software"
    assert act1["assembly_id"] == "asm-39148"
    assert all(p[1][0]["kind"] not in ("spot_trade", "refuel_assembly") for p in client.posts)
    ascent_ver = registry.get("albion-ascent").version_name
    emit_receipt(db, 3970, 3201, f"bound Ascent GNC '{ascent_ver}' (gnc-38384) to asm-39148")
    assert rev.tick(build_world(db)) == "confirmed"

    # 2. Binds albion-booster even though snapshot still shows flight_programs={}
    out2 = rev.tick(build_world(db))
    assert "bind" in out2 and "queued" in out2
    act2 = client.posts[-1][1][0]
    assert act2["kind"] == "bind_flight_software"
    assert act2["assembly_id"] == "asm-39148"
    assert act2["program_id"] == "gnc-38386"
    booster_ver = registry.get("albion-booster").version_name
    emit_receipt(db, 3971, 3202, f"bound BoosterLanding GNC '{booster_ver}' (gnc-38386) to asm-39148")
    assert rev.tick(build_world(db)) == "confirmed"

    # 3. Launches asm-39148 -> leo_return with kit-39371 + 2.0t silicon; confirms via live ORBIT ACHIEVED receipt without assembly_id
    out3 = rev.tick(build_world(db))
    assert "launch" in out3 and "queued" in out3
    act3 = client.posts[-1][1][0]
    assert act3["kind"] == "launch_transit"
    assert act3["assembly_id"] == "asm-39148"
    assert act3["destination_node"] == "leo_return"
    assert act3["kits"] == ["kit-39371"]
    assert act3["cargo"] == {"silicon": 2.0}
    emit_receipt(
        db,
        3972,
        3203,
        "ORBIT ACHIEVED (flt-99999): Orbit achieved at T+513.5s: 220 x 250 km | STAGE-1 BOOSTER CORE RECOVERED",
        created_id="trn-99999",
    )
    assert rev.tick(build_world(db)) == "confirmed"

    # 4. Pulse shows asm-39148 arrived at leo_return even while stale snapshot still shows kit-39371 at earth_jiuquan -> deploys kit-39371!
    db.ingest_packets(
        1,
        [{
            "seq": 3975,
            "tick": 3205,
            "kind": "telemetry_pulse",
            "data": {
                "tick": 3205,
                "cash": 3_295_000.0,
                "weather": {"clearance": "clear", "spaceport_id": "earth_jiuquan"},
                "assemblies": [{
                    "assembly_id": "asm-39148",
                    "node_id": "leo_return",
                    "in_transit": False,
                    "fuel_t": 19.5,
                    "health": 1.0,
                    "has_fault": False,
                }],
            },
        }],
        "ws",
    )
    out4 = rev.tick(build_world(db))
    assert "deploy off-Earth PayloadKit" in out4 and "queued" in out4
    act4 = client.posts[-1][1][0]
    assert act4 == {"kind": "deploy_kit", "kit_id": "kit-39371", "label": "albion-leo-shipyard"}
    emit_receipt(db, 3976, 3205, "deployed albion-leo-shipyard (asm-99999)", created_id="asm-99999")
    assert rev.tick(build_world(db)) == "confirmed"

    # 5. Does NOT re-launch kit-39371 or launch kit-39377
    rev.state["tariffed_assemblies"] = ["asm-39148", "asm-99999"]
    rev.save()
    out5 = rev.tick(build_world(db))
    assert "kit-39371" not in out5
    assert "kit-39377" not in out5
    assert all(
        p[1][0].get("kits") != ["kit-39377"]
        for p in client.posts
        if p[1] and p[1][0].get("kind") == "launch_transit"
    )

