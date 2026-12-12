"""Only temporary, synthetic observations. No client, approvals, or operational database."""

import importlib.util
import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from groundseg.fsw import registry

from simtwin.model import ROOT, Case

spec = importlib.util.spec_from_file_location("parity", ROOT / "tools/parity.py")
parity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(parity)


@pytest.fixture(scope="module")
def saved(tmp_path_factory):
    directory = tmp_path_factory.mktemp("evidence") / "predictions"
    baseline = parity.prepare(directory, Case(az=parity.AZIMUTH))
    return directory, baseline


@pytest.fixture
def qualification(saved):
    _, prediction = saved
    case = prediction["inputs"]
    return {
        "kind": "flight",
        "program": "albion-ascent",
        "sha256": case["source_sha256"],
        "phase": "ascent",
        "blueprint_id": case["blueprint_id"],
        "body_node_id": "earth",
        "booster_program": "albion-booster",
        "total_runs": 1,
        "runs": [
            {
                "seed": None,
                "passed": True,
                "response": {
                    "outcome": "success",
                    "booster_recovered": False,
                    "flight_time_s": prediction["paired"]["flight_time_s"] - 0.5,
                    "booster_touchdown_ms": prediction["paired"]["booster_touchdown_ms"] + 0.25,
                    "achieved_periapsis_m": prediction["frozen"]["achieved_periapsis_m"] + 11,
                },
            }
        ],
    }


def test_prepare_pins_both_uploads_and_nominal_conditions(saved):
    directory, baseline = saved
    case = baseline["inputs"]
    trace = json.loads((directory / "local.json").read_text())
    assert case["launch_azimuth_deg"] == 124.734
    assert case["target_alt_m"] == 220000
    assert case["payload_mass_t"] == case["wind_shear_ms"] == 0
    assert case["fuel_fraction"] == 1 and case["dispersion_seed"] is None
    assert case["source_sha256"] == registry.get("albion-ascent").sha256 == trace["source_sha256"]
    assert case["booster_sha256"] == registry.get("albion-booster").sha256
    assert baseline["paired"]["booster_recovered"] is True
    assert baseline["frozen"]["outcome"] == baseline["paired"]["outcome"] == "success"


def test_cli_report_and_sim_compare_round_trip(saved, qualification, tmp_path, capsys):
    directory, _ = saved
    source = tmp_path / "stand.json"
    source.write_text(json.dumps(qualification))
    export = tmp_path / "reference.json"
    args = ["check", str(directory), "--json", str(source), "--export", str(export)]
    assert parity.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["inputs"]["status"] == "unverified"
    assert "source_sha256" in report["inputs"]["matched"]
    assert "dispersion_seed" in report["inputs"]["matched"]
    assert "booster_sha256" in report["inputs"]["missing"]
    assert "target_alt_m" in report["inputs"]["missing"]
    assert report["paired"]["local_minus_reference"]["flight_time_s"] == 0.5
    assert report["paired"]["local_minus_reference"]["booster_touchdown_ms"] == pytest.approx(-0.25)
    assert report["observed"]["booster_recovered"] is False
    assert report["paired"]["booster_recovery_agrees"] is False
    assert report["paired"]["outcome_agrees"] is True
    assert "flight_time_s" in report["coverage"]["summary_fields_at_most_3_decimals"]
    assert report["frozen"]["local_minus_reference"]["achieved_periapsis_m"] == -11
    assert report["frozen"]["ascent"]["aligned"] == 0
    assert "peak_q_pa" in report["frozen"]["unavailable"]
    # Same CLI entry point as uv run sim compare in this interpreter.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from simtwin.cli import main; raise SystemExit(main())",
            "compare",
            str(directory / "local.json"),
            str(export),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert (
        json.loads(result.stdout)["local_minus_reference"]
        == report["frozen"]["local_minus_reference"]
    )
    assert parity.main(args) == 2  # never overwrite an existing observation
    assert json.loads(source.read_text()) == qualification


