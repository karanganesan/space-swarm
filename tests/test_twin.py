"""Local flight simulator (twin) and $0 rehearsal tests."""
import json
import random
from dataclasses import replace

import pytest

from groundseg.fsw import registry
from groundseg.rehearsal import rehearse_first_orbit
from groundseg.twin.flight import FlightTwin
from groundseg.twin.physics import Dispersion, isp_vac, nozzle_eta, stage_dry_floor
from groundseg.twin.tune import fly, home_config, monte_carlo, program_sources, starter_vehicle, with_constants
from groundseg.twin.vehicle import StageModel, VehicleModel
from groundseg.twin.vm import VmProgram


def test_physics_matches_server_blueprint_numbers():
    # server blueprint: booster_isp_s 356.5578, high_thrust_isp_s 463.7907
    assert isp_vac("methalox", 16.0) == pytest.approx(356.5578, abs=1e-3)
    assert isp_vac("hydrolox", 78.0) == pytest.approx(463.7907, abs=1e-3)
    assert nozzle_eta(0.0, 16.0) == 1.0 and nozzle_eta(101325.0, 16.0) == pytest.approx(1 - (0.045 + 0.1152))
    # documented dry-mass floor formula is well-formed and positive
    assert stage_dry_floor(410.0, "methalox", 9, 890.0, 16.0, True) > 20.0


def test_starter_lifter_reaches_orbit_with_explicit_seco_and_recovers_booster():
    asc, boo = program_sources()
    r = fly(starter_vehicle(), home_config(live_wind_shear_ms=19.4), asc, boo)
    assert r.ok, r.reason
    assert r.periapsis_m >= 145_000 and r.eccentricity < 0.22
    assert any("SECO" in e for e in r.events) and any("separation" in e for e in r.events)
    assert r.peak_q_pa < 54_000 and r.peak_g < 13.0
    assert r.booster is not None and r.booster.ok and r.booster.touchdown_ms <= 3.5


def test_fairing_only_release_removes_dry_mass_exactly_once():
    vehicle = starter_vehicle()
    masses = []

    def coast(telem, mem):
        masses.append(telem["mass_t"])
        return {"pitch_deg": 90.0, "throttle": 0.0, "fairing_jettison": True}

    cfg = replace(home_config(), t_max_s=1.5)
    FlightTwin(vehicle, cfg).run_ascent(coast)
    assert len(masses) == 3
    assert masses[0] - masses[1] == pytest.approx(vehicle.fairing["mass_t"], abs=1e-12)
    assert masses[2] == masses[1]


def test_no_explicit_seco_means_no_orbit():
    src = "def step(telem, mem):\n    return {'throttle': 1.0, 'pitch_deg': 60.0 if telem['alt_m'] > 1000 else 90.0}\n"
    twin = FlightTwin(starter_vehicle(), replace(home_config(), t_max_s=900.0))
    r = twin.run_ascent(VmProgram(src))
    assert not r.ok


def test_too_aggressive_pitch_over_breaks_up_at_max_q():
    src = ("def step(telem, mem):\n"
           "    p = 90.0\n"
           "    if telem['t'] > 20.0:\n"
           "        p = 50.0\n"
           "    if telem['t'] > 60.0:\n"
           "        p = 20.0\n"
           "    return {'throttle': 1.0, 'pitch_deg': p}\n")
    r = FlightTwin(starter_vehicle(), home_config()).run_ascent(VmProgram(src))
    assert r.outcome == "rud" and ("max_q" in r.reason or "aero load" in r.reason)


def test_vacuum_engine_lit_in_atmosphere_is_rud():
    veh = VehicleModel("ntp", [StageModel("N", "lh2_ntp", 50.0, 1, 300.0, 60.0, False, 10.0)])
    r = FlightTwin(veh, home_config()).run_ascent(VmProgram("def step(telem, mem):\n    return {'throttle': 1.0, 'pitch_deg': 90.0}\n"))
    assert r.outcome == "rud" and "atmospheric_block" in r.reason


def test_monte_carlo_dispersions_all_succeed():
    asc, boo = program_sources()
    mc = monte_carlo(starter_vehicle(), home_config(), asc, boo, n=8, seed=21, wind_range=(0.0, 50.0))
    assert mc["orbit_rate"] == 1.0 and mc["booster_landed"] == mc["booster_attempts"] == 8


@pytest.mark.parametrize("fuel_fraction", [1.0, 0.5, 0.1])
def test_booster_lands_from_hitl_standalone_state_at_any_fuel_load(fuel_fraction):
    _, boo = program_sources()
    veh = starter_vehicle()
    rng = random.Random(4)
    cfg = replace(home_config(), dispersion=Dispersion(rng.uniform(.985, 1.015), rng.uniform(.99, 1.01), rng.uniform(-1, 1)))
    tw = FlightTwin(veh, cfg)
    r = tw.run_booster(VmProgram(boo), tw.standalone_booster_state(), veh.stages[0], veh.stages[0].prop_t * fuel_fraction)
    assert r.ok, r.reason
    assert r.peak_q_pa <= 72_000 and r.peak_g <= 14.5


def test_with_constants_rewrites_tuning_values():
    asc, _ = program_sources()
    out = with_constants(asc, KICK_DEG=3.0)
    assert "KICK_DEG = 3.0" in out and out != asc
    with pytest.raises(KeyError):
        with_constants(asc, NOT_A_CONSTANT=1.0)


def test_qualification_is_sha_locked(tmp_path):
    manifest = json.loads(registry.MANIFEST.read_text())
    for record in manifest["programs"]:
        if record["name"] in ("albion-ascent", "albion-booster"):
            p = registry.get(record["name"])
            assert p.qualified == (record["qualified"] and p.sha256 == record["qualified_sha256"])
            changed = tmp_path / p.path.name
            changed.write_text(p.source + "\n# local edit\n")
            record["file"] = str(changed)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    assert registry.get("albion-ascent").qualified
    for name in ("albion-ascent", "albion-booster"):
        assert not registry.get(name, path).qualified


def test_full_rehearsal_reaches_orbit_at_zero_cost(db, snapshot, catalog):
    # This test runs the candidate through an in-memory SimServer before qualification.
    r = rehearse_first_orbit(db, snapshot, catalog, allow_unqualified=True)
    assert r["final_step"] == "done" and r["halted"] is None
    assert r["flight"]["outcome"] == "success" and r["flight"]["booster_recovered"] is True
    assert 90_000 < r["sim_cash_spent_usd"] < 110_000


def test_rehearsal_holds_for_weather(db, snapshot, catalog):
    script = ["clear"] * 12 + ["scrub"] * 6 + ["clear"]
    r = rehearse_first_orbit(db, snapshot, catalog, weather_script=script, max_ticks=60)
    assert r["final_step"] == "done"
    waits = [m for _, m in r["daemon_timeline"] if "weather scrub" in m]
    assert waits, "daemon should have waited out the scrub"
    launch_tick = next(t for t, m in r["server_log"] if "Launched" in m)
    assert launch_tick >= 18
