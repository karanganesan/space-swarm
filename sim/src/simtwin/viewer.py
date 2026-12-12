"""A portable local replay. Embed only the data used by the page."""

import json
from pathlib import Path


def render(run):
    keys = (
        "t",
        "downrange_m",
        "alt_m",
        "speed_ms",
        "dyn_pressure_pa",
        "g_load",
        "mass_t",
        "stage_fuel_t",
        "stage_idx",
        "periapsis_m",
        "apoapsis_m",
        "v_radial_ms",
        "v_tangential_ms",
        "mach",
        "max_q_limit_pa",
    )
    rows = []
    for sample in run["trajectory"]:
        cmd = sample.get("command") or {}
        rows.append([sample[k] for k in keys] + [cmd.get("pitch_deg"), cmd.get("throttle")])
    data = {
        "rows": rows,
        "case": run["case"],
        "status": run["summary"]["status"],
        "events": run["events"],
        "sha": run["source_sha256"][:12],
    }
    encoded = json.dumps(data, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    return Path(__file__).with_name("viewer.html").read_text().replace("__RUN__", encoded)
