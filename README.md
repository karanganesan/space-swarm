# space-swarm — Albion Ground Segment for Space Race v18.4

Team-owned, persistent ground segment for the shared Space Race simulation
(`https://space-race.durableintel.com`). It talks to the raw REST + WebSocket API; the hosted `/mcp`
endpoint is used only for docs and inspection.

```
 WSS /ws/company/stream ──► ingest.py ──► SQLite (WAL) ◄── daemon/ (1 s fast loop) ──► POST /v1/company/actions
 GET /v1/company/stream ─┘  (epoch/gap/lag)     ▲                │
 GET /v1/market/*, /v1/rfps ─(market recorder)──┘      astro/ (azimuth, Lambert, tof_hours)
                                                       fsw/   (versioned onboard programs)
```

| Subsystem | Path | Status |
| :-- | :-- | :-- |
| REST client (Keep-Alive pooling, auth, gzip, safe-retry policy, idempotency, DSN/HITL guards) | `groundseg/client.py` | done |
| Persistent DB keyed by `(stream_epoch, seq)` + fan-out, comms, P2P contracts, HITL runs | `groundseg/db.py` | done |
| Stream ingestor: ticket mint, `hello`, epoch reset, eviction gaps, `stream_lagged` backfill, reconnect backoff, budgeted cold resync, market/comms/contracts recorder | `groundseg/ingest.py` | done, tested live |
| J2000 Kepler ephemeris (validated against server state vectors) | `groundseg/astro/kepler.py` | done |
| Lambert solver + porkchop `tof_hours` planner (multi-body Oberth, transfer modes, SEP & vehicle Δv feasibility) | `groundseg/astro/lambert.py`, `transfer.py` | done |
| Earth launch azimuth solver (corridor, plane-change penalty, rotational assist) | `groundseg/astro/azimuth.py` | done |
| 3-tier ground-station pass & Friis `1/r²` comms/blackout predictor | `groundseg/astro/comms.py` | done |
| 48-action validator (nested sub-schemas, `deny_unknown_fields`) + all 48 typed builders | `groundseg/actions.py` | done |
| Onboard VM grammar linter + sandbox | `groundseg/twin/vm.py` | done |
| Flight software: all 5 flight phases + site autonomy, contract checker, versioned upload/bind + metered HITL qualification pipeline | `groundseg/fsw/` | ascent + booster **qualified in the twin** ($0); others decision-tested |
| Control daemon: expanded `WorldView`, epoch-safe alerts, light-lag receipt tracking, `FaultResponder`, `FleetScheduler` & multi-mission state machines | `groundseg/daemon/` | done, **dry-run by default** |
| Economics & strategy: AMM/macro/orderbook analytics, RFP/consortium bidder, revenue ROI (power/compute/zero-G/credit), local dashboard | `groundseg/strategy/` | done |
| Local `$0` `stdio` JSON-RPC 2.0 MCP server (11 tools + read-only SQL over SQLite) | `groundseg/mcp_server.py` | done |
| Local 0.5 s RK4 flight twin (ascent, staging, fairing, Max-Q/AoA/heat/g envelopes, explicit SECO, booster RTLS/ASDS) | `groundseg/twin/flight.py` | done |
| $0 qualification harness (Monte Carlo dispersions, constant sweeps) | `groundseg/twin/tune.py` | done |
| $0 end-to-end rehearsal: real daemon vs a pretend server that flies launches in the twin | `groundseg/rehearsal.py` | done |

## Setup

```bash
pip install -e ".[dev]"          # websockets, numpy, pytest
cp .env.example .env              # set SPACERACE_TOKEN=sr-...   (git-ignored)
cp .mcp.json.example .mcp.json    # optional: Claude Code inspection MCP (git-ignored)
python -m pytest -q
```

## Operating

