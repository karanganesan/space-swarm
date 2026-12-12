"""White-box 0.5 s RK4 flight & CW docking Monte Carlo verification tests.

Verifies:
1. Exact physics & RUD envelope enforcement in `groundseg.twin.sim` (/docs/physics §4).
2. Deterministic + multi-seed Monte Carlo 100% pass rates across all 5 flight phases
   with full `VmProgram` op/mem enforcement and `contract.check_command()` validation.
"""
from __future__ import annotations

import pytest

from groundseg.fsw import registry
from groundseg.twin.physics import Dispersion
from groundseg.twin.sim import (
    asteroid_lander_vehicle,
    earth_capsule_vehicle,
    heavy_reentry_vehicle,
    lunar_lander_vehicle,
    mars_lander_vehicle,
    mars_reentry_vehicle,
    run_monte_carlo,
    simulate_ascent,
    simulate_booster_landing,
    simulate_docking,
    simulate_powered_descent,
    simulate_reentry,
    starter_lifter_vehicle,
)
from groundseg.twin.vehicle import StageModel, VehicleModel
from groundseg.twin.vm import VmProgram


def _load_vm(name: str) -> VmProgram:
    prog = registry.get(name)
    return VmProgram(prog.source, prog.entry)


# -----------------------------------------------------------------------------
# 1. White-box simulator RUD & physics enforcement unit checks
# -----------------------------------------------------------------------------

def test_sim_enforces_ascent_rud_and_vacuum_block():
    v = starter_lifter_vehicle()

    # Pitching sideways at high Q triggers Q*sin(aoa) > 0.30 * max_q RUD
    def bad_aoa(telem, mem):
        p = 15.0 if telem["dyn_pressure_pa"] > 6000.0 else 90.0
        return {"throttle": 1.0, "pitch_deg": p}

    res_qa = simulate_ascent(v, bad_aoa, max_t_s=180.0)
    assert not res_qa.ok and res_qa.reason in ("rud_q_alpha", "rud_max_q")

    # Early fairing jettison inside dense atmosphere triggers unfaired heating or dropped 14 kPa max-Q RUD
    def early_fairing(telem, mem):
        cmd = {"throttle": 1.0, "pitch_deg": 88.0}
        if telem["alt_m"] > 3000.0 and telem["fairing_attached"]:
            cmd["fairing_jettison"] = True
        return cmd

    res_fair = simulate_ascent(v, early_fairing, max_t_s=180.0)
    assert not res_fair.ok and res_fair.reason in ("rud_max_q", "rud_unfaired_heat")

    # Igniting vacuum-only propulsion at sea level causes rud_engine_atmospheric_block
    ntp_vehicle = VehicleModel(
        "NTP-Pad-Test",
        [StageModel("NTP-S1", "lh2_ntp", 40.0, 1, 250.0, 60.0, False, 12.0)],
    )
    res_vac = simulate_ascent(ntp_vehicle, lambda t, m: {"throttle": 1.0, "pitch_deg": 90.0}, max_t_s=10.0)
    assert not res_vac.ok and res_vac.reason == "rud_engine_atmospheric_block"

    # High-TWR rocket exceeding 13.0 g triggers rud_g_load
    high_g = VehicleModel(
        "HighG-Test",
        [StageModel("S1", "methalox", 10.0, 4, 900.0, 16.0, False, 4.0)],
    )
    res_g = simulate_ascent(high_g, lambda t, m: {"throttle": 1.0, "pitch_deg": 90.0}, max_t_s=30.0)
    assert not res_g.ok and res_g.reason == "rud_g_load"


