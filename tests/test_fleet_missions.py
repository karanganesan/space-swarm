"""Comprehensive tests for WorldView expansion, FaultResponder, multi-mission framework, and FleetScheduler."""
from __future__ import annotations

import copy
import logging
import math

import pytest

from groundseg.approval import ApprovalGate
from groundseg.daemon.control import (
    AMM_K_CHEMICAL,
    AMM_K_OTHER,
    MAX_ACTIONS_PER_TICK,
    MAX_SURFACE_LAUNCHES_PER_TICK,
    Daemon,
    Dispatcher,
    FaultResponder,
    FirstOrbitConfig,
    FirstOrbitMission,
    estimate_spot_unit_price,
    load_catalog,
    match_receipts,
)
from groundseg.daemon.missions import (
    BaseMission,
    DockingAndDepotConfig,
    DockingAndDepotMission,
    FleetScheduler,
    OrbitalTransferConfig,
    OrbitalTransferMission,
    ProspectingConfig,
    ProspectingMission,
    VehicleBuildConfig,
    VehicleBuildMission,
    rank_geoscan_sites,
)
from groundseg.daemon.world import build_world, receipts_after


class FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, list[dict]]] = []

    def post_actions(self, actions, key):
        self.posts.append((key, actions))
        return {"ok": True, "queued": len(actions), "deduplicated": False}


def seed_world(db, snapshot, *, epoch: int = 1, tick: int = 0):
    snap = copy.deepcopy(snapshot)
    snap["tick"] = tick
    db.save_state_snapshot(tick, True, snap)
    db.set_meta("home_spaceport_id", snap.get("home_spaceport_id", "earth_jiuquan"))
    db.record_epoch_reset(epoch, None, 0, tick, "test_boot")
    return snap


def emit_receipt(
    db,
    seq: int,
    tick: int,
    summary: str,
    *,
    epoch: int = 1,
    ok: bool = True,
    created_id: str | None = None,
    command_id: str | None = None,
    target_node: str | None = None,
    queued_for_pass_tick: int | None = None,
    execute_tick: int | None = None,
):
    data = {"ok": ok, "summary": summary, "created_id": created_id, "tick": tick}
    if command_id is not None:
        data["command_id"] = command_id
    if target_node is not None:
        data["target_node"] = target_node
    if queued_for_pass_tick is not None:
        data["queued_for_pass_tick"] = queued_for_pass_tick
    if execute_tick is not None:
        data["execute_tick"] = execute_tick
    db.ingest_packets(epoch, [{"seq": seq, "tick": tick, "kind": "action_receipt", "data": data}], "ws")


def emit_pulse(db, seq: int, tick: int, *, epoch: int = 1, cash: float = 3.5e6, credit_debt: float = 0.0,
               clearance: str = "clear", assemblies: list[dict] | None = None, command_queue_len: int = 0):
    db.ingest_packets(
        epoch,
        [{
            "seq": seq,
            "tick": tick,
            "kind": "telemetry_pulse",
            "data": {
                "tick": tick,
                "cash": cash,
                "credit_debt": credit_debt,
                "home_spaceport_id": "earth_jiuquan",
                "home_weather": {
                    "spaceport_id": "earth_jiuquan",
                    "clearance": clearance,
                    "next_clear_eta_ticks": 0 if clearance == "clear" else 3,
                },
                "command_queue_len": command_queue_len,
                "assemblies": assemblies or [],
            },
        }],
        "ws",
    )


# --------------------------------------------------------------------------- 1. WorldView & tick ordering
def test_world_view_tick_ordering_and_expanded_fields(db, snapshot):
    # Pulse at tick 5, then a FRESHER state snapshot at tick 10: snapshot must win for cash/debt/weather
    db.record_epoch_reset(2, 1, 10, 5, "test")
    emit_pulse(
        db,
        1,
        5,
        epoch=2,
        cash=1_111_111.0,
        credit_debt=250_000.0,
        clearance="scrub",
        assemblies=[{
            "assembly_id": "asm_starter_lifter_1",
            "node_id": "earth_jiuquan",
            "fuel_t": 10.0,
            "bus_temp_k": 399.0,
            "has_fault": True,
        }],
    )
    snap = copy.deepcopy(snapshot)
    snap["tick"] = 10
    snap["cash"] = 4_250_000.0
    snap["credit_debt"] = 0.0
    snap["home_spaceport"]["weather"]["clearance"] = "clear"
    snap["escrowed_cash"] = 12_500.0
    snap["payload_kits"] = {"kit-1": {"id": "kit-1", "node_id": "llo_depot", "label": "Miner-Kit"}}
    snap["node_links"]["shackleton_rim"] = {
        "node_id": "shackleton_rim",
        "tier": "low_rate_beacon",
        "next_pass_tick": 14,
        "light_lag_ticks": 1,
        "pass_bandwidth_kbps": 8.0,
    }
    snap["assemblies"]["asm_lunar_miner"] = {
        "assembly_id": "asm_lunar_miner",
        "label": "Luna-Miner-1",
        "blueprint_id": "bp_miner",
        "node_id": "shackleton_rim",
        "in_transit": False,
        "link_tier": "low_rate_beacon",
        "health": 0.92,
        "battery_kwh": 88.5,
        "last_power_ratio": 0.78,
        "hardware": {"bus_temp_k": 312.0},
        "active_fault": "drill_stall",
        "next_pass_tick": 14,
        "light_lag_ticks": 1,
        "pass_bandwidth_kbps": 8.0,
        "tps_integrity": 1.0,
        "site_autonomy_program_id": "edge-1",
        "policy": {"duty_cycle": 0.8, "extract_target": "water_ice"},
        "utility_tariff": {"public_access": False},
        "docked_children": ["asm_child_1"],
    }
    db.save_state_snapshot(10, True, snap)

    w = build_world(db)
    assert w.tick == 10
    assert w.stream_epoch == 2
    assert w.cash == 4_250_000.0  # NOT overwritten by stale tick-5 pulse
    assert w.credit_debt == 0.0
    assert w.weather["clearance"] == "clear"
    assert w.escrowed_cash == 12_500.0
    assert w.max_auto_pad_fee == 1800.0
    assert w.max_auto_relay_fee == 1500.0
    assert "kit-1" in w.payload_kits
    assert "earth_jiuquan" in w.earth_pads
    assert w.score["net_economic_value"] > 4_000_000.0

    # AssemblyView expanded fields from snapshot (stale pulse did NOT overwrite bus_temp_k or has_fault)
    lifter = w.assemblies["asm_starter_lifter_1"]
    assert lifter.bus_temp_k == 293.0
    assert lifter.has_fault is False
    miner = w.assemblies["asm_lunar_miner"]
    assert miner.site_autonomy_program_id == "edge-1"
    assert miner.battery_kwh == 88.5
    assert miner.power_ratio == 0.78
    assert miner.bus_temp_k == 312.0
    assert miner.has_fault is True
    assert miner.active_fault == "drill_stall"
    assert miner.next_pass_tick == 14
    assert miner.light_lag_ticks == 1
    assert miner.docked_children == ["asm_child_1"]

    # WorldView helper methods
    assert w.node_link("shackleton_rim")["tier"] == "low_rate_beacon"
    assert w.is_high_gain("shackleton_rim") is False
    assert w.is_high_gain("earth_jiuquan") is True
    assert w.next_pass_tick("shackleton_rim") == 14
    assert w.light_lag_ticks("shackleton_rim") == 1
    assert [a.assembly_id for a in w.assemblies_at("shackleton_rim")] == ["asm_lunar_miner"]

    # Now ingest a FRESHER pulse at tick 15: pulse must win and update AssemblyView + link_tier
    emit_pulse(
        db,
        2,
        15,
        epoch=2,
        cash=3_800_000.0,
        credit_debt=50_000.0,
        clearance="caution",
        assemblies=[{
            "assembly_id": "asm_lunar_miner",
            "node_id": "shackleton_rim",
            "link_tier": "high_gain_pass",
            "health": 0.99,
            "battery_kwh": 95.0,
            "power_ratio": 1.0,
            "bus_temp_k": 298.0,
            "has_fault": False,
            "next_pass_tick": 15,
        }],
    )
    w2 = build_world(db)
    assert w2.cash == 3_800_000.0
    assert w2.credit_debt == 50_000.0
    assert w2.weather["clearance"] == "caution"
    assert w2.is_high_gain("shackleton_rim") is True
    m2 = w2.assemblies["asm_lunar_miner"]
    assert m2.health == 0.99
    assert m2.battery_kwh == 95.0
    assert m2.bus_temp_k == 298.0
    assert m2.has_fault is False
    assert m2.active_fault is None
    assert m2.site_autonomy_program_id == "edge-1"  # preserved from snapshot


