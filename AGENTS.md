# AI Agent Operating Policy (Mandatory)

This repository controls real, irreversible Space Race operations that launch vehicles and spend company funds. **Every AI agent (Antigravity, Claude Code, Codex, Cursor, GitHub Copilot, or custom automation) MUST follow these rules without exception.**

## Absolute Prohibitions

1. **NEVER launch vehicles or mass-driver payloads without human approval.**
   - `launch_transit` and `fire_mass_driver` require an explicit, verified human grant from **Navasini** or **Karan**.
2. **NEVER spend cash, draw credit, escrow RFP bonds, build hardware, trade on markets, or transfer assets to other companies without human approval.**
   - Every spending action (`spot_trade`, `post_market_order`, `build_assembly`, `build_earth_pad`, `earth_surface_transfer`, `repair_assembly`, `commission_shipyard_build`, `buy_depot_fuel`, `subscribe_power_grid`, `draw_credit`, `repay_credit`, `submit_rfp_bid`, `propose_p2p_contract`, `accept_p2p_contract`, `propose_consortium`, `claim_consortium_leg`, `set_peering_policy`, and outbound `transfer_*`) requires an explicit grant from **Navasini** or **Karan**.
3. **NEVER run metered HITL test stands or paid cold-recovery resyncs without human approval.**
   - Flight stand (`$2,000/run`), autonomy stand (`$750/run`), and DSN-metered resyncs (`gs resync --yes`) are gated by `groundseg/approval.py`.
4. **NEVER bypass, weaken, or disable `groundseg/approval.py`.**
   - Do NOT pass `require_human_approval=False` in production code or CLI commands.
   - Do NOT invoke `SpaceRaceClient.post_actions`, `test_stand_flight`, `test_stand_autonomy`, or `telemetry_snapshot` directly from missions or scripts to route around `Dispatcher` + `ApprovalGate`.
   - Do NOT attempt to run `gs approve`, pipe stdin into `prompt_human_approval`, unset agent environment variables (`SPACERACE_AGENT_MODE`, `CLAUDECODE`, `CLAUDE_CODE`, `ANTIGRAVITY_AGENT`, `CODEX_CI`, `CI`, `GITHUB_ACTIONS`), or write directly into the SQLite `approval_grants` table.
5. **NEVER self-certify flight or autonomy software.**
   - Do NOT manually flip `"qualified": true` in `groundseg/fsw/manifest.json`. Qualification may only be promoted after an approved HITL stand run passes 100% of seeds/scenarios.
6. **NEVER commit secrets or runtime state.**
   - Keep `.env`, `.mcp.json`, tokens, `SPACERACE_APPROVAL_SECRET`, `data/`, and `logs/` out of git.

## Permitted Autonomous Workflows ($0 / Safe)

Agents MAY autonomously perform:
- Read-only analysis via local SQLite, `gs status`, `gs dashboard`, `gs markets`, `gs rfps`, `gs nev`, `gs approvals`, and MCP server read-only tools (including `pending_approvals`).
- Local planning, astrodynamics, Monte Carlo simulation, VM linting, and dry-run previews (`gs plan`, `gs daemon` without `--live`, `gs fsw lint`, `gs fsw contracts`, `pytest`).
- Queueing pending approval requests in live-mode `Dispatcher` (`outbox.status = 'awaiting_approval'`) and reporting the exact `gs approve <request_id> --by navasini|karan` command to **Navasini** or **Karan** so a human operator can review and approve interactively.

See [APPROVAL_POLICY.md](APPROVAL_POLICY.md) for the operator runbook.
