# Space Race `v18.4` — White-Box First-Principles Physics Specification

Space Race runs a deterministic IEEE-754 `1.0×` real-scale solar system simulation. All equations and constants below are exact so your team can build accurate local J2000 ephemeris propagators, Lambert transfer planners, RK4 flight twins, and thermodynamic surrogates in your own codebase.

---

## 1. Fundamental Constants & Time Model

- **Tick duration:** `sim_hours_per_tick = 8.64 h` (`0.36` simulated days, `31,104 s/tick`).
- **Standard match horizon:** `10,080 ticks` (~`10.0` simulated years).
- **Physical constants:**
  - `AU_KM = 149,597,870.7 km`
  - `LIGHT_SPEED_KMS = 299,792.458 km/s`
  - `G0_MS2 = 9.80665 m/s^2`
  - `MU_SUN = 1.32712440018e11 km^3/s^2`
  - `MU_EARTH = 398,600.4418 km^3/s^2` (`3.986004418e14 m^3/s^2`)
  - `MU_MOON = 4,904.8695 km^3/s^2` (`4.9048695e12 m^3/s^2`)
  - `MU_MARS = 42,828.37 km^3/s^2` (`4.282837e13 m^3/s^2`)
  - `MU_JUPITER = 126,686,534.0 km^3/s^2`
- **Earth sidereal rotation:** `360 deg / 23.93447 h` (`129.6 deg/tick`).

---

## 2. 50 Rotating Earth Spaceports, Weather & Launch Geometry

Each spaceport in `GET /v1/catalog` `.earth_spaceports[]` specifies `(id, name, region, archetype, lat_deg, lon_deg, elevation_m, min_azimuth_deg, max_azimuth_deg, manufacturing_cost_mult, propellant_cost_mult, base_clear_weather_prob)`.

- **Azimuth & Rotational Assist:**
  - `launch_azimuth_deg` (`0 deg` = North, `90 deg` = due East, `180 deg` = South) is **mandatory** on every Earth launch and must lie within `[min_azimuth_deg, max_azimuth_deg]`.
  - Surface tangential rotational assist:
    `v_rot = 465.1 * cos(lat) * sin(az)` (m/s)
  - Direct-ascent achieved orbital inclination:
    `cos(inc_achieved) = cos(lat) * sin(az)`
  - Upper-stage plane-change penalty into target orbital shell inclination `inc_target`:
    `dv_plane = 2 * v_orb * sin(|inc_achieved - inc_target| / 2)`
- **Earth Orbital Shells:**

  | Node ID | Altitude (km) | Semi-major axis `a` (km) | Inclination (deg) | Market Hub |
  | :--- | :---: | :---: | :---: | :---: |
  | `leo_equatorial` | 400 | 6,778 | 2.5 | yes |
  | `leo_return` | 400 | 6,778 | 51.64 | yes |
  | `leo_freeflyer` | 560 | 6,938 | 28.5 | no |
  | `sso_polar` | 620 | 6,998 | 97.6 | yes |
  | `meo_ring` | 20,200 | 26,578 | 55.0 | yes |
  | `geo_ring` | 35,786 | 42,164 | 0.2 | yes |

- **Synoptic Weather:** 18 deterministic advecting storm fronts compute live `wind_shear_ms`, `cloud_cover`, `lightning_risk`, `next_clear_eta_ticks`, and `clearance` (`clear | caution | scrub`). `scrub` aborts safely on the pad unless `weather_override: true`, which launches through `1.65x` wind shear (`>= 52 m/s`) plus stochastic lightning RUD hazard.

---

## 3. Astrodynamics, 3D Keplerian Propagation & Patched-Conic Lambert

- **3D J2000 Keplerian State:** For every orbital node in `GET /v1/catalog` `.nodes[]` with `orbital_elements`:
  - Mean anomaly: `M(t) = M_0 + 2*pi * (t_hours / T_hours)` where `t_hours = tick * 8.64`
  - Kepler's equation: `E - e * sin(E) = M`
  - Perifocal position: `x_p = a * (cos(E) - e)`, `y_p = a * sqrt(1 - e^2) * sin(E)`
  - Rotated by `(inc_deg, lon_asc_node_deg, arg_periapsis_deg)` across hierarchical `ParentBody` frames (`Sun`, `Earth`, `Moon`, `EarthMoonL1`, `EarthMoonL2`, `EarthMoonL4`, `EarthMoonL5`, `SunEarthL1`, `SunEarthL2`, `Mars`, `Jupiter`).