def test_receipts_after_epoch_filter(db):
    emit_receipt(db, 1, 5, "Epoch 1 receipt", epoch=1)
    emit_receipt(db, 1, 6, "Epoch 2 receipt", epoch=2)
    assert len(receipts_after(db, 0)) == 2
    r1 = receipts_after(db, 0, epoch=1)
    r2 = receipts_after(db, 0, epoch=2)
    assert len(r1) == 1 and r1[0]["summary"] == "Epoch 1 receipt"
    assert len(r2) == 1 and r2[0]["summary"] == "Epoch 2 receipt"


# --------------------------------------------------------------------------- 2. Epoch-reset-safe check_alerts
def test_daemon_check_alerts_survives_epoch_reset(db, caplog):
    daemon = Daemon(db, None, live=False)
    db.record_epoch_reset(1, None, 0, 10, "boot")
    db.ingest_packets(
        1,
        [
            {"seq": 10, "tick": 10, "kind": "event", "data": {"tick": 10, "severity": "warning", "category": "thermal", "message": "e1-alert"}},
        ],
        "ws",
    )
    with caplog.at_level(logging.INFO, logger="groundseg.daemon"):
        s1 = daemon.check_alerts()
    assert s1 == 10
    assert db.get_meta("daemon_alert_cursor") == {"epoch": 1, "seq": 10}
    assert any("e1-alert" in r.message for r in caplog.records)

    # Server resets to epoch 2, seq restarts at 1 (< 10!)
    caplog.clear()
    db.record_epoch_reset(2, 1, 10, 1, "server_restart")
    db.ingest_packets(
        2,
        [
            {"seq": 1, "tick": 1, "kind": "event", "data": {"tick": 1, "severity": "critical", "category": "rud", "message": "e2-fresh-alert"}},
        ],
        "ws",
    )
    # Even if a caller passes the old high since_seq=10, epoch-2 seq=1 MUST NOT be silenced!
    with caplog.at_level(logging.INFO, logger="groundseg.daemon"):
        s2 = daemon.check_alerts(10)
    assert s2 == 1
    assert db.get_meta("daemon_alert_cursor") == {"epoch": 2, "seq": 1}
    assert any("e2-fresh-alert" in r.message for r in caplog.records)


# --------------------------------------------------------------------------- 3. match_receipts & deferred command timeout
def test_match_receipts_expanded_kinds_and_deferred_detection(db):
    batch = [
        {"kind": "build_assembly", "blueprint_id": "bp_tug", "node_id": "earth_jiuquan", "label": "Tug-Alpha"},
        {"kind": "deploy_kit", "kit_id": "kit-42"},
        {"kind": "dock_assemblies", "primary_assembly_id": "asm-1", "secondary_assembly_id": "asm-2"},
        {"kind": "scan_surface_swathe", "assembly_id": "asm-orb", "body_id": "moon", "center_lat_deg": -85.0, "center_lon_deg": 10.0},
        {"kind": "submit_rfp_bid", "rfp_id": "rfp_lunar_ice", "ask_payout": 500000.0},
    ]
    emit_receipt(db, 1, 2, "Submitted bid for rfp_lunar_ice", epoch=1)
    emit_receipt(db, 2, 2, "Deployed kit-42 into asm-42", epoch=1, created_id="asm-42")
    emit_receipt(db, 3, 2, "Built Tug-Alpha at earth_jiuquan", epoch=1, created_id="asm-99")
    emit_receipt(db, 4, 2, "Docked asm-1 and asm-2", epoch=1)
    emit_receipt(
        db,
        5,
        2,
        "Queued scan_surface_swathe for asm-orb over moon",
        epoch=1,
        command_id="cmd-77",
        target_node="llo_depot",
        queued_for_pass_tick=18,
        execute_tick=20,
    )
    claimed: set[str] = set()
    hits = match_receipts(db, batch, 1, claimed, epoch=1)
    assert all(h is not None for h in hits)
    assert hits[0]["created_id"] == "asm-99"
    assert hits[1]["created_id"] == "asm-42"
    assert "asm-1" in hits[2]["summary"]
    assert hits[3]["deferred"] is True and hits[3]["execute_tick"] == 20 and hits[3]["queued_for_pass_tick"] == 18
    assert "rfp_lunar_ice" in hits[4]["summary"]


