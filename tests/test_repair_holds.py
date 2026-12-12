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