def test_sim_enforces_booster_reentry_lander_docking_limits():
    s1 = starter_lifter_vehicle().stages[0]

    # Free-falling booster with zero throttle hits hard touchdown or max-Q
    res_bst = simulate_booster_landing(s1, lambda t, m: {"throttle": 0.0, "pitch_deg": 90.0}, max_t_s=400.0)
    assert not res_bst.ok and res_bst.reason in ("rud_hard_touchdown", "rud_max_q")

    # Microgravity touchdown without anchor_grapple below 40 m fails rud_no_anchor_grapple
    ast = asteroid_lander_vehicle()
    res_no_grap = simulate_powered_descent(
        ast,
        lambda t, m: {"throttle": 0.0, "pitch_deg": 90.0},
        body_id="nea_apophis",
        init_alt_m=20.0,
        init_vr_ms=-0.5,
        init_vh_ms=0.0,
        max_t_s=120.0,
    )
    assert not res_no_grap.ok and res_no_grap.reason == "rud_no_anchor_grapple"

    # Steep slope without divert fails rud_terrain_slope
    res_slope = simulate_powered_descent(
        lunar_lander_vehicle(),
        lambda t, m: {"throttle": 0.0, "pitch_deg": 90.0},
        body_id="moon",
        terrain_slope_deg=34.0,
        init_alt_m=3.0,
        init_vr_ms=-1.0,
        init_vh_ms=0.0,
        max_t_s=30.0,
    )
    assert not res_slope.ok and res_slope.reason == "rud_terrain_slope"

    # Zero-ablator capsule burns through during steep high-speed entry
    thin_cap = VehicleModel(
        "Thin-Shield",
        [],
        heatshield={"diameter_m": 3.5, "ablator_mass_t": 0.001, "lift_to_drag": 0.0, "has_chutes": True},
        other_dry_t=8.0,
    )
    res_abl = simulate_reentry(
        thin_cap,
        lambda t, m: {"aoa_cmd_deg": 0.0, "bank_deg": 0.0, "throttle": 0.0},
        body_id="earth",
        entry_speed_ms=9800.0,
        entry_fpa_deg=-6.5,
        max_t_s=600.0,
    )
    assert not res_abl.ok and res_abl.reason in ("rud_ablator_burnthrough", "rud_g_load")

    # Zero-thrust docking times out
    res_dock = simulate_docking(
        lambda t, m: {"thrust_x": 0.0, "thrust_y": 0.0},
        init_x_m=50.0,
        init_y_m=-100.0,
        max_t_s=30.0,
    )
    assert not res_dock.ok and res_dock.reason == "timeout"


# -----------------------------------------------------------------------------
# 2. Multi-seed Monte Carlo verification across all 5 flight phases
# -----------------------------------------------------------------------------

def test_montecarlo_ascent_and_chained_booster_earth():
    v = starter_lifter_vehicle()
    ascent_vm = _load_vm("albion-ascent")
    booster_vm = _load_vm("albion-booster")

    rep = run_monte_carlo(
        lambda d, w: simulate_ascent(
            v,
            ascent_vm,
            body_id="earth",
            elevation_m=1000.0,
            lat_deg=40.96,
            azimuth_deg=124.73,
            target_alt_m=400_000.0,
            live_wind_shear_ms=w,
            disp=d,
            booster_program=booster_vm,
        ),
        n_seeds=6,
        wind_range=(0.0, 48.0),
    )
    assert rep.pass_rate == 1.0, [
        (f.seed, f.reason, f.diagnostic, f.booster_result.reason if f.booster_result else None,
         f.booster_result.diagnostic if f.booster_result else "")
        for f in rep.failures
    ]
    assert rep.worst_peak_g <= 14.5
    assert rep.worst_touchdown_speed_ms is not None and rep.worst_touchdown_speed_ms <= 3.5
    assert rep.max_ops_step <= 4000
    for r in rep.results:
        assert r.ok and r.reason == "seco_orbit"
        assert r.periapsis_m is not None and r.periapsis_m >= 145_000.0
        assert r.eccentricity is not None and r.eccentricity < 0.22
        assert r.booster_result is not None and r.booster_result.ok
        assert r.booster_result.reason in ("touchdown_asds", "touchdown_rtls")


def test_montecarlo_ascent_moon():
    v = lunar_lander_vehicle()
    ascent_vm = _load_vm("albion-ascent")
    rep = run_monte_carlo(
        lambda d: simulate_ascent(
            v,
            ascent_vm,
            body_id="moon",
            elevation_m=0.0,
            target_alt_m=100_000.0,
            live_wind_shear_ms=0.0,
            disp=d,
        ),
        n_seeds=4,
    )
    assert rep.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep.failures]


def test_montecarlo_booster_landing_standalone():
    s1 = starter_lifter_vehicle().stages[0]
    booster_vm = _load_vm("albion-booster")
    rep = run_monte_carlo(
        lambda d: simulate_booster_landing(s1, booster_vm, disp=d),
        n_seeds=6,
    )
    assert rep.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep.failures]
    assert rep.worst_peak_q_pa <= 72_000.0
    assert rep.worst_peak_g <= 14.5
    assert rep.worst_touchdown_speed_ms is not None and rep.worst_touchdown_speed_ms <= 3.5
    assert rep.max_ops_step <= 4000


