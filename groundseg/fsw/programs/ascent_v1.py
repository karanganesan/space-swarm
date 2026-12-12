"""Albion ascent GNC v1 - onboard VM program (def step(telem, mem)).

Status: DRAFT / UNQUALIFIED. Lints clean against the VM grammar but has not been flown in the
local twin or on the HITL stand. Do not bind for a live launch until qualified.

Guidance:
  rise      vertical until v_air > KICK_SPEED
  kick      pitch over by KICK_DEG for KICK_TIME seconds
  gravity   pitch = air-relative flight path angle (zero AoA), throttle-down above Q_SOFT * max_q_limit
  meco      cut Stage 1 leaving S1_RESERVE of its propellant for booster recovery, separate
  closed    Stage 2 closed-loop guidance: null radial velocity at the target altitude by the time the
            horizontal deficit to circular speed is burned off (linear-acceleration two-point rule)
  seco      explicit throttle 0.0 once periapsis clears PERI_SECO_FRAC * target (and >= PERI_FLOOR)
"""
import math

KICK_SPEED = 60.0
KICK_DEG = 5.0
KICK_TIME = 8.0
Q_SOFT = 0.78
S1_RESERVE = 0.12
FAIRING_ALT = 115000.0
ALT_MIN = 160000.0
ALT_MAX = 420000.0
PERI_SECO_FRAC = 0.93
PERI_FLOOR = 150000.0
G0 = 9.80665


def orbit_elems(telem):
    mu = telem["body_mu_m3_s2"]
    r = telem["r_m"]
    R = telem["body_radius_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    E = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    e = sqrt(max(0.0, 1.0 + 2.0 * E * h * h / (mu * mu)))
    if E >= 0.0:
        return [1.0e12, -R, e]
    a = -mu / (2.0 * E)
    return [a * (1.0 + e) - R, a * (1.0 - e) - R, e]


def air_fpa_deg(telem):
    vr = telem["v_radial_ms"]
    vh = telem["v_rel_tangential_ms"]
    if telem["v_air_ms"] < 15.0:
        return 90.0
    return degrees(atan2(vr, vh))


def q_throttle(telem):
    lim = telem["max_q_limit_pa"]
    q = telem["dyn_pressure_pa"]
    soft = Q_SOFT * lim
    if q <= soft:
        return 1.0
    return clamp(1.0 - (q - soft) / (0.15 * lim), 0.45, 1.0)


def closed_loop_pitch(telem, h_t):
    mu = telem["body_mu_m3_s2"]
    r = telem["r_m"]
    R = telem["body_radius_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    m = telem["mass_t"] * 1000.0
    F = telem["max_thrust_kn"] * 1000.0
    if F <= 0.0 or m <= 0.0:
        return 0.0
    a_thr = F / m
    ve = max(1.0, telem["isp_eff_s"] * G0)
    v_circ = sqrt(mu / (R + h_t))
    dv_h = max(0.0, v_circ - vt)
    tgo = m * ve / F * (1.0 - exp(-dv_h / ve))
    tgo = max(tgo, 8.0)
    dh = h_t - (r - R)
    a_r = (6.0 * dh - 4.0 * vr * tgo) / (tgo * tgo)
    need = a_r + mu / (r * r) - vt * vt / r
    s = clamp(need / a_thr, -0.6, 0.9)
    return degrees(asin(s))


def step(telem, mem):
    t = telem["t"]
    if mem.get("mode") == None:
        mem["mode"] = "rise"
        mem["s1_cap"] = telem["stage_fuel_t"]
        mem["t_kick"] = 0.0
        mem["pitch"] = 90.0
        mem["h_t"] = clamp(telem["target_alt_m"], ALT_MIN, ALT_MAX)
    mode = mem["mode"]
    h_t = mem["h_t"]
    cmd = {"throttle": 1.0, "pitch_deg": 90.0}

    if mode == "rise":
        if telem["v_air_ms"] > KICK_SPEED and telem["alt_m"] > 100.0:
            mem["mode"] = "kick"
            mem["t_kick"] = t
        cmd["pitch_deg"] = 90.0
    elif mode == "kick":
        cmd["pitch_deg"] = 90.0 - KICK_DEG
        cmd["throttle"] = q_throttle(telem)
        if t - mem["t_kick"] > KICK_TIME and air_fpa_deg(telem) < 90.0 - KICK_DEG + 0.5:
            mem["mode"] = "gravity"
    elif mode == "gravity":
        fpa = air_fpa_deg(telem)
        cmd["pitch_deg"] = clamp(fpa, 2.0, 90.0 - KICK_DEG)
        cmd["throttle"] = q_throttle(telem)
        if telem["stage_idx"] == 0 and telem["stage_fuel_t"] <= S1_RESERVE * mem["s1_cap"]:
            mem["mode"] = "coast_sep"
            mem["t_sep"] = t
            cmd["throttle"] = 0.0
            cmd["stage_sep"] = True
        elif telem["stage_idx"] > 0:
            mem["mode"] = "closed"
    elif mode == "coast_sep":
        cmd["throttle"] = 0.0
        cmd["pitch_deg"] = clamp(air_fpa_deg(telem), 0.0, 90.0)
        if t - mem["t_sep"] >= 3.0:
            mem["mode"] = "closed"
    elif mode == "closed":
        apo_peri = orbit_elems(telem)
        peri = apo_peri[1]
        if peri >= max(PERI_FLOOR, PERI_SECO_FRAC * h_t) and apo_peri[2] < 0.2:
            mem["mode"] = "seco"
            cmd["throttle"] = 0.0
            cmd["pitch_deg"] = 0.0
        else:
            p = closed_loop_pitch(telem, h_t)
            if telem["alt_m"] < 60000.0:
                p = max(p, air_fpa_deg(telem) - 5.0)
            cmd["pitch_deg"] = clamp(p, -30.0, 85.0)
            cmd["throttle"] = 1.0 if telem["dyn_pressure_pa"] < 2000.0 else q_throttle(telem)
            if telem["stage_fuel_t"] < 0.05:
                cmd["throttle"] = 0.0
    else:
        cmd["throttle"] = 0.0
        cmd["pitch_deg"] = 0.0

    if telem["fairing_attached"] and telem["alt_m"] > FAIRING_ALT:
        cmd["fairing_jettison"] = True
    mem["pitch"] = cmd["pitch_deg"]
    return cmd
