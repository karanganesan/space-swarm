"""Return-dict contracts from /docs/flight-vm §2.2 (flight phases) and §3 (step_site actuators).

`check_command(phase, cmd)` returns a list of violations; empty means the server would accept it.
"""
from __future__ import annotations

import math
from typing import Any

THROTTLE = ("throttle", "throttle")
FLIGHT_KEYS: dict[str, dict[str, tuple]] = {
    "ascent": {"throttle": THROTTLE, "active_engines": ("int", 1, None), "pitch_deg": ("num", -90.0, 90.0),
               "stage_sep": ("bool",), "fairing_jettison": ("bool",)},
    "booster_landing": {"throttle": THROTTLE, "active_engines": ("int", 1, None), "pitch_deg": ("num", -180.0, 180.0)},
    "atmospheric_reentry": {"aoa_cmd_deg": ("num", -30.0, 30.0), "bank_deg": ("num", -180.0, 180.0),
                            "throttle": THROTTLE, "active_engines": ("int", 1, None)},
    "powered_descent": {"throttle": THROTTLE, "active_engines": ("int", 1, None), "pitch_deg": ("num", -180.0, 180.0),
                        "divert_cmd_ms": ("num", 0.0, 12.0), "anchor_grapple": ("bool",)},
    "orbital_docking": {"thrust_x": ("num", -1.0, 1.0), "thrust_y": ("num", -1.0, 1.0)},
}
REQUIRED = {"ascent": ("throttle", "pitch_deg"), "booster_landing": ("throttle", "pitch_deg"),
            "powered_descent": ("throttle", "pitch_deg"), "atmospheric_reentry": ("aoa_cmd_deg", "bank_deg"),
            "orbital_docking": ("thrust_x", "thrust_y")}

SITE_KEYS: dict[str, tuple] = {
    "duty_cycle": ("num", 0.0, 1.5), "enabled": ("bool",), "priority": ("int", 1, 5), "recipe": ("str",),
    "extract_target": ("str",), "power_beam_target_node": ("str",), "auto_repair": ("bool",),
    "repair_kw": ("num", 0.0, None), "heater_kw": ("num", 0.0, 150.0), "cryocooler_kw": ("num", 0.0, 120.0),
    "coolant_loop": ("loop",), "drill_rpm": ("num", -120.0, 180.0), "bakeout_kw": ("num", 0.0, 50.0),
    "purge_valve_open": ("bool",), "eds_dust_sweep_kw": ("num", 0.0, 25.0), "gimbal_dither": ("bool",),
    "edac_scrub": ("bool",), "avionics_power_cycle": ("bool",), "evade_conjunction": ("bool",), "vent": ("vent",),
}


def _check(key: str, spec: tuple, v: Any, engines: int | None) -> str | None:
    t = spec[0]
    if t == "bool":
        return None if isinstance(v, bool) else f"{key} must be bool"
    if t == "str":
        return None if isinstance(v, str) else f"{key} must be str"
    if t == "loop":
        return None if v in (0, 1, 2, 3, "stowed", "loop_a", "loop_b", "dual") else f"{key}={v!r} invalid"
    if t == "vent":
        if not isinstance(v, dict) or not all(isinstance(x, (int, float)) and x >= 0 for x in v.values()):
            return "vent must be {commodity: tonnes>=0}"
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        return f"{key} must be a finite number"
    if t == "throttle":
        return None if v == 0.0 or 0.32 - 1e-9 <= v <= 1.0 else f"throttle={v} not 0.0 or 0.32..1.0"
    if t == "int":
        if int(v) != v:
            return f"{key} must be an integer"
        hi = engines if spec[2] is None else spec[2]
        if v < spec[1] or (hi is not None and v > hi):
            return f"{key}={v} outside [{spec[1]}, {hi}]"
        return None
    lo, hi = spec[1], spec[2]
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        return f"{key}={v} outside [{lo}, {hi}]"
    return None


def check_command(phase: str, cmd: dict, engine_count: int | None = None) -> list[str]:
    if not isinstance(cmd, dict):
        return ["command must be a dict"]
    if phase == "site":
        spec, req = SITE_KEYS, ()
    else:
        spec, req = FLIGHT_KEYS[phase], REQUIRED[phase]
    errs = [f"missing {k}" for k in req if k not in cmd]
    for k, v in cmd.items():
        if k not in spec:
            errs.append(f"unknown key {k!r} for {phase}")
            continue
        e = _check(k, spec[k], v, engine_count)
        if e:
            errs.append(e)
    return errs
