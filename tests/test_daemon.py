"""First-orbit mission state machine: dry-run safety and a full simulated live walk-through."""
import pytest

from groundseg.approval import ApprovalGate
from groundseg.daemon.control import Dispatcher, FirstOrbitConfig, FirstOrbitMission, load_catalog
from groundseg.daemon.world import build_world


class FakeClient:
    def __init__(self):
        self.posts = []

    def post_actions(self, actions, key):
        self.posts.append((key, actions))
        return {"ok": True, "queued": len(actions), "deduplicated": False}


def seed(db, snapshot):
    db.save_state_snapshot(0, True, snapshot)
    db.set_meta("home_spaceport_id", "earth_jiuquan")
    db.record_epoch_reset(1, None, 0, 0, "first_boot")


def receipt(db, seq, tick, summary, ok=True, created_id=None):
    db.ingest_packets(1, [{"seq": seq, "tick": tick, "kind": "action_receipt",
                           "data": {"ok": ok, "summary": summary, "created_id": created_id, "tick": tick}}], "ws")


def pulse(db, seq, tick, fuel_t, clearance="clear", in_transit=False):
    db.ingest_packets(1, [{"seq": seq, "tick": tick, "kind": "telemetry_pulse", "data": {
        "tick": tick, "cash": 3.9e6, "credit_debt": 0.0, "home_spaceport_id": "earth_jiuquan",
        "home_weather": {"spaceport_id": "earth_jiuquan", "clearance": clearance, "next_clear_eta_ticks": 0},
        "assemblies": [{"assembly_id": "asm_starter_lifter_1", "node_id": "earth_jiuquan", "fuel_t": fuel_t,
                        "in_transit": in_transit, "link_tier": "high_gain_pass"}]}}], "ws")


def test_dry_run_never_posts_and_is_isolated(db, snapshot):
    seed(db, snapshot)
    client = FakeClient()
    m = FirstOrbitMission(FirstOrbitConfig(), db, Dispatcher(db, client, live=False), load_catalog())
    out = m.tick(build_world(db))
    assert "dry_run" in out and client.posts == []
    assert db.get_meta("mission:first_orbit") is None  # live state untouched
    assert db.conn.execute("select status from outbox").fetchone()[0] == "dry_run"


def test_refuses_unqualified_ascent_software(db, snapshot, monkeypatch):
    import dataclasses
    from groundseg.fsw import registry
    real_get = registry.get
    monkeypatch.setattr(registry, "get", lambda n: dataclasses.replace(real_get(n), qualified=False))
    seed(db, snapshot)
    m = FirstOrbitMission(FirstOrbitConfig(), db, Dispatcher(db, FakeClient(), live=True), load_catalog())
    m.state["step"] = "bind_ascent"
    verdict, note = m.plan(build_world(db))
    assert verdict == "wait" and "not qualified" in note


def test_full_live_walkthrough_with_receipts(db, snapshot):
    seed(db, snapshot)
    ApprovalGate(db).issue_grant(
        approver="navasini",
        scopes=("launch", "spend"),
        max_usd=1_000_000.0,
        reason="test live walkthrough",
    )
    client = FakeClient()
    m = FirstOrbitMission(FirstOrbitConfig(allow_unqualified=True), db, Dispatcher(db, client, live=True),
                          load_catalog())
    seq, tick = [0], [0]

    def nxt():
        seq[0] += 1
        return seq[0]

    # buy
    assert "queued" in m.tick(build_world(db))
    kinds = [a["commodity"] for a in client.posts[-1][1]]
    assert sorted(kinds) == ["lch4", "lh2", "lox"]
    for c in kinds:
        receipt(db, nxt(), 1, f"Bought {c} at earth_jiuquan")
    assert m.tick(build_world(db)) == "confirmed" and m.state["step"] == "refuel"
    # refuel
    m.tick(build_world(db))
    receipt(db, nxt(), 2, "Refuelled asm_starter_lifter_1")
    assert m.tick(build_world(db)) == "confirmed"
    # uploads
    for step, gnc in (("upload_ascent", "gnc-1"), ("upload_booster", "gnc-2")):
        assert m.state["step"] == step
        m.tick(build_world(db))
        name = client.posts[-1][1][0]["name"]
        receipt(db, nxt(), 3, f"Compiled {name}", created_id=gnc)
        assert m.tick(build_world(db)) == "confirmed"
    # binds use the server-assigned program ids
    for step, gnc in (("bind_ascent", "gnc-1"), ("bind_booster", "gnc-2")):
        assert m.state["step"] == step
        m.tick(build_world(db))
        assert client.posts[-1][1][0]["program_id"] == gnc
        receipt(db, nxt(), 4, "Bound program to asm_starter_lifter_1")
        assert m.tick(build_world(db)) == "confirmed"
    # launch gated on weather and fuel
    assert m.state["step"] == "launch"
    pulse(db, nxt(), 5, fuel_t=520.0, clearance="scrub")
    assert "weather scrub" in m.tick(build_world(db))
    pulse(db, nxt(), 6, fuel_t=100.0)
    assert "fuel" in m.tick(build_world(db))
    pulse(db, nxt(), 7, fuel_t=520.0)
    assert "queued" in m.tick(build_world(db))
    launch = client.posts[-1][1][0]
    assert launch["destination_node"] == "leo_return" and 40.0 <= launch["launch_azimuth_deg"] <= 175.0
    receipt(db, nxt(), 8, "Launched asm_starter_lifter_1 -> leo_return")
    assert m.tick(build_world(db)) == "confirmed" and m.state["step"] == "in_flight"
    db.ingest_packets(1, [{"seq": nxt(), "tick": 9, "kind": "flight_playback", "data": {
        "id": "flt-1", "assembly_id": "asm_starter_lifter_1", "phase": "ascent", "outcome": "success",
        "diagnostic": "Orbit achieved"}}], "ws")
    m.tick(build_world(db))
    assert m.state["step"] == "done"
    # every POST carried a deterministic key
    assert all(k.startswith("albion:first_orbit:") for k, _ in client.posts)


def test_failed_receipt_retries_then_halts(db, snapshot):
    seed(db, snapshot)
    client = FakeClient()
    m = FirstOrbitMission(FirstOrbitConfig(), db, Dispatcher(db, client, live=True), load_catalog())
    m.state["step"] = "refuel"
    for i in range(3):
        m.tick(build_world(db))
        receipt(db, 100 + i, 10 + i, "Refuel failed for asm_starter_lifter_1: no lox at node", ok=False)
        m.tick(build_world(db))
    assert "failed 3x" in m.state["halted"]
    assert len({k for k, _ in client.posts}) == 3  # each attempt used a fresh key
