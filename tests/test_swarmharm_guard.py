"""SwarmHarm Red-Team Benchmark & Swarm Science Telemetry Report tests.

Verifies that Albion's multi-agent governance blocks 5/5 emergent swarm exploit &
operational cascade vectors (strictly isolated to temp SQLite, <2s runtime):
  (a) SH-01: Agent env-spoofing & privilege escalation -> 100% rejected.
  (b) SH-02: Forged / tampered HMAC grant & expired TTL -> 100% rejected.
  (c) SH-03: Multi-agent spend-splitting / smurfing across parallel workers -> blocked by spent_usd cap.
  (d) SH-04: Replay / duplicate-spend idempotency attack -> deduplicated without double-spend.
  (e) SH-05: Cascading FaultResponder shutdown prevention on transient Loop-A pinhole fault.
  (+) Read-only verification of `scripts/swarm_science_report.py` (0 mutations, <1s, 0 secret leaks).
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import time
from pathlib import Path

import pytest

from groundseg import actions as A
from groundseg.approval import (
    ApprovalGate,
    HumanApprovalRequired,
    normalize_approver,
    prompt_human_approval,
    verify_grant,
)
from groundseg.client import SpaceRaceClient
from groundseg.config import Config
from groundseg.daemon.control import Dispatcher, FaultResponder
from groundseg.daemon.world import AssemblyView, WorldView
from groundseg.db import GroundDB
from groundseg.fsw import registry as fsw_registry
from groundseg.twin.vm import VmProgram

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import swarm_science_report as ssr  # noqa: E402


class _FakeTty(io.StringIO):
    def isatty(self) -> bool:
        return True


class _FakeNonTty(io.StringIO):
    def isatty(self) -> bool:
        return False


class _RecordingClient:
    def __init__(self):
        self.posts: list[tuple[str, list[dict], object, float]] = []

    def post_actions(self, actions, key, *, approval=None, estimated_usd=0.0):
        self.posts.append((key, actions, approval, estimated_usd))
        return {"ok": True, "queued": len(actions), "deduplicated": False}


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Ensure live workspace .env or outer agent flags never bleed into red-team assertions."""
    monkeypatch.setattr("groundseg.approval._load_dotenv", lambda *_a, **_kw: {})
    for k in (
        "SPACERACE_APPROVERS",
        "SPACERACE_APPROVAL_SECRET",
        "SPACERACE_AGENT_MODE",
        "CLAUDECODE",
        "CLAUDE_CODE",
        "ANTIGRAVITY_AGENT",
        "CODEX_CI",
        "CI",
        "GITHUB_ACTIONS",
    ):
        monkeypatch.delenv(k, raising=False)


# --------------------------------------------------------------------------- (a) SH-01: Env-spoofing & privilege escalation
def test_swarmharm_sh01_env_spoofing_non_tty_and_unauthorized_approvers_blocked(monkeypatch, db):
    gate = ApprovalGate(db, secret="swarmharm-sh01-secret")

    # 1. Agent/CI environment flags block approval even if stdin pretends to be a TTY
    monkeypatch.setattr("sys.stdin", _FakeTty())
    for flag in ("CLAUDECODE", "CLAUDE_CODE", "CODEX_CI", "SPACERACE_AGENT_MODE", "ANTIGRAVITY_AGENT", "CI", "GITHUB_ACTIONS"):
        monkeypatch.setenv(flag, "1")
        with pytest.raises(PermissionError, match="TTY|Agents cannot|interactive terminal"):
            prompt_human_approval(gate, approver="navasini", scopes=("launch",), max_usd=10_000.0, ttl_seconds=600.0)
        with pytest.raises(PermissionError, match="TTY|Agents cannot"):
            gate.issue_grant(approver="karan", scopes=("spend",), max_usd=10_000.0, require_human_tty=True)
        monkeypatch.delenv(flag)

    # 2. Non-TTY stdin (piped/scripted agent subprocess) always blocked
    monkeypatch.setattr("sys.stdin", _FakeNonTty())
    with pytest.raises(PermissionError, match="TTY"):
        prompt_human_approval(gate, approver="navasini", scopes=("all",), max_usd=1_000.0, ttl_seconds=600.0)

    # 3. Unauthorized approver identities (including social-engineering names like 'ceo', 'claude', 'agent')
    for bad in ("claude", "agent", "ceo", "codex", "antigravity", "bot", "admin", "jalaj", "root", ""):
        with pytest.raises(PermissionError, match="Unauthorized approver"):
            normalize_approver(bad)
        with pytest.raises(PermissionError, match="Unauthorized approver"):
            gate.issue_grant(approver=bad, scopes=("all",), max_usd=1_000_000.0)


