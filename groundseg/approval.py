"""Human-in-the-loop approval gatekeeper for real-site launches and money-spending operations.

Design invariants:
  1. Only authorized human approvers (Navasini or Karan, configurable via SPACERACE_APPROVERS)
     may grant approval for live launches, cash/credit spending, asset transfers to other
     companies, metered HITL test stands ($2,000 / $750), or paid cold-recovery resyncs.
  2. Autonomous agents cannot self-approve:
       - Interactive approval requires a real human TTY (`sys.stdin.isatty()`), rejects
         execution when `SPACERACE_AGENT_MODE=1` (or common CI/agent env flags), and
         requires typing a random challenge code.
       - When `SPACERACE_APPROVAL_SECRET` is configured in `.env`, every persisted grant
         carries an HMAC-SHA256 signature so raw SQLite edits cannot forge a grant.
  3. Unapproved live operations fail closed (`HumanApprovalRequired` in `SpaceRaceClient`
     and `qualify.py`; `awaiting_approval` pause + pending request row in `Dispatcher`).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Iterable

from .config import ROOT, _load_dotenv
from .db import GroundDB

# Default authorized human approvers (Navasini and Karan; "karen" accepted as voice-to-text alias).
DEFAULT_APPROVERS: frozenset[str] = frozenset({"navasini", "karan", "karen"})

VALID_SCOPES: frozenset[str] = frozenset({"launch", "spend", "hitl", "resync", "all"})

# Actions that physically launch vehicles or mass-driver payloads in the live simulation.
LAUNCH_ACTION_KINDS: frozenset[str] = frozenset({
    "launch_transit",
    "fire_mass_driver",
})

# Actions that spend cash, escrow bonds/payments, incur fees/debt, or commit capital.
SPEND_ACTION_KINDS: frozenset[str] = frozenset({
    "spot_trade",
    "post_market_order",
    "build_assembly",
    "build_earth_pad",
    "earth_surface_transfer",
    "repair_assembly",
    "commission_shipyard_build",
    "buy_depot_fuel",
    "subscribe_power_grid",
    "draw_credit",
    "repay_credit",
    "submit_rfp_bid",
    "propose_p2p_contract",
    "accept_p2p_contract",
    "propose_consortium",
    "claim_consortium_leg",
    "set_peering_policy",
})

# Transfer actions are gated as "spend" when moving physical assets to another company.
OUTBOUND_TRANSFER_KINDS: frozenset[str] = frozenset({
    "transfer_cargo",
    "transfer_propellant",
    "transfer_power",
})

# Environment variables indicating a non-human / automated agent execution context.
_AGENT_ENV_FLAGS = (
    "SPACERACE_AGENT_MODE",
    "CLAUDECODE",
    "CLAUDE_CODE",
    "ANTIGRAVITY_AGENT",
    "CODEX_CI",
    "CI",
    "GITHUB_ACTIONS",
)


class HumanApprovalRequired(PermissionError):
    """Raised when a live launch or money-spending call lacks Navasini/Karan human approval."""

    def __init__(
        self,
        message: str,
        *,
        scopes: tuple[str, ...] = (),
        estimated_usd: float = 0.0,
        request_id: str | None = None,
    ):
        super().__init__(message)
        self.scopes = scopes
        self.estimated_usd = estimated_usd
        self.request_id = request_id


@dataclass(frozen=True)
class ApprovalGrant:
    grant_id: str
    approver: str
    scopes: tuple[str, ...]
    max_usd: float
    spent_usd: float
    created_at: float
    expires_at: float
    request_id: str | None = None
    idempotency_key: str | None = None
    reason: str = ""
    signature: str | None = None
    revoked_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["scopes"] = list(self.scopes)
        d["remaining_usd"] = max(0.0, self.max_usd - self.spent_usd)
        d["active"] = self.is_active()
        return d

    def is_active(self, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        return self.revoked_at is None and t <= self.expires_at

    def covers_scopes(self, required_scopes: Iterable[str]) -> bool:
        if "all" in self.scopes:
            return True
        return set(required_scopes).issubset(set(self.scopes))

    def remaining_usd(self) -> float:
        return max(0.0, self.max_usd - self.spent_usd)


# --------------------------------------------------------------------------- configuration helpers
def authorized_approvers() -> frozenset[str]:
    dot = _load_dotenv(ROOT / ".env")
    raw = os.environ.get("SPACERACE_APPROVERS") or dot.get("SPACERACE_APPROVERS") or ""
    if not raw.strip():
        return DEFAULT_APPROVERS
    parsed = frozenset(p.strip().lower() for p in raw.split(",") if p.strip())
    return parsed or DEFAULT_APPROVERS


def normalize_approver(name: str) -> str:
    n = (name or "").strip().lower()
    allowed = authorized_approvers()
    if n == "karen" and "karan" in allowed:
        n = "karan"
    if not n or n not in allowed:
        display = ", ".join(sorted(a for a in allowed if a != "karen")) or "karan, navasini"
        raise PermissionError(
            f"Unauthorized approver {name!r}. Only human approvers ({display}) may approve live launches or spending."
        )
    return "karan" if n == "karen" else n


def approval_secret() -> str | None:
    dot = _load_dotenv(ROOT / ".env")
    sec = os.environ.get("SPACERACE_APPROVAL_SECRET") or dot.get("SPACERACE_APPROVAL_SECRET") or ""
    return sec.strip() or None


def is_agent_context() -> bool:
    """True when running under an autonomous agent or non-interactive CI environment."""
    for flag in _AGENT_ENV_FLAGS:
        v = (os.environ.get(flag) or "").strip().lower()
        if v and v not in ("0", "false", "no"):
            return True
    return False


def _sign_payload(
    *,
    grant_id: str,
    approver: str,
    scopes: tuple[str, ...],
    max_usd: float,
    created_at: float,
    expires_at: float,
    request_id: str | None,
    idempotency_key: str | None,
    secret: str,
) -> str:
    canonical = json.dumps(
        {
            "grant_id": grant_id,
            "approver": approver,
            "scopes": sorted(scopes),
            "max_usd": round(float(max_usd), 4),
            "created_at": round(float(created_at), 3),
            "expires_at": round(float(expires_at), 3),
            "request_id": request_id,
            "idempotency_key": idempotency_key,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def verify_grant(
    grant: ApprovalGrant,
    *,
    required_scopes: Iterable[str],
    estimated_usd: float = 0.0,
    idempotency_key: str | None = None,
    now: float | None = None,
    secret: str | None = None,
) -> None:
    """Validate that a human ApprovalGrant authorizes the operation; raise HumanApprovalRequired if not."""
    if not isinstance(grant, ApprovalGrant):
        raise HumanApprovalRequired("A valid human ApprovalGrant from Navasini or Karan is required.")
    normalize_approver(grant.approver)
    req = tuple(sorted(set(required_scopes)))
    if not grant.is_active(now=now):
        raise HumanApprovalRequired(
            f"Approval grant {grant.grant_id} (by {grant.approver}) is expired or revoked.",
            scopes=req,
            estimated_usd=estimated_usd,
        )
    if not grant.covers_scopes(req):
        raise HumanApprovalRequired(
            f"Approval grant {grant.grant_id} covers {list(grant.scopes)}, not required {list(req)}.",
            scopes=req,
            estimated_usd=estimated_usd,
        )
    if grant.idempotency_key and grant.idempotency_key != idempotency_key:
        raise HumanApprovalRequired(
            f"Approval grant {grant.grant_id} is scoped to a different batch key.",
            scopes=req,
            estimated_usd=estimated_usd,
        )
    if estimated_usd > 0.0 and grant.remaining_usd() + 1e-6 < estimated_usd:
        raise HumanApprovalRequired(
            f"Approval grant {grant.grant_id} has ${grant.remaining_usd():,.2f} remaining, "
            f"below estimated ${estimated_usd:,.2f}.",
            scopes=req,
            estimated_usd=estimated_usd,
        )
    sec = approval_secret() if secret is None else secret
    if sec:
        expected = _sign_payload(
            grant_id=grant.grant_id,
            approver=grant.approver,
            scopes=grant.scopes,
            max_usd=grant.max_usd,
            created_at=grant.created_at,
            expires_at=grant.expires_at,
            request_id=grant.request_id,
            idempotency_key=grant.idempotency_key,
            secret=sec,
        )
        if not grant.signature or not hmac.compare_digest(grant.signature, expected):
            raise HumanApprovalRequired(
                f"Approval grant {grant.grant_id} failed HMAC signature verification (possible tampering).",
                scopes=req,
                estimated_usd=estimated_usd,
            )


# --------------------------------------------------------------------------- action classification
def classify_action(action: dict[str, Any]) -> tuple[set[str], float]:
    """Return (required_scopes, floor_estimated_usd) for a single action dict."""
    kind = str(action.get("kind") or "")
    scopes: set[str] = set()
    est_usd = 0.0

    if kind in LAUNCH_ACTION_KINDS:
        scopes.add("launch")
    if kind in SPEND_ACTION_KINDS:
        scopes.add("spend")
    if kind in OUTBOUND_TRANSFER_KINDS and action.get("to_company_id"):
        scopes.add("spend")

    # Conservative lower-bound USD estimate directly visible from action fields.
    if kind == "build_earth_pad":
        est_usd += 650_000.0 + (250_000.0 if action.get("with_ground_dish") else 0.0)
    elif kind == "post_market_order" and action.get("side") == "buy":
        est_usd += float(action.get("limit_price") or 0.0) * float(action.get("quantity") or 0.0)
    elif kind == "propose_p2p_contract":
        est_usd += float(action.get("payment") or 0.0)
    elif kind == "propose_consortium":
        est_usd += float(action.get("sponsor_bounty") or 0.0)
    elif kind == "submit_rfp_bid":
        # 10% performance bond escrowed on bid submission
        est_usd += 0.10 * float(action.get("ask_payout") or 0.0)
    elif kind == "draw_credit":
        # 2% origination fee on credit draw
        est_usd += 0.02 * float(action.get("amount") or 0.0)
    elif kind == "repay_credit":
        est_usd += float(action.get("amount") or 0.0)
    elif kind == "subscribe_power_grid":
        est_usd += float(action.get("max_kw") or 0.0) * float(action.get("max_price_per_kwh") or 0.0) * 8.64

    return scopes, est_usd


def classify_batch(actions: Iterable[dict[str, Any]], *, extra_estimated_usd: float = 0.0) -> tuple[tuple[str, ...], float]:
    """Return (sorted_required_scopes, estimated_usd) for an action batch."""
    scopes: set[str] = set()
    est_usd = 0.0
    for a in actions:
        sc, usd = classify_action(a)
        scopes |= sc
        est_usd += usd
    return tuple(sorted(scopes)), max(est_usd, float(extra_estimated_usd or 0.0))


def _ensure_tables(db: GroundDB) -> None:
    db.conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS approval_requests (
          id              TEXT PRIMARY KEY,
          idempotency_key TEXT UNIQUE,
          scopes          TEXT NOT NULL,
          intent          TEXT,
          summary         TEXT,
          actions         TEXT,
          estimated_usd   REAL NOT NULL DEFAULT 0.0,
          status          TEXT NOT NULL,
          created_at      REAL NOT NULL,
          resolved_at     REAL,
          resolved_by     TEXT,
          grant_id        TEXT
        );
        CREATE TABLE IF NOT EXISTS approval_grants (
          id              TEXT PRIMARY KEY,
          approver        TEXT NOT NULL,
          scopes          TEXT NOT NULL,
          max_usd         REAL NOT NULL,
          spent_usd       REAL NOT NULL DEFAULT 0.0,
          request_id      TEXT,
          idempotency_key TEXT,
          reason          TEXT,
          signature       TEXT,
          created_at      REAL NOT NULL,
          expires_at      REAL NOT NULL,
          revoked_at      REAL
        );
        """
    )