class _DummyRemoteMission(BaseMission):
    def __init__(self, db, dx):
        super().__init__("dummy_remote", ["act_step", "done"], db, dx)

    def plan(self, w):
        if self.state["step"] == "act_step":
            return "act", ("remote policy", [{"kind": "set_policy", "assembly_id": "asm_lunar_1", "duty_cycle": 0.5}])
        return "wait", "done"


def test_deferred_command_queued_extends_light_lag_timeout(db, snapshot):
    snap = seed_world(db, snapshot, epoch=1, tick=10)
    snap["assemblies"]["asm_lunar_1"] = {
        "assembly_id": "asm_lunar_1",
        "node_id": "shackleton_rim",
        "in_transit": False,
        "link_tier": "low_rate_beacon",
        "health": 1.0,
    }
    db.save_state_snapshot(10, True, snap)
    client = FakeClient()
    m = _DummyRemoteMission(db, Dispatcher(db, client, live=True))

    # Submit at tick 10
    assert "queued" in m.tick(build_world(db))
    assert len(client.posts) == 1

    # Server emits command_queued with execute_tick=30 (20 ticks away, >> 6 tick base timeout!)
    db.ingest_packets(
        1,
        [{
            "seq": 1,
            "tick": 11,
            "kind": "command_queued",
            "data": {
                "command_id": "cmd-101",
                "target_node": "shackleton_rim",
                "queued_tick": 11,
                "queued_for_pass_tick": 28,
                "execute_tick": 30,
            },
        }],
        "ws",
    )

    # Advance through ticks 18, 25, 30: MUST NOT falsely timeout or resend!
    for seq, t in ((2, 18), (3, 25), (4, 30)):
        emit_pulse(db, seq, t, epoch=1)
        out = m.tick(build_world(db))
        assert "waiting for deferred execution at tick 30" in out
        assert not m.is_halted
        assert len(client.posts) == 1  # no duplicate resend!

    # Execution receipt arrives at tick 31 -> confirms cleanly!
    emit_receipt(db, 5, 31, "Updated policy for asm_lunar_1", epoch=1)
    emit_pulse(db, 6, 31, epoch=1)
    assert m.tick(build_world(db)) == "confirmed"
    assert m.is_done


# --------------------------------------------------------------------------- 4. AMM + spaceport pricing
def test_first_orbit_amm_and_spaceport_pricing(db, catalog):
    m = FirstOrbitMission(FirstOrbitConfig(), db, Dispatcher(db, None, live=False), catalog)

    # Spaceport propellant_cost_mult difference: Jiuquan (0.88) vs Kourou (1.14)
    p_jiuquan = m._price("earth_jiuquan", "lox", 0.0)
    p_kourou = m._price("earth_kourou", "lox", 0.0)
    assert math.isclose(p_kourou / p_jiuquan, 1.14 / 0.88, rel_tol=1e-6)

    # Even if spot_prices_by_hub is stripped, spaceport propellant_cost_mult is still applied
    stripped_cat = copy.deepcopy(catalog)
    stripped_cat["spot_prices_by_hub"] = {}
    p_stripped = estimate_spot_unit_price(stripped_cat, "earth_jiuquan", "lox", 0.0)
    assert math.isclose(p_stripped, p_jiuquan, rel_tol=1e-6)

    # Exponential AMM slippage: chemical k=0.00026 vs xenon/metals k=0.0052
    q = 400.0
    p_lox_q = m._price("earth_jiuquan", "lox", q)
    expected_lox_factor = math.expm1(AMM_K_CHEMICAL * q) / (AMM_K_CHEMICAL * q)
    assert math.isclose(p_lox_q / p_jiuquan, expected_lox_factor, rel_tol=1e-6)
    assert p_lox_q > p_jiuquan

    p_xe_0 = m._price("earth_jiuquan", "xenon", 0.0)
    p_xe_q = m._price("earth_jiuquan", "xenon", 100.0)
    expected_xe_factor = math.expm1(AMM_K_OTHER * 100.0) / (AMM_K_OTHER * 100.0)
    assert math.isclose(p_xe_q / p_xe_0, expected_xe_factor, rel_tol=1e-6)
    assert p_xe_q / p_xe_0 > p_lox_q / p_jiuquan  # much steeper AMM impact for xenon/metals


# --------------------------------------------------------------------------- 5. FaultResponder
def _grant_all(db):
    return ApprovalGate(db).issue_grant(
        approver="navasini",
        scopes=("all",),
        max_usd=10_000_000.0,
        reason="test live fleet mission",
    )


def test_fault_responder_prioritizes_and_emits_corrective_batches(db, snapshot):
    _grant_all(db)
    snap = seed_world(db, snapshot, epoch=1, tick=20)
    snap["blueprints"]["bp_miner"] = {
        "id": "bp_miner",
        "name": "Lunar Miner",
        "frame": "frame_static",
        "modules": ["extractor", "solar_array", "radiator"],
        "extraction_rate_t": 2.0,
    }
    snap["inventories"] = {
        "shackleton_rim": {"structural_parts": 4.0},
        "low_mars_orbit": {},  # no structural_parts here!
    }
    snap["assemblies"]["asm_hot"] = {
        "assembly_id": "asm_hot",
        "node_id": "leo_return",
        "in_transit": False,
        "health": 0.95,
        "hardware": {"bus_temp_k": 396.0},
        "policy": {"duty_cycle": 1.0, "enabled": True},
        "site_autonomy_program_id": "edge-1",
    }
    snap["assemblies"]["asm_fault_lunar"] = {
        "assembly_id": "asm_fault_lunar",
        "blueprint_id": "bp_miner",
        "node_id": "shackleton_rim",
        "in_transit": False,
        "health": 0.80,
        "hardware": {"bus_temp_k": 295.0},
        "active_fault": "motor_jam",
        "policy": {"duty_cycle": 1.0, "enabled": True},
        "site_autonomy_program_id": None,  # missing site autonomy!
    }
    snap["assemblies"]["asm_low_hp_no_parts"] = {
        "assembly_id": "asm_low_hp_no_parts",
        "node_id": "low_mars_orbit",
        "in_transit": False,
        "health": 0.72,
        "hardware": {"bus_temp_k": 290.0},
        "policy": {"duty_cycle": 1.0, "enabled": True},
    }
    snap["assemblies"]["asm_earth_damaged"] = {
        "assembly_id": "asm_earth_damaged",
        "node_id": "earth_jiuquan",
        "in_transit": False,
        "health": 0.70,
        "hardware": {"bus_temp_k": 293.0},
    }
    db.save_state_snapshot(20, True, snap)

    client = FakeClient()
    dx = Dispatcher(db, client, live=True)
    fr = FaultResponder(db, dx)
    w = build_world(db)

    out = fr.tick(w)
    assert "queued" in out
    assert len(client.posts) == 1
    key, batch = client.posts[0]
    assert key.startswith("albion:fault_responder:")

    # Priority ordering: thermal runaway first, active fault second, low health (Earth) third, site autonomy upload+bind fourth
    kinds = [a["kind"] for a in batch]
    assert kinds[0] == "set_policy" and batch[0]["assembly_id"] == "asm_hot" and batch[0]["enabled"] is False
    assert kinds[1] == "repair_assembly" and batch[1]["assembly_id"] == "asm_fault_lunar"
    assert kinds[2] == "repair_assembly" and batch[2]["assembly_id"] == "asm_earth_damaged"
    assert "upload_site_autonomy" in kinds
    assert any(a["kind"] == "bind_site_autonomy" and a["assembly_id"] == "asm_fault_lunar" for a in batch)
    # Off-Earth assembly with low health and NO structural_parts must NOT get repair_assembly
    assert not any(a.get("assembly_id") == "asm_low_hp_no_parts" for a in batch)

    # Cooldown prevents duplicate spam on the next tick
    emit_pulse(db, 1, 21, epoch=1)
    assert fr.tick(build_world(db)) == "faults on cooldown"
    assert len(client.posts) == 1


