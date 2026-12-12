"""$0 reentry Monte Carlo for the playbook's actual `albion_return_capsule` blueprint.

Usage (repo root):  .venv/bin/python scripts/capsule_reentry_mc.py [seeds_per_cell]

Flies `albion-capsule` (registry upload bytes) in the local twin across entry speed,
flight-path angle, cargo and leftover deorbit fuel. A fresh VmProgram is created for
every flight, as the server does: reusing one instance accumulates the 12M ops/flight
counter and produces false `vm_error` failures after ~2,000 flights.

Read-only: no network, no DB, no approvals, no qualification changes.
"""
from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from groundseg.fsw import registry  # noqa: E402
from groundseg.strategy.playbook import playbook_blueprints  # noqa: E402
from groundseg.twin import sim as S  # noqa: E402
from groundseg.twin.vehicle import VehicleModel  # noqa: E402
from groundseg.twin.vm import VmProgram  # noqa: E402

SPEEDS_MS = (7700.0, 7850.0, 8005.7, 8100.0)  # 8005.7 = stand default 1.03 * v_circ
FPAS_DEG = (-1.5, -2.5, -3.5, -5.0, -7.0)  # stand default -3.5
CARGOS_T = (0.0, 3.0, 6.0)  # blueprint cargo_capacity_t = 6.0
FUEL_FRACTIONS = (0.12, 1.0)  # deorbit burn from LEO uses ~0.3 t of 2.5 t


def capsule_vehicle() -> VehicleModel:
    summary = playbook_blueprints()["albion_return_capsule"]
    action = summary["action"]
    return VehicleModel.from_blueprint({
        "id": "albion_return_capsule",
        "name": action["name"],
        "dry_mass_t": summary["dry_mass_t"],
        "stages": [dict(st, dry_mass_t=0.0) for st in action["stages"]],
        "heatshield": action["heatshield"],
        "fairing": None,
        "cargo_capacity_t": action["cargo_capacity_t"],
    })


def main(seeds: int) -> dict:
    veh = capsule_vehicle()
    prog = registry.get("albion-capsule")
    stage_prop = sum(s.prop_t for s in veh.stages)
    cells = []
    for v, fpa, cargo, ff in itertools.product(SPEEDS_MS, FPAS_DEG, CARGOS_T, FUEL_FRACTIONS):
        rep = S.run_monte_carlo(
            lambda d, *, v=v, fpa=fpa, cargo=cargo, ff=ff: S.simulate_reentry(
                veh, VmProgram(prog.source, prog.entry), body_id="earth",
                entry_speed_ms=v, entry_fpa_deg=fpa, disp=d, payload_mass_t=cargo, fuel_fraction=ff),
            n_seeds=seeds, check_booster=False)
        fails: dict[str, int] = {}
        for f in rep.failures:
            fails[f.reason] = fails.get(f.reason, 0) + 1
        cells.append({
            "entry_speed_ms": v, "entry_fpa_deg": fpa, "cargo_t": cargo, "fuel_fraction": ff,
            "entry_mass_t": round(veh.gross_mass_t - stage_prop * (1.0 - ff) + cargo, 3),
            "passed": rep.n_passed, "seeds": rep.n_seeds, "worst_peak_g": round(rep.worst_peak_g, 2),
            "worst_peak_heat_kw_m2": round(rep.worst_peak_heat_wm2 / 1000.0, 1),
            "worst_touchdown_ms": None if rep.worst_touchdown_speed_ms is None else round(rep.worst_touchdown_speed_ms, 2),
            "failures": fails,
        })
    passed = sum(c["passed"] for c in cells)
    total = sum(c["seeds"] for c in cells)
    return {
        "program": prog.name, "sha256": getattr(prog, "sha256", None),
        "vehicle": {"gross_full_t": round(veh.gross_mass_t, 3), "other_dry_t": round(veh.other_dry_t, 3),
                    "stages": [(s.name, s.prop_t, round(s.dry_t, 3)) for s in veh.stages], "heatshield": veh.heatshield},
        "passed": passed, "total": total,
        "worst_peak_g": max(c["worst_peak_g"] for c in cells),
        "worst_touchdown_ms": max(c["worst_touchdown_ms"] or 0.0 for c in cells),
        "worst_peak_heat_kw_m2": max(c["worst_peak_heat_kw_m2"] for c in cells),
        "cells": cells,
    }


if __name__ == "__main__":
    out = main(int(sys.argv[1]) if len(sys.argv) > 1 else 20)
    print(json.dumps(out, indent=1))
    sys.exit(0 if out["passed"] == out["total"] else 1)
