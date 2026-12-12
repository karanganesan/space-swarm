"""Albion Stage-1 booster recovery (FlightPhase: booster_landing) - onboard VM program.

Status: UNQUALIFIED (lint + decision-level tests only; never flown).

Profile (ASDS drone-ship corridor 20..680 km downrange, no boostback):
  coast     engines off, retrograde attitude
  entry     retro burn inside [ENTRY_ALT_LO, ENTRY_ALT_HI] while speed > ENTRY_V_END, with enough
            engines (>= ENTRY_ENGINES) for ENTRY_ACCEL at the current mass, so a fully fuelled booster
            brakes as hard as a near-empty one
  q-guard   above 1 km, whenever falling with q > Q_GUARD * 72 kPa: retro at full with as many engines
            as keep thrust <= G_CMD g, until q < Q_CLEAR * 72 kPa (overrides every other mode)
  descend   coast until the descent speed meets the planned landing curve, then ignite
  land      two-segment curve: braking on max(LAND_ENGINES, engines for LAND_TW thrust/weight) (v^2 = v1^2 + 2 f a3 (alt - SWITCH_ALT)) down to
            SWITCH_ALT, then one engine (min throttle 0.32/engine: one engine can hover, three cannot)
            on v = min(sqrt(2 f a1 alt), TERM_SLOPE alt + TOUCH_V); stays on three engines if one could
            not stop in time; upright and nulling horizontal speed below TERM_ALT
Pitch: +90 radial up, 0 prograde, +/-180 retrograde. Omitted pitch would hold +90, so it is always set.
"""
import math

ENTRY_ALT_HI = 62000.0
ENTRY_ALT_LO = 30000.0
ENTRY_V_END = 780.0
ENTRY_ENGINES = 3
ENTRY_ACCEL = 25.0
Q_LIMIT = 72000.0
Q_GUARD = 0.75
Q_CLEAR = 0.55
G_CMD = 7.0
LAND_ENGINES = 3
LAND_TW = 2.2
PROFILE_FRAC = 0.6
SWITCH_ALT = 250.0
TERM_SLOPE = 0.3
IGNITE_DV = 5.0
KV = 2.5
TOUCH_V = 1.2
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


def landing_profile(alt, vs, g, m, f1, n):
    """[target descent speed, engines]: LAND_ENGINES braking above SWITCH_ALT, one engine below it
    (one engine at min throttle can hover; three cannot), gentle linear terminal segment."""
    e3 = int(clamp(ceil(LAND_TW * g * m / max(1.0, f1)), min(LAND_ENGINES, n), n))
    a3 = max(0.5, e3 * f1 / m - g)
    a1 = f1 / m - g
    if a1 > 0.3:
        v1 = sqrt(2.0 * PROFILE_FRAC * a1 * SWITCH_ALT)
        if alt > SWITCH_ALT:
            return [sqrt(v1 * v1 + 2.0 * PROFILE_FRAC * a3 * (alt - SWITCH_ALT)), e3]
        v = max(TOUCH_V, min(sqrt(2.0 * PROFILE_FRAC * a1 * alt), TERM_SLOPE * alt + TOUCH_V))
        if vs * vs / (2.0 * a1) > 0.9 * max(alt, 0.1):
            return [v, e3]
        return [v, 1]
    v = max(TOUCH_V, min(sqrt(2.0 * PROFILE_FRAC * a3 * alt), TERM_SLOPE * alt + TOUCH_V))
    return [v, e3]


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

    q = num(telem, "dyn_pressure_pa", 0.0)
    # engines for the entry burn: enough for ENTRY_ACCEL at the current (possibly fully fuelled) mass
    eng_gmax = int(clamp(floor(G_CMD * 9.80665 * m / max(1.0, f1)), 1, n))
    eng_entry = int(clamp(ceil(ENTRY_ACCEL * m / max(1.0, f1)), min(ENTRY_ENGINES, n, eng_gmax), eng_gmax))
    if mem["mode"] == "coast":
        if vr < 0.0 and alt < ENTRY_ALT_HI and alt > ENTRY_ALT_LO and vs > ENTRY_V_END:
            mem["mode"] = "entry"
        elif vr < 0.0 and alt <= ENTRY_ALT_LO:
            mem["mode"] = "descend"
    if mem["mode"] == "entry":
        cmd["throttle"] = 1.0
        cmd["active_engines"] = eng_entry
        if vs <= ENTRY_V_END or alt <= ENTRY_ALT_LO or fuel < 0.3:
            mem["mode"] = "descend"
            cmd["throttle"] = 0.0
    if mem["mode"] == "descend" or mem["mode"] == "land":
        prof = landing_profile(alt, vs, g, m, f1, n)
        v_prof = prof[0]
        eng = int(prof[1])
        if mem["mode"] == "descend":
            if -vr >= v_prof - IGNITE_DV or alt < 2.0:
                mem["mode"] = "land"
    if mem["mode"] == "land":
        a_cmd = g - KV * (vr + v_prof)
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
        if fuel <= 0.0 or (alt <= 0.3 and vr > -0.3):
            thr = 0.0
        cmd["throttle"] = thr
        cmd["active_engines"] = eng
    # dynamic-pressure guard (overrides everything above 1 km): brake at <= G_CMD while q nears 72 kPa
    if vr < 0.0 and fuel > 0.3 and alt > 1000.0:
        if q > Q_GUARD * Q_LIMIT or (mem.get("qguard") == 1 and q > Q_CLEAR * Q_LIMIT):
            mem["qguard"] = 1
            cmd["throttle"] = 1.0
            cmd["active_engines"] = eng_gmax
            cmd["pitch_deg"] = retro_pitch(telem)
        else:
            mem["qguard"] = 0
    return cmd
