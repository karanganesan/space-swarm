"""Albion ascent GNC (FlightPhase: ascent) - onboard VM program, def step(telem, mem).

Hardened with Falcon 9 / SLS active wind-shear load relief, closed-loop axial G-limiting,
and multi-body guidance (Earth, Moon, Mars, Venus, asteroids).

Modes
  rise      vertical until clear of pad and kick speed reached (airless bodies transition straight
            into closed-loop guidance once safely clear of terrain)
  kick      TWR-scaled pitch-over; leaves when ground-relative FPA follows or after KICK_TIMEOUT
  gravity   gravity turn tracking ground FPA at low Q (prevents headwind weathercocking) and
            blending into true air-relative FPA (v_rel_tangential - wind_shear) at high Q with
            inverse-Q AoA load relief so Q*sin(aoa) stays well below 0.25 * max_q_limit
  coast_sep MECO with S1_RESERVE of Stage-1 propellant for booster recovery, stage_sep, 3 s coast
  closed    Stage-2 closed-loop linear-acceleration guidance with apoapsis cap, G-limiting, and
            body-aware periapsis/apoapsis envelope
  seco      explicit throttle 0.0 once inside the valid orbit envelope (apoapsis < 3.8 * target)
"""
import math

KICK_SPEED = 60.0
KICK_DEG = 3.2
KICK_TIME = 8.0
KICK_TIMEOUT = 30.0
FLOOR_ALT = 80000.0
Q_SOFT = 0.76
Q_HARD = 0.90
S1_RESERVE = 0.12
ALT_DEFAULT = 220000.0
PERI_SECO_FRAC = 0.93
APO_CAP_FRAC = 2.5
APO_SECO_MAX = 3.8
G_LIMIT = 11.5
G0 = 9.80665


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def body_params(telem):
    bid = telem.get("body_id", "")
    if bid == None:
        bid = ""
    R = num(telem, "body_radius_m", 6371000.0)
    p_atm = num(telem, "atm_pressure_pa", -1.0)
    if bid == "venus":
        atm_top = 180000.0
        park = 300000.0
    elif bid == "mars":
        atm_top = 115000.0
        park = 250000.0
    elif bid == "earth" or (bid == "" and R > 5000000.0):
        atm_top = 110000.0
        park = 220000.0
    else:
        atm_top = 0.0
        if p_atm > 1.0:
            atm_top = 110000.0
        park = clamp(R * 0.06, 20000.0, 150000.0)
        if bid == "moon" or bid == "jupiter_io" or bid == "jupiter_europa":
            park = 100000.0
        elif bid == "mercury":
            park = 150000.0
        elif bid == "jupiter_ganymede" or bid == "jupiter_callisto":
            park = 120000.0
        elif bid == "belt_ceres":
            park = 50000.0
        elif bid == "belt_psyche":
            park = 25000.0
    t_alt = num(telem, "target_alt_m", park)
    if atm_top > 0.0:
        min_peri = atm_top + 35000.0
        h_t = clamp(t_alt, atm_top + 45000.0, max(420000.0, t_alt))
    else:
        h_t = max(t_alt, 15000.0)
        min_peri = max(5000.0, 0.45 * h_t)
    return [atm_top, min_peri, h_t]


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


def ground_fpa_deg(telem):
    vr = num(telem, "v_radial_ms", 0.0)
    vrt = num(telem, "v_rel_tangential_ms", 0.0)
    if hypot(vr, vrt) < 15.0:
        return 90.0
    return degrees(atan2(vr, max(0.0, vrt)))


def air_fpa_deg(telem):
    if num(telem, "v_air_ms", 0.0) < 15.0:
        return 90.0
    vr = num(telem, "v_radial_ms", 0.0)
    vt_air = num(telem, "v_rel_tangential_ms", 0.0) - num(telem, "wind_shear_ms", 0.0)
    return degrees(atan2(vr, vt_air))


def load_relief_pitch(telem, pitch):
    q = num(telem, "dyn_pressure_pa", 0.0)
    if q <= 4000.0 or num(telem, "v_air_ms", 0.0) <= 38.0:
        return clamp(pitch, -90.0, 90.0)
    lim = max(1000.0, num(telem, "max_q_limit_pa", 52000.0))
    fpa = air_fpa_deg(telem)
    sin_lim = clamp(0.16 * lim / q, 0.0, 1.0)
    max_aoa = degrees(asin(sin_lim))
    return clamp(clamp(pitch, fpa - max_aoa, fpa + max_aoa), -90.0, 90.0)


def q_throttle(telem):
    lim = max(1000.0, num(telem, "max_q_limit_pa", 52000.0))
    q = num(telem, "dyn_pressure_pa", 0.0)
    soft = Q_SOFT * lim
    if q <= soft:
        return 1.0
    hard = Q_HARD * lim
    if q <= hard:
        return clamp(1.0 - 0.55 * (q - soft) / max(1.0, hard - soft), 0.45, 1.0)
    return clamp(0.45 - 0.13 * (q - hard) / max(1.0, 0.06 * lim), 0.32, 0.45)


