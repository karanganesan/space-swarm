# Space Race 18.4 flight specification

See [verified sources](verification.md) and [integration choices](plan.md). The simulator covers Earth ascent. Other phases below are reference material.

## 1. Starter Lifter at Jiuquan

At tick 828 the starter was at Jiuquan with zero fuel and health 1.0. The local baseline uses a fully fueled copy. See [weather observations](reference/observations.json).

### 1.1 Blueprint from the team telemetry fixture

```json
{
  "name": "Starter Lifter Mk-I",
  "dry_mass_t": 47.443297658862875,
  "propellant_capacity_t": 520.0,
  "cargo_capacity_t": 13.5,
  "fairing":    {"diameter_m": 4.8, "length_m": 12.5, "mass_t": 1.6153846153846154, "max_q_pa": 54000.0},
  "heatshield": {"diameter_m": 0.0, "ablator_mass_t": 0.0, "lift_to_drag": 0.0, "has_chutes": false},
  "stages": [
    {"name": "Booster-S1", "propellant": "methalox", "propellant_mass_t": 410.0,
     "engine_count": 9, "thrust_per_engine_kn": 890.0, "nozzle_expansion_ratio": 16.0,
     "reusable": true,  "dry_mass_t": 31.62721739130435},
    {"name": "Upper-S2",   "propellant": "hydrolox", "propellant_mass_t": 110.0,
     "engine_count": 2, "thrust_per_engine_kn": 580.0, "nozzle_expansion_ratio": 78.0,
     "reusable": false, "dry_mass_t": 9.988695652173911}
  ],
  "booster_isp_s": 356.55777733915437, "booster_thrust_kn": 8010.0,
  "isp_s": 463.79071745549703, "thrust_kn": 1160.0,
  "has_booster_stage": true, "vacuum_only": false, "frame": "frame_launcher",
  "import_cost": 199088.90033444815
}
```

Note: the fairing's `max_q_pa` is **54,000 Pa**. That is higher than the 52,000 Pa default.

From the portal quickstart:
- 13.5 t LEO class; 14 m² solar, 12 m² radiator.
- Propellant split: S1 410 t = 319.8 t lox + 90.2 t lch4; S2 110 t = 94.27 t lox + 15.73 t lh2.
- Full fuel order: 415 t LOX, 91 t LCH4, 16 t LH2 (refuel 414.1 / 90.2 / 15.8). RP-1 does not fuel this rocket.

### 1.2 Home spaceport `earth_jiuquan` (exact)

| Field | Value |
|---|---|
| Name | Jiuquan Satellite Launch Center, Gobi Desert, China |
| lat / lon | **40.96°** / 100.298° |
| elevation_m | **1000.0** |
| Azimuth corridor | **40° … 175°** |
| base_clear_weather_prob | 0.88 |
| manufacturing / propellant cost mult | 0.84 / 0.88 |
| Weather @ tick 427–439 | clear, wind_shear_ms **6.22**, cloud 0.036, lightning 0.0 (earlier snapshot: 19.44 m/s) |

All 50 spaceports are in `../spacerace-docs/catalog.json` → `earth_spaceports[]`.

### 1.3 Derived numbers for this rocket at this pad (computed from the formulas below; rounded for display, test against checks.json)

| Quantity | Value |
|---|---|
| Other dry mass (frame/avionics on the top stage) = 47.4433 − (31.6272 + 9.9887 + 1.6154) | **4.2120 t** |
| Gross lift-off mass (no payload, full tanks) | **567.443 t** |
| Pad ambient pressure (h_asl = 1000 m) | 90,365.66 Pa; ρ = 1.09250 kg/m³ |
| S1 Isp_vac (ε 16) | 356.5578 s (matches `booster_isp_s`) |
| S1 nozzle η at pad | 0.857127 → Isp_eff 305.62 s |
| S1 thrust at pad (9 engines) | 6,865.6 kN (8,010 kN in vacuum) |
| **Pad thrust-to-weight** | **1.234** |
| S1 mass flow (any altitude, full throttle) | 2.2908 t/s → **179.0 s** full-throttle burn |
| S1 Δv (vacuum, ideal) | 4,483 m/s |
| S2 Isp_vac (ε 78) | 463.7907 s (matches `isp_s`) |
| S2 stack mass after staging (fairing still on) | 125.816 t |
| S2 thrust-to-weight (vacuum) | **0.94**, initially below unity |
| S2 mass flow | 0.2550 t/s → **431.3 s** burn |
| S2 Δv (vacuum, ideal; fairing on / jettisoned) | 9,432 / 9,863 m/s |
| Approx. ascent Δv needed (server hint) | **9,100 m/s** |
| Stage dry floors from §3.3 formula | S1 31.6272 t, S2 9.9887 t (exact match: the blueprint uses the floor) |
| A_ref (fairing 4.8 m) | 18.0956 m² |
| Fineness L/D = 12.5/4.8 | 2.604 → C_d_base 0.21069 |
| v_circ at 145 / 220 / 400 km | 7,821.3 / 7,776.7 / 7,672.6 m/s |

