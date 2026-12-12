import json
import math

import pytest
from groundseg.fsw import registry
from groundseg.twin.physics import Dispersion
from groundseg.twin.vm import VmCompileError

from simtwin.experiments import WEATHER, compare, crosscheck, sweep
from simtwin.flight import fly, violation
from simtwin.model import (
    BLUEPRINT,
    DT,
    FLOOR,
    MU,
    REF,
    ROOT,
    Case,
    Orbit,
    R,
    Stack,
    State,
    elements,
)
from simtwin.viewer import render

CHECKS = json.loads((REF / "checks.json").read_text())
ASCENT = (ROOT / "scripts/parking.py").read_text()
DIRECT = CHECKS["leo_return"]["direct_az_deg"][0]
VERTICAL = "def step(telem, mem):\n    return {'throttle':1.0,'pitch_deg':90.0}\n"


def test_first_step():
    r = fly(VERTICAL, Case(duration=0.5))
    a, b = r["trajectory"]
    assert a["v_air_ms"] == a["dyn_pressure_pa"] == a["downrange_m"] == 0
    assert a["speed_ms"] == a["rot_vel_ms"] == a["orbital_speed_ms"]
    assert b["escape_vel_ms"] == a["escape_vel_ms"]
    assert b["t"] == 0.5 and b["downrange_m"] < 0
    for field, expected in CHECKS["conditional_first_step"].items():
        if field in ("case", "model", "t_s"):
            continue
        assert abs(b[field] - expected) <= (2e-9 if field == "alt_m" else 1e-12)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"az": math.nextafter(40, 0)},
        {"az": math.nextafter(175, 180)},
        {"fuel": 1.01},
        {"wind": float("nan")},
        {"payload": -1},
        {"target": float("inf")},
        {"seed": 2**64},
        {"seed": -1},
        {"duration": 0.75},
    ],
)
def test_invalid_cases(kwargs):
    with pytest.raises(ValueError):
        Case(**kwargs)


def test_command_and_vm_guards():
    for throttle in ("0.31999999999999995", "-1", "1.000001", "True"):
        assert fly(VERTICAL.replace("1.0", throttle))["summary"]["status"] == "command_error"
    for src in ("return {}", "return {'throttle':1,'pitch_deg':0,'active_engines':10}"):
        assert fly("def step(telem,mem):\n    " + src)["summary"]["status"] == "command_error"
    assert fly("def step(telem,mem):\n    return 1/0")["summary"]["status"] == "vm_error"
    with pytest.raises(VmCompileError):
        fly("import os\n" + VERTICAL)


def test_dry_tanks_partial_step_and_payload_cap():
    zero = fly(VERTICAL, Case(fuel=0))
    assert zero["summary"]["status"] == "impact"
    assert zero["trajectory"][0]["thrust_kn"] == 0
    run = fly(VERTICAL, Case(fuel=0.001, duration=DT))
    row = run["trajectory"][0]
    assert 0 < row["powered_s"] < DT
    assert run["summary"]["burned_t"] == pytest.approx(0.41)
    assert run["summary"]["stage_fuel_t"] == 0
    assert Stack(Case(payload=10000), Dispersion()).mass == Stack(Case(payload=5000), Dispersion()).mass


def test_release_mass_and_aero():
    v = Stack(Case(payload=13.5), Dispersion())
    before = v.mass
    v.release({"fairing_jettison": True, "stage_sep": True})
    assert before - v.mass == pytest.approx(
        BLUEPRINT["fairing"]["mass_t"] + 410 + v.vehicle.stages[0].dry_t
    )
    assert v.mass == pytest.approx(CHECKS["vehicle"]["full_upper_without_fairing_t"] + 13.5)
    assert v.release({"fairing_jettison": True}) == []
    with pytest.raises(ValueError):
        v.release({"stage_sep": True})
    x, d = v.sample(0)
    assert x["max_q_limit_pa"] == 14000 and x["engine_count"] == 2
    assert d["cda_m2"] > 0 and x["fairing_attached"] is False
    assert not {"apoapsis_m", "periapsis_m", "eccentricity", "twr_local"}.intersection(x)


