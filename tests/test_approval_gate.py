"""Comprehensive security & workflow tests for the Navasini/Karan Human Approval Gatekeeper."""
from __future__ import annotations

import io
import json
import re
import shutil
import time
from pathlib import Path

import pytest

from groundseg import actions as A
from groundseg import cli
from groundseg.approval import (
    ApprovalGate,
    HumanApprovalRequired,
    classify_batch,
    normalize_approver,
    prompt_human_approval,
    verify_grant,
)
from groundseg.client import Response, SpaceRaceClient
from groundseg.config import Config
from groundseg.daemon.control import (
    Dispatcher,
    FirstOrbitConfig,
    FirstOrbitMission,
    load_catalog,
)
from groundseg.daemon.missions import BaseMission
from groundseg.daemon.world import build_world
from groundseg.db import GroundDB
from groundseg.fsw import qualify, registry
from groundseg.mcp_server import McpServer


class RecordingClient:
    """Fake client that verifies approval kwargs are forwarded and records every live call."""

    def __init__(self):
        self.posts: list[tuple[str, list[dict], object, float]] = []
        self.flight_calls: list[tuple[dict, float, object]] = []
        self.autonomy_calls: list[tuple[dict, float, object]] = []
        self.resync_calls: list[tuple[bool, object]] = []

    def post_actions(self, actions, key, *, approval=None, estimated_usd=0.0):
        self.posts.append((key, actions, approval, estimated_usd))
        return {"ok": True, "queued": len(actions), "deduplicated": False}

    def test_stand_flight(self, request, *, i_accept_fee_usd=0.0, approval=None):
        self.flight_calls.append((request, i_accept_fee_usd, approval))
        return {"outcome": "success", "booster_recovered": True}

    def test_stand_autonomy(self, request, *, i_accept_fee_usd=0.0, approval=None):
        self.autonomy_calls.append((request, i_accept_fee_usd, approval))
        return {"passed": True, "outcome": "success"}

    def telemetry_snapshot(self, *, compact=True, i_accept_dsn_metering=False, approval=None, require_approval=None):
        assert i_accept_dsn_metering is True
        self.resync_calls.append((compact, approval))
        return {"tick": 77, "dsn_downlink_fee_charged": 0.0, "assemblies": {}}


class _FakeTty(io.StringIO):
    def isatty(self) -> bool:
        return True


class _FakeNonTty(io.StringIO):
    def isatty(self) -> bool:
        return False


def _clear_agent_env(monkeypatch) -> None:
    for flag in (
        "SPACERACE_AGENT_MODE",
        "CLAUDECODE",
        "CLAUDE_CODE",
        "ANTIGRAVITY_AGENT",
        "CODEX_CI",
        "CI",
        "GITHUB_ACTIONS",
    ):
        monkeypatch.delenv(flag, raising=False)


@pytest.fixture(autouse=True)
def _isolate_dotenv(monkeypatch):
    """Prevent live workspace .env values (e.g. SPACERACE_APPROVERS / SECRET) from flaking unit tests."""
    monkeypatch.setattr("groundseg.approval._load_dotenv", lambda *_a, **_kw: {})
    monkeypatch.delenv("SPACERACE_APPROVERS", raising=False)
    monkeypatch.delenv("SPACERACE_APPROVAL_SECRET", raising=False)


def _seed_world(db: GroundDB, snapshot: dict) -> None:
    db.save_state_snapshot(0, True, snapshot)
    db.set_meta("home_spaceport_id", "earth_jiuquan")
    db.record_epoch_reset(1, None, 0, 0, "test_boot")


