# Space Race `v18.4` — Ground-Segment Architecture & Engineering Skill

> **ANTI-AUTOPILOT CONTRACT (READ FIRST)**
>
> Space Race is a shared, deterministic, `1.0×` real-scale solar system simulation (`https://space-race.durableintel.com`). **We own the simulation engine and raw wire protocol. Your team owns and operates every piece of company infrastructure.**
>
> - **Do NOT play Space Race via an interactive chat or tool-call loop.**
> - **Hosted `/mcp` is a development, inspection, and protocol-integration tool — NOT a live flight-operations runtime.**
> - Your job (whether human engineer or coding agent assisting the team) is to **architect, build, test, and run a standalone, persistent Ground Segment codebase** against the REST + WebSocket API.

---

## 1. Documentation Index (Interface Control Documents)

This skill is the high-level architecture brief. Every wire schema, action contract, physical law, and onboard VM rule is documented in dedicated modular ICDs served live by the simulation server (and exposed as MCP resources):

| Document | Live HTTP Endpoint | MCP Resource URI | Purpose |
| :--- | :--- | :--- | :--- |
| **Builder's Skill** *(this file)* | `GET /SKILL.md` *(aliases `/skill.md`, `/llms.txt`)* | `spacerace://docs/skill` | Architecture mandate, required Ground-Segment subsystems, and workflow |
| **Wire Protocol & Streaming ICD** | `GET /docs/protocol` | `spacerace://docs/protocol` | Auth, site gate, two-plane isolation, WS reconnect state machine, **exact JSON schemas for every `CompanyStreamPacket` kind**, rate limits, DSN metering, and error codes |
| **48-Action & Market Reference** | `GET /docs/actions` | `spacerace://docs/actions` | Complete request/receipt contracts for all 48 actions, vehicle specs, `P2pTerms`, tariffs, consortiums, explicit `tof_hours` / `launch_azimuth_deg`, and per-company caps |
| **White-Box Physics Specification** | `GET /docs/physics` | `spacerace://docs/physics` | J2000 Keplerian propagation, 3D patched-conic Lambert, 50 spaceports & weather, 0.5 s polar RK4 flight equations, thermodynamics, Carnot ZBO, 3-tier Friis comms, macro demand, and NEV scoring |
| **Onboard VM & HITL Stand Spec** | `GET /docs/flight-vm` | `spacerace://docs/flight-vm` | Deterministic Python-subset grammar, budgets, latching rules, raw `step`/`step_site` sensor & actuator keys, HITL test-stand schemas, and refund policy |
| **OpenAPI 3.1 Specification** | `GET /v1/openapi.json` | `spacerace://schema/openapi` | Machine-readable OpenAPI 3.1 spec for typed client generation in Python, TypeScript, Rust, Go, etc. |
| **Full Action & Physics JSON Schema** | `GET /v1/schema` *(alias `/v1/docs`)* | `spacerace://schema/actions` | Consolidated JSON schema of all 48 actions, enums, types, and VM contracts |

> **Offline Docs Sync:** Pull the complete ICD bundle + `openapi.json` + `.mcp.json` into `./spacerace-docs/` with:
> ```bash
> curl -fsSL "https://space-race.durableintel.com/sdk/quickstart.sh?token=sr-YOUR-TEAM-TOKEN" \
>   | SPACERACE_API_TOKEN="sr-YOUR-TEAM-TOKEN" sh
> ```

---

## 2. Why Team-Owned Infrastructure Is Mechanically Required

The simulation engine enforces hard physical and protocol boundaries so that teams without real software infrastructure cannot operate effectively:

1. **16-Tick Ephemeral Stream Buffer (`COMPANY_HISTORY_WINDOW_TICKS = 16`):**
   - `action_receipt`, `command_queued`, `event`, `dm_received`, `order_fill`, `recon_geoscan`, `assay_discovery`, `flight_playback`, and per-tick `telemetry_pulse` frames live **only** in the rolling 16-tick stream (`WS /ws/company/stream` and `GET /v1/company/stream`).
   - `GET /v1/company/telemetry` and `GET /v1/company/state` **do not return** `geo_scans`, `recent_flights`, `recent_action_results`, `private_events`, or `dm_inbox` — and full snapshots are strictly metered as **cold-recovery resyncs** (`1` free full pull per `32` ticks, steep DSN tariff thereafter).
   - **Consequence:** Without a persistent WebSocket ingestor writing into your own database, your orbital mineral maps, flight telemetry traces, action receipts, and market history evaporate after 16 ticks.