Note: `dm/dt = −F/(Isp_eff·g0)`, and F and Isp_eff are both scaled by the same nozzle η. So mass flow does not depend on altitude: it is `F_vac·throttle·(active/N)·thrust_disp / (Isp_vac·g0)`.

### 1.4 Launch azimuth from Jiuquan

- `cos(inc) = cos(40.96°)·sin(az)`, `v_rot = 465.1·cos(lat)·sin(az)`.
- az 90° → inc 40.96°, v_rot 351.23 m/s.
- **To `leo_return` (51.64°): az 55.266° or 124.734°**, both inside the corridor, v_rot 288.64 m/s. A direct launch is possible.
- az 40° → inc 60.96°, v_rot 225.77 m/s.
- `leo_equatorial` (2.5°), `leo_freeflyer` (28.5°) and `sso_polar` (97.6°) cannot be reached directly from 40.96° N inside a 40–175° corridor. They need an upper-stage plane change: `dv_plane = 2·v_orb·sin(|Δinc|/2)`.

Use [checks.json](reference/checks.json) for both unrounded azimuths. The angles above are display values only. Inclination matching alone does not imply a rendezvous.

## 2. Time and constants

| Constant | Value |
|---|---|
| Flight step dt | **0.5 s** (RK4) |
| Tick | 8.64 h sim = 31,104 s; live server currently `tick_ms` 2,500 |
| Match | 10,080 ticks (~10 sim years) |
| G0 | 9.80665 m/s² |
| MU_EARTH | 3.986004418e14 m³/s² |
| MU_MOON | 4.9048695e12 m³/s² |
| MU_MARS | 4.282837e13 m³/s² |
| MU_SUN | 1.32712440018e11 km³/s² |
| MU_JUPITER | 126,686,534.0 km³/s² |
| Earth rotation | 360°/23.93447 h (129.954830836°/tick); equatorial surface speed 465.1 m/s |

## 3. Bodies, propellants, dry mass

### 3.1 Planetary table (physics.md §4 plus MCP `get_flight_computer_spec`)

| Body | g0 | R km | rot_vel m/s | T0 K | ρ0 | p0 Pa | H m | atm_top km | k_SG | parking km | min_safe_peri km | v_circ | touchdown max |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| earth | 9.80665 | 6371.0 | 465.1·cos(lat) | 288 | 1.225 | 101,325 | 8,400 | 110 | 1.7415e-4 | 220 | 145.0 | 7772.5 | — |
| moon | 1.625 | 1737.4 | 4.62 | 210 | 0 | — | — | 0 | 0 | 100 | 45.0 | 1634.0 | 7.5 |
| mars | 3.721 | 3389.5 | 241.2 | 215 | 0.020 | **610** | 11,100 | 115 | 1.90e-4 | 250 | 150.0 | 3430.0 | 7.5 |
| venus | 8.870 | 6051.8 | 1.81 | 310 | 1.100 | **95,000** | 14,500 | 180 | 1.90e-4 | 300 | 215.0 | 7152.0 | — |
| mercury | 3.700 | 2439.7 | 3.03 | 340 | 0 | — | — | 0 | 0 | 150 | 67.5 | 2917.0 | 7.5 |
| belt_ceres | 0.284 | 469.7 | 92.6 | 130 | 0 | — | — | 0 | 0 | 50 | 22.5 | 347.0 | 7.5 |
| belt_psyche | 0.124 | 111.0 | 46.2 | 130 | 0 | — | — | 0 | 0 | 25 | 11.25 | 106.0 | 7.5 |
| jupiter_io | 1.796 | 1821.6 | 75.3 | 110 | 0 | — | — | 0 | 0 | 100 | 45.0 | 1761.0 | 7.5 |
| jupiter_europa | 1.315 | 1560.8 | 32.0 | 102 | 0 | — | — | 0 | 0 | 100 | 45.0 | 1389.0 | 7.5 |
| jupiter_ganymede | 1.428 | 2634.1 | 26.8 | 110 | 0 | — | — | 0 | 0 | 120 | 54.0 | 1895.0 | 7.5 |
| jupiter_callisto | 1.235 | 2410.3 | 10.5 | 108 | 0 | — | — | 0 | 0 | 120 | 54.0 | 1684.0 | 7.5 |