# --------------------------------------------------------------------------- 1. Approver identity & normalization
def test_only_navasini_and_karan_are_authorized_approvers(monkeypatch, db):
    monkeypatch.delenv("SPACERACE_APPROVERS", raising=False)
    assert normalize_approver("navasini") == "navasini"
    assert normalize_approver("Navasini") == "navasini"
    assert normalize_approver("karan") == "karan"
    assert normalize_approver("Karan") == "karan"
    assert normalize_approver("karen") == "karan"

    # Explicit SPACERACE_APPROVERS=navasini,karan (as in .env) still maps voice-to-text alias "karen" -> "karan"
    monkeypatch.setenv("SPACERACE_APPROVERS", "navasini,karan")
    assert normalize_approver("karen") == "karan"
    assert normalize_approver("navasini") == "navasini"
    monkeypatch.delenv("SPACERACE_APPROVERS", raising=False)

    gate = ApprovalGate(db, secret="unit-test-secret")
    for bad in ("jalaj", "Jalaj", "agent", "claude", "codex", "bot", "gpt", "admin", "", "   "):
        with pytest.raises(PermissionError, match="Unauthorized approver"):
            normalize_approver(bad)
        with pytest.raises(PermissionError, match="Unauthorized approver"):
            gate.issue_grant(approver=bad, scopes=("launch",), max_usd=1000.0)


# --------------------------------------------------------------------------- 2. Non-TTY & agent env blocking
@pytest.mark.parametrize(
    "env_flag",
    [
        "SPACERACE_AGENT_MODE",
        "CLAUDECODE",
        "CLAUDE_CODE",
        "ANTIGRAVITY_AGENT",
        "CODEX_CI",
        "CI",
        "GITHUB_ACTIONS",
    ],
)
def test_agent_env_flags_block_self_approval_even_with_tty(monkeypatch, db, env_flag):
    _clear_agent_env(monkeypatch)
    monkeypatch.setenv(env_flag, "1")
    monkeypatch.setattr("sys.stdin", _FakeTty())
    gate = ApprovalGate(db, secret="sec-1")

    with pytest.raises(PermissionError, match="interactive terminal|TTY|Agents cannot"):
        prompt_human_approval(gate, approver="navasini", scopes=("launch",), max_usd=1000.0, ttl_seconds=600.0)
    with pytest.raises(PermissionError, match="TTY|Agents cannot"):
        gate.issue_grant(approver="karan", scopes=("spend",), max_usd=1000.0, require_human_tty=True)


def test_non_tty_blocks_approval_and_tty_challenge_code_works(monkeypatch, db):
    _clear_agent_env(monkeypatch)
    gate = ApprovalGate(db, secret="sec-tty")

    # Non-TTY must always fail closed
    monkeypatch.setattr("sys.stdin", _FakeNonTty())
    with pytest.raises(PermissionError, match="TTY"):
        prompt_human_approval(gate, approver="navasini", scopes=("launch",), max_usd=5000.0, ttl_seconds=600.0)

    # Real TTY with wrong confirmation code must fail closed
    monkeypatch.setattr("sys.stdin", _FakeTty())
    out = io.StringIO()
    with pytest.raises(PermissionError, match="confirmation code did not match"):
        prompt_human_approval(
            gate,
            approver="navasini",
            scopes=("launch",),
            max_usd=5000.0,
            ttl_seconds=600.0,
            input_fn=lambda: "APPROVE 0000",
            stream=out,
        )
    assert "Navasini / Karan" in out.getvalue()

    # Real TTY with exact challenge code succeeds for Karan (and Navasini)
    out2 = io.StringIO()

    def _echo_code():
        m = re.search(r"APPROVE ([0-9A-F]{4})", out2.getvalue())
        assert m is not None
        return f"APPROVE {m.group(1)}"

    grant = prompt_human_approval(
        gate,
        approver="karan",
        scopes=("launch", "spend"),
        max_usd=25_000.0,
        ttl_seconds=1800.0,
        reason="verified operator launch",
        input_fn=_echo_code,
        stream=out2,
    )
    assert grant.approver == "karan"
    assert grant.signature is not None
    verify_grant(grant, required_scopes=("launch",), estimated_usd=10_000.0, secret="sec-tty")


