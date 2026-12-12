"""Tests for registry helpers and metered HITL qualification pipeline."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from groundseg.approval import ApprovalGate
from groundseg.client import AmbiguousTransportError, ApiError
from groundseg.fsw import qualify, registry
from groundseg.twin.vm import VmCompileError


_REAL_MANIFEST_TEXT = registry.MANIFEST.read_text()


def _copy_manifest(tmp_path: Path) -> Path:
    """Copy of the real manifest with every program reset to unqualified, so these tests do not
    depend on which programs the live manifest currently has qualified."""
    dst = tmp_path / "manifest.json"
    shutil.copy2(registry.MANIFEST, dst)
    data = json.loads(dst.read_text())
    for entry in data["programs"]:
        entry["qualified"] = False
        entry.pop("qualified_sha256", None)
    dst.write_text(json.dumps(data, indent=2) + "\n")
    return dst


def _write_custom_manifest(tmp_path: Path, programs: list[dict]) -> Path:
    m = tmp_path / "manifest.json"
    m.write_text(json.dumps({"_comment": "test manifest", "programs": programs}, indent=2) + "\n")
    return m


class FakeHitlClient:
    def __init__(self, flight_responses=None, autonomy_responses=None):
        self.flight_responses = list(flight_responses or [])
        self.autonomy_responses = list(autonomy_responses or [])
        self.flight_calls: list[tuple[dict, float]] = []
        self.autonomy_calls: list[tuple[dict, float]] = []

    def test_stand_flight(self, request: dict, *, i_accept_fee_usd: float = 0.0) -> dict:
        self.flight_calls.append((request, i_accept_fee_usd))
        if i_accept_fee_usd < 2000.0:
            raise PermissionError("fee too low")
        nxt = self.flight_responses.pop(0) if self.flight_responses else {"outcome": "success"}
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    def test_stand_autonomy(self, request: dict, *, i_accept_fee_usd: float = 0.0) -> dict:
        self.autonomy_calls.append((request, i_accept_fee_usd))
        if i_accept_fee_usd < 750.0:
            raise PermissionError("fee too low")
        nxt = self.autonomy_responses.pop(0) if self.autonomy_responses else {"passed": True, "outcome": "success"}
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


# ------------------------------------------------------------------ registry helpers
def test_registry_programs_by_phase_and_site_programs():
    ascent = registry.programs_by_phase("ascent")
    assert [p.name for p in ascent] == ["albion-ascent"]
    booster = registry.programs_by_phase("booster_landing")
    assert [p.name for p in booster] == ["albion-booster"]
    assert registry.programs_by_phase("nonexistent_phase") == []

    sites = registry.site_programs()
    assert [p.name for p in sites] == ["albion-site-guardian"]
    assert all(p.kind == "site" and p.entry == "step_site" for p in sites)


def test_registry_set_qualified_atomic_and_preserves_comment(tmp_path):
    tmp_manifest = _copy_manifest(tmp_path)
    before_raw = json.loads(tmp_manifest.read_text())
    assert before_raw["_comment"].startswith("Onboard software registry")
    assert registry.get("albion-ascent", manifest_path=tmp_manifest).qualified is False

    updated = registry.set_qualified("albion-ascent", True, manifest_path=tmp_manifest)
    assert updated.name == "albion-ascent"
    assert updated.qualified is True

    after_text = tmp_manifest.read_text()
    after_raw = json.loads(after_text)
    assert after_raw["_comment"] == before_raw["_comment"]
    assert "\n  \"programs\": [\n" in after_text
    assert registry.get("albion-ascent", manifest_path=tmp_manifest).qualified is True
    assert registry.get("albion-booster", manifest_path=tmp_manifest).qualified is False

    # Also supports toggling back by version_name
    reverted = registry.set_qualified(updated.version_name, False, manifest_path=tmp_manifest)
    assert reverted.qualified is False

    with pytest.raises(KeyError):
        registry.set_qualified("does-not-exist", True, manifest_path=tmp_manifest)

    # Repo manifest remains untouched
    assert registry.MANIFEST.read_text() == _REAL_MANIFEST_TEXT  # real manifest untouched


def test_registry_check_all_contracts_passes_and_detects_failures(tmp_path):
    assert registry.check_all_contracts() == {}

    # Broken lint program + contract-violating program
    bad_lint = tmp_path / "programs" / "bad_lint.py"
    bad_lint.parent.mkdir(parents=True, exist_ok=True)
    bad_lint.write_text("def step(telem, mem):\n    f = lambda x: x\n    return {'throttle': 0.0, 'pitch_deg': 0.0}\n")

    bad_contract = tmp_path / "programs" / "bad_contract.py"
    bad_contract.write_text("def step(telem, mem):\n    return {'throttle': 0.1, 'pitch_deg': 999.0}\n")

    m = _write_custom_manifest(tmp_path, [
        {"name": "bad-lint", "file": "programs/bad_lint.py", "kind": "flight", "phase": "ascent",
         "entry": "step", "qualified": False},
        {"name": "bad-contract", "file": "programs/bad_contract.py", "kind": "flight", "phase": "ascent",
         "entry": "step", "qualified": False},
    ])
    failures = registry.check_all_contracts(manifest_path=m)
    assert set(failures.keys()) == {"bad-lint", "bad-contract"}
    assert any("lambda" in e for e in failures["bad-lint"])
    assert any("throttle" in e for e in failures["bad-contract"])
    assert any("pitch_deg" in e for e in failures["bad-contract"])


# ------------------------------------------------------------------ cost estimator
def test_estimate_qualification_cost():
    assert qualify.estimate_qualification_cost("flight", 3) == 6000.0
    assert qualify.estimate_qualification_cost("autonomy", 7) == 5250.0
    assert qualify.estimate_qualification_cost("site", 2) == 1500.0
    assert qualify.estimate_qualification_cost("flight", 0) == 0.0

    with pytest.raises(ValueError):
        qualify.estimate_qualification_cost("unknown", 1)
    with pytest.raises(ValueError):
        qualify.estimate_qualification_cost("flight", -1)
    with pytest.raises(ValueError):
        qualify.estimate_qualification_cost("flight", True)


def _grant_hitl(db, max_usd: float = 50_000.0):
    return ApprovalGate(db).issue_grant(approver="navasini", scopes=("hitl",), max_usd=max_usd, reason="test hitl")


# ------------------------------------------------------------------ qualify_flight
def test_qualify_flight_fee_guard_rejects_without_calling_client(db, tmp_path):
    tmp_manifest = _copy_manifest(tmp_path)
    client = FakeHitlClient()

    with pytest.raises(PermissionError):
        qualify.qualify_flight(
            db, client, "albion-ascent", "bp-starter",
            seeds=(None, 1, 2), accept_fee_usd=4000.0, manifest_path=tmp_manifest,
        )
    assert client.flight_calls == []


def test_qualify_flight_local_lint_rejects_before_client(db, tmp_path):
    pdir = tmp_path / "programs"
    pdir.mkdir()
    (pdir / "broken.py").write_text("def step(telem, mem):\n    if telem is None:\n        return {}\n    return {}\n")
    (pdir / "ok.py").write_text("def step(telem, mem):\n    return {'throttle': 0.0, 'pitch_deg': 0.0}\n")
    m = _write_custom_manifest(tmp_path, [
        {"name": "broken-ascent", "file": "programs/broken.py", "kind": "flight", "phase": "ascent",
         "entry": "step", "qualified": False},
        {"name": "ok-ascent", "file": "programs/ok.py", "kind": "flight", "phase": "ascent",
         "entry": "step", "qualified": False},
        {"name": "broken-booster", "file": "programs/broken.py", "kind": "flight", "phase": "booster_landing",
         "entry": "step", "qualified": False},
    ])
    client = FakeHitlClient()

    # Main program fails lint
    with pytest.raises(VmCompileError):
        qualify.qualify_flight(
            db, client, "broken-ascent", "bp-starter",
            accept_fee_usd=2000.0, manifest_path=m,
        )
    assert client.flight_calls == []

    # Booster program fails lint
    with pytest.raises(VmCompileError):
        qualify.qualify_flight(
            db, client, "ok-ascent", "bp-starter",
            booster_program_name="broken-booster",
            accept_fee_usd=2000.0, manifest_path=m,
        )
    assert client.flight_calls == []


def test_qualify_flight_multi_seed_pass_promotes_and_persists_db(db, tmp_path):
    _grant_hitl(db)
    tmp_manifest = _copy_manifest(tmp_path)
    client = FakeHitlClient(flight_responses=[
        {"outcome": "success", "achieved_periapsis_m": 401000.0, "booster_recovered": True},
        {"outcome": "success", "achieved_periapsis_m": 399500.0, "booster_recovered": True},
        {"outcome": "success", "achieved_periapsis_m": 402000.0, "booster_recovered": False},
    ])

    report = qualify.qualify_flight(
        db, client, "albion-ascent", "bp-starter-lifter",
        body_node_id="earth",
        spaceport_id="ksc",
        launch_azimuth_deg=90.0,
        payload_mass_t=12.5,
        booster_program_name="albion-booster",
        seeds=(None, 101, 202),
        accept_fee_usd=6000.0,
        promote_on_pass=True,
        manifest_path=tmp_manifest,
    )

    assert report["passed"] is True
    assert report["passed_count"] == 3
    assert report["total_runs"] == 3
    assert report["spent_usd"] == 6000.0
    assert report["promoted"] is True
    assert report["booster_recovered_count"] == 2
    assert report["booster_all_recovered"] is False

    # Verify request payloads sent to stand
    assert len(client.flight_calls) == 3
    req0, fee0 = client.flight_calls[0]
    assert fee0 == 2000.0
    assert req0["blueprint_id"] == "bp-starter-lifter"
    assert req0["phase"] == "ascent"
    assert req0["spaceport_id"] == "ksc"
    assert req0["launch_azimuth_deg"] == 90.0
    assert req0["payload_mass_t"] == 12.5
    assert "dispersion_seed" not in req0
    assert "script" in req0 and "booster_script" in req0
    assert client.flight_calls[1][0]["dispersion_seed"] == 101
    assert client.flight_calls[2][0]["dispersion_seed"] == 202

    # Manifest promoted in tmp_manifest only
    assert registry.get("albion-ascent", manifest_path=tmp_manifest).qualified is True
    assert registry.MANIFEST.read_text() == _REAL_MANIFEST_TEXT  # real manifest untouched

    # DB fsw_programs.twin_report persisted
    prog = registry.get("albion-ascent", manifest_path=tmp_manifest)
    row = db.conn.execute("SELECT lint_ok, twin_report FROM fsw_programs WHERE sha256=?", (prog.sha256,)).fetchone()
    assert row is not None
    assert row["lint_ok"] == 1
    stored = json.loads(row["twin_report"])
    assert stored["passed"] is True
    assert stored["total_runs"] == 3
    assert stored["booster_recovered_count"] == 2


def test_qualify_flight_partial_failure_does_not_promote(db, tmp_path):
    _grant_hitl(db)
    tmp_manifest = _copy_manifest(tmp_path)
    client = FakeHitlClient(flight_responses=[
        {"outcome": "success"},
        {"outcome": "crash", "diagnostic": "insufficient delta-v"},
    ])

    report = qualify.qualify_flight(
        db, client, "albion-ascent", "bp-starter",
        seeds=(1, 2),
        accept_fee_usd=4000.0,
        promote_on_pass=True,
        manifest_path=tmp_manifest,
    )

    assert report["passed"] is False
    assert report["passed_count"] == 1
    assert report["total_runs"] == 2
    assert report["promoted"] is False
    assert registry.get("albion-ascent", manifest_path=tmp_manifest).qualified is False

    prog = registry.get("albion-ascent", manifest_path=tmp_manifest)
    row = db.conn.execute("SELECT twin_report FROM fsw_programs WHERE sha256=?", (prog.sha256,)).fetchone()
    stored = json.loads(row["twin_report"])
    assert stored["passed"] is False
    assert stored["passed_count"] == 1


def test_qualify_flight_never_retries_on_error(db, tmp_path):
    _grant_hitl(db)
    tmp_manifest = _copy_manifest(tmp_path)
    client = FakeHitlClient(flight_responses=[
        AmbiguousTransportError("reset after send"),
        {"outcome": "success"},
    ])

    with pytest.raises(AmbiguousTransportError):
        qualify.qualify_flight(
            db, client, "albion-ascent", "bp-starter",
            seeds=(None,), accept_fee_usd=2000.0, manifest_path=tmp_manifest,
        )
    assert len(client.flight_calls) == 1

    client2 = FakeHitlClient(flight_responses=[ApiError(429, {"error": "rate_limited"}, "POST", "/v1/company/test-stand/flight")])
    with pytest.raises(ApiError):
        qualify.qualify_flight(
            db, client2, "albion-ascent", "bp-starter",
            seeds=(None,), accept_fee_usd=2000.0, manifest_path=tmp_manifest,
        )
    assert len(client2.flight_calls) == 1


def test_qualify_records_into_hitl_runs_table_and_handles_missing_table(db, tmp_path):
    _grant_hitl(db)
    tmp_manifest = _copy_manifest(tmp_path)

    client = FakeHitlClient(
        flight_responses=[{"outcome": "success", "booster_recovered": True, "diagnostic": "nominal"}],
        autonomy_responses=[{"passed": True, "outcome": "success"}],
    )
    qualify.qualify_flight(
        db, client, "albion-ascent", "bp-starter",
        booster_program_name="albion-booster",
        seeds=(7,), accept_fee_usd=2000.0, manifest_path=tmp_manifest,
    )
    qualify.qualify_autonomy(
        db, client, "albion-site-guardian",
        scenarios=("lunar_night",), ticks=24, seed=99,
        accept_fee_usd=750.0, manifest_path=tmp_manifest,
    )

    rows = db.conn.execute("SELECT * FROM hitl_runs ORDER BY id").fetchall()
    assert len(rows) == 2
    assert rows[0]["stand"] == "flight" and rows[0]["program_name"] == "albion-ascent"
    assert rows[0]["phase_or_scenario"] == "ascent" and rows[0]["fee_usd"] == 2000.0
    assert rows[0]["outcome"] == "success" and rows[0]["diagnostic"] == "nominal"
    d0 = json.loads(rows[0]["data"])
    assert d0["seed"] == 7 and d0["passed"] is True and d0["booster_recovered"] is True

    assert rows[1]["stand"] == "autonomy" and rows[1]["program_name"] == "albion-site-guardian"
    assert rows[1]["phase_or_scenario"] == "lunar_night" and rows[1]["fee_usd"] == 750.0
    d1 = json.loads(rows[1]["data"])
    assert d1["seed"] == 99 and d1["passed"] is True

    # Also verify graceful behavior when hitl_runs table does not exist
    with db.tx() as c:
        c.execute("DROP TABLE hitl_runs")
    rep = qualify.qualify_flight(
        db, FakeHitlClient(flight_responses=[{"outcome": "success"}]),
        "albion-ascent", "bp-starter", accept_fee_usd=2000.0, manifest_path=tmp_manifest,
    )
    assert rep["passed"] is True


# ------------------------------------------------------------------ qualify_autonomy
def test_qualify_autonomy_validation_and_guards(db, tmp_path):
    tmp_manifest = _copy_manifest(tmp_path)
    client = FakeHitlClient()

    # Invalid scenario rejected before client
    with pytest.raises(ValueError, match="unknown autonomy scenario"):
        qualify.qualify_autonomy(
            db, client, "albion-site-guardian",
            scenarios=("lunar_night", "alien_invasion"),
            accept_fee_usd=1500.0, manifest_path=tmp_manifest,
        )

    # Invalid ticks rejected before client
    for bad_ticks in (0, -5, 73, True):
        with pytest.raises(ValueError, match="ticks"):
            qualify.qualify_autonomy(
                db, client, "albion-site-guardian",
                scenarios=("lunar_night",), ticks=bad_ticks,
                accept_fee_usd=750.0, manifest_path=tmp_manifest,
            )

    # Fee guard rejected before client
    with pytest.raises(PermissionError):
        qualify.qualify_autonomy(
            db, client, "albion-site-guardian",
            scenarios=("lunar_night", "cme_storm"),
            accept_fee_usd=1000.0, manifest_path=tmp_manifest,
        )

    # Wrong program kind rejected
    with pytest.raises(ValueError):
        qualify.qualify_autonomy(
            db, client, "albion-ascent",
            scenarios=("lunar_night",), accept_fee_usd=750.0, manifest_path=tmp_manifest,
        )
    with pytest.raises(ValueError):
        qualify.qualify_flight(
            db, client, "albion-site-guardian", "bp-starter",
            accept_fee_usd=2000.0, manifest_path=tmp_manifest,
        )

    assert client.autonomy_calls == []
    assert client.flight_calls == []


def test_qualify_autonomy_local_lint_rejects_before_client(db, tmp_path):
    pdir = tmp_path / "programs"
    pdir.mkdir()
    (pdir / "bad_site.py").write_text("import os\ndef step_site(telem, mem):\n    return {}\n")
    m = _write_custom_manifest(tmp_path, [
        {"name": "bad-site", "file": "programs/bad_site.py", "kind": "site", "phase": None,
         "entry": "step_site", "qualified": False},
    ])
    client = FakeHitlClient()

    with pytest.raises(VmCompileError):
        qualify.qualify_autonomy(
            db, client, "bad-site",
            scenarios=("lunar_night",), accept_fee_usd=750.0, manifest_path=m,
        )
    assert client.autonomy_calls == []


def test_qualify_autonomy_pass_promotes_and_partial_failure_does_not(db, tmp_path):
    _grant_hitl(db)
    tmp_manifest = _copy_manifest(tmp_path)

    # Partial failure (vm_error on second scenario) must NOT promote
    fail_client = FakeHitlClient(autonomy_responses=[
        {"passed": True, "outcome": "success"},
        {"passed": False, "vm_error": "op budget exceeded"},
    ])
    rep_fail = qualify.qualify_autonomy(
        db, fail_client, "albion-site-guardian",
        scenarios=("lunar_night", "cme_storm"),
        ticks=48, seed=11,
        accept_fee_usd=1500.0, promote_on_pass=True, manifest_path=tmp_manifest,
    )
    assert rep_fail["passed"] is False
    assert rep_fail["passed_count"] == 1
    assert rep_fail["promoted"] is False
    assert registry.get("albion-site-guardian", manifest_path=tmp_manifest).qualified is False

    # Full 7-scenario sweep passes and promotes
    pass_client = FakeHitlClient(autonomy_responses=[
        {"passed": True, "outcome": "success"} for _ in qualify.AUTONOMY_SCENARIOS
    ])
    rep_pass = qualify.qualify_autonomy(
        db, pass_client, "albion-site-guardian",
        ticks=72, seed=42,
        accept_fee_usd=7 * 750.0, promote_on_pass=True, manifest_path=tmp_manifest,
    )
    assert rep_pass["passed"] is True
    assert rep_pass["passed_count"] == 7
    assert rep_pass["total_runs"] == 7
    assert rep_pass["spent_usd"] == 5250.0
    assert rep_pass["promoted"] is True
    assert len(pass_client.autonomy_calls) == 7
    assert [req["scenario"] for req, _ in pass_client.autonomy_calls] == list(qualify.AUTONOMY_SCENARIOS)
    assert all(req["ticks"] == 72 and req["seed"] == 42 and fee == 750.0 for req, fee in pass_client.autonomy_calls)

    assert registry.get("albion-site-guardian", manifest_path=tmp_manifest).qualified is True
    assert registry.get("albion-site-guardian").qualified is False

    prog = registry.get("albion-site-guardian", manifest_path=tmp_manifest)
    row = db.conn.execute("SELECT twin_report FROM fsw_programs WHERE sha256=?", (prog.sha256,)).fetchone()
    stored = json.loads(row["twin_report"])
    assert stored["passed"] is True
    assert stored["total_runs"] == 7
