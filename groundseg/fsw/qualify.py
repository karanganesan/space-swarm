"""Metered HITL Qualification Pipeline for flight and site-autonomy software.

Implements the client-side qualification workflow against the stateless Space Race
HITL stands documented in /docs/flight-vm §4:
  - Flight stand   : POST /v1/company/test-stand/flight   ($2,000 / run)
  - Autonomy stand : POST /v1/company/test-stand/autonomy ($750 / run)

Safety invariants:
  1. Every program (and optional booster program) is linted locally BEFORE any
     network call so a syntax/grammar error never wastes a stand request.
  2. Total worst-case fee (`runs * unit_fee`) must be explicitly accepted via
     `accept_fee_usd` before the first request is dispatched.
  3. Requests are NEVER auto-retried on transport or API error (double-charge risk).
  4. `manifest.json` is promoted to `qualified: true` ONLY when `promote_on_pass=True`
     and EVERY seed/scenario passes.
"""
from __future__ import annotations

import inspect
import json
import time
from pathlib import Path
from typing import Any, Iterable

from ..approval import ApprovalGate, ApprovalGrant, HumanApprovalRequired, verify_grant
from ..db import GroundDB
from ..twin.vm import VmCompileError
from . import registry

FLIGHT_STAND_FEE_USD = 2000.0
AUTONOMY_STAND_FEE_USD = 750.0

FLIGHT_PHASES = (
    "ascent",
    "booster_landing",
    "powered_descent",
    "atmospheric_reentry",
    "orbital_docking",
)

AUTONOMY_SCENARIOS = (
    "lunar_night",
    "cme_storm",
    "cryo_boiloff",
    "silica_glaze",
    "high_heat",
    "kessler_debris",
    "orbital_conjunction",
)