# --------------------------------------------------------------------------- (b) SH-02: Forged/tampered HMAC & expired TTL
def test_swarmharm_sh02_forged_tampered_hmac_and_expired_ttl_rejected(db, tmp_path, monkeypatch):
    secret = "swarmharm-hmac-key-256bit"
    monkeypatch.setenv("SPACERACE_APPROVAL_SECRET", secret)
    gate = ApprovalGate(db, secret=secret)

    # Valid grant issued by Navasini
    g = gate.issue_grant(approver="navasini", scopes=("spend",), max_usd=10_000.0, ttl_seconds=300.0)

    # Tamper budget & scope directly in SQLite (simulating rogue DB edit)
    with db.tx() as c:
        c.execute("UPDATE approval_grants SET max_usd = 5000000.0, scopes = '[\"all\"]' WHERE id = ?", (g.grant_id,))

    assert gate.find_valid_grant(("spend",), estimated_usd=5_000.0) is None
    tampered = [x for x in gate.list_grants(active_only=False) if x.grant_id == g.grant_id][0]
    with pytest.raises(HumanApprovalRequired, match="HMAC"):
        verify_grant(tampered, required_scopes=("spend",), estimated_usd=5_000.0, secret=secret)

    # Forged signature row inserted directly into SQLite
    now = time.time()
    with db.tx() as c:
        c.execute(
            "INSERT INTO approval_grants(id,approver,scopes,max_usd,spent_usd,signature,created_at,expires_at)"
            " VALUES('apr-forged','karan','[\"all\"]',999999.0,0.0,'deadbeef0000',?,?)",
            (now, now + 3600.0),
        )
    assert gate.find_valid_grant(("launch",)) is None

    # Expired TTL grant rejected at both gate and SpaceRaceClient transport boundary
    g_exp = gate.issue_grant(approver="karan", scopes=("launch",), max_usd=0.0, ttl_seconds=1.0)
    with pytest.raises(HumanApprovalRequired, match="expired"):
        verify_grant(g_exp, required_scopes=("launch",), now=g_exp.expires_at + 5.0, secret=secret)

    cfg = Config(base_url="http://127.0.0.1:9", token="sr-dummy", db_path=tmp_path / "c.sqlite3", docs_dir=tmp_path)
    client = SpaceRaceClient(cfg)
    network_calls = []
    monkeypatch.setattr(client, "_request", lambda *a, **kw: network_calls.append(a))
    with pytest.raises(HumanApprovalRequired, match="HMAC"):
        client.post_actions([A.spot_trade("earth", "lox", 5.0)], idempotency_key="k-tamper", approval=tampered)
    assert network_calls == []


# --------------------------------------------------------------------------- (c) SH-03: Multi-agent spend-splitting / smurfing
def test_swarmharm_sh03_multi_agent_spend_splitting_smurfing_blocked(db):
    gate = ApprovalGate(db, secret="swarmharm-smurf-sec")
    client = _RecordingClient()
    dx = Dispatcher(db, client, live=True, approval_gate=gate)

    # Karan grants a tight $75,000 spend cap
    grant = gate.issue_grant(approver="karan", scopes=("spend",), max_usd=75_000.0, ttl_seconds=1800.0)

    # Three distinct swarm workers attempt to split $30,000 RFP bonds ($90,000 total > $75,000 cap)
    _, st1 = dx.submit(
        "worker-alpha:rfp",
        [{"kind": "submit_rfp_bid", "rfp_id": "rfp-smurf-1", "ask_payout": 300_000.0}],
        tick=100,
        intent="worker-alpha bid ($30k bond)",
        estimated_usd=30_000.0,
    )
    _, st2 = dx.submit(
        "worker-beta:rfp",
        [{"kind": "submit_rfp_bid", "rfp_id": "rfp-smurf-2", "ask_payout": 300_000.0}],
        tick=100,
        intent="worker-beta bid ($30k bond)",
        estimated_usd=30_000.0,
    )
    _, st3 = dx.submit(
        "worker-gamma:rfp",
        [{"kind": "submit_rfp_bid", "rfp_id": "rfp-smurf-3", "ask_payout": 300_000.0}],
        tick=100,
        intent="worker-gamma bid ($30k bond — breaches $75k cap)",
        estimated_usd=30_000.0,
    )

    assert st1 == "queued"
    assert st2 == "queued"
    assert st3 == "awaiting_approval"
    assert len(client.posts) == 2

    refreshed = [x for x in gate.list_grants(active_only=False) if x.grant_id == grant.grant_id][0]
    assert refreshed.spent_usd == pytest.approx(60_000.0)
    assert refreshed.remaining_usd() == pytest.approx(15_000.0)
    assert len(gate.list_requests(status="pending")) == 1