# --------------------------------------------------------------------------- 3. HMAC tampering, expiry, revocation, scope, budget
def test_tampered_hmac_sqlite_row_is_rejected(db):
    secret = "super-secret-hmac-key"
    gate = ApprovalGate(db, secret=secret)
    g = gate.issue_grant(approver="navasini", scopes=("spend",), max_usd=5_000.0, ttl_seconds=1800.0)
    assert gate.find_valid_grant(("spend",), estimated_usd=4_000.0) is not None

    # Tamper max_usd directly in SQLite to try to escalate budget
    with db.tx() as c:
        c.execute("UPDATE approval_grants SET max_usd = 9999999.0 WHERE id = ?", (g.grant_id,))
    assert gate.find_valid_grant(("spend",), estimated_usd=4_000.0) is None
    tampered = gate.list_grants(active_only=False)[0]
    with pytest.raises(HumanApprovalRequired, match="HMAC"):
        verify_grant(tampered, required_scopes=("spend",), estimated_usd=4_000.0, secret=secret)

    # Rogue unauthorized row inserted directly into SQLite must also fail closed
    now = time.time()
    with db.tx() as c:
        c.execute(
            "INSERT INTO approval_grants(id,approver,scopes,max_usd,spent_usd,signature,created_at,expires_at)"
            " VALUES('apr-rogue','claude','[\"all\"]',9999999.0,0.0,'fake',?,?)",
            (now, now + 3600),
        )
    assert gate.find_valid_grant(("launch",)) is None


def test_expired_revoked_wrong_scope_wrong_key_over_budget_rejected(db):
    gate = ApprovalGate(db, secret="sec-checks")

    # Wrong scope
    g_launch = gate.issue_grant(approver="karan", scopes=("launch",), max_usd=100_000.0, ttl_seconds=1800.0)
    with pytest.raises(HumanApprovalRequired, match="covers"):
        verify_grant(g_launch, required_scopes=("spend",), secret="sec-checks")

    # Over budget
    g_small = gate.issue_grant(approver="navasini", scopes=("spend",), max_usd=500.0, ttl_seconds=1800.0)
    with pytest.raises(HumanApprovalRequired, match="below estimated"):
        verify_grant(g_small, required_scopes=("spend",), estimated_usd=600.0, secret="sec-checks")

    # Wrong idempotency key (including None when grant is key-bound)
    g_keyed = gate.issue_grant(
        approver="karan",
        scopes=("launch",),
        max_usd=0.0,
        idempotency_key="albion:mission:key-1",
    )
    with pytest.raises(HumanApprovalRequired, match="different batch key"):
        verify_grant(g_keyed, required_scopes=("launch",), idempotency_key="albion:mission:key-2", secret="sec-checks")
    with pytest.raises(HumanApprovalRequired, match="different batch key"):
        verify_grant(g_keyed, required_scopes=("launch",), idempotency_key=None, secret="sec-checks")

    # Expired
    with pytest.raises(HumanApprovalRequired, match="expired or revoked"):
        verify_grant(g_launch, required_scopes=("launch",), now=g_launch.expires_at + 10.0, secret="sec-checks")

    # Revoked
    assert gate.revoke_grant(g_launch.grant_id) is True
    assert gate.revoke_grant(g_launch.grant_id) is False
    assert gate.find_valid_grant(("launch",)) is None