def apply_g_limit(telem, cmd):
    thr = cmd["throttle"]
    if thr <= 0.0:
        return
    n = max(1, int(num(telem, "engine_count", 1)))
    cur_eng = cmd.get("active_engines", n)
    fmax_all = num(telem, "max_thrust_kn", 0.0) * 1000.0
    f1 = num(telem, "single_engine_thrust_kn", 0.0) * 1000.0
    if fmax_all <= 0.0:
        fmax_all = n * f1
    if f1 <= 0.0:
        f1 = fmax_all / n
    fmax = cur_eng * f1 if cur_eng < n else fmax_all
    m = max(1.0, num(telem, "mass_t", 1.0) * 1000.0)
    if fmax <= 0.0:
        return
    g_cap = G_LIMIT
    gl = num(telem, "g_load", 0.0)
    if gl > G_LIMIT:
        g_cap = max(8.0, G_LIMIT - (gl - G_LIMIT) * 0.8)
    f_cap = g_cap * G0 * m
    if fmax * thr <= f_cap:
        return
    thr_need = f_cap / fmax
    if thr_need >= 0.32:
        cmd["throttle"] = clamp(thr_need, 0.32, thr)
    elif cur_eng > 1 and f1 > 0.0:
        eng = int(clamp(floor(f_cap / max(1.0, f1 * 0.35)), 1, cur_eng))
        thr_e = f_cap / max(1.0, eng * f1)
        if thr_e < 0.32:
            if eng > 1:
                eng = eng - 1
                thr_e = f_cap / max(1.0, eng * f1)
            elif eng * f1 * 0.32 > 12.4 * G0 * m:
                thr_e = 0.0
        cmd["active_engines"] = eng
        if thr_e <= 0.0:
            cmd["throttle"] = 0.0
        else:
            cmd["throttle"] = clamp(thr_e, 0.32, 1.0)
    else:
        if fmax * 0.32 > 12.4 * G0 * m:
            cmd["throttle"] = 0.0
        else:
            cmd["throttle"] = 0.32


def kick_angle(telem):
    m = max(1.0, num(telem, "mass_t", 1.0) * 1000.0)
    g = max(0.1, num(telem, "local_g_ms2", num(telem, "body_g_ms2", G0)))
    fmax = num(telem, "max_thrust_kn", 0.0) * 1000.0
    if fmax <= 0.0:
        return KICK_DEG
    twr = fmax / (m * g)
    return clamp(3.0 + 4.5 * (twr - 1.22), 2.2, 10.0)


