"""Reproducible 72-tick, offline orbital payload comparisons in the local site twin.

Run from the repo root with python -m scripts.leo_products --seeds 10.
This models thermal and power response. It does not predict actual Kessler
survival, market receipts or pass qualification.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from groundseg.daemon.control import load_catalog
from groundseg.fsw import registry
from groundseg.twin.site import SiteAssemblySpec, environment_from_catalog, simulate_site_autonomy
from scripts.heavy_economics import COMPUTE_MODULES, SOLAR_MODULES, area_risk

VARIANTS = {
    "lite": SOLAR_MODULES,
    "power": SOLAR_MODULES + ("battery_bank",),
    "compute": COMPUTE_MODULES,
    "hybrid": ("solar_power_transmitter", "compute_cluster", "radiator", "battery_bank"),
    "hybrid_panel": ("solar_power_transmitter", "compute_cluster", "radiator", "battery_bank", "solar_array"),
}
HAZARDS = ("high_heat", "cme_storm", "orbital_conjunction", "kessler_debris")


def site_spec(catalog, variant):
    items = {r["kind"]: r for r in catalog["modules"]}
    parts = [items[m] for m in ("frame_orbital", *VARIANTS[variant])]
    # Treat the compute load and its waste heat as duty dependent. Leave
    # the TX's electrical and heat costs on even when it throttles.
    def total(field, cluster=None):
        return float(sum(Decimal(str(p.get(field, 0))) for p in parts
                         if cluster is None or (p["kind"] == "compute_cluster") == cluster))

    return SiteAssemblySpec(
        solar_cap_kw=total("power_gen_kw"), base_draw_kw=total("power_draw_kw", False),
        full_duty_draw_kw=total("power_draw_kw", True), heat_gen_base_kw=total("heat_gen_kw", False),
        heat_gen_duty_kw=total("heat_gen_kw", True), rad_cap_kw=total("heat_reject_kw"),
        battery_cap_kwh=total("storage_kwh"), battery_init_pct=1.0, mass_proxy_t=total("mass_t"),
        inv_structural_parts_t=0.0,
    )


def _run(args):
    source, spec, env, scenario, seed = args
    return simulate_site_autonomy(source, env=env, spec=spec, scenario=scenario, ticks=72, seed=seed)


def evaluate(cat, node_id, variants, *, seeds=1, first=0, jobs=1, hazards=HAZARDS):
    if not 1 <= seeds <= 10000 or not 1 <= jobs <= 32 or first < 0:
        raise ValueError("invalid sample size, first seed or worker count")
    node = next((row for row in cat["nodes"] if row["id"] == node_id), None)
    if not node or node["kind"] != "orbital":
        raise ValueError("use an orbital node from the supplied catalog")
    env = environment_from_catalog(node_id, cat)
    guardian = registry.get("albion-site-guardian")
    output = {
        "catalog_tick": cat.get("tick"), "node": node_id, "guardian_sha256": guardian.sha256,
        "catalog_collision_risk_pct": area_risk(cat, node_id), "first_seed": first, "seeds": seeds,
        "caveat": "Local site twin only. No long-term wear, market revenue or live collision guarantees.",
        "variants": {},
    }
    executor = ProcessPoolExecutor(max_workers=jobs) if jobs > 1 else None
    try:
        for variant in variants:
            spec = site_spec(cat, variant)
            runs = {}
            for scenario in hazards:
                trials = [(guardian.source, spec, env, scenario, seed) for seed in range(first, first+seeds)]
                samples = list((executor.map if executor else map)(_run, trials))
                runs[scenario] = {
                    "ok": sum(r.ok for r in samples), "results": dict(Counter(r.reason for r in samples)),
                    "min_health": min(r.min_health for r in samples),
                    "max_bus_k": max(r.max_bus_temp_k for r in samples),
                    "min_battery": min(r.min_battery_pct for r in samples),
                    "min_mean_duty": min(r.avg_duty_cycle for r in samples),
                    "first_failure_seed": next((r.seed for r in samples if not r.ok), None),
                }
            output["variants"][variant] = {"spec": asdict(spec), "runs": runs}
    finally:
        if executor:
            executor.shutdown()
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default="leo_return")
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--variants", nargs="+", choices=VARIANTS, default=list(VARIANTS))
    parser.add_argument("--seeds", type=int, default=1)
    parser.add_argument("--first", type=int, default=0)
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args(argv)
    cat = json.loads(args.catalog.read_bytes()) if args.catalog else load_catalog()
    data = evaluate(cat, args.node, args.variants, seeds=args.seeds, first=args.first, jobs=args.jobs)
    print(json.dumps(data, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
