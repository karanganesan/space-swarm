"""Offline logistics only. No game client, operational log, live grant or manifest writes."""

from dataclasses import replace
from decimal import Decimal

import pytest

from groundseg import actions as A
from groundseg.daemon.cargo_shuttle import (
    CargoShuttleConfig,
    CargoShuttleMission,
    biopharma_targets,
    rehearse_cargo,
    return_load_t,
)
from groundseg.daemon.control import Dispatcher, load_catalog
from groundseg.daemon.world import AssemblyView, WorldView
from groundseg.db import GroundDB
from groundseg.fsw import registry
from groundseg.strategy.playbook import playbook_blueprints
from groundseg.twin.tune import starter_vehicle
from groundseg.twin.vehicle import VehicleModel

HOME = "earth_jiuquan"
LEO = "leo_return"
BP = "bp_starter_lifter_mk1"
YARD = "albion-leo-shipyard"
FAB = "albion-leo-fab"


@pytest.fixture
def db(tmp_path):
    con = GroundDB(tmp_path / "test.sqlite3")
    yield con
    con.close()


@pytest.fixture(scope="module")
def cat():
    return load_catalog()


@pytest.fixture
def world():
    import json

    from groundseg.config import ROOT

    bp = json.loads((ROOT / "tests/fixture_telemetry_t0.json").read_text())["blueprints"][BP]
    return WorldView(
        tick=80,
        company_id="example",
        home_spaceport_id=HOME,
        cash=4e6,
        credit_debt=0,
        weather={"spaceport_id": HOME, "clearance": "clear"},
        assemblies={},
        blueprints={BP: bp},
        inventories={HOME: {}, LEO: {}},
        flight_software={},
        snapshot_tick=80,
        pulse_tick=80,
        ingest_age_s=1,
        command_queue_len=0,
        stream_epoch=8,
        node_links={LEO: {"tier": "high_gain_pass"}},
        payload_kits={
            "kit-y": {"mass_t": 11.05, "node_id": HOME, "label": YARD},
            "kit-f": {"mass_t": 10.35, "node_id": HOME, "label": FAB},
        },
    )


def mission(db, cat, *, live=False, **overrides):
    return CargoShuttleMission(CargoShuttleConfig(**overrides), db, Dispatcher(db, None, live=live), cat)


def lifter(w, full=True):
    tanks = starter_vehicle().propellant_order()
    if not full:
        tanks = {k: 0.0 for k in tanks}
    a = AssemblyView(
        "lift",
        "demo",
        BP,
        HOME,
        link_tier="high_gain_pass",
        health=1.0,
        fuel_total_t=sum(tanks.values()),
        tanks_t=tanks,
    )
    for name in ("albion-ascent", "albion-booster"):
        prog = registry.get(name)
        w.flight_software[name] = {"name": prog.version_name, "phase": prog.phase}
        a.flight_programs[prog.phase] = name
    w.assemblies["lift"] = a
    return a


def capsule(w, cat):
    summary = playbook_blueprints(cat)["albion_return_capsule"]
    bp = {**summary["action"], "dry_mass_t": summary["dry_mass_t"]}
    w.blueprints["bp-c"] = bp
    tanks = VehicleModel.from_blueprint(bp).propellant_order()
    asm = AssemblyView(
        "capsule",
        "capsule",
        "bp-c",
        LEO,
        link_tier="high_gain_pass",
        health=1.0,
        fuel_total_t=sum(tanks.values()),
        tanks_t=tanks,
        tps_integrity=1,
    )
    w.assemblies["capsule"] = asm
    w.inventories[LEO]["zero_g_biopharma"] = 6.0
    return asm


@pytest.fixture
def reviewed_pair(monkeypatch):
    """Only the logistics fixtures model a reviewed pair. Keep the actual registry untouched."""
    lookup = registry.get
    def fixture_program(name):
        p = lookup(name)
        return replace(p, qualified=True) if p.name in ("albion-ascent", "albion-booster") else p
    monkeypatch.setattr(registry, "get", fixture_program)