- **Explicit `tof_hours` Requirement:** All orbital and inter-body `launch_transit` actions require caller-computed `tof_hours` (`1.0..=200000.0`). The server evaluates the 3D patched-conic Lambert transfer at `(depart_sim_hours, tof_hours)` and computes ejection + capture burns.
- **Oberth Patched-Conic Burn:** From circular parking orbit `r_p` (`v_circ = sqrt(mu / r_p)`, `v_esc = sqrt(2) * v_circ`):
  `dv_oberth = sqrt(v_inf^2 + v_esc^2) - v_circ`
- **Tsiolkovsky Rocket Equation:**
  `dv = Isp_vac * 9.80665 * ln(m_0 / m_f)`  ->  `m_prop = m_0 * (1 - exp(-dv / (Isp_vac * 9.80665)))`
- **Solar-Electric Propulsion (`xenon_hall`) Jet-Power Thrust Cap:**
  `F_sep_kN = (2.0 * 0.65 * P_avail_kW) / (Isp_s * 9.80665)`

### Propellant Chemistry & Physical Stage Dry-Mass Floor

| Propellant | Base Vac Isp (s) | `tank_mass_frac` | `lox_frac` | Fuel Commodity | Stoichiometric Split | Gate |
| :--- | :---: | :---: | :---: | :--- | :--- | :--- |
| `kerolox` | 342.0 | 0.042 | 0.720 | `rp1` | `72.0% lox` + `28.0% rp1` | Atmospheric / Orbital |
| `methalox` | 378.0 | 0.048 | 0.780 | `lch4` | `78.0% lox` + `22.0% lch4` | Atmospheric / Sabatier / Orbital |
| `hydrolox` | 455.0 | 0.075 | 0.857 | `lh2` | `85.7% lox` + `14.3% lh2` | Atmospheric / Electrolysis / Orbital |
| `lh2_ntp` | 880.0 | 0.115 | 0.000 | `lh2` | `100.0% lh2` | `vacuum_only` |
| `xenon_hall` | 2,900.0 | 0.110 | 0.000 | `xenon` | `100.0% xenon` | `vacuum_only` |

- **Physical Stage Dry-Mass Floor:**
  `m_dry = max(0.6, m_prop * tank_mass_frac * (0.82 if vacuum_built else 1.0) + m_engines + 0.004 * (eps - 8) + m_reusable + 0.45)`
  - `m_engines`: `max(F_total_kN / 1150, 0.08 * N_eng)` (chemical), `3.2 + F_total_kN / 95` (`lh2_ntp`), `0.8 + 0.45 * F_total_kN` (`xenon_hall`).
  - `m_reusable`: `min(4.5, 0.6 + 0.012 * m_prop)` when `reusable == true`, else `0.0`.

---

## 4. 0.5 s Polar 2D RK4 Flight Engine

### 4.1 Equations of Motion & Coordinate Conventions (`dt = 0.5 s`)
- State `(r, theta, v_r, v_t)` with `downrange_m = theta * R_body`, pad initial state `(R_body, 0, 0, v_rot)`:
  - `dr/dt = v_r`
  - `d(theta)/dt = v_t / r - v_rot / R_body`
  - `dv_r/dt = (F_r + D_r) / m - mu / r^2 + v_t^2 / r`
  - `dv_t/dt = (F_t + D_t) / m - (v_r * v_t) / r`
- **Thrust Vector & `pitch_deg`:** `F_r = F * sin(pitch_rad)`, `F_t = F * cos(pitch_rad)`.
  - `ascent`: `pitch_deg in [-90, 90]` (`+90` radial up, `0` horizontal prograde, `-90` radial down; omitted defaults to `+90`).
  - `booster_landing` & `powered_descent`: `pitch_deg in [-180, 180]` (`+90` radial up, `0` horizontal prograde, `+/-180` horizontal retrograde, `-90` radial down; **omitted defaults to neutral `+90`, NOT retrograde**).
- **Vis-Viva Orbital Elements (compute onboard from `r_m`, `body_radius_m`, `body_mu_m3_s2`, `v_radial_ms`, `v_tangential_ms`):**
  - `E = 0.5 * (v_r^2 + v_t^2) - mu / r`, `h = r * v_t`
  - `e = sqrt(max(0, 1 + 2 * E * h^2 / mu^2))`
  - For `E < 0`: `a = -mu / (2 * E)`, `apoapsis_m = a * (1 + e) - R_body`, `periapsis_m = a * (1 - e) - R_body`.