```bash
gs status                         # $0 handshake + DB cursor + weather + mission state
gs ingest                         # start this FIRST and keep it running: stream history lives only 16 ticks
gs plan                           # preview every remaining first-orbit step from the DB world view
gs daemon                         # DRY-RUN: logs + outbox rows, posts nothing
gs daemon --live --i-understand-live [--fault-responder] [--allow-unqualified] [--allow-caution] [--expend-booster]
gs azimuth --target leo_return    # launch_azimuth_deg for the home spaceport
gs transfer --from leo_return --to mars --now 300 --window 2200 [--mode lambert|fast_burn|low_energy]
gs comms --node llo_depot         # 3-tier pass window, Friis bandwidth & light-lag prediction
gs fsw lint | list | show NAME | contracts
gs qualify flight albion-ascent --blueprint bp_starter_lifter_mk1 --accept-fee 2000 [--promote]
gs qualify autonomy albion-site-guardian --accept-fee 5250 [--promote]
gs qualify twin [--runs 25]       # $0 Monte Carlo qualification in the local simulator (sha-locked)
gs fly [--wind 30] [--payload 13.5]   # one $0 launch in the local flight simulator
gs rehearse [--weather scrub,scrub,clear]   # $0 full launch-day rehearsal against a pretend server
gs dashboard [--json]             # local $0 operational dashboard from SQLite
gs markets [--node N]             # macro demand curves + P2P orderbook depth/spread
gs rfps                           # open sealed-bid RFPs from SQLite
gs nev                            # NEV & revenue trend report from SQLite
gs mcp                            # local $0 stdio JSON-RPC 2.0 MCP server over SQLite
gs resync --yes                   # one compact cold-recovery snapshot (DSN-metered)
gs ephem-check                    # ephemeris residuals vs catalog
```

(`gs` is installed by `pip install -e .`; `python -m groundseg ...` works without installing.)

Long-running: `scripts/run_ingest.sh`, `scripts/run_daemon.sh`, systemd units in `deploy/`, or
`docker compose -f deploy/docker-compose.yml up -d` (ingest + daemon sharing one SQLite volume).

## Flight software (`groundseg/fsw/`)

Onboard programs run inside the server's deterministic Python-subset VM, so they are written to that
grammar (no `is`, `try`, `lambda`, comprehensions, kwargs; only `import math`; telemetry read with
`.get` defaults so a missing key can never raise). Uploads strip docstrings and are named
`<program>-<sha256[:8]>`.

| Program | Phase | What it does |
| :-- | :-- | :-- |
| `albion-ascent` | `ascent` | vertical rise → pitch kick → zero-AoA gravity turn with Max-Q throttling → MECO leaving 12 % S1 propellant → closed-loop S2 (re-targets the natural apex if the target altitude is out of reach) → **explicit SECO**; fairing off above 115 km |
| `albion-booster` | `booster_landing` | retrograde coast → 3-engine entry burn (keeps q < 72 kPa) → suicide burn; drops to 1 engine only once it alone can stop → upright terminal at ≤ 1.6 m/s (ASDS corridor) |
| `albion-lander` | `powered_descent` | braking with altitude hold → sink-rate terminal descent → touchdown at `min(1.5, ½·limit)` m/s; slope divert below 800 m; microgravity grapple below 40 m |
| `albion-capsule` | `atmospheric_reentry` | lifting entry, bank modulation on a sink-rate reference, skip-out and g-load guards, retro burn if heavier than the chutes can land |
| `albion-docking` | `orbital_docking` | CW-frame PD with exact Clohessy-Wiltshire cancellation: route around to the −V-bar hold point, slide in at ≤ 0.2 m/s inside the 18° cone |
| `albion-site-guardian` | `step_site` | FDIR: SEL power-cycle, EDAC scrub, conjunction evasion, heater/radiator loops, duty-cycle power management, cryocooler + vent, drill bakeout, stack purge, dust sweep, auto-repair |

`groundseg/fsw/contract.py` checks every command against the /docs/flight-vm return contract.
`tests/test_fsw_programs.py` drives each program through decision-level scenarios with synthetic
telemetry. That proves the branches and the contract; full flights are proven in the twin (`gs qualify twin`).

## Testing for $0: simulator, qualification, rehearsal

The HITL test stands cost $2,000 (flight) / $750 (autonomy) per run. Instead:

* **`gs fly`** flies the Starter Lifter from the home pad in the local RK4 twin, built from
  `/docs/physics` (atmosphere, jet-stream wind, drag, nozzle back-pressure, staging, Max-Q / q·sin(AoA) /
  heating / g envelopes, the explicit-SECO success rule, booster RTLS/ASDS touchdown rules). Its Isp
  model reproduces the server's blueprint numbers to 4 decimals.
