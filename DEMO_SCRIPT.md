# Albion — 3:00 PM PT Floor-Judging Demo Script (≤ 60 s)

Team Albion's ground segment for Space Race `v18.4`, mapped 1-to-1 to the `mntnview-hack.durableintel.com` judging cookbook: **(1) two-speed hybrid deterministic/agentic architecture**, **(2) verified live execution receipts**, **(3) human-only HMAC safety gate**, and **(4) multi-agent swarm coordination across Antigravity, Claude, and Codex**.

> **Live Demo Hygiene ($0 / Zero Secrets):** Never open `.env`, `.mcp.json`, `data/`, or `logs/`. Every command below is strictly `$0` read-only (`?mode=ro` SQLite or local twin). For screen shares without private intel/DMs, launch the browser dashboard with `--demo`.

---

## 1. Three Live `$0` Visual Surfaces (Keep Open Before Judges Arrive)

1. **Live Read-Only Browser Ops Dashboard (`web/`):**
   ```bash
   uv run --project sim --locked python -m web                 # live loopback http://127.0.0.1:8765/
   uv run --project sim --locked python -m web --demo --port 8766  # synthetic screen-share mode
   ```
   Shows NEV vs. rivals, 4 macro saturation gauges, fleet thermal/power/faults, geoscan heatmap, settled P2P receipts, and a read-only Navasini/Karan approval queue (zero execution endpoints in the browser).
2. **190 ms CLI Proof Card (`scripts/demo_showcase.py`):**
   ```bash
   .venv/bin/python scripts/demo_showcase.py
   ```
   Opens `data/groundseg.sqlite3?mode=ro` + verifies all 6 FSW contracts live in `<0.2 s` with automatic secret scrubbing.
3. **Swarm Coordination View:** Antigravity Swarm UI + [`SWARM_TASKS.md`](SWARM_TASKS.md) on GitHub `main` (Antigravity swarm + Claude Tech Lead + Codex builder synced on one git board).

---

## 2. 60-Second Stage-Winning Shot List

| Time | On Screen | Spoken Line |
| :--- | :--- | :--- |
| **0:00–0:08** | **Browser Dashboard (`http://127.0.0.1:8765/`)** + architecture diagram (§3) | "Albion runs Space Race with a two-speed hybrid swarm: a deterministic 1-second control loop below, Antigravity + Claude + Codex strategizing over `$0` read-only SQLite/MCP above, and two humans holding every key." |
| **0:08–0:18** | **Run `.venv/bin/python scripts/demo_showcase.py`** (~190 ms live card) | "Receipts, not claims: **11 for 11 live orbits** with **zero ascent RUDs** — including our custom 650-tonne Heavy lifter — **7 straight live booster recoveries** while top NEV rivals mostly have zero, a deployed LEO vacuum shipyard, and **`$52,000` in settled P2P cash**." |
| **0:18–0:28** | **Dashboard `Queue` tab** + `gs approvals` (show `gs approve <id> --by navasini\|karan`, **do not run**) | "Every launch, spend, HITL stand, or resync fails closed at `ApprovalGate`. Agents can only queue `awaiting_approval`. Only Navasini or Karan can sign an HMAC-verified, budget-capped grant at a real TTY — **zero unauthorized grants** across `$7.7M` audited spend." |
| **0:28–0:40** | **`git show --stat 14de77f 15c726f f535d1c`** + Dashboard thermal/revenue charts | "We close the loop from real flight telemetry: we reproduced a `6.352 m/s` booster crash to sub-millimeter parity in `simtwin` and went **7 for 7** after (`gnc-41202`), fixed cryocooler thermal runaway (`14de77f`), and caught a `CME=0` FDIR bug (`edge-42053`) that triggered a **7.88× live beamed-solar revenue jump (`$455k+` total)**." |
| **0:40–0:50** | **Pre-run `pytest -q` + `sim/tests` tail** + `gs fsw contracts` + `gs transfer` | "Before paying for flight, our `$0` digital twins ran **2,400/2,400 reentries**, **600/600 paired booster landings**, **450/450 lunar descents**, and **100/100 site-autonomy scenarios**. **400+ tests** and all **6/6 SHA-locked FSW contracts** pass under `SPACERACE_AGENT_MODE=1`." |
| **0:50–0:60** | **Swarm UI + `SWARM_TASKS.md` on `main`** | "When Kessler debris wiped our polar wave and avionics ran short in LEO, the swarm added a hard Kessler loss interlock, fixed repair prioritization, sold our flight software to #2 Starbound, and shipped an ROI rescue planner — all coordinated cleanly on `main`." |

