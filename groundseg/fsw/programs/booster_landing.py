"""Albion Stage-1 booster recovery (FlightPhase: booster_landing) - onboard VM program.

Status: UNQUALIFIED (lint + decision-level tests only; never flown).

Profile (ASDS drone-ship corridor 20..680 km downrange, no boostback):
  coast     engines off, retrograde attitude
  entry     ENTRY_ENGINES retro burn inside [ENTRY_ALT_LO, ENTRY_ALT_HI] while speed > ENTRY_V_END,
            keeping reentry dynamic pressure under the 72 kPa limit
  descend   wait for the braking-distance ignition point
  land      suicide burn tracking v = -sqrt(2 * 0.6 * a_net * alt); drops to one engine only once that
            engine alone can stop within 60% of the altitude left (min throttle 0.32 per engine makes a
            3-engine hover impossible), upright and nulling horizontal speed below TERM_ALT
Pitch: +90 radial up, 0 prograde, +/-180 retrograde. Omitted pitch would hold +90, so it is always set.
"""
import math

ENTRY_ALT_HI = 62000.0
ENTRY_ALT_LO = 30000.0
ENTRY_V_END = 780.0
ENTRY_ENGINES = 3
LAND_ENGINES = 3
LAND_MARGIN = 1.15
TOUCH_V = 1.6
TERM_ALT = 60.0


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


def step(telem, mem):
    alt = num(telem, "alt_m", 0.0)
    vr = num(telem, "v_radial_ms", 0.0)
    vh = num(telem, "v_rel_tangential_ms", 0.0)
    vs = num(telem, "v_surface_ms", abs(vr))
    g = num(telem, "local_g_ms2", 9.80665)
    m = max(1.0, num(telem, "mass_t", 1.0) * 1000.0)
    f1 = num(telem, "single_engine_thrust_kn", 0.0) * 1000.0
    n = max(1, int(num(telem, "engine_count", 1)))
    fuel = num(telem, "stage_fuel_t", 0.0)
    if mem.get("mode") == None:
        mem["mode"] = "coast"
    cmd = {"throttle": 0.0, "pitch_deg": retro_pitch(telem)}

    if mem["mode"] == "coast":
        if vr < 0.0 and alt < ENTRY_ALT_HI and alt > ENTRY_ALT_LO and vs > ENTRY_V_END:
            mem["mode"] = "entry"
        elif vr < 0.0 and alt <= ENTRY_ALT_LO:
            mem["mode"] = "descend"
    if mem["mode"] == "entry":
        cmd["throttle"] = 1.0
        cmd["active_engines"] = min(ENTRY_ENGINES, n)
        if vs <= ENTRY_V_END or alt <= ENTRY_ALT_LO or fuel < 0.3:
            mem["mode"] = "descend"
            cmd["throttle"] = 0.0
    if mem["mode"] == "descend":
        eng = min(LAND_ENGINES, n)
        a_net = eng * f1 / m - g
        if a_net > 0.5:
            if alt <= vs * vs / (2.0 * a_net) * LAND_MARGIN + 30.0:
                mem["mode"] = "land"
        if alt < 2.0:
            mem["mode"] = "land"
    if mem["mode"] == "land":
        eng = min(LAND_ENGINES, n)
        a1 = f1 / m - g
        # drop to one engine only once a single engine can stop within the altitude left
        if a1 > 0.3 and vs * vs / (2.0 * a1) < 0.6 * max(alt, 0.1):
            eng = 1
        a_net = max(0.2, eng * f1 / m - g)
        v_tgt = -max(TOUCH_V, sqrt(max(0.0, 2.0 * 0.6 * a_net * max(0.0, alt - 1.0))))
        a_cmd = g - 1.5 * (vr - v_tgt)
        s = 1.0
        if alt < TERM_ALT:
            p = clamp(90.0 + clamp(vh * 4.0, -15.0, 15.0), 75.0, 105.0)
            cmd["pitch_deg"] = p
            s = max(0.5, sin(radians(p)))
        else:
            s = max(0.3, abs(sin(radians(cmd["pitch_deg"]))))
        thr = a_cmd * m / max(1.0, eng * f1 * s)
        if thr < 0.2:
            thr = 0.0
        else:
            thr = clamp(thr, 0.32, 1.0)
        if alt <= 0.5 or fuel <= 0.0:
            thr = 0.0
        cmd["throttle"] = thr
        cmd["active_engines"] = eng
    return cmd