gamma_R: Earth 401.8, Mars/Venus 250.0; airless bodies use a_sound 300 m/s. Microgravity bodies: Phobos 0.0057, Deimos 0.0030, Trojans 0.018–0.024, NEAs 0.00005–0.00629 m/s².

⚠️ **Repo mismatch:** `groundseg/astro/constants.py` sets Venus `p0_pa = 9.2e6`. The live MCP spec says **95,000 Pa**. Earth runs are unaffected.

### 3.2 Propellants

| Propellant | Base vac Isp s | tank_mass_frac | lox_frac | Fuel | Gate |
|---|---|---|---|---|---|
| kerolox | 342.0 | 0.042 | 0.720 | rp1 | Earth/orbital |
| methalox | 378.0 | 0.048 | 0.780 | lch4 | Earth/orbital |
| hydrolox | 455.0 | 0.075 | 0.857 | lh2 | Earth/orbital |
| lh2_ntp | 880.0 | 0.115 | 0.0 | lh2 | vacuum only |
| xenon_hall | 2900.0 | 0.110 | 0.0 | xenon | vacuum only |

### 3.3 Stage dry-mass floor

`m_dry = max(0.6, m_prop·tank_mass_frac·(0.82 if vacuum_built else 1) + m_eng + 0.004·(eps−8) + m_reuse + 0.45)`

- `m_eng` = `max(F_total_kN/1150, 0.08·N)` for chemical; `3.2 + F_total/95` for lh2_ntp; `0.8 + 0.45·F_total` for xenon_hall.
- `m_reuse` = `min(4.5, 0.6 + 0.012·m_prop)` if reusable, else 0.

Stage limits: S1 propellant (0.1, 650] t; S2+ (0.1, 320] t; engines 1–33; thrust per engine (0.05, 5000] kN; S1 total ≤ 26,000 kN; S2+ total ≤ 12,000 kN; ε 8–120; fairing diameter ≤ 9.5 m on Earth.

---

## 4. 0.5 s polar 2D RK4 flight engine (physics.md §4.1–4.2)

### 4.1 State and equations of motion

State `(r, θ, v_r, v_t)`; `downrange_m = θ·R_body`; pad initial state `(R_body, 0, 0, v_rot)`.

```
dr/dt     = v_r
dθ/dt     = v_t / r − v_rot / R_body
dv_r/dt   = (F_r + D_r)/m − μ/r² + v_t²/r
dv_t/dt   = (F_t + D_t)/m − v_r·v_t / r
F_r = F·sin(pitch),  F_t = F·cos(pitch)
```

Pitch ranges: ascent [−90, 90], default **+90**. booster_landing and powered_descent [−180, 180], ±180 = retrograde, default **+90** (not retrograde).

### 4.2 Vis-viva (the script must compute this itself; telem gives no apsides)

```
E = 0.5(v_r² + v_t²) − μ/r,   h = r·v_t
e = sqrt(max(0, 1 + 2·E·h²/μ²))
E < 0:  a = −μ/(2E),  apo = a(1+e) − R,  peri = a(1−e) − R
```

### 4.3 Atmosphere

```
h_asl = max(0, alt) + max(0, elevation_m)         (Jiuquan: +1000 m)
if h_asl >= atm_top: ρ = p = 0, T = max(190, T0 − 0.0055·12000)
H_eff = 1.04·H if h_asl < 12,000 else 0.90·H
tau   = clamp((atm_top − h_asl)/6000, 0, 1)
ρ = ρ0·exp(−h_asl/H_eff)·tau·atm_disp
p = p0·exp(−h_asl/H_eff)·tau·atm_disp
T = max(190, T0 − 0.0055·min(h_asl, 12000))
a = max(180, sqrt(gamma_R·T))
```

