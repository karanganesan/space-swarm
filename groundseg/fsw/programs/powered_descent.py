"""Albion lander GNC (FlightPhase: powered_descent) - onboard VM program, def step(telem, mem).

Status: UNQUALIFIED (lint + decision-level tests only; never flown).

Works from orbit (large horizontal speed) or from a hover, on airless bodies, Mars and microgravity.
  brake     full thrust split between vertical support (tracking a descending sink-rate reference)
            and retrograde horizontal braking; holds altitude below BRAKE_FLOOR until horizontal
            speed is gone; eases throttle at the end so horizontal speed does not reverse
  vertical  terminal descent on v_ref = -sqrt(2 * a_brake * alt), capped, then a constant
            TOUCH_V touchdown below TERM_ALT; small tilt nulls residual horizontal speed
  divert    below 800 m, divert_cmd_ms (0..12) when terrain_slope_deg exceeds SLOPE_OK (limit 28 deg)
  grapple   on microgravity bodies (g0 < 0.05 m/s^2) anchor_grapple is armed below 40 m (mandatory)
Touchdown target = min(TOUCH_V, 0.5 * max_touchdown_speed_ms) so microgravity limits
(clamp(0.45 v_esc, 1.2, 4.5) m/s) are respected.

Microgravity caveat: the 0.32 minimum throttle is applied every 0.5 s step, so a lander whose
0.32 * thrust / mass * 0.5 s exceeds ~1 m/s cannot hold a 1.2 m/s touchdown; size engines
(or use active_engines=1) so that minimum-thrust impulse stays small. The program pulses
(throttle 0 inside a deadband) instead of chattering.
"""
import math

BRAKE_HSPEED_END = 20.0
BRAKE_FLOOR = 2500.0
TERM_ALT = 30.0
TOUCH_V = 1.5
KP_V = 0.8
MICRO_G = 0.05
GRAPPLE_ALT = 40.0
DIVERT_ALT = 800.0
SLOPE_OK = 18.0
V_CAP = 80.0


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def step(telem, mem):
    alt = num(telem, "alt_m", 0.0)
    vr = num(telem, "v_radial_ms", 0.0)
    vh = num(telem, "v_rel_tangential_ms", 0.0)
    R = num(telem, "body_radius_m", 1737400.0)
    r = num(telem, "r_m", R + alt)
    g = num(telem, "local_g_ms2", 1.62)
    g0 = num(telem, "body_g_ms2", g)
    vt = num(telem, "v_tangential_ms", vh)
    m = max(1.0, num(telem, "mass_t", 1.0) * 1000.0)
    n = max(1, int(num(telem, "engine_count", 1)))
    f1 = num(telem, "single_engine_thrust_kn", 0.0) * 1000.0
    fuel = num(telem, "stage_fuel_t", 1.0)
    micro = g0 < MICRO_G
    if mem.get("mode") == None:
        mem["mode"] = "brake"
        if abs(vh) < BRAKE_HSPEED_END:
            mem["mode"] = "vertical"

    v_td = min(TOUCH_V, 0.5 * num(telem, "max_touchdown_speed_ms", 7.5))
    eng = n
    if micro:
        eng = 1
    fmax = eng * f1
    a_max = fmax / m
    g_eff = g - vt * vt / r
    if g_eff < 0.0:
        g_eff = 0.0
    hs = abs(vh)
    cmd = {"throttle": 0.0, "pitch_deg": 90.0, "active_engines": eng}
    if a_max <= 0.0 or fuel <= 0.0:
        return cmd

    if mem["mode"] == "brake" and hs < BRAKE_HSPEED_END:
        mem["mode"] = "vertical"

    if mem["mode"] == "brake":
        vr_ref = -clamp((alt - BRAKE_FLOOR) / 50.0, 0.0, 60.0)
        a_up = g_eff + KP_V * (vr_ref - vr)
        s = clamp(a_up / a_max, 0.0, 0.95)
        c = sqrt(1.0 - s * s)
        p = degrees(atan2(s, -c))
        if vh < 0.0:
            p = degrees(atan2(s, c))
        thr = 1.0
        if c > 0.05 and hs < 2.0 * a_max * c:
            thr = hs / (2.0 * a_max * c)
        cmd["pitch_deg"] = p
    else:
        a_brake = 0.5 * max(0.05, a_max - g_eff)
        vr_ref = -max(v_td, min(V_CAP, sqrt(2.0 * a_brake * max(0.0, alt - 2.0))))
        if alt < TERM_ALT:
            vr_ref = -v_td
        a_up = g_eff + KP_V * (vr_ref - vr)
        p = 90.0 + clamp(vh * 2.0, -12.0, 12.0)
        cmd["pitch_deg"] = p
        thr = a_up * m / (fmax * max(0.2, sin(radians(p))))

    # minimum-throttle handling: coast inside the deadband instead of chattering at 0.32
    if thr < 0.16:
        thr = 0.0
    elif thr < 0.32:
        thr = 0.32
    cmd["throttle"] = min(1.0, thr)

    slope = num(telem, "terrain_slope_deg", 0.0)
    if alt < DIVERT_ALT and slope > SLOPE_OK:
        cmd["divert_cmd_ms"] = clamp(2.0 + 0.8 * (slope - SLOPE_OK), 0.0, 12.0)
    if micro and alt < GRAPPLE_ALT:
        cmd["anchor_grapple"] = True
    if alt <= 0.3 and abs(vr) < 0.5:
        cmd["throttle"] = 0.0
    return cmd