def _row_to_grant(row: Any) -> ApprovalGrant:
    return ApprovalGrant(
        grant_id=row["id"],
        approver=row["approver"],
        scopes=tuple(json.loads(row["scopes"])),
        max_usd=float(row["max_usd"]),
        spent_usd=float(row["spent_usd"]),
        created_at=float(row["created_at"]),
        expires_at=float(row["expires_at"]),
        request_id=row["request_id"],
        idempotency_key=row["idempotency_key"],
        reason=row["reason"] or "",
        signature=row["signature"],
        revoked_at=float(row["revoked_at"]) if row["revoked_at"] is not None else None,
    )


# --------------------------------------------------------------------------- DB-backed Gatekeeper
class ApprovalGate:
    """Persistent human approval gate backed by GroundDB."""

    def __init__(self, db: GroundDB, *, secret: str | None = None):
        self.db = db
        self._secret_override = secret
        _ensure_tables(db)

    def _secret(self) -> str | None:
        return approval_secret() if self._secret_override is None else self._secret_override

    def issue_grant(
        self,
        *,
        approver: str,
        scopes: Iterable[str],
        max_usd: float = 0.0,
        ttl_seconds: float = 1800.0,
        request_id: str | None = None,
        idempotency_key: str | None = None,
        reason: str = "",
        require_human_tty: bool = False,
    ) -> ApprovalGrant:
        """Issue and persist a time-bounded, budget-capped approval grant from Navasini or Karan."""
        who = normalize_approver(approver)
        if require_human_tty:
            if is_agent_context() or not sys.stdin.isatty():
                raise PermissionError(
                    "Interactive human TTY required to issue approvals. Agents cannot self-approve."
                )
        scope_list = tuple(sorted({s.strip().lower() for s in scopes if s.strip()}))
        if not scope_list or not set(scope_list).issubset(VALID_SCOPES):
            raise ValueError(f"invalid scopes {scope_list!r}; allowed: {sorted(VALID_SCOPES)}")
        if max_usd < 0 or ttl_seconds <= 0:
            raise ValueError("max_usd must be >= 0 and ttl_seconds > 0")

        now = round(time.time(), 3)
        exp = round(now + float(ttl_seconds), 3)
        gid = f"apr-{secrets.token_hex(6)}"

        # If approving a specific request_id, bind its idempotency_key and ensure scopes/usd cover it.
        if request_id:
            req = self.get_request(request_id)
            if req is None:
                raise KeyError(f"approval request {request_id!r} not found")
            if idempotency_key is None:
                idempotency_key = req["idempotency_key"]
            req_scopes = set(json.loads(req["scopes"]))
            if "all" not in scope_list:
                scope_list = tuple(sorted(set(scope_list) | req_scopes))
            max_usd = max(float(max_usd), float(req["estimated_usd"] or 0.0))

        sec = self._secret()
        sig = (
            _sign_payload(
                grant_id=gid,
                approver=who,
                scopes=scope_list,
                max_usd=float(max_usd),
                created_at=now,
                expires_at=exp,
                request_id=request_id,
                idempotency_key=idempotency_key,
                secret=sec,
            )
            if sec
            else None
        )
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO approval_grants(id,approver,scopes,max_usd,spent_usd,request_id,"
                " idempotency_key,reason,signature,created_at,expires_at,revoked_at)"
                " VALUES(?,?,?,?,0.0,?,?,?,?,?,?,NULL)",
                (gid, who, json.dumps(list(scope_list)), float(max_usd), request_id,
                 idempotency_key, reason, sig, now, exp),
            )
            if request_id:
                c.execute(
                    "UPDATE approval_requests SET status='approved', resolved_at=?, resolved_by=?, grant_id=?"
                    " WHERE id=?",
                    (now, who, gid, request_id),
                )
        return ApprovalGrant(
            grant_id=gid,
            approver=who,
            scopes=scope_list,
            max_usd=float(max_usd),
            spent_usd=0.0,
            created_at=now,
            expires_at=exp,
            request_id=request_id,
            idempotency_key=idempotency_key,
            reason=reason,
            signature=sig,
            revoked_at=None,
        )

    def revoke_grant(self, grant_id: str) -> bool:
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE approval_grants SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (time.time(), grant_id),
            )
            return cur.rowcount > 0

    def record_request(
        self,
        *,
        scopes: Iterable[str],
        intent: str,
        summary: str,
        estimated_usd: float = 0.0,
        actions: list[dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Record (or reuse) a pending human approval request in SQLite and return its request_id."""
        if idempotency_key:
            existing = self.db.conn.execute(
                "SELECT id FROM approval_requests WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return str(existing["id"])
        req_id = f"req-{secrets.token_hex(4)}"
        sc = json.dumps(sorted(set(scopes)))
        act_json = json.dumps(actions, separators=(",", ":")) if actions is not None else None
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO approval_requests(id,idempotency_key,scopes,intent,summary,actions,"
                " estimated_usd,status,created_at) VALUES(?,?,?,?,?,?,?,'pending',?)",
                (req_id, idempotency_key, sc, intent, summary, act_json, float(estimated_usd), time.time()),
            )
        return req_id

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        row = self.db.conn.execute("SELECT * FROM approval_requests WHERE id=?", (request_id,)).fetchone()
        return dict(row) if row else None

    def list_requests(self, status: str | None = "pending") -> list[dict[str, Any]]:
        if status:
            rows = self.db.conn.execute(
                "SELECT * FROM approval_requests WHERE status=? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = self.db.conn.execute("SELECT * FROM approval_requests ORDER BY created_at DESC LIMIT 100").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["scopes"] = json.loads(d["scopes"])
            out.append(d)
        return out

    def list_grants(self, *, active_only: bool = True) -> list[ApprovalGrant]:
        if active_only:
            rows = self.db.conn.execute(
                "SELECT * FROM approval_grants WHERE revoked_at IS NULL AND expires_at >= ?"
                " ORDER BY created_at DESC",
                (time.time(),),
            ).fetchall()
        else:
            rows = self.db.conn.execute("SELECT * FROM approval_grants ORDER BY created_at DESC LIMIT 100").fetchall()
        return [_row_to_grant(r) for r in rows]

    def find_valid_grant(
        self,
        required_scopes: Iterable[str],
        *,
        estimated_usd: float = 0.0,
        idempotency_key: str | None = None,
    ) -> ApprovalGrant | None:
        """Return the most specific valid grant covering the operation, or None."""
        req = tuple(sorted(set(required_scopes)))
        if not req:
            return None
        grants = self.list_grants(active_only=True)
        # Prefer request/key-bound grants before blanket grants
        grants.sort(key=lambda g: (0 if (idempotency_key and g.idempotency_key == idempotency_key) else 1, g.expires_at))
        sec = self._secret()
        for g in grants:
            try:
                verify_grant(
                    g,
                    required_scopes=req,
                    estimated_usd=estimated_usd,
                    idempotency_key=idempotency_key,
                    secret=sec,
                )
                return g
            except PermissionError:
                continue
        return None

    def consume(self, grant: ApprovalGrant, spent_usd: float) -> None:
        if spent_usd <= 0.0:
            return
        with self.db.tx() as c:
            c.execute(
                "UPDATE approval_grants SET spent_usd = spent_usd + ? WHERE id=?",
                (float(spent_usd), grant.grant_id),
            )

    def authorize_or_request(
        self,
        *,
        scopes: Iterable[str],
        intent: str,
        summary: str,
        estimated_usd: float = 0.0,
        actions: list[dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
        explicit_grant: ApprovalGrant | None = None,
    ) -> ApprovalGrant | None:
        """Return a verified ApprovalGrant, or record a pending request and return None."""
        req = tuple(sorted(set(scopes)))
        if not req:
            return None
        if explicit_grant is not None:
            verify_grant(
                explicit_grant,
                required_scopes=req,
                estimated_usd=estimated_usd,
                idempotency_key=idempotency_key,
                secret=self._secret(),
            )
            return explicit_grant
        found = self.find_valid_grant(req, estimated_usd=estimated_usd, idempotency_key=idempotency_key)
        if found is not None:
            return found
        self.record_request(
            scopes=req,
            intent=intent,
            summary=summary,
            estimated_usd=estimated_usd,
            actions=actions,
            idempotency_key=idempotency_key,
        )
        return None


def prompt_human_approval(
    gate: ApprovalGate,
    *,
    approver: str,
    scopes: Iterable[str],
    max_usd: float,
    ttl_seconds: float,
    reason: str = "",
    request_id: str | None = None,
    input_fn=None,
    stream=None,
) -> ApprovalGrant:
    """Interactive TTY-only confirmation prompt for Navasini or Karan. Agents cannot run this."""
    if is_agent_context() or not sys.stdin.isatty():
        raise PermissionError(
            "Human approval requires an interactive terminal (TTY) and cannot be run by an autonomous agent."
        )
    who = normalize_approver(approver)
    out = stream or sys.stderr
    reader = input if input_fn is None else input_fn
    code = secrets.token_hex(2).upper()
    scope_str = ", ".join(sorted(set(scopes)))
    out.write(
        f"\n=== HUMAN APPROVAL REQUIRED (Navasini / Karan) ===\n"
        f"  Approver : {who.title()}\n"
        f"  Scopes   : {scope_str}\n"
        f"  Budget   : ${max_usd:,.2f}\n"
        f"  TTL      : {int(ttl_seconds // 60)} min\n"
        f"  Request  : {request_id or '(general grant)'}\n"
        f"  Reason   : {reason or '(none)'}\n"
        f"Type exactly 'APPROVE {code}' to authorize: "
    )
    out.flush()
    typed = reader().strip()
    if typed != f"APPROVE {code}":
        raise PermissionError("Approval cancelled: confirmation code did not match.")
    return gate.issue_grant(
        approver=who,
        scopes=scopes,
        max_usd=max_usd,
        ttl_seconds=ttl_seconds,
        request_id=request_id,
        reason=reason,
        require_human_tty=True,
    )