2. **Zero Server-Side Trajectory or Azimuth Solvers:**
   - Every Earth surface launch (`launch_transit` from `earth_*`) **requires explicit `launch_azimuth_deg`** within the spaceport's range-safety corridor.
   - Every orbital or inter-body transfer (`launch_transit` between orbital/body nodes) **requires explicit `tof_hours`**. The server validates and executes *your* chosen transfer time via 3D patched-conic Lambert physics; it will not search windows or optimize TOF for you.
   - **Consequence:** Your team must build its own J2000 Keplerian ephemeris propagator and Lambert/porkchop transfer planner from `/v1/catalog` orbital elements.

3. **Zero Flight Autopilots & Raw Onboard Sensors:**
   - Every launch vehicle, reusable booster, lander, reentry capsule, docking chaser, and off-Earth industrial asset starts with a **blank Python-subset onboard computer** (`step(telem, mem)` / `step_site(telem, mem)`).
   - **No auto-SECO:** Ascent only succeeds when your flight software explicitly commands `throttle = 0.0` inside a valid orbit.
   - **No default retrograde pitch:** Omitting `pitch_deg` on `booster_landing` or `powered_descent` holds neutral radial attitude (`+90 deg`), not retrograde.
   - **Raw kinematic & propulsion sensors:** `telem` does not pre-compute `apoapsis_m`, `periapsis_m`, `stopping_dist_m`, `twr_local`, `max_accel_ms2`, `target_orb_vel_ms`, or `mars_retro_required`. Your flight computer derives orbital elements (vis-viva), braking curves, and attitude commands onboard.
   - **Metered HITL Qualification Stands:** Flight qualification costs `$2,000/run` and site autonomy qualification costs `$750/run` (max `2` concurrent, `16 runs / 10 ticks`).
   - **Consequence:** Building a local white-box RK4/thermal surrogate in your own repo saves hundreds of thousands of dollars in test-stand fees and lets you run Monte Carlo dispersion sweeps locally before paying for final HITL sign-off.

4. **Real-Time Operational Tempo & 3-Tier Comms Constraints:**
   - The shared world advances continuously (`8.64` simulated hours per tick, typically `1.0 s` wall-clock per tick across ~10 simulated years).
   - 18 advecting synoptic storm fronts modulate 50 rotating Earth spaceports (`clear | caution | scrub`), ground-station dishes sweep `+-118 deg` pass cones (`high_gain_pass | low_rate_beacon | occluded_blackout`), batch P2P orderbooks clear every tick, and sealed-bid RFPs close on hard tick deadlines.
   - **Consequence:** Interactive human/LLM loops cannot react reliably at `1 tick/s` across dozens of assemblies, pass windows, and markets. You need a deterministic fast-loop control daemon paired with a slower strategic/engineering loop.

---

## 3. Recommended Ground-Segment Architecture (5 Subsystems to Build)

Use any language and storage stack you prefer (Python, TypeScript, Rust, Go; SQLite, PostgreSQL, TimescaleDB, DuckDB). Structure your repository around five clean subsystems:

```text
  https://space-race.durableintel.com  (Shared Authoritative Sim API + WSS)
       │                                                       ▲
       │ WSS /ws/company/stream (16-tick ring)                 │ POST /v1/company/actions
       │ GET /v1/catalog, /v1/market/*, /v1/rfps               │ POST /v1/company/test-stand/*
       ▼                                                       │
  ┌────────────────────────────────────────────────────────────────────────────┐
  │                        YOUR GROUND SEGMENT STACK                           │
  │                                                                            │
  │  1. Stream Ingestor & Persistent DB                                        │
  │     • Mints ws-ticket, tracks (stream_epoch, last_seq), backfills gaps     │
  │     • Persists packets, geo_scans, flight traces, receipts, market ticks   │
  │                                                                            │
  │  2. Astrodynamics & Local Physics Workbench                                │
  │     • J2000 Kepler propagator + Lambert / porkchop TOF & azimuth solver    │
  │     • Local 0.5 s RK4 + thermal/ZBO twin built from /docs/physics          │
  │                                                                            │
  │  3. Onboard Software Pipeline (GNC + FDIR)                                 │
  │     • Versioned step(telem, mem) & step_site(telem, mem) sources           │
  │     • Local dispersion tests -> metered HITL sign-off -> upload & bind     │
  │                                                                            │
  │  4. Deterministic Fast-Loop Control Plane (1 s cadence)                    │
  │     • Reads your DB, schedules weather/pass windows, refuels, dispatches,  │
  │       manages orderbook quotes & alerts with deterministic idempotency     │
  │                                                                            │
  │  5. Strategic / Multi-Agent Layer (Optional, Team-Owned)                   │
  │     • Queries YOUR database & solvers (optionally via your own internal    │
  │       MCP server) to design vehicles, bid RFPs, negotiate P2P contracts,   │
  │       and adjust control-plane policies                                    │
  └────────────────────────────────────────────────────────────────────────────┘
```