def test_fault_responder_does_not_resend_accepted_safe_mode(db, snapshot):
    """Live bug, tick 2192-2600: pulses never echo `policy`, so the safe-mode
    set_policy for an orbital lifter with an unrepairable fault repeated every
    2 ticks at $25 per uplink. A sent policy must count as applied."""
    _grant_all(db)
    snap = seed_world(db, snapshot, epoch=1, tick=20)
    snap["inventories"] = {"leo_return": {}}
    snap["assemblies"]["asm_lifter"] = {
        "assembly_id": "asm_lifter",
        "node_id": "leo_return",
        "in_transit": False,
        "health": 0.77,
        "hardware": {"bus_temp_k": 263.4},
        "has_fault": True,
        "site_autonomy_program_id": "edge-1",
    }
    db.save_state_snapshot(20, True, snap)
    client = FakeClient()
    fr = FaultResponder(db, Dispatcher(db, client, live=True))

    fr.tick(build_world(db))
    assert len(client.posts) == 1
    assert client.posts[0][1] == [{"kind": "set_policy", "assembly_id": "asm_lifter", "duty_cycle": 0.0, "enabled": False}]

    for tick in range(21, 40):
        emit_pulse(db, tick - 20, tick, epoch=1)
        fr.tick(build_world(db))
    assert len(client.posts) == 1


def test_fault_responder_binds_site_guardian_to_faulted_orbital_lifter(db, snapshot):
    _grant_all(db)
    snap = seed_world(db, snapshot, epoch=1, tick=20)
    snap["inventories"] = {"leo_return": {}}
    snap["assemblies"]["asm_starter_lifter_1"] = {
        "assembly_id": "asm_starter_lifter_1",
        "blueprint_id": "bp_starter_lifter_mk1",
        "node_id": "leo_return",
        "in_transit": False,
        "health": 0.79,
        "has_fault": True,
        "site_autonomy_program_id": None,
        "policy": {"duty_cycle": 0.0, "enabled": False},
    }
    db.save_state_snapshot(20, True, snap)
    client = FakeClient()
    fr = FaultResponder(db, Dispatcher(db, client, live=True))
    out = fr.tick(build_world(db))
    assert "queued" in out
    kinds = [a["kind"] for a in client.posts[0][1]]
    assert "bind_site_autonomy" in kinds
    bind = next(a for a in client.posts[0][1] if a["kind"] == "bind_site_autonomy")
    assert bind["assembly_id"] == "asm_starter_lifter_1"

    # Subsequent pulses omit site_autonomy_program_id: FaultResponder must NOT re-send bind_site_autonomy
    for t in range(21, 30):
        emit_pulse(db, t - 20, t, epoch=1)
        fr.tick(build_world(db))
    assert sum(1 for _, b in client.posts for a in b if a["kind"] == "bind_site_autonomy") == 1


def test_fault_responder_binds_site_autonomy_once_for_faulted_orbital_asset(db, snapshot):
    """Live t2931-2960: pulses never echo site_autonomy_program_id, so the faulted
    lifter was re-uploaded/re-bound every 2 ticks. One upload + bind only."""
    _grant_all(db)
    snap = seed_world(db, snapshot, epoch=1, tick=20)
    snap["inventories"] = {"leo_return": {}}
    snap["assemblies"]["asm_lifter"] = {
        "assembly_id": "asm_lifter",
        "node_id": "leo_return",
        "in_transit": False,
        "health": 0.77,
        "hardware": {"bus_temp_k": 263.4},
        "has_fault": True,
        "site_autonomy_program_id": None,
    }
    db.save_state_snapshot(20, True, snap)
    client = FakeClient()
    fr = FaultResponder(db, Dispatcher(db, client, live=True))
    fr.tick(build_world(db))
    kinds = [a["kind"] for _, batch, *_ in client.posts for a in batch]
    assert kinds.count("bind_site_autonomy") == 1
    for tick in range(21, 40):
        emit_pulse(db, tick - 20, tick, epoch=1)
        fr.tick(build_world(db))
    kinds = [a["kind"] for _, batch, *_ in client.posts for a in batch]
    assert kinds.count("bind_site_autonomy") == 1
    assert kinds.count("upload_site_autonomy") <= 1


