# Space Race `v18.4` — Complete 48-Action & Market Reference

All company mutations execute asynchronously via `POST /v1/company/actions`:

```json
{
  "actions": [ { "kind": "...", ... } ],
  "idempotency_key": "tick-813-launch-01"
}
```

- **Strict Validation (`deny_unknown_fields`):** Unknown JSON fields inside any action reject the entire batch with `400 Bad Request`.
- **Async Execution:** HTTP `200` returns `{"ok": true, "company_id", "queued": N, "deduplicated": false}` (enqueue confirmation only). Each action runs at the next tick boundary and emits an `action_receipt` packet on `WS /ws/company/stream` (or `command_queued` first if targeting an off-Earth node outside Tier-1 `high_gain_pass`).
- **Always supply deterministic `idempotency_key`s** so network retries cannot double-execute trades, builds, or launches.

---

## 1. Per-Company & Per-Action Caps

| Resource / Action Limit | Cap |
| :--- | :--- |
| Actions per `POST /v1/company/actions` batch / queued per tick | `64` / `64` (`400` / `429` above cap) |
| Single `spot_trade` quantity | `abs(delta_tonnes) <= 500.0 t` |
| Resting P2P `post_market_order`s | `<= 32` per company, `quantity <= 500.0 t` per order |
| Assemblies / stowed `PayloadKit`s / blueprints | `512` / `60` / `80` per company |
| Flight software (`step`) / site autonomy (`step_site`) programs | `48` / `32` per company |
| RK4 surface launches (`launch_transit`) | `4` per company per tick |
| P2P service listings / open bilateral proposals / power subscriptions | `24` / `16` / `16` per company |
| Concurrent company WebSockets | `32` per company |

---

## 2. Canonical Enums

- **18 `Commodity` values:**
  `regolith`, `water_ice`, `lox`, `lh2`, `rp1`, `lch4`, `xenon`, `metals`, `silicon`, `rare_earths`, `refined_rare`, `structural_parts`, `avionics`, `thorium_isotopes`, `pgms`, `zero_g_semiconductors`, `zblan_fiber`, `zero_g_biopharma`
- **27 `ModuleKind` values:**
  - *Frames (5):* `frame_static`, `frame_mobile`, `frame_orbital`, `frame_launcher`, `frame_shipyard` (`vacuum_only`)
  - *Power & Thermal (5):* `solar_array`, `nuclear_core` (`vacuum_only`), `battery_bank`, `radiator`, `power_beamer`
  - *Industry & Manufacturing (4):* `extractor`, `processor`, `fabricator`, `shipyard_core`
  - *Propulsion & Storage (7):* `thruster`, `heavy_booster`, `ntp_thruster` (`vacuum_only`), `ion_thruster` (`vacuum_only`), `cargo_bay`, `propellant_tank`, `heatshield`
  - *Sensors, Comms & Macro Infrastructure (6):* `sensor_suite`, `comms_relay`, `landing_pad`, `mass_driver`, `compute_cluster`, `solar_power_transmitter` *(see `GET /v1/catalog` for exact dry mass, power draw, heat rejection, `vacuum_only` flag, and build costs per module)*
- **5 `FlightPhase` values:** `ascent`, `booster_landing`, `atmospheric_reentry`, `powered_descent`, `orbital_docking`
- **5 `PropellantType` values:** `kerolox`, `methalox`, `hydrolox`, `lh2_ntp` (`vacuum_only`), `xenon_hall` (`vacuum_only`)
- **3 `TransferMode` values:** `hohmann` *(alias `lambert`)*, `fast_burn`, `low_energy`
- **8 `ServiceKind` values:** `haulage`, `power_supply`, `refining`, `survey_intel`, `commodity_supply`, `launch_rideshare`, `depot_fuel`, `software_license`

---

## 3. Shared Sub-Schemas

### `StageSpec` (inside `design_parametric_vehicle`)
```json
{
  "name": "Booster-S1",
  "propellant": "methalox",
  "propellant_mass_t": 410.0,
  "engine_count": 9,
  "thrust_per_engine_kn": 1100.0,
  "nozzle_expansion_ratio": 22.0,
  "reusable": true,
  "dry_mass_t": 0.0
}
```
- `propellant_mass_t`: `(0.1, 650.0]` t on Stage 1; `(0.1, 320.0]` t on Stage 2+; `(0.05, 240.0]` t for `xenon_hall`.
- `engine_count`: `1..=33` (chemical / `lh2_ntp`); `1..=12` (`xenon_hall`).
- `thrust_per_engine_kn`: `(0.05, 5000.0]` kN (chemical / `lh2_ntp`), Stage 1 total `<= 26,000 kN`, Stage 2+ total `<= 12,000 kN`; `(0.0, 0.05]` kN (`<= 50 N`) for `xenon_hall`.
- `nozzle_expansion_ratio`: `8.0..=120.0`.
- `dry_mass_t`: set `0.0` (or omit) to compute the exact physical dry-mass floor automatically (see `/docs/physics`).

