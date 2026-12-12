"""Albion edge site autonomy (def step_site(telem, mem)) - FDIR + thermal/power/cryo housekeeping.

Hardened with predictive pre-eclipse battery reservation (ticks_to_lighting_change),
multi-tick pre-CME safe-moding (cme_eta_ticks), and coolant loop A/B failover.

Budget: 2,400 ops/tick, 16 KiB mem.
"""
import math

T_COLD = 250.0
T_WARM = 300.0
T_HOT = 335.0
T_RUNAWAY = 380.0
BATT_CRIT = 0.15
BATT_LOW = 0.25
BATT_OK = 0.55
ULLAGE_COOL = 220.0
VENT_KPA = 270.0
GLAZE_MM = 0.6
BIT_HOT = 900.0
FOULING = 0.35
DUST = 0.2
REPAIR_BELOW = 0.7
RISK_EVADE = 2.5


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def step_site(telem, mem):
    cmd = {}
    temp = num(telem, "bus_temp_k", 293.0)
    batt = num(telem, "battery_pct", 1.0)
    if batt > 1.5:
        batt = batt / 100.0

    # 1 radiation / avionics
    if num(telem, "sel_latched", False):
        cmd["avionics_power_cycle"] = True
    seu = num(telem, "edac_seu_count", 0)
    flare = num(telem, "flare_active", False)
    if seu > mem.get("seu", 0) or flare:
        cmd["edac_scrub"] = True
    mem["seu"] = seu

    # 2 conjunctions / debris
    if num(telem, "collision_risk_pct", 0.0) > RISK_EVADE or num(telem, "in_conjunction", False):
        cmd["evade_conjunction"] = True

    # 3 thermal & coolant loop failover
    duty = 1.0
    if temp < T_COLD:
        cmd["heater_kw"] = clamp((T_COLD + 10.0 - temp) * 1.5, 2.0, 150.0)
        loop = 1
    elif temp < T_WARM:
        cmd["heater_kw"] = 0.0
        loop = 1
    else:
        cmd["heater_kw"] = 0.0
        loop = 3
        if temp > T_HOT:
            duty = clamp(1.0 - (temp - T_HOT) / (T_RUNAWAY - T_HOT), 0.0, 1.0)
    loop_a = num(telem, "loop_a_kpa", 250.0)
    loop_b = num(telem, "loop_b_kpa", 250.0)
    if loop == 3:
        if loop_a < 120.0 and loop_b >= 120.0:
            loop = 2
        elif loop_b < 120.0 and loop_a >= 120.0:
            loop = 1
    elif loop == 1 and loop_a < 120.0 and loop_b >= 120.0:
        loop = 2
    elif loop == 2 and loop_b < 120.0 and loop_a >= 120.0:
        loop = 1
    cmd["coolant_loop"] = loop

    # 4 power: battery protection, predictive pre-eclipse reservation, and pre-CME safe-moding
    t_light = num(telem, "ticks_to_lighting_change", 99)
    sun = num(telem, "solar_flux", 1.0)
    cme_eta = num(telem, "cme_eta_ticks", 99)

    if batt < BATT_CRIT:
        duty = min(duty, 0.05)
    elif batt < BATT_LOW:
        duty = min(duty, 0.2)
    elif batt < BATT_OK:
        duty = min(duty, 0.6)

    # Predictive pre-eclipse battery reservation while sunlit
    if sun > 0.05:
        if t_light <= 1 and batt < 0.95:
            duty = min(duty, 0.25 if batt < 0.70 else 0.45)
        elif t_light <= 2 and batt < 0.90:
            duty = min(duty, 0.40 if batt < 0.65 else 0.65)
        elif t_light <= 4 and batt < 0.80:
            duty = min(duty, 0.60 if batt < 0.55 else 0.80)
    else:
        # In eclipse: conserve battery across remaining dark ticks for survival heaters
        if t_light > 3 and batt < 0.65:
            duty = min(duty, 0.15 if batt < 0.40 else 0.35)

    # Pre-CME & active solar flare safe-moding
    if flare or cme_eta <= 0:
        duty = min(duty, 0.25)
        cmd["edac_scrub"] = True
    elif cme_eta <= 1:
        duty = min(duty, 0.40)
        cmd["edac_scrub"] = True
    elif cme_eta <= 3:
        cmd["edac_scrub"] = True
        duty = min(duty, 0.65 if batt < 0.85 else 0.80)

    if num(telem, "has_active_fault", False):
        duty = min(duty, 0.5)
    cmd["duty_cycle"] = duty

    # 5 cryogenics
    worst = max(num(telem, "lox_ullage_kpa", 140.0), num(telem, "lh2_ullage_kpa", 140.0),
                num(telem, "lch4_ullage_kpa", 140.0))
    if worst > ULLAGE_COOL:
        cmd["cryocooler_kw"] = clamp((worst - ULLAGE_COOL) * 1.2, 5.0, 120.0)
    else:
        cmd["cryocooler_kw"] = 0.0
    if worst > VENT_KPA:
        vent = {}
        if num(telem, "lh2_ullage_kpa", 0.0) > VENT_KPA and num(telem, "fuel_lh2_t", 0.0) > 0.01:
            vent["lh2"] = min(0.05, num(telem, "fuel_lh2_t", 0.0))
        if num(telem, "lox_ullage_kpa", 0.0) > VENT_KPA and num(telem, "fuel_lox_t", 0.0) > 0.01:
            vent["lox"] = min(0.05, num(telem, "fuel_lox_t", 0.0))
        if num(telem, "lch4_ullage_kpa", 0.0) > VENT_KPA and num(telem, "fuel_lch4_t", 0.0) > 0.01:
            vent["lch4"] = min(0.05, num(telem, "fuel_lch4_t", 0.0))
        if len(vent) > 0:
            cmd["vent"] = vent

    # 6 industry wear
    if num(telem, "auger_glaze_mm", 0.0) > GLAZE_MM:
        cmd["bakeout_kw"] = 25.0
        cmd["drill_rpm"] = 0.0
    elif num(telem, "drill_bit_temp_k", 293.0) > BIT_HOT:
        cmd["drill_rpm"] = 40.0
    if num(telem, "stack_fouling", 0.0) > FOULING:
        cmd["purge_valve_open"] = True
    if num(telem, "solar_dust_coat", 0.0) > DUST and batt > 0.35 and not (sun > 0.05 and t_light <= 1 and batt < 0.70):
        cmd["eds_dust_sweep_kw"] = 10.0
    cmd["gimbal_dither"] = num(telem, "solar_dust_coat", 0.0) > DUST

    # 7 health
    if num(telem, "health", 1.0) < REPAIR_BELOW and num(telem, "inv_structural_parts", 0.0) > 0.0:
        cmd["auto_repair"] = True
        cmd["repair_kw"] = 5.0
    return cmd
