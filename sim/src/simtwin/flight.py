"""Offline execution of trusted ascent programs. No server-facing actions."""

import hashlib
import json
import math
from dataclasses import asdict

from groundseg.fsw.contract import check_command
from groundseg.twin.vm import VmProgram, VmRuntimeError

from .model import DT, REF, Case, Stack, elements


def violation(x, d):
    if x["alt_m"] < 0:
        return "impact"
    if x["dyn_pressure_pa"] > x["max_q_limit_pa"]:
        return "max_q"
    if x["dyn_pressure_pa"] > 5000 and d["lateral_q_pa"] > 0.30 * x["max_q_limit_pa"]:
        return "lateral_q"
    if not x["fairing_attached"] and x["heat_flux_wm2"] > 280000:
        return "heating"
    if x["g_load"] > 13:
        return "load"


def fly(source: str, case=None, *, trace=True, disp=None) -> dict:
    case = case if case is not None else Case()
    program = VmProgram(source)
    disp = case.draws() if disp is None else disp
    vehicle = Stack(case, disp)
    memory, rows, events = {}, [], []
    peaks = {
        "dyn_pressure_pa": 0.0,
        "mach": 0.0,
        "g_load": 0.0,
        "heat_flux_wm2": 0.0,
        "lateral_q_pa": 0.0,
        "alt_m": 0.0,
        "mass_error_t": 0.0,
    }
    detail = None
    delta_v = 0.0
    for step in range(int(case.duration / DT) + 1):
        t = step * DT
        x, d = vehicle.sample(t)
        state = {**x, **d}
        state["mass_error_t"] = abs(
            math.fsum([vehicle.mass, vehicle.burned, vehicle.dropped, -vehicle.initial])
        )
        for key, peak in peaks.items():
            peaks[key] = max(peak, state[key])
        row = {**state, "command": None}
        if trace:
            rows.append(row)
        status = violation(x, d)
        if status:
            break
        if t >= case.duration:
            status = "timeout"
            break
        try:
            cmd = program(x.copy(), memory)
            if program.total_ops > 12_000_000:
                raise VmRuntimeError("estimated 12M flight operation limit exceeded")
            errors = check_command("ascent", cmd, vehicle.stage.engines)
            if errors:
                raise ValueError(", ".join(errors))
            if 0 < cmd["throttle"] < 0.32:
                raise ValueError("throttle below 0.32")
            if "active_engines" in cmd and type(cmd["active_engines"]) is not int:
                raise ValueError("active_engines must be an integer")
            if (
                cmd.get("stage_sep")
                and cmd["throttle"]
                and cmd.get("active_engines", 1) > vehicle.vehicle.stages[-1].engines
            ):
                raise ValueError("active_engines exceeds upper stage count")
            row["command"] = cmd.copy()
            changes = vehicle.release(cmd)
        except (VmRuntimeError, ValueError, OverflowError) as exc:
            status = "vm_error" if isinstance(exc, VmRuntimeError) else "command_error"
            detail = str(exc)
            break
        for change in changes:
            events.append(
                {
                    "t": t,
                    "event": change,
                    "attached_t": vehicle.mass,
                    "reserve_t": vehicle.reserve,
                    "alt_m": x["alt_m"],
                }
            )
        vehicle.pitch = math.radians(cmd["pitch_deg"])
        # A second check catches instantaneous attitude or fairing changes at fixed state.
        y, dd = vehicle.sample(t)
        peaks["lateral_q_pa"] = max(peaks["lateral_q_pa"], dd["lateral_q_pa"])
        peaks["heat_flux_wm2"] = max(peaks["heat_flux_wm2"], y["heat_flux_wm2"])
        status = violation(y, dd)
        if status:
            break
        if elements(vehicle.s).accepts(case.target, cmd["throttle"]):
            status = "orbit"
            row["g_load"] = (
                y["dyn_pressure_pa"] * dd["cda_m2"] / (1000 * x["mass_t"] * x["body_g_ms2"])
            )
            events.append({"t": t, "event": "seco", "alt_m": x["alt_m"]})
            break
        powered, thrust = vehicle.advance(y, dd, cmd, x["mass_t"])
        delta_v += thrust * powered / x["mass_t"]
        # The VM sees the previous load, the playback row reports the issued command's load.
        row.update(powered_s=powered, thrust_kn=thrust, g_load=vehicle.load)
        peaks["g_load"] = max(peaks["g_load"], vehicle.load)
        if vehicle.load > 13:
            status = "load"
            break
        if powered and vehicle.fuel[vehicle.i] == 0:
            events.append({"t": t + powered, "event": "depletion", "stage_idx": vehicle.i})
        if not all(math.isfinite(z) for z in vehicle.s):
            raise ArithmeticError(f"non-finite state after t={t}")

    summary = dict(
        status=status,
        detail=detail,
        success=status == "orbit",
        t=t,
        # Preserve state/command time t. The server counts the successful cutoff step.
        flight_time_s=t + DT if status == "orbit" else t,
        delta_v_expended_ms=delta_v,
        alt_m=x["alt_m"],
        downrange_m=x["downrange_m"],
        speed_ms=x["speed_ms"],
        mass_t=vehicle.mass,
        stage_fuel_t=vehicle.fuel[vehicle.i],
        stage_idx=vehicle.i,
        reserve_t=vehicle.reserve,
        burned_t=vehicle.burned,
        dropped_t=vehicle.dropped,
        initial_t=vehicle.initial,
        **elements(vehicle.s)._asdict(),
        peaks=peaks,
        max_ops_est=program.max_ops_seen,
        total_ops_est=program.total_ops,
    )
    return {
        "model": "space-race-18.4-local-2",
        "case": {k: v for k, v in asdict(case).items() if k not in ("pad", "blueprint") or v is not None},
        "dispersion": asdict(disp),
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "inputs_sha256": {
            name: hashlib.sha256(
                (REF / name).read_bytes() if value is None else
                json.dumps(value, sort_keys=True, allow_nan=False).encode()
            ).hexdigest() for name, value in (
                ("starter.json" if case.blueprint is None else "blueprint", case.blueprint),
                ("jiuquan.json" if case.pad is None else "pad", case.pad),
            )
        },
        "summary": summary,
        "events": events,
        "trajectory": rows,
    }
