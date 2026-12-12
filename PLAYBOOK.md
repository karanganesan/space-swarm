# Albion Winning NEV Playbook — Zero-Hardcoding 4.5-Hour Solar-System Dominance (`v18.4`)

> **Core Economic Thesis:** Net Economic Value (`NEV`) compounds fastest when we run a **zero-hardcoding, catalog-driven** industrial expansion across the entire solar system — adapting automatically to **any of the 50 Earth spaceports**, **any of the 96+ nodes & Land-Anywhere sites**, and **any live rival ecosystem**:
> 1. **Zero-idle passive income** first (Orbital AI Compute + Beamed Solar Power + Utility Tollbooths),
> 2. **High-multiplier crafting chains** (`7.22×` Zero-G Biopharma, `3.81×` ZBLAN Fiber, `3.43×` Zero-G Semis),
> 3. **Never crash a single market curve** (NMS Cobalt-crash discipline — rotate capital across all 4 elastic export curves as `Q_world / Q_cap` rises via `recommend_next_plays()`),
> 4. **Zero-fuel logistics, vacuum fabrication & reuse** (`-62%` recovered booster Stage 1 discount + `0.82×` dry-mass `$0`-cash orbital vacuum shipyards + `25 t/shot` lunar mass drivers),
> 5. **Dynamic deep-space expansion & 24/7 comms** (auto-selected opposite-longitude ground dish + exact `synodic_window_ticks()` transfer timing to Moon, Mars Sabatier ISRU, and Psyche/NEA PGMs), and
> 6. **Disciplined post-orbit leverage** (`$2.5M` Venture Credit + `1.10×` active off-Earth infrastructure NEV bonus) under strict **Navasini / Karan** human approval gating.

---

## 1. Zero-Hardcoding Architecture (Any Spaceport, Any Body, Any Rival)

| Module | Dynamic Capability |
| :--- | :--- |
| [`groundseg/astro/bodies.py`](groundseg/astro/bodies.py) | `SolarSystemCatalog` resolves all **50 Earth spaceports**, **96+ catalog nodes**, and arbitrary `site:<body_id>:<lat>:<lon>` Land-Anywhere coordinates; computes exact `synodic_window_ticks()` (e.g., Earth→Mars `~2,167 ticks`, LEO→Moon `~76 ticks`) and closed-form 2×2 `cw_two_impulse_dv()` rendezvous burns. |
| [`groundseg/strategy/playbook.py`](groundseg/strategy/playbook.py) | 6 catalog-backed, power/thermal-balanced blueprints (`playbook_blueprints()`), exact `zero_g_chain_economics()`, `plan_tollbooth_and_intel()`, and the 4-curve elastic market capital allocator `recommend_next_plays()`. |
| [`groundseg/daemon/nev_blitz.py`](groundseg/daemon/nev_blitz.py) | `FirstOrbitMission` (10) + `RfpSniperMission` (20) + `RevenueFleetMission` (30) + `ZeroGReturnMission` (40) + `TollboothIntelMission` (50) — dynamically priced from `w.home_spaceport_id`'s live `manufacturing_cost_mult`. |
| [`groundseg/daemon/explorer.py`](groundseg/daemon/explorer.py) | `discover_opportunities()` + `SolarExplorerMission` — dynamically picks opposite-longitude ground dishes for 24/7 `high_gain_pass`, equatorial launch partners when `|home_lat| > 15°`, lunar mass-driver sites, vacuum shipyards, Mars Sabatier CO₂ sites, Psyche/NEA PGM targets, and live rival consortium legs. |

---

## 2. The 6 Core Blueprints & Exact `catalog.json` Unit Economics

All blueprints are generated from `/v1/catalog` module specs, scaled dynamically by the active home spaceport's `manufacturing_cost_mult` (`0.84×..1.25×`), thermally balanced (`heat_reject >= heat_gen`), power balanced (`power_gen >= power_draw`), and schema-validated via `groundseg/actions.py:validate_action()`.

### Strategy 1 — Orbital AI Compute Farm (`albion_compute_sat`)
- **Modules:** `frame_orbital` + `compute_cluster` + 2×`solar_array` + `radiator` + `battery_bank` + `albion-site-guardian`
- **Specs:** `10.10 t` dry mass (**fits 1 Starter Lifter `<= 13.5 t`**), `240 kW` gen ≥ `185.5 kW` draw, `210 kW` reject ≥ `189 kW` heat (`1.0×` thermal factor).
- **Economics:** Base import `$161,000 × mfg_mult` (`$135,240` at `0.84×`, `$161,000` at `1.00×`). Earns `4.5 PFLOPs × $620 = $2,790/tick` (~`48–58` tick build payback + immediate `1.10×` active off-Earth NEV bonus).