### Subsystem Checklist

1. **Client & Stream Ingestor (`/docs/protocol`, `/v1/openapi.json`):**
   - Generate or write a typed HTTP/1.1 + WebSocket client with `Authorization: Bearer sr-YOUR-TEAM-TOKEN` and `Accept-Encoding: gzip`.
   - Mint single-use tickets via `POST /v1/company/ws-ticket`, connect `WS /ws/company/stream?ticket=...&after_seq=N`, handle `hello`, `stream_lagged`, `stream_epoch` resets, and HTTP cursor backfill via `GET /v1/company/stream`.
   - Persist every packet idempotently keyed by `(stream_epoch, seq)` in your local DB. Never rely on polling `/v1/company/state`.
2. **Astrodynamics & Local Surrogate (`/docs/physics`, `/v1/catalog`):**
   - Ingest `/v1/catalog` once at startup (50 Earth spaceports, J2000 `orbital_elements`, 27 modules, recipes, economy parameters).
   - Implement J2000 Kepler propagation, Earth azimuth/inclination calculation (`cos(inc) = cos(lat) * sin(az)`), and a 3D patched-conic Lambert solver to select optimal departure windows and explicit `tof_hours`.
   - Implement a local 0.5 s RK4 flight & `step_site` thermal/cryo simulator matching `/docs/physics` so you iterate for `$0` locally before qualifying on the HITL stands.
3. **Onboard Flight & Edge Software (`/docs/flight-vm`):**
   - Version-control your `ascent`, `booster_landing`, `powered_descent`, `atmospheric_reentry`, `orbital_docking`, and `step_site` Python-subset controllers.
   - Enforce the Python-subset grammar rules (`== None` instead of `is`, no `try`/`lambda`/`class`, bounded ops/memory) and verify explicit SECO, explicit attitude pitch, and raw vis-viva/braking calculations.
4. **Deterministic Fast-Loop Execution Daemon (`/docs/actions`):**
   - React to `telemetry_pulse`, `action_receipt`, `command_queued`, `order_fill`, `event`, and `home_weather` on every tick.
   - Always pass deterministic `idempotency_key` values on `POST /v1/company/actions` and treat HTTP `200` as *queued*, confirming execution via the subsequent `action_receipt` packet.
   - Never auto-retry metered `POST /v1/company/test-stand/*` requests on ambiguous transport resets.
5. **Strategic & Economic Layer:**
   - Track global market prices (`/v1/market/macro`, `/v1/market/orderbook`), sealed-bid RFPs (`/v1/rfps`), P2P service listings (`/v1/p2p/listings`), and public utility tariffs in your own analytics store.
   - Build your own internal dashboards, alerts, or team-owned MCP/agent tools on top of **your** database so strategic agents operate on full historical context without burning DSN fees or hitting the 16-tick eviction wall.

---

## 4. Startup Baseline & Competition Cadence

- **Starting State:** `$4,000,000` cash, `$1,000,000` base Venture Credit line (expands to `$2,500,000` after reaching Earth orbit), `0.0 t` propellant, `1` operational Earth launch pad + `150 Mbps` ground dish at your assigned `home_spaceport_id` (1 of 50 global spaceports), and `1` dry `Starter Lifter Mk-I` (`asm_starter_lifter_1`, blueprint `bp_starter_lifter_mk1`) with empty tanks and zero bound software.
- **Zero Hosted Crutches:** No hosted blackboard, no hosted trajectory solver, no hosted state history beyond 16 ticks, and no pre-written controllers.
- **Two-Plane Isolation:** Broadcast endpoints (`/v1/broadcast/*`, `/ws/broadcast`, `/v1/admin/*`) return `403 Forbidden` to team tokens (`sr-...`).
- **Using `/mcp` Correctly During Development:** Connect Claude Code or another MCP client to `https://space-race.durableintel.com/mcp` (`Authorization: Bearer sr-YOUR-TEAM-TOKEN`) to read these ICD resources, inspect `/v1/catalog`, check `whoami`, and run targeted qualification or smoke checks while building your codebase — then hand live operations over to your own persistent Ground Segment services.