* **`gs qualify twin`** runs Monte Carlo sweeps (air density ±1.5 %, thrust ±1 %, wind 0–60 m/s, 0–13.5 t cargo).
  Latest: **75/75 orbits, 75/75 booster landings**, peak q ≤ 35.7 kPa (limit 54), peak g ≤ 4.0,
  ≥ 6.1 t of S2 propellant left at full cargo. The booster also lands from the HITL stand's standalone
  start at any fuel load (6–100 %). A pass writes `groundseg/fsw/qualification.json` and marks the
  programs qualified **for their exact sha256**: editing a program un-qualifies it.
* **`gs rehearse`** runs the real control daemon, live mode, against `SimServer`, a pretend company
  plane with the same validation, idempotency, receipts, telemetry pulses, scripted weather and
  pretend cash. Launches are flown in the twin with the software the daemon actually uploaded and bound.
  Result: buy → refuel → upload → bind → weather-gated launch → 193 × 200 km orbit → booster on the
  drone ship at 1.4 m/s, in 15 ticks, ~$99k of pretend propellant, $0 real.

What the simulator caught before any real launch:
1. the first gravity turn flattened at 28 km / Mach 6.4 and broke up at Max-Q (fixed with an altitude
   floor and an AoA cap),
2. the booster lit its landing burn too late (35 m/s touchdown), stayed on three engines it could not
   throttle down to a hover, and cut thrust 0.5 m up (fixed with a two-segment landing curve and a
   one-engine terminal phase),
3. a fully fuelled booster broke up from dynamic pressure and a light one over-g'd (fixed with
   mass-scaled entry burns and a g-capped q-guard).

The twin is our reading of the published physics, not the server's code: treat the first real
flight's `flight_playback` as the calibration check.

## Safety rails

* **Dry-run by default.** `--live` also requires `--i-understand-live`. Dry-run mission state is stored
  separately so a later live run starts clean.
* **Deterministic idempotency keys** on every action batch (`albion:<mission>:<step>:<hash>`), so restarts
  and transport retries are deduplicated by the server. HTTP 200 only means *queued*; steps advance only
  on matching `action_receipt` packets. Failed receipts retry with a new key up to 3 times, then halt.
* **Unqualified flight software is never bound** unless `--allow-unqualified` is given. Qualification
  (`gs qualify twin` for $0, or `gs qualify flight|autonomy` on the paid HITL stands) is recorded per sha256 in `groundseg/fsw/manifest.json`.
* Launch is gated on `clear` weather (`--allow-caution` to relax), a full tank check from live
  telemetry, a fresh ingest stream (<15 s), and a cash floor for purchases.
* Metered endpoints (`/v1/company/telemetry`, test stands) require explicit acknowledgement in code and
  are never auto-retried; the ingestor's automatic cold resync is limited to once per 16 ticks.

## First-orbit mission (home: `earth_jiuquan`, 40.96° N, corridor 40–175°)

`buy_propellant → refuel → upload_ascent → upload_booster → bind_ascent → bind_booster → launch → in_flight → done`

* Starter Lifter Mk-I: S1 methalox 410 t (9 × 890 kN, ε 16), S2 hydrolox 110 t (2 × 580 kN, ε 78).
  Full load ≈ 414.1 t LOX + 90.2 t LCH4 + 15.7 t LH2 ≈ $92k at Jiuquan.
* `leo_return` (51.64°) is reachable with zero plane change at azimuth 124.73° (or 55.27°).

## Calibration notes

* Server frame is Y-up: `server = (x_ecl, z_ecl, -y_ecl)`. Heliocentric nodes match the catalog exactly;
  Earth uses a = 1.00000261 AU, e = 0.01671123, i = 0.00005°, Ω = −11.26064°, ϖ = 102.94719°, L = 100.46435°
  (0.15 km residual). Earth–Moon L-point nodes are approximate (≤ ~1 % of distance).
* Intra-Earth-system Δv from `transfer.py` follows a direct Lambert between node states; compare it with
  real `action_receipt` / `flight_playback` numbers before trusting propellant margins.

## Secrets

`.env` and `.mcp.json` are git-ignored. Saved server docs had the team token embedded by the server;
it is scrubbed to `sr-YOUR-TEAM-TOKEN`. The cold-resync code drops the `team` block (it echoes the token).
