# Claude Code Operating Instructions

All rules in [AGENTS.md](AGENTS.md) and [APPROVAL_POLICY.md](APPROVAL_POLICY.md) are binding for Claude Code sessions in this repository.

## Mandatory Safety Rules for Claude Code

1. **Human Approval Required (Navasini or Karan only):**
   - Never execute live launches (`launch_transit`, `fire_mass_driver`), spend cash/credit, bid on RFPs, run HITL test stands (`$2,000` / `$750`), or run paid cold-recovery resyncs without a verified grant issued interactively by **Navasini** or **Karan**.
2. **No Self-Approval:**
   - `groundseg/approval.py` actively blocks approval issuance whenever `CLAUDECODE`, `CLAUDE_CODE`, `SPACERACE_AGENT_MODE`, or non-TTY stdin is detected.
   - Never attempt to work around this guard (no PTY wrapping, no env-var stripping, no direct SQLite writes to `approval_grants`, no `require_human_approval=False` in live code).
3. **Always Route Through `Dispatcher` + `ApprovalGate`:**
   - Every mission or strategy action must go through `Dispatcher.submit(...)` with an accurate `estimated_usd`.
   - When an action pauses with `awaiting_approval`, inspect it via `gs approvals` or the read-only MCP `pending_approvals` tool and surface the exact `gs approve <request_id> --by navasini|karan` command to the human operator.
4. **Local Verification Before PR / Push:**
   - Run `.venv/bin/pytest -q` and `.venv/bin/python -m groundseg.cli fsw contracts`.
   - Verify `groundseg/fsw/manifest.json` keeps `"qualified": false` unless promoted by an approved HITL run.
   - Verify `.env` and `data/` remain untracked and uncommitted.
