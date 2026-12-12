"""In-memory company and a disposable ground log. No live inventory or qualifications."""
from dataclasses import replace
from decimal import Decimal as D
import json

import pytest

from groundseg import actions as A
from groundseg import cli
from groundseg.approval import classify_batch
from groundseg.daemon.biopharma import BiopharmaShuttle, YARD, campaign, export_gross
from groundseg.daemon.cargo_shuttle import EXPORT
from groundseg.daemon.control import Dispatcher
from groundseg.daemon.world import AssemblyView, WorldView

HOME = "earth_jiuquan"
LEO = "leo_return"


@pytest.fixture
def world(snapshot):
    return WorldView(
        tick=100, snapshot_tick=100, pulse_tick=100, stream_epoch=7,
        company_id="test", home_spaceport_id=HOME, cash=4e6, credit_debt=0,
        weather={"spaceport_id": HOME, "clearance": "clear"},
        node_links={LEO: {"tier": "high_gain_pass"}},
        assemblies={}, blueprints=snapshot["blueprints"], inventories={HOME: {}, LEO: {}},
        flight_software={}, ingest_age_s=1, command_queue_len=0,
    )


@pytest.fixture
def shuttle(db, catalog):
    return BiopharmaShuttle(campaign(catalog), db, Dispatcher(db, None, live=False), catalog)


def test_physical_inputs_and_recipe(shuttle, world, db):
    assert shuttle.cfg.targets_t == {"refined_rare": 6, "silicon": 4.8, "water_ice": 19.2}
    for bad in (replace(world, snapshot_tick=None), replace(world, snapshot_tick=101),
                replace(world, command_queue_len=None), replace(world, redacted_inventory_nodes=[HOME])):
        assert shuttle.preview(bad)["verdict"] == "wait"
    plan = shuttle.progress(world)
    assert plan["minimum_return_inputs_t"] == {"refined_rare": 3, "silicon": 2.4, "water_ice": 9.6}
    assert plan["preview"]["verdict"] == "wait" and "water_ice" in plan["preview"]["reason"]
    assert plan["indicative_sale"] is None
    assert not db.conn.execute("SELECT 1 FROM outbox").fetchone()
    assert shuttle._remaining(world, {EXPORT: D("5.4")}) == {"refined_rare": D(3), "water_ice": D("9.6"),
                                                           "silicon": D("2.4")}


def test_guard_lab_build_and_lift(shuttle, world, catalog, db):
    world.inventories[LEO].update(shuttle.cfg.targets_t)
    assert shuttle.preview(world)["step"] == "register_yard"
    world.blueprints["yard"] = {**YARD, "dry_mass_t": 11.05, "import_cost": 200000}
    assert shuttle.preview(world)["step"] == "pack_yard"
    assert "cash floor" in shuttle.preview(replace(world, cash=800000))["reason"]
    db.conn.execute("INSERT INTO events VALUES(7,1,90,'warning','debris','KESSLER collision at leo_return: old')")
    assert "Kessler" in shuttle.preview(world)["reason"]
    db.conn.execute("DELETE FROM events")
    next(n for n in catalog["nodes"] if n["id"] == LEO)["collision_risk_pct"] = 100
    assert "collision risk" in shuttle.preview(world)["reason"]


def test_wrecked_lab_and_duplicate_kits(shuttle, world):
    world.inventories[LEO].update(shuttle.cfg.targets_t)
    world.blueprints["yard"] = {**YARD, "dry_mass_t": 11.05, "import_cost": 200000}
    lab = AssemblyView("lab", YARD["name"], "yard", LEO, health=.05, bus_temp_k=288)
    world.assemblies["lab"] = lab
    assert "lab health" in shuttle.preview(world)["reason"]
    lab.health = .9
    p = shuttle.preview(world)
    assert p["step"] == "recipe" and p["actions"][0]["recipe"] == EXPORT
    world.payload_kits["kit"] = {"label": YARD["name"], "mass_t": 11.05, "node_id": HOME, "blueprint_id": "yard"}
    assert "multiple labs" in shuttle.preview(world)["reason"]
    world.payload_kits["kit"]["mass_t"] = 11.04999
    assert shuttle.preview(world)["verdict"] == "halt"


def test_sales_require_landed_quantity_approval_and_observed_settlement(shuttle, world, db):
    world.inventories[HOME][EXPORT] = 8
    assert "sell_export" != shuttle.preview(world).get("step")
    shuttle.state.update(returns=1, landed_t=5.4)
    sale = shuttle.preview(world)
    assert sale["step"] == "sell_export"
    assert sale["actions"] == [A.spot_trade(HOME, EXPORT, -5.4)]
    assert classify_batch(sale["actions"])[0] == ("spend",)
    pending = {"step": "sell_export", "batch": sale["actions"], "tick": 99, "stock_before": 8, "epoch": 7}
    world.inventories[HOME][EXPORT] = 2.6
    assert not shuttle._confirmed(world, pending)
    for epoch, ok in [(6, 1), (7, 0), (7, 1)]:
        db.conn.execute("""INSERT INTO action_receipts(stream_epoch,seq,tick,ok,summary,data)
                           VALUES(?,?,100,?,?,'{}')""", (epoch, 1+ok, ok, f"sold 5.4t {EXPORT} at {HOME}"))
        assert shuttle._confirmed(world, pending) == (epoch == 7 and bool(ok))
    shuttle._record_effect(world, pending)
    assert shuttle.state["sales"] == 1 and not shuttle.state["landed_t"]
    assert shuttle.preview(world).get("step") != "sell_export"


def test_cash_quote_is_integrated_and_never_implies_stock(shuttle, db, world):
    total = export_gross(5.4, 0, 145)
    assert total.quantize(D(".01")) == D("1290166.78")
    assert total < D("5.4") * 241800
    assert abs(total - export_gross(2, 0, 145) - export_gross(3.4, 2, 145)) < D("1e-19")
    for v in (-1, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            export_gross(v, 0, 145)
    with pytest.raises(ValueError):
        export_gross(5.4, 0, 0)
    db.save_market_snapshot(100, "macro", {"sectors": {"zero_g_manufacturing": {
        "demand_capacity": 145, "tick_world_supply": 0}}})
    p = shuttle.progress(world)
    assert p["indicative_sale"]["hypothetical_gross_usd"] == 1290166.78
    assert p["preview"]["verdict"] == "wait"
    assert shuttle.progress(replace(world, tick=106))["indicative_sale"] is None


def test_persisted_pending_and_epoch_change(shuttle, world, db):
    db.set_meta(shuttle.key, {"owner": ["test", 7], "pending": {
        "status": "queued", "step": "outbound", "tick": 98, "batch": [{"source": "private"}]}})
    p = shuttle.progress(world)
    assert p["preview"]["status"] == "queued" and "private" not in json.dumps(p)
    assert shuttle.progress(replace(world, stream_epoch=8))["preview"]["verdict"] == "halt"


def test_local_plan_cli(tmp_path, monkeypatch, capsys):
    from groundseg.db import GroundDB

    monkeypatch.setattr(cli, "_local_db", lambda: GroundDB(tmp_path / "empty.sqlite3"))
    assert cli.main(["plan", "--profile", "cargo-shuttle"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["preview"]["verdict"] == "wait" and result["snapshot_tick"] is None
    for flag in ("--allow-unqualified", "--expend-booster", "--allow-caution"):
        with pytest.raises(SystemExit):
            cli.main(["plan", "--profile", "cargo-shuttle", flag])
