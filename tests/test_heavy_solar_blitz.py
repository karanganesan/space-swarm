"""Heavy preview and Earth import constraints are offline."""
import json

import pytest

from groundseg.daemon.nev_blitz import requires_orbital_fabrication
from scripts import heavy_solar_blitz as h


@pytest.mark.parametrize("route, mass, number", [
    ("sso_vandenberg", 23.4, 3), ("sso_saxavord", 23.4, 3), ("leo_jiuquan", 31.2, 4)
])
def test_route(capsys, route, mass, number):
    assert h.main(["--route", route, "--waves", "5"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["total_sats"] == number * 5 and plan["payload_t"] == mass
    assert plan["fallback_route"] is None and plan["draw_credit_usd"] == 0
    assert plan["setup_peering"] == h.A.set_peering_policy(250, 5000)


@pytest.mark.parametrize("args", [["--live"], ["--cash-floor", "nan"], ["--waves", "0"],
                                  ["--draw-credit", "2500001"], ["--start-wave", "-1"]])
def test_guardrails(args):
    with pytest.raises(SystemExit):
        h.main(args)


def test_cash_imports_are_not_local_bom():
    tx = ["solar_power_transmitter"]
    assert not requires_orbital_fabrication({}, "frame_orbital", tx)
    assert requires_orbital_fabrication({}, "frame_orbital", tx * 2)
    modules = ["compute_cluster"] + ["solar_array"] * 3
    assert not requires_orbital_fabrication({}, "frame_orbital", modules, solar_area_m2=300)
    assert requires_orbital_fabrication({}, "frame_orbital", modules, solar_area_m2=300.01)
    assert requires_orbital_fabrication({}, "frame_orbital", modules, vacuum_only=True)
    for k in ("nuclear_core", "ntp_thruster", "ion_thruster"):
        assert requires_orbital_fabrication({}, "frame_orbital", modules + [k])


# --- Wave gates: Kessler debris at destination, beamed-energy stop price, peering, repay ($0, offline)
from types import SimpleNamespace  # noqa: E402

MACRO = {"macro_economy": {"sectors": {
    "beamed_energy": {"clearing_price_usd": 170.94, "saturation_ratio": 2.78},
    "orbital_compute": {"clearing_price_usd": 94.85, "saturation_ratio": 8.52},
}}}
KESSLER = ("KESSLER ORBITAL COLLISION at sso_polar: uncontrolled albion-hsbs-3-3 (asm-41751) "
           "shattered at 11.7 km/s (549 GJ)")


def _gate(**kw):
    args = dict(cash=1_322_000.0, est_wave_usd=775_000.0, cash_floor=500_000.0,
                beamed_price=170.94, min_beamed_price=135.0, kessler=[])
    args.update(kw)
    return h.wave_gate(**args)


def test_saxavord_route_preview_includes_gate_settings(capsys):
    rc = h.ROUTES["sso_saxavord"]
    assert (rc["spaceport"], rc["dest"], rc["azimuth_deg"]) == ("earth_saxavord", "sso_polar", -15.75)
    assert h.main(["--route", "sso_saxavord", "--waves", "1", "--start-wave", "5"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["min_beamed_price_usd"] == 135.0 and plan["pause_ticks"] == 35 and "preflight" not in plan


@pytest.mark.parametrize("args", [["--min-beamed-price", "nan"], ["--pause-ticks", "-1"]])
def test_gate_flag_guardrails(args):
    with pytest.raises(SystemExit):
        h.main(args)


def test_sector_price_reads_macro_economy():
    assert h.sector_price(MACRO, "beamed_energy") == pytest.approx(170.94)
    assert h.sector_price(MACRO, "orbital_compute") == pytest.approx(94.85)
    assert h.sector_price({}, "beamed_energy") is None


def test_gate_passes_only_when_every_check_passes():
    assert _gate() is None
    assert "floor" in _gate(cash=390_137.0)
    assert "unknown" in _gate(cash=None)
    assert "stop price" in _gate(beamed_price=134.99)
    assert "unknown" in _gate(beamed_price=None)


def test_kessler_debris_at_destination_blocks_the_wave():
    msgs = [(4282, KESSLER), (4315, "Conjunction avoided at leo_return: albion-sbs-4 evaded")]
    hits = h.kessler_hits(msgs, "sso_polar", since_tick=4314 - h.KESSLER_LOOKBACK_TICKS)
    assert len(hits) == 1 and "Kessler" in _gate(kessler=hits)
    assert h.kessler_hits(msgs, "leo_return", since_tick=0) == []
    assert h.kessler_hits(msgs, "sso_polar", since_tick=4300) == []


def test_peering_policy_is_skipped_when_already_set(db):
    assert h.peering_already_set(SimpleNamespace(max_auto_relay_fee=250.0, max_auto_pad_fee=5000.0), db)
    assert not h.peering_already_set(SimpleNamespace(max_auto_relay_fee=100.0, max_auto_pad_fee=5000.0), db)
    assert not h.peering_already_set(SimpleNamespace(), db)


def test_low_price_repay_goes_through_dispatcher_only_when_asked():
    sent = []

    class FakeDispatcher:
        def submit(self, scope, batch, tick, intent, attempt=0, **kw):
            sent.append((scope, batch, kw["estimated_usd"]))
            return "id", "awaiting_approval"

    w = SimpleNamespace(cash=1_322_000.0, credit_debt=2_566_104.0, tick=4320)
    h._low_price_action(SimpleNamespace(cash_floor=500_000.0, repay_surplus=False), FakeDispatcher(), w, MACRO)
    assert sent == []
    h._low_price_action(SimpleNamespace(cash_floor=500_000.0, repay_surplus=True), FakeDispatcher(), w, MACRO)
    assert sent == [("heavy_blitz:repay_surplus_t4320", [{"kind": "repay_credit", "amount": 822_000.0}], 822_000.0)]

def test_compute_design_and_costs(capsys):
    assert h.main(["--with-compute", "--waves", "1"]) == 0
    plan = json.loads(capsys.readouterr().out)
    q = plan["local_catalog_estimate"]
    assert plan["route"] == "leo_jiuquan"
    assert plan["payload_t"] == 32.85 and plan["total_sats"] == 3
    assert q["kit_t"] == 10.95 and q["kit_usd"] == 147840
    assert q["design"] == h.A.register_blueprint(
        "albion_compute_3s", "frame_orbital",
        ["compute_cluster", "solar_array", "solar_array", "solar_array", "radiator", "battery_bank"])
    assert q["build_and_fuel_usd"] > 3 * 147840
    assert plan["estimated_total_usd"] == q["wave_budget_usd"] >= q["build_and_fuel_usd"]


@pytest.mark.parametrize("flags", [
    ["--with-compute", "--route", "sso_vandenberg"], ["--live", "--i-understand-live", "--preflight"]
])
def test_no_implicit_compute_reroute_or_live_preview(flags):
    with pytest.raises(SystemExit):
        h.main(flags)


def test_slippage_integrated_once_and_budget_rounded_up(catalog):
    import math
    from decimal import Decimal

    route = h.ROUTES["sso_vandenberg"]
    pad = catalog["spot_prices_by_hub"][route["spaceport"]]
    pad["lox"] = 850
    q = h.payload_quote(catalog, route)
    qty = 696.54
    expected = 850 * 1.07 * math.expm1(.00026 * qty) / .00026
    assert expected <= q["fuel_usd"]["lox"] < expected + .01
    assert q["wave_budget_usd"] > route["est_wave_usd"]
    assert q["kit_usd"] == 102120
    fuel = sum(Decimal(str(x)) for x in q["fuel_usd"].values())
    hardware = 3 * Decimal("102120") + Decimal("313442") * Decimal(".92")
    assert Decimal(str(q["wave_budget_usd"])) == hardware + fuel
    del pad["lox"]
    with pytest.raises(ValueError):
        h.payload_quote(catalog, route)


def test_compute_gate_prices_risk_and_cash_are_independent(catalog):
    rc = h.ROUTES["leo_jiuquan"]
    args = SimpleNamespace(with_compute=True, cash_floor=500000, min_beamed_price=135)
    cat = catalog
    cat["tick"] = 10
    node = next(n for n in cat["nodes"] if n["id"] == rc["dest"])
    node["collision_risk_pct"] = 1
    macro = {"tick": 10, "sectors": {
        "beamed_energy": {"clearing_price_usd": 130.0},
        "orbital_compute": {"clearing_price_usd": 80.0},
    }}

    def check(cash=2_000_000, hits=None):
        return h.assess_wave(cat, macro, rc, args, cash=cash, tick=10, hits=hits or [])

    assert check()["stops"] == []
    estimate = check()["compute"]
    assert estimate["gross_usd_per_tick_at_full_rate"] == 1080
    t = estimate["minimum_ticks_to_cover_build_and_fuel_at_current_price"]
    assert (t-1)*1080 < check()["quote"]["build_and_fuel_usd"] <= t*1080
    macro["sectors"]["beamed_energy"].update(clearing_price_usd=155)
    assert "switch" in check()["stops"][0]
    macro["sectors"]["beamed_energy"]["saturation_ratio"] = 3.5
    assert not check()["stops"]
    node["collision_risk_pct"] = 100
    assert "100%" in check()["stops"][0]
    del node["collision_risk_pct"]
    assert "unknown" in check()["stops"][0]
    macro["tick"] = 5
    macro["sectors"]["orbital_compute"]["clearing_price_usd"] = float("nan")
    stops = check(1000, [KESSLER, KESSLER])["stops"]
    for term in ("1 recent", "stale", "floor", "risk unknown", "compute clearing price unknown"):
        assert any(term in reason for reason in stops)


def test_reset_cannot_reuse_past_receipt_or_match_a_wildcard(db):
    def receipt(epoch, seq, message, created):
        db.conn.execute("""INSERT INTO action_receipts(stream_epoch,seq,tick,ok,summary,created_id,data)
                           VALUES(?,?,100,1,?,?,'{}')""", (epoch, seq, message, created))

    receipt(1, 900, "built 'albion-heavy-leo-10'", "asm-1")
    receipt(1, 901, "registered blueprint 'albion_compute_3s'", "bp-old")
    receipt(1, 902, "packed 'albion-hcpu-12-2'", "kit-1")
    assert h._prior_wave(db.conn, 1, 5) is None
    assert h._prior_wave(db.conn, 10, 1) == 10
    assert h._prior_wave(db.conn, 12, 1) == 12
    db.set_meta("stream_epoch", 2)
    marker = h._max_seq(db)
    assert marker == (2, 0)
    receipt(2, 1, "registered blueprint 'albion_compute_3s'", "bp-new")
    receipt(2, 2, "registered blueprint 'albionXcomputeY3s'", "bp-other")
    assert h._latest_created(db, "albion_compute_3s", "bp-") == "bp-new"
    assert h._wait_receipt(db, after_seq=marker, summary_like="albion_compute_3s",
                           created_prefix="bp-")["created_id"] == "bp-new"
    db.set_meta("stream_epoch", 3)
    with pytest.raises(RuntimeError, match="epoch"):
        h._wait_receipt(db, after_seq=marker, summary_like="albion_compute_3s")

def test_thermal_spec_uses_the_registered_modules(catalog):
    from scripts.leo_products import evaluate, site_spec

    s = site_spec(catalog, "compute")
    assert s.mass_proxy_t == 10.95 and s.battery_cap_kwh == 940
    assert s.solar_cap_kw == 360 and s.rad_cap_kw == 210
    assert s.full_duty_draw_kw == 180 and s.base_draw_kw == 5.5
    assert s.heat_gen_duty_kw == 176 and s.heat_gen_base_kw == 17
    assert site_spec(catalog, "lite").mass_proxy_t == 7.8
    assert site_spec(catalog, "power").mass_proxy_t == 9.8
    assert site_spec(catalog, "hybrid").mass_proxy_t == 12.2
    data = evaluate(catalog, "leo_return", ["compute"], hazards=["high_heat"])
    assert data == evaluate(catalog, "leo_return", ["compute"], hazards=["high_heat"])
    result = data["variants"]["compute"]["runs"]["high_heat"]
    assert 0 < result["min_mean_duty"] < 1 and result["max_bus_k"] > 335
    with pytest.raises(ValueError):
        evaluate(catalog, "earth_jiuquan", ["compute"])


def test_live_gate_sends_nothing_on_maximum_risk(db, cfg, catalog, monkeypatch, capsys):
    import groundseg.client as client
    import groundseg.config as config
    import groundseg.daemon.world as world

    class Stub:
        def __init__(self, cfg):
            pass

        def close(self):
            pass

        def catalog(self):
            return catalog

        def market_macro(self):
            return {**MACRO, "tick": 11}

        def events(self):
            return {"events": []}

    monkeypatch.setattr(client, "SpaceRaceClient", Stub)
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    db.set_meta("stream_epoch", 2)
    catalog["tick"] = 11
    next(n for n in catalog["nodes"] if n["id"] == "sso_polar")["collision_risk_pct"] = 100
    monkeypatch.setattr(world, "build_world", lambda db: SimpleNamespace(
        stream_epoch=2, stale=False, cash=4_000_000, credit_debt=0, tick=11))
    assert h.main(["--live", "--i-understand-live", "--draw-credit", "2500000"]) == 2
    assert "100%" in capsys.readouterr().out
    assert not db.conn.execute("SELECT 1 FROM outbox").fetchone()
    assert not db.conn.execute("SELECT 1 FROM approval_requests").fetchone()
