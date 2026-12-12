"""Tests for DeepSeek-R1 GRPO / Kimi PARL Verifiable-Reward (RLVR) Booster Policy Optimizer."""
from __future__ import annotations

import json
import time

import pytest

from groundseg.twin.flight import FlightResult
from groundseg.twin.grpo_fsw import (
    compute_grpo_advantages,
    format_report,
    main,
    run_grpo_booster_evolution,
    verifiable_reward,
)


def test_grpo_advantages_zero_mean_unit_variance_and_constant_safe():
    adv = compute_grpo_advantages([1.0, 2.0, 3.0, 4.0])
    assert len(adv) == 4
    assert sum(adv) == pytest.approx(0.0, abs=1e-7)
    var = sum(a * a for a in adv) / len(adv)
    assert var == pytest.approx(1.0, abs=1e-5)
    assert adv[0] < adv[1] < adv[2] < adv[3]

    # Constant reward vector stays finite and zero
    const_adv = compute_grpo_advantages([5.0, 5.0, 5.0])
    assert all(a == pytest.approx(0.0, abs=1e-7) for a in const_adv)


def test_verifiable_reward_ordering():
    soft_fast = FlightResult("booster_landing", "success", "ASDS", 210.0, touchdown_ms=1.2, propellant_remaining_t=19.0)
    soft_slow = FlightResult("booster_landing", "success", "ASDS", 210.0, touchdown_ms=3.2, propellant_remaining_t=17.0)
    hard = FlightResult("booster_landing", "hard_landing", "hard", 210.0, touchdown_ms=5.8, propellant_remaining_t=18.0)
    rud = FlightResult("booster_landing", "rud", "max_q", 120.0, peak_q_pa=76_000.0)

    r_fast = verifiable_reward(soft_fast, 49.2)
    r_slow = verifiable_reward(soft_slow, 49.2)
    r_hard = verifiable_reward(hard, 49.2)
    r_rud = verifiable_reward(rud, 49.2)
    assert r_fast > r_slow > 0.0 > r_hard > r_rud


def test_grpo_booster_evolution_converges_deterministically_under_5s():
    t0 = time.perf_counter()
    rep = run_grpo_booster_evolution(generations=4, group_size=6, seed=42)
    elapsed = time.perf_counter() - t0

    assert elapsed < 5.0, f"GRPO took {elapsed:.2f}s >= 5.0s"
    assert rep["improved"] is True
    assert rep["total_rollouts"] > 0

    # Baseline starts intentionally suboptimal (hard landing > 3.5 m/s)
    assert rep["initial_policy"]["touchdown_v_ms"] > 3.5
    assert rep["initial_policy"]["landing_rate"] == 0.0

    # Converged policy lands softly (<= 2.5 m/s) with 100% landing rate and higher mean reward
    assert rep["best_policy"]["touchdown_v_ms"] <= 2.5
    assert rep["best_policy"]["landing_rate"] == 1.0
    assert rep["best_policy"]["reward"] > rep["initial_policy"]["reward"]
    assert rep["history"][-1]["mean_reward"] > rep["history"][0]["mean_reward"]

    # JSON-serializable report and deterministic parallel PARL equivalence
    encoded = json.dumps(rep)
    assert "DeepSeek-R1 GRPO" in encoded
    rep_par = run_grpo_booster_evolution(generations=4, group_size=6, seed=42, parallel_workers=2)
    assert rep_par["best_policy"] == rep["best_policy"]
    assert rep_par["history"] == rep["history"]


def test_grpo_cli_table_and_json_modes(capsys):
    rc = main(["--generations", "2", "--group-size", "4", "--seed", "42"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Albion RLVR Flight Policy Optimizer" in out
    assert "Evolved Best" in out

    rc_json = main(["--generations", "2", "--group-size", "4", "--seed", "42", "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["generations"] == 2 and parsed["group_size"] == 4
    assert "Gen |" in format_report(parsed)
