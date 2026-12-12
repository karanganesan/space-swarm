"""Albion lander GNC (FlightPhase: powered_descent) - onboard VM program, def step(telem, mem).

Hardened with NASA Mars 2020 TRN (terrain slope + boulder hazard divert below 800 m),
axial G-load limiting for high-TWR / Mars landers, exact kinematic feedforward vertical
deceleration (eliminates proportional tracking lag on Moon/Mars), full horizontal braking
before vertical descent, and smooth microgravity (g0 < 0.05 m/s^2) pulse landing with
anchor_grapple < 40 m.
"""
import math

BRAKE_HSPEED_END = 5.0
MICRO_HSPEED_END = 1.0
BRAKE_FLOOR = 2500.0
TERM_ALT = 30.0
TOUCH_V = 1.5
KP_V = 0.8
KP_TERM = 1.8
MICRO_G = 0.05
GRAPPLE_ALT = 40.0
DIVERT_ALT = 800.0
SLOPE_OK = 18.0
BOULDER_OK = 0.20
V_CAP = 80.0
G_LIMIT = 11.5
G0 = 9.80665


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
    brake_end = MICRO_HSPEED_END if micro else BRAKE_HSPEED_END
    if mem.get("mode") == None:
        mem["mode"] = "brake"
        if abs(vh) < brake_end:
            mem["mode"] = "vertical"

    max_td = num(telem, "max_touchdown_speed_ms", 7.5)
    v_td = min(TOUCH_V, 0.45 * max_td)
    eng = n
    if micro:
        eng = 1
    g_eff = g - vt * vt / max(1.0, r)
    if g_eff < 0.0:
        g_eff = 0.0
    hs = abs(vh)

    # Step down to 1 engine in vertical mode only when multi-engine min-throttle cannot hover
    if mem["mode"] == "vertical" and eng > 1 and f1 > 0.0:
        a1 = f1 / m - g_eff
        vs_sq = vr * vr + vh * vh
        if 0.32 * eng * f1 / m > g_eff * 1.1 and a1 > 0.3 and vs_sq / (2.0 * a1) < 0.55 * max(alt, 0.1):
            eng = 1

    fmax = eng * f1
    a_max = fmax / m
    cmd = {"throttle": 0.0, "pitch_deg": 90.0, "active_engines": eng}
    if a_max <= 0.0 or fuel <= 0.0:
        if micro and alt < GRAPPLE_ALT:
            cmd["anchor_grapple"] = True
        return cmd

    if mem["mode"] == "brake" and hs < brake_end:
        mem["mode"] = "vertical"

    if mem["mode"] == "brake":
        floor_alt = min(BRAKE_FLOOR, max(200.0, alt * 0.5)) if micro else BRAKE_FLOOR
        vr_ref = -clamp((alt - floor_alt) / 50.0, 0.0, 60.0)
        if micro:
            vr_ref = -clamp((alt - floor_alt) / 80.0, 0.0, 10.0)
        a_up = g_eff + KP_V * (vr_ref - vr)
        s = clamp(a_up / a_max, 0.0, 0.95)
        c = sqrt(max(0.0, 1.0 - s * s))
        p = degrees(atan2(s, -c))
        if vh < 0.0:
            p = degrees(atan2(s, c))
        thr = 1.0
        if c > 0.05 and hs < 2.0 * a_max * c:
            thr = hs / (2.0 * a_max * c)
        cmd["pitch_deg"] = p
    else:
        a_brake = 0.5 * max(0.05, a_max - g_eff)
        if micro:
            a_brake = min(a_brake, 0.25 * a_max)
        vr_ref = -max(v_td, min(V_CAP, sqrt(2.0 * a_brake * max(0.0, alt - 2.0))))
        if alt < TERM_ALT:
            vr_ref = -v_td
        if micro:
            min_dv = 0.32 * a_max * 0.5
            a_up = g_eff + KP_V * (vr_ref - vr)
            if hs > max(0.25, 0.3 * v_td):
                a_h = -clamp(vh * 1.5, -a_max * 0.6, a_max * 0.6)
                a_v_use = max(0.0, a_up)
                cmd["pitch_deg"] = clamp(degrees(atan2(a_v_use, a_h)), -180.0, 180.0)
                thr = hypot(a_v_use, a_h) / a_max
            elif vr < vr_ref - max(0.12, 0.55 * min_dv):
                cmd["pitch_deg"] = 90.0
                thr = max(0.32, (vr_ref - vr) / max(0.1, a_max * 0.5))
            elif vr > 0.25 and alt > 15.0 and min_dv < 0.75 * max_td:
                cmd["pitch_deg"] = -90.0
                thr = 0.32
            else:
                cmd["pitch_deg"] = 90.0
                thr = 0.0
        else:
            # Kinematic feedforward deceleration eliminates tracking lag on Moon & Mars
            a_kin = 0.0
            if alt > 2.0 and vr < -v_td:
                a_kin = min(0.85 * max(0.05, a_max - g_eff), (vr * vr - v_td * v_td) / (2.0 * max(alt - 1.5, 2.0)))
            a_up = max(0.0, g_eff + a_kin + KP_TERM * (vr_ref - vr))
            tilt_lim = 22.0 if alt > TERM_ALT else 12.0
            p = 90.0 + clamp(vh * 2.0, -tilt_lim, tilt_lim)
            cmd["pitch_deg"] = p
            thr = a_up * m / (fmax * max(0.2, sin(radians(p))))

    # Minimum-throttle handling: coast inside the deadband instead of chattering at 0.32
    if thr < 0.16:
        thr = 0.0
    elif thr < 0.32:
        thr = 0.32
    thr = min(1.0, thr)

    # Axial G-load safety guard (for Mars / high-TWR landers)
    gl = num(telem, "g_load", 0.0)
    a_cap = G_LIMIT * G0
    if gl > G_LIMIT:
        a_cap = max(5.0 * G0, (G_LIMIT - (gl - G_LIMIT) * 0.8) * G0)
    if thr > 0.0 and eng * f1 * thr / m > a_cap:
        thr_lim = a_cap * m / max(1.0, eng * f1)
        if thr_lim >= 0.32:
            thr = clamp(thr_lim, 0.32, thr)
        elif eng > 1:
            eng = int(clamp(floor(a_cap * m / max(1.0, f1 * 0.35)), 1, n))
            thr = clamp(a_cap * m / max(1.0, eng * f1), 0.32, 1.0)
            cmd["active_engines"] = eng
        else:
            thr = 0.32
    cmd["throttle"] = thr

    # NASA Mars 2020 TRN: combine terrain slope and boulder hazard below 800 m
    slope = num(telem, "terrain_slope_deg", 0.0)
    boulder = num(telem, "boulder_hazard", 0.0)
    if alt < DIVERT_ALT and (slope > SLOPE_OK or boulder > BOULDER_OK):
        d_slope = 2.0 + 0.8 * (slope - SLOPE_OK) if slope > SLOPE_OK else 0.0
        d_boulder = 2.0 + 14.0 * (boulder - BOULDER_OK) if boulder > BOULDER_OK else 0.0
        cmd["divert_cmd_ms"] = clamp(d_slope + d_boulder, 0.0, 12.0)

    if micro and alt < GRAPPLE_ALT:
        cmd["anchor_grapple"] = True
    if alt <= 0.3 and abs(vr) < 0.5 and hs < 0.5:
        cmd["throttle"] = 0.0
    return cmd
