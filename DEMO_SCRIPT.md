# Albion: Space Race demo script (≤ 60 s) and architecture notes

Team Albion's ground segment for the shared Space Race sim. Built for the three things the judging
cookbooks ask for: a **deterministic control loop**, **verified execution receipts**, and **strategy
coordination across agents**, with humans holding every key that costs money.

> **Recording rules:** record from a clean terminal. Never show `.env`, `.mcp.json`, tokens,
> `SPACERACE_APPROVAL_SECRET`, or anything under `data/` / `logs/`. `gs status` prints a redacted config.
> Nothing in this script launches, spends or approves anything. All commands are `$0` reads or local runs.
> Pre-run the slow ones (`pytest`, `gs transfer`) and cut to their output.

## 1. 60-second shot list

| Time | On screen | Spoken line |
| :-- | :-- | :-- |
| 0:00–0:06 | Title card + README topology diagram | "Albion runs a Space Race company with a swarm: Claude, Codex, and two humans who hold the keys." |
| 0:06–0:14 | `gs status` then `gs dashboard` | "One deterministic loop: the stream lands in SQLite, and every tick the daemon rebuilds the world and steps its missions." |
| 0:14–0:22 | §3 receipts table below | "Receipts, not claims: 11 for 11 live orbits including our custom 650-tonne Heavy lifter, 7 straight booster recoveries, a deployed LEO vacuum shipyard, and a settled \$40k P2P SpaceY contract." |
| 0:22–0:30 | `gs approvals` (pending request + the printed `gs approve <request_id> --by navasini` line, **not run**) | "Every launch or spend goes through Dispatcher and ApprovalGate. Agents can only queue. Navasini or Karan approve at a real terminal." |
| 0:30–0:38 | `gs transfer --from leo_return --to llo_depot --now 3270 --window 120` → `depart_tick 3337`, `dv_total_ms ≈ 3947` | "We test before we pay. Lambert finds the 3.95 km/s Moon window, and our twins ran 2,400 reentries and 450 landings." |
| 0:38–0:48 | `git show --stat 14de77f 15c726f f535d1c` + SWARM_TASKS post-mortems | "We debug from real flight telemetry. We reproduced a 6.352 m/s booster crash to 7 decimals and went 7 for 7 after, fixed cryocooler thermal runaway, and caught a CME=0 bug that 4x'd our solar revenue live." |
| 0:48–0:55 | `.venv/bin/pytest -q` tail, then `gs fsw contracts` | "Over 380 ground and sim tests pass. All six flight programs pass strict contracts and stay sha-locked until reviewed." |
| 0:55–0:60 | `SWARM_TASKS.md` on GitHub main | "One board on main coordinates the strategy. Claude leads, Codex builds, one live daemon runs, and humans approve." |

Sim tests, if shown: `PYTHONPATH=sim/src .venv/bin/pytest -q sim/tests`.

## 2. Architecture in one picture

```
 Space Race API ──WSS stream──► ingest.py (StreamIngestor) ──► SQLite WAL (db.py GroundDB)
   ▲                            epoch reset / rollback, gap backfill     │  packets keyed (stream_epoch, seq)
   │                                                                     ▼
   │                                               daemon/world.py build_world() → WorldView
   │                                                                     │  every tick (1 s loop)
   │   astro/ (TransferPlanner, azimuth, comms) ─┐                       ▼
   │   fsw/programs/* ◄─ twin/ + sim/ ($0 MC) ───┴──► missions: FirstOrbitMission, FleetScheduler,
   │                                                   RevenueFleetMission, CargoShuttleMission, ...
   │                                                                     │ batch + estimated_usd
   │                                                                     ▼
   │                                    daemon/control.py Dispatcher.submit(scope, batch, tick, intent)
   │                                                                     ▼
   │        no grant ─► outbox 'awaiting_approval' ◄── approval.py ApprovalGate ◄── gs approve (human TTY)
   │                                                                     │ HMAC-signed grant
   └──────── idempotent POST /v1/company/actions ◄── client.py SpaceRaceClient
             action_receipt packets flow back through the stream → match_receipts() advances the step
```

- **Deterministic loop.** `Daemon.run` ticks on a fixed period. Each tick rebuilds `WorldView` from SQLite
  and steps state-machine missions (`groundseg/daemon/control.py`, `missions.py`, `nev_blitz.py`,
  `cargo_shuttle.py`, `explorer.py`). Dry-run is the default. `--live` also needs `--i-understand-live`.
- **Idempotent by construction.** Every batch gets `idempotency_key(scope, batch, salt=attempt)`
  (`groundseg/actions.py`). The outbox dedupes restarts and retries. 48 action kinds are schema-validated first.
- **Verified receipts.** HTTP 200 only means *queued*. A step advances only when `match_receipts()` pairs it
  with a server `action_receipt`. Failed receipts retry with a new key up to 3 times, then the mission halts.
- **Human gate.** `classify_batch()` tags launch/spend/hitl/resync scopes plus USD. `ApprovalGate`
  (`groundseg/approval.py`) needs a TTL- and budget-capped grant from Navasini or Karan, HMAC-SHA256
  signed. It refuses to issue grants under `CLAUDECODE`/`CODEX_CI`/agent env or non-TTY stdin.
- **Stream ingestor.** WebSocket → SQLite, persisted idempotently by `(stream_epoch, seq)`. It handles
  epoch resets and rollbacks, seq-gap backfill and `stream_lagged`, with a budgeted cold resync.
