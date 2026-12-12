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
