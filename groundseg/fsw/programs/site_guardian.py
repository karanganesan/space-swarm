"""Albion edge site autonomy (def step_site(telem, mem)) - FDIR + thermal/power/cryo housekeeping.

Status: UNQUALIFIED (lint + decision-level tests only; not run on the $750 autonomy stand).

Runs once per tick on every off-Earth active asset (mandatory for robotics/industry). Budget:
2,400 ops/tick, 16 KiB mem. If this raises or sel_latched stays set, the previous actuators stay
latched at full draw, so every rule is simple, bounded, and reads telemetry with defaults.

Priority order (later rules may override earlier ones):
  1 radiation / avionics : sel_latched -> avionics_power_cycle; SEU count rising -> edac_scrub
  2 conjunctions/debris  : collision_risk_pct or orbital_conjunction -> evade_conjunction
  3 thermal              : heater below T_COLD, radiator loops (dual when hot), duty throttle when hot
  4 power                : duty_cycle scaled by battery state and upcoming darkness / CME
  5 cryogenics           : cryocooler on ullage rise, vent above VENT_KPA (relief at 285 kPa)
  6 industry wear        : drill bakeout on glaze, slow drill when bit hot, purge fouled stacks,
                           EDS dust sweep on coated arrays, gimbal dither
  7 health               : auto_repair below REPAIR_BELOW when parts are on hand
"""
import math

T_COLD = 250.0
T_WARM = 300.0
T_HOT = 335.0
T_RUNAWAY = 380.0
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
    if seu > mem.get("seu", 0) or num(telem, "flare_active", False):
        cmd["edac_scrub"] = True
    mem["seu"] = seu

    # 2 conjunctions / debris
    if num(telem, "collision_risk_pct", 0.0) > RISK_EVADE or num(telem, "in_conjunction", False):
        cmd["evade_conjunction"] = True

    # 3 thermal
    duty = 1.0
    if temp < T_COLD:
        cmd["heater_kw"] = clamp((T_COLD + 10.0 - temp) * 1.5, 2.0, 150.0)
        cmd["coolant_loop"] = 1
    elif temp < T_WARM:
        cmd["heater_kw"] = 0.0
        cmd["coolant_loop"] = 1
    else:
        cmd["heater_kw"] = 0.0
        cmd["coolant_loop"] = 3
        if temp > T_HOT:
            duty = clamp(1.0 - (temp - T_HOT) / (T_RUNAWAY - T_HOT), 0.0, 1.0)
    loop_a = num(telem, "loop_a_kpa", 250.0)
    loop_b = num(telem, "loop_b_kpa", 250.0)
    if cmd["coolant_loop"] == 3 and loop_a < 120.0:
        cmd["coolant_loop"] = 2
    if cmd["coolant_loop"] == 3 and loop_b < 120.0:
        cmd["coolant_loop"] = 1

    # 4 power
    dark_soon = num(telem, "ticks_to_lighting_change", 99) <= 1 and num(telem, "solar_flux", 1.0) > 0.05
    if batt < BATT_LOW:
        duty = min(duty, 0.2)
    elif batt < BATT_OK:
        duty = min(duty, 0.6)
    if dark_soon and batt < 0.9:
        duty = min(duty, 0.5)
    if num(telem, "cme_eta_ticks", 99) <= 1:
        duty = min(duty, 0.4)
        cmd["edac_scrub"] = True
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
    if num(telem, "solar_dust_coat", 0.0) > DUST and batt > 0.3:
        cmd["eds_dust_sweep_kw"] = 10.0
    cmd["gimbal_dither"] = num(telem, "solar_dust_coat", 0.0) > DUST

    # 7 health
    if num(telem, "health", 1.0) < REPAIR_BELOW and num(telem, "inv_structural_parts", 0.0) > 0.0:
        cmd["auto_repair"] = True
        cmd["repair_kw"] = 5.0
    return cmd