### 4.4 Wind (jet stream)

`(peak, width, amp)`: Earth (11500, 4200, 26.0), Venus (18000, 6000, 38.0), Mars (9000, 4500, 14.0). `z = (h_asl − peak)/width`.

- Live shear ≠ 0: `sign = −1 if wind_disp < −0.15 else +1`; `fade = clamp((atm_top − h_asl)/35000, 0, 1)`; `v_wind = sign·shear·(0.32 + 0.68·exp(−0.5z²))·fade·(1 + 0.10·wind_disp)`.
- Live shear = 0: `v_wind = wind_disp·amp·exp(−0.5z²)` (0 when unseeded).
- Dispersion ranges: `atm_disp` [0.985, 1.015], `thrust_disp` [0.990, 1.010], `wind_disp` [−1, 1].

### 4.5 Air-relative velocity, Q, AoA

```
v_air_t = v_t − v_rot·(r/R) − v_wind(h_asl)
v_air   = hypot(v_r, v_air_t),  M = v_air/a,  Q = 0.5·ρ·v_air²
fpa = atan2(v_r, v_air_t) if v_air > 15 else π/2
aoa = min(π, |pitch − fpa|) if v_air > 40 else 0
```

### 4.6 Ascent drag

```
A_ref = π·(max(1, D_fairing)/2)²     (unfaired: 16.0 m², f = 2.8)
f = clamp(L_fairing/D_fairing, 1.5, 12)
C_d_base  = clamp(0.34/sqrt(f), 0.14, 0.34)
C_d_trans = 0.28·exp(−((M − 1.05)/0.32)²)
C_d_sup   = 0.13/sqrt(max(0.3, M² − 0.85)) if M > 1.25 else 0
C_d = (base + trans + sup)·(1.0 if fairing attached else 2.75)
D = 0.5·ρ·v_air²·C_d·A_ref        (opposes air-relative velocity)
Unfaired heating: q_dot = k_SG·sqrt(ρ/1.5)·v_air³
```

Booster recovery drag: C_d 1.15, `A_ref = clamp(6.5 + 0.045·m_prop_s1_t, 7, 28)` m², `q_dot = k_SG·sqrt(ρ/2)·v_air³`, no synoptic wind.

### 4.7 Nozzle and throttle

```
eps_norm = clamp(ln(eps/8)/ln(15), 0, 1)
Isp_vac  = Isp_base·(0.91 + 0.13·eps_norm)
loss = clamp((p_amb/101325)·(0.045 + 0.0072·eps), 0, 0.72),  η = max(0.20, 1 − loss)
F_max = N·F_vac_per_engine·η·thrust_disp,  Isp_eff = Isp_vac·η
throttle > 0:  F = F_max·clamp(throttle, 0.32, 1.0)·(active_engines/engine_count)
dm/dt = −F/(Isp_eff·9.80665)
```

Throttle is `0.0` or `0.32..1.0`. Igniting vacuum-only propulsion at p_amb > 1,000 Pa → `rud_engine_atmospheric_block`.

---

## 5. Limits and success (physics.md §4.3, MCP spec)

### Ascent

- **RUD (vehicle destroyed)** if any of:
  - Q > `max_q_limit_pa`: blueprint 54,000 Pa, default 52,000; drops to **14,000 Pa** if the fairing is jettisoned in atmosphere.
  - Q > 5,000 Pa **and** Q·sin(aoa) > 0.30·max_q_limit.
  - Unfaired q_dot > 280,000 W/m².
  - Axial load > **13.0 g**.
- **Success:**
  - `target_alt = max(target_alt_m, atm_top + 35 km)` (Earth ≥ 145 km).
  - `periapsis ≥ min_safe_peri` (Earth 145 km; airless `max(5 km, 0.45·parking_alt)`).
  - **AND** e < 0.22.
  - **AND** apoapsis < 4·target_alt.
  - **AND** the script commands SECO (`throttle < 0.01`). There is no auto-SECO.

### Booster landing

- Requires S1 `reusable`, `stage_sep` with > 0.1 t fuel left, and a booster program.
- Limits: Q ≤ 72,000 Pa, load ≤ 14.5 g, touchdown `v_surface_ms` ≤ 3.5 m/s.
- Must land inside RTLS (pad_error ≤ 1,500 m) or ASDS (downrange 20,000–680,000 m).
- Standalone stand start state: 62 km altitude, 95 km downrange, v_r +380 m/s, v_t = v_rot + 1550 m/s.
- Payoff: a recovered core gives −62% on Stage 1's share of the next build.

