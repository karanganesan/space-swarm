"""Albion ascent GNC (FlightPhase: ascent) - onboard VM program, def step(telem, mem).

Status: UNQUALIFIED (lint + decision-level tests only; never flown).

Modes
  rise      vertical until v_air > KICK_SPEED (and clear of the pad)
  kick      fixed pitch-over to 90 - KICK_DEG; leaves when the air-relative flight path follows
            (or after KICK_TIMEOUT seconds)
  gravity   lofted gravity turn: pitch = max(air-relative flight path angle, altitude floor
            90 * (1 - sqrt(alt / FLOOR_ALT))), with angle of attack capped so q*sin(aoa) <= AOA_Q_FRAC *
            max_q_limit; throttle backs off above Q_SOFT * max_q_limit (Max-Q RUD envelope)
  coast_sep MECO with S1_RESERVE of Stage-1 propellant left for booster recovery, stage_sep, 3 s coast
  closed    Stage-2 closed-loop guidance: two-point linear-acceleration law that nulls radial velocity
            at the target altitude when the horizontal deficit to circular speed is burned off; if that
            altitude is out of reach before circular speed, it re-targets the arc's natural apex
            (never below PERI_FLOOR + 25 km)
  seco      explicit throttle 0.0 (the server has no auto-SECO) once periapsis >= PERI_SECO_FRAC * h_goal

All telemetry reads use .get with safe defaults so a missing key can never raise in the VM.
"""
import math

KICK_SPEED = 60.0
KICK_DEG = 5.0
KICK_TIME = 8.0
KICK_TIMEOUT = 30.0
FLOOR_ALT = 80000.0
AOA_Q_FRAC = 0.18
Q_SOFT = 0.78
S1_RESERVE = 0.12
FAIRING_ALT = 115000.0
ALT_MIN = 160000.0
ALT_MAX = 420000.0
ALT_DEFAULT = 220000.0
PERI_SECO_FRAC = 0.93
PERI_FLOOR = 150000.0
APO_CAP_FRAC = 2.5
G0 = 9.80665


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def orbit_elems(telem):
    mu = num(telem, "body_mu_m3_s2", 3.986004418e14)
    R = num(telem, "body_radius_m", 6371000.0)
    r = num(telem, "r_m", R)
    vr = num(telem, "v_radial_ms", 0.0)
    vt = num(telem, "v_tangential_ms", 0.0)
    E = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    e = sqrt(max(0.0, 1.0 + 2.0 * E * h * h / (mu * mu)))
    if E >= 0.0:
        return [1.0e12, -R, e]
    a = -mu / (2.0 * E)
    return [a * (1.0 + e) - R, a * (1.0 - e) - R, e]


def air_fpa_deg(telem):
    if num(telem, "v_air_ms", 0.0) < 15.0:
        return 90.0
    return degrees(atan2(num(telem, "v_radial_ms", 0.0), num(telem, "v_rel_tangential_ms", 0.0)))


def lofted_pitch(telem, alt):
    fpa = air_fpa_deg(telem)
    floor = 90.0 * (1.0 - sqrt(clamp(alt / FLOOR_ALT, 0.0, 1.0)))
    p = max(fpa, floor)
    q = num(telem, "dyn_pressure_pa", 0.0)
    if q > 1000.0:
        lim = num(telem, "max_q_limit_pa", 52000.0)
        amax = degrees(asin(clamp(AOA_Q_FRAC * lim / q, 0.0, 1.0)))
        p = clamp(p, fpa - amax, fpa + amax)
    return p


def q_throttle(telem):
    lim = num(telem, "max_q_limit_pa", 52000.0)
    q = num(telem, "dyn_pressure_pa", 0.0)
    soft = Q_SOFT * lim
    if q <= soft:
        return 1.0
    return clamp(1.0 - (q - soft) / (0.15 * lim), 0.45, 1.0)


