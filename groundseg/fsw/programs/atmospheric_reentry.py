"""Albion capsule entry GNC (FlightPhase: atmospheric_reentry) - onboard VM program.

Hardened with NASA Apollo / Orion / MSL heat-flux and ablator bank-angle lofting protection,
G-load and skip-out guards, Mars thin-atmosphere high-drag lofting, exact single-engine
stop-distance step-down, and flight-path velocity feedforward retro-propulsion.

Commands: aoa_cmd_deg (-30..30), bank_deg (-180..180), throttle (0 | 0.32..1), active_engines.
Physics (/docs/physics 4.3): C_D_belly = 1.35 + 0.95 |aoa|/30 ; L_vert = D (L/D)max (aoa/30) cos(bank)
  -> aoa sets drag and lift magnitude, bank steers the lift vector (0 = lift up, 180 = lift down).
"""
import math

AOA_ENTRY = 20.0
AOA_LOFT = 28.0
AOA_MAX = 30.0
G_SOFT = 6.0
G_HARD = 10.5
G_RETRO_CAP = 12.0
G0 = 9.80665
QDOT_LOFT = 450000.0
QDOT_HIGH = 1100000.0
SKIP_ALT = 60000.0
TERMINAL_V = 300.0
TOUCH_V = 2.5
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
    vs = max(abs(vr), num(telem, "v_surface_ms", vair))
    gl = num(telem, "g_load", 0.0)
    q_dot = num(telem, "heat_flux_wm2", 0.0)
    abl = num(telem, "ablator_remaining_t", -1.0)
    g = max(0.1, num(telem, "local_g_ms2", G0))
    m = max(1.0, num(telem, "mass_t", 1.0) * 1000.0)
    f1 = num(telem, "single_engine_thrust_kn", 0.0) * 1000.0
    n = max(1, int(num(telem, "engine_count", 1)))
    chute_max = num(telem, "chute_max_mass_t", 0.0)
    fuel = num(telem, "stage_fuel_t", 0.0)
    bid = telem.get("body_id", "")
    if bid == None:
        bid = ""
    is_mars = bid == "mars" or (bid == "" and g < 5.0)
    if mem.get("mode") == None:
        mem["mode"] = "entry"
        mem["bank"] = 0.0
        mem["abl0"] = abl if abl > 0.0 else 0.0
    if mem.get("abl0", 0.0) <= 0.0 and abl > 0.0:
        mem["abl0"] = abl
    cmd = {"aoa_cmd_deg": AOA_ENTRY, "bank_deg": 0.0, "throttle": 0.0}

    if mem["mode"] == "entry":
        aoa = AOA_ENTRY
        skip_alt = SKIP_ALT
        if bid == "venus":
            skip_alt = 110000.0
        vr_ref = -clamp(vair * 0.02, 20.0, 150.0)
        u = clamp(K_SINK * (vr_ref - vr), -1.0, 1.0)

        # Mars thin-atmosphere high-drag lofting to maximize aerobraking before retro-burn
        if is_mars and alt < 65000.0 and vr < -10.0:
            aoa = AOA_LOFT
            u = max(u, 0.85)

        # Skip-out guard: pull lift down when climbing above skip altitude
        if vr > 0.0 and alt > skip_alt:
            u = -1.0
        elif vr > -10.0 and alt > skip_alt + 20000.0 and vair > 4500.0:
            u = -1.0

        # Heat-flux and ablator lofting protection (Apollo / Orion / MSL)
        abl0 = mem.get("abl0", 0.0)
        abl_low = abl >= 0.0 and ((abl0 > 0.0 and abl < 0.35 * abl0) or abl < 0.15)
        if q_dot > QDOT_LOFT and vr < -40.0:
            u_heat = clamp((q_dot - 300000.0) / 500000.0, 0.0, 1.0)
            u = max(u, u_heat)
        if q_dot > QDOT_HIGH:
            u = 1.0
            aoa = AOA_LOFT
        if abl_low and q_dot > 150000.0:
            u = 1.0
            aoa = AOA_MAX

        # G-load guard (stays safely below 14.5 g RUD limit)
        if gl > G_SOFT:
            u = 1.0
        if gl > G_HARD:
            u = 1.0
            aoa = AOA_MAX

        u = clamp(u, -1.0, 1.0)
        bank = degrees(acos(u))
        if mem.get("bank", 0.0) < 0.0:
            bank = -bank
        mem["bank"] = bank
        cmd["aoa_cmd_deg"] = aoa
        cmd["bank_deg"] = bank
        if (vair < TERMINAL_V and alt < 20000.0) or (alt < 14000.0 and vr < 0.0 and (is_mars or vair < 900.0)):
            mem["mode"] = "terminal"

    if mem["mode"] == "terminal":
        cmd["aoa_cmd_deg"] = 0.0
        cmd["bank_deg"] = 0.0
        needs_burn = f1 > 0.0 and fuel > 0.0 and (chute_max <= 0.0 or m / 1000.0 > chute_max)
        if needs_burn:
            eng = n
            a1 = f1 / m - g
            if a1 > 0.3 and vs * vs / (2.0 * a1) < 0.55 * max(alt, 0.1):
                eng = 1
            sin_g = clamp(-vr / max(vs, 0.5), 0.20, 1.0)
            g_path = g * sin_g
            a_net = max(0.3, eng * f1 / m - g)
            # Flight-path stopping altitude accounts for shallow Mars horizontal velocity
            d_ign = vs * vs * max(0.55, sin_g) / (2.0 * a_net) * 1.35 + 40.0
            if alt <= d_ign or mem.get("burning") == 1:
                mem["burning"] = 1
                vs_tgt = max(TOUCH_V, sqrt(max(0.0, 2.0 * 0.58 * a_net * max(0.0, alt - 1.5) / max(0.45, sin_g))))
                a_kin = 0.0
                if alt > 1.5 and vs > TOUCH_V:
                    a_kin = min(a_net * 0.95, (vs * vs - TOUCH_V * TOUCH_V) * sin_g / (2.0 * max(alt - 1.0, 1.5)))
                a_cmd = max(0.0, g_path + a_kin + 2.0 * (vs - vs_tgt))
                thr = a_cmd * m / max(1.0, eng * f1)
                if thr < 0.20:
                    thr = 0.0
                else:
                    thr = clamp(thr, 0.32, 1.0)
                # Axial G-load guard during retro burn
                a_cap = G_RETRO_CAP * G0
                if thr > 0.0 and eng * f1 * thr / m > a_cap:
                    thr_lim = a_cap * m / max(1.0, eng * f1)
                    if thr_lim >= 0.32:
                        thr = clamp(thr_lim, 0.32, thr)
                    elif eng > 1:
                        eng = int(clamp(floor(a_cap * m / max(1.0, f1 * 0.35)), 1, n))
                        thr = clamp(a_cap * m / max(1.0, eng * f1), 0.32, 1.0)
                    else:
                        thr = 0.32
                if alt <= 0.5:
                    thr = 0.0
                cmd["throttle"] = thr
                cmd["active_engines"] = eng
    return cmd
