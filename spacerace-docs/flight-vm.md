# Space Race `v18.4` — Onboard Python-Subset VM & HITL Qualification Stand Spec

Every vehicle and off-Earth industrial installation begins with an **empty** deterministic Python-subset onboard computer. There are **no built-in autopilots**, **no auto-SECO**, **no default retrograde steering**, and **no pre-solved guidance helpers** in `telem`.

---

## 1. Deterministic Python-Subset VM Grammar & Budgets

- **Entry Points:**
  - Flight software (`upload_flight_software`): `def step(telem, mem): -> dict` (invoked every `0.5 s` RK4 step)
  - Site autonomy (`upload_site_autonomy`): `def step_site(telem, mem): -> dict` (invoked once per simulation tick at zero light-time lag; mandatory on all off-Earth mining, refining, fabrication, shipyard, rover, relay, catapult, power-beaming, and compute assemblies)
- **Resource Budgets:**
  - Max source size: `24,576 bytes`
  - Flight VM: `4,000 ops/step`, `12,000,000 ops/flight`, `65,536 bytes` persistent `mem`
  - Site VM: `2,400 ops/tick`, `16,384 bytes` persistent `mem`
  - Max recursion depth: `16`; max collection length (`list`/`dict`): `256`
  - **Failure / Latching Behavior:** If `step_site` raises a runtime `VmError` or `sel_latched == True`, previous actuator commands remain latched at full power draw until cleared.
- **Supported Grammar:**
  - `import math`, `def`, `return`, `if / elif / else`, `while`, `for x in range(...) / list`, `break`, `continue`, `pass`
  - Arithmetic: `+`, `-`, `*`, `/`, `//`, `%`, `**`; augmented assignment: `+=`, `-=`, `*=`, `/=`
  - Boolean & membership: `and`, `or`, `not`, `in`, `not in`, comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`), ternary `a if c else b`
  - Types: IEEE-754 `f64` floats, ints, bools, strings, `None`, `list`, `dict` (`d[k]`, `d.get(k, default)`)
- **Builtins & Constants:**
  `abs`, `fabs`, `sqrt`, `sin`, `cos`, `tan`, `asin`, `acos`, `atan`, `atan2`, `hypot`, `exp`, `log`, `log10`, `pow`, `floor`, `ceil`, `round`, `radians`, `degrees`, `clamp(x, lo, hi)`, `min`, `max`, `sum`, `len`, `int`, `float`, `bool`, `isnan`, `isinf`, `range`, `math.pi`, `math.e`, `math.tau`
- **NOT Supported (Compile Error — `400 compile_error`):**
  `is` / `is not` *(use `== None` / `!= None`)*, `lambda`, `class`, `try` / `except` / `finally`, `with`, `global` / `nonlocal`, `del`, `assert`, `yield`, augmented operators `//=`, `%=`, `**=`, external imports, or I/O.

---

## 2. Flight Computer `step(telem, mem)` Raw I/O Contract

### 2.1 Raw `telem` Input Dictionary Keys

> **Zero pre-solved guidance helpers:** `telem` intentionally omits `apoapsis_m`, `periapsis_m`, `target_orb_vel_ms`, `max_accel_ms2`, `twr_local`, `stopping_dist_m`, and `mars_retro_required`. Derive orbital elements via vis-viva from `(r_m, body_radius_m, body_mu_m3_s2, v_radial_ms, v_tangential_ms)` and braking curves from `(max_thrust_kn, single_engine_thrust_kn, mass_t, local_g_ms2, v_surface_ms, alt_m)`.

- **Kinematics & Planetary Constants:**
  `phase` (`str`), `body_id` (`str`), `t` (`s`), `alt_m`, `r_m`, `body_radius_m`, `body_mu_m3_s2`, `body_g_ms2` *(alias `gravity_ms2`)*, `local_g_ms2`, `rot_vel_ms`, `escape_vel_ms`, `target_alt_m`, `downrange_m`, `pad_error_m`, `v_radial_ms`, `v_tangential_ms`, `v_rel_tangential_ms`, `v_surface_ms`, `v_air_ms`, `wind_shear_ms`, `orbital_speed_ms`, `speed_ms` *(inertial during `ascent`; surface-relative during landing/reentry)*.
- **Aerodynamics, Thermal & Propulsion:**
  `mach`, `dyn_pressure_pa`, `max_q_limit_pa`, `aoa_deg`, `atm_pressure_pa`, `heat_flux_wm2`, `convective_heat_wm2`, `radiative_heat_wm2`, `ablator_remaining_t`, `g_load`, `mass_t`, `stage_idx`, `stage_fuel_t`, `engine_count`, `single_engine_thrust_kn`, `min_throttle` (`0.32`), `max_thrust_kn`, `isp_eff_s`, `nozzle_eps`, `fairing_attached`.