def estimate_qualification_cost(kind: str, count: int) -> float:
    """Return worst-case USD cost for `count` HITL stand runs of `kind` ('flight' | 'autonomy')."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError(f"count must be a non-negative integer, got {count!r}")
    if kind == "flight":
        return float(count) * FLIGHT_STAND_FEE_USD
    if kind in ("autonomy", "site"):
        return float(count) * AUTONOMY_STAND_FEE_USD
    raise ValueError(f"unknown qualification kind {kind!r}; expected 'flight' or 'autonomy'")


def _lint_or_raise(prog: registry.FswProgram) -> None:
    rep = prog.lint()
    if not rep.ok:
        raise VmCompileError(f"{prog.name}: {'; '.join(rep.errors)}")


def _autonomy_run_passed(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("vm_error") or resp.get("script_error"):
        return False
    if "passed" in resp:
        return bool(resp["passed"])
    if "outcome" in resp:
        return resp["outcome"] in ("success", "passed", "pass", "ok")
    if "ok" in resp:
        return bool(resp["ok"])
    return False


def _record_hitl_run(db: GroundDB, *, kind: str, prog: registry.FswProgram, phase: str | None,
                     scenario: str | None, blueprint_id: str | None, body_node_id: str | None,
                     booster_program: str | None, seed: int | None, ticks: int | None,
                     outcome: str | None, passed: bool, booster_recovered: bool | None,
                     cost_usd: float, request: dict, response: Any, now: float) -> None:
    """Insert a single HITL run into `hitl_runs` if that table exists in `db`."""
    exists = db.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hitl_runs'"
    ).fetchone()
    if not exists:
        return

    phase_or_scenario = phase or scenario or ""
    outcome_str = outcome or ("success" if passed else "failed")
    diagnostic: str | None = None
    if isinstance(response, dict):
        diag = response.get("diagnostic") or response.get("vm_error") or response.get("script_error") or response.get("error")
        if diag is not None:
            diagnostic = str(diag)

    payload_obj: dict[str, Any] = {
        "seed": seed,
        "ticks": ticks,
        "blueprint_id": blueprint_id,
        "body_node_id": body_node_id,
        "booster_program": booster_program,
        "passed": bool(passed),
        "booster_recovered": booster_recovered,
        "response": response,
    }

    if hasattr(db, "record_hitl_run"):
        db.record_hitl_run(
            prog.name,
            prog.sha256,
            kind,
            phase_or_scenario,
            cost_usd,
            outcome_str,
            diagnostic=diagnostic,
            data=payload_obj,
        )
        return

    cols_info = db.conn.execute("PRAGMA table_info(hitl_runs)").fetchall()
    table_cols = [row[1] for row in cols_info]
    pk_auto = {row[1] for row in cols_info if row[5] == 1 and str(row[2]).upper() == "INTEGER"}

    req_json = json.dumps(request, separators=(",", ":"))
    resp_json = json.dumps(response if response is not None else {}, separators=(",", ":"))
    data_json = json.dumps(payload_obj, separators=(",", ":"))
    passed_int = int(bool(passed))
    booster_int = None if booster_recovered is None else int(bool(booster_recovered))

    values_map: dict[str, Any] = {
        "kind": kind,
        "stand": kind,
        "program_name": prog.name,
        "program": prog.name,
        "name": prog.version_name,
        "version_name": prog.version_name,
        "sha256": prog.sha256,
        "program_sha256": prog.sha256,
        "phase": phase,
        "scenario": scenario,
        "phase_or_scenario": phase_or_scenario,
        "blueprint_id": blueprint_id,
        "body_node_id": body_node_id,
        "booster_program": booster_program,
        "booster_program_name": booster_program,
        "seed": seed,
        "dispersion_seed": seed,
        "ticks": ticks,
        "outcome": outcome_str,
        "diagnostic": diagnostic,
        "passed": passed_int,
        "ok": passed_int,
        "booster_recovered": booster_int,
        "cost_usd": cost_usd,
        "fee_usd": cost_usd,
        "request": req_json,
        "request_json": req_json,
        "response": resp_json,
        "response_json": resp_json,
        "data": data_json,
        "created_at": now,
        "at_wall": now,
    }

    insert_cols = [c for c in table_cols if c in values_map and c not in pk_auto]
    if not insert_cols:
        return
    placeholders = ",".join("?" for _ in insert_cols)
    col_sql = ",".join(insert_cols)
    with db.tx() as c:
        c.execute(
            f"INSERT INTO hitl_runs({col_sql}) VALUES({placeholders})",
            tuple(values_map[col] for col in insert_cols),
        )


def _call_stand(
    fn: Any,
    request: dict,
    *,
    i_accept_fee_usd: float,
    approval: ApprovalGrant | None = None,
) -> dict:
    """Invoke a client HITL test-stand method, passing `approval` when supported."""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_var_kw or "approval" in params:
            return fn(request, i_accept_fee_usd=i_accept_fee_usd, approval=approval)
        return fn(request, i_accept_fee_usd=i_accept_fee_usd)
    except (TypeError, ValueError):
        return fn(request, i_accept_fee_usd=i_accept_fee_usd)


def _authorize_hitl(
    db: GroundDB,
    *,
    intent: str,
    summary: str,
    worst_case_usd: float,
    approval: ApprovalGrant | None,
    approval_gate: ApprovalGate | None,
    require_human_approval: bool,
) -> tuple[ApprovalGate | None, ApprovalGrant | None]:
    if not require_human_approval:
        return approval_gate, approval
    gate = approval_gate if approval_gate is not None else ApprovalGate(db)
    if approval is not None:
        verify_grant(
            approval,
            required_scopes=("hitl",),
            estimated_usd=worst_case_usd,
            secret=gate._secret(),
        )
        return gate, approval
    grant = gate.find_valid_grant(("hitl",), estimated_usd=worst_case_usd)
    if grant is not None:
        return gate, grant
    req_id = gate.record_request(
        scopes=("hitl",),
        intent=intent,
        summary=summary,
        estimated_usd=worst_case_usd,
    )
    raise HumanApprovalRequired(
        f"Human approval from Navasini or Karan is required before running {intent} "
        f"(est. ${worst_case_usd:,.0f}). Approve with: gs approve {req_id} --by navasini|karan",
        scopes=("hitl",),
        estimated_usd=worst_case_usd,
        request_id=req_id,
    )


def qualify_flight(
    db: GroundDB,
    client: Any,
    program_name: str,
    blueprint_id: str,
    *,
    body_node_id: str = "earth",
    spaceport_id: str | None = None,
    wind_shear_ms: float | None = None,
    launch_azimuth_deg: float | None = None,
    payload_mass_t: float = 0.0,
    booster_program_name: str | None = None,
    entry_speed_ms: float | None = None,
    entry_fpa_deg: float | None = None,
    fuel_fraction: float | None = None,
    seeds: Iterable[int | None] = (None,),
    accept_fee_usd: float = 0.0,
    promote_on_pass: bool = False,
    manifest_path: Path | None = None,
    approval: ApprovalGrant | None = None,
    approval_gate: ApprovalGate | None = None,
    require_human_approval: bool = True,
) -> dict:
    """Run metered HITL flight qualification for `program_name` across `seeds`.

    Lints locally first, validates worst-case cost against `accept_fee_usd`, never retries
    failed requests, records results in `db`, and promotes `qualified=True` only when
    `promote_on_pass=True` and every seed achieves `outcome == "success"`.
    """
    prog = registry.get(program_name, manifest_path=manifest_path)
    if prog.kind != "flight" or prog.phase not in FLIGHT_PHASES:
        raise ValueError(f"{prog.name!r} is not a flight program (kind={prog.kind!r}, phase={prog.phase!r})")

    booster_prog: registry.FswProgram | None = None
    if booster_program_name is not None:
        booster_prog = registry.get(booster_program_name, manifest_path=manifest_path)
        if booster_prog.kind != "flight":
            raise ValueError(f"booster program {booster_prog.name!r} is not a flight program")

    # 1. Local lint BEFORE any cost/network check so grammar errors never waste a stand call.
    _lint_or_raise(prog)
    if booster_prog is not None:
        _lint_or_raise(booster_prog)

    # 2. Validate request inputs locally.
    if not blueprint_id:
        raise ValueError("blueprint_id is required")
    seed_list = list(seeds)
    if not seed_list:
        raise ValueError("seeds must be non-empty")
    if not (0.0 <= float(payload_mass_t) <= 10000.0):
        raise ValueError(f"payload_mass_t must be in 0..10000, got {payload_mass_t!r}")
    if entry_speed_ms is not None and not (100.0 <= float(entry_speed_ms) <= 30000.0):
        raise ValueError(f"entry_speed_ms must be in 100..30000, got {entry_speed_ms!r}")
    if entry_fpa_deg is not None and not (-89.0 <= float(entry_fpa_deg) <= -0.1):
        raise ValueError(f"entry_fpa_deg must be in -89..-0.1, got {entry_fpa_deg!r}")
    if fuel_fraction is not None and not (0.0 <= float(fuel_fraction) <= 1.0):
        raise ValueError(f"fuel_fraction must be in 0..1, got {fuel_fraction!r}")

    # 3. Validate worst-case fee budget upfront.
    worst_case_usd = estimate_qualification_cost("flight", len(seed_list))
    if float(accept_fee_usd) < worst_case_usd:
        raise PermissionError(
            f"flight qualification for {len(seed_list)} run(s) costs up to ${worst_case_usd:,.0f}; "
            f"pass accept_fee_usd>={worst_case_usd:.0f}"
        )

    # 3b. Require verified Navasini/Karan human approval for metered HITL stand.
    gate, grant = _authorize_hitl(
        db,
        intent=f"HITL flight stand ({prog.name}, {len(seed_list)} run(s))",
        summary=(
            f"HITL flight stand for {prog.version_name} on {blueprint_id} "
            f"({len(seed_list)} run(s), est. ${worst_case_usd:,.0f})"
        ),
        worst_case_usd=worst_case_usd,
        approval=approval,
        approval_gate=approval_gate,
        require_human_approval=require_human_approval,
    )

    # 4. Dispatch runs sequentially with ZERO auto-retry.
    runs: list[dict[str, Any]] = []
    spent_usd = 0.0
    track_booster = booster_prog is not None and prog.phase == "ascent"

    try:
        for seed in seed_list:
            req: dict[str, Any] = {
                "blueprint_id": blueprint_id,
                "phase": prog.phase,
                "body_node_id": body_node_id,
                "payload_mass_t": float(payload_mass_t),
                "script": prog.source,
            }
            if spaceport_id is not None:
                req["spaceport_id"] = spaceport_id
            if wind_shear_ms is not None:
                req["wind_shear_ms"] = float(wind_shear_ms)
            if launch_azimuth_deg is not None:
                req["launch_azimuth_deg"] = float(launch_azimuth_deg)
            if booster_prog is not None:
                req["booster_script"] = booster_prog.source
            if entry_speed_ms is not None:
                req["entry_speed_ms"] = float(entry_speed_ms)
            if entry_fpa_deg is not None:
                req["entry_fpa_deg"] = float(entry_fpa_deg)
            if fuel_fraction is not None:
                req["fuel_fraction"] = float(fuel_fraction)
            if seed is not None:
                req["dispersion_seed"] = int(seed)

            resp = _call_stand(
                client.test_stand_flight,
                req,
                i_accept_fee_usd=FLIGHT_STAND_FEE_USD,
                approval=grant,
            )
            now = time.time()
            spent_usd += FLIGHT_STAND_FEE_USD

            outcome = resp.get("outcome") if isinstance(resp, dict) else None
            run_passed = outcome == "success"
            booster_rec = resp.get("booster_recovered") if isinstance(resp, dict) else None

            run_summary: dict[str, Any] = {
                "seed": seed,
                "outcome": outcome,
                "passed": run_passed,
                "cost_usd": FLIGHT_STAND_FEE_USD,
                "response": resp,
            }
            if track_booster or booster_rec is not None:
                run_summary["booster_recovered"] = None if booster_rec is None else bool(booster_rec)
            runs.append(run_summary)

            _record_hitl_run(
                db,
                kind="flight",
                prog=prog,
                phase=prog.phase,
                scenario=None,
                blueprint_id=blueprint_id,
                body_node_id=body_node_id,
                booster_program=booster_prog.name if booster_prog else None,
                seed=seed,
                ticks=None,
                outcome=outcome,
                passed=run_passed,
                booster_recovered=None if booster_rec is None else bool(booster_rec),
                cost_usd=FLIGHT_STAND_FEE_USD,
                request=req,
                response=resp,
                now=now,
            )
    finally:
        if gate is not None and grant is not None and spent_usd > 0.0:
            gate.consume(grant, spent_usd)

    all_passed = bool(runs) and all(r["passed"] for r in runs)
    promoted = False
    if promote_on_pass and all_passed:
        registry.set_qualified(prog.name, True, manifest_path=manifest_path)
        promoted = True

    report: dict[str, Any] = {
        "kind": "flight",
        "program": prog.name,
        "version_name": prog.version_name,
        "sha256": prog.sha256,
        "phase": prog.phase,
        "blueprint_id": blueprint_id,
        "body_node_id": body_node_id,
        "booster_program": booster_prog.name if booster_prog else None,
        "passed": all_passed,
        "passed_count": sum(1 for r in runs if r["passed"]),
        "total_runs": len(runs),
        "estimated_cost_usd": worst_case_usd,
        "spent_usd": spent_usd,
        "approved_by": grant.approver if grant else None,
        "approval_grant_id": grant.grant_id if grant else None,
        "promoted": promoted,
        "completed_at": time.time(),
        "runs": runs,
    }
    if track_booster:
        recovered_count = sum(1 for r in runs if r.get("booster_recovered") is True)
        report["booster_recovered_count"] = recovered_count
        report["booster_all_recovered"] = recovered_count == len(runs)

    registry.record(db, prog, twin_report=report)
    return report


def qualify_autonomy(
    db: GroundDB,
    client: Any,
    program_name: str,
    *,
    scenarios: Iterable[str] = AUTONOMY_SCENARIOS,
    ticks: int = 72,
    seed: int = 42,
    accept_fee_usd: float = 0.0,
    promote_on_pass: bool = False,
    manifest_path: Path | None = None,
    approval: ApprovalGrant | None = None,
    approval_gate: ApprovalGate | None = None,
    require_human_approval: bool = True,
) -> dict:
    """Run metered HITL site-autonomy qualification across `scenarios`.

    Lints `step_site` locally first, validates scenario names and `ticks` in 1..72,
    enforces worst-case fee acceptance, persists results in `db`, and promotes
    `qualified=True` only when `promote_on_pass=True` and every scenario passes.
    """
    prog = registry.get(program_name, manifest_path=manifest_path)
    if prog.kind != "site" or prog.entry != "step_site":
        raise ValueError(
            f"{prog.name!r} is not a site autonomy program (kind={prog.kind!r}, entry={prog.entry!r})"
        )

    # 1. Local lint BEFORE any cost/network check.
    _lint_or_raise(prog)

    # 2. Validate scenarios and ticks.
    scenario_list = list(scenarios)
    if not scenario_list:
        raise ValueError("scenarios must be non-empty")
    invalid = [s for s in scenario_list if s not in AUTONOMY_SCENARIOS]
    if invalid:
        raise ValueError(f"unknown autonomy scenario(s): {invalid!r}; valid: {AUTONOMY_SCENARIOS}")
    if isinstance(ticks, bool) or not isinstance(ticks, int) or not (1 <= ticks <= 72):
        raise ValueError(f"ticks must be an integer in 1..72, got {ticks!r}")

    # 3. Validate worst-case fee budget upfront.
    worst_case_usd = estimate_qualification_cost("autonomy", len(scenario_list))
    if float(accept_fee_usd) < worst_case_usd:
        raise PermissionError(
            f"autonomy qualification for {len(scenario_list)} scenario(s) costs up to ${worst_case_usd:,.0f}; "
            f"pass accept_fee_usd>={worst_case_usd:.0f}"
        )

    # 3b. Require verified Navasini/Karan human approval for metered HITL stand.
    gate, grant = _authorize_hitl(
        db,
        intent=f"HITL autonomy stand ({prog.name}, {len(scenario_list)} scenario(s))",
        summary=(
            f"HITL autonomy stand for {prog.version_name} "
            f"({len(scenario_list)} scenario(s), est. ${worst_case_usd:,.0f})"
        ),
        worst_case_usd=worst_case_usd,
        approval=approval,
        approval_gate=approval_gate,
        require_human_approval=require_human_approval,
    )

    # 4. Dispatch runs sequentially with ZERO auto-retry.
    runs: list[dict[str, Any]] = []
    spent_usd = 0.0
    try:
        for scenario in scenario_list:
            req: dict[str, Any] = {
                "code": prog.source,
                "scenario": scenario,
                "ticks": int(ticks),
                "seed": int(seed),
            }
            resp = _call_stand(
                client.test_stand_autonomy,
                req,
                i_accept_fee_usd=AUTONOMY_STAND_FEE_USD,
                approval=grant,
            )
            now = time.time()
            spent_usd += AUTONOMY_STAND_FEE_USD

            run_passed = _autonomy_run_passed(resp)
            outcome = (resp.get("outcome") if isinstance(resp, dict) else None) or ("success" if run_passed else "failed")

            runs.append({
                "scenario": scenario,
                "ticks": int(ticks),
                "seed": int(seed),
                "outcome": outcome,
                "passed": run_passed,
                "cost_usd": AUTONOMY_STAND_FEE_USD,
                "response": resp,
            })

            _record_hitl_run(
                db,
                kind="autonomy",
                prog=prog,
                phase=None,
                scenario=scenario,
                blueprint_id=None,
                body_node_id=None,
                booster_program=None,
                seed=int(seed),
                ticks=int(ticks),
                outcome=outcome,
                passed=run_passed,
                booster_recovered=None,
                cost_usd=AUTONOMY_STAND_FEE_USD,
                request=req,
                response=resp,
                now=now,
            )
    finally:
        if gate is not None and grant is not None and spent_usd > 0.0:
            gate.consume(grant, spent_usd)

    all_passed = bool(runs) and all(r["passed"] for r in runs)
    promoted = False
    if promote_on_pass and all_passed:
        registry.set_qualified(prog.name, True, manifest_path=manifest_path)
        promoted = True

    report: dict[str, Any] = {
        "kind": "autonomy",
        "program": prog.name,
        "version_name": prog.version_name,
        "sha256": prog.sha256,
        "scenarios": scenario_list,
        "ticks": int(ticks),
        "seed": int(seed),
        "passed": all_passed,
        "passed_count": sum(1 for r in runs if r["passed"]),
        "total_runs": len(runs),
        "estimated_cost_usd": worst_case_usd,
        "spent_usd": spent_usd,
        "approved_by": grant.approver if grant else None,
        "approval_grant_id": grant.grant_id if grant else None,
        "promoted": promoted,
        "completed_at": time.time(),
        "runs": runs,
    }

    registry.record(db, prog, twin_report=report)
    return report
