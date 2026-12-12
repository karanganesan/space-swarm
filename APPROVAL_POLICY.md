# Human Approval Policy & Operator Runbook (Navasini / Karan)

All live launches, cash/credit spending, outbound asset transfers, metered HITL test stands, and paid cold-recovery resyncs are gated by `groundseg/approval.py`.

## Authorized Approvers

Only **Navasini** (`navasini`) and **Karan** (`karan`) are authorized to issue approval grants (controlled by `SPACERACE_APPROVERS=navasini,karan` in `.env`).
All other identities (including AI agents, bots, and unauthorized users) fail closed with `PermissionError`.

## Defense-in-Depth Controls

1. **Interactive TTY + Challenge Code:** `gs approve` requires a real interactive terminal (`sys.stdin.isatty()`), blocks execution under agent/CI environment flags (`SPACERACE_AGENT_MODE`, `CLAUDECODE`, `CLAUDE_CODE`, `ANTIGRAVITY_AGENT`, `CODEX_CI`, `CI`, `GITHUB_ACTIONS`), and requires typing a random 4-hex confirmation code (`APPROVE XXXX`).
2. **HMAC-SHA256 Tamper Protection:** When `SPACERACE_APPROVAL_SECRET` is set in `.env`, every grant stored in SQLite `approval_grants` is signed with HMAC-SHA256 over `(grant_id, approver, scopes, max_usd, created_at, expires_at, request_id, idempotency_key)`. Any raw SQLite edit invalidates the signature and fails closed.
3. **Time-Bounded & Budget-Capped:** Every grant carries a TTL (default 30 minutes), explicit scopes (`launch`, `spend`, `hitl`, `resync`, or `all`), and a USD ceiling (`max_usd`). Each executed operation deducts from `remaining_usd`.
4. **Safe Daemon Pause:** When a live daemon encounters an unapproved batch, `Dispatcher.submit()` records a pending row in `approval_requests`, sets `outbox.status = 'awaiting_approval'`, logs the exact approval command, and pauses the mission without consuming retry attempts or halting. Once Navasini or Karan approves, the next tick executes the batch automatically.

## Operator Commands

### 1. Inspect Pending Requests & Active Grants
```bash
gs approvals          # pending requests + active grants
gs approvals --all    # include history (resolved/expired/revoked)
```

### 2. Approve a Specific Pending Request (Recommended)
Binds the grant to that exact request's `idempotency_key`, required scopes, and estimated USD:
```bash
gs approve req-a1b2c3d4 --by navasini --ttl-minutes 30 --reason "First orbit propellant buy"
gs approve req-a1b2c3d4 --by karan    --ttl-minutes 30 --reason "First orbit launch"
```

### 3. Issue a Time-Bounded, Budget-Capped Session Grant
```bash
gs approve --by navasini --scope launch,spend --max-usd 500000 --ttl-minutes 30 --reason "LEO blitz window"
gs approve --by karan    --scope hitl         --max-usd 6000   --ttl-minutes 20 --reason "Ascent HITL 3-seed qual"
gs approve --by karan    --scope resync       --max-usd 0      --ttl-minutes 10 --reason "Compact cold resync"
```

### 4. Inline Approval for CLI Commands
```bash
gs qualify flight albion-ascent --blueprint bp-starter --accept-fee 2000 --approver karan
gs resync --yes --approver navasini
```

### 5. Emergency Revocation
Immediately invalidates an active grant so no further actions can spend against it:
```bash
gs revoke apr-0123456789ab
```

## Secret Setup (`.env`)
```bash
# Generate a strong signing secret once and store ONLY in git-ignored .env
python3 -c "import secrets; print('SPACERACE_APPROVAL_SECRET=' + secrets.token_hex(32))" >> .env
echo "SPACERACE_APPROVERS=navasini,karan" >> .env
```