### Atmospheric reentry

- `R_n = max(0.5, 0.45·D_shield)`, `A_s = π(D/2)²`.
- Convective heating: `q_conv = k_SG·sqrt(ρ/R_n)·v_air³`.
- Radiative heating (v_air > 9,500 m/s): `q_rad = 1.6e4·(ρ/0.002)^1.2·((v_air−8500)/1800)^5·min(4, R_n)`.
- Ablation when q > 140 kW/m²: `dm/dt = (q − 140000)·A_s/1.8e7` kg/s. Burn-through RUD if ablator ≤ 0 while q > 220 kW/m².
- Lift: `C_D_belly = 1.35 + 0.95·|aoa_cmd|/30`, `L_vert = D·(L/D)max·(aoa_cmd/30)·cos(bank)`.
- Limits: ≤ 14.5 g, touchdown ≤ 8.0 m/s. Chutes alone land ≤ 14.0 t on Earth/Venus and 0 t on Mars.
- Stand defaults: entry speed 1.03·v_circ, fpa −3.5°.

### Powered descent

- Touchdown ≤ 7.5 m/s where g0 ≥ 0.05. Microgravity: `clamp(0.45·v_esc, 1.2, 4.5)`, with `anchor_grapple: True` below 40 m.
- Slope ≤ 28°; `divert_cmd_ms` 0–12 below 800 m.

### Orbital docking (Clohessy-Wiltshire)

- `ẍ = 3n²x + 2n·v_y + a_x`, `ÿ = −2n·v_x + a_y`.
- |a| ≤ 0.45 m/s², Isp_rcs 290 s.
- Capture within 900 s: range ≤ 2.2 m, speed ≤ 0.45 m/s, cone ≤ 18°.

---

## 6. Onboard VM (flight-vm.md §1–2)

- Entry `def step(telem, mem): -> dict`, called every 0.5 s.
- Budgets: source ≤ **24,576 B**, **4,000 ops/step**, **12,000,000 ops/flight**, `mem` ≤ 65,536 B, recursion ≤ 16, list/dict ≤ 256.
- Allowed syntax:
  - `import math`, `def`, `if/elif/else`, `while`, `for … in range/list`, `break`, `continue`, `pass`
  - Arithmetic, comparisons, `and/or/not`, `in`, ternary
  - Augmented assignment: `+= -= *= /=` only
  - `d[k]`, `d.get`
- Builtins: abs fabs sqrt sin cos tan asin acos atan atan2 hypot exp log log10 pow floor ceil round radians degrees **clamp(x, lo, hi)** min max sum len int float bool isnan isinf range; math.pi/e/tau.
- Refused: `is`/`is not`, lambda, class, try, with, global, nonlocal, del, assert, yield, `//=` `%=` `**=`, other imports, I/O.

### 6.1 telem keys (ascent-relevant)

`phase, body_id, t, alt_m, r_m, body_radius_m, body_mu_m3_s2, body_g_ms2 (gravity_ms2), local_g_ms2, rot_vel_ms, escape_vel_ms, target_alt_m, downrange_m, pad_error_m, v_radial_ms, v_tangential_ms (inertial incl. rotation), v_rel_tangential_ms, v_surface_ms, v_air_ms, wind_shear_ms, orbital_speed_ms, speed_ms, mach, dyn_pressure_pa, max_q_limit_pa, aoa_deg, atm_pressure_pa, heat_flux_wm2, g_load, mass_t, stage_idx (0 = S1), stage_fuel_t, engine_count, single_engine_thrust_kn, min_throttle (0.32), max_thrust_kn (at current p_amb), isp_eff_s, nozzle_eps, fairing_attached`

Other phases add: `convective_heat_wm2, radiative_heat_wm2, ablator_remaining_t, max_touchdown_speed_ms, chutes_deployed, chute_max_mass_t, terrain_slope_deg, boulder_hazard, anchor_required_above_ms, anchor_grapple_armed, rel_x_m, rel_y_m, rel_vx_ms, rel_vy_ms, range_m, closing_speed_ms, cone_angle_deg, mean_motion_rad_s, max_rcs_accel_ms2, rcs_fuel_t`.