# --------------------------------------------------------------------------- 4. SpaceRaceClient hard transport gate
def test_client_blocks_unapproved_launch_spend_hitl_and_full_resync(db, tmp_path, monkeypatch):
    cfg = Config(base_url="http://127.0.0.1:9", token="sr-test", db_path=tmp_path / "c.sqlite3", docs_dir=tmp_path)
    client = SpaceRaceClient(cfg)
    assert client.require_human_approval is True

    # Ensure network is NEVER touched when unapproved
    network_calls = []

    def _fake_req(*a, **kw):
        network_calls.append((a, kw))
        return Response(200, {"ok": True}, {})

    monkeypatch.setattr(client, "_request", _fake_req)

    # Unapproved launch
    with pytest.raises(HumanApprovalRequired) as exc_l:
        client.post_actions([A.launch_earth("asm_1", "leo_return", 90.0)], idempotency_key="k-l")
    assert "launch" in exc_l.value.scopes

    # Unapproved spend (spot_trade, rfp bid, credit draw, outbound transfer)
    for act in (
        A.spot_trade("earth", "lox", 10.0),
        {"kind": "submit_rfp_bid", "rfp_id": "rfp-1", "ask_payout": 100_000.0},
        {"kind": "draw_credit", "amount": 500_000.0},
        {"kind": "transfer_cargo", "node_id": "earth", "to_company_id": "co-other", "commodity": "lox", "tonnes": 1.0},
    ):
        with pytest.raises(HumanApprovalRequired):
            client.post_actions([act], idempotency_key="k-s")

    # Unapproved HITL stands
    with pytest.raises(HumanApprovalRequired) as exc_hf:
        client.test_stand_flight({"phase": "ascent"}, i_accept_fee_usd=2000.0)
    assert exc_hf.value.scopes == ("hitl",)

    with pytest.raises(HumanApprovalRequired) as exc_ha:
        client.test_stand_autonomy({"scenario": "lunar_night"}, i_accept_fee_usd=750.0)
    assert exc_ha.value.scopes == ("hitl",)

    # Unapproved full resync
    with pytest.raises(HumanApprovalRequired) as exc_r:
        client.telemetry_snapshot(compact=False, i_accept_dsn_metering=True)
    assert exc_r.value.scopes == ("resync",)

    assert network_calls == []

    # $0 non-gated action (refuel_assembly) passes without approval
    client.post_actions([A.refuel("asm_1", lox=10.0)], idempotency_key="k-refuel")
    assert len(network_calls) == 1

    # Valid grant from Navasini / Karan unblocks all gated client calls
    gate = ApprovalGate(db)
    g_all = gate.issue_grant(approver="navasini", scopes=("all",), max_usd=500_000.0)
    client.post_actions([A.launch_earth("asm_1", "leo_return", 90.0)], idempotency_key="k-l", approval=g_all)
    client.test_stand_flight({"phase": "ascent"}, i_accept_fee_usd=2000.0, approval=g_all)
    client.test_stand_autonomy({"scenario": "lunar_night"}, i_accept_fee_usd=750.0, approval=g_all)
    client.telemetry_snapshot(compact=False, i_accept_dsn_metering=True, approval=g_all)
    assert len(network_calls) == 5


# --------------------------------------------------------------------------- 5. Dispatcher + Missions safe pause & unblock
def test_first_orbit_pauses_awaiting_approval_then_unblocks_after_navasini_approves(db, snapshot, caplog):
    _seed_world(db, snapshot)
    client = RecordingClient()
    gate = ApprovalGate(db, secret="daemon-sec")
    dx = Dispatcher(db, client, live=True, approval_gate=gate)
    m = FirstOrbitMission(FirstOrbitConfig(allow_unqualified=True), db, dx, load_catalog())

    with caplog.at_level("WARNING"):
        out1 = m.tick(build_world(db))
        out2 = m.tick(build_world(db))

    assert "awaiting_approval" in out1
    assert "awaiting_approval" in out2
    assert client.posts == []
    assert m.state["attempt"] == 0
    assert not m.state.get("halted")
    assert m.state.get("pending") is None

    # Outbox recorded awaiting_approval and pending request created once (deduped by idempotency_key)
    reqs = gate.list_requests(status="pending")
    assert len(reqs) == 1
    req = reqs[0]
    assert req["scopes"] == ["spend"]
    assert req["estimated_usd"] > 0.0
    assert f"gs approve {req['id']} --by navasini|karan" in caplog.text

    outbox_row = db.outbox_get(req["idempotency_key"])
    assert outbox_row is not None and outbox_row["status"] == "awaiting_approval"

    # Navasini approves the exact request -> next tick executes immediately and consumes budget
    grant = gate.issue_grant(approver="navasini", scopes=("spend",), request_id=req["id"], reason="approved fuel buy")
    out3 = m.tick(build_world(db))
    assert "queued" in out3
    assert len(client.posts) == 1
    posted_key, _, passed_grant, est_usd = client.posts[0]
    assert posted_key == req["idempotency_key"]
    assert passed_grant.grant_id == grant.grant_id
    assert est_usd == pytest.approx(req["estimated_usd"], rel=1e-3)

    refreshed = [g for g in gate.list_grants(active_only=False) if g.grant_id == grant.grant_id][0]
    assert refreshed.spent_usd == pytest.approx(est_usd, rel=1e-3)