def test_unreviewed_booster_blocks_rehearsal_and_dispatch(db, cat, world, monkeypatch):
    lookup = registry.get
    monkeypatch.setattr(registry, "get", lambda n: replace(lookup(n), qualified=False)
                        if n == "albion-booster" else lookup(n))
    lifter(world)
    preview = mission(db, cat, live=True).preview(world)
    for plan in (preview, rehearse_cargo(cat)):
        assert plan["verdict"] == "wait" and "qualification" in plan["reason"]
        assert not plan.get("trips") and not plan.get("actions")
    assert not db.conn.execute("select count(*) from outbox").fetchone()[0]


def test_dry_rehearsal_conserves_inventory_and_prioritizes_shipyard(cat, reviewed_pair):
    result = rehearse_cargo(cat)
    assert result["dry_run"] and result["assumed_arrivals"]
    assert result["supplied_t"] == {"refined_rare": 3, "silicon": 2.4, "water_ice": 9.6}
    assert len(result["trips"]) == 3
    assert [t["kits"] for t in result["trips"]] == [[YARD], [FAB], []]
    assert all(t["payload_t"] <= 13.5 and t["azimuth_deg"] == 124.734 for t in result["trips"])
    assert result["steps"].count("deploy") == 2
    assert result["illustrative_return_t"] == 5.5 and result["illustrative_return_total_t"] == 13.715


def test_exact_manifest(db, cat, world, reviewed_pair):
    lifter(world)
    world.inventories[HOME] = {"items": biopharma_targets(cat)}
    m = mission(db, cat, targets_t=biopharma_targets(cat))
    p = m.preview(world)
    assert p["step"] == "outbound"
    a = p["actions"][0]
    assert not A.validate_batch([a])
    assert a["kits"] == ["kit-y"]
    assert a["cargo"] == {"water_ice": 1.568, "refined_rare": 0.49, "silicon": 0.392}
    assert a["launch_azimuth_deg"] == 124.734 and "weather_override" not in a
    assert sum(Decimal(str(t)) for t in a["cargo"].values()) + Decimal("11.05") == Decimal("13.5")
    assert not db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]


def test_buy_net_fuel_and_freight_then_refuel(db, cat, world):
    asm = lifter(world, False)
    world.inventories[HOME] = {"lox": 5, "lh2": 50}
    m = mission(db, cat, targets_t={"lox": 1})
    p = m.preview(world)
    assert p["step"] == "supply" and p["estimated_usd"] > 0
    assert {a["commodity"]: a["delta_tonnes"] for a in p["actions"]} == {"lch4": 90.2, "lox": 410.07}
    world.inventories[HOME].update(lch4=90.2, lox=415.07)
    p = m.preview(world)
    assert p["step"] == "refuel" and p["actions"][0]["lox_tonnes"] == 414.07
    asm.fuel_total_t = 300
    assert m.plan(world)[0] == "halt"


def test_hold_oversized_or_unknown_mass_and_unsafe_equipment(db, cat, world):
    m = mission(db, cat)
    world.payload_kits["kit-y"]["mass_t"] = 13.50000000001
    assert m.plan(world)[0] == "halt"
    world.payload_kits["kit-y"].pop("mass_t")
    assert m.plan(world)[0] == "halt"
    world.payload_kits.pop("kit-y")
    a = lifter(world)
    a.has_fault = True
    assert m.plan(world)[0] == "wait"
    a.has_fault = False
    a.raw["stages_expended"] = 1
    assert m.plan(world)[0] == "wait"


@pytest.mark.parametrize(
    "field,value",
    [
        ("ingest_age_s", 16),
        ("snapshot_tick", None),
        ("command_queue_len", 1),
        ("weather", {"clearance": "scrub"}),
        ("weather", {"clearance": "caution"}),
        ("weather", {"clearance": "clear", "spaceport_id": "earth_wallops"}),
    ],
)
def test_wait_on_missing_or_stale_inputs(db, cat, world, field, value):
    lifter(world)
    setattr(world, field, value)
    assert mission(db, cat).plan(world)[0] == "wait"


def test_no_moving_kits_and_no_empty_lift(db, cat, world):
    m = mission(db, cat)
    for kit in world.payload_kits.values():
        kit["in_transit"] = True
    assert m.plan(world)[0] == "wait"
    world.payload_kits["kit-y"].update(node_id=LEO, in_transit=False)
    world.node_links[LEO] = {"tier": "low_rate_beacon", "next_pass_tick": 88}
    assert m.plan(world)[0] == "wait"
    world.node_links[LEO]["tier"] = "high_gain_pass"
    assert m.preview(world)["actions"] == [A.deploy_kit("kit-y")]


