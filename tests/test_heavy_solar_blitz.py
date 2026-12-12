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