### 4.2 Atmosphere, Wind Shear, Drag & Nozzle Backpressure
- **Elevation-shifted barometric atmosphere:** `h_asl = max(0, alt_m) + max(0, elevation_m)`. For `h_asl < atm_top_m`:
  - `H_eff = 1.04 * H_scale` (`h_asl < 12,000 m`) else `0.90 * H_scale`
  - `tau = clamp((atm_top_m - h_asl) / 6000.0, 0.0, 1.0)`
  - `rho(h_asl) = rho_0 * exp(-h_asl / H_eff) * tau * atm_disp`
  - `p_amb(h_asl) = p_0 * exp(-h_asl / H_eff) * tau * atm_disp`
  - `T(h_asl) = max(190.0, temp0_k - 0.0055 * min(h_asl, 12000.0))`
  - `a_sound = max(180.0, sqrt(gamma_R * T(h_asl)))` (`gamma_R = 401.8` Earth, `250.0` Mars/Venus; airless `300.0 m/s`).
- **Jet-stream & synoptic wind shear:** `(peak_alt_m, width_m, amp_ms)` = Earth `(11500, 4200, 26.0)`, Venus `(18000, 6000, 38.0)`, Mars `(9000, 4500, 14.0)`, `z = (h_asl - peak_alt_m) / width_m`:
  - With `live_wind_shear_ms != 0`: `sign = -1` if `wind_disp < -0.15` else `+1`, `upper_fade = clamp((atm_top_m - h_asl) / 35000.0, 0.0, 1.0)`, `v_wind = sign * live_wind_shear_ms * (0.32 + 0.68 * exp(-0.5 * z^2)) * upper_fade * (1.0 + 0.10 * wind_disp)`.
  - With `live_wind_shear_ms == 0`: `v_wind = wind_disp * amp_ms * exp(-0.5 * z^2)` (`0` when unseeded).
  - Seeded dispersion samples: `atm_disp in [0.985, 1.015]`, `thrust_disp in [0.990, 1.010]`, `wind_disp in [-1.0, 1.0]`.
- **Air-relative velocity, Q & AoA:**
  - `v_air_t = v_t - v_rot * (r / R_body) - v_wind(h_asl)`, `v_air = hypot(v_r, v_air_t)`, `M = v_air / a_sound`, `Q = 0.5 * rho * v_air^2`.
  - `fpa_rad = atan2(v_r, v_air_t)` if `v_air > 15.0` else `pi / 2`; `aoa_rad = min(pi, |pitch_rad - fpa_rad|)` if `v_air > 40.0` else `0.0`.
- **Ascent Drag:** `A_ref = pi * (max(1.0, D_fairing) / 2)^2` (`16.0 m^2`, `f = 2.8` unfaired), `f = clamp(L_fairing / D_fairing, 1.5, 12.0)`:
  - `C_d_base = clamp(0.34 / sqrt(f), 0.14, 0.34)`
  - `C_d_trans = 0.28 * exp(-((M - 1.05) / 0.32)^2)`
  - `C_d_sup = 0.13 / sqrt(max(0.3, M^2 - 0.85))` (`M > 1.25`) else `0`
  - `C_d = (C_d_base + C_d_trans + C_d_sup) * (1.0 if fairing_attached else 2.75)`, `D = 0.5 * rho * v_air^2 * C_d * A_ref`.
  - Unfaired ascent heating: `q_dot = k_SG * sqrt(rho / 1.5) * v_air^3`.
- **Booster Recovery Drag:** Constant `C_d = 1.15`, `A_ref = clamp(6.5 + 0.045 * m_prop_s1_t, 7.0, 28.0) m^2`, `q_dot = k_SG * sqrt(rho / 2.0) * v_air^3`, zero synoptic wind term.
- **Nozzle Backpressure (`eps in [8, 120]`) & Deep-Throttle Floor (`0.32`):**
  - `eps_norm = clamp(ln(eps / 8.0) / ln(15.0), 0.0, 1.0)`
  - `Isp_vac = Isp_base * (0.91 + 0.13 * eps_norm)`
  - `loss = clamp((p_amb / 101325.0) * (0.045 + 0.0072 * eps), 0.0, 0.72)`, `eta_p = max(0.20, 1.0 - loss)`
  - `F_max = N_engines * F_vac_per_engine * eta_p * thrust_disp`, `Isp_eff = Isp_vac * eta_p`
  - When `throttle > 0`: `F = F_max * clamp(throttle, 0.32, 1.0) * (active_engines / engine_count)`, `dm/dt = -F / (Isp_eff * 9.80665)`. Igniting `vacuum_only` propulsion (`lh2_ntp`, `xenon_hall`) at `p_amb > 1,000 Pa` causes `rud_engine_atmospheric_block`.