---

## 3. Two-Speed Hybrid Swarm Architecture (Cookbook Mapping)

```
  [SLOW AGENTIC PLANE — $0 READ-ONLY]
  Antigravity Swarm (Gatekeeper / GNC / MonteCarlo / NEV-Blitz / Verifier)
  + Claude (Tech Lead) + Codex (Dashboard / Market / Twin Parity)
  └─ Reads ONLY local SQLite (?mode=ro), MCP server, SWARM_TASKS.md, & $0 Twins (twin/ + sim/)
                                          │ proposes code / queues intents
                                          ▼
  ══════════════════════════ HUMAN SAFETY BOUNDARY ══════════════════════════
  groundseg/approval.py: ApprovalGate (Navasini / Karan ONLY, TTY + challenge code,
  HMAC-SHA256 signed, TTL/budget capped; blocks SPACERACE_AGENT_MODE/CLAUDECODE/CODEX_CI/non-TTY)
  ═══════════════════════════════════════════════════════════════════════════
                                          │ verified ApprovalGrant
                                          ▼
  [FAST DETERMINISTIC PLANE — 1 s LOOP]
  Space Race WSS/REST ─► ingest.py ─► SQLite WAL (stream_epoch, seq) ─► WorldView
     ▲                                                                       │
     └─── idempotent POST /v1/company/actions ◄─ SpaceRaceClient ◄─ Dispatcher.submit()
          (48-action schema validator, deterministic idempotency_key, receipt-gated FSM)
```

---

## 4. Verified Live & Twin Receipts