def closed_loop_pitch(telem, h_t, min_peri, mem):
    mu = num(telem, "body_mu_m3_s2", 3.986004418e14)
    R = num(telem, "body_radius_m", 6371000.0)
    r = num(telem, "r_m", R)
    vr = num(telem, "v_radial_ms", 0.0)
    vt = num(telem, "v_tangential_ms", 0.0)
    m = num(telem, "mass_t", 1.0) * 1000.0
    F = num(telem, "max_thrust_kn", 0.0) * 1000.0
    if F <= 0.0 or m <= 0.0:
        return 0.0
    a_thr = min(F / m, G_LIMIT * G0)
    ve = max(1.0, num(telem, "isp_eff_s", 300.0) * G0)
    h = r - R
    v_circ = sqrt(mu / (R + h_t))
    dv_h = max(0.0, v_circ - vt)
    tgo = m * ve / max(1.0, a_thr * m) * (1.0 - exp(-dv_h / ve))
    tgo = max(tgo, 8.0)
    a_r = (6.0 * (h_t - h) - 4.0 * vr * tgo) / (tgo * tgo)
    h_goal = h_t
    peri_margin = min(30000.0, max(3000.0, 0.25 * (h_t - min_peri)))
    if abs(a_r) > 0.5 * a_thr:
        h_goal = clamp(h + 0.5 * vr * tgo, min_peri + peri_margin, h_t)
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
    bp = body_params(telem)
    atm_top = bp[0]
    min_peri = bp[1]
    if mem.get("mode") == None:
        mem["mode"] = "rise"
        mem["s1_cap"] = max(fuel, 0.001)
        mem["t_kick"] = 0.0
        mem["t_sep"] = 0.0
        mem["h_t"] = bp[2]
        mem["kick_deg"] = kick_angle(telem)
        mem["sep_tried"] = 0
    mode = mem["mode"]
    h_t = mem.get("h_t", bp[2])
    kdeg = mem.get("kick_deg", KICK_DEG)
    cmd = {"throttle": 1.0, "pitch_deg": 90.0}

    if mode == "rise":
        if atm_top <= 0.0:
            if alt > 500.0 or num(telem, "v_radial_ms", 0.0) > 25.0:
                mem["mode"] = "closed"
                mode = "closed"
        else:
            if num(telem, "v_air_ms", 0.0) > KICK_SPEED and alt > 100.0:
                mem["mode"] = "kick"
                mem["t_kick"] = t
                mem["kick_deg"] = kick_angle(telem)
    if mode == "kick":
        kdeg = mem.get("kick_deg", KICK_DEG)
        cmd["pitch_deg"] = load_relief_pitch(telem, 90.0 - kdeg)
        cmd["throttle"] = q_throttle(telem)
        dt_kick = t - mem.get("t_kick", 0.0)
        if (dt_kick > KICK_TIME and ground_fpa_deg(telem) < 90.0 - kdeg + 0.5) or dt_kick > KICK_TIMEOUT:
            mem["mode"] = "gravity"
    elif mode == "gravity":
        gfpa = ground_fpa_deg(telem)
        afpa = air_fpa_deg(telem)
        q = num(telem, "dyn_pressure_pa", 0.0)
        # Track ground FPA at low Q to prevent headwind weathercocking; blend to air FPA at high Q
        w_air = clamp((q - 16000.0) / 18000.0, 0.0, 1.0)
        p_nom = (1.0 - w_air) * gfpa + w_air * afpa
        # Lofted altitude floor 90*(1-sqrt(alt/FLOOR_ALT)) keeps nose clear of dense air (capped by load relief at high Q)
        if atm_top > 0.0 and alt < FLOOR_ALT:
            p_floor = 90.0 * (1.0 - sqrt(clamp(alt / FLOOR_ALT, 0.0, 1.0)))
            p_nom = max(p_nom, p_floor)
        cmd["pitch_deg"] = load_relief_pitch(telem, clamp(p_nom, 2.0, 89.5))
        cmd["throttle"] = q_throttle(telem)
        if stage == 0 and fuel <= S1_RESERVE * mem.get("s1_cap", 0.001):
            mem["mode"] = "coast_sep"
            mem["t_sep"] = t
            cmd["throttle"] = 0.0
            cmd["stage_sep"] = True
        elif stage > 0:
            mem["mode"] = "closed"
    elif mode == "coast_sep":
        cmd["throttle"] = 0.0
        cmd["pitch_deg"] = load_relief_pitch(telem, clamp(ground_fpa_deg(telem), 0.0, 90.0))
        if stage == 0:
            cmd["stage_sep"] = True
        dt_sep = t - mem.get("t_sep", 0.0)
        if dt_sep >= 3.0 and stage > 0:
            mem["mode"] = "closed"
        elif dt_sep >= 5.0 and stage == 0:
            mem["mode"] = "closed"
            mem["sep_tried"] = 1
    elif mode == "closed":
        el = orbit_elems(telem)
        apo = el[0]
        peri = el[1]
        ecc = el[2]
        h_goal = mem.get("h_goal", h_t)
        peri_buf = min(10000.0, max(1500.0, 0.15 * (h_t - min_peri)))
        peri_seco = max(min_peri + peri_buf, PERI_SECO_FRAC * h_goal)
        in_env = peri >= min_peri + min(2000.0, 0.05 * min_peri) and ecc < 0.20 and apo > 0.0 and apo < APO_SECO_MAX * h_t
        seco_now = in_env and (peri >= peri_seco or apo >= 3.3 * h_t or fuel < 0.3)
        if seco_now:
            mem["mode"] = "seco"
            cmd["throttle"] = 0.0
            cmd["pitch_deg"] = 0.0
        elif fuel < 0.05:
            if stage == 0 and mem.get("sep_tried", 0) == 0:
                mem["sep_tried"] = 1
                cmd["stage_sep"] = True
            cmd["throttle"] = 0.0
            cmd["pitch_deg"] = 0.0
        else:
            p = closed_loop_pitch(telem, h_t, min_peri, mem)
            if atm_top > 0.0 and alt < 0.55 * atm_top:
                p = max(p, ground_fpa_deg(telem) - 5.0)
            if atm_top <= 0.0 and alt < 2000.0:
                p = max(p, 5.0)
            if apo > APO_CAP_FRAC * h_t and apo < 1.0e11:
                p = min(p, 0.0)
            if apo > 3.2 * h_t and apo < 1.0e11:
                p = min(p, -10.0)
            cmd["pitch_deg"] = load_relief_pitch(telem, clamp(p, -30.0, 85.0))
            cmd["throttle"] = 1.0
            if num(telem, "dyn_pressure_pa", 0.0) > 2000.0:
                cmd["throttle"] = q_throttle(telem)
    elif mode == "seco":
        cmd["throttle"] = 0.0
        cmd["pitch_deg"] = 0.0
    else:
        cmd["pitch_deg"] = load_relief_pitch(telem, 90.0)

    apply_g_limit(telem, cmd)

    fairing_alt = atm_top + 5000.0
    if num(telem, "fairing_attached", False) and alt > fairing_alt and num(telem, "atm_pressure_pa", 0.0) < 1.0:
        cmd["fairing_jettison"] = True
    return cmd
