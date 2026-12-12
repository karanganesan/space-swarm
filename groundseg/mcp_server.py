"""Standalone zero-dependency stdio JSON-RPC 2.0 MCP server for the Ground Segment.

Strictly backed by local SQLite + static catalog + local astrodynamics/FSW/strategy modules.
Never makes network calls and never polls `/v1/company/state` ($0 DSN cost).
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, TextIO
from urllib.parse import quote

from .approval import authorized_approvers
from .astro.azimuth import EARTH_SHELLS, solve_azimuth
from .astro.transfer import TransferPlanner
from .config import ROOT, load_config
from .db import GroundDB
from .fsw import registry as fsw_registry
from .strategy.dashboard import build_dashboard, fleet_health_matrix, format_dashboard_text, top_geoscan_sites
from .strategy.markets import analyze_macro_curves, orderbook_summary
from .strategy.revenue import nev_report
from .strategy.rfps import evaluate_rfp, list_open_rfps

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "groundseg-mcp", "version": "1.0.0"}

FORBIDDEN_SQL_TOKENS = frozenset({
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "DROP",
    "ALTER",
    "CREATE",
    "ATTACH",
    "DETACH",
    "PRAGMA",
    "VACUUM",
    "REINDEX",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "RELEASE",
    "TRIGGER",
    "ANALYZE",
})

ALLOWED_AUTHORIZER_ACTIONS = frozenset(
    code
    for name in ("SQLITE_SELECT", "SQLITE_READ", "SQLITE_FUNCTION", "SQLITE_RECURSIVE")
    if (code := getattr(sqlite3, name, None)) is not None
)


def _strip_sql_comments_and_strings(sql: str) -> str:
    """Replace SQL comments and single-quoted string literals with spaces for keyword inspection."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
        elif ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def validate_readonly_sql(sql: str) -> str:
    """Validate that `sql` is a single read-only SELECT (or WITH ... SELECT) statement."""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("sql must be a non-empty string")
    cleaned = _strip_sql_comments_and_strings(sql).strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise ValueError("sql contains no executable statement")
    if ";" in cleaned:
        raise ValueError("multiple SQL statements are not allowed")

    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", cleaned)
    if not tokens:
        raise ValueError("unable to parse SQL statement")
    first = tokens[0].upper()
    if first not in ("SELECT", "WITH"):
        raise ValueError(f"only SELECT queries are permitted (got {first!r})")
    for tok in tokens:
        up = tok.upper()
        if up in FORBIDDEN_SQL_TOKENS:
            raise ValueError(f"forbidden SQL keyword {up!r} in read-only query")

    stripped = sql.strip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].strip()
    return stripped