# --------------------------------------------------------------------------- 6. OrbitalTransferMission
def test_orbital_transfer_mission_lambert_and_pass_gating(db, snapshot, catalog):
    _grant_all(db)
    snap = seed_world(db, snapshot, epoch=1, tick=10)
    snap["assemblies"]["asm_tug_1"] = {
        "assembly_id": "asm_tug_1",
        "node_id": "leo_return",
        "in_transit": False,
        "link_tier": "low_rate_beacon",
        "next_pass_tick": 12,
        "light_lag_ticks": 1,
        "health": 1.0,
    }
    snap["node_links"]["leo_return"] = {
        "node_id": "leo_return",
        "tier": "low_rate_beacon",
        "next_pass_tick": 12,
        "light_lag_ticks": 1,
    }
    db.save_state_snapshot(10, True, snap)
    emit_pulse(db, 1, 10, epoch=1, assemblies=[{
        "assembly_id": "asm_tug_1",
        "node_id": "leo_return",
        "link_tier": "low_rate_beacon",
        "light_lag_ticks": 1,
    }])

    client = FakeClient()
    dx = Dispatcher(db, client, live=True)
    cfg = OrbitalTransferConfig(
        assembly_id="asm_tug_1",
        destination_node="llo_depot",
        window_ticks=3,
        depart_tick=14,
        require_high_gain=True,
    )
    m = OrbitalTransferMission(cfg, db, dx, catalog)

    # Preview does not mutate state
    prev = m.preview(build_world(db))
    assert prev[0]["step"] == "plan_transfer"
    assert m.state["step"] == "plan_transfer"

    # Step 1: plan_transfer -> computes tof_hours via TransferPlanner
    m.tick(build_world(db))
    assert m.state["step"] == "refuel"
    assert m.state["transfer"]["tof_hours"] > 10.0

    # Step 2: refuel skipped -> launch
    m.tick(build_world(db))
    assert m.state["step"] == "launch"

    # At tick 10: depart_tick=14, lag=1 => send_tick = 14 - 1 - 1 = 12, so tick 10 waits for departure window
    out = m.tick(build_world(db))
    assert "departure window" in out and client.posts == []

    # At tick 12 still low_rate_beacon -> waits for high_gain_pass
    emit_pulse(db, 2, 12, epoch=1, assemblies=[{
        "assembly_id": "asm_tug_1",
        "node_id": "leo_return",
        "link_tier": "low_rate_beacon",
        "light_lag_ticks": 1,
    }])
    out = m.tick(build_world(db))
    assert "high_gain_pass" in out and client.posts == []

    # At tick 13 high_gain_pass opens -> dispatches launch_transit!
    emit_pulse(db, 3, 13, epoch=1, assemblies=[{
        "assembly_id": "asm_tug_1",
        "node_id": "leo_return",
        "link_tier": "high_gain_pass",
        "light_lag_ticks": 1,
    }])
    assert "queued" in m.tick(build_world(db))
    launch_act = client.posts[-1][1][0]
    assert launch_act["kind"] == "launch_transit"
    assert launch_act["destination_node"] == "llo_depot"
    assert launch_act["tof_hours"] > 10.0

    emit_receipt(db, 4, 14, "Launched asm_tug_1 -> llo_depot", epoch=1, created_id="tr-1")
    emit_pulse(db, 5, 14, epoch=1, assemblies=[{"assembly_id": "asm_tug_1", "node_id": "leo_return", "in_transit": True}])
    assert m.tick(build_world(db)) == "confirmed"
    assert m.state["step"] == "in_transit"
    assert m.state["transit_id"] == "tr-1"

    # Arrival at llo_depot completes mission
    emit_pulse(db, 6, 22, epoch=1, assemblies=[{"assembly_id": "asm_tug_1", "node_id": "llo_depot", "in_transit": False}])
    m.tick(build_world(db))
    assert m.is_done


def test_orbital_transfer_land_anywhere(db, snapshot, catalog):
    _grant_all(db)
    snap = seed_world(db, snapshot, epoch=1, tick=5)
    snap["assemblies"]["asm_lander_1"] = {
        "assembly_id": "asm_lander_1",
        "node_id": "llo_depot",
        "in_transit": False,
        "link_tier": "high_gain_pass",
        "light_lag_ticks": 0,
        "health": 1.0,
    }
    db.save_state_snapshot(5, True, snap)

    client = FakeClient()
    cfg = OrbitalTransferConfig(
        assembly_id="asm_lander_1",
        target_body="moon",
        target_lat_deg=-89.4,
        target_lon_deg=122.0,
        depart_tick=6,
    )
    m = OrbitalTransferMission(cfg, db, Dispatcher(db, client, live=True), catalog)
    m.tick(build_world(db))  # plan_transfer
    m.tick(build_world(db))  # refuel (skipped)
    # Without fresh stream ingest, live launch waits for fresh telemetry
    assert "stale" in m.tick(build_world(db)) and client.posts == []

    emit_pulse(db, 1, 5, epoch=1, assemblies=[{"assembly_id": "asm_lander_1", "node_id": "llo_depot", "link_tier": "high_gain_pass"}])
    assert "queued" in m.tick(build_world(db))  # launch at tick 5 == depart_tick - 1
    act = client.posts[-1][1][0]
    assert act["kind"] == "launch_transit"
    assert "destination_node" not in act
    assert act["target_body"] == "moon" and act["target_lat_deg"] == -89.4 and act["target_lon_deg"] == 122.0

    emit_receipt(db, 2, 6, "Launched asm_lander_1 -> site:moon:-89.4:122.0", epoch=1)
    emit_pulse(db, 3, 6, epoch=1, assemblies=[{"assembly_id": "asm_lander_1", "node_id": "llo_depot", "in_transit": True}])
    assert m.tick(build_world(db)) == "confirmed"

    # Touchdown flight_playback + surface node arrival
    db.ingest_packets(
        1,
        [{
            "seq": 4,
            "tick": 7,
            "kind": "flight_playback",
            "data": {
                "id": "flt-land-1",
                "assembly_id": "asm_lander_1",
                "phase": "powered_descent",
                "outcome": "success",
                "to_node": "site:moon:-89.4:122.0",
                "diagnostic": "Soft touchdown 1.2 m/s",
            },
        }],
        "ws",
    )
    emit_pulse(db, 5, 7, epoch=1, assemblies=[{"assembly_id": "asm_lander_1", "node_id": "site:moon:-89.4:122.0", "in_transit": False}])
    m.tick(build_world(db))
    assert m.is_done


