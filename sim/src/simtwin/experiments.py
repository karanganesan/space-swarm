"""Repeatable batches and residuals. No networking."""

import itertools
import json
import math
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

from groundseg.twin.physics import Dispersion

from .flight import fly
from .model import FLOOR, REF

WEATHER = {
    w["tick"]: w["wind_shear_ms"]
    for w in json.loads((REF / "observations.json").read_text())["weather"]
}


def _trial(item):
    source, case, disp, tag = item
    result = fly(source, case, trace=False, disp=disp)
    result.pop("trajectory")
    return dict(tag=tag, **result)


def sweep(source, base, seeds, jobs, corners=False, weather=False):
    if not 1 <= seeds <= 10000 or not 1 <= jobs <= 64:
        raise ValueError("use 1–10000 seeds and 1–64 workers")
    items = [(source, replace(base, seed=i), None, f"seed-{i}") for i in range(seeds)]
    if corners:
        # Include the wind reversal boundary on both sides, not just ±1.
        for i, raw in enumerate(
            itertools.product(
                (0.985, 1.015),
                (0.99, 1.01),
                (-1.0, math.nextafter(-0.15, -1), -0.15, 1.0),
            )
        ):
            items.append((source, replace(base, seed=None), Dispersion(*raw), f"corner-{i}"))
    if weather:
        for tick, wind in WEATHER.items():
            items.append((source, replace(base, wind=wind, seed=None), None, f"weather-{tick}"))
    if jobs == 1:
        trials = list(map(_trial, items))
    else:
        with ProcessPoolExecutor(max_workers=min(jobs, len(items))) as pool:
            trials = list(pool.map(_trial, items, chunksize=3))
    summaries = [item["summary"] for item in trials]
    successes = [s for s in summaries if s["success"]]
    return {
        "count": len(items),
        "passed": len(successes),
        "outcomes": dict(Counter(s["status"] for s in summaries)),
        "max_q_pa": max(s["peaks"]["dyn_pressure_pa"] for s in summaries),
        "max_g": max(s["peaks"]["g_load"] for s in summaries),
        "min_peri_margin_m": min((s["periapsis_m"] - FLOOR for s in successes), default=None),
        "min_apo_margin_m": min(
            (4 * max(base.target, FLOOR) - s["apoapsis_m"] for s in successes),
            default=None,
        ),
        "max_e": max((s["eccentricity"] for s in successes), default=None),
        "min_s2_fuel_t": min(
            (s["stage_fuel_t"] for s in successes if s["stage_idx"] == 1), default=None
        ),
        "failures": [r["tag"] for r in trials if not r["summary"]["success"]],
        "trials": trials,
    }


def comparable(run):
    x = run.get("data", run)
    if "summary" not in x:
        return x, x.get("telemetry", [])
    s = x["summary"]
    p = s["peaks"]
    return {
        "outcome": "success" if s["success"] else s["status"],
        "flight_time_s": s.get("flight_time_s", s["t"]),
        "delta_v_expended_ms": s.get("delta_v_expended_ms"),
        "peak_q_pa": p["dyn_pressure_pa"],
        "peak_g_load": p["g_load"],
        "peak_mach": p["mach"],
        "peak_heat_wm2": p["heat_flux_wm2"],
        "achieved_apoapsis_m": s["apoapsis_m"],
        "achieved_periapsis_m": s["periapsis_m"],
        "propellant_used_t": s["burned_t"],
        "propellant_remaining_t": s["stage_fuel_t"],
    }, x.get("trajectory", [])


def sample_time(row):
    """Return exact local t or Space Race playback t_s without rounding to the solver grid."""
    if not isinstance(row, dict):
        return None
    if "t" in row and "t_s" in row and row["t"] != row["t_s"]:
        raise ValueError("conflicting t and t_s timestamps")
    t = row.get("t", row.get("t_s"))
    return t if type(t) in (int, float) and math.isfinite(t) else None


def compare(local, other):
    """Signed local minus reference. Never align different times by row number."""
    a, rows = comparable(local)
    b, ref = comparable(other)
    if b.get("phase", "ascent") != "ascent" or b.get("body_id", "earth") != "earth":
        raise ValueError("expected an Earth ascent")
    fields = {}
    missing = []
    for key, value in a.items():
        if key == "outcome":
            continue
        if b.get(key) is None or value is None:
            missing.append(key)
        else:
            fields[key] = value - b[key]
    if not fields:
        raise ValueError("no shared summary measurements")
    observed = {}
    for row in ref:
        t = sample_time(row)
        if t is None:
            continue
        if t in observed:
            raise ValueError("duplicate reference timestamps")
        observed[t] = row
    common = [row for row in rows if row["t"] in observed]
    trajectory = {}
    for key in (
        "alt_m",
        "downrange_m",
        "v_radial_ms",
        "v_tangential_ms",
        "speed_ms",
        "mass_t",
        "stage_fuel_t",
        "dyn_pressure_pa",
        "mach",
        "g_load",
        "wind_shear_ms",
    ):
        errors = [
            (row[key] - observed[row["t"]][key], row["t"])
            for row in common
            if row.get(key) is not None and observed[row["t"]].get(key) is not None
        ]
        if errors:
            worst, t = max(errors, key=lambda error: abs(error[0]))
            trajectory[key] = {
                "count": len(errors),
                "worst_signed": worst,
                "t": t,
                "rms": math.sqrt(math.fsum(d * d for d, _ in errors) / len(errors)),
            }
    return {
        "local_outcome": a["outcome"],
        "reference_outcome": b.get("outcome"),
        "local_minus_reference": fields,
        "unavailable": missing,
        "aligned": len(common),
        "local_count": len(rows),
        "reference_count": len(ref),
        "trajectory": trajectory,
        "input_differences": [
            key
            for key in ("case", "dispersion", "source_sha256", "inputs_sha256")
            if local.get(key) != other.get(key)
        ],
    }


def crosscheck(source, case):
    """Compare the same VM source under both integration policies."""
    from groundseg.twin.flight import FlightConfig, FlightTwin
    from groundseg.twin.vehicle import VehicleModel
    from groundseg.twin.vm import VmProgram

    from .model import BLUEPRINT, SITE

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
        run_booster=False,
    )
    local = fly(source, case, trace=False)
    twin = FlightTwin(VehicleModel.from_blueprint(BLUEPRINT), cfg)
    result = twin.run_ascent(VmProgram(source))
    reference = {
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
    }
    return {
        "source_sha256": local["source_sha256"],
        "case": local["case"],
        "dispersion": local["dispersion"],
        "frozen": comparable(local)[0],
        "groundseg": reference,
        "reason": result.reason,
        "frozen_minus_groundseg": compare(local, reference)["local_minus_reference"],
    }