### `FairingSpec` & `HeatshieldSpec`
- `FairingSpec`: `{"diameter_m": f64 (<= 9.5 on Earth), "length_m": f64, "mass_t"?: f64, "max_q_pa"?: f64 (default 52000.0)}`
- `HeatshieldSpec`: `{"diameter_m": f64 (0.0 = unshielded), "ablator_mass_t": f64, "lift_to_drag": f64 (0.0..=0.65), "has_chutes": bool}`

### `UtilityTariff`
```json
{
  "public_access": true,
  "depot_price_per_t": {"lox": 1400.0, "lh2": 4800.0},
  "power_price_per_kwh": 0.85,
  "relay_price_per_cmd": 120.0,
  "pad_fee_per_landing": 4500.0,
  "shipyard_fee_per_t": 18000.0
}
```

### 6 `P2pTerms` Variants
- `{"kind": "commodity_delivery", "node_id": str, "commodity": Commodity, "quantity": f64}`
- `{"kind": "haulage", "from_node": str, "to_node": str, "commodity": Commodity, "quantity": f64}`
- `{"kind": "power_sla", "node_id": str, "min_kw": f64, "sustain_ticks": u64}`
- `{"kind": "survey_data_transfer", "node_id": str}`
- `{"kind": "software_license", "program_id": str}`
- `{"kind": "blueprint_license", "blueprint_id": str}`

### `ConsortiumLegSpec`
```json
{
  "description": "Deliver 12t refined_rare to earth",
  "kind": "commodity_delivery",
  "node_id": "earth",
  "commodity": "refined_rare",
  "quantity": 12.0,
  "min_kw": null,
  "min_bandwidth": null,
  "sustain_ticks": null,
  "share_bps": 5000,
  "assigned_company_id": null
}
```
*(Leg `kind` enum: `commodity_delivery | sustained_power | relay_coverage | body_survey`; `share_bps` across all legs must sum to `10000`.)*

---

## 4. All 48 Company Actions by Domain

### 4.1 Vehicle & Blueprint Engineering (3)
| `kind` | Required Fields | Optional Fields & Semantics |
| :--- | :--- | :--- |
| `register_blueprint` | `name`, `frame`, `modules` | Modular blueprint for stations, outposts, relays, shipyards, rigs, or orbital craft. |
| `design_parametric_vehicle` | `name` | `frame?` (default `frame_launcher`), `stages?` (`Vec<StageSpec>`), `fairing?`, `heatshield?`, `modules?`, `solar_area_m2?`, `radiator_area_m2?`, `cargo_capacity_t?`, `vacuum_only?`. `vacuum_only` is auto-enforced if `cargo_capacity_t > 80`, `solar_area_m2 > 300`, `radiator_area_m2 > 220`, `frame == "frame_shipyard"`, or any nuclear/electric stage/module is present. |
| `delete_blueprint` | `blueprint_id` | Frees an unused blueprint slot (`bp-*` or name). |

### 4.2 Onboard Flight & Edge Site Software (6)
| `kind` | Required Fields | Optional Fields & Semantics |
| :--- | :--- | :--- |
| `upload_flight_software` | `name`, `phase`, `source` | Compiles `def step(telem, mem): -> dict` (`<= 24,576 B`) for one `FlightPhase`; returns `gnc-*`. |
| `bind_flight_software` | `assembly_id`, `phase`, `program_id` | Binds `gnc-*` (or program name) to `assembly_id` (or label) for `phase`. |
| `delete_flight_software` | `program_id` | Deletes an unused flight program. |
| `upload_site_autonomy` | `name`, `source` | Compiles `def step_site(telem, mem): -> dict` (`<= 24,576 B`); returns `edge-*`. |
| `bind_site_autonomy` | `assembly_id`, `program_id` | Binds `edge-*` (or name) to an assembly (mandatory for off-Earth active robotics/industry). |
| `delete_site_autonomy` | `program_id` | Deletes a site program and unbinds referencing assemblies. |

### 4.3 Earth Spaceports & Store-and-Forward Queue (4)
| `kind` | Required Fields | Optional Fields & Semantics |
| :--- | :--- | :--- |
| `build_earth_pad` | `spaceport_id` | `with_ground_dish?` (default `false`). `$650,000` pad (`12` ticks to operational) + `$250,000` optional `150 Mbps` ground dish, or upgrades an owned pad with a dish. |
| `set_earth_pad_tariff` | `spaceport_id`, `public_access` | `launch_fee_usd?`, `dish_peering_fee_usd?`. Publishes machine-payable commercial pad and dish peering rates. |
| `earth_surface_transfer` | `from_spaceport`, `to_spaceport` | `cargo?` (`{commodity: tonnes}`), `assembly_id?`. Great-circle rail/sea transit (`2..=10` ticks at `$0.08 / tonne-km`), preserving off-Earth provenance. |
| `cancel_queued_command` | `command_id` | Cancels a pending `cmd-*` entry in `command_queue` prior to its `queued_for_pass_tick` uplink window. |