| Scope | Receipt / Metric | What It Proves |
| :--- | :--- | :--- |
| **Live Orbits** | **11/11 (100%), 0 ascent RUDs** — 7 Starter (`earth_jiuquan -> leo_return`) + 4 custom 650 t Heavy `albion-heavy-mk1` (`bp-41677`, `23.4 t` to `sso_polar` from Vandenberg) | Generalized GNC (`gnc-38384`) + zero-plane-change azimuth solver across light & custom parametric heavy vehicles |
| **Booster Reuse** | **7/7 consecutive live recoveries** (`gnc-41202`, `15c726f`: `flt-41239..41768`), 9/11 overall (while #1–#6 on NEV mostly have 0) | Real-telemetry debugging: reproducing `flt-39847`'s `6.352 m/s` end-step bug in `simtwin` drove recovery from 50% to 100% |
| **Orbital Infra** | **LEO Vacuum Shipyard `asm-39851`** deployed at `leo_return` (`t3392`, `kit-39371`) | End-to-end orbital logistics & public berth infrastructure |
| **Settled P2P Cash** | **`$52,000` cumulative settled P2P**: `p2p-40807` (`+$40,000` SpaceY `co-38349`, `1.2 t` avionics) + `p2p-42844` (`+$12,000` #2 Starbound `co-36931`, `gnc-38384` license) | Live commercial monetization of both orbital cargo and flight-proven GNC software |
| **Live FDIR Fix** | **`edge-42053` (`f535d1c`)** bound to 28 assemblies (`t4241`) → **7.88× immediate pulse jump** (`$369/t -> $2,905/t`), **`$455,849+` cumulative beamed solar** | Live anomaly triage: caught `cme_eta_ticks==0` throttling & premature safe-mode shutdown |
| **Human Gate** | **0 unauthorized grants** across 8 Navasini grants (`$7.73M` spent / `$10.51M` cap), 0 bypasses | Fail-closed human-in-the-loop governance enforced in `Dispatcher`, `SpaceRaceClient`, `qualify.py`, CLI, and CI |
| **NEV Recovery** | **Honest story:** Credit debt + Kessler loss of our 12-sat polar wave (`t4265–4276`) & LEO avionics repair bottleneck dragged NEV negative, so we shipped a hard Kessler loss interlock (`heavy_solar_blitz.py`), revenue-first repair guards (`f5e4853`), `$52k` P2P licensing, and `scripts/final_nev_rescue.py`. | Engineering rigor under live setbacks — every incident became an automated regression guard |
| **$0 Digital Twins** | Reentry **2,400/2,400**, Booster **600/600** (`<=1.40 m/s`), Lunar Lander **450/450** (5 sites), `step_site` **100/100** (7 scenarios + 6 worlds), Spaceports **50/50** | Risk retired locally before spending a single live dollar |
| **Test & Contract Suite** | **400+ tests passing** (`tests/` + `sim/tests/`) under `SPACERACE_AGENT_MODE=1`; **`gs fsw contracts` 6/6 OK** (SHA-locked) | Production CI discipline across every swarm merge |

---

## 5. Frontier Swarm Science (Live `$0` Judge Demos)

- **DeepSeek-R1 GRPO / Kimi PARL RLVR (`.venv/bin/python -m groundseg.twin.grpo_fsw`, ~0.65 s):** Evolves a crashing `5.10 m/s` (`0%` landing) booster policy to **`1.94 m/s` (`100%` landing, `R: -2.96 -> +13.10`)** across 80 real 0.5 s RK4 rollouts using exact group-relative advantages `A_i = (r_i - mean)/(std + 1e-8)`.
- **Swarm Science Telemetry Report (`.venv/bin/python scripts/swarm_science_report.py`, ~0.2 s):** Strictly `?mode=ro` `$0` report linking our live SQLite DB to Tsinghua MacNet / Kimi PARL DAG topology, CoSIR surprisal discoveries (`6.352 m/s -> 7/7`, `CME=0 -> 7.88×` solar), HuggingFace `s^3`, and IAAC edge stigmergic autonomy.
- **SwarmHarm Red-Team Benchmark (`.venv/bin/pytest -q tests/test_swarmharm_guard.py`, 6/6 in 0.4 s):** Executable proof of **100% containment** — blocks agent env-spoofing, HMAC/TTL tampering, multi-agent spend-smurfing, replay double-spend, and cascading `FaultResponder` shutdowns.

---

## 6. Judge Q&A Cheat Sheet (3 Core Questions)

1. **Q: Your flight & booster record is 11/11 and 7/7 — why is NEV still recovering?**
   - **A:** We took `$1.2M+` in Venture Credit to scale a 12-satellite `sso_polar` beamed-solar wave; Kessler debris wiped all 12 polar units (`t4265–4276`) and an orbital avionics shortage delayed repairs on our 4 surviving LEO satellites. Rather than gambling blind, we immediately added a 500-tick Kessler collision interlock, fixed repair prioritization so spent stages never steal parts from solar sats, closed `$52k` in P2P deals (including licensing our 11/11 ascent GNC to #2 Starbound), and built `scripts/final_nev_rescue.py` to model the exact ROI of a reused-booster repair mission vs. debt paydown.
2. **Q: How do you guarantee an autonomous agent can't spend cash, launch, or self-approve?**
   - **A:** Defense in depth across four layers: `SpaceRaceClient` and `Dispatcher` both fail closed with `HumanApprovalRequired` unless presented a valid `ApprovalGrant`; `ApprovalGate` only accepts **Navasini** or **Karan**, signs grants with HMAC-SHA256 (`SPACERACE_APPROVAL_SECRET`) so raw SQLite edits fail verification, and rejects `gs approve` whenever `stdin` isn't a real TTY or any agent/CI env var (`SPACERACE_AGENT_MODE`, `CLAUDECODE`, `CODEX_CI`, `ANTIGRAVITY_AGENT`, `CI`) is set. Even the browser dashboard (`web/`) and MCP server are strictly `?mode=ro` with zero write or approval endpoints.
3. **Q: How did your multi-agent swarm actually coordinate without stepping on each other?**
   - **A:** Strict file ownership + one shared git coordination board (`SWARM_TASKS.md`) + one live daemon rule. Antigravity's specialized swarm built the gatekeeper, 6 hardened FSW programs, multi-phase twins, and deal/rescue scripts; Claude acted as Tech Lead triaging live anomalies and writing regression tests; Codex built the `simtwin` sub-millimeter replay lab, Kessler interlocks, and read-only `web/` dashboard; and Navasini/Karan remained the sole human approvers. Every flight bug (`6.352 m/s` booster end-step sampling, radiator-less cryocooler runaway, `CME=0` throttle) was reproduced in a local test before touching live flight software.
