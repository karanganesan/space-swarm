"""Offline Albion first-orbit calibration. Never execute programs from supplied evidence."""

import argparse
import hashlib
import json
import math
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from groundseg.fsw import registry
from groundseg.twin.flight import FlightConfig, FlightTwin
from groundseg.twin.vehicle import VehicleModel
from groundseg.twin.vm import VmProgram

from simtwin.experiments import comparable, sample_time
from simtwin.flight import fly
from simtwin.model import BLUEPRINT, DT, FLOOR, SITE, Case

ASCENT, BOOSTER = "albion-ascent", "albion-booster"
# FirstOrbitMission uses the descending solution. launch_earth rounds it to 3 decimal places.
AZIMUTH = 124.734
METRICS = (
    "flight_time_s",
    "peak_q_pa",
    "peak_g_load",
    "peak_mach",
    "peak_heat_wm2",
    "achieved_apoapsis_m",
    "achieved_periapsis_m",
    "propellant_used_t",
    "propellant_remaining_t",
    "delta_v_expended_ms",
    "booster_touchdown_ms",
)
SENSORS = (
    "alt_m",
    "downrange_m",
    "v_radial_ms",
    "v_tangential_ms",
    "v_rel_tangential_ms",
    "speed_ms",
    "mass_t",
    "stage_fuel_t",
    "dyn_pressure_pa",
    "mach",
    "g_load",
    "wind_shear_ms",
    "aoa_deg",
    "stage_idx",
)
SUMMARY_FIELDS = (
    *METRICS,
    "outcome",
    "booster_recovered",
    "booster_pad_error_m",
    "events",
    "diagnostic",
    "vm_error",
    "script_error",
)
# FlightTwin's compact telemetry names. Keep rotating and inertial speeds separate.
ALIASES = {
    "v_r": "v_radial_ms",
    "v_t": "v_tangential_ms",
    "v_rel_t": "v_rel_tangential_ms",
    "q": "dyn_pressure_pa",
    "g": "g_load",
    "stage": "stage_idx",
}


def save(path, data):
    encoded = json.dumps(data, allow_nan=False, separators=(",", ":"))
    with path.open("x") as file:
        file.write(encoded + "\n")


def prepare(directory, case):
    """Save two predictions from the same registry bytes before the independent observation."""
    ascent, booster = registry.get(ASCENT), registry.get(BOOSTER)
    local = fly(ascent.source, case)
    cfg = FlightConfig(
        lat_deg=SITE["lat_deg"],
        elevation_m=SITE["elevation_m"],
        azimuth_deg=case.az,
        live_wind_shear_ms=case.wind,
        payload_t=min(case.payload, 5000.0),
        fuel_fraction=case.fuel,
        target_alt_m=max(FLOOR, case.target),
        dispersion=case.draws(),
        t_max_s=case.duration,
        record_every_s=DT,
    )
    twin = FlightTwin(VehicleModel.from_blueprint(BLUEPRINT), cfg)
    result = twin.run_ascent(VmProgram(ascent.source), VmProgram(booster.source))
    recovery = result.booster
    inputs = {
        "phase": "ascent",
        "body_node_id": "earth",
        "blueprint_id": BLUEPRINT["id"],
        "spaceport_id": SITE["id"],
        "launch_azimuth_deg": case.az,
        "wind_shear_ms": case.wind,
        "payload_mass_t": case.payload,
        "fuel_fraction": case.fuel,
        "dispersion_seed": case.seed,
        "target_alt_m": cfg.target_alt_m,
        "source_sha256": ascent.sha256,
        "booster_sha256": booster.sha256,
    }
    # FlightResult.summary() rounds every float. Use original measurements here.
    paired = {
        "outcome": result.outcome,
        "flight_time_s": result.t,
        "peak_q_pa": result.peak_q_pa,
        "peak_g_load": result.peak_g,
        "peak_mach": result.peak_mach,
        "peak_heat_wm2": result.peak_heat_wm2,
        "achieved_apoapsis_m": result.apoapsis_m,
        "achieved_periapsis_m": result.periapsis_m,
        "propellant_used_t": result.propellant_used_t,
        "propellant_remaining_t": result.propellant_remaining_t,
        "delta_v_expended_ms": result.delta_v_ms,
        "booster_recovered": recovery.ok if recovery else None,
        "booster_touchdown_ms": recovery.touchdown_ms if recovery else None,
        "booster_downrange_m": recovery.downrange_m if recovery else None,
        "events": result.events,
        "telemetry": result.telemetry,
        "booster_telemetry": recovery.telemetry if recovery else [],
    }
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    save(directory / "local.json", local)
    save(
        directory / "paired.json",
        {
            "inputs": inputs,
            "prediction": paired,
            "local_sha256": hashlib.sha256((directory / "local.json").read_bytes()).hexdigest(),
        },
    )
    return {
        "inputs": inputs,
        "frozen": comparable(local)[0],
        "paired": {k: v for k, v in paired.items() if not k.endswith("telemetry")},
    }