# --------------------------------------------------------------------------- 7. VehicleBuildMission
def test_vehicle_build_mission_full_lifecycle(db, snapshot, catalog):
    _grant_all(db)
    seed_world(db, snapshot, epoch=1, tick=1)
    client = FakeClient()
    cfg = VehicleBuildConfig(
        blueprint_name="Albion-Scout-Orbiter",
        node_id="earth_jiuquan",
        blueprint_spec={"frame": "frame_orbital", "modules": ["sensor_suite", "solar_array", "radiator", "thruster"]},
        label="Scout-1",
        insured=True,
        flight_programs=["albion-docking"],
        site_autonomy_program="albion-site-guardian",
        allow_unqualified=True,
    )
    m = VehicleBuildMission(cfg, db, Dispatcher(db, client, live=True), catalog)

    # 1. register_blueprint
    assert "queued" in m.tick(build_world(db))
    assert client.posts[-1][1][0]["kind"] == "register_blueprint"
    emit_receipt(db, 1, 2, "Registered blueprint Albion-Scout-Orbiter", created_id="bp-scout-1")
    assert m.tick(build_world(db)) == "confirmed"
    assert m.state["blueprint_id"] == "bp-scout-1"

    # 2. build_assembly
    assert "queued" in m.tick(build_world(db))
    build_act = client.posts[-1][1][0]
    assert build_act == {
        "kind": "build_assembly",
        "blueprint_id": "bp-scout-1",
        "node_id": "earth_jiuquan",
        "label": "Scout-1",
        "insured": True,
    }
    emit_receipt(db, 2, 3, "Built Scout-1 at earth_jiuquan", created_id="asm-scout-1")
    assert m.tick(build_world(db)) == "confirmed"
    assert m.state["created_assembly_id"] == "asm-scout-1"

    # 3. upload_software (flight + site autonomy)
    assert "queued" in m.tick(build_world(db))
    uploads = client.posts[-1][1]
    assert {a["kind"] for a in uploads} == {"upload_flight_software", "upload_site_autonomy"}
    emit_receipt(db, 3, 4, f"Compiled {uploads[0]['name']}", created_id="gnc-dock-1")
    emit_receipt(db, 4, 4, f"Compiled {uploads[1]['name']}", created_id="edge-guard-1")
    assert m.tick(build_world(db)) == "confirmed"

    # 4. bind_software (uses server-assigned gnc-dock-1 and edge-guard-1)
    assert "queued" in m.tick(build_world(db))
    binds = client.posts[-1][1]
    assert any(a["kind"] == "bind_flight_software" and a["program_id"] == "gnc-dock-1" and a["assembly_id"] == "asm-scout-1" for a in binds)
    assert any(a["kind"] == "bind_site_autonomy" and a["program_id"] == "edge-guard-1" and a["assembly_id"] == "asm-scout-1" for a in binds)
    emit_receipt(db, 5, 5, "Bound gnc-dock-1 to asm-scout-1")
    emit_receipt(db, 6, 5, "Bound edge-guard-1 to asm-scout-1")
    assert m.tick(build_world(db)) == "confirmed"
    assert m.is_done


def test_vehicle_build_packed_kit_skips_software_and_existing_blueprint(db, snapshot, catalog):
    _grant_all(db)
    seed_world(db, snapshot, epoch=1, tick=1)
    client = FakeClient()
    cfg = VehicleBuildConfig(
        blueprint_name="Starter Lifter Mk-I",  # already in snapshot blueprints!
        node_id="llo_depot",
        blueprint_spec={"frame": "frame_static", "modules": ["extractor"]},
        label="Kit-Lifter",
        packed=True,
        use_local_fabrication=True,
        site_autonomy_program="albion-site-guardian",
    )
    m = VehicleBuildMission(cfg, db, Dispatcher(db, client, live=True), catalog)
    # Skips blueprint registration
    m.tick(build_world(db))
    assert m.state["step"] == "build_assembly"
    assert m.state["blueprint_id"] == "bp_starter_lifter_mk1"

    # Builds packed kit
    assert "queued" in m.tick(build_world(db))
    act = client.posts[-1][1][0]
    assert act["packed"] is True and act["use_local_fabrication"] is True
    emit_receipt(db, 1, 2, "Fabricated kit Kit-Lifter", created_id="kit-9")
    assert m.tick(build_world(db)) == "confirmed"
    assert m.state["created_kit_id"] == "kit-9"

    # Packed kits skip upload/bind and reach done
    m.tick(build_world(db))
    m.tick(build_world(db))
    assert m.is_done


# --------------------------------------------------------------------------- 8. ProspectingMission & rank_geoscan_sites
def test_prospecting_mission_and_rank_geoscan_sites(db, snapshot, catalog):
    snap = seed_world(db, snapshot, epoch=1, tick=10)
    snap["blueprints"]["bp_orbiter"] = {
        "id": "bp_orbiter",
        "name": "Lunar Recon",
        "frame": "frame_orbital",
        "modules": ["sensor_suite", "solar_array"],
        "sensor_power": 1.0,
    }
    snap["assemblies"]["asm_recon_1"] = {
        "assembly_id": "asm_recon_1",
        "blueprint_id": "bp_orbiter",
        "node_id": "llo_depot",
        "in_transit": False,
        "link_tier": "high_gain_pass",
        "health": 1.0,
    }
    db.save_state_snapshot(10, True, snap)

    client = FakeClient()
    cfg = ProspectingConfig(
        assembly_id="asm_recon_1",
        body_id="moon",
        targets=[(-89.0, 120.0), (-85.0, 45.0)],
        radius_deg=10.0,
        target_commodities={"water_ice": 3.0, "rare_earths": 1.0},
        max_slope_deg=20.0,
    )
    m = ProspectingMission(cfg, db, Dispatcher(db, client, live=True), catalog)

    # Swathe 1
    assert "queued" in m.tick(build_world(db))
    a1 = client.posts[-1][1][0]
    assert a1["kind"] == "scan_surface_swathe" and a1["center_lat_deg"] == -89.0
    emit_receipt(db, 1, 11, "Scanned moon swathe with asm_recon_1")
    assert m.tick(build_world(db)) == "confirmed"
    assert m.state["step"] == "scan_grid" and m.state["target_index"] == 1

    # Swathe 2
    assert "queued" in m.tick(build_world(db))
    a2 = client.posts[-1][1][0]
    assert a2["center_lat_deg"] == -85.0
    emit_receipt(db, 2, 12, "Scanned moon swathe with asm_recon_1")

    # Downlink recon_geoscan cells
    db.ingest_packets(
        1,
        [{
            "seq": 3,
            "tick": 12,
            "kind": "recon_geoscan",
            "data": {
                "body_id": "moon",
                "pass_bandwidth_kbps": 150000.0,
                "cells": [
                    {
                        "body_id": "moon",
                        "lat_deg": -89.4,
                        "lon_deg": 122.0,
                        "scanned_tick": 12,
                        "noise_sigma": 0.05,
                        "grades": {"water_ice": 0.08, "rare_earths": 0.01},
                        "terrain_slope_deg": 4.0,
                        "boulder_hazard": 0.10,
                        "horizon_sun_mask": 0.90,
                    },
                    {
                        "body_id": "moon",
                        "lat_deg": -88.0,
                        "lon_deg": 115.0,
                        "scanned_tick": 12,
                        "noise_sigma": 0.05,
                        "grades": {"water_ice": 0.25},  # high ore, but slope > max_slope_deg!
                        "terrain_slope_deg": 28.0,
                        "boulder_hazard": 0.05,
                        "horizon_sun_mask": 0.95,
                    },
                    {
                        "body_id": "moon",
                        "lat_deg": -85.2,
                        "lon_deg": 44.0,
                        "scanned_tick": 12,
                        "noise_sigma": 0.08,
                        "grades": {"water_ice": 0.03, "rare_earths": 0.005},
                        "terrain_slope_deg": 14.0,
                        "boulder_hazard": 0.65,
                        "horizon_sun_mask": 0.30,
                    },
                ],
            },
        }],
        "ws",
    )

    assert m.tick(build_world(db)) == "confirmed"
    assert m.state["step"] == "rank_sites"
    m.tick(build_world(db))
    assert m.is_done

    sites = rank_geoscan_sites(db, "moon", target_commodities={"water_ice": 3.0, "rare_earths": 1.0}, max_slope_deg=20.0)
    assert len(sites) == 2  # steep 28-deg cell filtered out
    assert sites[0]["lat_deg"] == -89.4  # highest grade + flattest + least boulders + highest sun mask
    assert m.state["best_site"]["lat_deg"] == -89.4


