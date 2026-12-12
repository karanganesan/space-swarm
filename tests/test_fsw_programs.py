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
    heavy = capsule(alt_m=600.0, v_radial_ms=-90.0, v_air_ms=90.0, mass_t=30.0, single_engine_thrust_kn=200.0,
                    engine_count=4, stage_fuel_t=3.0)
    cmd, _ = run("albion-capsule", heavy, dict(mem), engines=4)
    assert cmd["throttle"] >= 0.32 and cmd["aoa_cmd_deg"] == 0.0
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
    assert cmd["cryocooler_kw"] > 0 and cmd["vent"]["lh2"] > 0
    assert cmd["bakeout_kw"] > 0 and cmd["purge_valve_open"] and cmd["auto_repair"]


def test_site_guardian_fits_tick_budget():
    vm, _ = prog("albion-site-guardian")
    vm({"bus_temp_k": 360.0, "lh2_ullage_kpa": 280.0, "lox_ullage_kpa": 280.0, "lch4_ullage_kpa": 280.0,
        "fuel_lh2_t": 1, "fuel_lox_t": 1, "fuel_lch4_t": 1, "solar_dust_coat": 0.5, "health": 0.2,
        "inv_structural_parts": 1.0, "battery_pct": 0.1, "cme_eta_ticks": 0}, {})
    assert vm.max_ops_seen <= 2400