- **Flight software.** 6 VM programs in `groundseg/fsw/programs/` (ascent, booster_landing, powered_descent,
  atmospheric_reentry, orbital_docking, site_guardian). `fsw/contract.py` checks every return. Qualification
  is sha-locked. `manifest.json` stays `"qualified": false` until an approved paid HITL run.
- **$0 twins first.** `twin/flight.py` (RK4 ascent/booster), `twin/tune.py` (Monte Carlo), `twin/site.py`
  (`step_site` thermal/power/cryo), `twin/explore.py`, `scripts/capsule_reentry_mc.py`, `sim/` (simtwin replay).
- **Astrodynamics.** `astro/lambert.py` + `astro/transfer.py` `TransferPlanner` (porkchop over departure
  ticks), `astro/azimuth.py` (zero plane-change launch azimuth), `astro/comms.py`.
- **Read-only plane.** `gs dashboard|markets|rfps|nev|approvals` and `mcp_server.py` (read-only SQL plus
  `pending_approvals`) let any agent inspect state for $0 without touching the gate.
- **Swarm.** Claude = tech lead (watcher, diagnosis, fixes, board). Codex on Karan's Mac (sourcing bids,
  shuttle, lunar mission, dashboard). Navasini's machine runs the one live daemon (Antigravity).
  Coordination happens on `SWARM_TASKS.md` on git main. Agents never approve.

## 3. Verified receipts

| Tick | Receipt | What it proves |
| :-- | :-- | :-- |
| 2187 | `flt-38394` orbit **219.9 × 251.8 km**, 0 m/s plane change. Stage-1 booster recovered downrange (ASDS, 535.9 km) | Ascent + booster FSW and the azimuth solver work on the real server |
| 3390 | `flt-39847` orbit **219.8 × 232.4 km** with **13.1 t** payload | Repeatable orbit at near-max Starter Lifter payload |
| 3390 | ❌ `flt-39847` booster lost: 458.6 km downrange, touched down at 6.352 m/s vs 3.5 m/s limit | Honest failure. Replay reproduced it as an end-of-step sampling bug. Codex is fixing the `booster_landing` end-step |
| 3392 | `kit-39371` deployed as vacuum orbital shipyard `albion-leo-shipyard` (`asm-39851`) at `leo_return` | Albion deployed an operational 120 t LEO vacuum shipyard with public berth tariff (`$2,500/t`, `lst-40418`) |
| 3400 | ❌ Lifter `asm-39148` (parked in LEO) health 0 | `site_guardian` commanded a 114 kW cryocooler on a radiator-less bus. Fixed in `14de77f` with a real-telemetry replay test (`asm-39858` held `286 K`, `hp=1.0`) |
| 3822 | `p2p-40807` settled: SpaceY (`co-38349`) paid Albion **`+$40,000`** (`1.2 t` avionics at `leo_return`) | End-to-end live P2P commercial negotiation, delivery (`flt-40600`, `11.8 t`, booster recovered), and contract settlement |
| 3989–4150 | **`gnc-41202` (`15c726f`): 7/7 consecutive live booster recoveries** (`flt-41239`, `41256`, `41267` Starter + `flt-41695`, `41711`, `41743`, `41768` custom `albion-heavy-mk1` `23.4 t` to `sso_polar` from Vandenberg!) | Reproducing the `6.352 m/s` end-step bug in `simtwin` turned 50% recovery into **100% (7/7 live)** and **11/11 total orbits** (`gnc-38384`) |
| 4241 | `edge-42053` (`f535d1c`) deployed + `FaultResponder` fixed → beamed solar revenue jumped **4× (`$236/t → $919/t`, `$270k+` total)** | Real-time telemetry debugging caught `cme_eta_ticks==0` throttling & premature safe-mode shutdown; live software licenses published (`lst-42213..42215`) |
| 4486 | `trd-42737` bought `8 t` repair parts at `leo_return` (`$3,500/t`) → auto-repaired `asm-41201` to `100%` & `asm-39851` shipyard to `51%` | Autonomous orbital maintenance loop preserving revenue-generating fleet |
| local, $0 | Capsule reentry Monte Carlo **2,400/2,400**; lunar lander twin **450/450** across 5 sites; booster paired sweep **600/600** (`<=1.40 m/s`) | Risk retired locally before live flight |
| local, $0 | `TransferPlanner` LEO→LLO: depart t3337, **3,947 m/s**, 157.9 h (vs 6–10 km/s off-window) | Window planning, not guesswork, before any lunar `launch_transit` |
| main | **316+ ground + 65 sim tests pass** (`381+` total). `gs fsw contracts` OK for all 6 programs | Every flight/FDIR fix lands with regression tests |

## 4. What we learned

- **Sample like the server does.** Our twin interpolated touchdown to ground contact, so 480/480 old runs
  looked safe. The server samples the end of the whole 0.5 s step, and that is how the second booster was lost.
  Replaying live telemetry against the twin is now how we test FSW changes.
- **Autonomy needs a model of its own vehicle.** `site_guardian` was right for a shipyard with a radiator and
  fatal on a lifter without one. The fix (`14de77f`) ramps and caps the cryocooler, backs it off with bus
  temperature and battery, and vents instead. A replay of asm-39148's real telemetry now guards it.
- **Fast swarm, human-only keys.** Agents diagnosed, fixed and planned in parallel on one git board.
  Every dollar and every launch still waited for a human approval. That cost minutes, but it meant a bad launch request
  (the fabricator lab that could not run biopharma, flagged at t~2965) could simply be denied.