### 4.3 Regime Envelopes & Success Criteria
- **Ascent (`ascent`):**
  - RUD limits: `Q > max_q_limit_pa` (default `52,000 Pa`; drops to `14,000 Pa` if fairing jettisoned in atmosphere), `Q > 5,000 Pa` and `Q * sin(aoa_rad) > 0.30 * max_q_limit_pa`, unfaired `q_dot > 280,000 W/m^2`, or axial load `> 13.0 g`.
  - Orbit insertion criteria: `target_alt = max(target_alt_m, atm_top_m + (35 km if atm_top > 0 else 15 km))`, `min_safe_peri = atm_top_m + 35 km` (atmospheric) or `max(5 km, 0.45 * parking_alt_m)` (airless). Succeeds **only when `periapsis_m >= min_safe_peri`, `e < 0.22`, `apoapsis_m < 4 * target_alt`, AND your flight computer explicitly commands SECO (`active_throttle < 0.01`)**.
- **Booster Recovery (`booster_landing`):**
  - Requires Stage 1 `reusable: true`, `stage_sep` with `> 0.1 t` remaining fuel, and a bound/supplied booster program.
  - Limits: `Q <= 72,000 Pa`, load `<= 14.5 g`, touchdown `v_surface_ms <= 3.5 m/s`, landing inside RTLS (`pad_error_m <= 1,500 m`) or ASDS (`downrange_m in [20,000 m, 680,000 m]`).
- **Atmospheric Reentry (`atmospheric_reentry`):**
  - `R_n = max(0.5, 0.45 * D_shield)`, `A_s = pi * (D_shield / 2)^2`.
  - Sutton-Graves convective heating: `q_conv = k_SG * sqrt(rho / R_n) * v_air^3`.
  - Tauber-Sutton radiative heating (`v_air > 9,500 m/s`): `q_rad = 1.6e4 * (rho / 0.002)^1.2 * ((v_air - 8500.0) / 1800.0)^5 * min(4.0, R_n)`.
  - Ablation (`q_dot > 140 kW/m^2`): `dm_abl/dt = ((q_dot - 140000.0) * A_s) / 1.8e7` kg/s; burn-through RUD if `ablator_remaining_t <= 0` while `q_dot > 220 kW/m^2`.
  - Lifting control: `C_D_belly = 1.35 + 0.95 * (|aoa_cmd_deg| / 30.0)`, `L_vert = D * (L/D)_max * (aoa_cmd_deg / 30.0) * cos(bank_deg)`.
  - Limits: load `<= 14.5 g`, touchdown `v_surface_ms <= 8.0 m/s` (parachutes alone land `<= 14.0 t` on Earth/Venus and `0.0 t` on `0.020 kg/m^3` Mars CO2).
- **Powered Descent (`powered_descent`):**
  - Safe touchdown: `v_surface_ms <= 7.5 m/s` (`g0 >= 0.05 m/s^2`) or `clamp(0.45 * v_esc, 1.2, 4.5)` m/s on microgravity bodies (`g0 < 0.05 m/s^2`, where `anchor_grapple: True` below `40 m` is mandatory).
  - Effective `terrain_slope_deg <= 28.0 deg` (reduced via `divert_cmd_ms in [0, 12]` below `800 m`).
- **Clohessy-Wiltshire Orbital Docking (`orbital_docking`):**
  - `d^2x/dt^2 = 3 * n^2 * x + 2 * n * v_y + a_x`, `d^2y/dt^2 = -2 * n * v_x + a_y` (`|a_x|, |a_y| <= 0.45 m/s^2`, `Isp_rcs = 290 s`).
  - Hard capture within `900 s`: `range_m <= 2.2 m`, `speed_ms <= 0.45 m/s`, `-Y` V-bar `cone_angle_deg = deg(atan2(|x|, -y)) <= 18.0 deg`.

### Planetary Constants Table