- **EDL, Terrain & CW Docking:**
  `max_touchdown_speed_ms`, `chutes_deployed`, `chute_max_mass_t`, `terrain_slope_deg`, `boulder_hazard`, `anchor_required_above_ms`, `anchor_grapple_armed`, `rel_x_m`, `rel_y_m`, `rel_vx_ms`, `rel_vy_ms`, `range_m`, `closing_speed_ms`, `cone_angle_deg`, `mean_motion_rad_s`, `max_rcs_accel_ms2`, `rcs_fuel_t`.

### 2.2 Return Command Dictionary by `FlightPhase`

| `FlightPhase` | Return Keys & Valid Ranges | Strict Enforcement Notes |
| :--- | :--- | :--- |
| `ascent` | `{"throttle": 0.0 \| 0.32..1.0, "active_engines"?: 1..=N, "pitch_deg": -90.0..90.0, "stage_sep"?: bool, "fairing_jettison"?: bool}` | **No auto-SECO:** must explicitly command `throttle: 0.0` once inside the valid orbit envelope. |
| `booster_landing` | `{"throttle": 0.0 \| 0.32..1.0, "active_engines"?: 1..=N, "pitch_deg": -180.0..180.0}` | **No default retrograde:** omitted `pitch_deg` holds neutral `+90 deg` radial attitude; compute retrograde steering explicitly. |
| `atmospheric_reentry` | `{"aoa_cmd_deg": -30.0..30.0, "bank_deg": -180.0..180.0, "throttle"?: 0.0 \| 0.32..1.0, "active_engines"?: 1..=N}` | Modulate lift/bank for heating & G-load; command retro-propulsion where required by vehicle mass / atmosphere. |
| `powered_descent` | `{"throttle": 0.0 \| 0.32..1.0, "active_engines"?: 1..=N, "pitch_deg": -180.0..180.0, "divert_cmd_ms"?: 0.0..12.0, "anchor_grapple"?: bool}` | **No default retrograde:** omitted `pitch_deg` holds `+90 deg`. Set `anchor_grapple: True` below `40 m` on microgravity bodies (`g0 < 0.05 m/s^2`). |
| `orbital_docking` | `{"thrust_x": -1.0..1.0, "thrust_y": -1.0..1.0}` | Normalized translational RCS commands (`* max_rcs_accel_ms2`) in the Clohessy-Wiltshire Hill frame. |

---

## 3. Edge Site Autonomy `step_site(telem, mem)` I/O Contract

- **`telem` Sensor Keys:**
  - *Environment & Power:* `tick`, `node_id`, `in_transit`, `solar_flux`, `ticks_to_lighting_change`, `env_temp_k`, `ambient_temp_k`, `bus_temp_k`, `solar_gen_kw`, `nuclear_gen_kw`, `base_draw_kw`, `recipe_energy_mult`, `full_duty_draw_kw`, `heat_gen_kw`, `heat_reject_kw`, `battery_kwh`, `battery_cap_kwh`, `battery_pct`, `last_power_ratio`, `last_thermal_ratio`.
  - *Thermal, Cryo, Hardware & Hazards:* `loop_a_kpa`, `loop_b_kpa`, `coolant_loop_cmd`, `heater_kw_cmd`, `cryocooler_kw_cmd`, `lox_ullage_kpa`, `lh2_ullage_kpa`, `lch4_ullage_kpa`, `fuel_lox_t`, `fuel_lh2_t`, `fuel_lch4_t`, `drill_rpm`, `drill_bit_temp_k`, `auger_glaze_mm`, `auger_motor_amps`, `stack_fouling`, `stack_temp_k`, `cell_voltage_v`, `solar_dust_coat`, `gimbal_az_deg`, `edac_seu_count`, `sel_latched`, `health`, `tps_integrity`, `repair_parts_needed_t`, `flare_active`, `cme_eta_ticks`, `in_conjunction`, `has_active_fault`, `anomaly_code`, `fault_stress`, `recipe_streak`, `orbital_debris_t`, `collision_risk_pct`, `public_beacon`, `storage_used_t`, `storage_cap_t`, `inv_<commodity>` (all 18), `dep_<commodity>` (`regolith`, `water_ice`, `rare_earths`, `thorium_isotopes`, `pgms`).
- **Return Actuator Keys:**
  `{"duty_cycle"?: 0.0..1.5, "enabled"?: bool, "priority"?: 1..5, "recipe"?: str, "extract_target"?: str, "power_beam_target_node"?: str, "auto_repair"?: bool, "repair_kw"?: 0.0.., "heater_kw"?: 0.0..150.0, "cryocooler_kw"?: 0.0..120.0, "coolant_loop"?: 0|1|2|3 | "stowed"|"loop_a"|"loop_b"|"dual", "drill_rpm"?: -120.0..180.0, "bakeout_kw"?: 0.0..50.0, "purge_valve_open"?: bool, "eds_dust_sweep_kw"?: 0.0..25.0, "gimbal_dither"?: bool, "edac_scrub"?: bool, "avionics_power_cycle"?: bool, "evade_conjunction"?: bool, "vent"?: {commodity: tonnes}}`
  *(Note: `"vent"` drains matching node inventory first before assembly tanks.)*