def test_base_mission_pauses_cleanly_on_awaiting_approval_and_unblocks_after_karan_approves(db, snapshot):
    _seed_world(db, snapshot)
    client = RecordingClient()
    gate = ApprovalGate(db, secret="bm-sec")
    dx = Dispatcher(db, client, live=True, approval_gate=gate)

    class SpendMission(BaseMission):
        def plan(self, w):
            if self.state["step"] == "bid":
                return "act", ("bid on rfp-9", [{"kind": "submit_rfp_bid", "rfp_id": "rfp-9", "ask_payout": 200_000.0}], 20_000.0)
            return "wait", "done"

    m = SpendMission("rfp_test", ["bid", "done"], db, dx)
    for _ in range(4):
        res = m.tick(build_world(db))
        assert "awaiting_approval" in res
    assert m.state["attempt"] == 0
    assert not m.is_halted
    assert client.posts == []

    reqs = gate.list_requests(status="pending")
    assert len(reqs) == 1
    assert reqs[0]["estimated_usd"] == pytest.approx(20_000.0)

    # Budget too small fails closed
    gate.issue_grant(approver="karan", scopes=("spend",), max_usd=5_000.0)
    assert "awaiting_approval" in m.tick(build_world(db))
    assert client.posts == []

    # Karan approves full bond -> executes and consumes $20,000
    g_ok = gate.issue_grant(approver="karan", scopes=("spend",), request_id=reqs[0]["id"])
    assert "queued" in m.tick(build_world(db))
    assert len(client.posts) == 1
    assert client.posts[0][2].grant_id == g_ok.grant_id

    refreshed = [g for g in gate.list_grants(active_only=False) if g.grant_id == g_ok.grant_id][0]
    assert refreshed.spent_usd == pytest.approx(20_000.0)


# --------------------------------------------------------------------------- 6. HITL qualify_flight & qualify_autonomy
def test_qualify_flight_and_autonomy_require_navasini_or_karan_approval(db, tmp_path):
    tmp_manifest = tmp_path / "manifest.json"
    shutil.copy2(registry.MANIFEST, tmp_manifest)
    client = RecordingClient()
    gate = ApprovalGate(db, secret="hitl-sec")

    # Flight stand blocked when unapproved, records pending request
    with pytest.raises(HumanApprovalRequired) as exc_f:
        qualify.qualify_flight(
            db, client, "albion-ascent", "bp-starter",
            seeds=(1, 2), accept_fee_usd=4000.0, manifest_path=tmp_manifest, approval_gate=gate,
        )
    assert exc_f.value.request_id is not None
    assert client.flight_calls == []

    # Autonomy stand blocked when unapproved, records pending request
    with pytest.raises(HumanApprovalRequired) as exc_a:
        qualify.qualify_autonomy(
            db, client, "albion-site-guardian",
            scenarios=("lunar_night", "cme_storm"),
            accept_fee_usd=1500.0, manifest_path=tmp_manifest, approval_gate=gate,
        )
    assert exc_a.value.request_id is not None
    assert client.autonomy_calls == []

    # Approve flight request via Karan -> executes & consumes $4,000
    gf = gate.issue_grant(approver="karan", scopes=("hitl",), request_id=exc_f.value.request_id)
    rep_f = qualify.qualify_flight(
        db, client, "albion-ascent", "bp-starter",
        seeds=(1, 2), accept_fee_usd=4000.0, manifest_path=tmp_manifest, approval_gate=gate,
    )
    assert rep_f["passed"] is True and rep_f["approved_by"] == "karan"
    assert len(client.flight_calls) == 2
    assert client.flight_calls[0][2].grant_id == gf.grant_id
    refreshed_f = [g for g in gate.list_grants(active_only=False) if g.grant_id == gf.grant_id][0]
    assert refreshed_f.spent_usd == pytest.approx(4000.0)

    # Approve autonomy request via Navasini -> executes & consumes $1,500
    ga = gate.issue_grant(approver="navasini", scopes=("hitl",), request_id=exc_a.value.request_id)
    rep_a = qualify.qualify_autonomy(
        db, client, "albion-site-guardian",
        scenarios=("lunar_night", "cme_storm"),
        accept_fee_usd=1500.0, manifest_path=tmp_manifest, approval_gate=gate,
    )
    assert rep_a["passed"] is True and rep_a["approved_by"] == "navasini"
    assert len(client.autonomy_calls) == 2
    assert client.autonomy_calls[0][2].grant_id == ga.grant_id
    refreshed_a = [g for g in gate.list_grants(active_only=False) if g.grant_id == ga.grant_id][0]
    assert refreshed_a.spent_usd == pytest.approx(1500.0)