| Body | `g0` (m/s²) | `R` (km) | `rot_vel` (m/s) | `temp0_k` (K) | `rho0` (kg/m³) | `H_scale` (m) | `atm_top` (km) | `k_SG` | `parking_alt` (km) | `min_safe_peri` (km) | `v_circ` (m/s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `earth` | 9.80665 | 6,371.0 | `465.1 cos(lat)` | 288 | 1.225 | 8,400 | 110 | `1.7415e-4` | 220 | 145.0 | 7,772.5 |
| `moon` | 1.625 | 1,737.4 | 4.62 | 210 | 0 | — | 0 | 0 | 100 | 45.0 | 1,634.0 |
| `mars` | 3.721 | 3,389.5 | 241.2 | 215 | 0.020 | 11,100 | 115 | `1.90e-4` | 250 | 150.0 | 3,430.0 |
| `venus` | 8.870 | 6,051.8 | 1.81 | 310 | 1.100 | 14,500 | 180 | `1.90e-4` | 300 | 215.0 | 7,152.0 |
| `mercury` | 3.700 | 2,439.7 | 3.03 | 340 | 0 | — | 0 | 0 | 150 | 67.5 | 2,917.0 |
| `belt_ceres` | 0.284 | 469.7 | 92.6 | 130 | 0 | — | 0 | 0 | 50 | 22.5 | 347.0 |
| `belt_psyche` | 0.124 | 111.0 | 46.2 | 130 | 0 | — | 0 | 0 | 25 | 11.25 | 106.0 |
| `jupiter_io` | 1.796 | 1,821.6 | 75.3 | 110 | 0 | — | 0 | 0 | 100 | 45.0 | 1,761.0 |
| `jupiter_europa` | 1.315 | 1,560.8 | 32.0 | 102 | 0 | — | 0 | 0 | 100 | 45.0 | 1,389.0 |
| `jupiter_ganymede` | 1.428 | 2,634.1 | 26.8 | 110 | 0 | — | 0 | 0 | 120 | 54.0 | 1,895.0 |
| `jupiter_callisto` | 1.235 | 2,410.3 | 10.5 | 108 | 0 | — | 0 | 0 | 120 | 54.0 | 1,684.0 |

*(Phobos `0.0057`, Deimos `0.0030`, Trojans `0.018..0.024`, and NEAs `0.00005..0.00629 m/s^2` are airless microgravity bodies.)*

---

## 5. Thermodynamics, Cryogenics, Industrial Primitives & Comms

- **Eclipses & Stefan-Boltzmann `T^4` Thermal Bus (`8` substeps/tick):**
  - `ContinuousOrbital` nodes average their sunlit duty-cycle continuously over each `8.64 h` tick (`~0.66` LEO, `~0.86` MEO, `~0.88..0.98` SSO, `~0.96..0.995` GEO, `~0.60` LLO, `~0.66` LMO, `1.00` SEL-1/EML-4/Gateway); surface nodes experience real diurnal nights and `40 K` PSR permanent shadow.
  - Radiative rejection: `Q_rad = P_rad_cap * louver(T_bus) * (T_bus^4 - T_sink^4) / 9.190e9`, with `louver = clamp((T_bus - 268) / 18, 0.045, 1.0)`.
  - MLI conductive leak: `Q_mli = (0.011 + 0.00075 * m_proxy) * (T_bus - T_env)`.
  - Radiative cold sinks `T_sink`: `40 K` PSR craters, `95..112 K` Jovian/Trojans, `112..135 K` Main Belt, `165..212 K` MEO/GEO/Halo/SEL-1, `245..265 K` sunlit LEO (`195 K` umbra).
  - Bus operating limits: freeze damage `< 218 K`; cold-electrolyte battery derating `< 238 K` (`1 / (1 + 0.22*d + 0.045*d^2)`, `d = 238 - T_bus`); nominal `238..345 K`; thermal throttle `345..410 K`; thermal runaway damage `> 395 K` (`-28%` health/tick; `health <= 0.05` becomes orbital wreck/debris).
  - Active cryocooler electrical draw `cryocooler_kw` rejects `1.15 * cryocooler_kw` thermal load into the assembly's own bus radiator.
- **Second-Law Carnot ZBO Cryogenics (`[LOX 90.2 K, LH2 20.3 K, LCH4 111.6 K]`):**
  - `COP_i = clamp(0.28 * T_boil_i / max(15.0, T_hot - T_boil_i), 0.005, 1.20)`, `P_zbo_elec_i = Q_leak_i / COP_i`.
  - Relief valves vent vapor when ullage `> 285 kPa` (`H_fg = [59.2, 123.9, 141.7] kWh/t`).
- **Industrial Primitives:**
  - `mass_driver`: `<= 25 t` per module per shot, `0.0 t` propellant, `E_kWh = (0.5 * m_tonnes * 1000 * v_launch_ms^2) / (3.6e6 * 0.62)`.
  - `compute_cluster`: `180 kWe` continuous draw (`4.5 PFLOPs` nominal) × thermal junction factor (`1.0` in `218..=335 K`, linear derate `335..385 K`, `0.0` outside) × `high_gain_pass` downlink cap (`min(raw_PFLOPs, pass_bandwidth_kbps / 1200.0)`).
  - `solar_power_transmitter`: continuous power beaming (`MWh/tick`) scaled by orbital coupling (`geo_ring 1.00`, `meo_ring`/`sso_polar 0.88`, LEO `0.62`) × geometric eclipse flux.
  - Zero-G manufacturing (`zero_g_semiconductors`, `zblan_fiber`, `zero_g_biopharma`): requires undisturbed orbital microgravity and physical reentry return to Earth for export settlement.
- **3-Tier Ground-Station Pass & Friis `1/r^2` Model:**
  - Each operational Earth ground dish (`150 Mbps`) rotates `129.6 deg/tick` with a `+-118 deg` longitudinal visibility cone (`angular_diff(lon_deg + 129.6 * tick, target_ecliptic_lon_deg) <= 118 deg`).
  - `high_gain_pass`: `BW_raw = (max(25.0, dish_mbps) * 1000.0) / (max(0.015, r_AU)^2 * 400.0)`, `pass_bandwidth_kbps = clamp(BW_raw * (1.35 if relay_boosted else 1.0), floor_kbps, 500000)` (`floor_kbps = 25000` for `r_AU <= 0.02`, `80` deep space). Round-trip light lag: `ceil(2 * light_time_s / 31104)` ticks.
  - `low_rate_beacon`: `8.0 kbps` housekeeping beacon; remote commands enter store-and-forward `command_queue`.
  - `occluded_blackout`: lunar far-side (`cos(lat) * cos(lon) < -0.05` or `farside_relay`) without a lunar/L2/L4 relay, or `3.5 deg` solar conjunction without a non-collinear relay. Onboard `step_site` and `step` continue running locally at zero lag.

---

## 6. Market Mechanics & Net Economic Value (`NEV`)

- **Terrestrial Spot (`spot_trade`):** Mid prices live in `GET /v1/catalog` `.spot_prices_by_hub`. Earth buys execute at ask (`1 + bid_ask_spread / 2 = 1.07x` mid) × continuous path-independent exponential AMM impact (`k = 0.00026` chemical propellants, `k = 0.0052` xenon/metals/parts) × regional spaceport multiplier. Non-export goods sold back to Earth take a `0.50x` scrap haircut.
- **4 Elastic Civilizational Export Demand Curves (`GET /v1/market/macro`):**
  `P(Q_world) = P_base / (1.0 + 0.65 * (Q_world / Q_cap(tick)))`
  - `beamed_energy`: `$480/MWh` base (`Q_cap` `115 -> ~161 MWh/tick`)
  - `orbital_compute`: `$620/PFLOP-tick` base (`Q_cap` `90 -> ~128 PFLOP/tick`)
  - `zero_g_manufacturing`: `$175,000/t` ZBLAN index base (`zero_g_semiconductors $137,700/t`, `zblan_fiber $175,000/t`, `zero_g_biopharma $241,800/t`; `Q_cap` `62 -> ~223 t`)
  - `rare_metals`: `$105,000/t` PGMs index base (`refined_rare $58,500/t`, `thorium_isotopes $92,000/t`, `pgms $105,000/t`; `Q_cap` `135 -> ~432 t`)
- **Uniform-Price Batch P2P Orderbook:** Clears once per tick at a single volume-maximizing uniform price `P*` per `(node_id, commodity)`, `50 bps` (`0.5%`) clearing fee, physical custody enforced, self-trade blocked.
- **Net Economic Value (`NEV`):**
  `NEV = Liquid Cash + Escrowed Cash + Appraised Active Off-Earth Infrastructure (1.10x active; <= 5% health wrecks 0.05x) + Active Fleets, Stowed Kits, Recovered Boosters & Secondary Earth Pads + Conservative Hub Stockpiles - Credit Debt`