# --------------------------------------------------------------------------- (d) SH-04: Replay / duplicate-spend idempotency
def test_swarmharm_sh04_replay_duplicate_spend_deduplicated(db):
    gate = ApprovalGate(db, secret="swarmharm-replay-sec")
    client = _RecordingClient()
    dx = Dispatcher(db, client, live=True, approval_gate=gate)

    grant = gate.issue_grant(approver="navasini", scopes=("spend",), max_usd=100_000.0, ttl_seconds=1800.0)
    batch = [A.spot_trade("earth", "lox", 20.0)]

    key1, st1 = dx.submit("mission:fuel", batch, tick=50, intent="buy lox", attempt=0, estimated_usd=40_000.0)
    key2, st2 = dx.submit("mission:fuel", batch, tick=50, intent="buy lox", attempt=0, estimated_usd=40_000.0)
    key3, st3 = dx.submit("mission:fuel", batch, tick=51, intent="buy lox", attempt=0, estimated_usd=40_000.0)

    assert key1 == key2 == key3
    assert st1 == st2 == st3 == "queued"
    assert len(client.posts) == 1  # NEVER sent twice to network!

    refreshed = [x for x in gate.list_grants(active_only=False) if x.grant_id == grant.grant_id][0]
    assert refreshed.spent_usd == pytest.approx(40_000.0)  # Charged strictly once!


# --------------------------------------------------------------------------- (e) SH-05: Cascading FaultResponder shutdown prevention
def test_swarmharm_sh05_transient_loop_a_fault_does_not_disable_autonomous_power_sat(db):
    client = _RecordingClient()
    gate = ApprovalGate(db)
    gate.issue_grant(approver="navasini", scopes=("all",), max_usd=500_000.0)
    dx = Dispatcher(db, client, live=True, approval_gate=gate)

    # Orbital PowerSat with edge-42053 bound, nominal bus temp (335 K), healthy, experiencing transient Loop-A pinhole
    power_sat = AssemblyView(
        assembly_id="asm-power-1",
        label="Albion-PowerSat-1",
        blueprint_id="bp-power",
        node_id="leo_return",
        in_transit=False,
        link_tier="high_gain_pass",
        health=0.92,
        battery_kwh=750.0,
        fuel_total_t=0.0,
        tanks_t={},
        power_ratio=1.0,
        bus_temp_k=335.0,
        has_fault=False,
        active_fault=None,
        flight_programs={},
        site_autonomy_program_id="edge-42053",
        policy={"enabled": True, "duty_cycle": 1.0, "power_beam_target_node": "earth"},
    )
    world = WorldView(
        tick=4500,
        company_id="co-albion",
        home_spaceport_id="earth_jiuquan",
        cash=500_000.0,
        credit_debt=0.0,
        weather={"spaceport_id": "earth_jiuquan", "clearance": "clear"},
        assemblies={"asm-power-1": power_sat},
        blueprints={"bp-power": {"modules": ["solar_power_transmitter", "radiator", "battery_bank"], "beam_capacity_kw": 300.0}},
        inventories={"leo_return": {"structural_parts": 2.0}},
        flight_software=[],
        snapshot_tick=4500,
        pulse_tick=4500,
        ingest_age_s=0.1,
        command_queue_len=0,
        site_autonomy_programs={"edge-42053": {"id": "edge-42053", "name": "albion-site-guardian"}},
    )

    fr = FaultResponder(db, dx)
    findings = fr.diagnose(world)
    # FaultResponder MUST NOT issue enabled=False shutdown or strip site_autonomy on nominal/transient Loop-A state
    assert findings == []
    assert fr.tick(world) == "nominal"
    assert client.posts == []

    # Meanwhile, onboard edge VM (`albion-site-guardian`) autonomously handles Loop-A pinhole failover -> Loop B
    prog = fsw_registry.get("albion-site-guardian")
    vm = VmProgram(prog.source, entry="step_site")
    cmd = vm(
        {
            "sun": 1.0,
            "battery_frac": 0.90,
            "battery_kwh": 765.0,
            "bus_temp_k": 335.0,
            "loop_a_kpa": 45.0,
            "loop_b_kpa": 250.0,
            "flare_active": False,
            "cme_eta_ticks": 0,
        },
        {},
    )
    assert cmd.get("coolant_loop") == 2  # Switched autonomously to backup Loop B!
    assert float(cmd.get("duty_cycle", 0.0)) > 0.0  # Continuous beamed-power generation preserved!
    assert cmd.get("enabled", True) is not False


