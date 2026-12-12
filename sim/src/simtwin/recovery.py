"""Starter Mk-I stage 1 in the Space Race game. Offline only, no qualification writes."""

from __future__ import annotations

import argparse
import json
import math
import random
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace

from groundseg.astro.constants import G0
from groundseg.fsw import registry
from groundseg.fsw.contract import check_command
from groundseg.twin.physics import Atmosphere, Dispersion, nozzle_eta
from groundseg.twin.vm import VmProgram, VmRuntimeError

from .flight import fly
from .model import BLUEPRINT, DT, EARTH, MU, R, SITE, Case, Stack, State, rk4


@dataclass(frozen=True)
class Start:
    t: float
    state: State
    fuel_t: float

    @classmethod
    def from_row(cls, row, stage):
        """Accept an ascent separation row or a sparse server booster checkpoint."""
        fuel = row.get("stage_fuel_t")
        if fuel is None:
            fuel = row["mass_t"] - stage.dry_t
        state = State(
            R + row["alt_m"], row["downrange_m"] / R,
            row["v_radial_ms"], row["v_tangential_ms"],
        )
        return cls(row.get("t_s", row.get("t", 0.0)), state, fuel)


def separation(run: dict, stage) -> Start:
    """Restart the recovery clock at the instant of separation, before the upper-stage impulse."""
    for row in run["trajectory"]:
        if row["stage_idx"] == 0 and (row["command"] or {}).get("stage_sep"):
            return replace(Start.from_row(row, stage), t=0.0)
    raise ValueError("no first-stage separation in trace")


def infer_dispersion(rows: list[dict], case: Case) -> Dispersion:
    """Infer density from Q and thrust from the first powered sample, before touchdown.

    Playback throttle is the fraction of the *whole* first stage. Neither the server
    RNG nor any later sample is used. Both measured recoveries have zero air shear.
    """
    vehicle = Stack(case, Dispersion())
    st = vehicle.stage
    cda = _cda(st)
    for row in rows:
        if row["alt_m"] <= 0 or not 0 < row["throttle"] <= 1:
            continue
        rho, p, _, sound = vehicle.air.props(row["alt_m"])
        if rho <= 0 or row["mach"] <= 0:
            continue
        q = row["dyn_pressure_pa"]
        density = 2 * q / (rho * (sound * row["mach"]) ** 2)
        thrust_kn = row["mass_t"] * row["g_load"] * G0 - q * cda / 1000
        scale = thrust_kn / (st.thrust_vac_kn * nozzle_eta(p * density, st.eps) * row["throttle"])
        if not (0.985 - 1e-10 <= density <= 1.015 + 1e-10 and 0.99 - 1e-10 <= scale <= 1.01 + 1e-10):
            raise ValueError("inferred multipliers outside the documented bounds")
        return Dispersion(density, scale, 0)
    raise ValueError("need a powered atmospheric booster sample before contact")


def _cda(stage):
    return 1.15 * min(28.0, max(7.0, 6.5 + 0.045 * stage.prop_t))


def zone(downrange_m):
    if abs(downrange_m) <= 1500:
        return "RTLS"
    if 20000 <= downrange_m <= 680000:
        return "ASDS"
    return "missed_zone"


