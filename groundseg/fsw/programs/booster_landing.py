"""Albion Stage-1 booster recovery (FlightPhase: booster_landing) - onboard VM program.

Hardened with SpaceX Falcon 9 / New Glenn mass-scaled entry & landing engine selection
(handles 10%-100% fuel loads), hysteresis Q-guard (< 72 kPa) and live G-load cap (< 14.5 g),
cosine-corrected suicide-burn ignition with exact kinematic feedforward deceleration, ZEM-ZEV
horizontal energy control for the ASDS corridor [20..680 km], and safe 1-engine step-down.
"""
import math

ENTRY_ALT_HI = 62000.0
ENTRY_ALT_LO = 20000.0
ENTRY_V_END = 560.0
ENTRY_ENGINES = 3
ENTRY_ACCEL = 25.0
LAND_ENGINES = 3
LAND_TW = 2.2
LAND_MARGIN = 1.15
Q_LIMIT = 72000.0
Q_GUARD = 0.68
Q_CLEAR = 0.50
G_CMD = 7.0
G_SOFT = 12.2
G0 = 9.80665
TOUCH_V = 1.2
TERM_SLOPE = 0.3
TERM_ALT = 80.0
ASDS_MAX_M = 680000.0


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def retro_pitch(telem):
    vr = num(telem, "v_radial_ms", 0.0)
    vh = num(telem, "v_rel_tangential_ms", 0.0)
    if abs(vr) + abs(vh) < 0.5:
        return 90.0
    return degrees(atan2(-vr, -vh))


def cap_g_load(telem, mem, eng, thr, f1, m, n):
    if thr <= 0.0 or f1 <= 0.0:
        return [eng, thr]
    gl = num(telem, "g_load", 0.0)
    last_g_thr = mem.get("last_g_thr", 0.0)
    g_drag = max(0.0, gl - last_g_thr)
    g_avail = max(0.0, G_SOFT - g_drag)
    a_cap = min(11.8, g_avail) * G0
    a_cmd = eng * f1 * thr / m
    if a_cmd <= a_cap:
        return [eng, thr]
    if a_cap <= 0.5 * G0:
        return [eng, 0.0]
    thr_new = a_cap * m / max(1.0, eng * f1)
    if thr_new >= 0.32:
        return [eng, clamp(thr_new, 0.32, thr)]
    if eng > 1:
        eng_new = int(clamp(floor(a_cap * m / max(1.0, f1 * 0.35)), 1, n))
        thr_e = a_cap * m / max(1.0, eng_new * f1)
        if thr_e < 0.32:
            if eng_new > 1:
                eng_new = eng_new - 1
                thr_e = a_cap * m / max(1.0, eng_new * f1)
            else:
                return [1, 0.0]
        return [eng_new, clamp(thr_e, 0.32, 1.0)]
    return [1, 0.0]


