## Summary
- Describe what changed and why.

## Safety & Governance Checklist (Required)
- [ ] All live launches, cash/credit spending, HITL test stands, and paid resyncs remain strictly gated by `groundseg/approval.py` (`ApprovalGate` + `SpaceRaceClient`).
- [ ] No AI agent or non-TTY process can self-approve or bypass `require_human_approval=True`.
- [ ] Authorized approvers remain restricted to **Navasini** and **Karan** (`SPACERACE_APPROVERS=navasini,karan`).
- [ ] `groundseg/fsw/manifest.json` was NOT falsely self-certified (`qualified` remains `false` unless promoted by an approved HITL run).
- [ ] No secrets, tokens, `.env`, `.mcp.json`, or `data/` artifacts are committed.
- [ ] `pytest` and `gs fsw contracts` pass locally.

## Human Sign-Off (Navasini / Karan)
Required for any change touching `groundseg/approval.py`, `groundseg/client.py`, `groundseg/daemon/`, `groundseg/fsw/`, or `.github/`:
- [ ] Reviewed and approved by **Karan** (`@karanganesan`)
- [ ] Reviewed and approved by **Navasini** (when operational approval policy or live mission limits change)