### Strategy 2 — Space-Based Solar Power (`albion_power_sat`)
- **Modules:** `frame_orbital` + `solar_power_transmitter` (`420 kW` self-gen, `68 kW` heat) + `radiator` + `battery_bank` + `albion-site-guardian`
- **Specs:** `9.80 t` dry mass (**fits 1 Starter Lifter `<= 13.5 t`**), `420 kW` gen ≥ `17.5 kW` draw, `222 kW` reject ≥ `73 kW` heat.
- **Economics:** Base import `$127,000 × mfg_mult`. Earns `$1,707/tick` at `geo_ring` (`1.00` coupling × `0.98` sunlit) or `$1,411/tick` at `sso_polar` (`0.88` × `0.92`).

### Strategy 3 — Zero-G Microgravity Crafting Chain (`albion_biopharma_lab` + `albion_return_capsule`)
- **Lab:** `frame_orbital`, `fabricator`, `solar_array`, `radiator`, `battery_bank`, `cargo_bay` (`11.55 t <= 13.5 t`, `120 kW` gen ≥ `54.7 kW` draw, `186 kW` reject ≥ `48.2 kW` heat). *(Pair with `shipyard_core` for orbital shipyard microgravity recipes.)*
- **Return Capsule:** `albion_return_capsule` (`design_parametric_vehicle`, hydrolox deorbit stage, lifting `heatshield` `L/D=0.35`, `ablator=0.85 t`, `has_chutes=True`, bound to `albion-capsule`, strictly **`<= 14.0 t`** Earth parachute cap).

| Recipe ID | Output Commodity | Input BOM / Output Tonne | Earth Export Price / t | Value Multiplier |
| :--- | :--- | ---: | ---: | ---: |
| `zero_g_biopharma` | `zero_g_biopharma` | `$33,486.67` | `$241,800.00` | **`7.22×`** |
| `zblan_optical_fiber` | `zblan_fiber` | `$45,975.00` | `$175,000.00` | **`3.81×`** |
| `fabricate_zero_g_semiconductors` | `zero_g_semiconductors` | `$40,172.73` | `$137,700.00` | **`3.43×`** |

### Strategy 4 — Passive Utility Tollbooths & Survey Intel (`albion_relay_tollbooth`)
- **Modules:** `frame_orbital`, `comms_relay`, `sensor_suite`, `solar_array`, `battery_bank`, `radiator` (`8.55 t <= 13.5 t`).
- **Automation (`TollboothIntelMission` + `plan_tollbooth_and_intel()`):** Publishes `set_utility_tariff` (`public_access=True`, relay `$120/cmd`, power `$0.85/kWh`, depot LOX `$1,400/t`, pad `$4,500/landing`), `set_earth_pad_tariff`, and `publish_service_listing` (`survey_intel`, `depot_fuel`, `power_supply`) on `farside_relay`, `llo_depot`, `low_mars_orbit`.

### Strategy 5 — Cislunar Zero-Fuel Mass Driver & Orbital Vacuum Shipyard
- **Lunar Mass Driver (`albion_lunar_mass_driver`):** `frame_static`, `mass_driver`, `extractor`, 2×`solar_array`, `battery_bank`, `radiator` (`15.40 t`, `240 kW` gen ≥ `49.5 kW` draw). Fires up to **`25 t/shot`** at **`0.0 t` chemical propellant** (`62%` EM efficiency) from high-illumination polar sites (`shackleton_rim`, `malapert_ridge`, or top `rank_geoscan_sites` lunar cells).
- **Orbital Vacuum Shipyard (`albion_vacuum_shipyard`):** `frame_shipyard`, `shipyard_core`, 2×`solar_array`, `radiator`, `battery_bank` at `eml4_shipyard` / `lunar_gateway` / `llo_depot`. Fabricates deep-space vehicles with `use_local_fabrication=True` (**`$0` cash overhead**, **`0.82×` vacuum tank dry mass**).

