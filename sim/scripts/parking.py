# Local candidate for the Starter Lifter. Unqualified. All distances in m.
def step(telem, mem):
    r = telem["r_m"]
    mu = telem["body_mu_m3_s2"]
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    fuel = telem["stage_fuel_t"]
    thrust = telem["max_thrust_kn"]
    a = thrust / telem["mass_t"]
    q = telem["dyn_pressure_pa"]
    throttle = 1.0
    sep = False
    if telem["stage_idx"] == 0:
        pitch = clamp(90.0 - 0.46 * (telem["t"] - 25.0), 18.0, 90.0)
        if q > 42000.0:
            throttle = clamp(1.0 - (q - 42000.0) / 12000.0, 0.50, 1.0)
        if fuel < 6.0:
            sep = True
            throttle = 0.0
    else:
        # Track a critically damped radial response while accelerating prograde.
        target = max(175000.0, telem["target_alt_m"])
        w = 0.019 + 0.018 * clamp((vt - 4000.0) / 2200.0, 0.0, 1.0)
        need = mu / (r * r) - vt * vt / r + w * w * (target - alt) - 2.0 * w * vr
        # Leave at least one minimum-throttle tick before the final trim.
        dv = sqrt(mu / r) - vt
        # Finish with a cubic radial profile to zero height error and radial speed.
        ve = telem["isp_eff_s"] * 9.80665
        time_left = ve / a * (1.0 - exp(-max(0.0, dv) / ve))
        if time_left < 100.0:
            tau = max(2.0, time_left)
            need = mu / (r * r) - vt * vt / r
            need += 6.0 * (target - alt) / (tau * tau) - 4.0 * vr / tau
        ticks = dv / (0.5 * a)
        if ticks < 1.32:
            if ticks > 1.0:
                throttle = ticks / 2.0
            else:
                throttle = clamp(ticks, 0.32, 1.0)
        # Centrifugal acceleration also changes during the coming half step.
        need -= 0.5 * vt * a * throttle / r
        pitch = degrees(asin(clamp(need / (a * throttle), -0.70, 0.94)))
        # Evaluate the orbit from raw kinematics rather than a hidden helper.
        energy = 0.5 * (vr * vr + vt * vt) - mu / r
        h = r * vt
        e = sqrt(max(0.0, 1.0 + 2.0 * energy * h * h / (mu * mu)))
        if energy < 0.0:
            sma = -mu / (2.0 * energy)
            peri = sma * (1.0 - e) - telem["body_radius_m"]
            apo = sma * (1.0 + e) - telem["body_radius_m"]
            if ticks < 0.01 and peri >= 150000.0 and e < 0.08 and apo < 4.0 * target:
                throttle = 0.0
        if fuel <= 0.0:
            throttle = 0.0
    return {"throttle": throttle, "pitch_deg": pitch, "stage_sep": sep,
            "fairing_jettison": telem["fairing_attached"] and alt > 115000.0}
