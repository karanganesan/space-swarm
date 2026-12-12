"""$0 qualification harness: fly onboard programs in the local twin, sweep their tuning constants,
and run Monte Carlo dispersions (atmosphere, thrust, wind) - no HITL fees.
"""
from __future__ import annotations

import json
import random
import re
from dataclasses import replace
from pathlib import Path

from ..config import ROOT
from ..fsw import registry
from .flight import FlightConfig, FlightResult, FlightTwin
from .physics import Dispersion
from .vehicle import VehicleModel
from .vm import VmProgram


def with_constants(source: str, **overrides: float) -> str:
    """Rewrite top-level `NAME = value` constants (the programs keep their tuning there)."""
    for k, v in overrides.items():
        source, n = re.subn(rf"^{k} = .*$", f"{k} = {float(v)!r}", source, flags=re.M)
        if n != 1:
            raise KeyError(f"constant {k} not found exactly once")
    return source


def starter_vehicle() -> VehicleModel:
    snap = json.loads((ROOT / "tests" / "fixture_telemetry_t0.json").read_text())
    return VehicleModel.from_blueprint(snap["blueprints"]["bp_starter_lifter_mk1"])


def home_config(spaceport: str = "earth_jiuquan", target: str = "leo_return", **kw) -> FlightConfig:
    from ..astro.azimuth import solve_azimuth
    cat = json.loads((ROOT / "spacerace-docs" / "catalog.json").read_text())
    port = {p["id"]: p for p in cat["earth_spaceports"]}[spaceport]
    el = {n["id"]: n for n in cat["nodes"]}[target]["orbital_elements"]
    az = solve_azimuth(port["lat_deg"], float(el["inc_deg"]), port["min_azimuth_deg"], port["max_azimuth_deg"],
                       float(el["a"])).azimuth_deg
    base = dict(lat_deg=port["lat_deg"], elevation_m=port["elevation_m"], azimuth_deg=az,
                target_alt_m=(float(el["a"]) - 6371.0) * 1000.0)
    base.update(kw)
    return FlightConfig(**base)


def fly(vehicle: VehicleModel, cfg: FlightConfig, ascent_src: str, booster_src: str | None = None) -> FlightResult:
    asc = VmProgram(ascent_src)
    boo = VmProgram(booster_src) if booster_src else None
    return FlightTwin(vehicle, cfg).run_ascent(asc, boo)


def monte_carlo(vehicle: VehicleModel, cfg: FlightConfig, ascent_src: str, booster_src: str | None = None,
                n: int = 30, seed: int = 7, wind_range: tuple[float, float] = (0.0, 45.0)) -> dict:
    rng = random.Random(seed)
    runs = []
    for _ in range(n):
        d = Dispersion(atm=rng.uniform(0.985, 1.015), thrust=rng.uniform(0.990, 1.010), wind=rng.uniform(-1, 1))
        c = replace(cfg, dispersion=d, live_wind_shear_ms=rng.uniform(*wind_range), record_every_s=1e9)
        r = fly(vehicle, c, ascent_src, booster_src)
        runs.append(r)
    ok = [r for r in runs if r.ok]
    boost = [r.booster for r in runs if r.booster is not None]
    return {
        "runs": n, "orbit_success": len(ok), "orbit_rate": len(ok) / n,
        "failures": sorted({f"{r.outcome}: {r.reason.split('(')[0].strip()}" for r in runs if not r.ok}),
        "peri_km_min": min((r.periapsis_m / 1000 for r in ok), default=None),
        "apo_km_max": max((r.apoapsis_m / 1000 for r in ok), default=None),
        "peak_q_max": max(r.peak_q_pa for r in runs), "peak_g_max": max(r.peak_g for r in runs),
        "s2_prop_left_t_min": min((r.propellant_remaining_t for r in ok), default=None),
        "booster_landed": sum(1 for b in boost if b.ok), "booster_attempts": len(boost),
        "booster_failures": sorted({f"{b.outcome}: {b.reason.split('(')[0].strip()}" for b in boost if not b.ok}),
    }


def program_sources() -> tuple[str, str]:
    return registry.get("albion-ascent").source, registry.get("albion-booster").source


QUAL_PATH = ROOT / "groundseg" / "fsw" / "qualification.json"
QUAL_SCENARIOS = {
    "nominal-wind": dict(kw={}, wind=(0.0, 45.0)),
    "full-cargo": dict(kw={"payload_t": 13.5}, wind=(0.0, 45.0)),
    "strong-wind-cargo": dict(kw={"payload_t": 13.5}, wind=(45.0, 60.0)),
}


def qualify_launch_stack(runs_per_scenario: int = 25, seed: int = 5, write: bool = True) -> dict:
    """$0 qualification of the ascent + booster programs on the Starter Lifter from the home pad.

    Pass = every run reaches orbit and every booster lands. On pass (and write=True) the evidence is
    stored in fsw/qualification.json and both programs are marked qualified in the manifest,
    keyed to their exact sha256, so any later edit automatically un-qualifies them.
    """
    veh = starter_vehicle()
    asc_p, boo_p = registry.get("albion-ascent"), registry.get("albion-booster")
    results = {}
    for name, sc in QUAL_SCENARIOS.items():
        results[name] = monte_carlo(veh, home_config(**sc["kw"]), asc_p.source, boo_p.source,
                                    n=runs_per_scenario, seed=seed, wind_range=sc["wind"])
    passed = all(r["orbit_rate"] == 1.0 and r["booster_landed"] == r["booster_attempts"] for r in results.values())
    record = {"basis": "local RK4 twin Monte Carlo (/docs/physics); not the server's HITL stand",
              "vehicle": "bp_starter_lifter_mk1", "spaceport": "earth_jiuquan", "destination": "leo_return",
              "passed": passed, "programs": {asc_p.name: asc_p.sha256, boo_p.name: boo_p.sha256},
              "scenarios": results}
    if write:
        QUAL_PATH.write_text(json.dumps(record, indent=2) + "\n")
        if passed:
            registry.set_qualified(asc_p.name, True)
            registry.set_qualified(boo_p.name, True)
    return record
