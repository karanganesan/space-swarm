"""Decision-level scenario tests for every onboard program (no flight simulator involved).

Each test feeds a hand-built telemetry snapshot through the VM sandbox and checks the decision
against the physics/command contract. These prove the logic branches; they do not prove a full
flight succeeds - that needs the local twin or the HITL stand.
"""
import math

import pytest

from groundseg.fsw import registry
from groundseg.fsw.contract import check_command
from groundseg.twin.vm import VmProgram

MU_E, R_E = 3.986004418e14, 6371000.0
MU_M, R_M = 4.9048695e12, 1737400.0


def prog(name):
    p = registry.get(name)
    return VmProgram(p.source, p.entry), p.phase or "site"


def run(name, telem, mem=None, engines=9):
    vm, phase = prog(name)
    mem = {} if mem is None else mem
    cmd = vm(telem, mem)
    assert check_command(phase, cmd, engines) == [], cmd
    return cmd, mem


# ----------------------------------------------------------------------------- ascent
def ascent(**kw):
    t = {"t": 0.0, "alt_m": 0.0, "r_m": R_E, "body_radius_m": R_E, "body_mu_m3_s2": MU_E, "v_radial_ms": 0.0,
         "v_tangential_ms": 288.6, "v_rel_tangential_ms": 0.0, "v_air_ms": 0.0, "dyn_pressure_pa": 0.0,
         "max_q_limit_pa": 54000.0, "mass_t": 567.4, "stage_idx": 0, "stage_fuel_t": 410.0, "max_thrust_kn": 6865.0,
         "isp_eff_s": 305.0, "target_alt_m": 400000.0, "fairing_attached": True}
    t.update(kw)
    return t


def test_ascent_lifts_off_vertically_at_full_throttle():
    cmd, mem = run("albion-ascent", ascent())
    assert cmd["throttle"] == 1.0 and cmd["pitch_deg"] == 90.0 and mem["mode"] == "rise"


def test_ascent_kicks_then_lofted_gravity_turn():
    cmd, mem = run("albion-ascent", ascent(t=12.0, alt_m=400.0, v_air_ms=70.0, v_radial_ms=70.0))
    assert mem["mode"] == "kick"
    cmd, mem = run("albion-ascent", ascent(t=21.0, alt_m=1500.0, v_air_ms=150.0, v_radial_ms=148.0,
                                           v_rel_tangential_ms=14.0), mem)
    assert mem["mode"] == "gravity"
    # low and thin q: the altitude floor 90*(1-sqrt(h/80 km)) keeps the nose above the flight path
    cmd, mem = run("albion-ascent", ascent(t=60.0, alt_m=9000.0, v_air_ms=400.0, v_radial_ms=300.0,
                                           v_rel_tangential_ms=264.0), mem)
    floor = 90.0 * (1 - math.sqrt(9000.0 / 80000.0))
    assert cmd["pitch_deg"] == pytest.approx(floor, abs=0.01)
    # high q: angle of attack is capped so q*sin(aoa) <= 0.18 * max_q_limit
    q = 40000.0
    cmd, mem = run("albion-ascent", ascent(t=61.0, alt_m=9000.0, v_air_ms=400.0, v_radial_ms=300.0,
                                           v_rel_tangential_ms=264.0, dyn_pressure_pa=q), mem)
    fpa = math.degrees(math.atan2(300.0, 264.0))
    aoa = abs(cmd["pitch_deg"] - fpa)
    assert q * math.sin(math.radians(aoa)) <= 0.18 * 54000.0 + 1.0


