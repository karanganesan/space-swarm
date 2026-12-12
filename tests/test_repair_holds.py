"""Regression for repeated LEO rejections and mistaken guardian aliases."""
from dataclasses import replace

from groundseg.daemon.control import Dispatcher, FaultResponder
from groundseg.daemon.world import AssemblyView, WorldView
from groundseg.fsw import registry


def world():
    return WorldView(
        tick=3810, stream_epoch=9, company_id="ours", cash=1e6, credit_debt=0,
        home_spaceport_id="earth_jiuquan", snapshot_tick=3700, pulse_tick=3810,
        ingest_age_s=1, weather=None, command_queue_len=0,
        inventories={"leo_return": {"structural_parts": 9}, "llo_depot": {"structural_parts": 9}},
        flight_software={}, blueprints={},
        assemblies={aid: AssemblyView(aid, node_id=node, health=0.7, site_autonomy_program_id="edge-2")
                    for aid, node in [("one", "leo_return"), ("two", "llo_depot"), ("pad", "earth_jiuquan")]},
    )


def rejected(db):
    db.record_epoch_reset(9, None, 0, 3700, "test")
    db.ingest_packets(9, [{"seq": 1, "tick": 3808, "kind": "action_receipt", "data": {
        "tick": 3808, "ok": False, "summary": "off-Earth robotic repair at 'leo_return' requires "
        "0.97t structural_parts (have 0.02t)"}}], "ws")


def repairs(db, w):
    f = FaultResponder(db, Dispatcher(db, None, live=False))
    return {v["assembly_id"] for v in f.diagnose(w) if v["action"]["kind"] == "repair_assembly"}


def test_repair_receipt_survives_restart_and_stale_inventory(db):
    w = world()
    assert repairs(db, w) == {"one", "two", "pad"}
    rejected(db)
    assert repairs(db, w) == {"two", "pad"}
    assert "one" in repairs(db, replace(w, tick=3807))
    assert "one" in repairs(db, replace(w, stream_epoch=10))
    w.snapshot_tick = 3809
    w.inventories["leo_return"]["structural_parts"] = 0.024
    assert "one" not in repairs(db, w)
    w.inventories["leo_return"]["structural_parts"] = 1.2
    assert "one" in repairs(db, w)
    w.redacted_inventory_nodes = ["leo_return"]
    assert "one" not in repairs(db, w)


def test_only_material_fill_rearms_before_next_snapshot(db):
    w = world()
    rejected(db)
    db.ingest_packets(9, [{"seq": 2, "tick": 3808, "kind": "action_receipt", "data": {
        "tick": 3808, "ok": False, "summary": "off-Earth robotic repair at 'leo_return' requires "
        "4.67t structural_parts (have 0.02t)"}}], "ws")
    for i, change in enumerate([{"buyer_id": "other"}, {"node_id": "mars"}, {"commodity": "avionics"},
                                {"quantity": 0.05}, {}], 3):
        data = dict(node_id="leo_return", commodity="structural_parts", buyer_id="ours", quantity=1.0)
        db.ingest_packets(9, [{"seq": i, "tick": 3809, "kind": "order_fill",
                               "data": {**data, **change}}], "ws")
        assert ("one" in repairs(db, w)) == (i == 7)


def test_rejected_bare_site_alias_never_shadows_versioned_guardian(db):
    w = world()
    p = registry.get("albion-site-guardian")
    asm = w.assemblies["one"]
    asm.has_fault, asm.site_autonomy_program_id = True, None
    w.site_autonomy_programs = {"edge-1": {"name": p.name + "-oldbytes"}}
    fr = FaultResponder(db, Dispatcher(db, None, live=False))
    fr.state["sent_bind"] = {"one": {"tick": 3800, "epoch": 9, "program_id": p.name}}
    def site_actions():
        return [f["action"] for f in fr.diagnose(w) if "site_autonomy" in f["action"]["kind"]]
    assert site_actions() == [p.upload_action(), p.bind_action("one", p.version_name)]
    w.site_autonomy_programs["edge-3"] = {"name": p.version_name, "sha256": "mismatch"}
    assert site_actions()[0]["kind"] == "upload_site_autonomy"
    w.site_autonomy_programs["edge-3"]["sha256"] = p.sha256
    assert site_actions() == [p.bind_action("one", "edge-3")]

def mixed_shortage(db):
    db.record_epoch_reset(9, None, 0, 3700, "test")
    db.ingest_packets(9, [
        {"seq": seq, "tick": 3808, "kind": "action_receipt", "data": {
            "tick": 3808, "ok": False,
            "summary": f"off-Earth robotic repair at 'leo_return' requires {parts}t structural_parts "
                       f"(have 0.41t) + {avionics}t avionics (have 0.08t)"}}
        for seq, parts, avionics in [(1, "4.85", "0.14"), (2, "0.95", "0.17")]
    ], "ws")


def test_mixed_repair_rejection_needs_an_entire_bill(db):
    mixed_shortage(db)
    w = world()
    assert repairs(db, w) == {"two", "pad"}
    w.snapshot_tick = 3809
    inv = w.inventories["leo_return"]
    inv.update(structural_parts=1.0, avionics=0.15)
    assert "one" not in repairs(db, w)  # covers only the separate minima
    inv.update(avionics=0.18)
    assert "one" in repairs(db, w)
    inv.update(structural_parts=0.5, avionics=0.5)
    assert "one" not in repairs(db, w)