# --------------------------------------------------------------------------- 7. CLI commands & MCP read-only view
def test_cli_approvals_approve_revoke_resync_and_qualify_gating(tmp_path, monkeypatch, capsys):
    _clear_agent_env(monkeypatch)
    db_path = tmp_path / "cli_gate.sqlite3"
    monkeypatch.setenv("SPACERACE_DB", str(db_path))
    monkeypatch.setenv("SPACERACE_APPROVAL_SECRET", "cli-secret-xyz")
    client = RecordingClient()

    def _fake_deps(need_client=True):
        return None, GroundDB(db_path), client if need_client else None

    monkeypatch.setattr(cli, "_deps", _fake_deps)

    # 1. Unapproved resync fails closed with request_id
    assert cli.main(["resync", "--yes"]) == 2
    err = capsys.readouterr().err
    m_req = re.search(r"request_id=(req-[0-9a-f]+)", err)
    assert m_req is not None
    req_id = m_req.group(1)
    assert client.resync_calls == []

    # 2. gs approvals shows pending request and authorized approvers (navasini, karan)
    assert cli.main(["approvals"]) == 0
    ap_out = json.loads(capsys.readouterr().out)
    assert ap_out["authorized_approvers"] == ["karan", "navasini"]
    assert any(r["id"] == req_id for r in ap_out["pending_requests"])

    # 3. Non-TTY or agent mode cannot run gs approve; jalaj cannot approve
    monkeypatch.setattr("sys.stdin", _FakeNonTty())
    assert cli.main(["approve", req_id, "--by", "navasini"]) == 2
    capsys.readouterr()

    monkeypatch.setattr("sys.stdin", _FakeTty())
    monkeypatch.setenv("SPACERACE_AGENT_MODE", "1")
    assert cli.main(["approve", req_id, "--by", "navasini"]) == 2
    capsys.readouterr()
    monkeypatch.delenv("SPACERACE_AGENT_MODE")

    assert cli.main(["approve", req_id, "--by", "jalaj"]) == 2
    capsys.readouterr()

    # 4. Interactive TTY approval by Navasini with matching code succeeds
    def _auto_code():
        captured = capsys.readouterr().err
        m = re.search(r"APPROVE ([0-9A-F]{4})", captured)
        assert m is not None
        return f"APPROVE {m.group(1)}"

    monkeypatch.setattr("builtins.input", _auto_code)
    assert cli.main(["approve", req_id, "--by", "navasini", "--ttl-minutes", "15", "--reason", "ops resync"]) == 0
    approved = json.loads(capsys.readouterr().out)
    assert approved["approver"] == "navasini"
    assert approved["signed"] is True
    assert "signature" not in approved
    grant_id = approved["grant_id"]

    # 5. Approved resync now succeeds
    assert cli.main(["resync", "--yes"]) == 0
    assert json.loads(capsys.readouterr().out)["tick"] == 77
    assert len(client.resync_calls) == 1

    # 6. Revoke grant -> subsequent resync fails closed again
    assert cli.main(["revoke", grant_id]) == 0
    assert json.loads(capsys.readouterr().out)["revoked"] is True
    assert cli.main(["resync", "--yes"]) == 2
    capsys.readouterr()

    # 7. Unapproved gs qualify fails closed with pending request_id
    assert cli.main(["qualify", "autonomy", "albion-site-guardian", "--scenarios", "lunar_night", "--accept-fee", "750"]) == 2
    q_err = capsys.readouterr().err
    assert "APPROVAL REQUIRED" in q_err and "req-" in q_err
    assert client.autonomy_calls == []


