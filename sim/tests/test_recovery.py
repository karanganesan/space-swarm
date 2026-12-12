"""Offline regression points. No calls to the game or qualification changes."""
import math

import pytest
from groundseg.fsw import registry
from groundseg.twin.physics import Dispersion

from simtwin.flight import fly
from simtwin.model import Case, R, Stack, State
from simtwin.recovery import Start, infer_dispersion, recover, separation, zone

CASE = Case(az=124.734, wind=6.22, payload=13.05, target=220000)
STAGE = Stack(CASE, Dispersion()).stage
BOOSTER = registry.get("albion-booster").source
COAST = "def step(telem, mem):\n    return {'pitch_deg':90.0, 'throttle':0.0}\n"


def test_loaded_ascent_and_independent_recovery_calibration():
    # Ticks 3389/3390, ascent multipliers inferred from T+0 and T+15 s.
    run = fly(registry.get("albion-ascent").source, CASE,
              disp=Dispersion(1.0147713471242847, 1.0076075389512105, -0.727054455650985))
    flight = run["summary"]
    assert flight["success"] and flight["flight_time_s"] == 560.0
    assert flight["apoapsis_m"] == pytest.approx(232404.729511653, abs=0.001)
    assert flight["periapsis_m"] == pytest.approx(219826.589857091, abs=0.001)
    sep = separation(run, STAGE)
    assert sep.t == 0 and sep.state.r - R == pytest.approx(55465.411710831, abs=0.001)
    assert sep.fuel_t + STAGE.dry_t == pytest.approx(80.39400205, abs=1e-7)
    first = dict(mass_t=77.7457350459884, throttle=1/3, g_load=3.4992723992978996,
                 dyn_pressure_pa=779.212730302557, mach=6.419129879921653, alt_m=59277.48903422151)
    fitted = infer_dispersion([first], CASE)
    assert fitted.atm == pytest.approx(1.004516444317857, abs=1e-12)
    assert fitted.thrust == pytest.approx(0.9909073578786471, abs=1e-12)
    with pytest.raises(ValueError):
        infer_dispersion([{**first, "throttle": 0.0}], CASE)
    with pytest.raises(ValueError):
        infer_dispersion([{**first, "g_load": 50}], CASE)


@pytest.mark.parametrize("time,alt,distance,vr,vt,mass", [
    (296.0, 388.929385798052, 458578.276718907, -128.320568994830, 308.837757511861, 47.6632029716501),
    (306.0, 12.277060136199, 458633.628646512, -5.090189234848, 288.937998018706, 44.3783475278959),
])
def test_failed_landing_checkpoints_and_end_step(time, alt, distance, vr, vt, mass):
    d = Dispersion(1.004516444317857, 0.9909073578786471, 0.0)
    initial = Start(time, State(R + alt, distance / R, vr, vt), mass - STAGE.dry_t)
    result = recover(BOOSTER, CASE, initial, d, memory={"mode": "land"})
    assert result["t_s"] == 311 and result["status"] == "ASDS"
    assert result["touchdown_ms"] == pytest.approx(1.19314579, abs=1e-6)
    last = result["trajectory"][-1]
    assert last["alt_m"] == pytest.approx(0.123, abs=0.0001)
    assert last["command"]["active_engines"] == 1 and last["command"]["throttle"] >= 0.32
    # The observed last command was zero throttle. End-of-step sampling reproduces the loss.
    coast = recover(COAST, CASE, Start.from_row(last, STAGE), d)
    assert coast["status"] == "hard_landing"
    assert coast["touchdown_ms"] == pytest.approx(6.35218886989, abs=1e-6)
    assert coast["fuel_t"] == pytest.approx(12.04849328, abs=1e-6)


def test_first_flight_recovery_from_separation():
    case = Case(az=124.734, wind=6.22, target=220000)
    run = fly(registry.get("albion-ascent").source, case,
              disp=Dispersion(0.9957057066507056, 1.00601745550509, -0.1469573167781102))
    result = recover(BOOSTER, case, separation(run, STAGE),
                     Dispersion(1.0052112763451817, 1.0049905420045273, 0))
    assert result["status"] == "ASDS" and result["t_s"] == 327
    assert result["touchdown_ms"] == pytest.approx(1.3622850723, abs=1e-6)
    assert result["downrange_m"] == pytest.approx(535889.9741927751, abs=0.001)


def test_physical_bounds_and_partial_step():
    assert [zone(d) for d in (-1500, 1500, 19999, 20000, 680000, 680001)] == [
        "RTLS", "RTLS", "missed_zone", "ASDS", "ASDS", "missed_zone"]
    s = State(R + 10, 0, -1, CASE.rotation)
    for fuel in (0.1, math.nan, 411):
        with pytest.raises(ValueError):
            recover(COAST, CASE, Start(0, s, fuel))
    burning = COAST.replace("'throttle':0.0", "'throttle':1.0, 'active_engines':1")
    run = recover(burning, CASE, Start(1, s, 0.01), duration=0.5)
    assert run["fuel_t"] == 0 and run["status"] == "timeout"
    bad = recover(COAST.replace("'throttle':0.0", "'throttle':0.15"), CASE, Start(0, s, 1))
    assert bad["status"] == "command_error" and not bad["recovered"]