def test_repair_does_not_reuse_filled_or_sold_inventory(db):
    mixed_shortage(db)
    w = world()
    for i, (key, amount, ours, ok) in enumerate([
        ("structural_parts", 1.0, True, False), ("avionics", .1, True, True),
        ("avionics", .1, False, False), ("avionics", .2, True, True),
    ], 3):
        db.ingest_packets(9, [{"seq": i, "tick": 3809, "kind": "order_fill",
                               "data": {"buyer_id": "ours" if ours else "other",
                                        "seller_id": "other" if ours else "ours",
                                        "quantity": amount, "node_id": "leo_return", "commodity": key}}], "ws")
        assert ("one" in repairs(db, w)) == ok
    db.ingest_packets(9, [{"seq": 7, "tick": 3810, "kind": "action_receipt", "data": {
        "ok": True, "tick": 3810, "summary":
        "robotic repair restored one to 80% (+25%, 15.0 kWh, 0.95t parts, 0.17t avionics)"}}], "ws")
    assert "one" not in repairs(db, w)


def test_one_repair_per_node_revenue_before_spent_stages(db):
    w = world()
    w.assemblies["one"].label = "albion-heavy-leo-1"
    w.assemblies["solar"] = replace(w.assemblies["one"], assembly_id="solar",
                                    label="albion-sbs-2", health=.62)
    assert repairs(db, w) == {"solar", "two", "pad"}
    w.assemblies["compute"] = replace(w.assemblies["one"], assembly_id="compute",
                                      blueprint_id="cluster", label="unrelated", health=.37)
    w.blueprints["cluster"] = {"modules": ["compute_cluster"]}
    assert repairs(db, w) == {"compute", "two", "pad"}
    w.assemblies["compute"].health = .04
    w.assemblies["compute"].has_fault = True
    assert repairs(db, w) == {"solar", "two", "pad"}

def robot_failure(db):
    db.record_epoch_reset(9, None, 0, 3700, "test")
    db.ingest_packets(9, [{"kind": "action_receipt", "seq": 1, "tick": 3808, "data": {
        "ok": False, "summary": "off-Earth repair at 'leo_return' requires co-located robotic capability "
        "(Fabricator, ShipyardCore, or FrameMobile rover)"}}], "ws")


def test_lost_yard_requires_an_observed_replacement_not_a_fill(db):
    robot_failure(db)
    w = world()
    w.inventories["leo_return"].update(avionics=50, structural_parts=50)
    assert repairs(db, w) == {"two", "pad"}
    assert "one" in repairs(db, replace(w, stream_epoch=10))
    w.assemblies["yard"] = yard = AssemblyView("yard", node_id="leo_return", blueprint_id="y", health=1,
                                               site_autonomy_program_id="edge-ok")
    w.blueprints["y"] = {"modules": ["shipyard_core"]}
    assert "one" not in repairs(db, w)
    w.snapshot_tick = 3809
    assert "one" in repairs(db, w)
    yard.health = 0.05
    assert "one" not in repairs(db, w)
    yard.health = 1
    w.blueprints["y"] = {"frame": "frame_mobile"}
    assert "one" in repairs(db, w)
    yard.in_transit = True
    assert "one" not in repairs(db, w)


def test_missing_assemblies_survive_restart_as_exclusions(db):
    w = world()
    db.record_epoch_reset(9, None, 0, 3700, "test")
    db.ingest_packets(9, [
        {"kind": "event", "seq": 1, "tick": 3807, "data": {
            "message": "KESSLER ORBITAL COLLISION at leo_return: uncontrolled sat (one) shattered at 10 km/s"}},
        {"kind": "action_receipt", "seq": 2, "tick": 3808, "data": {
            "ok": False, "summary": "unknown assembly 'two'"}},
    ], "ws")
    w.assemblies["one"].bus_temp_k = 410
    w.assemblies["two"].has_fault = True
    findings = FaultResponder(db, Dispatcher(db, None, live=False)).diagnose(w)
    assert {f["assembly_id"] for f in findings} == {"pad"}
    assert repairs(db, replace(w, tick=3806)) == {"one", "two", "pad"}


def test_inventory_snapshot_cannot_resurrect_a_disappeared_robot(db):
    robot_failure(db)
    w = world()
    w.snapshot_tick = 3809
    w.assemblies["yard"] = AssemblyView("yard", node_id="leo_return", blueprint_id="y", health=1)
    w.blueprints["y"] = {"modules": ["fabricator"]}
    db.ingest_packets(9, [{"kind": "telemetry_pulse", "tick": 3810, "seq": 2, "data": {
        "tick": 3810, "assemblies": [{"assembly_id": aid} for aid in ("one", "two", "pad")]}}], "ws")
    assert repairs(db, w) == {"two", "pad"}


def test_dispatcher_rejects_whole_failed_robot_batch_before_approval(db):
    robot_failure(db)
    db.ingest_packets(9, [{"kind": "telemetry_pulse", "tick": 3810, "seq": 2, "data": {
        "tick": 3810, "assemblies": [{"assembly_id": "one", "node_id": "leo_return", "health": 0.13}]}}],
        "ws")
    dx = Dispatcher(db, None, live=True)
    key, status = dx.submit("test", [{"kind": "repair_assembly", "assembly_id": "one"}], 3810, "blocked")
    assert status == "rejected" and "local_hold" in db.outbox_get(key)["response"]
    assert not db.conn.execute("SELECT id FROM approval_requests").fetchone()
