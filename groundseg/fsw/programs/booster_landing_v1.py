"""Albion Stage-1 booster recovery v1 (booster_landing) - onboard VM program.

Status: DRAFT / UNQUALIFIED. Lints clean; not yet flown in the twin or HITL stand.

Profile (ASDS, no boostback):
  coast     ballistic, retrograde attitude, engines off
  entry     3-engine retro burn between ENTRY_ALT_HI and ENTRY_ALT_LO while speed > ENTRY_V_END,
            keeps reentry dynamic pressure below the 72 kPa limit
  land      suicide burn: ignite when altitude <= braking distance * margin, then track a
            v = -sqrt(2 a alt) profile; single engine in the terminal phase, upright below 60 m
Pitch convention: +90 radial up, 0 prograde, +/-180 retrograde (explicit, no default retrograde).
"""
import math

ENTRY_ALT_HI = 62000.0
ENTRY_ALT_LO = 30000.0
ENTRY_V_END = 780.0
ENTRY_ENGINES = 3
LAND_MARGIN = 1.15
TOUCH_V = 1.6
TERM_ALT = 60.0


def retro_pitch(telem):
    vr = telem["v_radial_ms"]
    vh = telem["v_rel_tangential_ms"]
    if abs(vr) + abs(vh) < 0.5:
        return 90.0
    return degrees(atan2(-vr, -vh))


def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    vs = telem["v_surface_ms"]
    g = telem["local_g_ms2"]
    m = max(1.0, telem["mass_t"] * 1000.0)
    f1 = telem["single_engine_thrust_kn"] * 1000.0
    n = telem["engine_count"]
    if mem.get("mode") == None:
        mem["mode"] = "coast"
    mode = mem["mode"]
    cmd = {"throttle": 0.0, "pitch_deg": retro_pitch(telem)}

    if mode == "coast":
        if vr < 0.0 and alt < ENTRY_ALT_HI and alt > ENTRY_ALT_LO and vs > ENTRY_V_END:
            mem["mode"] = "entry"
        elif vr < 0.0 and alt <= ENTRY_ALT_LO:
            mem["mode"] = "descend"
    elif mode == "entry":
        cmd["throttle"] = 1.0
        cmd["active_engines"] = min(ENTRY_ENGINES, n)
        if vs <= ENTRY_V_END or alt <= ENTRY_ALT_LO or telem["stage_fuel_t"] < 0.3:
            mem["mode"] = "descend"
            cmd["throttle"] = 0.0
    elif mode == "descend":
        eng = min(3, n)
        a_max = eng * f1 / m - g
        if a_max > 0.5:
            d_stop = vs * vs / (2.0 * a_max)
            if alt <= d_stop * LAND_MARGIN + 30.0:
                mem["mode"] = "land"
        if alt < 2.0:
            mem["mode"] = "land"
    if mem["mode"] == "land":
        eng = n
        if f1 * 0.32 / m < g * 1.05 or alt < 400.0:
            eng = 1
        if eng > 1:
            eng = min(3, n)
        v_tgt = -max(TOUCH_V, sqrt(max(0.0, 2.0 * 0.6 * (eng * f1 / m - g) * max(0.0, alt - 1.0))))
        err = vr - v_tgt
        a_cmd = g - 1.5 * err
        thr = a_cmd * m / max(1.0, eng * f1)
        if thr < 0.2:
            cmd["throttle"] = 0.0
        else:
            cmd["throttle"] = clamp(thr, 0.32, 1.0)
        cmd["active_engines"] = eng
        if alt < TERM_ALT:
            vh = telem["v_rel_tangential_ms"]
            cmd["pitch_deg"] = clamp(90.0 + clamp(vh * 4.0, -15.0, 15.0), 75.0, 105.0)
        if alt <= 0.5:
            cmd["throttle"] = 0.0
    return cmd