@pytest.mark.parametrize(
    "available,dry,fuel,cap,answer",
    [
        (6, 5.715, 2.5, 6, 5.5),
        (6, 6.01, 2.5, 6, 5.49),
        (5.42, 5.715, 2.5, 6, 5.42),
        (6, 6.123499999, 2.5, 6, 5.3765),
        (6, 6.123500001, 2.5, 6, 5.3764),
        (6, 5, 3, 2, 2),
        (6, 12, 2.01, 6, 0),
    ],
)
def test_mass_ceiling(available, dry, fuel, cap, answer):
    assert return_load_t(available, dry, fuel, cap) == answer


def test_cash_floor_and_real_approval_gate(db, cat, world):
    m = mission(db, cat, live=True, cash_floor_usd=50000)
    world.recovered_boosters = [{"blueprint_id": BP}]
    world.cash = 50000
    assert m.plan(world)[0] == "wait"
    world.cash = 4e6
    ceiling = m.preview(world)["estimated_usd"]
    assert ceiling >= world.blueprints[BP]["import_cost"] * 0.84
    assert m.tick(world) == "build: awaiting_approval"
    assert mission(db, cat, live=True, cash_floor_usd=50000).tick(world) == "build: awaiting_approval"
    requests = m.dx.approval_gate.list_requests()
    assert len(requests) == 1 and requests[0]["estimated_usd"] == ceiling
    assert not m.dx.approval_gate.list_grants()
    world.stream_epoch += 1
    assert "epoch changed" in m.tick(world)


def test_launch_needs_human_and_revalidates_before_retry(db, cat, world, reviewed_pair):
    lifter(world)
    m = mission(db, cat, live=True)
    assert m.tick(world) == "outbound: awaiting_approval"
    assert len(m.dx.approval_gate.list_requests()) == 1
    world.weather["clearance"] = "scrub"
    assert m.tick(world).startswith("wait")
    world.weather["clearance"] = "clear"
    world.payload_kits.pop("kit-y")
    assert "plan changed" in m.tick(world)
    world.snapshot_tick -= 2
    assert "inventory" in m.tick(world)


def test_return_qualification_and_mass_cannot_be_skipped(db, cat, world):
    asm = capsule(world, cat)
    m = mission(db, cat, max_outbound=0)
    if not registry.get("albion-capsule").qualified:
        assert "qualification" in m.preview(world)["reason"]
    world.blueprints["bp-c"]["dry_mass_t"] = 6.4
    assert "margin" in m.preview(world)["reason"]
    asm.has_fault = True
    assert "hardware" in m.preview(world)["reason"]


def test_reset_does_not_reuse_a_higher_tick_old_epoch_snapshot(db, cat, world):
    db.save_state_snapshot(80, True, {"tick": 80})
    db.conn.execute("INSERT INTO epochs(stream_epoch,server_tick,reason,at_wall) VALUES (8,79,'reset',1e12)")
    assert "current stream epoch" in mission(db, cat, live=True).tick(world)
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_ambiguous_post_requires_effect_not_just_elapsed_time(db, cat, world):
    m = mission(db, cat, live=True)
    m.state["pending"] = {
        "tick": 70,
        "step": "build",
        "status": "ambiguous",
        "batch": [A.build_assembly(BP, HOME, label="specific")],
    }
    lifter(world)
    assert "waiting for observed" in m.tick(world)
    world.assemblies["lift"].label = "specific"
    assert m.tick(world) == "confirmed build"
    assert m.state["sequence"] == 1 and not m.state["pending"]