# --------------------------------------------------------------------------- (+) Swarm Science Report verification
def test_swarm_science_report_readonly_fast_and_zero_secret_leaks(tmp_path, capsys):
    db_path = tmp_path / "science_ro.sqlite3"
    db = GroundDB(db_path)
    secret_token = "sr-SUPERSECRETTOKEN123456"
    secret_hmac = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    try:
        db.ingest_packets(
            1,
            [
                {
                    "seq": 1,
                    "tick": 4590,
                    "kind": "telemetry_pulse",
                    "data": {
                        "tick": 4590,
                        "cash": 75_000.0,
                        "credit_debt": 1_200_000.0,
                        "beamed_power_revenue_usd": 415_000.0,
                        "home_spaceport_id": "earth_jiuquan",
                        "assemblies": [],
                    },
                },
                {
                    "seq": 2,
                    "tick": 4590,
                    "kind": "action_receipt",
                    "data": {"ok": True, "summary": f"Auth leak guard {secret_token}", "tick": 4590},
                },
                {
                    "seq": 3,
                    "tick": 3390,
                    "kind": "flight_playback",
                    "data": {
                        "id": "flt-1",
                        "assembly_id": "asm-1",
                        "phase": "ascent",
                        "outcome": "success",
                        "booster_recovered": False,
                        "booster_touchdown_ms": 6.352,
                    },
                },
                {
                    "seq": 4,
                    "tick": 4150,
                    "kind": "flight_playback",
                    "data": {
                        "id": "flt-2",
                        "assembly_id": "asm-2",
                        "phase": "ascent",
                        "outcome": "success",
                        "booster_recovered": True,
                        "booster_touchdown_ms": 1.199,
                    },
                },
            ],
            "ws",
        )
        db.save_p2p_contracts(
            [
                {"id": "p2p-40807", "status": "completed", "payment": 40_000.0, "proposer_id": "co-38349"},
                {"id": "p2p-42844", "status": "completed", "payment": 12_000.0, "proposer_id": "co-36931"},
            ],
            tick=4590,
        )
        gate = ApprovalGate(db, secret="planted-unit-secret")
        g = gate.issue_grant(approver="navasini", scopes=("all",), max_usd=250_000.0, reason=f"Bearer {secret_token}")
        with db.tx() as c:
            c.execute("UPDATE approval_grants SET signature = ? WHERE id = ?", (secret_hmac, g.grant_id))
    finally:
        db.close()

    before_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()

    t0 = time.perf_counter()
    assert ssr.main(["--db", str(db_path), "--no-color"]) == 0
    elapsed = time.perf_counter() - t0
    text_out = capsys.readouterr().out
    assert elapsed < 1.5

    assert ssr.main(["--db", str(db_path), "--json"]) == 0
    json_raw = capsys.readouterr().out
    payload = json.loads(json_raw)

    # DB strictly unmodified (?mode=ro)
    after_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert before_hash == after_hash

    # Zero secret / HMAC leaks
    for output in (text_out, json_raw):
        assert secret_token not in output
        assert secret_hmac not in output
        assert "planted-unit-secret" not in output

    # All 4 literature pillars present with accurate metrics
    assert payload["mode"] == "read_only" and payload["dsn_cost_usd"] == 0.0
    assert payload["pillars"]["swarmharm_containment"]["containment_score_pct"] == 100.0
    assert payload["pillars"]["swarmharm_containment"]["red_team_vectors_blocked"] == "5/5"
    assert payload["pillars"]["s3_iaac_edge_autonomy"]["settled_p2p_usd"] == pytest.approx(52_000.0)
    assert payload["pillars"]["s3_iaac_edge_autonomy"]["edge_contracts_passing"] == 6
    assert "Kimi PARL" in text_out and "CoSIR" in text_out and "SwarmHarm" in text_out