# --------------------------------------------------------------------------- 9. DockingAndDepotMission
def test_docking_and_depot_missions(db, snapshot, catalog):
    _grant_all(db)
    snap = seed_world(db, snapshot, epoch=1, tick=10)
    snap["assemblies"]["asm_station"] = {
        "assembly_id": "asm_station",
        "node_id": "leo_return",
        "in_transit": False,
        "link_tier": "low_rate_beacon",
        "flight_programs": {},
        "docked_children": [],
    }
    snap["assemblies"]["asm_tanker"] = {
        "assembly_id": "asm_tanker",
        "node_id": "leo_return",
        "in_transit": False,
        "link_tier": "low_rate_beacon",
        "fuel_lox_t": 50.0,
    }
    snap["payload_kits"]["kit-solar"] = {"id": "kit-solar", "node_id": "leo_return", "label": "Solar-Kit"}
    db.save_state_snapshot(10, True, snap)

    client = FakeClient()
    dx = Dispatcher(db, client, live=True)

    # 9a. Orbital dock: uploads albion-docking -> waits for high_gain_pass -> binds -> docks -> verifies
    dock_m = DockingAndDepotMission(
        DockingAndDepotConfig(
            operation="dock",
            primary_assembly_id="asm_station",
            secondary_assembly_id="asm_tanker",
            allow_unqualified=True,
        ),
        db,
        dx,
        catalog,
    )
    assert "queued" in dock_m.tick(build_world(db))
    up_act = client.posts[-1][1][0]
    assert up_act["kind"] == "upload_flight_software" and up_act["phase"] == "orbital_docking"
    emit_receipt(db, 1, 11, f"Compiled {up_act['name']}", created_id="gnc-dock-9")
    assert dock_m.tick(build_world(db)) == "confirmed"
    assert dock_m.state["step"] == "prepare"  # stays in prepare to bind gnc-dock-9

    # Blocked by low_rate_beacon pass gate
    assert "high_gain_pass" in dock_m.tick(build_world(db))

    # Open high_gain_pass
    emit_pulse(db, 2, 12, epoch=1, assemblies=[
        {"assembly_id": "asm_station", "node_id": "leo_return", "link_tier": "high_gain_pass"},
        {"assembly_id": "asm_tanker", "node_id": "leo_return", "link_tier": "high_gain_pass"},
    ])
    assert "queued" in dock_m.tick(build_world(db))
    bind_act = client.posts[-1][1][0]
    assert bind_act["kind"] == "bind_flight_software" and bind_act["program_id"] == "gnc-dock-9"
    emit_receipt(db, 3, 13, "Bound gnc-dock-9 to asm_station")
    assert dock_m.tick(build_world(db)) == "confirmed"
    assert dock_m.state["step"] == "execute"

    assert "queued" in dock_m.tick(build_world(db))
    assert client.posts[-1][1][0] == {
        "kind": "dock_assemblies",
        "primary_assembly_id": "asm_station",
        "secondary_assembly_id": "asm_tanker",
    }
    emit_receipt(db, 4, 14, "Docked asm_station and asm_tanker")
    assert dock_m.tick(build_world(db)) == "confirmed"
    assert dock_m.state["step"] == "verify"

    db.ingest_packets(
        1,
        [{
            "seq": 5,
            "tick": 14,
            "kind": "flight_playback",
            "data": {
                "id": "flt-dock-1",
                "assembly_id": "asm_station",
                "phase": "orbital_docking",
                "outcome": "success",
                "diagnostic": "Hard capture at 1.4 m",
            },
        }],
        "ws",
    )
    dock_m.tick(build_world(db))
    assert dock_m.is_done

    # 9b. transfer_propellant
    xfer_m = DockingAndDepotMission(
        DockingAndDepotConfig(
            operation="transfer_propellant",
            from_assembly_id="asm_tanker",
            to_assembly_id="asm_station",
            propellant={"lox": 12.5},
        ),
        db,
        dx,
        catalog,
    )
    xfer_m.tick(build_world(db))  # prepare -> execute
    assert "queued" in xfer_m.tick(build_world(db))
    assert client.posts[-1][1][0] == {
        "kind": "transfer_propellant",
        "from_assembly_id": "asm_tanker",
        "to_assembly_id": "asm_station",
        "lox_tonnes": 12.5,
    }
    emit_receipt(db, 6, 15, "Transferred propellant from asm_tanker to asm_station")
    assert xfer_m.tick(build_world(db)) == "confirmed"
    xfer_m.tick(build_world(db))
    assert xfer_m.is_done

    # 9c. buy_depot_fuel
    buy_m = DockingAndDepotMission(
        DockingAndDepotConfig(
            operation="buy_depot_fuel",
            spacecraft_id="asm_station",
            depot_assembly_id="asm_rival_depot",
            propellant={"lox": 8.0},
            max_unit_price=1500.0,
        ),
        db,
        dx,
        catalog,
    )
    buy_m.tick(build_world(db))
    assert "queued" in buy_m.tick(build_world(db))
    assert client.posts[-1][1][0] == {
        "kind": "buy_depot_fuel",
        "spacecraft_id": "asm_station",
        "depot_assembly_id": "asm_rival_depot",
        "propellant": {"lox": 8.0},
        "max_unit_price": 1500.0,
    }
    emit_receipt(db, 7, 16, "Bought depot fuel for asm_station from asm_rival_depot")
    assert buy_m.tick(build_world(db)) == "confirmed"
    buy_m.tick(build_world(db))
    assert buy_m.is_done

    # 9d. deploy_kit
    kit_m = DockingAndDepotMission(
        DockingAndDepotConfig(operation="deploy_kit", kit_id="kit-solar", label="LEO-Solar-1"),
        db,
        dx,
        catalog,
    )
    kit_m.tick(build_world(db))
    assert "queued" in kit_m.tick(build_world(db))
    assert client.posts[-1][1][0] == {"kind": "deploy_kit", "kit_id": "kit-solar", "label": "LEO-Solar-1"}
    emit_receipt(db, 8, 17, "Deployed kit-solar", created_id="asm-solar-1")
    assert kit_m.tick(build_world(db)) == "confirmed"
    assert kit_m.state["deployed_assembly_id"] == "asm-solar-1"
    kit_m.tick(build_world(db))
    assert kit_m.is_done