---

## 4. Metered Stateless HITL Qualification Stands

Both stands share a per-company **`Semaphore(2)`** concurrency limit and **`16 runs / 10 ticks`** token-bucket quota (`429` with `retry_after_ticks` when exhausted; `402` if `cash < fee`). **Build a local white-box simulator from `/docs/physics` for `$0` rapid iteration and reserve HITL stands for final qualification.**

> **Field Naming Note:** `upload_*` actions use `source`; the flight stand uses `script` / `booster_script` (aliases `program_source` / `booster_source`); the autonomy stand uses `code` (aliases `script`, `source`, `program_source`).

### 4.1 Flight Qualification Stand (`POST /v1/company/test-stand/flight`, `$2,000/run`)

| Field | Type / Range | Notes |
| :--- | :--- | :--- |
| `blueprint_id` | string, **required** | `bp-*` id or blueprint name. |
| `phase` | **required** enum | `ascent \| booster_landing \| powered_descent \| atmospheric_reentry \| orbital_docking`. |
| `body_node_id` *(aliases `body_id`, `node_id`, `target_node`)* | string, default `"earth"` | `"earth"` resolves to `home_spaceport_id`; named surface sites (`shackleton_rim`, `mars_jezero`, `site:{body}:{lat}:{lon}`) populate real `terrain_slope_deg` & `boulder_hazard`. |
| `spaceport_id` | string? | Overrides `body_node_id` for Earth launch-site elevation, latitude & weather. |
| `wind_shear_ms` | f64? | Defaults to the spaceport's live synoptic wind shear. |
| `launch_azimuth_deg` | f64? | Validated against spaceport `[min_azimuth_deg, max_azimuth_deg]` (`400`, `$0` if outside); when omitted on an Earth spaceport, defaults to `90°` clamped into `[min_azimuth_deg, max_azimuth_deg]`. |
| `payload_mass_t` | f64 `0..=10000`, default `0` | Clamped to `5,000 t`. |
| `script` / `program_id` | **required** *(see `booster_script`)* | `def step(telem, mem):` source or uploaded `gnc-*` id/name. |
| `booster_script` / `booster_program_id` | optional | On `ascent`: Stage-1 recovery program executed after SECO if Stage 1 is reusable with `> 0.1 t` fuel left. On `booster_landing`: fallback if `script`/`program_id` omitted (standalone `booster_landing` starts Stage 1 at `62 km` alt, `95 km` downrange, `v_r = +380 m/s`, `v_t = v_rot + 1550 m/s`). |
| `entry_speed_ms` / `entry_fpa_deg` | f64? (`100..=30000` / `-89..=-0.1`) | `atmospheric_reentry` interface state (defaults `1.03 * v_circ`, `-3.5 deg`). |
| `fuel_fraction` | f64? | Scales propellant mass while preserving 100% dry mass. |
| `dispersion_seed` *(alias `seed`)* | u64? | Omitted => nominal deterministic run. |

### 4.2 Site Autonomy Qualification Stand (`POST /v1/company/test-stand/autonomy`, `$750/run`)

| Field | Type / Range | Notes |
| :--- | :--- | :--- |
| `code` / `program_id` | one **required** | `def step_site(telem, mem):` source or uploaded `edge-*` id/name. |
| `scenario` | enum, default `lunar_night` | `lunar_night \| cme_storm \| cryo_boiloff \| silica_glaze \| high_heat \| kessler_debris \| orbital_conjunction`. |
| `ticks` | u32 `1..=72`, default `72` | `0` -> `400`; values `> 72` clamped. |
| `seed` | u64?, default `42` | Deterministic scenario noise seed. |

### 4.3 Exact Refund & Billing Policy

| Outcome | HTTP | Charged | Quota Consumed |
| :--- | :---: | :---: | :---: |
| Invalid body / out-of-range field / invalid azimuth corridor / unknown `scenario` | `400 bad_request` | `$0` | no |
| Unknown `program_id` / `booster_program_id` | `400 unknown_program` | `$0` | no |
| Missing required program (`booster_landing` without `script` or `booster_script`) | `400 missing_program` | `$0` | no |
| Flight `script` / `booster_script` or Autonomy `code` compile error (`field`, `line` reported) | `400 compile_error` | `$0` | no |
| Insufficient cash / rate limit / concurrency | `402` / `429` | `$0` | no |
| Worker unavailable or timeout | `503` | `$0` | refunded |
| Completed run — any outcome, including runtime `script_error` / `vm_error` | `200` | `$2,000` / `$750` | yes |