def recover(source: str, case: Case, start: Start, disp=Dispersion(), *,
            memory=None, trace=True, duration=1500.0):
    """Run the game VM with fixed thrust and mass per command, integrating air drag at each RK stage.

    Only use a checkpoint with known controller memory. The touchdown test deliberately
    uses the end of the game's 0.5 second interval, including when contact is earlier.
    """
    stage = Stack(case, disp).stage
    cda = _cda(stage)
    s, fuel, rot = start.state, start.fuel_t, case.rotation
    if not all(math.isfinite(v) for v in (*s, fuel, start.t, duration, disp.atm, disp.thrust)):
        raise ValueError("non-finite recovery input")
    if disp.wind != 0 or disp.atm <= 0 or disp.thrust <= 0:
        raise ValueError("require zero recovery wind and positive dispersion factors")
    if not (0 <= start.t and start.t % DT == 0 and DT <= duration <= 7200 and duration % DT == 0):
        raise ValueError("invalid recovery time grid")
    if not (s.r > R and 0 <= fuel <= stage.prop_t):
        raise ValueError("invalid altitude or booster propellant")
    if not start.t and (fuel <= 0.1 or not stage.reusable):
        raise ValueError("reusable first stage with >0.1 t required at separation")
    air = Atmosphere("earth", SITE["elevation_m"], disp, 0.0)
    program, mem = VmProgram(source), dict(memory or {})
    peak_q = peak_g = last_load = 0.0
    rows = []
    landing = None
    detail = None

    def aero(alt, vr, surface):
        rho = air.props(alt)[0]
        return surface, 0.5 * rho * math.hypot(vr, surface) * cda / (mass * 1000)

    for i in range(int(duration / DT) + 1):
        t = start.t + i * DT
        r, theta, vr, vt = s
        down, alt = theta * R, r - R
        u = vt - rot * (r / R)
        speed = math.hypot(vr, u)
        mass = stage.dry_t + fuel
        if alt <= 0:
            landing = speed
            status = zone(down) if speed <= 3.5 else "hard_landing"
            break
        if i * DT >= duration:
            status = "timeout"
            break
        rho, p, _, sound = air.props(alt)
        q = 0.5 * rho * speed * speed
        eta = nozzle_eta(p, stage.eps)
        f1 = stage.thrust_per_engine_kn * eta * disp.thrust
        heat = EARTH["k_sg"] * math.sqrt(rho / 2) * speed**3
        tel = dict(
            phase="booster_landing", body_id="earth", t=t, alt_m=alt, r_m=r,
            body_radius_m=R, body_mu_m3_s2=MU, body_g_ms2=G0, gravity_ms2=G0,
            local_g_ms2=MU / (r * r), rot_vel_ms=rot, downrange_m=down, pad_error_m=abs(down),
            v_radial_ms=vr, v_tangential_ms=vt, v_rel_tangential_ms=u, v_surface_ms=speed,
            v_air_ms=speed, speed_ms=speed, orbital_speed_ms=math.hypot(vr, vt),
            wind_shear_ms=0.0, mach=speed / sound, dyn_pressure_pa=q, max_q_limit_pa=72000.0,
            atm_pressure_pa=p, heat_flux_wm2=heat, convective_heat_wm2=heat, g_load=last_load,
            mass_t=mass, stage_idx=0, stage_fuel_t=fuel, engine_count=stage.engines,
            single_engine_thrust_kn=f1, min_throttle=0.32, max_thrust_kn=f1 * stage.engines,
            isp_eff_s=stage.isp_vac * eta, nozzle_eps=stage.eps, fairing_attached=False,
            max_touchdown_speed_ms=3.5,
        )
        try:
            cmd = program(tel.copy(), mem)
            errors = check_command("booster_landing", cmd, stage.engines)
            if errors:
                raise ValueError(", ".join(errors))
            if program.total_ops > 12_000_000:
                raise VmRuntimeError("estimated 12M operation limit exceeded")
        except (VmRuntimeError, ValueError, ArithmeticError) as exc:
            status, detail = "command_error", str(exc)
            break
        engines = cmd.get("active_engines", stage.engines)
        thrust = f1 * engines * cmd["throttle"] if fuel else 0.0
        pitch = math.radians(cmd["pitch_deg"])
        last_load = (thrust + q * cda / 1000) / (mass * G0)
        peak_g = max(peak_g, last_load)
        peak_q = max(peak_q, q)
        if trace:
            rows.append({**tel, "command": cmd, "g_load": last_load})
        if q > 72000 or last_load > 14.5:
            status = "max_q" if q > 72000 else "load"
            break
        mdot = thrust / (stage.isp_vac * eta * G0)
        powered = min(DT, fuel / mdot) if mdot else 0.0
        if powered:
            accel = thrust / mass
            s = rk4(s, powered, rot, 0, 0, accel * math.sin(pitch), accel * math.cos(pitch), aero=aero)
            fuel = 0.0 if fuel <= mdot * DT else fuel - mdot * powered
        if powered < DT:
            mass = stage.dry_t + fuel
            s = rk4(s, DT - powered, rot, 0, 0, 0, 0, aero=aero)
        if not all(math.isfinite(x) for x in s):
            raise ArithmeticError(f"non-finite recovery at t={t}")

    return {
        "status": status, "detail": detail, "recovered": status in ("RTLS", "ASDS"),
        "t_s": t, "touchdown_ms": landing, "downrange_m": down, "fuel_t": fuel,
        "peak_q_pa": peak_q, "peak_g": peak_g, "trajectory": rows,
    }

def _trial(task):
    payload, seed, ascent, booster = task
    rng = random.Random(seed)
    case = Case(az=124.734, wind=rng.choice((6.22, 0, 12, 30, 45, 60)),
                target=220000, payload=payload, seed=seed)
    run = fly(ascent, case)
    if not run["summary"]["success"]:
        return "ascent_" + run["summary"]["status"], None, None
    step = separation(run, Stack(case, Dispersion()).stage)
    factors = Dispersion(rng.uniform(0.985, 1.015), rng.uniform(0.99, 1.01), 0)
    result = recover(booster, case, step, factors, trace=False)
    return result["status"], result["touchdown_ms"], result["downrange_m"]


def main():
    parser = argparse.ArgumentParser(description="Offline Jiuquan to LEO booster recovery sweep")
    parser.add_argument("--payload", type=float, nargs="+", required=True, help="tonnes per case")
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--start", type=int, default=804)
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    if any(not 0 <= t <= BLUEPRINT["cargo_capacity_t"] for t in args.payload):
        parser.error("payload outside Mk-I capacity")
    if not (1 <= args.jobs <= 32 and 1 <= args.seeds <= 10000 and 0 <= args.start <= 2**64 - args.seeds):
        parser.error("check job count, seed and sample count")
    ascent, booster = registry.get("albion-ascent"), registry.get("albion-booster")
    report = {"ascent": ascent.sha256, "booster": booster.sha256,
              "start": args.start, "seeds": args.seeds, "cases": []}
    failed = False
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for mass in args.payload:
            tasks = ((mass, i, ascent.source, booster.source)
                     for i in range(args.start, args.start + args.seeds))
            rows = list(pool.map(_trial, tasks))
            counts = Counter(status for status, _, _ in rows)
            distances = [d for _, v, d in rows if v is not None]
            failed |= counts["ASDS"] + counts["RTLS"] != args.seeds
            report["cases"].append({
                "payload_t": mass, "counts": counts,
                "max_touchdown_ms": max((v for _, v, _ in rows if v is not None), default=None),
                "downrange_m": [min(distances), max(distances)] if distances else None,
            })
    print(json.dumps(report, allow_nan=False, indent=2))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
