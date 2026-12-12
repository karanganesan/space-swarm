"""Albion edge site autonomy (def step_site(telem, mem)) - FDIR + thermal/power/cryo housekeeping.

Hardened with predictive pre-eclipse battery reservation (ticks_to_lighting_change),
first-principles eclipse energy budgeting (zero lunar-night / silica-glaze brownouts),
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
HOURS_PER_TICK = 8.64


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
    heater_kw = 0.0
    if temp < T_COLD:
        heater_kw = clamp((T_COLD + 10.0 - temp) * 1.5, 2.0, 150.0)
        loop = 1
    elif temp < T_WARM:
        loop = 1
    else:
        loop = 3
        if temp > T_HOT:
            duty = clamp(1.0 - (temp - T_HOT) / (T_RUNAWAY - T_HOT), 0.0, 1.0)
    cmd["heater_kw"] = heater_kw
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

    # 4 cryogenics (computed before power budget so eclipse survival reserve includes cryocooler)
    worst = max(num(telem, "lox_ullage_kpa", 140.0), num(telem, "lh2_ullage_kpa", 140.0),
                num(telem, "lch4_ullage_kpa", 140.0))
    cryo_kw = 0.0
    if worst > ULLAGE_COOL:
        cryo_kw = clamp((worst - ULLAGE_COOL) * 1.2, 5.0, 120.0)
    cmd["cryocooler_kw"] = cryo_kw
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

    # 5 power: battery protection, predictive pre-eclipse reservation, eclipse energy budget, pre-CME
    t_light = num(telem, "ticks_to_lighting_change", 99)
    sun = num(telem, "solar_flux", 1.0)
    cme_eta = num(telem, "cme_eta_ticks", 99)
    nuc_kw = num(telem, "nuclear_gen_kw", 0.0)
    base_kw = num(telem, "base_draw_kw", 5.0)
    full_kw = num(telem, "full_duty_draw_kw", 25.0)
    batt_kwh = num(telem, "battery_kwh", -1.0)
    batt_cap = num(telem, "battery_cap_kwh", 0.0)
    if batt_kwh < 0.0 and batt_cap > 0.0:
        batt_kwh = batt * batt_cap

    if batt < BATT_CRIT:
        duty = 0.0 if sun <= 0.05 else min(duty, 0.05)
    elif batt < BATT_LOW:
        duty = min(duty, 0.2)
    elif batt < BATT_OK:
        duty = min(duty, 0.6)

    p_surv = base_kw + heater_kw + cryo_kw
    e_spare = 1.0e9
    if sun > 0.05:
        # Predictive pre-eclipse battery reservation while sunlit
        if t_light <= 1 and batt < 0.95:
            duty = min(duty, 0.25 if batt < 0.70 else 0.45)
        elif t_light <= 2 and batt < 0.90:
            duty = min(duty, 0.40 if batt < 0.65 else 0.65)
        elif t_light <= 4 and batt < 0.80:
            duty = min(duty, 0.60 if batt < 0.55 else 0.80)
    elif nuc_kw < p_surv:
        # First-principles eclipse energy budget: preserve survival power across remaining dark ticks
        rem_h = max(1.0, t_light) * HOURS_PER_TICK
        heater_est = heater_kw
        if t_light > 4 and num(telem, "env_temp_k", 250.0) < 220.0:
            heater_est = max(heater_est, 4.0)
        net_surv_kw = max(0.0, base_kw + heater_est + cryo_kw - nuc_kw)
        e_surv = net_surv_kw * rem_h * 1.20
        if batt_kwh >= 0.0:
            e_spare = max(0.0, batt_kwh - e_surv)
            duty_cap = clamp((e_spare / rem_h) / max(1.0, full_kw), 0.0, 1.0)
            duty = min(duty, duty_cap)
        else:
            e_spare = 0.0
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

    # 6 industry wear
    can_bake = sun > 0.05 or nuc_kw >= p_surv + 25.0 or (batt_kwh >= 0.0 and e_spare > 25.0 * HOURS_PER_TICK * 1.15)
    if num(telem, "auger_glaze_mm", 0.0) > GLAZE_MM:
        cmd["drill_rpm"] = 0.0
        if can_bake:
            cmd["bakeout_kw"] = 25.0
    elif num(telem, "drill_bit_temp_k", 293.0) > BIT_HOT:
        cmd["drill_rpm"] = 40.0
    if num(telem, "stack_fouling", 0.0) > FOULING:
        cmd["purge_valve_open"] = True
    if sun > 0.05 and num(telem, "solar_dust_coat", 0.0) > DUST and batt > 0.35 and not (t_light <= 1 and batt < 0.70):
        cmd["eds_dust_sweep_kw"] = 10.0
    cmd["gimbal_dither"] = num(telem, "solar_dust_coat", 0.0) > DUST

    # 7 health
    can_repair = sun > 0.05 or nuc_kw >= p_surv + 5.0 or (batt_kwh >= 0.0 and e_spare > 5.0 * HOURS_PER_TICK)
    if num(telem, "health", 1.0) < REPAIR_BELOW and num(telem, "inv_structural_parts", 0.0) > 0.0 and can_repair:
        cmd["auto_repair"] = True
        cmd["repair_kw"] = 5.0
    return cmd