def test_atmosphere_discontinuities():
    v = Stack(Case(), Dispersion())
    assert v.air.props(10999.999999)[0] > v.air.props(11000)[0]
    assert v.air.props(108999.999999)[0] > v.air.props(109000)[0] == 0
    assert v.air.props(-1) == v.air.props(0)
    v.pitch = 0
    v.s = State(R, 0, 40, v.rot)
    assert v.sample(0)[0]["aoa_deg"] == 0
    v.s = v.s._replace(vr=math.nextafter(40, math.inf))
    assert v.sample(0)[0]["aoa_deg"] == 90
    assert max(WEATHER, key=WEATHER.get) == 817


def test_thresholds_are_strict():
    x = {
        "alt_m": 0,
        "g_load": 13,
        "heat_flux_wm2": 280000,
        "fairing_attached": False,
        "max_q_limit_pa": 14000,
        "dyn_pressure_pa": 14000,
    }
    d = {"lateral_q_pa": 4200}
    assert not violation(x, d)
    for key, status in [("dyn_pressure_pa", "max_q"), ("g_load", "load"), ("heat_flux_wm2", "heating")]:
        assert violation({**x, key: math.nextafter(x[key], math.inf)}, d) == status
    d["lateral_q_pa"] = math.nextafter(4200, math.inf)
    assert violation(x, d) == "lateral_q"
    assert not violation(dict(x, dyn_pressure_pa=5000), d)
    assert violation(dict(x, dyn_pressure_pa=math.nextafter(5000, math.inf)), d) == "lateral_q"


def test_orbit_gates():
    bound = Orbit(-1, 0.1, FLOOR, math.nextafter(880000, 0), 0.1)
    assert bound.accepts(220000, 0)
    assert not bound.accepts(220000, 0.32)
    assert not bound._replace(periapsis_m=math.nextafter(FLOOR, 0)).accepts(220000, 0)
    assert not bound._replace(apoapsis_m=880000).accepts(220000, 0)
    assert not bound._replace(eccentricity=0.22).accepts(220000, 0)
    assert not bound._replace(energy_j_kg=0).accepts(220000, 0)
    assert elements(State(R, 0, 0, 12000)).apoapsis_m is None
    assert elements(State(R, 0, 0, 0)).periapsis_m == -R
    r = R + 220000
    circular = elements(State(r, 0, 0, math.sqrt(MU / r)))
    assert circular.e_vector_norm < 1e-15 and circular.accepts(220000, 0)


@pytest.mark.parametrize("target", [220000, 400000])
@pytest.mark.parametrize("az", [40, DIRECT, 90, 175])
def test_orbit_and_mass_ledger(az, target):
    run = fly(ASCENT, Case(az=az, payload=13.5, wind=WEATHER[817], seed=5, target=target))
    s = run["summary"]
    assert s["success"], s
    assert abs(s["periapsis_m"] - target) < 2000
    assert s["peaks"]["mass_error_t"] < 1e-9
    assert s["stage_fuel_t"] > 0
    assert [e["event"] for e in run["events"]] == ["separation", "fairing", "seco"]
    assert run["trajectory"][-1]["command"]["throttle"] == 0
    for i, row in enumerate(run["trajectory"]):
        assert row["t"] == i * DT
        assert row["stage_fuel_t"] >= 0
    assert json.loads(json.dumps(run, allow_nan=False)) == run


def test_reproducible_parallel_sweep():
    case = Case(duration=2)
    assert sweep(ASCENT, case, 3, 1) == sweep(ASCENT, case, 3, 2)


def test_crosscheck_programs():
    for program in [ASCENT, registry.get("albion-ascent").source]:
        result = crosscheck(program, Case(az=DIRECT, payload=13.5, wind=WEATHER[817]))
        assert result["frozen"]["outcome"] == result["groundseg"]["outcome"] == "success"


def test_compare_matches_exact_times_and_handles_missing_fields():
    run = fly(VERTICAL, Case(duration=1))
    b = {"data": {"flight_time_s": 1, "telemetry": [{"t": 0, "alt_m": 3}, {"t": 0.25, "alt_m": 999}]}}
    report = compare(run, b)
    assert report["aligned"] == 1
    assert report["trajectory"]["alt_m"]["worst_signed"] == -3
    assert "peak_q_pa" in report["unavailable"]
    assert compare(run, run)["input_differences"] == []
    with pytest.raises(ValueError):
        compare(run, {})
    assert "__RUN__" not in render(run)