### Strategy 6 — 4-Curve Elastic Capital Allocator & Rival Ecosystem Engine
- Every macro export curve obeys `P(Q_world) = P_base / (1.0 + 0.65 * (Q_world / Q_cap))`: `orbital_compute`, `beamed_energy`, `zero_g_manufacturing`, `rare_metals`.
- `recommend_next_plays()` monitors live `saturation_ratio = Q_world / Q_cap` from SQLite (`$0` DSN), emits `saturated_rotate` alerts above `65%`, and dynamically rotates `RevenueFleetMission` capital into under-saturated curves.
- `SolarExplorerMission` + `discover_opportunities()` dynamically discover rival companies, public utility listings, and open consortium legs (`claim_consortium_leg`) without hardcoding any competitor.

---

## 3. 4.5-Hour Dynamic Solar-System Execution Timeline

| Phase (Wall Time) | Solar-System Theater | Primary Milestones & Dynamic Decisions |
| :--- | :--- | :--- |
| **Phase 1: 0:00 – 0:45** | **Earth & LEO/GEO Beachhead** | Auto-detect home spaceport & `mfg_mult`; launch qualified `albion-ascent` + `albion-booster` to LEO (`-62%` booster recovery unlocked, `$2.5M` post-orbit Venture Credit unlocked); deploy initial `albion_compute_sat` + `albion_power_sat` + `albion-site-guardian`; open Earth pad & utility tariffs; start `RfpSniperMission`. |
| **Phase 2: 0:45 – 1:45** | **24/7 Comms + Cislunar Mass Driver & Vacuum Shipyard** | Build opposite-longitude secondary pad + `150 Mbps` ground dish (`find_opposite_longitude_spaceports`, `$900k`) for zero-blackout `high_gain_pass`; build equatorial launch partner if `|home_lat| > 15°`; use `synodic_window_ticks(LEO→Moon) ≈ 76 ticks` to deploy `albion_relay_tollbooth` (`farside_relay`), `albion_lunar_mass_driver` (`shackleton_rim` / top geoscan cell), and `albion_vacuum_shipyard` (`eml4_shipyard` / `llo_depot`, `$0` cash / `0.82×` dry mass local fab). |
| **Phase 3: 1:45 – 3:15** | **Zero-G Biopharma + Mars Sabatier ISRU & Psyche PGMs** | Launch `albion_biopharma_lab` + `<= 14 t` `albion_return_capsule` (`7.22×` biopharma return chain via `ZeroGReturnMission`); auto-window Mars transfer (`synodic_window_ticks ≈ 2,167 ticks`) for `albion_mars_sabatier_rig` (CO₂ methalox ISRU); dispatch `albion_asteroid_pgm_rig` to `belt_psyche` (`~1,269 ticks`) / nearest metallic NEA (`nea_1986da`, `nea_apophis`) for PGMs & thorium (`nuclear_core` / `ntp_thruster` BOM). |
| **Phase 4: 3:15 – 4:30** | **4-Curve Multi-World Dominance & Debt Paydown** | Monitor `gs playbook` continuously to rotate capital away from saturated curves; scale vacuum-built NTP/SEP bulk freighters; claim high-BPS rival consortium legs & snipe late-match high-ceiling RFPs; repay Venture Credit from surplus cash to maximize terminal `NEV`. |

---

## 4. Human Approval Gatekeeper Commands (Navasini & Karan Only)

**CRITICAL SAFETY RULE:** Every live launch, RFP bid bond, assembly build, Earth pad construction, consortium claim, spot trade, peering cap, or credit draw in `nev_blitz.py` and `explorer.py` routes strictly through `Dispatcher.submit(..., estimated_usd=...)` → `ApprovalGate`. Unapproved live actions pause safely with `status = awaiting_approval` (zero retry burn, never halts).

Authorized human approvers: **Navasini** (`navasini`) and **Karan** (`karan`). Autonomous agents cannot self-approve.

```bash
# 1. Inspect $0 read-only winning playbook & NEV Blitz preview
gs playbook
gs plan --profile nev-blitz

# 2. Check pending human approval requests queued by the daemon
gs approvals

# 3. Approve a specific request (interactive TTY only — Navasini or Karan)
gs approve <req_id> --by navasini
gs approve <req_id> --by karan

# 4. Or issue a time-bounded, budget-capped session grant
gs approve --by navasini --scope launch,spend --max-usd 1500000 --ttl-minutes 30 --reason "Solar Expansion Wave"

# 5. Revoke any active grant immediately
gs revoke <grant_id>
```