def read_db(path, hitl_id, flight_id):
    """Use an explicit key and mode=ro. GroundDB construction would initialize tables."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if hitl_id is not None:
            row = db.execute(
                "SELECT program_name,sha256,phase_or_scenario,data FROM hitl_runs "
                "WHERE id=? AND stand='flight'",
                (hitl_id,),
            ).fetchone()
            if row:
                return {
                    "program": row[0],
                    "sha256": row[1],
                    "phase": row[2],
                    "runs": [json.loads(row[3])],
                }
        elif flight_id is not None:
            row = db.execute("SELECT data FROM flights WHERE id=?", (flight_id,)).fetchone()
            if row:
                return {"kind": "flight_playback", "data": json.loads(row[0])}
    raise ValueError("no such flight stand run or playback")


def unwrap(record):
    """Keep the wrapper as independent evidence. Never fill response gaps from local data."""
    if not isinstance(record, dict):
        raise TypeError("expected one JSON object")
    evidence = []
    if "runs" in record:
        runs = record["runs"]
        if (
            record.get("kind", "flight") != "flight"
            or not isinstance(runs, list)
            or len(runs) != 1
            or not isinstance(runs[0], dict)
            or record.get("total_runs", 1) != 1
        ):
            raise ValueError("expected exactly one flight qualification run")
        evidence.append(record)
        record = runs[0]
    if "response" in record:
        evidence.append(record)
        record = record["response"]
    if (
        isinstance(record, dict)
        and isinstance(record.get("data"), dict)
        and record.get("kind", "flight_playback") == "flight_playback"
    ):
        evidence.append(record)
        record = record["data"]
    if not isinstance(record, dict) or not record.keys() & {
        *SUMMARY_FIELDS,
        "telemetry",
        "booster_telemetry",
    }:
        raise ValueError("unrecognized flight result, inspect the preserved original JSON")
    evidence.append(record)
    return record, evidence


def audit_inputs(expected, evidence):
    aliases = {
        "body_id": "body_node_id",
        "from_node": "spaceport_id",
        "seed": "dispersion_seed",
        "sha256": "source_sha256",
        "script_sha256": "source_sha256",
        "program_sha256": "source_sha256",
        "booster_script_sha256": "booster_sha256",
        "booster_source_sha256": "booster_sha256",
    }
    observed = {}
    checks = {**expected, "program": ASCENT, "booster_program": BOOSTER}
    if any(item.get("kind") == "flight_playback" for item in evidence) or (
        len(evidence) == 1 and "assembly_id" in evidence[0]
    ):
        checks.update(assembly_id="asm_starter_lifter_1", to_node="leo_return")
    for obj in evidence + [item["request"] for item in evidence if "request" in item]:
        if not isinstance(obj, dict):
            raise TypeError("expected request object")
        for key, value in obj.items():
            if key in ("script", "booster_script") and isinstance(value, str):
                key = "source_sha256" if key == "script" else "booster_sha256"
                value = hashlib.sha256(value.encode()).hexdigest()
            key = aliases.get(key, key)
            if key in checks and (
                value is not None or key in ("dispersion_seed", "booster_program")
            ):
                observed.setdefault(key, []).append(value)
    # Target and phase may only be visible on VM telemetry. Wind there is altitude-dependent.
    for row in evidence[-1].get("telemetry") or []:
        if isinstance(row, dict):
            for key in ("phase", "body_id", "target_alt_m"):
                if row.get(key) is not None:
                    observed.setdefault(aliases.get(key, key), []).append(row[key])
    different = {}
    for key, values in observed.items():
        for value in values:
            if value != checks[key] or isinstance(value, bool):
                different[key] = {"local": checks[key], "observed": value}
                break
    missing = sorted(expected.keys() - observed.keys())
    return {
        "status": "mismatch" if different else "unverified" if missing else "matched",
        "missing": missing,
        "differences": different,
        "matched": sorted(observed.keys() - different.keys()),
    }


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def normalize(rows, booster=False):
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise TypeError("expected telemetry array")
    output = []
    seen = set()
    for row in rows:
        t = sample_time(row)
        if t is None:
            continue
        if t in seen:
            raise ValueError(f"duplicate telemetry timestamp {t}")
        seen.add(t)
        mapped = {"t": t}
        for key, value in row.items():
            if booster and key == "fuel_t":
                key = "stage_fuel_t"
            name = ALIASES.get(key, key)
            if name in SENSORS and number(value):
                if name in mapped and mapped[name] != value:
                    raise ValueError(f"conflicting {name} at {t}")
                mapped[name] = value
        output.append(mapped)
    return output


def trace_errors(local, observed):
    """Exact time intersection. Never align rows by position or interpolate downlink gaps."""
    ours = {row["t"]: row for row in local}
    theirs = {row["t"]: row for row in observed}
    common = sorted(ours.keys() & theirs.keys())
    fields = {}
    first = None
    for key in SENSORS:
        errors = [
            (ours[t][key] - theirs[t][key], t)
            for t in common
            if key in ours[t] and key in theirs[t]
        ]
        if not errors:
            continue
        worst, when = max(errors, key=lambda item: abs(item[0]))
        fields[key] = {
            "count": len(errors),
            "worst_signed": worst,
            "t": when,
            "rms": math.sqrt(math.fsum(d * d for d, _ in errors) / len(errors)),
        }
        for delta, t in errors:
            if delta and (first is None or t < first["t"]):
                first = {"t": t, "field": key, "local_minus_reference": delta}
                break
    return {
        "aligned": len(common),
        "local_count": len(ours),
        "reference_count": len(theirs),
        "first_difference": first,
        "fields": fields,
        "unavailable": sorted(set(SENSORS) - fields.keys()),
    }


def compare_prediction(prediction, rows, reference):
    differences = {
        k: prediction[k] - reference[k]
        for k in METRICS
        if number(prediction.get(k)) and number(reference.get(k))
    }
    return {
        "outcome": prediction["outcome"],
        "events": prediction["events"],
        "outcome_agrees": (
            prediction["outcome"] == reference["outcome"]
            if reference["outcome"] is not None
            else None
        ),
        "local_minus_reference": differences,
        "unavailable": sorted(set(METRICS) - differences.keys()),
        "ascent": trace_errors(rows, reference["telemetry"]),
    }


def check(directory, record, export=None):
    bundle = json.loads((directory / "paired.json").read_text())
    raw = (directory / "local.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != bundle["local_sha256"]:
        raise ValueError("local trace differs from the prepared prediction")
    local = json.loads(raw)
    paired = bundle["prediction"]
    response, evidence = unwrap(record)
    inputs = audit_inputs(bundle["inputs"], evidence)
    reference = {k: response.get(k) for k in SUMMARY_FIELDS}
    # Keep non-numeric display strings out of sim compare's arithmetic.
    invalid = [k for k in METRICS if reference[k] is not None and not number(reference[k])]
    for key in invalid:
        reference[key] = None
    coverage = {
        "invalid_summary_fields": invalid,
        "summary_fields_at_most_3_decimals": [
            k for k in METRICS if number(reference[k]) and round(reference[k], 3) == reference[k]
        ],
    }
    for key in ("telemetry", "booster_telemetry"):
        rows = normalize(response.get(key), booster=key == "booster_telemetry")
        reference[key] = rows
        coverage[key] = {
            "received": len(response.get(key) or []),
            "usable_timestamps": len(rows),
            "fields_at_most_3_decimals": sorted(
                field
                for field in SENSORS
                if any(field in row for row in rows)
                and all(round(row[field], 3) == row[field] for row in rows if field in row)
            ),
        }
    report = {
        "expected": bundle["inputs"],
        "inputs": inputs,
        "observed": {k: v for k, v in reference.items() if not k.endswith("telemetry")},
        "coverage": coverage,
        "precision": "Reference rounding unknown. Paired telemetry is rounded to 3 decimals. "
        "Frozen trace and paired summaries use stored floats.",
    }
    if inputs["status"] == "mismatch":
        return report
    frozen, rows = comparable(local)
    report["frozen"] = compare_prediction({**frozen, "events": local["events"]}, rows, reference)
    report["paired"] = {
        **compare_prediction(paired, normalize(paired["telemetry"]), reference),
        "booster_recovered": paired["booster_recovered"],
        "booster_recovery_agrees": (
            paired["booster_recovered"] == reference["booster_recovered"]
            if paired["booster_recovered"] is not None
            and isinstance(reference["booster_recovered"], bool)
            else None
        ),
        "booster_downrange_m": paired["booster_downrange_m"],
        "booster": trace_errors(
            normalize(paired["booster_telemetry"], True), reference["booster_telemetry"]
        ),
    }
    if export:
        save(export, reference)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="freeze two offline predictions in a new directory")
    prep.add_argument("directory", type=Path)
    prep.add_argument("--az", type=float, default=AZIMUTH)
    prep.add_argument("--wind", type=float, default=0)
    prep.add_argument("--payload", type=float, default=0)
    prep.add_argument("--fuel", type=float, default=1)
    prep.add_argument("--target", type=float, default=220000)
    prep.add_argument("--seed", type=int)
    diff = commands.add_parser("check", help="compare one saved response or read-only SQLite row")
    diff.add_argument("directory", type=Path)
    source = diff.add_mutually_exclusive_group(required=True)
    source.add_argument("--json", type=Path)
    source.add_argument("--db", type=Path)
    row = diff.add_mutually_exclusive_group()
    row.add_argument("--hitl-id", type=int)
    row.add_argument("--flight-id")
    diff.add_argument("--export", type=Path, help="new normalized JSON for sim compare")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            case = Case(
                az=args.az,
                wind=args.wind,
                payload=args.payload,
                fuel=args.fuel,
                target=args.target,
                seed=args.seed,
            )
            report = prepare(args.directory, case)
        else:
            if bool(args.db) != (args.hitl_id is not None or args.flight_id is not None):
                parser.error("use exactly one of --hitl-id or --flight-id with --db only")
            record = (
                json.loads(args.json.read_text())
                if args.json
                else read_db(args.db, args.hitl_id, args.flight_id)
            )
            report = check(args.directory, record, args.export)
        print(json.dumps(report, indent=2, allow_nan=False))
        return int(report["inputs"].get("status") == "mismatch")
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
    ) as exc:
        print(f"parity: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
