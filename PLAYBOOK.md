# Albion Winning NEV Playbook — No Man's Sky → Space Race `v18.4`

> **Core Economic Thesis:** Net Economic Value (`NEV`) compounds fastest when we treat Space Race `v18.4` like a high-velocity industrial sandbox (No Man's Sky):
> 1. **Zero-idle passive income** first (Orbital AI Compute + Beamed Solar Power + Utility Tollbooths),
> 2. **High-multiplier crafting chains** (`7.22×` Zero-G Biopharma, `3.81×` ZBLAN Fiber, `3.43×` Zero-G Semis),
> 3. **Never crash a single market curve** (NMS Cobalt-crash discipline — rotate capital across all 4 elastic export curves as `Q_world / Q_cap` rises),
> 4. **Zero-fuel logistics & reuse** (`-62%` recovered booster Stage 1 discount + lunar electromagnetic mass driver), and
> 5. **Disciplined post-orbit leverage** (`$2.5M` Venture Credit + `1.10×` active off-Earth infrastructure NEV bonus) under strict **Navasini / Karan** human approval gating.

---

## 1. The 6 Winning Strategies & Exact `catalog.json` Math

All 6 blueprints live in [`groundseg/strategy/playbook.py`](groundseg/strategy/playbook.py) (`playbook_blueprints()`), are thermally balanced (`heat_reject >= heat_gen`), power balanced (`power_gen >= power_draw`), and pass `groundseg/actions.py:validate_action()`.

### Strategy 1 — Orbital AI Compute Farm (`albion_compute_sat`)
*NMS Analogy: Activated Indium passive unit farm that prints cash every tick with zero haulage.*
- **Blueprint:** `frame_orbital` + `compute_cluster` + 2×`solar_array` + `radiator` + `battery_bank` + `albion-site-guardian`
- **Specs:** `10.10 t` dry mass (**fits 1 Starter Lifter `<= 13.5 t`**), `240 kW` gen ≥ `185.5 kW` draw, `210 kW` reject ≥ `189 kW` heat (`bus_temp_k` nominal → `1.0×` thermal factor).
- **Unit Economics (Jiuquan `0.84×` mfg):**
  - Base import cost `$161,000` → **`$135,240`** at Jiuquan.
  - Output: `4.5 PFLOPs × $620/PFLOP-tick = $2,790/tick` (requires `>= 5,400 kbps` downlink; LEO provides `150,000 kbps`).
  - **Build payback:** **~48.5 ticks** (immediate `+10%` active off-Earth infrastructure NEV appraisal bonus!).

### Strategy 2 — Space-Based Solar Power (`albion_power_sat`)
*NMS Analogy: Electromagnetic hotspot power grid with continuous output.*
- **Blueprint:** `frame_orbital` + `solar_power_transmitter` (`420 kW` self-gen, `68 kW` heat) + `radiator` + `battery_bank` + `albion-site-guardian`
- **Specs:** `9.80 t` dry mass (**fits 1 Starter Lifter `<= 13.5 t`**), `420 kW` gen ≥ `17.5 kW` draw, `222 kW` reject ≥ `73 kW` heat.
- **Unit Economics (Jiuquan `0.84×` mfg):**
  - Base import cost `$127,000` → **`$106,680`** at Jiuquan.
  - `geo_ring` (`1.00` coupling × `0.98` sunlit): `3.556 MWh/tick × $480/MWh = $1,707/tick` (~62.5-tick build payback).
  - `sso_polar` (`0.88` coupling × `0.92` sunlit): `2.939 MWh/tick × $480/MWh = $1,411/tick` (~75.6-tick build payback, cheaper delta-v than GEO).

### Strategy 3 — Zero-G Microgravity Crafting Chain (`albion_biopharma_lab` + `albion_return_capsule`)
*NMS Analogy: Stasis Device / Fusion Ignitor multi-stage crafting multiplier.*
- **Lab Blueprint:** `albion_biopharma_lab` (`frame_orbital`, `fabricator`, `solar_array`, `radiator`, `battery_bank`, `cargo_bay` = `11.55 t <= 13.5 t`, `120 kW` gen ≥ `54.7 kW` draw, `186 kW` reject ≥ `48.2 kW` heat).
  *(Note: `catalog.json` microgravity recipes also list `required_module: shipyard_core` for orbital shipyard fabrication.)*
- **Return Capsule:** `albion_return_capsule` (`design_parametric_vehicle` with hydrolox deorbit stage + lifting `heatshield` `L/D=0.35`, `ablator=0.85 t`, `has_chutes=True` + `albion-capsule` FSW; strictly **`<= 14.0 t`** Earth parachute limit).
- **Exact Catalog Crafting Multipliers (`zero_g_chain_economics()`):**

| Recipe ID | Output Commodity | Input BOM / Output Tonne | Earth Export Price / t | Value Multiplier |
| :--- | :--- | ---: | ---: | ---: |
| `zero_g_biopharma` | `zero_g_biopharma` | `$33,486.67` | `$241,800.00` | **`7.22×`** |
| `zblan_optical_fiber` | `zblan_fiber` | `$45,975.00` | `$175,000.00` | **`3.81×`** |
| `fabricate_zero_g_semiconductors` | `zero_g_semiconductors` | `$40,172.73` | `$137,700.00` | **`3.43×`** |

### Strategy 4 — Passive Utility Tollbooths & Survey Intel (`albion_relay_tollbooth`)
*NMS Analogy: Selling planetary coordinates & charging tolls on choke-point teleporters.*
- **Blueprint:** `frame_orbital` + `comms_relay` + `sensor_suite` + `solar_array` + `battery_bank` + `radiator` (`8.55 t <= 13.5 t`, `120 kW` gen ≥ `21.5 kW` draw, `186 kW` reject ≥ `21.0 kW` heat).
- **Target Nodes:** `farside_relay`, `low_mars_orbit`, `llo_depot`.
- **Automation (`TollboothIntelMission` + `plan_tollbooth_and_intel()`):**
  - Publishes `set_utility_tariff` (`public_access=True`, relay `$120/cmd`, power `$0.85/kWh`, depot LOX `$1,400/t`, pad `$4,500/landing`).
  - Publishes `set_earth_pad_tariff` (`launch_fee_usd=$15,000`, `dish_peering_fee_usd=$180`) on home spaceport.
  - Lists high-grade geoscan assays as `publish_service_listing(service_kind="survey_intel", ...)` plus `depot_fuel` and `power_supply`.

### Strategy 5 — Zero-Fuel Lunar Mass Driver Export (`albion_lunar_mass_driver`)
*NMS Analogy: Automated deep-level mineral extractor with zero consumable upkeep.*
- **Blueprint:** `frame_static` + `mass_driver` + `extractor` + 2×`solar_array` + `battery_bank` + `radiator` (`15.40 t`, `240 kW` gen ≥ `49.5 kW` draw, `193 kW` reject ≥ `48.0 kW` heat).
- **Economics:** Launches up to **`25 t/shot`** from `shackleton_rim` / `malapert_ridge` at `0.0 t` chemical propellant (`62%` electromagnetic efficiency), feeding the `rare_metals` macro curve (`$105k/t` PGMs, `$58.5k/t` refined rare) and lunar depots.

### Strategy 6 — 4-Curve Elastic Capital Allocator & Booster Reuse (`recommend_next_plays()`)
*NMS Analogy: Never crashing Cobalt in one system — diversify across all 4 macro export curves.*
- Every macro export curve follows `P(Q_world) = P_base / (1.0 + 0.65 * (Q_world / Q_cap))`:
  1. `orbital_compute` (`$620/PFLOP-tick`, `Q_cap=90`)
  2. `beamed_energy` (`$480/MWh`, `Q_cap=115`)
  3. `zero_g_manufacturing` (`$175k/t` index, `Q_cap=62`)
  4. `rare_metals` (`$105k/t` index, `Q_cap=135`)
- `recommend_next_plays()` reads live `macro` snapshots from SQLite (`$0` DSN), computes `saturation_ratio = Q_world / Q_cap`, flags `saturated_rotate` above `65%`, and dynamically shifts `RevenueFleetMission` toward the highest risk-adjusted NEV curve.
- **Compounding Multipliers:**
  - **Home Spaceport Advantage:** Jiuquan `0.84×` manufacturing cost & `0.88×` propellant cost.
  - **Recovered Booster Reuse:** `w.recovered_boosters` applies `-62%` to Stage 1 build cost.
  - **Off-Earth Infrastructure Bonus:** Active off-Earth assets appraise at `1.10×` in NEV (`health > 5%`).
  - **Post-Orbit Venture Credit:** Up to `$2.5M` post-orbit (`2%` origination + `0.00015/tick` interest) drawn *only* when `credit_decision()` proves net-NEV positive.
  - **Sealed-Bid RFP Sniper:** `RfpSniperMission` snipes profitable open RFPs within `120` ticks of `bid_deadline_tick`, escrowing exact `10%` bonds while respecting `cash_floor_usd`.

---

## 2. 60-Minute Hackathon Execution Cadence

| Window | Phase | Objective | Automated Profile / Command |
| :--- | :--- | :--- | :--- |
| **0–10 min** | **First Orbit + Booster Catch** | Qualify `albion-ascent` + `albion-booster`, launch Starter Lifter to `leo_return`, unlock `$2.5M` credit & recover S1 (`-62%` reuse). | `gs plan --profile nev-blitz` → `gs daemon --profile nev-blitz --live --i-understand-live` |
| **10–25 min** | **Compute & Power Cash Cows** | Deploy `albion_compute_sat` (LEO) + `albion_power_sat` (SSO/GEO) + `albion-site-guardian`; open Earth pad & utility tariffs. | `RevenueFleetMission` (prio 30) + `TollboothIntelMission` (prio 50) |
| **25–40 min** | **RFP Sniping + Zero-G Chain** | Snipe approaching high-margin RFPs (`RfpSniperMission`), deploy `albion_biopharma_lab` + `albion_return_capsule` (`<= 14 t` chutes). | `RfpSniperMission` (prio 20) + `ZeroGReturnMission` (prio 40) |
| **40–60 min** | **4-Curve Rotation & Scale** | Check `gs playbook` for curve saturation; rotate credit-levered builds into least-saturated curve + `albion_relay_tollbooth` / `albion_lunar_mass_driver`. | `gs playbook` + `gs nev` |

---

## 3. Human Approval Gatekeeper Commands (Navasini & Karan Only)

**CRITICAL SAFETY RULE:** Every live launch, RFP bid bond, assembly build, spot trade, peering cap, or credit draw in `nev_blitz.py` routes strictly through `Dispatcher.submit(..., estimated_usd=...)` → `ApprovalGate`. Unapproved live actions pause safely with `status = awaiting_approval` (never consuming retries or halting).

Authorized human approvers: **Navasini** (`navasini`) and **Karan** (`karan`). Autonomous agents cannot self-approve.

```bash
# 1. Inspect the $0 read-only winning playbook & NEV Blitz preview
gs playbook
gs plan --profile nev-blitz

# 2. Check pending approval requests queued by the daemon
gs approvals

# 3. Approve a specific request (interactive TTY only — Navasini or Karan)
gs approve <req_id> --by navasini
gs approve <req_id> --by karan

# 4. Or issue a time-bounded, budget-capped session grant
gs approve --by navasini --scope launch,spend --max-usd 1000000 --ttl-minutes 30 --reason "NEV Blitz Wave 1"

# 5. Revoke any active grant immediately if needed
gs revoke <grant_id>
```