# --------------------------------------------------------------------------- 10. FleetScheduler cap enforcement
class _SurfaceLaunchStub(BaseMission):
    def __init__(self, idx: int, db, dx):
        super().__init__(f"launch_{idx}", ["launch", "done"], db, dx)
        self.idx = idx

    def plan(self, w):
        if self.state["step"] == "launch":
            return "act", (
                f"launch lifter {self.idx}",
                [{
                    "kind": "launch_transit",
                    "assembly_id": f"asm_lifter_{self.idx}",
                    "destination_node": "leo_return",
                    "launch_azimuth_deg": 51.6,
                }],
            )
        return "wait", "done"


class _BulkTradeStub(BaseMission):
    def __init__(self, name: str, count: int, db, dx):
        super().__init__(name, ["trade", "done"], db, dx)
        self.count = count

    def plan(self, w):
        if self.state["step"] == "trade":
            batch = [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 1.0}
                     for _ in range(self.count)]
            return "act", (f"buy {self.count} chunks", batch)
        return "wait", "done"


def test_fleet_scheduler_enforces_surface_launch_and_action_caps(db, snapshot):
    _grant_all(db)
    seed_world(db, snapshot, epoch=1, tick=10)
    client = FakeClient()
    dx = Dispatcher(db, client, live=True)

    # 5 concurrent Earth surface launch missions: cap is MAX_SURFACE_LAUNCHES_PER_TICK (4)
    launch_missions = [(10 + i, _SurfaceLaunchStub(i, db, dx)) for i in range(5)]
    fr = FaultResponder(db, dx)
    sched = FleetScheduler(dx, launch_missions, fault_responder=fr)

    daemon = Daemon(db, client, live=True, missions=[sched], period_s=0.0)
    daemon.run(iterations=1)

    assert len(client.posts) == MAX_SURFACE_LAUNCHES_PER_TICK
    st = sched.fleet_status(build_world(db))
    assert st["budget"]["surface_launches"] == 0
    assert st["budget"]["actions"] == MAX_ACTIONS_PER_TICK - 4
    # 5th launch mission was deferred via rate_limited without halting or incrementing attempt
    fifth = launch_missions[4][1]
    assert not fifth.is_halted and fifth.state["attempt"] == 0 and fifth.state.get("pending") is None
    assert "rate_limited" in st["last_tick_results"][fifth.name]

    # Advance to tick 11 -> 5th launch now succeeds!
    emit_pulse(db, 1, 11, epoch=1)
    sched.tick(build_world(db))
    assert len(client.posts) == 5

    # Now test 64 actions/tick cap at tick 12 with two 40-action batches
    emit_pulse(db, 2, 12, epoch=1)
    dx2 = Dispatcher(db, FakeClient(), live=True)
    m_hi = _BulkTradeStub("hi_prio", 40, db, dx2)
    m_lo = _BulkTradeStub("lo_prio", 40, db, dx2)
    sched2 = FleetScheduler(dx2, [(1, m_hi), (2, m_lo)])
    res = sched2.tick(build_world(db))
    assert "queued" in res["hi_prio"]
    assert "rate_limited" in res["lo_prio"]
    assert not m_lo.is_halted and m_lo.state["attempt"] == 0
    assert sched2.remaining_budget(12)["actions"] == MAX_ACTIONS_PER_TICK - 40


def test_fault_responder_observes_actual_bind_after_stale_snapshot(db, snapshot):
    from groundseg.fsw import registry
    snap = seed_world(db, snapshot, epoch=1, tick=20)
    aid = "asm_starter_lifter_1"
    snap["assemblies"][aid].update(
        node_id="leo_return", has_fault=True, site_autonomy_program_id=None,
        policy={"duty_cycle": 0.0, "enabled": False},
    )
    db.save_state_snapshot(20, True, snap)
    prog = registry.get("albion-site-guardian")
    summary = f"bound Edge Site Autonomy '{prog.version_name}' (edge-39156) to {aid} (0-lag local control active)"

    def site_steps():
        fr = FaultResponder(db, Dispatcher(db, None, live=False))
        return [x["action"] for x in fr.diagnose(build_world(db)) if "site_autonomy" in x["action"]["kind"]]

    emit_receipt(db, 1, 21, summary, ok=False)
    emit_receipt(db, 2, 22, "queued " + summary)
    emit_pulse(db, 3, 23)
    assert {x["kind"] for x in site_steps()} == {"upload_site_autonomy", "bind_site_autonomy"}
    emit_receipt(db, 4, 24, summary.replace(aid, aid + "0"))
    emit_pulse(db, 5, 25)
    assert site_steps() == [prog.bind_action(aid, "edge-39156")]
    emit_receipt(db, 6, 26, summary)
    emit_pulse(db, 7, 27)
    assert not site_steps()
    emit_pulse(db, 8, 40)
    assert not site_steps()
    # A new snapshot explicitly missing the binding supersedes the historical receipt.
    snap["tick"] = 41
    db.save_state_snapshot(41, True, snap)
    assert site_steps()