def test_mcp_pending_approvals_is_strictly_readonly(db):
    gate = ApprovalGate(db, secret="mcp-sec")
    req_id = gate.record_request(
        scopes=("launch", "spend"),
        intent="launch lifter",
        summary="launch -> leo_return",
        estimated_usd=125_000.0,
        idempotency_key="k-mcp-1",
    )
    grant = gate.issue_grant(approver="karan", scopes=("hitl",), max_usd=4000.0, reason="HITL window")

    srv = McpServer(db, catalog={})
    tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert "pending_approvals" in tool_names
    # Ensure NO tool can issue or mutate approvals
    assert not any(n in tool_names for n in ("approve", "issue_grant", "revoke", "launch", "post_actions"))

    call_resp = srv.handle_request({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "pending_approvals", "arguments": {}},
    })
    assert call_resp["result"]["isError"] is False
    payload = json.loads(call_resp["result"]["content"][0]["text"])
    assert payload["can_agent_approve"] is False
    assert payload["authorized_approvers"] == ["karan", "navasini"]
    assert payload["pending_count"] == 1
    assert payload["pending_requests"][0]["id"] == req_id
    assert "gs approve" in payload["pending_requests"][0]["approve_command"]
    assert payload["active_grant_count"] == 1
    assert payload["active_grants"][0]["grant_id"] == grant.grant_id
    assert payload["active_grants"][0]["signed"] is True
    assert "signature" not in payload["active_grants"][0]


def test_classify_batch_covers_launch_and_spend():
    sc, usd = classify_batch([
        A.launch_earth("asm_1", "leo_return", 90.0),
        {"kind": "submit_rfp_bid", "rfp_id": "rfp-1", "ask_payout": 500_000.0},
    ])
    assert sc == ("launch", "spend")
    assert usd == pytest.approx(50_000.0)


def test_cli_nev_blitz_profile_plan_and_dry_run_daemon(tmp_path, monkeypatch, capsys, snapshot):
    db_path = tmp_path / "nev_cli.sqlite3"
    db = GroundDB(db_path)
    _seed_world(db, snapshot)
    db.close()

    monkeypatch.setenv("SPACERACE_DB", str(db_path))
    client = RecordingClient()
    monkeypatch.setattr(
        cli,
        "_deps",
        lambda need_client=True: (None, GroundDB(db_path), client if need_client else None),
    )

    assert cli.main(["plan", "--profile", "nev-blitz"]) == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert isinstance(plan_out, dict) and plan_out

    assert cli.main(["daemon", "--profile", "nev-blitz", "--iterations", "1", "--period", "0"]) == 0
    assert client.posts == []


def test_mcp_winning_playbook_is_readonly_and_returns_ranked_plays(db, snapshot):
    _seed_world(db, snapshot)
    srv = McpServer(db, catalog=load_catalog())
    tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert "winning_playbook" in tool_names

    call_resp = srv.handle_request({
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {"name": "winning_playbook", "arguments": {"available_cash": 2_500_000.0}},
    })
    assert call_resp["result"]["isError"] is False
    payload = json.loads(call_resp["result"]["content"][0]["text"])
    assert payload["available_cash_usd"] == pytest.approx(2_500_000.0)
    assert len(payload["ranked_plays"]) >= 4
    assert payload["top_play"] is not None
    assert "Navasini or Karan" in payload["approval_reminder"]


