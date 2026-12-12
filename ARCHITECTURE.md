# Space Swarm — Ground Segment Architecture

Zero-DSN-waste local-first architecture for Space Race v18.4, combining live stream ingestion, astrodynamics, white-box RK4 & site-autonomy digital twins, autonomous NEV/exploration missions, and a fail-closed **Navasini / Karan** human approval gatekeeper.

## System Topology

```mermaid
flowchart LR
    API["Space Race API (WSS + REST)"] -->|"$0 stream + snapshots"| ING["groundseg/ingest.py"]
    ING --> DB[("SQLite WAL (GroundDB)")]

    DB --> WV["daemon/world.py (WorldView)"]
    DB --> READ["Read-Only $0 Plane (dashboard, markets, rfps, revenue, playbook, mcp_server, cli)"]

    ASTRO["astro/ (kepler, lambert, transfer, azimuth, comms, bodies)"] --> PLAN["Missions & Schedulers (control, missions, nev_blitz, explorer)"]
    WV --> PLAN
    TWIN["twin/ + sim/ (physics, vehicle, vm, flight, sim, site, explore, simtwin)"] --> FSW["fsw/ (programs/*, contract, registry, qualify)"]
    FSW --> PLAN

    PLAN -->|"batch + estimated_usd"| DX["daemon/control.py (Dispatcher)"]
    DX --> GATE{"groundseg/approval.py (Navasini / Karan ONLY)"}
    FSW -->|"HITL $2k/$750"| GATE
    READ -.->|"pending_approvals / gs approve TTY"| GATE

    GATE -->|"unapproved -> awaiting_approval"| DB
    GATE -->|"HMAC-verified grant"| CLIENT["groundseg/client.py (SpaceRaceClient)"]
    CLIENT -->|"idempotent POST"| API
```

## Module Map

| Layer | Modules | Responsibility |
| --- | --- | --- |
| **Transport & Storage** | `groundseg/config.py`, `client.py`, `db.py`, `ingest.py`, `actions.py` | Keep-Alive REST client (hard human-approval guard), SQLite WAL persistence, `$0` WSS/REST stream ingestor, 48-action schema validator & deterministic idempotency keys. |
| **Human Gatekeeper** | `groundseg/approval.py`, `AGENTS.md`, `CLAUDE.md`, `APPROVAL_POLICY.md` | Fail-closed Navasini/Karan approval enforcement (`launch`, `spend`, `hitl`, `resync`), TTY + agent-env blocking, HMAC-SHA256 grant signing, budget/TTL tracking. |
| **Astrodynamics** | `groundseg/astro/{constants,kepler,lambert,transfer,azimuth,comms,bodies}.py` | Kepler/Lambert 3D solvers, launch azimuth corridors, ground-dish & relay comms prediction, dynamic catalog body/spaceport resolver, synodic auto-windowing, CW 2-impulse rendezvous. |
| **Digital Twins & Flight Lab** | `groundseg/twin/{physics,vehicle,vm,flight,sim,tune,site,explore}.py`, `rehearsal.py`, `sim/` | Starlark/VM sandbox, 6-phase RK4 flight & multi-seed Monte Carlo twins, dynamic 72-tick thermal/power/cryo `step_site` simulator, multi-world explorer harness, `$0` rehearsal server, and Karan's `simtwin` flight lab. |
| **Onboard Software (FSW)** | `groundseg/fsw/{programs/*,contract.py,registry.py,qualify.py,manifest.json,qualification.json}` | 6 hardened VM programs (`ascent`, `booster_landing`, `powered_descent`, `atmospheric_reentry`, `orbital_docking`, `site_guardian`), empty-telemetry contracts, SHA-locked local qualification, and approval-gated HITL qualification. |
| **Control & Automation** | `groundseg/daemon/{control,missions,nev_blitz,explorer}.py` | `Dispatcher`, `FaultResponder`, `FirstOrbitMission`, `BaseMission` + `FleetScheduler`, `nev_blitz` (RFP sniper, 4-curve revenue fleet, zero-G return, tollbooths), and dynamic `SolarExplorerMission`. |
| **Strategy, CLI & MCP** | `groundseg/strategy/{dashboard,markets,revenue,rfps,playbook}.py`, `cli.py`, `mcp_server.py` | Local `$0` telemetry dashboard, AMM/macro/orderbook analytics, NEV/credit ROI, 4-curve Winning Playbook allocator, `gs` CLI, and strictly read-only stdio JSON-RPC 2.0 MCP server. |

## File Ownership & Zero-Conflict Integration Slots

| Owner | Paths | Integration Contract |
| --- | --- | --- |
| **Core Ground Segment & Gatekeeper** | `groundseg/{approval,client,db,ingest,actions,cli,mcp_server}.py`, `groundseg/daemon/*`, `groundseg/astro/*`, `groundseg/fsw/*`, `groundseg/twin/*`, `groundseg/strategy/{dashboard,markets,revenue,rfps,playbook}.py`, `.github/*`, `AGENTS.md`, `CLAUDE.md`, `APPROVAL_POLICY.md`, `PLAYBOOK.md`, `ARCHITECTURE.md` | All live launches, cash/credit spending, HITL stands, and paid resyncs MUST route through `Dispatcher.submit(..., estimated_usd=...)` / `ApprovalGate` (Navasini or Karan only). |
| **Karan's Offline Flight Lab** | `sim/`, `groundseg/twin/{flight,tune}.py`, `groundseg/rehearsal.py`, `tests/test_twin.py` | `$0` offline flight simulator, SHA-locked `qualification.json`, and local rehearsal (`SimServer` uses an ephemeral rehearsal-DB grant). |
| **Karan / Claude Extension Slots (Zero-Conflict)** | `web/` (UI / dashboard frontend), `groundseg/strategy/market_maker.py`, `groundseg/strategy/intel.py` | Read state exclusively from `GroundDB` (`data/groundseg.sqlite3`, read-only SQL / `WorldView`) or `McpServer` (`$0` DSN). Any live market-making or intel-bidding actions MUST submit through `Dispatcher.submit(scope, batch, tick, intent, estimated_usd=...)` so Navasini/Karan `ApprovalGate` intercepts and pauses unapproved orders cleanly with `awaiting_approval`. |

## Quick Verification Commands

```bash
gs fsw contracts                          # Verify all 6 VM programs pass lint + empty-telemetry contracts
gs playbook                               # $0 offline 4-curve winning NEV playbook from local SQLite
gs approvals                              # Inspect pending Navasini/Karan approval requests & active grants
.venv/bin/pytest -q                       # Core groundseg + gatekeeper + GNC + Monte Carlo + playbook suite
PYTHONPATH=sim/src .venv/bin/pytest -q sim/tests  # Offline simtwin flight-lab suite
```