**Not provided:** apoapsis, periapsis, target orbital velocity, max accel, TWR, stopping distance.

### 6.2 Return commands

| Phase | Keys |
|---|---|
| ascent | `throttle` (0 or 0.32–1), `active_engines?` 1..N, `pitch_deg` −90..90, `stage_sep?`, `fairing_jettison?` |
| booster_landing | `throttle`, `active_engines?`, `pitch_deg` −180..180 |
| atmospheric_reentry | `aoa_cmd_deg` −30..30, `bank_deg` −180..180, `throttle?`, `active_engines?` |
| powered_descent | `throttle`, `active_engines?`, `pitch_deg`, `divert_cmd_ms?` 0–12, `anchor_grapple?` |
| orbital_docking | `thrust_x`, `thrust_y` (−1..1) |

---

## 7. Paid server test stand (the only server-side sim we can call)

`POST /v1/company/test-stand/flight`. Costs **$2,000 per run**. Max 2 concurrent, **16 runs per 10 ticks** shared with the autonomy stand. Also available as MCP tool `run_flight_qualification`.

| Field | Notes |
|---|---|
| `blueprint_id` | required (`bp_starter_lifter_mk1`) |
| `phase` | required |
| `body_node_id` | default `earth`, which resolves to home spaceport |
| `spaceport_id` | override pad |
| `wind_shear_ms` | default = live shear; **set 0 for calibration** |
| `launch_azimuth_deg` | validated against corridor (outside → 400, $0) |
| `payload_mass_t` | 0–10000, clamped 5000 |
| `script` / `program_id` | required |
| `booster_script` | optional S1 recovery after SECO |
| `entry_speed_ms`, `entry_fpa_deg` | reentry only |
| `fuel_fraction` | scales propellant |
| `dispersion_seed` | omit = nominal deterministic |

Billing: 400 errors (bad body, compile error, unknown program) cost $0 and use no quota; 402/429 cost $0; 503 is refunded; **any 200 result, including a crash or script error, is charged**. Never auto-retry a stand call.

Result fields (from `flight_playback` schema, protocol.md §5.6) to compare against the twin: `outcome, diagnostic, flight_time_s, peak_q_pa, peak_mach, peak_g_load, peak_heat_wm2, achieved_apoapsis_m, achieved_periapsis_m, delta_v_expended_ms, propellant_used_t, propellant_remaining_t, events[], telemetry[], booster_*`.

Free state pulls: compact telemetry 2 per 16 ticks, full 1 per 32 ticks. Beyond that, compact pulls cost $150–5,000 and full pulls $2,500–25,000.

---

## 8. What the docs do not pin down (must be calibrated)