def test_only_independent_fields_match(saved, qualification):
    directory, baseline = saved
    request = dict(baseline["inputs"])
    del request["target_alt_m"], request["source_sha256"], request["booster_sha256"]
    request["script"] = registry.get("albion-ascent").source
    request["booster_script"] = registry.get("albion-booster").source
    qualification["request"] = request
    qualification["runs"][0]["response"]["telemetry"] = [
        {"t": 0.5, "target_alt_m": 220000, "wind_shear_ms": 5.0}
    ]
    assert parity.check(directory, qualification)["inputs"]["status"] == "matched"
    request["booster_script"] += "\n"
    report = parity.check(directory, qualification)
    assert report["inputs"]["status"] == "mismatch"
    assert "booster_sha256" in report["inputs"]["differences"]
    assert "paired" not in report


@pytest.mark.parametrize(
    "key,value",
    [
        ("phase", "booster_landing"),
        ("body_id", "moon"),
        ("from_node", "earth_kourou"),
        ("launch_azimuth_deg", 124.73),
        ("seed", 0),
        ("wind_shear_ms", 5),
        ("fuel_fraction", 0.5),
        ("payload_mass_t", 13.5),
        ("blueprint_id", "wrong"),
        ("target_alt_m", 407000),
        ("sha256", "wrong"),
        ("booster_program", None),
    ],
)
def test_conflicts_in_response_are_not_masked_by_wrapper(
    saved, qualification, tmp_path, key, value
):
    directory, _ = saved
    qualification["runs"][0]["response"][key] = value
    dest = tmp_path / "reference.json"
    report = parity.check(directory, qualification, dest)
    assert report["inputs"]["status"] == "mismatch"
    assert "frozen" not in report and not dest.exists()


def test_playback_exact_times_aliases_first_difference_and_rounding(saved):
    directory, _ = saved
    response = {
        "from_node": "earth_jiuquan",
        "phase": "ascent",
        "body_id": "earth",
        "telemetry": [
            {"t": 0.5, "v_r": 21, "q": 15, "v_t": 123},
            {"t": 0.25, "alt_m": -999},
            {"t": 0, "alt_m": 2, "g": 0},
            {"alt_m": 999},
        ],
        "booster_telemetry": [{"t": 0.5, "v_rel_t": 20, "fuel_t": 10.1}],
    }
    report = parity.check(directory, {"kind": "flight_playback", "data": response})
    trace = report["frozen"]["ascent"]
    assert trace["aligned"] == 2 and trace["reference_count"] == 3
    assert trace["first_difference"] == {
        "t": 0,
        "field": "alt_m",
        "local_minus_reference": -2,
    }
    assert trace["fields"]["dyn_pressure_pa"]["count"] == 1
    assert trace["fields"]["alt_m"]["rms"] == 2
    assert "v_radial_ms" in trace["fields"]
    assert "wind_shear_ms" in trace["unavailable"]
    assert report["coverage"]["telemetry"]["received"] == 4
    assert "alt_m" in report["coverage"]["telemetry"]["fields_at_most_3_decimals"]
    booster = report["paired"]["booster"]
    assert "v_rel_tangential_ms" in booster["fields"]
    assert "v_tangential_ms" in booster["unavailable"]
    assert "stage_fuel_t" in booster["fields"]
    assert not report["paired"]["local_minus_reference"]


def test_wrong_playback_never_exports(saved, tmp_path, capsys):
    directory, _ = saved
    source = tmp_path / "playback.json"
    source.write_text(
        json.dumps(
            {
                "kind": "flight_playback",
                "data": {
                    "assembly_id": "other",
                    "to_node": "leo_equatorial",
                    "outcome": "success",
                },
            }
        )
    )
    dest = tmp_path / "export.json"
    code = parity.main(["check", str(directory), "--json", str(source), "--export", str(dest)])
    assert code == 1 and not dest.exists()
    report = json.loads(capsys.readouterr().out)
    assert set(report["inputs"]["differences"]) == {"assembly_id", "to_node"}


