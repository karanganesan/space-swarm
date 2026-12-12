#!/usr/bin/env python3
"""Space Race single-transmitter transport. Offline physics and gated step-by-step operations."""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "sim" / "src"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from groundseg import actions as A
from groundseg.daemon.control import load_catalog
from scripts.heavy_solar_blitz import HEAVY_BP_NAME, HEAVY_STAGES, HEAVY_FAIRING, ROUTES as LIVE_ROUTES
from groundseg.fsw import registry
from groundseg.twin.flight import FlightConfig, FlightTwin
from groundseg.twin.physics import Dispersion
from groundseg.twin.vehicle import VehicleModel
from groundseg.twin.vm import VmProgram
from simtwin.flight import fly
from simtwin.model import Case
from simtwin.recovery import recover, separation

ROUTES = {k: (v["spaceport"], v["dest"], v["azimuth_deg"]) for k, v in LIVE_ROUTES.items()}
CASES = (("sso_vandenberg", 23.4), ("sso_saxavord", 23.4), ("leo_jiuquan", 31.2),
         ("sso_saxavord", 23.2), ("leo_jiuquan", 34.8), ("leo_jiuquan", 32.85))


def heavy_design(dry_t=75.5):
    """Rounded dry mass in the t4132 design receipt. Use full precision if available."""
    if not math.isfinite(dry_t) or dry_t <= 0:
        raise ValueError("require a positive dry mass")
    bp = A.design_parametric_vehicle(HEAVY_BP_NAME, frame="frame_launcher",
                                     stages=HEAVY_STAGES, fairing=HEAVY_FAIRING, cargo_capacity_t=36.0)
    bp["dry_mass_t"] = dry_t
    return bp


def _trial(task):
    route, payload, bp, port, seed, ascent, booster = task
    az = ROUTES[route][2]
    rng = random.Random(seed)
    wind = 0.0 if seed is None else rng.choice((0, 6.22, 12, 30, 45, 60))
    case = Case(az=az, wind=wind, payload=payload, target=220000, pad=port, blueprint=bp, seed=seed)
    d = case.draws()
    booster_d = Dispersion() if seed is None else Dispersion(rng.uniform(.985, 1.015), rng.uniform(.99, 1.01), 0)
    vm = VehicleModel.from_blueprint(bp)
    res = fly(ascent, case)
    s = res["summary"]
    b = None
    if s["success"] and s["reserve_t"] > 0.1:
        b = recover(booster, case, separation(res, vm.stages[0]), booster_d, trace=False)
    cfg = FlightConfig(lat_deg=port["lat_deg"], elevation_m=port["elevation_m"], azimuth_deg=az,
                       target_alt_m=case.target, payload_t=payload, live_wind_shear_ms=wind,
                       dispersion=d, record_every_s=1e9, t_max_s=case.duration)
    other = FlightTwin(vm, cfg).run_ascent(VmProgram(ascent), VmProgram(booster))
    return {
        "seed": seed, "wind_ms": wind, "flight": s["status"],
        "booster": b["status"] if b else "no_recovery", "fuel_t": s["stage_fuel_t"],
        "peri_m": s["periapsis_m"], "apo_m": s["apoapsis_m"], "peak_q_pa": s["peaks"]["dyn_pressure_pa"],
        "touchdown_ms": b["touchdown_ms"] if b else None,
        "other_flight": other.outcome,
        "other_recovery": other.booster.outcome if other.booster else "no_recovery",
        "other_fuel_t": other.propellant_remaining_t,
    }


def sweep(cat, bp, *, n=10, jobs=1, first=804, cases=CASES):
    if not 0 <= n <= 10000 or not 1 <= jobs <= 32 or not 0 <= first <= 2**64 - max(1, n):
        raise ValueError("invalid sample count, worker count or seed")
    asc, boo = registry.get("albion-ascent"), registry.get("albion-booster")
    pads = {p["id"]: p for p in cat["earth_spaceports"]}
    report = {"ascent_sha": asc.sha256, "booster_sha": boo.sha256, "dry_t": bp["dry_mass_t"],
              "first": first, "samples_per_route": 1 + n, "routes": []}
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        for route, payload in cases:
            pad_id = ROUTES[route][0]
            if not 0 < payload <= bp["cargo_capacity_t"]:
                raise ValueError("test mass outside the registered capacity")
            tasks = [(route, payload, bp, pads[pad_id], i, asc.source, boo.source)
                     for i in [None, *range(first, first + n)]]
            rows = list(pool.map(_trial, tasks))
            failures = [r for r in rows if r["flight"] != "orbit" or r["booster"] not in ("ASDS", "RTLS")
                        or r["other_flight"] != "success" or r["other_recovery"] != "success"]
            report["routes"].append({
                "route": route, "payload_t": payload, "nominal": rows[0], "failed": len(failures),
                "first_failure": failures[0] if failures else None,
                "counts": {k: Counter(r[k] for r in rows)
                           for k in ("flight", "booster", "other_flight", "other_recovery")},
                "min_fuel_t": min(r["fuel_t"] for r in rows),
                "min_other_fuel_t": min(r["other_fuel_t"] for r in rows),
                "worst_contact_ms": max((r["touchdown_ms"] for r in rows if r["touchdown_ms"] is not None),
                                        default=None),
            })
    return report


def main():
    parser = argparse.ArgumentParser(description="Offline Heavy delivery and recovery checks in both local twins")
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--first", type=int, default=804)
    parser.add_argument("--dry-t", type=float, default=75.5, help="rounded receipt t4132")
    parser.add_argument("--catalog", type=Path)
    args = parser.parse_args()
    cat = json.loads(args.catalog.read_text()) if args.catalog else load_catalog()
    result = sweep(cat, heavy_design(args.dry_t), n=args.seeds, first=args.first, jobs=args.jobs)
    print(json.dumps(result, indent=2, allow_nan=False))
    return int(any(row["failed"] for row in result["routes"]))


if __name__ == "__main__":
    raise SystemExit(main())