1. Whether thrust, pitch, ρ and drag are **held constant across the 4 RK4 substeps** or re-evaluated each substep. The event cookbook's reference integrator holds forces and ρ fixed per step and recomputes drag magnitude, direction and gravity.
2. Whether **mass** is integrated inside RK4 or updated once per step. The cookbook omits the fuel update.
3. Ordering within a step: `step()` called before or after integration; when `stage_sep` and `fairing_jettison` take effect (same step or next).
4. Exact definition of **`g_load`** (thrust+drag over m·g0? axial only?).
5. Payload mass placement (riding on S2 with the "other dry" mass is the assumption).
6. What counts as "fairing jettisoned **in atmosphere**" for the 14 kPa rule (alt < atm_top? Q > 0?).
7. `target_alt_m` the stand uses for ascent (assumed Earth parking 220 km → apo cap 880 km).
8. How θ is affected by the `− v_rot/R` term at pad, and whether the pad holds the rocket until thrust exceeds weight.
9. VM op counting (the repo's `vm.py` approximates 6 ops per source line).

These points still require server evidence.

---

## 9. Variable map: sim state → every ascent `telem` key

The sim's internal state for ascent is:

```
r, θ, v_r, v_t              (RK4 state, SI units)
stage_idx, prop[stage]      (tonnes left per stage)
fairing_attached, t, mem
```

Fixed per run:

```
lat, az, elevation_m, live_wind_shear_ms
atm_disp, thrust_disp, wind_disp
payload_t, fuel_fraction
```

Stack mass:

```
m = Σ(attached stages: dry + prop) + other_dry 4.2120 t + fairing 1.6154 t (if attached) + payload
```

Confidence column:
- **D** = stated in the docs.
- **A** = our assumption, listed in §8. Calibrate it.

| telem key | Sim value | Conf |
|---|---|---|
| `phase` | `"ascent"` | D |
| `body_id` | `"earth"` | D |
| `t` | steps × 0.5 s | D |
| `r_m` | r | D |
| `alt_m` | r − 6,371,000 | D |
| `body_radius_m` | 6,371,000 | D |
| `body_mu_m3_s2` | 3.986004418e14 | D |
| `body_g_ms2`, `gravity_ms2` | 9.80665 | D |
| `local_g_ms2` | μ/r² (note: 9.8203 at r = R, not 9.80665) | D |
| `rot_vel_ms` | 465.1·cos(lat)·sin(az) | D |
| `escape_vel_ms` | sqrt(2μ/R) = 11,186.1 m/s ("surface escape speed") | A |
| `target_alt_m` | 220,000 (Earth parking alt) | A |
| `downrange_m` | θ·R | D |
| `pad_error_m` | abs(downrange_m) | D |
| `v_radial_ms` | v_r | D |
| `v_tangential_ms` | v_t (inertial, includes rotation) | D |
| `v_rel_tangential_ms` | v_t − v_rot·r/R in this model | A |
| `v_surface_ms` | hypot(v_r, v_rel_tangential_ms) | D |
| `v_air_ms` | hypot(v_r, v_t − v_rot·r/R − v_wind) | D |
| `wind_shear_ms` | v_wind(h_asl) from §4.4 | D |
| `orbital_speed_ms` | hypot(v_r, v_t) | D |
| `speed_ms` | = orbital_speed_ms during ascent | D |
| `mach` | v_air / a_sound (a = 336.9 m/s at pad, 298.66 above 110 km) | D |
| `dyn_pressure_pa` | 0.5·ρ·v_air² | D |
| `max_q_limit_pa` | 54,000 (fairing `max_q_pa`); 14,000 after an in-atmosphere jettison | D/A |
| `aoa_deg` | degrees(aoa) using the pitch in force this step | A (which pitch) |
| `atm_pressure_pa` | p(h_asl) | D |
| `heat_flux_wm2` | k_SG·sqrt(ρ/1.5)·v_air³ when unfaired; value while faired unknown (0?) | A |
| `g_load` | \|thrust + drag\| / (m·g0) | A |
| `mass_t` | m (tonnes) | D |
| `stage_idx` | 0 = S1, 1 = S2 (sent as a float) | D |
| `stage_fuel_t` | prop[stage_idx] | D |
| `engine_count` | N of active stage (float) | D |
| `single_engine_thrust_kn` | F_vac_per_engine·η(p) (× thrust_disp?) | A (disp) |
| `max_thrust_kn` | N·F_vac_per_engine·η(p) (× thrust_disp?) | A (disp) |
| `min_throttle` | 0.32 | D |
| `isp_eff_s` | Isp_vac·η(p) | D |
| `nozzle_eps` | ε of active stage | D |
| `fairing_attached` | bool | D |

Step-command effects:

| Command | Effect | Conf |
|---|---|---|
| `throttle` | 0 → no thrust; otherwise clamp(0.32, 1). SECO when < 0.01 | D |
| `active_engines` | scales F by active/N; default N | D |
| `pitch_deg` | clamp(−90, 90), default +90 | D |
| `stage_sep` | drop S1 dry + remaining prop; S2 becomes active (same step or next?) | A |
| `fairing_jettison` | drop 1.6154 t; drag ×2.75 if still in air; Q limit → 14 kPa if in atmosphere | D/A |

Values to send to the paid stand (`POST /v1/company/test-stand/flight`) so a run matches a local run:

| Stand field | Calibration value | Sim variable |
|---|---|---|
| `blueprint_id` | `bp_starter_lifter_mk1` | blueprint |
| `phase` | `ascent` | — |
| `spaceport_id` | `earth_jiuquan` | lat 40.96, elevation 1000 |
| `launch_azimuth_deg` | 90 (or 55.266) | az |
| `wind_shear_ms` | **0** | live_wind_shear_ms |
| `dispersion_seed` | omitted (nominal) | atm_disp = thrust_disp = 1, wind_disp = 0 |
| `payload_mass_t` | 0 | payload |
| `fuel_fraction` | omitted (1.0) | fuel_fraction |
| `script` | same source file as local | step() |