def test_failed_stand_without_measurements_preserves_failure(saved):
    directory, _ = saved
    report = parity.check(directory, {"outcome": "vm_error", "vm_error": "budget"})
    assert report["observed"]["vm_error"] == "budget"
    assert report["paired"]["outcome_agrees"] is False
    assert report["paired"]["booster_recovery_agrees"] is None
    assert not report["frozen"]["local_minus_reference"]
    assert set(report["frozen"]["unavailable"]) == set(parity.METRICS)


def test_bad_measurements_and_mixed_phases(saved, tmp_path):
    directory, _ = saved
    result = {"flight_time_s": 500, "peak_q_pa": "28 kPa", "peak_g_load": True}
    export = tmp_path / "normalized.json"
    report = parity.check(directory, result, export)
    assert set(report["coverage"]["invalid_summary_fields"]) == {
        "peak_q_pa",
        "peak_g_load",
    }
    assert json.loads(export.read_text())["peak_q_pa"] is None
    result["telemetry"] = [{"phase": "booster_landing", "t": 0}]
    assert "phase" in parity.check(directory, result)["inputs"]["differences"]


def test_sqlite_uses_explicit_id_and_never_initializes_database(saved, qualification, tmp_path):
    directory, _ = saved
    path = tmp_path / "fixture ?#1.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE hitl_runs(id, program_name, sha256, stand, phase_or_scenario, data)"
        )
        db.execute("CREATE TABLE flights(id, data)")
        data = {
            **qualification["runs"][0],
            "booster_program": "albion-booster",
            "blueprint_id": qualification["blueprint_id"],
            "body_node_id": "earth",
        }
        db.execute(
            "INSERT INTO hitl_runs VALUES (7,'albion-ascent',?,'flight','ascent',?)",
            (qualification["sha256"], json.dumps(data)),
        )
        db.execute("INSERT INTO hitl_runs VALUES (8,'other',NULL,'autonomy','scenario','{}')")
        db.execute("INSERT INTO flights VALUES ('flt-2',?)", (json.dumps(data["response"]),))
        db.commit()
    before = path.read_bytes()
    report = parity.check(directory, parity.read_db(path, 7, None))
    assert report["inputs"] == parity.check(directory, qualification)["inputs"]
    assert (
        report["observed"]
        == parity.check(directory, parity.read_db(path, None, "flt-2"))["observed"]
    )
    with pytest.raises(ValueError):
        parity.read_db(path, 8, None)
    with pytest.raises(ValueError):
        parity.read_db(path, None, "nonexistent")
    assert before == path.read_bytes()
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        parity.read_db(missing, 1, None)
    assert not missing.exists()


def test_invalid_evidence_and_modified_local_trace(saved, qualification, tmp_path):
    directory, _ = saved
    with pytest.raises(ValueError, match="duplicate"):
        parity.check(directory, {"telemetry": [{"t": 1}, {"t": 1.0}]})
    with pytest.raises(ValueError, match="exactly one"):
        parity.check(directory, {**qualification, "runs": qualification["runs"] * 2})
    with pytest.raises(ValueError, match="unrecognized"):
        parity.check(directory, {"ok": True})
    with pytest.raises(ValueError, match="unrecognized"):
        parity.check(directory, {"runs": [{"response": None}]})
    (tmp_path / "paired.json").write_bytes((directory / "paired.json").read_bytes())
    (tmp_path / "local.json").write_text("{}")
    with pytest.raises(ValueError, match="differs"):
        parity.check(tmp_path, qualification)


def test_normalize_server_t_s_and_reject_conflicting_aliases():
    data = [{"t_s": 0, "alt_m": 4}, {"t_s": 15, "alt_m": 2.5}]
    assert parity.normalize(data) == [{"t": 0, "alt_m": 4}, {"t": 15, "alt_m": 2.5}]
    assert parity.normalize(data, booster=True) == parity.normalize(data)
    with pytest.raises(ValueError, match="conflicting"):
        parity.normalize([{"t": 0, "t_s": 1}])
    with pytest.raises(ValueError, match="duplicate"):
        parity.normalize([{"t_s": 0}, {"t": 0}])