def test_wrong_or_failed_flight_never_advances_loop(db, cat, world):
    m = mission(db, cat, live=True)
    asm = lifter(world)
    asm.node_id = LEO
    m.state["pending"] = {
        "tick": 70,
        "step": "outbound",
        "status": "queued",
        "batch": [A.launch_earth(asm.assembly_id, LEO, 124.734)],
    }
    db.conn.execute(
        "INSERT INTO flights(id,tick,assembly_id,phase,outcome,data) VALUES "
        "('id1',65,'lift','ascent','success','{}'),('id2',73,'other','ascent','success','{}')"
    )
    assert "waiting for observed" in m.tick(world)
    db.conn.execute(
        "INSERT INTO flights(id,tick,assembly_id,phase,outcome,data) VALUES "
        "('id3',71,'lift','ascent','rud','{}')"
    )
    assert "waiting for observed" in m.tick(world)
    assert m.state["outbound"] == 0


def test_outbound_confirmation_persists_across_restart(db, cat, world):
    m = mission(db, cat, live=True)
    asm = lifter(world)
    m.state["pending"] = {
        "tick": 70,
        "step": "outbound",
        "status": "queued",
        "batch": [A.launch_earth(asm.assembly_id, LEO, 124.734)],
    }
    db.conn.execute(
        "INSERT INTO flights(id,tick,assembly_id,phase,outcome,data) VALUES "
        "('id4',72,'lift','ascent','success','{}')"
    )
    assert "waiting for observed" in m.tick(world)
    asm.node_id = LEO
    assert m.tick(world) == "confirmed outbound"
    assert mission(db, cat, live=True).state["outbound"] == 1


def test_targets_are_explicit_and_sized_to_current_stock(db, cat, world, reviewed_pair):
    world.payload_kits.clear()
    assert mission(db, cat).plan(world)[0] == "wait"
    world.inventories[LEO] = {"avionics": 1.2, "structural_parts": 3}
    world.inventories[HOME] = {"avionics": 2}
    lifter(world)
    m = mission(db, cat, targets_t={"avionics": 3.1, "structural_parts": 3})
    assert m.preview(world)["actions"][0]["cargo"] == {"avionics": 1.9}
    with pytest.raises(ValueError):
        CargoShuttleConfig(max_return_t=6)
    with pytest.raises(ValueError):
        CargoShuttleConfig(targets_t={"unknown": 1})

def test_vehicle_reuse_flag_matches_first_stage_only(world):
    """NEV-blitz looks up veh.reusable before binding the booster program."""
    from copy import deepcopy

    bp = deepcopy(world.blueprints[BP])
    assert VehicleModel.from_blueprint(bp).reusable
    bp["stages"][0]["reusable"] = False
    bp["stages"][1]["reusable"] = True
    assert not VehicleModel.from_blueprint(bp).reusable
    assert not VehicleModel.from_blueprint({}).reusable

def test_stop_before_lifter_spend_for_unavailable_feedstock(db, cat, world):
    m = mission(db, cat, targets_t=biopharma_targets(cat), live=True)
    assert "refined_rare" in m.tick(world)
    assert not m.dx.approval_gate.list_requests()
    world.inventories[HOME] = {"refined_rare": 0.49, "water_ice": 1.568}
    assert m.tick(world) == "build: awaiting_approval"
    world.redacted_inventory_nodes = [LEO]
    assert "redacted" in m.tick(world)


def test_bad_capsule_does_not_block_second_healthy_capsule(db, cat, world):
    from copy import deepcopy
    bad = capsule(world, cat)
    good = deepcopy(bad)
    good.assembly_id = "second"
    world.assemblies["second"] = good
    bad.has_fault = True
    m = mission(db, cat, max_outbound=0)
    preview = m.preview(world)
    if not registry.get("albion-capsule").qualified:
        assert "qualification" in preview["reason"]
    else:
        assert preview["step"] in ("upload", "bind", "return")


def test_previous_epoch_success_never_confirms_a_current_launch(db, cat, world):
    m = mission(db, cat)
    asm = lifter(world)
    asm.node_id = LEO
    pending = {"step": "outbound", "epoch": 9, "tick": 71,
               "batch": [A.launch_earth("lift", LEO, 124.734)]}
    pkt = {"kind": "flight_playback", "seq": 7, "tick": 74,
           "data": {"id": "fixture", "assembly_id": "lift", "phase": "ascent", "outcome": "success"}}
    db.ingest_packets(8, [pkt], "ws")
    assert not m._confirmed(world, pending)
    db.ingest_packets(9, [pkt], "ws")
    assert m._confirmed(world, pending)