def test_montecarlo_powered_descent_moon_mars_and_asteroid():
    lander_vm = _load_vm("albion-lander")

    rep_moon = run_monte_carlo(
        lambda d: simulate_powered_descent(
            lunar_lander_vehicle(),
            lander_vm,
            body_id="moon",
            terrain_slope_deg=30.0,
            boulder_hazard=0.35,
            disp=d,
        ),
        n_seeds=5,
    )
    assert rep_moon.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep_moon.failures]
    assert rep_moon.worst_touchdown_speed_ms is not None and rep_moon.worst_touchdown_speed_ms <= 7.5
    assert all(r.effective_slope_deg is not None and r.effective_slope_deg <= 28.0 for r in rep_moon.results)

    rep_mars = run_monte_carlo(
        lambda d: simulate_powered_descent(
            mars_lander_vehicle(),
            lander_vm,
            body_id="mars",
            terrain_slope_deg=30.0,
            boulder_hazard=0.35,
            disp=d,
        ),
        n_seeds=5,
    )
    assert rep_mars.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep_mars.failures]
    assert rep_mars.worst_touchdown_speed_ms is not None and rep_mars.worst_touchdown_speed_ms <= 7.5

    rep_ast = run_monte_carlo(
        lambda d: simulate_powered_descent(
            asteroid_lander_vehicle(),
            lander_vm,
            body_id="nea_apophis",
            terrain_slope_deg=15.0,
            boulder_hazard=0.1,
            disp=d,
        ),
        n_seeds=5,
    )
    assert rep_ast.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep_ast.failures]
    assert all(r.anchor_grappled for r in rep_ast.results)
    assert rep_ast.worst_touchdown_speed_ms is not None and rep_ast.worst_touchdown_speed_ms <= 1.2


def test_montecarlo_reentry_earth_and_mars():
    cap_vm = _load_vm("albion-capsule")

    # Earth light capsule (<= 14 t, parachute landing)
    rep_light = run_monte_carlo(
        lambda d: simulate_reentry(earth_capsule_vehicle(), cap_vm, body_id="earth", disp=d),
        n_seeds=5,
    )
    assert rep_light.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep_light.failures]
    assert rep_light.worst_peak_g <= 14.5
    assert rep_light.worst_touchdown_speed_ms is not None and rep_light.worst_touchdown_speed_ms <= 8.0

    # Earth heavy propulsive reentry (> 14 t, requires retro burn)
    rep_heavy = run_monte_carlo(
        lambda d: simulate_reentry(heavy_reentry_vehicle(), cap_vm, body_id="earth", disp=d),
        n_seeds=5,
    )
    assert rep_heavy.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep_heavy.failures]
    assert rep_heavy.worst_peak_g <= 14.5
    assert rep_heavy.worst_touchdown_speed_ms is not None and rep_heavy.worst_touchdown_speed_ms <= 8.0

    # Mars propulsive EDL (0.0 t chute capacity on Mars CO2)
    rep_mars = run_monte_carlo(
        lambda d: simulate_reentry(mars_reentry_vehicle(), cap_vm, body_id="mars", disp=d),
        n_seeds=5,
    )
    assert rep_mars.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep_mars.failures]
    assert rep_mars.worst_peak_g <= 14.5
    assert rep_mars.worst_touchdown_speed_ms is not None and rep_mars.worst_touchdown_speed_ms <= 8.0


def test_montecarlo_orbital_docking_all_quadrants():
    dock_vm = _load_vm("albion-docking")
    quadrants = [
        dict(init_x_m=120.0, init_y_m=-250.0, init_vx_ms=0.2, init_vy_ms=0.1),
        dict(init_x_m=40.0, init_y_m=120.0, init_vx_ms=-0.1, init_vy_ms=0.1),
        dict(init_x_m=-50.0, init_y_m=150.0, init_vx_ms=0.2, init_vy_ms=-0.2),
        dict(init_x_m=0.0, init_y_m=100.0, init_vx_ms=0.0, init_vy_ms=-0.2),
        dict(init_x_m=-180.0, init_y_m=-40.0, init_vx_ms=0.3, init_vy_ms=0.2),
        dict(init_x_m=1.8, init_y_m=-2.5, init_vx_ms=0.35, init_vy_ms=0.25),
        dict(init_x_m=1.0, init_y_m=-35.0, init_vx_ms=0.9, init_vy_ms=0.1),
        dict(init_x_m=80.0, init_y_m=120.0, init_vx_ms=-0.2, init_vy_ms=0.1, mean_motion_rad_s=0.0009),
    ]
    rep = run_monte_carlo(
        lambda d, w, s: simulate_docking(dock_vm, disp=d, **quadrants[(s - 1000) % len(quadrants)]),
        n_seeds=16,
    )
    assert rep.pass_rate == 1.0, [(f.seed, f.reason, f.diagnostic) for f in rep.failures]
    for r in rep.results:
        assert r.ok and r.reason == "captured"
        assert r.t_s <= 900.0
        assert r.range_m is not None and r.range_m <= 2.2
        assert r.v_surface_ms <= 0.45
        assert r.cone_angle_deg is not None and r.cone_angle_deg <= 18.0
    assert rep.max_ops_step <= 4000