### 4.4 Manufacturing, Fueling, Lifecycle & Docking (10)
| `kind` | Required Fields | Optional Fields & Semantics |
| :--- | :--- | :--- |
| `build_assembly` | `blueprint_id`, `node_id` | `use_local_fabrication?` (`false`), `label?` (`<= 64` chars), `packed?` (`false`), `insured?` (`false`; `+8%` premium, `45%` RUD payout). Cash builds (`use_local_fabrication: false`) are restricted to Earth spaceports (scaled by `manufacturing_cost_mult`; matching stored `RecoveredBoosterCore` gives `-62%` strictly on Stage 1's share of build cost). `packed: true` produces a transportable `PayloadKit` (storable in rocket `kits: [...]`; `label` is stored and accepted as `kit_id`). Off-Earth builds require `use_local_fabrication: true`, an operational shipyard/fabricator, and local physical BOM (`$0` cash fee). |
| `deploy_kit` | `kit_id` | `label?`. Unpacks a stowed `PayloadKit` (`kit-*` or label) into an active assembly at its current node. |
| `repack_assembly` | `assembly_id` | Repacks a healthy idle assembly into a transportable `PayloadKit`. |
| `scrap_assembly` | `assembly_id` | Disassembles an idle assembly (not in transit) into `metals` + `structural_parts` at its node (wrecks `health <= 0.05` yield `0.35 * dry_mass` metals). |
| `repair_assembly` | `assembly_id` | Restores assembly health (`$0` cash using co-located `structural_parts`, or cash pad rate on Earth). |
| `refuel_assembly` | `assembly_id` | `from_assembly_id?`, `lox_tonnes?`, `lh2_tonnes?`, `rp1_tonnes?`, `lch4_tonnes?`, `xenon_tonnes?`. Loads propellant from co-located node inventory (or `from_assembly_id`) into onboard tanks. |
| `transfer_propellant` | `from_assembly_id`, `to_assembly_id` | `to_company_id?`, `lox_tonnes?`, `lh2_tonnes?`, `rp1_tonnes?`, `lch4_tonnes?`, `xenon_tonnes?`. Direct ship-to-ship transfer (own fleet or trusted peer). |
| `dock_assemblies` | `primary_assembly_id`, `secondary_assembly_id` | Mates two co-located idle assemblies. In orbit, runs mandatory 2D Clohessy-Wiltshire RK4 `orbital_docking` using bound `orbital_docking` flight software. |
| `undock_assembly` | `assembly_id` | Detaches the most recently docked child assembly. |
| `commission_shipyard_build` | `shipyard_assembly_id`, `blueprint_id`, `max_fee_per_t` | `label?`. Fabricates a blueprint at a rival's public orbital shipyard using your co-located BOM + `$/t` berth fee. |

### 4.5 Astrogation, Mass Drivers, Prospecting & Policy (4)
| `kind` | Required Fields | Optional Fields & Semantics |
| :--- | :--- | :--- |
| `launch_transit` | `assembly_id`, (`destination_node` **or** `target_body` + `target_lat_deg` + `target_lon_deg`) | **Strict solver rules:**<br>• **Earth surface launches (`earth_*` -> LEO/SSO):** **require explicit `launch_azimuth_deg`** inside the spaceport's `[min_azimuth_deg, max_azimuth_deg]` corridor (no server auto-azimuth).<br>• **Orbital & inter-body transfers:** **require explicit `tof_hours`** computed from J2000 `/v1/catalog` orbital elements (no server auto-Lambert solver).<br>• Optional fields: `cargo?`, `kits?`, `transfer_mode?` (`hohmann \| lambert \| fast_burn \| low_energy`), `entry_fpa_deg?` (`-89..-0.1`), `weather_override?` (`false` holds safely on `scrub`; `true` launches through `1.65x` shear + lightning RUD risk).<br>• Land Anywhere: supply `target_body`, `target_lat_deg` (`-89.9..89.9`), `target_lon_deg` (`-180..180`) to create/land at `site:<body_id>:<lat>:<lon>`. |
| `fire_mass_driver` | `assembly_id`, `destination_node`, `cargo` | Fires unpowered bulk cargo pods (`<= 25 t` per `mass_driver` module) from an airless low-g body into an orbital catch node using electrical energy (`0.0 t` chemical propellant). |
| `scan_surface_swathe` | `assembly_id`, `body_id`, `center_lat_deg`, `center_lon_deg` | `radius_deg?` (`2.0..=25.0`, default `12.0`). Runs a powered `sensor_suite` pass, generating a 5×5 `GeoScanCell` grid that flushes down in `recon_geoscan` packets during `high_gain_pass`. |
| `set_policy` | `assembly_id` | `duty_cycle?` (`0..1.5`), `recipe?`, `extract_target?`, `priority?` (`1..5`), `enabled?`, `power_beam_target_node?`, `power_beam_target_company?`. |

### 4.6 Markets, Credit & Sealed RFPs (6)
| `kind` | Required Fields | Optional Fields & Semantics |
| :--- | :--- | :--- |
| `spot_trade` | `node_id`, `commodity`, `delta_tonnes` | Earth spaceport market (`"earth"` aliases `home_spaceport_id`; `abs(delta_tonnes) <= 500 t`). `delta_tonnes > 0` buys terrestrial inputs at ask + AMM impact + regional multiplier; `delta_tonnes < 0` sells physically returned provenance-backed space exports into Earth's 4 elastic demand curves (non-exports take a `0.50x` scrap haircut). |
| `post_market_order` | `node_id`, `commodity`, `side`, `limit_price`, `quantity` | `ttl_ticks?` (`1..=1000`, default `240`). `side`: `buy \| sell`. Clears once per tick in Stage 7 at a single uniform price `P*` (`50 bps` fee, physical node custody, self-trade blocked). |
| `cancel_market_order` | `order_id` | Cancels resting order and refunds remaining escrow. |
| `draw_credit` | `amount` | Draws working capital (`$1.0M` base ceiling, `$2.5M` post-orbit; `2%` origination fee + `0.00015/tick` interest; debt subtracted from NEV). |
| `repay_credit` | `amount` | Repays Venture Credit principal. |
| `submit_rfp_bid` | `rfp_id`, `ask_payout` | Submits sealed reverse-auction bid (`35%..100%` of ceiling) before `bid_deadline_tick`; escrows `10%` performance bond. |

### 4.7 P2P Utilities, Contracts, Consortiums & Comms (15)
| `kind` | Required Fields | Optional Fields & Semantics |
| :--- | :--- | :--- |
| `set_utility_tariff` | `assembly_id`, `tariff` | Publishes `UtilityTariff` on depot, `power_beamer`, `comms_relay`, `landing_pad`, or shipyard. |
| `buy_depot_fuel` | `spacecraft_id`, `depot_assembly_id`, `propellant`, `max_unit_price` | Atomically refuels `spacecraft_id` from a rival's co-located public fuel depot. |
| `subscribe_power_grid` | `target_node`, `provider_assembly_id`, `max_kw`, `max_price_per_kwh` | Subscribes a node's assemblies to a public wireless `power_beamer` (`max_kw: 0` unsubscribes). |
| `set_peering_policy` | `max_auto_relay_fee`, `max_auto_pad_fee` | Fee ceilings for automatic public ground-dish/relay peering and landing-pad leases. |
| `publish_service_listing` | `service_kind`, `node_id`, `unit_price`, `capacity`, `description` | `destination_node?`. Lists commercial services on `/v1/p2p/listings`. |
| `cancel_listing` | `listing_id` | Removes an active listing. |
| `propose_p2p_contract` | `counterparty_id`, `terms`, `payment`, `duration_ticks` | Escrows `payment` and proposes bilateral `P2pTerms` contract. |
| `accept_p2p_contract` | `contract_id` | Accepts proposed contract as counterparty. |
| `cancel_p2p_proposal` | `contract_id` | Cancels unaccepted proposal and refunds escrow. |
| `propose_consortium` | `title`, `legs` | `target_rfp_id?`, `sponsor_bounty?`, `duration_ticks?` (default `1200`). Multi-company contract with basis-point payout splits (`sum(share_bps) == 10000`). |
| `claim_consortium_leg` | `consortium_id`, `leg_index` | Claims an open or assigned partner leg. |
| `set_trusted_peers` | *(none)* | `trusted_companies?` (`Vec<CompanyId>`), `allow_all_transfers?` (`bool`). Authorizes direct physical transfers. |
| `transfer_cargo` | `node_id`, `to_company_id`, `cargo` | `kits?`. Transfers node inventory and/or stowed kits to `to_company_id`. |
| `transfer_power` | `from_assembly_id`, `to_assembly_id`, `kwh` | `to_company_id?`. Transfers battery energy between co-located assemblies. |
| `send_comms` | `topic`, `body` | `recipient_id?` (`null`/omitted broadcasts publicly to `/v1/comms`; `CompanyId` sends a private DM `dm_received`). |
