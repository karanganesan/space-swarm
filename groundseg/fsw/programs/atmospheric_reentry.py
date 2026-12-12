"""Albion capsule entry GNC (FlightPhase: atmospheric_reentry) - onboard VM program.

Status: UNQUALIFIED (lint + decision-level tests only; never flown).

Commands: aoa_cmd_deg (-30..30), bank_deg (-180..180), throttle (0 | 0.32..1), active_engines.
Physics (/docs/physics 4.3): C_D_belly = 1.35 + 0.95 |aoa|/30 ; L_vert = D (L/D)max (aoa/30) cos(bank)
  -> aoa sets drag and lift magnitude, bank steers the lift vector (0 = lift up, 180 = lift down).

  entry     AOA_ENTRY, lift fraction u = cos(bank) from a sink-rate reference that scales with
            airspeed; skip-out guard (climbing above SKIP_ALT -> lift down); G_SOFT guard
            (lift up to flatten the trajectory and cap the load below the 14.5 g limit)
  terminal  below TERMINAL_V: aoa 0; if the vehicle is heavier than its chutes can land
            (chute_max_mass_t) or has none, a retro suicide burn brings touchdown under 8 m/s
"""
import math

AOA_ENTRY = 20.0
G_SOFT = 6.0
SKIP_ALT = 60000.0
TERMINAL_V = 300.0
TOUCH_V = 3.0
K_SINK = 0.015


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def step(telem, mem):
    alt = num(telem, "alt_m", 0.0)
    vr = num(telem, "v_radial_ms", 0.0)
    vair = num(telem, "v_air_ms", num(telem, "v_surface_ms", 0.0))
    gl = num(telem, "g_load", 0.0)
    g = num(telem, "local_g_ms2", 9.80665)
    m = max(1.0, num(telem, "mass_t", 1.0) * 1000.0)
    f1 = num(telem, "single_engine_thrust_kn", 0.0) * 1000.0
    n = max(1, int(num(telem, "engine_count", 1)))
    chute_max = num(telem, "chute_max_mass_t", 0.0)
    fuel = num(telem, "stage_fuel_t", 0.0)
    if mem.get("mode") == None:
        mem["mode"] = "entry"
        mem["bank"] = 0.0
    cmd = {"aoa_cmd_deg": AOA_ENTRY, "bank_deg": 0.0, "throttle": 0.0}

    if mem["mode"] == "entry":
        vr_ref = -clamp(vair * 0.02, 20.0, 150.0)
        u = clamp(K_SINK * (vr_ref - vr), -1.0, 1.0)
        if vr > 0.0 and alt > SKIP_ALT:
            u = -1.0
        if gl > G_SOFT:
            u = 1.0
        bank = degrees(acos(u))
        if mem["bank"] < 0.0:
            bank = -bank
        mem["bank"] = bank
        cmd["bank_deg"] = bank
        if vair < TERMINAL_V and alt < 20000.0:
            mem["mode"] = "terminal"

    if mem["mode"] == "terminal":
        cmd["aoa_cmd_deg"] = 0.0
        cmd["bank_deg"] = 0.0
        needs_burn = f1 > 0.0 and fuel > 0.0 and (chute_max <= 0.0 or m / 1000.0 > chute_max)
        if needs_burn:
            eng = n
            if f1 * 0.32 / m < g * 1.05 or alt < 300.0:
                eng = 1
            a_net = max(0.2, eng * f1 / m - g)
            v_tgt = -max(TOUCH_V, sqrt(max(0.0, 2.0 * 0.6 * a_net * max(0.0, alt - 1.0))))
            ignite = alt <= vair * vair / (2.0 * a_net) * 1.15 + 30.0
            if ignite or mem.get("burning") == 1:
                mem["burning"] = 1
                thr = (g - 1.5 * (vr - v_tgt)) * m / max(1.0, eng * f1)
                if thr < 0.2:
                    thr = 0.0
                else:
                    thr = clamp(thr, 0.32, 1.0)
                if alt <= 0.3 and vr > -0.3:
                    thr = 0.0
                cmd["throttle"] = thr
                cmd["active_engines"] = eng
    return cmd
