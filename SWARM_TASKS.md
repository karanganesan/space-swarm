# Space Swarm — Live Handoff & Task Board

Shared git sync board between our Ground Segment swarm and Karan + Claude (`git pull` before editing, commit/push incrementally, NEVER bypass `groundseg/approval.py`).

## 1. Race-to-$22M+ Live Ops Checklist (Navasini / Karan Manual Only)

> Every live launch, cash/credit spend, HITL test stand, and paid resync MUST be approved interactively by **Navasini** or **Karan** (`gs approve <req_id> --by navasini|karan`). Agents cannot self-approve.

- [ ] Start `$0` stream ingestor (`gs ingest`), run **one** `$2,000` HITL flight check (`gs qualify flight albion-ascent --blueprint bp_starter_lifter_mk1 --accept-fee 2000 --approver karan`), and run `uv run sim compare` for twin-vs-server parity.
- [ ] Approve & launch **First Orbit** (`~$99k` -> `leo_return` -> unlocks `$2.5M` Venture Credit ceiling + `-62%` reusable S1 booster discount).
- [ ] Deploy core revenue stack via `gs daemon --profile nev-blitz --live --i-understand-live` (approving queued batches as they pause in `gs approvals`):
  - 3–4× `albion_compute_sat` (`$2,790/tick` each, ~46-tick payback)
  - 2–4× `albion_power_sat` (`sso_polar` / `geo_ring`)
  - `albion_biopharma_lab` + `albion_return_capsule` (`$241.8k/t`, `~$2.4M`/return)
  - Snipe profitable open sealed-bid RFPs
- [ ] Qualify `albion-site-guardian` (`$5,250` HITL after Wave 2 `lunar_night` fix lands), then deploy lunar `albion_relay_tollbooth` + `albion_lunar_mass_driver` (`0 t` fuel, `25 t/shot`) + orbital vacuum shipyard (`use_local_fabrication=True`, `$0` cash) + Mars/Psyche PGMs.

## 2. Karan + Claude Zero-Conflict Parallel Backlog

> **File locks:** Do NOT modify Wave 2 files listed in Section 3 while `[in_progress]`. All live actions MUST submit through `Dispatcher.submit(..., estimated_usd=...)` so Navasini/Karan `ApprovalGate` intercepts unapproved orders cleanly.

- [ ] **`web/`** — Read-only live Browser Ops Dashboard over `data/groundseg.sqlite3` (`$0` DSN): NEV vs rivals, fleet thermal/power/faults, 4 macro export curve saturation meters, geoscan heatmap, and Navasini/Karan pending approval queue with copy-paste `gs approve <req_id> --by navasini|karan` commands.
- [ ] **`groundseg/strategy/market_maker.py` + `tests/test_market_maker.py`** — Dynamic P2P orderbook market-maker & cross-hub arbitrageur (all orders routed through `Dispatcher` + `ApprovalGate`).
- [ ] **`groundseg/strategy/intel.py` + `tests/test_intel.py`** — Live rival NEV tracker, public utility tariff finder, DM/comms summarizer, and consortium leg matcher (read-only over `GroundDB`; actions via `Dispatcher`).
- [ ] **`sim/runs/hitl_compare.md`** — Live HITL-vs-twin parity report generated from `uv run sim compare`.

## 3. Our Swarm Status (Auto-Updated on Every Push)

- [x] **Wave 1 (`0c68c9b`)** — Merged Karan PR #1 (`bce2c8f`) + Navasini/Karan `ApprovalGate` + GitHub governance + 490/490 multi-phase GNC + 75/75 Jiuquan local-twin qual + NEV Blitz & Winning Playbook (227/227 tests passing).
- [x] **Architecture Doc (`0574c66`)** — `ARCHITECTURE.md` system diagram, module map, and zero-conflict integration slots.
- [in_progress] **Wave 2 — Site Autonomy Twin & Solar-System Exploration:**
  - [in_progress] `groundseg/twin/site.py`, `groundseg/twin/explore.py`, `tests/test_site_explore.py` (72-tick `step_site` thermal/power/cryo/FDIR twin + multi-world exploration sweep)
  - [in_progress] `groundseg/fsw/programs/site_guardian.py` (eclipse power-budget fix for `lunar_night` & `silica_glaze`)
  - [x] `groundseg/astro/bodies.py`, `groundseg/daemon/explorer.py`, `tests/test_explorer.py`, updated 4.5-hour `PLAYBOOK.md` (zero-hardcoding solar-system resolver, synodic auto-windowing, CW 2-impulse rendezvous, dynamic `SolarExplorerMission`)

## 4. Sync Protocol

1. Pull latest `origin/main` before starting a backlog item.
2. Mark claimed items `[in_progress (claude)]` (or `[x]` with commit SHA when merged) in `SWARM_TASKS.md` and push promptly.
3. Run `SPACERACE_AGENT_MODE=1 .venv/bin/pytest -q` and `PYTHONPATH=sim/src .venv/bin/pytest -q sim/tests` before every push.
4. Keep `.env`, `.mcp.json`, tokens, `data/`, and `logs/` untracked; never weaken or bypass `groundseg/approval.py` (Navasini & Karan only).