def step(telem, mem):
    alt = num(telem, "alt_m", 0.0)
    vr = num(telem, "v_radial_ms", 0.0)
    vh = num(telem, "v_rel_tangential_ms", 0.0)
    vs = num(telem, "v_surface_ms", hypot(vr, vh))
    q = num(telem, "dyn_pressure_pa", 0.0)
    g = max(0.1, num(telem, "local_g_ms2", G0))
    m = max(1.0, num(telem, "mass_t", 1.0) * 1000.0)
    f1 = num(telem, "single_engine_thrust_kn", 0.0) * 1000.0
    n = max(1, int(num(telem, "engine_count", 1)))
    fuel = num(telem, "stage_fuel_t", 0.0)
    dr = num(telem, "downrange_m", 100000.0)
    if mem.get("mode") == None:
        mem["mode"] = "coast"
        mem["last_g_thr"] = 0.0
    p_retro = retro_pitch(telem)
    cmd = {"throttle": 0.0, "pitch_deg": p_retro}

    # Mass-scaled engine counts: handles both near-empty (10% fuel) and fully-fuelled (100%) boosters
    eng_gmax = int(clamp(floor(G_CMD * G0 * m / max(1.0, f1)), 1, n))
    eng_entry = int(clamp(ceil(ENTRY_ACCEL * m / max(1.0, f1)), min(ENTRY_ENGINES, n, eng_gmax), eng_gmax))
    eng_land = int(clamp(ceil(LAND_TW * g * m / max(1.0, f1)), min(LAND_ENGINES, n), n))

    # Estimate predicted downrange for ASDS corridor protection
    t_fall = max(1.0, (vr + sqrt(max(0.0, vr * vr + 2.0 * g * max(alt, 0.0)))) / g)
    dr_pred = dr + vh * t_fall * 0.62
    overshoot_risk = (dr > 520000.0 or dr_pred > ASDS_MAX_M - 55000.0) and vh > 120.0
    v_entry_end = 460.0 if overshoot_risk else ENTRY_V_END

    if mem["mode"] == "coast":
        if vr < 0.0 and alt < ENTRY_ALT_HI and alt > ENTRY_ALT_LO and (vs > v_entry_end or q > Q_GUARD * Q_LIMIT):
            mem["mode"] = "entry"
        elif vr < 0.0 and alt <= ENTRY_ALT_LO:
            mem["mode"] = "descend"

    if mem["mode"] == "entry":
        eng = eng_entry
        thr = 1.0
        if overshoot_risk and alt > 24000.0 and abs(vr) > 50.0:
            cmd["pitch_deg"] = clamp(p_retro + (8.0 if vh > 0.0 else -8.0), -180.0, 180.0)
        adj = cap_g_load(telem, mem, eng, thr, f1, m, n)
        eng = adj[0]
        thr = adj[1]
        cmd["throttle"] = thr
        cmd["active_engines"] = eng
        if (vs <= v_entry_end and q < Q_CLEAR * Q_LIMIT) or (alt <= ENTRY_ALT_LO and q < Q_CLEAR * Q_LIMIT) or fuel < 0.5:
            mem["mode"] = "descend"
            cmd["throttle"] = 0.0

    if mem["mode"] == "descend":
        eng = eng_land
        s_retro = max(0.35, abs(sin(radians(p_retro))))
        a_net = eng * f1 * s_retro / m - g
        if a_net <= 0.5 and eng < n:
            eng = n
            a_net = eng * f1 * s_retro / m - g
        if a_net > 0.5:
            d_stop = vs * vs / (2.0 * a_net) * LAND_MARGIN + 30.0
            if alt <= d_stop:
                mem["mode"] = "land"
        elif vr < -5.0:
            a_vert = max(0.5, eng * f1 / m - g)
            if alt <= vs * vs / (2.0 * a_vert) * 1.6 + 40.0:
                mem["mode"] = "land"
        if alt < 2.0:
            mem["mode"] = "land"

    if mem["mode"] == "land":
        eng = eng_land
        s_est = max(0.35, abs(sin(radians(p_retro))))
        if eng * f1 * s_est / m - g < 2.0 and eng < n:
            eng = n
        a1 = f1 * max(0.8, s_est) / m - g
        # The game samples the end of each 0.5 s step. Near contact, switching back
        # to three engines can put all three below the throttle floor for a whole step.
        if a1 > 0.4 and vs < 25.0 and (vs * vs / (2.0 * a1) < 0.55 * max(alt, 0.1) or (alt < 1.5 and vs < 3.0)):
            eng = 1
        a_thr_max = max(0.5, eng * f1 / m)
        a_net = max(0.3, a_thr_max * s_est - g)
        v_curve = sqrt(max(0.0, 2.0 * 0.6 * a_net * max(0.0, alt)))
        v_tgt = -max(TOUCH_V, min(v_curve, TERM_SLOPE * max(0.0, alt) + TOUCH_V))
        # Exact kinematic feedforward deceleration eliminates proportional tracking lag
        a_kin = 0.0
        if alt > 1.5 and vr < -TOUCH_V:
            a_kin = min(a_net * 0.95, (vr * vr - TOUCH_V * TOUCH_V) / (2.0 * max(alt - 1.0, 1.5)))
        a_v = max(0.0, g + a_kin - 2.0 * (vr - v_tgt))
        # ZEM-ZEV horizontal velocity nulling
        tgo = max(1.2, 2.0 * max(alt, 1.0) / max(2.0, abs(vr) + TOUCH_V))
        if alt < TERM_ALT:
            a_h = -clamp(2.2 * vh / tgo, -a_thr_max * 0.45, a_thr_max * 0.45)
            p_raw = degrees(atan2(max(a_v, 0.5 * g), a_h))
            tilt_lim = 20.0
            if alt < 15.0:
                tilt_lim = 10.0
            if alt < 4.0:
                tilt_lim = 5.0
            p = clamp(p_raw, 90.0 - tilt_lim, 90.0 + tilt_lim)
            cmd["pitch_deg"] = p
            s = max(0.5, sin(radians(p)))
            thr = a_v * m / max(1.0, eng * f1 * s)
        else:
            a_h = -clamp(1.8 * vh / tgo, -a_thr_max * 0.85, a_thr_max * 0.85)
            p = degrees(atan2(max(a_v, 0.2), a_h))
            cmd["pitch_deg"] = clamp(p, -180.0, 180.0)
            a_tot = hypot(a_v, a_h)
            thr = a_tot * m / max(1.0, eng * f1)
        if thr < 0.20:
            thr = 0.0
        else:
            thr = clamp(thr, 0.32, 1.0)
        adj = cap_g_load(telem, mem, eng, thr, f1, m, n)
        eng = adj[0]
        thr = adj[1]
        if fuel <= 0.0 or (alt <= 0.3 and vr > -0.3):
            thr = 0.0
        cmd["throttle"] = thr
        cmd["active_engines"] = eng

    # Dynamic-pressure hysteresis guard (overrides above 1 km): brake at <= G_CMD while Q nears 72 kPa
    if vr < 0.0 and fuel > 0.3 and alt > 1000.0:
        if q > Q_GUARD * Q_LIMIT or (mem.get("qguard") == 1 and q > Q_CLEAR * Q_LIMIT):
            mem["qguard"] = 1
            adj = cap_g_load(telem, mem, eng_gmax, 1.0, f1, m, n)
            cmd["active_engines"] = adj[0]
            cmd["throttle"] = adj[1]
            cmd["pitch_deg"] = p_retro
        else:
            mem["qguard"] = 0

    used_eng = cmd.get("active_engines", 1)
    mem["last_g_thr"] = (used_eng * f1 * cmd["throttle"] / m) / G0
    return cmd