def closed_loop_pitch(telem, h_t, mem):
    mu = num(telem, "body_mu_m3_s2", 3.986004418e14)
    R = num(telem, "body_radius_m", 6371000.0)
    r = num(telem, "r_m", R)
    vr = num(telem, "v_radial_ms", 0.0)
    vt = num(telem, "v_tangential_ms", 0.0)
    m = num(telem, "mass_t", 1.0) * 1000.0
    F = num(telem, "max_thrust_kn", 0.0) * 1000.0
    if F <= 0.0 or m <= 0.0:
        return 0.0
    a_thr = F / m
    ve = max(1.0, num(telem, "isp_eff_s", 300.0) * G0)
    h = r - R
    v_circ = sqrt(mu / (R + h_t))
    dv_h = max(0.0, v_circ - vt)
    tgo = m * ve / F * (1.0 - exp(-dv_h / ve))
    tgo = max(tgo, 8.0)
    a_r = (6.0 * (h_t - h) - 4.0 * vr * tgo) / (tgo * tgo)
    h_goal = h_t
    if abs(a_r) > 0.5 * a_thr:
        # target altitude not reachable before circular speed: insert where the arc naturally tops out
        h_goal = clamp(h + 0.5 * vr * tgo, PERI_FLOOR + 25000.0, h_t)
        a_r = (6.0 * (h_goal - h) - 4.0 * vr * tgo) / (tgo * tgo)
    mem["h_goal"] = h_goal
    need = a_r + mu / (r * r) - vt * vt / r
    s = clamp(need / a_thr, -0.6, 0.9)
    return degrees(asin(s))


def step(telem, mem):
    t = num(telem, "t", 0.0)
    alt = num(telem, "alt_m", 0.0)
    stage = num(telem, "stage_idx", 0)
    fuel = num(telem, "stage_fuel_t", 0.0)
    if mem.get("mode") == None:
        mem["mode"] = "rise"
        mem["s1_cap"] = max(fuel, 0.001)
        mem["t_kick"] = 0.0
        mem["t_sep"] = 0.0
        mem["h_t"] = clamp(num(telem, "target_alt_m", ALT_DEFAULT), ALT_MIN, ALT_MAX)
    mode = mem["mode"]
    h_t = mem["h_t"]
    cmd = {"throttle": 1.0, "pitch_deg": 90.0}

    if mode == "rise":
        if num(telem, "v_air_ms", 0.0) > KICK_SPEED and alt > 100.0:
            mem["mode"] = "kick"
            mem["t_kick"] = t
    elif mode == "kick":
        cmd["pitch_deg"] = 90.0 - KICK_DEG
        cmd["throttle"] = q_throttle(telem)
        dt_kick = t - mem["t_kick"]
        if (dt_kick > KICK_TIME and air_fpa_deg(telem) < 90.0 - KICK_DEG + 0.5) or dt_kick > KICK_TIMEOUT:
            mem["mode"] = "gravity"
    elif mode == "gravity":
        cmd["pitch_deg"] = clamp(lofted_pitch(telem, alt), 2.0, 90.0 - KICK_DEG)
        cmd["throttle"] = q_throttle(telem)
        if stage == 0 and fuel <= S1_RESERVE * mem["s1_cap"]:
            mem["mode"] = "coast_sep"
            mem["t_sep"] = t
            cmd["throttle"] = 0.0
            cmd["stage_sep"] = True
        elif stage > 0:
            mem["mode"] = "closed"
    elif mode == "coast_sep":
        cmd["throttle"] = 0.0
        cmd["pitch_deg"] = clamp(air_fpa_deg(telem), 0.0, 90.0)
        if stage == 0:
            cmd["stage_sep"] = True
        if t - mem["t_sep"] >= 3.0 and stage > 0:
            mem["mode"] = "closed"
    elif mode == "closed":
        el = orbit_elems(telem)
        apo = el[0]
        peri = el[1]
        h_goal = mem.get("h_goal", h_t)
        if peri >= max(PERI_FLOOR + 10000.0, PERI_SECO_FRAC * h_goal) and el[2] < 0.1:
            mem["mode"] = "seco"
            cmd["throttle"] = 0.0
            cmd["pitch_deg"] = 0.0
        elif fuel < 0.05:
            cmd["throttle"] = 0.0
            cmd["pitch_deg"] = 0.0
        else:
            p = closed_loop_pitch(telem, h_t, mem)
            if alt < 60000.0:
                p = max(p, air_fpa_deg(telem) - 5.0)
            if apo > APO_CAP_FRAC * h_t and apo < 1.0e11:
                p = min(p, 0.0)
            cmd["pitch_deg"] = clamp(p, -30.0, 85.0)
            cmd["throttle"] = 1.0
            if num(telem, "dyn_pressure_pa", 0.0) > 2000.0:
                cmd["throttle"] = q_throttle(telem)
    else:
        cmd["throttle"] = 0.0
        cmd["pitch_deg"] = 0.0

    if num(telem, "fairing_attached", False) and alt > FAIRING_ALT:
        cmd["fairing_jettison"] = True
    return cmd