def _readonly_authorizer(action_code: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
    if action_code in ALLOWED_AUTHORIZER_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def run_readonly_sql(db: GroundDB, sql: str, limit: int = 200) -> dict[str, Any]:
    """Execute a strictly read-only SELECT query using mode=ro + SQLite authorizer."""
    stmt = validate_readonly_sql(sql)
    max_rows = max(1, min(1000, int(limit)))

    db_path_str = str(db.path)
    if db_path_str == ":memory:":
        conn = db.conn
        close_after = False
    else:
        uri = f"file:{quote(str(Path(db.path).resolve()), safe='/')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        close_after = True

    conn.set_authorizer(_readonly_authorizer)
    try:
        cur = conn.execute(stmt)
        columns = [d[0] for d in (cur.description or [])]
        fetched = cur.fetchmany(max_rows + 1)
        truncated = len(fetched) > max_rows
        rows = [dict(zip(columns, tuple(r))) for r in fetched[:max_rows]]
        return {
            "columns": columns,
            "row_count": len(rows),
            "truncated": truncated,
            "rows": rows,
        }
    finally:
        conn.set_authorizer(None)
        if close_after:
            conn.close()


def load_local_catalog(docs_dir: Path | None = None) -> dict[str, Any]:
    path = (docs_dir or (ROOT / "spacerace-docs")) / "catalog.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text())


class McpServer:
    """Zero-dependency JSON-RPC 2.0 MCP server backed purely by local SQLite and catalog."""

    def __init__(self, db: GroundDB, catalog: dict[str, Any] | None = None):
        self.db = db
        self.catalog = catalog if catalog is not None else load_local_catalog()
        self._transfer_planner: TransferPlanner | None = None
        self._tools: dict[str, tuple[dict[str, Any], Callable[[dict[str, Any]], Any]]] = {}
        self._register_tools()

    def _planner(self) -> TransferPlanner:
        if self._transfer_planner is None:
            if not self.catalog or not self.catalog.get("nodes"):
                raise ValueError("catalog with orbital nodes is required for plan_transfer")
            self._transfer_planner = TransferPlanner(self.catalog)
        return self._transfer_planner

    def _register_tools(self) -> None:
        self._add_tool(
            name="dashboard",
            description="Return a comprehensive $0-DSN local operational dashboard from SQLite.",
            schema={
                "type": "object",
                "properties": {
                    "format": {
                        "type": "string",
                        "enum": ["json", "text"],
                        "default": "json",
                        "description": "Output format ('json' structured dict or 'text' terminal summary).",
                    }
                },
                "additionalProperties": False,
            },
            handler=self._tool_dashboard,
        )
        self._add_tool(
            name="fleet_health",
            description="Return fleet health, link-tier, thermal status, and fault matrix from local SQLite.",
            schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=self._tool_fleet_health,
        )
        self._add_tool(
            name="plan_azimuth",
            description="Solve optimal Earth launch azimuth inside a spaceport corridor for a target orbital shell.",
            schema={
                "type": "object",
                "properties": {
                    "target_node": {"type": "string", "description": "Target Earth orbital node (e.g. 'leo_return')."},
                    "spaceport_id": {
                        "type": "string",
                        "description": "Earth spaceport ID (defaults to company home_spaceport_id).",
                    },
                },
                "required": ["target_node"],
                "additionalProperties": False,
            },
            handler=self._tool_plan_azimuth,
        )
        self._add_tool(
            name="plan_transfer",
            description="Solve 3D patched-conic Lambert transfer (tof_hours and delta-v) between two catalog nodes.",
            schema={
                "type": "object",
                "properties": {
                    "from_node": {"type": "string"},
                    "to_node": {"type": "string"},
                    "now_tick": {"type": "integer", "minimum": 0},
                    "window_ticks": {"type": "integer", "minimum": 0, "default": 0},
                    "depart_step": {"type": "integer", "minimum": 1, "default": 1},
                },
                "required": ["from_node", "to_node"],
                "additionalProperties": False,
            },
            handler=self._tool_plan_transfer,
        )
        self._add_tool(
            name="market_summary",
            description="Summarize latest local macro export demand curves and P2P orderbook snapshots.",
            schema={
                "type": "object",
                "properties": {
                    "node_id": {"type": "string"},
                    "commodity": {"type": "string"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_market_summary,
        )
        self._add_tool(
            name="open_rfps",
            description="List open sealed-bid RFPs from local SQLite, optionally evaluating profitability against a cost estimate.",
            schema={
                "type": "object",
                "properties": {
                    "current_tick": {"type": "integer", "minimum": 0},
                    "estimated_cost_usd": {"type": "number", "minimum": 0},
                    "available_cash": {"type": "number", "minimum": 0},
                    "target_margin": {"type": "number", "minimum": 0, "default": 0.25},
                },
                "additionalProperties": False,
            },
            handler=self._tool_open_rfps,
        )
        self._add_tool(
            name="nev_report",
            description="Report cash, credit debt, beamed power/compute revenue streams, and leaderboard NEV trend.",
            schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=self._tool_nev_report,
        )
        self._add_tool(
            name="top_geoscan_sites",
            description="Rank persisted geoscan_cells by resource grade, sunlight, slope, and boulder hazard.",
            schema={
                "type": "object",
                "properties": {
                    "body_id": {"type": "string"},
                    "commodity": {"type": "string"},
                    "max_slope_deg": {"type": "number", "minimum": 0, "maximum": 90},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                },
                "additionalProperties": False,
            },
            handler=self._tool_top_geoscan_sites,
        )
        self._add_tool(
            name="fsw_status",
            description="Inspect local flight/site software manifest, VM lint checks, and DB upload records.",
            schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=self._tool_fsw_status,
        )
        self._add_tool(
            name="recent_events",
            description="Query recent stream events, action receipts, and DMs persisted in local SQLite.",
            schema={
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "severity": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                },
                "additionalProperties": False,
            },
            handler=self._tool_recent_events,
        )
        self._add_tool(
            name="sql_readonly",
            description="Execute a strictly read-only SELECT query against the local Ground Segment SQLite database.",
            schema={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "Single SELECT (or WITH ... SELECT) query."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
                },
                "required": ["sql"],
                "additionalProperties": False,
            },
            handler=self._tool_sql_readonly,
        )
        self._add_tool(
            name="winning_playbook",
            description=(
                "Read-only $0-DSN winning NEV playbook & 4-curve elastic market allocator: "
                "scores orbital compute, beamed energy, zero-G manufacturing, rare metals, "
                "tollbooths, and RFPs from local SQLite."
            ),
            schema={
                "type": "object",
                "properties": {
                    "available_cash": {"type": "number", "minimum": 0},
                    "credit_headroom": {"type": "number", "minimum": 0},
                    "earth_orbit_achieved": {"type": "boolean"},
                    "recovered_boosters": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            handler=self._tool_winning_playbook,
        )
        self._add_tool(
            name="pending_approvals",
            description=(
                "Read-only view of pending Navasini/Karan human approval requests and active grants. "
                "Agents can inspect pending requests here but can NEVER issue or mutate approvals."
            ),
            schema={
                "type": "object",
                "properties": {
                    "include_history": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include resolved approval requests and expired/revoked grants.",
                    }
                },
                "additionalProperties": False,
            },
            handler=self._tool_pending_approvals,
        )

    def _add_tool(
        self,
        *,
        name: str,
        description: str,
        schema: dict[str, Any],
        handler: Callable[[dict[str, Any]], Any],
    ) -> None:
        spec = {"name": name, "description": description, "inputSchema": schema}
        self._tools[name] = (spec, handler)

    # ------------------------------------------------------------------ tool implementations
    def _tool_dashboard(self, args: dict[str, Any]) -> Any:
        report = build_dashboard(self.db, self.catalog)
        if args.get("format") == "text":
            return {"text": format_dashboard_text(report)}
        return report

    def _tool_fleet_health(self, args: dict[str, Any]) -> Any:
        return fleet_health_matrix(self.db)

    def _tool_plan_azimuth(self, args: dict[str, Any]) -> Any:
        target = str(args["target_node"])
        ports = {p["id"]: p for p in (self.catalog.get("earth_spaceports") or [])}
        nodes = {n["id"]: n for n in (self.catalog.get("nodes") or [])}

        sp_id = args.get("spaceport_id") or self.db.get_meta("home_spaceport_id")
        if not sp_id:
            snap = self.db.latest_state_snapshot() or {}
            sp_id = snap.get("home_spaceport_id") or "earth_kourou"
        if sp_id not in ports:
            raise ValueError(f"unknown spaceport_id {sp_id!r}")
        port = ports[sp_id]

        if target in nodes and nodes[target].get("orbital_elements"):
            el = nodes[target]["orbital_elements"]
            inc_deg = float(el["inc_deg"])
            sma_km = float(el["a"])
        elif target in EARTH_SHELLS:
            inc_deg, sma_km = EARTH_SHELLS[target]
        else:
            raise ValueError(f"unknown target_node {target!r}")

        sol = solve_azimuth(
            float(port["lat_deg"]),
            inc_deg,
            float(port["min_azimuth_deg"]),
            float(port["max_azimuth_deg"]),
            sma_km,
        )
        return {"spaceport_id": sp_id, "target_node": target, **sol.as_dict()}

    def _tool_plan_transfer(self, args: dict[str, Any]) -> Any:
        from_node = str(args["from_node"])
        to_node = str(args["to_node"])
        now_tick = args.get("now_tick")
        if now_tick is None:
            pulse = self.db.latest_pulse() or {}
            now_tick = int(pulse.get("tick") or 0)
        window_ticks = int(args.get("window_ticks") or 0)
        depart_step = int(args.get("depart_step") or (max(1, window_ticks // 40) if window_ticks > 40 else 1))
        sol = self._planner().plan(
            from_node,
            to_node,
            int(now_tick),
            window_ticks=window_ticks,
            depart_step=depart_step,
        )
        if sol is None:
            return {"feasible": False, "from_node": from_node, "to_node": to_node}
        return {"feasible": True, **sol.as_dict()}

    def _tool_market_summary(self, args: dict[str, Any]) -> Any:
        return {
            "macro": analyze_macro_curves(self.db),
            "orderbook": orderbook_summary(
                self.db,
                node_id=args.get("node_id"),
                commodity=args.get("commodity"),
            ),
        }

    def _tool_open_rfps(self, args: dict[str, Any]) -> Any:
        cur_tick = args.get("current_tick")
        rfps = list_open_rfps(self.db, current_tick=int(cur_tick) if cur_tick is not None else None)
        est_cost = args.get("estimated_cost_usd")
        if est_cost is not None:
            pulse = self.db.latest_pulse() or {}
            tick_val = int(cur_tick) if cur_tick is not None else int(pulse.get("tick") or 0)
            cash = args.get("available_cash")
            if cash is None:
                cash = float(pulse.get("cash") or 0.0)
            margin = float(args.get("target_margin", 0.25))
            evaluations = [
                evaluate_rfp(r, float(est_cost), tick_val, float(cash), target_margin=margin).as_dict()
                for r in rfps
            ]
            return {"count": len(rfps), "rfps": rfps, "evaluations": evaluations}
        return {"count": len(rfps), "rfps": rfps}

    def _tool_nev_report(self, args: dict[str, Any]) -> Any:
        return nev_report(self.db)

    def _tool_top_geoscan_sites(self, args: dict[str, Any]) -> Any:
        sites = top_geoscan_sites(
            self.db,
            body_id=args.get("body_id"),
            commodity=args.get("commodity"),
            max_slope_deg=args.get("max_slope_deg"),
            limit=int(args.get("limit", 10)),
        )
        return {"count": len(sites), "sites": sites}

    def _tool_fsw_status(self, args: dict[str, Any]) -> Any:
        progs = fsw_registry.load_manifest()
        db_rows = {
            r["sha256"]: dict(r)
            for r in self.db.conn.execute(
                "SELECT sha256, name, kind, phase, lint_ok, uploaded_program_id, uploaded_tick FROM fsw_programs"
            ).fetchall()
        }
        items = []
        for p in progs:
            rep = p.lint()
            rec = db_rows.get(p.sha256) or {}
            items.append(
                {
                    "name": p.name,
                    "version_name": p.version_name,
                    "kind": p.kind,
                    "phase": p.phase,
                    "entry": p.entry,
                    "qualified": p.qualified,
                    "sha256": p.sha256,
                    "lint_ok": rep.ok,
                    "size_bytes": rep.size_bytes,
                    "lint_errors": rep.errors,
                    "lint_warnings": rep.warnings,
                    "uploaded_program_id": rec.get("uploaded_program_id"),
                    "uploaded_tick": rec.get("uploaded_tick"),
                }
            )
        return {"count": len(items), "programs": items}

    def _tool_recent_events(self, args: dict[str, Any]) -> Any:
        limit = max(1, min(200, int(args.get("limit", 20))))
        clauses: list[str] = []
        params: list[Any] = []
        if args.get("category"):
            clauses.append("category = ?")
            params.append(str(args["category"]))
        if args.get("severity"):
            clauses.append("severity = ?")
            params.append(str(args["severity"]))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        evts = [
            dict(r)
            for r in self.db.conn.execute(
                f"SELECT tick, severity, category, message FROM events {where} ORDER BY tick DESC, seq DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        ]
        receipts = [
            {
                "tick": int(r["tick"]),
                "ok": bool(r["ok"]) if r["ok"] is not None else None,
                "summary": r["summary"],
                "created_id": r["created_id"],
                "command_id": r["command_id"],
                "target_node": r["target_node"],
            }
            for r in self.db.conn.execute(
                "SELECT tick, ok, summary, created_id, command_id, target_node "
                "FROM action_receipts ORDER BY tick DESC, seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        ]
        dms = [
            dict(r)
            for r in self.db.conn.execute(
                "SELECT id, tick, sender_id, recipient_id, topic, body FROM dms ORDER BY tick DESC LIMIT ?",
                (limit,),
            ).fetchall()
        ]
        return {"events": evts, "action_receipts": receipts, "dms": dms}

    def _tool_sql_readonly(self, args: dict[str, Any]) -> Any:
        return run_readonly_sql(self.db, str(args["sql"]), limit=int(args.get("limit", 200)))

    def _tool_winning_playbook(self, args: dict[str, Any]) -> Any:
        from .strategy.playbook import recommend_next_plays
        return recommend_next_plays(
            self.db,
            self.catalog,
            available_cash=args.get("available_cash"),
            credit_headroom=args.get("credit_headroom"),
            earth_orbit_achieved=args.get("earth_orbit_achieved"),
            recovered_boosters=args.get("recovered_boosters"),
        )

    def _tool_pending_approvals(self, args: dict[str, Any]) -> Any:
        include_history = bool(args.get("include_history", False))
        tables = {
            r[0]
            for r in self.db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('approval_requests','approval_grants')"
            ).fetchall()
        }
        requests_out: list[dict[str, Any]] = []
        if "approval_requests" in tables:
            if include_history:
                rows = self.db.conn.execute(
                    "SELECT id, idempotency_key, scopes, intent, summary, estimated_usd, status,"
                    " created_at, resolved_at, resolved_by, grant_id"
                    " FROM approval_requests ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
            else:
                rows = self.db.conn.execute(
                    "SELECT id, idempotency_key, scopes, intent, summary, estimated_usd, status,"
                    " created_at, resolved_at, resolved_by, grant_id"
                    " FROM approval_requests WHERE status='pending' ORDER BY created_at DESC"
                ).fetchall()
            for r in rows:
                d = dict(r)
                d["scopes"] = json.loads(d["scopes"]) if d.get("scopes") else []
                d["approve_command"] = f"gs approve {d['id']} --by navasini|karan"
                requests_out.append(d)

        grants_out: list[dict[str, Any]] = []
        if "approval_grants" in tables:
            now = time.time()
            if include_history:
                rows = self.db.conn.execute(
                    "SELECT id, approver, scopes, max_usd, spent_usd, request_id, idempotency_key,"
                    " reason, signature, created_at, expires_at, revoked_at"
                    " FROM approval_grants ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
            else:
                rows = self.db.conn.execute(
                    "SELECT id, approver, scopes, max_usd, spent_usd, request_id, idempotency_key,"
                    " reason, signature, created_at, expires_at, revoked_at"
                    " FROM approval_grants WHERE revoked_at IS NULL AND expires_at >= ?"
                    " ORDER BY created_at DESC",
                    (now,),
                ).fetchall()
            for r in rows:
                max_usd = float(r["max_usd"])
                spent_usd = float(r["spent_usd"])
                active = r["revoked_at"] is None and now <= float(r["expires_at"])
                grants_out.append({
                    "grant_id": r["id"],
                    "approver": r["approver"],
                    "scopes": json.loads(r["scopes"]) if r["scopes"] else [],
                    "max_usd": max_usd,
                    "spent_usd": spent_usd,
                    "remaining_usd": max(0.0, max_usd - spent_usd),
                    "request_id": r["request_id"],
                    "idempotency_key": r["idempotency_key"],
                    "reason": r["reason"] or "",
                    "signed": bool(r["signature"]),
                    "created_at": float(r["created_at"]),
                    "expires_at": float(r["expires_at"]),
                    "revoked_at": float(r["revoked_at"]) if r["revoked_at"] is not None else None,
                    "active": active,
                })

        return {
            "authorized_approvers": sorted(n for n in authorized_approvers() if n != "karen"),
            "can_agent_approve": False,
            "pending_count": sum(1 for r in requests_out if r.get("status") == "pending"),
            "pending_requests": requests_out,
            "active_grant_count": sum(1 for g in grants_out if g.get("active")),
            "active_grants": grants_out,
            "how_to_approve": "Navasini or Karan must run 'gs approve <request_id> --by navasini|karan' in an interactive terminal.",
        }

    # ------------------------------------------------------------------ JSON-RPC 2.0 dispatcher
    def _ok(self, req_id: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(self, req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request object. Returns None for notifications."""
        if not isinstance(req, dict):
            return self._err(None, -32600, "Invalid Request: expected JSON object")

        method = req.get("method")
        req_id = req.get("id")
        is_notification = "id" not in req

        if not isinstance(method, str):
            return None if is_notification else self._err(req_id, -32600, "Invalid Request: missing method")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if method == "initialize":
            params = req.get("params") or {}
            client_proto = params.get("protocolVersion") if isinstance(params, dict) else None
            return self._ok(
                req_id,
                {
                    "protocolVersion": client_proto or MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            )

        if method == "ping":
            return self._ok(req_id, {})

        if method == "tools/list":
            return self._ok(req_id, {"tools": [spec for spec, _ in self._tools.values()]})

        if method == "tools/call":
            params = req.get("params")
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return self._err(req_id, -32602, "Invalid params: expected {name, arguments?}")
            name = params["name"]
            args = params.get("arguments")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return self._err(req_id, -32602, "Invalid params: arguments must be an object")
            entry = self._tools.get(name)
            if entry is None:
                return self._err(req_id, -32602, f"Unknown tool: {name!r}")
            _, handler = entry
            try:
                result = handler(args)
            except Exception as exc:  # noqa: BLE001
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                        "isError": True,
                    },
                )
            text = (
                result["text"]
                if (name == "dashboard" and args.get("format") == "text" and isinstance(result, dict) and "text" in result)
                else json.dumps(result, default=str)
            )
            return self._ok(
                req_id,
                {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                },
            )

        if is_notification:
            return None
        return self._err(req_id, -32601, f"Method not found: {method!r}")

    def handle_line(self, line: str) -> str | None:
        raw = line.strip()
        if not raw:
            return None
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
            return json.dumps(self._err(None, -32700, f"Parse error: {exc}"))
        resp = self.handle_request(req)
        if resp is None:
            return None
        return json.dumps(resp, separators=(",", ":"), default=str)


def serve_stdio(
    db: GroundDB,
    catalog: dict[str, Any] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """Run the line-delimited JSON-RPC 2.0 MCP server over stdio."""
    server = McpServer(db, catalog)
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for line in in_stream:
        out = server.handle_line(line)
        if out is not None:
            out_stream.write(out + "\n")
            out_stream.flush()


def main() -> int:
    cfg = load_config()
    db = GroundDB(cfg.db_path)
    try:
        serve_stdio(db, load_local_catalog(cfg.docs_dir))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
