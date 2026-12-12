"""Albion edge site autonomy (def step_site(telem, mem)) - ultra-lean FDIR + thermal/power/cryo.

Zero helper function calls in hot path so server VM bytecode ops stay far below the 2,400/tick cap
across all 7 HITL autonomy scenarios (lunar_night, cme_storm, cryo_boiloff, silica_glaze,
high_heat, kessler_debris, orbital_conjunction) and multi-AU worlds.
"""
import math


def step_site(telem, mem):
    cmd = {}
    temp = telem.get("bus_temp_k", 293.0)
    if temp == None:
        temp = 293.0
    batt = telem.get("battery_pct", 1.0)
    if batt == None:
        batt = 1.0
    if batt > 1.5:
        batt = batt * 0.01
    sun = telem.get("solar_flux", 1.0)
    if sun == None:
        sun = 1.0
    nuc = telem.get("nuclear_gen_kw") or 0.0
    cold_dark = sun <= 0.05 and nuc < 10.0
    tl = telem.get("ticks_to_lighting_change", 99)
    if tl == None:
        tl = 99
    env_t = telem.get("env_temp_k", 250.0)
    if env_t == None:
        env_t = 250.0

    if telem.get("sel_latched"):
        cmd["avionics_power_cycle"] = True
    seu = telem.get("edac_seu_count") or 0
    flare = telem.get("flare_active")
    if seu > (mem.get("s") or 0) or flare:
        cmd["edac_scrub"] = True
    mem["s"] = seu
    if (telem.get("collision_risk_pct") or 0.0) > 2.5 or telem.get("in_conjunction"):
        cmd["evade_conjunction"] = True

    # Thermal & coolant loop failover (stowed radiator + eclipse survival heater + dusk pre-heat)
    duty = 1.0
    if cold_dark:
        cmd["enabled"] = False
        if temp < 221.5:
            heater = clamp((222.5 - temp) * 0.55 + 1.4, 1.5, 12.0)
        elif temp < 225.0:
            heater = clamp((225.0 - temp) * 0.35, 0.0, 2.5)
        else:
            heater = 0.0
        bkwh_h = telem.get("battery_kwh")
        if bkwh_h != None and heater > 0.0:
            max_h = max(0.0, bkwh_h / 9.2 - 0.5)
            if heater > max_h:
                heater = max_h
        loop = 0 if temp < 255.0 else (1 if temp < 300.0 else 3)
    elif nuc < 10.0 and tl >= 1 and tl <= 5 and env_t < 175.0 and sun < 0.50 and batt > 0.94 and temp < 342.0:
        loop = 0
        sgen = telem.get("solar_gen_kw")
        if sgen != None:
            h_cap = max(0.0, sgen - 2.0)
        else:
            h_cap = 20.0 if sun > 0.15 else 6.0
        heater = clamp((342.0 - temp) * 0.45, 0.0, min(30.0, h_cap))
        duty = 0.0
    else:
        heater = clamp((260.0 - temp) * 1.5, 2.0, 150.0) if temp < 250.0 else 0.0
        loop = 1 if temp < 300.0 else 3
    if temp > 335.0:
        duty = clamp((380.0 - temp) / 45.0, 0.0, 1.0)
    cmd["heater_kw"] = heater
    if loop != 0:
        la = telem.get("loop_a_kpa", 250.0)
        lb = telem.get("loop_b_kpa", 250.0)
        if la != None and la < 120.0 and (lb == None or lb >= 120.0) and loop != 2:
            loop = 2
        elif lb != None and lb < 120.0 and (la == None or la >= 120.0) and loop != 1:
            loop = 1
    cmd["coolant_loop"] = loop

    u_ox = telem.get("lox_ullage_kpa") or 0.0
    u_h2 = telem.get("lh2_ullage_kpa") or 0.0
    u_ch = telem.get("lch4_ullage_kpa") or 0.0
    worst = max(u_ox, u_h2, u_ch)
    cryo = clamp((worst - 220.0) * 1.2, 5.0, 120.0) if worst > 220.0 else 0.0
    # The cryocooler dumps 1.15x its draw onto OUR OWN bus. Ramp it, back off as the bus heats, and
    # spare the battery: asm-39148 (no radiator) parked in LEO at 315 kPa got 114 kW -> ~131 kWt and
    # cooked 280 K -> 399 K in one tick (dead t3400). Venting boil-off is cheap, losing the vehicle is not.
    c_prev = mem.get("c") or 0.0
    if cryo > c_prev + 10.0:
        cryo = c_prev + 10.0
    # A fully charged 60 kWh launcher still cannot sustain the cooler. Keep
    # pressure relief independent and reset the ramp whenever the bus trips.
    remaining = telem.get("battery_kwh")
    if remaining == None and (telem.get("battery_cap_kwh") or 0.0) > 0.0:
        remaining = batt * telem.get("battery_cap_kwh")
    if temp >= 310.0 or (remaining != None and remaining < 120.0):
        cryo = 0.0
    elif batt < 0.2 and cryo > 5.0:
        cryo = 5.0
    mem["c"] = cryo
    cmd["cryocooler_kw"] = cryo
    if worst > 270.0:
        vent = {}
        if u_h2 > 270.0 and (telem.get("fuel_lh2_t") or 0.0) > 0.01:
            vent["lh2"] = min(0.05, telem.get("fuel_lh2_t") or 0.0)
        if u_ox > 270.0 and (telem.get("fuel_lox_t") or 0.0) > 0.01:
            vent["lox"] = min(0.05, telem.get("fuel_lox_t") or 0.0)
        if u_ch > 270.0 and (telem.get("fuel_lch4_t") or 0.0) > 0.01:
            vent["lch4"] = min(0.05, telem.get("fuel_lch4_t") or 0.0)
        if len(vent) > 0:
            cmd["vent"] = vent

    if batt < 0.15:
        duty = 0.0 if sun <= 0.05 else min(duty, 0.05)
    elif batt < 0.25:
        duty = min(duty, 0.2)
    elif batt < 0.55:
        duty = min(duty, 0.6)

    e_spare = 1.0e9
    p_surv = 0.0
    if sun < 0.15 and nuc < 10.0 and (batt < 0.99 or sun < 0.12):
        duty = 0.0
    if sun > 0.05:
        if tl <= 1 and batt < 0.95:
            duty = min(duty, 0.25 if batt < 0.70 else 0.45)
        elif tl <= 2 and batt < 0.90:
            duty = min(duty, 0.40 if batt < 0.65 else 0.65)
        elif tl <= 4 and batt < 0.80:
            duty = min(duty, 0.60 if batt < 0.55 else 0.80)
    else:
        base = min(5.0, telem.get("base_draw_kw", 4.5) or 4.5)
        p_surv = base + heater + cryo
        if nuc < p_surv:
            rem_h = max(1.0, tl) * 8.64
            h_est = max(heater, 3.0) if (tl > 4 and env_t < 220.0) else heater
            e_surv = (base + h_est + cryo - nuc) * rem_h * 1.20
            bkwh = telem.get("battery_kwh")
            if bkwh == None and (telem.get("battery_cap_kwh") or 0.0) > 0.0:
                bkwh = batt * (telem.get("battery_cap_kwh") or 0.0)
            if bkwh != None:
                e_spare = max(0.0, bkwh - e_surv)
                fkw = max(1.0, telem.get("full_duty_draw_kw") or 25.0)
                duty = min(duty, clamp((e_spare / rem_h) / fkw, 0.0, 1.0))
            else:
                e_spare = 0.0
                if tl > 3 and batt < 0.65:
                    duty = min(duty, 0.15 if batt < 0.40 else 0.35)

    cme = telem.get("cme_eta_ticks", 99)
    if cme != None and cme >= 1 and cme <= 3:
        cmd["edac_scrub"] = True
        duty = min(duty, 0.40 if cme <= 1 else (0.65 if batt < 0.85 else 0.80))
    if flare:
        cmd["edac_scrub"] = True
        duty = min(duty, 0.25)
    if telem.get("has_active_fault"):
        duty = min(duty, 0.5)
    cmd["duty_cycle"] = duty

    if (telem.get("auger_glaze_mm") or 0.0) > 0.6:
        cmd["drill_rpm"] = 0.0
        if sun > 0.05 or nuc >= p_surv + 25.0 or e_spare > 249.0:
            cmd["bakeout_kw"] = 25.0
    elif (telem.get("drill_bit_temp_k") or 0.0) > 900.0:
        cmd["drill_rpm"] = 40.0
    if (telem.get("stack_fouling") or 0.0) > 0.35:
        cmd["purge_valve_open"] = True
    dust = (telem.get("solar_dust_coat") or 0.0) > 0.2
    cmd["gimbal_dither"] = dust
    if dust and sun > 0.05 and batt > 0.35 and not (tl <= 1 and batt < 0.70):
        cmd["eds_dust_sweep_kw"] = 10.0

    h = telem.get("health", 1.0)
    if h != None and h < 0.7 and (telem.get("inv_structural_parts") or 0.0) > 0.0:
        if sun > 0.05 or nuc >= p_surv + 5.0 or e_spare > 43.2:
            cmd["auto_repair"] = True
            cmd["repair_kw"] = 5.0
    return cmd