def test_ascent_kick_timeout_prevents_stall_in_kick_mode():
    mem = {"mode": "kick", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    run("albion-ascent", ascent(t=31.0, v_air_ms=200.0, v_radial_ms=200.0, v_rel_tangential_ms=1.0), mem)
    assert mem["mode"] == "gravity"


def test_ascent_throttles_down_near_max_q():
    mem = {"mode": "gravity", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    cmd, _ = run("albion-ascent", ascent(t=70.0, alt_m=12000.0, v_air_ms=500.0, v_radial_ms=350.0,
                                         v_rel_tangential_ms=350.0, dyn_pressure_pa=48000.0), mem)
    assert 0.45 <= cmd["throttle"] < 1.0


def test_ascent_jettisons_fairing_above_atmosphere_only():
    mem = {"mode": "closed", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    low, _ = run("albion-ascent", ascent(alt_m=90000.0, stage_idx=1, stage_fuel_t=100.0), dict(mem))
    high, _ = run("albion-ascent", ascent(alt_m=120000.0, stage_idx=1, stage_fuel_t=100.0), dict(mem))
    assert "fairing_jettison" not in low and high["fairing_jettison"] is True


def test_ascent_closed_loop_pitches_down_when_apoapsis_runs_away():
    mem = {"mode": "closed", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    r = R_E + 300000.0
    cmd, mem = run("albion-ascent", ascent(alt_m=300000.0, r_m=r, v_radial_ms=900.0, v_tangential_ms=7400.0,
                                           stage_idx=1, stage_fuel_t=60.0, mass_t=80.0, max_thrust_kn=1160.0,
                                           isp_eff_s=463.0, fairing_attached=False), mem)
    # 18 s from circular speed while 100 km low: re-target the natural apex and pitch down
    assert cmd["pitch_deg"] < 0.0 and 175000.0 <= mem["h_goal"] < 400000.0
    # genuinely runaway apoapsis (> 2.5 x target) also forces a non-positive pitch
    mem = {"mode": "closed", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 200000.0}
    cmd, _ = run("albion-ascent", ascent(alt_m=180000.0, r_m=R_E + 180000.0, v_radial_ms=1500.0,
                                         v_tangential_ms=7000.0, stage_idx=1, stage_fuel_t=60.0, mass_t=80.0,
                                         max_thrust_kn=1160.0, isp_eff_s=463.0, fairing_attached=False), mem)
    assert cmd["pitch_deg"] <= 0.0


def test_ascent_never_burns_an_empty_upper_stage():
    mem = {"mode": "closed", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    cmd, _ = run("albion-ascent", ascent(alt_m=200000.0, r_m=R_E + 2e5, v_tangential_ms=7000.0, stage_idx=1,
                                         stage_fuel_t=0.01), mem)
    assert cmd["throttle"] == 0.0


# ----------------------------------------------------------------------------- booster landing
def booster(**kw):
    t = {"alt_m": 70000.0, "v_radial_ms": 300.0, "v_rel_tangential_ms": 1500.0, "v_surface_ms": 1530.0,
         "local_g_ms2": 9.6, "mass_t": 80.0, "single_engine_thrust_kn": 750.0, "engine_count": 9,
         "stage_fuel_t": 49.0}
    t.update(kw)
    return t


def test_booster_coasts_retrograde_then_entry_burns():
    cmd, mem = run("albion-booster", booster())
    assert cmd["throttle"] == 0.0 and abs(cmd["pitch_deg"]) > 90.0  # retrograde half-plane
    cmd, mem = run("albion-booster", booster(alt_m=55000.0, v_radial_ms=-900.0, v_surface_ms=1700.0), mem)
    assert mem["mode"] == "entry" and cmd["throttle"] == 1.0 and cmd["active_engines"] == 3


def test_booster_landing_curve_ignition_engine_handover_and_touchdown():
    mem = {"mode": "descend"}
    # 1.5 km at 250 m/s: slower than the braking curve allows (~270 m/s) -> keep falling
    cmd, mem = run("albion-booster", booster(alt_m=1500.0, v_radial_ms=-250.0, v_rel_tangential_ms=5.0,
                                             v_surface_ms=250.0, mass_t=40.0, dyn_pressure_pa=30000.0), mem)
    assert mem["mode"] == "descend" and cmd["throttle"] == 0.0
    # 750 m at 250 m/s: past the curve -> light three engines at full
    cmd, mem = run("albion-booster", booster(alt_m=750.0, v_radial_ms=-250.0, v_rel_tangential_ms=5.0,
                                             v_surface_ms=250.0, mass_t=40.0), mem)
    assert mem["mode"] == "land" and cmd["throttle"] == 1.0 and cmd["active_engines"] == 3
    # 400 m at 150 m/s: above the 250 m hand-over -> still three engines
    cmd, mem = run("albion-booster", booster(alt_m=400.0, v_radial_ms=-150.0, v_rel_tangential_ms=2.0,
                                             v_surface_ms=150.0, mass_t=38.0), mem)
    assert cmd["active_engines"] == 3
    # 20 m at 7 m/s (on the terminal curve 0.3*alt + 1.2): one engine, upright, thrusting
    cmd, mem = run("albion-booster", booster(alt_m=20.0, v_radial_ms=-7.0, v_rel_tangential_ms=0.5,
                                             v_surface_ms=7.02, mass_t=36.0), mem)
    assert cmd["active_engines"] == 1 and 80.0 <= cmd["pitch_deg"] <= 100.0 and cmd["throttle"] > 0.0
    # slower than the curve -> it lets itself fall (no wasted propellant)
    cmd, mem = run("albion-booster", booster(alt_m=20.0, v_radial_ms=-2.0, v_rel_tangential_ms=0.5,
                                             v_surface_ms=2.06, mass_t=36.0), mem)
    assert cmd["throttle"] == 0.0
    # engine stays lit until contact; cut only once settled on the deck
    cmd, _ = run("albion-booster", booster(alt_m=0.4, v_radial_ms=-1.2, v_surface_ms=1.2, mass_t=36.0), mem)
    assert cmd["throttle"] > 0.0
    cmd, _ = run("albion-booster", booster(alt_m=0.1, v_radial_ms=-0.1, v_surface_ms=0.1, mass_t=36.0), mem)
    assert cmd["throttle"] == 0.0


def test_booster_heavy_entry_uses_more_engines_but_respects_g_cap():
    # fully fuelled 440 t booster: entry burn sized for ~25 m/s^2 -> more than three engines
    cmd, mem = run("albion-booster", booster(alt_m=55000.0, v_radial_ms=-400.0, v_surface_ms=1600.0, mass_t=440.0,
                                             stage_fuel_t=400.0), {"mode": "coast"})
    assert mem["mode"] == "entry" and cmd["active_engines"] > 3
    # light booster with q near the limit: guard fires, engines capped so thrust stays <= 7 g
    cmd, mem = run("albion-booster", booster(alt_m=15000.0, v_radial_ms=-500.0, v_surface_ms=520.0, mass_t=40.0,
                                             stage_fuel_t=8.0, dyn_pressure_pa=60000.0), {"mode": "descend"})
    assert cmd["throttle"] == 1.0 and mem["qguard"] == 1
    assert cmd["active_engines"] * 750.0 / 40.0 <= 7.0 * 9.80665 + 1e-6


# ----------------------------------------------------------------------------- powered descent
def lander(**kw):
    t = {"alt_m": 15000.0, "r_m": R_M + 15000.0, "body_radius_m": R_M, "local_g_ms2": 1.6, "body_g_ms2": 1.625,
         "v_radial_ms": -20.0, "v_rel_tangential_ms": 1500.0, "v_tangential_ms": 1504.6, "mass_t": 20.0,
         "engine_count": 2, "single_engine_thrust_kn": 45.0, "stage_fuel_t": 8.0, "max_touchdown_speed_ms": 7.5,
         "terrain_slope_deg": 5.0}
    t.update(kw)
    return t


def test_lander_brakes_retrograde_with_upward_component():
    cmd, mem = run("albion-lander", lander(), engines=2)
    assert mem["mode"] == "brake" and 90.0 < cmd["pitch_deg"] <= 180.0 and cmd["throttle"] == 1.0
    # sinking faster than the reference -> thrust vector tips up out of pure retrograde
    cmd, _ = run("albion-lander", lander(v_radial_ms=-120.0), {"mode": "brake"}, engines=2)
    assert 90.0 < cmd["pitch_deg"] < 175.0


def test_lander_holds_altitude_below_floor_until_horizontal_speed_gone():
    mem = {"mode": "brake"}
    cmd, _ = run("albion-lander", lander(alt_m=2000.0, r_m=R_M + 2000.0, v_radial_ms=-15.0,
                                         v_rel_tangential_ms=300.0, v_tangential_ms=304.0), mem, engines=2)
    vertical_share = math.sin(math.radians(cmd["pitch_deg"]))
    a_up = cmd["throttle"] * 90000.0 / 20000.0 * vertical_share
    assert a_up > 1.6  # pushing up harder than gravity to arrest the sink


def test_lander_terminal_descent_and_touchdown():
    mem = {"mode": "vertical"}
    cmd, _ = run("albion-lander", lander(alt_m=20.0, r_m=R_M + 20.0, v_radial_ms=-1.5, v_rel_tangential_ms=0.2,
                                         v_tangential_ms=4.8), mem, engines=2)
    a_up = cmd["throttle"] * 90000.0 / 20000.0 * math.sin(math.radians(cmd["pitch_deg"]))
    assert a_up == pytest.approx(1.6 - (4.8 ** 2) / (R_M + 20.0), rel=0.15)  # ~hover at the touchdown rate
    cmd, _ = run("albion-lander", lander(alt_m=0.2, r_m=R_M, v_radial_ms=-0.1, v_rel_tangential_ms=0.0), mem,
                 engines=2)
    assert cmd["throttle"] == 0.0


def test_lander_diverts_on_steep_terrain_and_grapples_in_microgravity():
    cmd, _ = run("albion-lander", lander(alt_m=500.0, terrain_slope_deg=26.0, v_rel_tangential_ms=0.0),
                 {"mode": "vertical"}, engines=2)
    assert 0.0 < cmd["divert_cmd_ms"] <= 12.0
    cmd, _ = run("albion-lander", lander(alt_m=30.0, local_g_ms2=0.0001, body_g_ms2=0.0001, v_radial_ms=-0.5,
                                         v_rel_tangential_ms=0.0, v_tangential_ms=0.1, max_touchdown_speed_ms=1.2),
                 {"mode": "vertical"}, engines=2)
    assert cmd["anchor_grapple"] is True and cmd["active_engines"] == 1


# ----------------------------------------------------------------------------- reentry
def capsule(**kw):
    t = {"alt_m": 80000.0, "v_radial_ms": -150.0, "v_air_ms": 7600.0, "g_load": 1.0, "local_g_ms2": 9.55,
         "mass_t": 8.0, "single_engine_thrust_kn": 0.0, "engine_count": 1, "chute_max_mass_t": 14.0,
         "stage_fuel_t": 0.0}
    t.update(kw)
    return t


def test_capsule_lift_down_on_skip_and_lift_up_on_high_g():
    cmd, mem = run("albion-capsule", capsule(v_radial_ms=40.0), engines=1)
    assert abs(cmd["bank_deg"]) == pytest.approx(180.0)
    cmd, _ = run("albion-capsule", capsule(alt_m=45000.0, g_load=8.0, v_radial_ms=-300.0), mem, engines=1)
    assert cmd["bank_deg"] == pytest.approx(0.0) and cmd["aoa_cmd_deg"] == 20.0


def test_heavy_capsule_retro_burns_light_capsule_rides_chutes():
    mem = {"mode": "terminal", "bank": 0.0}
    # 4 x 200 kN on 30 t gives a_net = 17.1 m/s^2; single engine (200 kN) has TWR < 1!
    # At 600 m and -90 m/s, 4-engine stopping distance is ~237 m -> coasts until ignition point
    heavy_high = capsule(alt_m=600.0, v_radial_ms=-90.0, v_air_ms=90.0, mass_t=30.0, single_engine_thrust_kn=200.0,
                         engine_count=4, stage_fuel_t=3.0)
    cmd_hi, _ = run("albion-capsule", heavy_high, dict(mem), engines=4)
    assert cmd_hi["throttle"] == 0.0 and cmd_hi["aoa_cmd_deg"] == 0.0
    # At 300 m and -90 m/s, ignites on all 4 engines (regression test for old line-69 bug dropping to 1 engine)
    heavy = capsule(alt_m=300.0, v_radial_ms=-90.0, v_air_ms=90.0, mass_t=30.0, single_engine_thrust_kn=200.0,
                    engine_count=4, stage_fuel_t=3.0)
    cmd, _ = run("albion-capsule", heavy, dict(mem), engines=4)
    assert cmd["throttle"] >= 0.32 and cmd["active_engines"] == 4 and cmd["aoa_cmd_deg"] == 0.0
    # When a single engine CAN safely stop (e.g. Mars g=3.72, low speed), steps down to 1 engine
    mars_term = capsule(alt_m=60.0, v_radial_ms=-12.0, v_air_ms=12.0, local_g_ms2=3.72, mass_t=25.0,
                        single_engine_thrust_kn=200.0, engine_count=4, stage_fuel_t=2.0, chute_max_mass_t=0.0)
    cmd_1, _ = run("albion-capsule", mars_term, {"mode": "terminal", "bank": 0.0, "burning": 1}, engines=4)
    assert cmd_1["active_engines"] == 1
    cmd, _ = run("albion-capsule", capsule(alt_m=600.0, v_radial_ms=-8.0, v_air_ms=8.0), dict(mem), engines=1)
    assert cmd["throttle"] == 0.0


# ----------------------------------------------------------------------------- docking
def dock(**kw):
    t = {"rel_x_m": 0.0, "rel_y_m": -100.0, "rel_vx_ms": 0.0, "rel_vy_ms": 0.0, "mean_motion_rad_s": 0.00113,
         "max_rcs_accel_ms2": 0.45, "rcs_fuel_t": 0.2}
    t.update(kw)
    return t


def test_docking_approaches_along_vbar_from_minus_y():
    cmd, mem = run("albion-docking", dock())
    assert mem["mode"] == "approach" and cmd["thrust_y"] > 0.0


def test_docking_brakes_when_closing_too_fast_near_target():
    cmd, mem = run("albion-docking", dock(rel_y_m=-4.0, rel_vy_ms=1.0), {"mode": "approach", "side": 1.0})
    assert cmd["thrust_y"] < 0.0


def test_docking_routes_around_from_plus_y_side():
    cmd, mem = run("albion-docking", dock(rel_x_m=2.0, rel_y_m=40.0))
    assert mem["mode"] == "outside" and cmd["thrust_x"] > 0.0  # step out to +X before crossing


def test_docking_leaves_hold_point_gently_and_captures_slowly():
    cmd, mem = run("albion-docking", dock(rel_y_m=-30.0), {"mode": "hold", "side": 1.0})
    assert mem["mode"] == "approach" and 0.0 < cmd["thrust_y"] <= 1.0 and cmd["thrust_x"] == 0.0
    # 1.5 m out, already at the final approach speed: no further acceleration towards the target
    cmd, _ = run("albion-docking", dock(rel_y_m=-1.5, rel_vy_ms=0.2), {"mode": "approach", "side": 1.0})
    assert cmd["thrust_y"] <= 0.05


def test_docking_cancels_cw_coupling_on_rbar_offset():
    # holding x = 10 m at rest needs a_x = -3 n^2 x to cancel the CW tidal term (plus PD towards x=0)
    n = 0.00113
    cmd, _ = run("albion-docking", dock(rel_x_m=10.0, rel_y_m=-30.0, mean_motion_rad_s=n),
                 {"mode": "hold", "side": 1.0})
    expect = (0.02 * (0.0 - 10.0) - 3 * n * n * 10.0) / 0.45
    assert cmd["thrust_x"] == pytest.approx(expect, rel=1e-9)


# ----------------------------------------------------------------------------- site guardian
def test_site_guardian_fdir_rules():
    cmd, mem = run("albion-site-guardian", {"bus_temp_k": 230.0, "sel_latched": True, "edac_seu_count": 3,
                                            "battery_pct": 0.2, "collision_risk_pct": 4.0})
    assert cmd["avionics_power_cycle"] and cmd["edac_scrub"] and cmd["evade_conjunction"]
    assert cmd["heater_kw"] > 0 and cmd["duty_cycle"] <= 0.2
    cmd, _ = run("albion-site-guardian", {"bus_temp_k": 360.0, "edac_seu_count": 3, "lh2_ullage_kpa": 280.0,
                                          "fuel_lh2_t": 2.0, "auger_glaze_mm": 1.0, "stack_fouling": 0.5,
                                          "health": 0.5, "inv_structural_parts": 3.0}, mem)
    assert "edac_scrub" not in cmd  # SEU count unchanged
    assert cmd["coolant_loop"] == 3 and cmd["duty_cycle"] < 1.0
    # Above the thermal cutoff, vent the boil-off without heating the bus.
    assert cmd["cryocooler_kw"] == 0.0 and cmd["vent"]["lh2"] > 0
    assert cmd["bakeout_kw"] > 0 and cmd["purge_valve_open"] and cmd["auto_repair"]


def test_site_guardian_does_not_cook_a_parked_lifter_with_its_cryocooler():
    """Replay asm-39148 at leo_return (t3392): 280 K bus, 315 kPa methalox ullage, 60 kWh battery.

    The old guardian commanded 114 kW cryocooler (1.15x = ~131 kWt onto a radiator-less bus) and the
    lifter went 280 K -> 399 K in one tick and died at t3400. Now the cryocooler ramps, backs off with
    bus temperature, spares an empty battery, and the boil-off is vented instead."""
    telem = {"bus_temp_k": 279.7, "battery_kwh": 60.0, "battery_cap_kwh": 60.0, "battery_pct": 1.0,
             "lox_ullage_kpa": 315.0, "lch4_ullage_kpa": 315.0, "fuel_lox_t": 5.5, "fuel_lch4_t": 1.55}
    cmd, mem = run("albion-site-guardian", telem)
    assert cmd["cryocooler_kw"] == 0.0
    assert cmd["vent"]["lox"] > 0 and cmd["vent"]["lch4"] > 0
    cmd, mem = run("albion-site-guardian", dict(telem), mem)
    assert cmd["cryocooler_kw"] == 0.0
    cmd, mem = run("albion-site-guardian", {**telem, "bus_temp_k": 335.0}, mem)
    assert cmd["cryocooler_kw"] == 0.0
    cmd, mem = run("albion-site-guardian", {**telem, "bus_temp_k": 350.0}, mem)
    assert cmd["cryocooler_kw"] == 0.0
    cmd, mem = run("albion-site-guardian", {**telem, "battery_pct": 0.1, "battery_kwh": 6.0}, mem)
    assert cmd["cryocooler_kw"] == 0.0


def test_site_guardian_absolute_cutoffs_and_restart_ramp():
    telem = {"bus_temp_k": 309.999, "battery_kwh": 120.0, "battery_cap_kwh": 400.0,
             "battery_pct": 0.3, "lh2_ullage_kpa": 315.0, "fuel_lh2_t": 0.025}
    mem = {}
    for expected in (10.0, 20.0, 30.0):
        cmd, mem = run("albion-site-guardian", telem, mem)
        assert cmd["cryocooler_kw"] == expected
    for override in ({"bus_temp_k": 310.0}, {"battery_kwh": 119.999},
                     {"battery_kwh": 0.0}, {"battery_kwh": None, "battery_pct": 25.0}):
        cmd, mem = run("albion-site-guardian", {**telem, **override}, mem)
        assert cmd["cryocooler_kw"] == 0.0 and cmd["vent"] == {"lh2": 0.025}
        cmd, mem = run("albion-site-guardian", telem, mem)
        assert cmd["cryocooler_kw"] == 10.0


def test_site_guardian_fits_tick_budget():
    vm, _ = prog("albion-site-guardian")
    vm({"bus_temp_k": 360.0, "lh2_ullage_kpa": 280.0, "lox_ullage_kpa": 280.0, "lch4_ullage_kpa": 280.0,
        "fuel_lh2_t": 1, "fuel_lox_t": 1, "fuel_lch4_t": 1, "solar_dust_coat": 0.5, "health": 0.2,
        "inv_structural_parts": 1.0, "battery_pct": 0.1, "cme_eta_ticks": 0}, {})
    assert vm.max_ops_seen <= 2400


# ----------------------------------------------------------------------------- GNC hardening tests
def test_ascent_wind_shear_load_relief_and_true_air_fpa():
    mem = {"mode": "gravity", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    # 52 m/s synoptic jet-stream shear at high Q: true air-relative FPA tracked cleanly above loft floor
    cmd, _ = run("albion-ascent", ascent(t=65.0, alt_m=11500.0, v_air_ms=480.0, v_radial_ms=450.0,
                                         v_rel_tangential_ms=200.0, wind_shear_ms=52.0,
                                         dyn_pressure_pa=46000.0, max_q_limit_pa=52000.0), mem)
    true_fpa = math.degrees(math.atan2(450.0, 200.0 - 52.0))
    assert cmd["pitch_deg"] == pytest.approx(true_fpa, abs=0.05)
    # Even when closed-loop pitch wants a steep maneuver at high Q, Q*sin(aoa) stays < 0.25*max_q
    mem_c = {"mode": "closed", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    cmd_c, _ = run("albion-ascent", ascent(t=90.0, alt_m=22000.0, v_air_ms=650.0, v_radial_ms=400.0,
                                           v_rel_tangential_ms=520.0, wind_shear_ms=-52.0,
                                           dyn_pressure_pa=40000.0, max_q_limit_pa=52000.0,
                                           stage_idx=1, stage_fuel_t=80.0, mass_t=100.0,
                                           max_thrust_kn=1160.0), mem_c)
    fpa_c = math.degrees(math.atan2(400.0, 520.0 - (-52.0)))
    aoa_rad = math.radians(abs(cmd_c["pitch_deg"] - fpa_c))
    assert 40000.0 * math.sin(aoa_rad) < 0.25 * 52000.0


def test_ascent_closed_loop_axial_g_limiting_throttles_and_cuts_engines():
    mem = {"mode": "gravity", "s1_cap": 410.0, "t_kick": 0.0, "t_sep": 0.0, "h_t": 400000.0}
    # 8010 kN on 50 t -> 16.3 g at full throttle: must throttle down <= 11.5 g
    cmd, _ = run("albion-ascent", ascent(t=130.0, alt_m=50000.0, v_air_ms=1500.0, v_radial_ms=500.0,
                                         v_rel_tangential_ms=1400.0, mass_t=50.0, max_thrust_kn=8010.0,
                                         single_engine_thrust_kn=890.0, engine_count=9,
                                         stage_fuel_t=60.0), mem, engines=9)
    a_g = cmd["throttle"] * 8010.0 / (50.0 * 9.80665)
    assert a_g <= 11.55 and cmd["throttle"] >= 0.32
    # 8010 kN on 20 t -> even 0.32 throttle on 9 engines is 13.07 g! Must cut active_engines
    cmd2, _ = run("albion-ascent", ascent(t=140.0, alt_m=60000.0, v_air_ms=1800.0, v_radial_ms=500.0,
                                          v_rel_tangential_ms=1700.0, mass_t=20.0, max_thrust_kn=8010.0,
                                          single_engine_thrust_kn=890.0, engine_count=9,
                                          stage_fuel_t=60.0), mem, engines=9)
    eng = cmd2.get("active_engines", 9)
    assert eng < 9
    assert (cmd2["throttle"] * eng * 890.0) / (20.0 * 9.80665) <= 11.55


def test_ascent_body_aware_moon_venus_and_seco_apoapsis_cap():
    # Moon ascent (airless): transitions from rise straight to closed once above 500 m
    moon_t = ascent(body_id="moon", body_radius_m=R_M, body_mu_m3_s2=MU_M, local_g_ms2=1.625,
                    alt_m=800.0, r_m=R_M + 800.0, v_radial_ms=30.0, v_tangential_ms=5.0,
                    v_rel_tangential_ms=0.0, v_air_ms=30.0, atm_pressure_pa=0.0, target_alt_m=100000.0,
                    fairing_attached=False, mass_t=25.0, max_thrust_kn=120.0, stage_fuel_t=12.0)
    cmd_m, mem_m = run("albion-ascent", moon_t, engines=2)
    assert mem_m["mode"] == "closed" and cmd_m["throttle"] > 0.0
    # Venus fairing must NOT jettison at 150 km (atm_top=180 km), DOES jettison at 190 km with p_atm < 1 Pa
    venus_low = ascent(body_id="venus", body_radius_m=6051800.0, alt_m=150000.0, atm_pressure_pa=25.0,
                       target_alt_m=300000.0, fairing_attached=True, stage_idx=1, stage_fuel_t=50.0)
    venus_hi = ascent(body_id="venus", body_radius_m=6051800.0, alt_m=190000.0, atm_pressure_pa=0.0,
                      target_alt_m=300000.0, fairing_attached=True, stage_idx=1, stage_fuel_t=50.0)
    c_lo, _ = run("albion-ascent", venus_low, {"mode": "closed", "h_t": 300000.0})
    c_hi, _ = run("albion-ascent", venus_hi, {"mode": "closed", "h_t": 300000.0})
    assert "fairing_jettison" not in c_lo and c_hi["fairing_jettison"] is True


def test_booster_cosine_suicide_burn_and_live_q_g_guards():
    # Shallow approach (vr=-150, vh=200 -> sin(pitch)=0.6): cosine-corrected a_net ignites earlier
    mem = {"mode": "descend"}
    cmd, mem = run("albion-booster", booster(alt_m=1400.0, v_radial_ms=-150.0, v_rel_tangential_ms=200.0,
                                             v_surface_ms=250.0, mass_t=40.0), mem)
    assert mem["mode"] == "land" and cmd["throttle"] >= 0.32
    # High g_load in entry burn must throttle down / reduce engines below 12.5 g
    mem_e = {"mode": "entry", "last_g_thr": 3.0}
    cmd_e, _ = run("albion-booster", booster(alt_m=35000.0, v_radial_ms=-600.0, v_rel_tangential_ms=900.0,
                                             v_surface_ms=1080.0, g_load=13.5, mass_t=45.0,
                                             dyn_pressure_pa=58000.0), mem_e)
    assert cmd_e["throttle"] < 1.0
    # Live Q guard during descend fires retro-burn above 54 kPa
    mem_d = {"mode": "descend"}
    cmd_d, _ = run("albion-booster", booster(alt_m=18000.0, v_radial_ms=-400.0, v_rel_tangential_ms=300.0,
                                             v_surface_ms=500.0, dyn_pressure_pa=60000.0, mass_t=45.0), mem_d)
    assert cmd_d["throttle"] >= 0.32


def test_capsule_heat_flux_and_ablator_lofting_protection():
    # High convective/radiative heat flux triggers lift-up lofting (bank ~ 0, higher AoA)
    cmd, mem = run("albion-capsule", capsule(alt_m=55000.0, v_radial_ms=-250.0, v_air_ms=7200.0,
                                             heat_flux_wm2=1.4e6, ablator_remaining_t=0.8), engines=1)
    assert cmd["bank_deg"] == pytest.approx(0.0) and cmd["aoa_cmd_deg"] >= 25.0
    # Depleted ablator with heating above ablation threshold commands max lift-up & AoA=30
    cmd2, _ = run("albion-capsule", capsule(alt_m=50000.0, v_radial_ms=-120.0, v_air_ms=5500.0,
                                            heat_flux_wm2=250000.0, ablator_remaining_t=0.10), mem, engines=1)
    assert cmd2["bank_deg"] == pytest.approx(0.0) and cmd2["aoa_cmd_deg"] == 30.0


def test_lander_mars2020_trn_boulder_hazard_and_g_limit():
    # Gentle slope (8 deg) but high boulder hazard (0.35 > 0.20) below 800 m -> must divert!
    cmd, _ = run("albion-lander", lander(alt_m=400.0, terrain_slope_deg=8.0, boulder_hazard=0.35,
                                         v_rel_tangential_ms=0.0), {"mode": "vertical"}, engines=2)
    assert 0.0 < cmd["divert_cmd_ms"] <= 12.0
    # High-TWR lander axial G-limit cap <= 11.5 g
    cmd_g, _ = run("albion-lander", lander(alt_m=10000.0, v_radial_ms=-100.0, v_rel_tangential_ms=1000.0,
                                           mass_t=10.0, single_engine_thrust_kn=900.0, engine_count=2),
                   {"mode": "brake"}, engines=2)
    eng = cmd_g.get("active_engines", 2)
    assert (cmd_g["throttle"] * eng * 900.0) / (10.0 * 9.80665) <= 11.55


def test_docking_wide_offset_velocity_saturation_and_low_fuel():
    # Wide offset (x=200, y=-300): cruise velocity capped so thrust doesn't slam wildly once moving at V_TRANSIT
    cmd, mem = run("albion-docking", dock(rel_x_m=200.0, rel_y_m=-300.0, rel_vx_ms=-2.4, rel_vy_ms=2.4))
    assert mem["mode"] == "hold"
    assert abs(cmd["thrust_x"]) < 0.1 and abs(cmd["thrust_y"]) < 0.1
    # Low RCS fuel caps transit speed conservatively to 1.2 m/s
    cmd_lo, _ = run("albion-docking", dock(rel_x_m=150.0, rel_y_m=-200.0, rel_vx_ms=-1.5, rel_vy_ms=1.5,
                                           rcs_fuel_t=0.02))
    assert cmd_lo["thrust_x"] > 0.0 and cmd_lo["thrust_y"] < 0.0


def test_site_guardian_predictive_eclipse_and_cme_safe_mode():
    # Sunlit with eclipse in 2 ticks and 60% battery -> throttles duty proactively to top off battery
    cmd_pre, _ = run("albion-site-guardian", {"solar_flux": 1.0, "ticks_to_lighting_change": 2,
                                              "battery_pct": 0.60, "bus_temp_k": 290.0})
    assert cmd_pre["duty_cycle"] <= 0.40
    # Pre-CME 3 ticks out -> proactive EDAC scrub and load reduction
    cmd_cme3, _ = run("albion-site-guardian", {"cme_eta_ticks": 3, "battery_pct": 0.70, "bus_temp_k": 290.0})
    assert cmd_cme3["edac_scrub"] is True and cmd_cme3["duty_cycle"] <= 0.65
    # Active CME (eta=0, flare_active=True) -> deep safe mode <= 0.25 duty
    cmd_cme0, _ = run("albion-site-guardian", {"cme_eta_ticks": 0, "flare_active": True, "battery_pct": 0.90, "bus_temp_k": 290.0})
    assert cmd_cme0["edac_scrub"] is True and cmd_cme0["duty_cycle"] <= 0.25
    # Nominal space with cme_eta_ticks=0 and flare_active=False must stay at full 1.0 duty!
    cmd_nom, _ = run("albion-site-guardian", {"cme_eta_ticks": 0, "flare_active": False, "battery_pct": 1.0, "bus_temp_k": 276.0, "solar_flux": 0.66, "ticks_to_lighting_change": 0, "env_temp_k": 200.0})
    assert cmd_nom["duty_cycle"] == 1.0
    # Coolant loop A pressure failure fails over to loop B
    cmd_loop, _ = run("albion-site-guardian", {"bus_temp_k": 280.0, "loop_a_kpa": 50.0, "loop_b_kpa": 250.0})
    assert cmd_loop["coolant_loop"] == 2


def test_all_six_programs_pass_empty_telemetry_and_budgets():
    from groundseg.fsw.registry import check_all_contracts
    assert check_all_contracts() == {}
    for p in registry.load_manifest():
        vm = VmProgram(p.source, p.entry)
        cmd = vm({}, {})
        assert check_command(p.phase or "site", cmd, 9) == []
        limit = 2400 if p.kind == "site" else 4000
        assert vm.max_ops_seen <= limit, (p.name, vm.max_ops_seen)


def test_docking_crew_dragon_vx_gate_close_abort_align_gate_and_deadband():
    # 1. All-green |vx| < 0.35 gate: high lateral velocity at -30 m hold must NOT enter approach
    cmd_vx, mem_vx = run("albion-docking", dock(rel_x_m=0.0, rel_y_m=-30.0, rel_vx_ms=0.6),
                         {"mode": "hold", "side": 1.0, "aligned": 0})
    assert mem_vx["mode"] == "hold" and cmd_vx["thrust_x"] < 0.0

    # 2. Close-range back-off abort at ANY range (including |y| <= 3.5 m) when cone > 16 deg
    cmd_ab, mem_ab = run("albion-docking", dock(rel_x_m=1.5, rel_y_m=-2.0, rel_vx_ms=0.1, rel_vy_ms=0.2),
                         {"mode": "approach", "side": 1.0, "aligned": 1})
    assert mem_ab["mode"] == "retreat" and mem_ab["aligned"] == 0 and cmd_ab["thrust_y"] < 0.0

    # 3. Staged Keep-Out Sphere -8 m alignment gate: holds at -8 m until |x| < 0.8 and |vx| < 0.15
    cmd_ag, mem_ag = run("albion-docking", dock(rel_x_m=1.4, rel_y_m=-8.0, rel_vx_ms=0.25, rel_vy_ms=0.2),
                         {"mode": "approach", "side": 1.0, "aligned": 0})
    assert mem_ag["aligned"] == 0 and cmd_ag["thrust_x"] < 0.0 and cmd_ag["thrust_y"] < 0.0
    # Once aligned inside gate, sets aligned=1 and proceeds at soft-capture creep
    cmd_ok, mem_ok = run("albion-docking", dock(rel_x_m=0.2, rel_y_m=-8.0, rel_vx_ms=0.05, rel_vy_ms=0.1),
                         {"mode": "approach", "side": 1.0, "aligned": 0})
    assert mem_ok["aligned"] == 1 and cmd_ok["thrust_y"] > 0.0

    # 4. RCS micro-burst / coast deadband suppresses micro-chatter when right on cruise speed
    cmd_db, _ = run("albion-docking", dock(rel_x_m=200.0, rel_y_m=-300.0, rel_vx_ms=-2.4, rel_vy_ms=2.4,
                                           mean_motion_rad_s=0.0001),
                    {"mode": "hold", "side": 1.0, "aligned": 0})
    assert cmd_db["thrust_x"] == 0.0 and cmd_db["thrust_y"] == 0.0


def test_site_guardian_eclipse_power_budget_and_bakeout_deferral():
    # Deep 22-tick lunar night: tight battery rations duty to 0.0 and defers 25 kW bakeout while halting drill
    cmd, _ = run("albion-site-guardian", {
        "solar_flux": 0.0, "ticks_to_lighting_change": 22, "env_temp_k": 100.0, "bus_temp_k": 280.0,
        "battery_pct": 0.90, "battery_kwh": 1530.0, "battery_cap_kwh": 1700.0,
        "base_draw_kw": 4.5, "full_duty_draw_kw": 28.0, "nuclear_gen_kw": 0.0,
        "auger_glaze_mm": 1.2, "solar_dust_coat": 0.5,
    })
    assert cmd["duty_cycle"] == 0.0
    assert cmd["drill_rpm"] == 0.0 and "bakeout_kw" not in cmd and "eds_dust_sweep_kw" not in cmd
    # In sunlight, bakeout fires normally to clear auger glaze
    cmd_sun, _ = run("albion-site-guardian", {
        "solar_flux": 1.0, "ticks_to_lighting_change": 12, "bus_temp_k": 290.0,
        "battery_pct": 0.85, "battery_kwh": 1445.0, "base_draw_kw": 4.5, "full_duty_draw_kw": 28.0,
        "auger_glaze_mm": 1.2,
    })
    assert cmd_sun["drill_rpm"] == 0.0 and cmd_sun["bakeout_kw"] == 25.0
    # Dusk (sun=0.088) cuts duty to 0.0 so night begins at 100% battery
    cmd_dusk, _ = run("albion-site-guardian", {"solar_flux": 0.088, "battery_pct": 1.0, "bus_temp_k": 280.0})
    assert cmd_dusk["duty_cycle"] == 0.0
    # Cold eclipse stows radiator below 255 K and holds gentle eclipse survival heater
    cmd_cool, _ = run("albion-site-guardian", {"solar_flux": 0.0, "bus_temp_k": 240.0, "battery_pct": 0.8,
                                               "battery_kwh": 680.0, "base_draw_kw": 4.5})
    assert cmd_cool["coolant_loop"] == 0 and cmd_cool["heater_kw"] == 0.0
    cmd_cold, _ = run("albion-site-guardian", {"solar_flux": 0.0, "bus_temp_k": 224.0, "battery_pct": 0.8,
                                               "battery_kwh": 680.0, "base_draw_kw": 4.5})
    assert cmd_cold["coolant_loop"] == 0 and 0.0 < cmd_cold["heater_kw"] <= 5.5
    # Exact server lunar_night t=14 regression (base_draw_kw=82.0 must NOT clamp heater to 0)
    cmd_t14, _ = run("albion-site-guardian", {
        "solar_flux": 0.0, "bus_temp_k": 214.3, "env_temp_k": 95.0,
        "battery_pct": 702.6 / 850.0, "battery_kwh": 702.6, "base_draw_kw": 82.0,
    })
    assert cmd_t14["heater_kw"] >= 3.0 and cmd_t14["coolant_loop"] == 0
    assert cmd_t14["duty_cycle"] == 0.0 and cmd_t14["enabled"] is False
    # Dusk pre-heat approaching cold night with full battery stores thermal margin safely (<345 K)
    cmd_preheat, _ = run("albion-site-guardian", {
        "solar_flux": 0.35, "ticks_to_lighting_change": 3, "env_temp_k": 158.0,
        "bus_temp_k": 265.9, "battery_pct": 1.0, "battery_kwh": 850.0, "solar_gen_kw": 40.0,
    })
    assert cmd_preheat["coolant_loop"] == 0 and cmd_preheat["heater_kw"] > 10.0 and cmd_preheat["duty_cycle"] == 0.0
