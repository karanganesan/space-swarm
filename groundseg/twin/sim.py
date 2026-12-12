"""White-box 0.5 s RK4 flight & Clohessy-Wiltshire docking simulator + Monte Carlo harness.

Implements /docs/physics §4 and /docs/flight-vm §2 & §4.1 faithfully for $0 local verification
of onboard flight software programs across ascent, chained/standalone booster recovery,
powered descent (Moon, Mars, microgravity asteroids), atmospheric reentry (Earth, Mars),
and 2D CW orbital docking.
"""
from __future__ import annotations

import inspect
import math
import random
from dataclasses import dataclass, field
from typing import Any, Callable

from ..astro.constants import BODIES, G0, body as body_constants
from ..fsw import registry
from ..fsw.contract import check_command
from .physics import Atmosphere, Dispersion, MIN_THROTTLE, VACUUM_ONLY, ascent_cd, nozzle_eta
from .vehicle import StageModel, VehicleModel
from .vm import VmCompileError, VmProgram, VmRuntimeError

DT = 0.5
RCS_ISP_S = 290.0

# Airless microgravity bodies from /docs/physics §4 & catalog.json (not in astro.constants.BODIES).
_MICRO_BODIES: dict[str, dict[str, Any]] = {
    "mars_phobos": {
        "id": "mars_phobos", "g0": 0.0057, "R_m": 11_267.0, "rot_vel_ms": 2.57, "temp0_k": 190.0,
        "rho0": 0.0, "H_scale_m": 0.0, "atm_top_m": 0.0, "k_sg": 0.0,
        "parking_alt_m": 5_000.0, "min_safe_peri_m": 2_250.0, "p0_pa": 0.0, "gamma_R": 250.0,
    },
    "mars_deimos": {
        "id": "mars_deimos", "g0": 0.0030, "R_m": 6_200.0, "rot_vel_ms": 0.36, "temp0_k": 195.0,
        "rho0": 0.0, "H_scale_m": 0.0, "atm_top_m": 0.0, "k_sg": 0.0,
        "parking_alt_m": 3_000.0, "min_safe_peri_m": 1_350.0, "p0_pa": 0.0, "gamma_R": 250.0,
    },
    "nea_apophis": {
        "id": "nea_apophis", "g0": 0.0001, "R_m": 185.0, "rot_vel_ms": 0.01, "temp0_k": 175.0,
        "rho0": 0.0, "H_scale_m": 0.0, "atm_top_m": 0.0, "k_sg": 0.0,
        "parking_alt_m": 500.0, "min_safe_peri_m": 225.0, "p0_pa": 0.0, "gamma_R": 250.0,
    },
    "nea_bennu": {
        "id": "nea_bennu", "g0": 0.0001, "R_m": 245.0, "rot_vel_ms": 0.05, "temp0_k": 150.0,
        "rho0": 0.0, "H_scale_m": 0.0, "atm_top_m": 0.0, "k_sg": 0.0,
        "parking_alt_m": 500.0, "min_safe_peri_m": 225.0, "p0_pa": 0.0, "gamma_R": 250.0,
    },
    "trojan_eurybates": {
        "id": "trojan_eurybates", "g0": 0.020, "R_m": 32_000.0, "rot_vel_ms": 6.0, "temp0_k": 110.0,
        "rho0": 0.0, "H_scale_m": 0.0, "atm_top_m": 0.0, "k_sg": 0.0,
        "parking_alt_m": 10_000.0, "min_safe_peri_m": 4_500.0, "p0_pa": 0.0, "gamma_R": 250.0,
    },
}
for _mb in _MICRO_BODIES.values():
    _mb["mu_m3s2"] = _mb["g0"] * (_mb["R_m"] ** 2)
    _mb["v_circ_ms"] = math.sqrt(_mb["mu_m3s2"] / (_mb["R_m"] + _mb["parking_alt_m"]))


@dataclass
class FlightResult:
    ok: bool
    phase: str
    body_id: str
    reason: str
    t_s: float
    steps: int
    alt_m: float = 0.0
    downrange_m: float = 0.0
    v_radial_ms: float = 0.0
    v_tangential_ms: float = 0.0
    v_surface_ms: float = 0.0
    apoapsis_m: float | None = None
    periapsis_m: float | None = None
    eccentricity: float | None = None
    peak_q_pa: float = 0.0
    peak_q_sin_aoa_pa: float = 0.0
    peak_g: float = 0.0
    peak_heat_wm2: float = 0.0
    touchdown_speed_ms: float | None = None
    fuel_remaining_t: float = 0.0
    ablator_remaining_t: float | None = None
    effective_slope_deg: float | None = None
    anchor_grappled: bool = False
    range_m: float | None = None
    cone_angle_deg: float | None = None
    max_ops_step: int = 0
    total_ops: int = 0
    booster_result: "FlightResult | None" = None
    s1_sep_state: dict[str, Any] | None = None
    diagnostic: str = ""
    seed: int | None = None
    disp: Dispersion | None = None

    @property
    def all_ok(self) -> bool:
        return self.ok and (self.booster_result is None or self.booster_result.ok)


@dataclass
class MonteCarloReport:
    n_seeds: int
    n_passed: int
    pass_rate: float
    worst_peak_q_pa: float
    worst_peak_q_sin_aoa_pa: float
    worst_peak_g: float
    worst_peak_heat_wm2: float
    worst_touchdown_speed_ms: float | None
    min_fuel_remaining_t: float
    max_ops_step: int
    failures: list[FlightResult] = field(default_factory=list)
    results: list[FlightResult] = field(default_factory=list)

    def summary(self) -> str:
        td = f", worst_td={self.worst_touchdown_speed_ms:.2f} m/s" if self.worst_touchdown_speed_ms is not None else ""
        return (
            f"{self.n_passed}/{self.n_seeds} ({self.pass_rate * 100:.1f}%) | "
            f"peakQ={self.worst_peak_q_pa / 1000:.1f} kPa, peakQa={self.worst_peak_q_sin_aoa_pa / 1000:.2f} kPa, "
            f"peakG={self.worst_peak_g:.2f} g, peakHeat={self.worst_peak_heat_wm2 / 1000:.1f} kW/m2"
            f"{td}, minFuel={self.min_fuel_remaining_t:.2f} t, maxOps={self.max_ops_step}"
        )


def _body_info(body_id: str) -> dict[str, Any]:
    if body_id in BODIES:
        return body_constants(body_id)
    if body_id in _MICRO_BODIES:
        return dict(_MICRO_BODIES[body_id])
    aliases = {"phobos": "mars_phobos", "deimos": "mars_deimos", "apophis": "nea_apophis", "bennu": "nea_bennu"}
    if body_id in aliases:
        return dict(_MICRO_BODIES[aliases[body_id]])
    raise KeyError(f"unknown body_id: {body_id!r}")


class _AirlessAtm:
    def __init__(self, temp0_k: float) -> None:
        self._temp = temp0_k

    def props(self, alt_m: float) -> tuple[float, float, float, float]:
        return 0.0, 0.0, self._temp, 300.0

    def wind(self, alt_m: float, synoptic: bool = True) -> float:
        return 0.0


def _make_atm(body_id: str, elevation_m: float, disp: Dispersion, live_wind_shear_ms: float) -> Atmosphere | _AirlessAtm:
    if body_id in BODIES:
        return Atmosphere(body_id, elevation_m=elevation_m, disp=disp, live_wind_shear_ms=live_wind_shear_ms)
    return _AirlessAtm(_body_info(body_id)["temp0_k"])


def _rot_vel(body: dict[str, Any], lat_deg: float, azimuth_deg: float) -> float:
    if body["id"] == "earth":
        return 465.1 * math.cos(math.radians(lat_deg)) * math.sin(math.radians(azimuth_deg))
    return float(body["rot_vel_ms"] or 0.0)


def _angle_diff(a_rad: float, b_rad: float) -> float:
    d = (a_rad - b_rad + math.pi) % (2.0 * math.pi) - math.pi
    return abs(d)


def _vis_viva(r: float, v_r: float, v_t: float, mu: float, r_body: float) -> tuple[float, float, float]:
    E = 0.5 * (v_r * v_r + v_t * v_t) - mu / r
    h = r * v_t
    e = math.sqrt(max(0.0, 1.0 + 2.0 * E * h * h / (mu * mu)))
    if E >= 0.0:
        return float("inf"), -r_body, e
    a = -mu / (2.0 * E)
    return a * (1.0 + e) - r_body, a * (1.0 - e) - r_body, e


_COMPILED_CACHE: dict[tuple[str, str], VmProgram] = {}


def _clone_vm(base: VmProgram) -> VmProgram:
    vm = object.__new__(VmProgram)
    vm.source = base.source
    vm.entry = base.entry
    vm.lint_report = base.lint_report
    vm.ops_budget = base.ops_budget
    vm.mem_budget = base.mem_budget
    vm.fn = base.fn
    vm.max_ops_seen = 0
    vm.total_ops = 0
    return vm


def _cached_vm(source: str, entry: str = "step") -> VmProgram:
    key = (source, entry)
    base = _COMPILED_CACHE.get(key)
    if base is None:
        base = VmProgram(source, entry)
        _COMPILED_CACHE[key] = base
    return _clone_vm(base)


def _resolve_program(program: Any) -> tuple[Callable[[dict, dict], dict], VmProgram | None]:
    if isinstance(program, VmProgram):
        vm = _clone_vm(program)
        return vm, vm
    if hasattr(program, "source") and hasattr(program, "entry"):
        vm = _cached_vm(program.source, program.entry)
        return vm, vm
    if isinstance(program, str):
        if "def step(" in program:
            vm = _cached_vm(program, "step")
            return vm, vm
        fsw = registry.get(program)
        vm = _cached_vm(fsw.source, fsw.entry)
        return vm, vm
    if callable(program):
        return program, None
    raise TypeError(f"unsupported program type: {type(program).__name__}")


def _vm_stats(vm: VmProgram | None) -> tuple[int, int]:
    if vm is None:
        return 0, 0
    return vm.max_ops_seen, vm.total_ops


def _rk4_step(state: tuple[float, float, float, float, float], dt: float, deriv: Callable[[tuple[float, float, float, float, float]], tuple[float, float, float, float, float]]) -> tuple[float, float, float, float, float]:
    hdt = 0.5 * dt
    dt6 = dt / 6.0
    x0, x1, x2, x3, x4 = state
    a0, a1, a2, a3, a4 = deriv(state)
    b0, b1, b2, b3, b4 = deriv((x0 + hdt * a0, x1 + hdt * a1, x2 + hdt * a2, x3 + hdt * a3, x4 + hdt * a4))
    c0, c1, c2, c3, c4 = deriv((x0 + hdt * b0, x1 + hdt * b1, x2 + hdt * b2, x3 + hdt * b3, x4 + hdt * b4))
    d0, d1, d2, d3, d4 = deriv((x0 + dt * c0, x1 + dt * c1, x2 + dt * c2, x3 + dt * c3, x4 + dt * c4))
    return (
        x0 + dt6 * (a0 + 2.0 * b0 + 2.0 * c0 + d0),
        x1 + dt6 * (a1 + 2.0 * b1 + 2.0 * c1 + d1),
        x2 + dt6 * (a2 + 2.0 * b2 + 2.0 * c2 + d2),
        x3 + dt6 * (a3 + 2.0 * b3 + 2.0 * c3 + d3),
        x4 + dt6 * (a4 + 2.0 * b4 + 2.0 * c4 + d4),
    )


# -----------------------------------------------------------------------------
# 1. Ascent (+ optional chained Stage-1 booster recovery)
# -----------------------------------------------------------------------------

def simulate_ascent(
    vehicle: VehicleModel,
    program: Any,
    *,
    body_id: str = "earth",
    elevation_m: float = 1000.0,
    lat_deg: float = 40.96,
    azimuth_deg: float = 124.73,
    target_alt_m: float = 400_000.0,
    payload_mass_t: float = 0.0,
    live_wind_shear_ms: float = 19.4,
    disp: Dispersion = Dispersion(),
    booster_program: Any = None,
    max_t_s: float = 1800.0,
    fuel_fraction: float = 1.0,
) -> FlightResult:
    body = _body_info(body_id)
    r_body = body["R_m"]
    mu = body["mu_m3s2"]
    atm_top = body["atm_top_m"]
    k_sg = body["k_sg"]
    v_rot = _rot_vel(body, lat_deg, azimuth_deg)
    atm = _make_atm(body_id, elevation_m, disp, live_wind_shear_ms)

    fn, vm = _resolve_program(program)
    mem: dict[str, Any] = {}

    if not vehicle.stages:
        return FlightResult(False, "ascent", body_id, "no_stages", 0.0, 0, diagnostic="vehicle has no stages", disp=disp)

    stage_fuels = [max(0.0, s.prop_t * fuel_fraction) for s in vehicle.stages]
    stage_idx = 0

    fairing = vehicle.fairing
    fairing_attached = fairing is not None
    fairing_mass_t = float(fairing.get("mass_t") or 0.0) if fairing else 0.0
    if fairing is not None:
        d_f = max(1.0, float(fairing.get("diameter_m") or 4.0))
        l_f = float(fairing.get("length_m") or (2.8 * d_f))
        a_ref = math.pi * (0.5 * d_f) ** 2
        fineness = l_f / d_f
        max_q_base = float(fairing.get("max_q_pa") or 52_000.0)
    else:
        a_ref = 16.0
        fineness = 2.8
        max_q_base = 52_000.0

    r = r_body
    theta = 0.0
    v_r = 0.0
    v_t = v_rot

    eff_target_alt = max(target_alt_m, atm_top + (35_000.0 if atm_top > 0.0 else 15_000.0))
    min_safe_peri = (atm_top + 35_000.0) if atm_top > 0.0 else max(5_000.0, 0.45 * body["parking_alt_m"])

    peak_q = 0.0
    peak_q_sin_aoa = 0.0
    peak_g = 0.0
    peak_heat = 0.0
    last_aoa_deg = 0.0
    last_g = 0.0
    s1_sep_state: dict[str, Any] | None = None

    n_steps = int(round(max_t_s / DT))
    t = 0.0

    def _current_dry_above_t(idx: int, fair_att: bool) -> float:
        m = sum(vehicle.stages[i].dry_t for i in range(idx, len(vehicle.stages)))
        m += sum(stage_fuels[i] for i in range(idx + 1, len(vehicle.stages)))
        m += vehicle.other_dry_t + payload_mass_t
        if fair_att:
            m += fairing_mass_t
        return m

    for step_i in range(n_steps):
        alt_m = r - r_body
        stage = vehicle.stages[stage_idx]
        fuel_t = stage_fuels[stage_idx]
        dry_above_t = _current_dry_above_t(stage_idx, fairing_attached)
        mass_t = dry_above_t + fuel_t
        rho, p_amb, _, a_sound = atm.props(alt_m)
        v_wind = atm.wind(alt_m, synoptic=True)
        v_rel_t = v_t - v_rot * (r / r_body)
        v_air_t = v_rel_t - v_wind
        v_air = math.hypot(v_r, v_air_t)
        v_surf = math.hypot(v_r, v_rel_t)
        v_orb = math.hypot(v_r, v_t)
        mach = v_air / a_sound
        q_pa = 0.5 * rho * v_air * v_air
        max_q_limit = max_q_base if (fairing_attached or fairing is None) else 14_000.0
        q_dot = 0.0 if fairing_attached else k_sg * math.sqrt(rho / 1.5) * (v_air ** 3)

        eta_p = nozzle_eta(p_amb, stage.eps)
        isp_eff = stage.isp_vac * eta_p
        f1_kn = stage.thrust_per_engine_kn * eta_p * disp.thrust
        fmax_kn = stage.engines * f1_kn

        telem = {
            "phase": "ascent",
            "body_id": body_id,
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "body_radius_m": r_body,
            "body_mu_m3_s2": mu,
            "body_g_ms2": body["g0"],
            "gravity_ms2": body["g0"],
            "local_g_ms2": mu / (r * r),
            "rot_vel_ms": v_rot,
            "escape_vel_ms": math.sqrt(2.0 * mu / r),
            "target_alt_m": target_alt_m,
            "downrange_m": theta * r_body,
            "pad_error_m": abs(theta * r_body),
            "v_radial_ms": v_r,
            "v_tangential_ms": v_t,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_air,
            "wind_shear_ms": v_wind,
            "orbital_speed_ms": v_orb,
            "speed_ms": v_orb,
            "mach": mach,
            "dyn_pressure_pa": q_pa,
            "max_q_limit_pa": max_q_limit,
            "aoa_deg": last_aoa_deg,
            "atm_pressure_pa": p_amb,
            "heat_flux_wm2": q_dot,
            "convective_heat_wm2": q_dot,
            "radiative_heat_wm2": 0.0,
            "ablator_remaining_t": 0.0,
            "g_load": last_g,
            "mass_t": mass_t,
            "stage_idx": stage_idx,
            "stage_fuel_t": fuel_t,
            "engine_count": stage.engines,
            "single_engine_thrust_kn": f1_kn,
            "min_throttle": MIN_THROTTLE,
            "max_thrust_kn": fmax_kn,
            "isp_eff_s": isp_eff,
            "nozzle_eps": stage.eps,
            "fairing_attached": fairing_attached,
        }

        try:
            cmd = fn(telem, mem)
        except (VmRuntimeError, VmCompileError, Exception) as exc:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "ascent", body_id, "vm_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_q_sin_aoa_pa=peak_q_sin_aoa, peak_g=peak_g, peak_heat_wm2=peak_heat,
                fuel_remaining_t=fuel_t, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s vm_error: {exc}", disp=disp,
            )

        errs = check_command("ascent", cmd, stage.engines)
        if errs:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "ascent", body_id, "contract_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_q_sin_aoa_pa=peak_q_sin_aoa, peak_g=peak_g, peak_heat_wm2=peak_heat,
                fuel_remaining_t=fuel_t, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s contract: {errs}", disp=disp,
            )

        if cmd.get("fairing_jettison") is True and fairing_attached:
            fairing_attached = False
            max_q_limit = 14_000.0

        if cmd.get("stage_sep") is True and stage_idx + 1 < len(vehicle.stages):
            if stage_idx == 0 and s1_sep_state is None:
                s1_sep_state = {
                    "r": r, "theta": theta, "v_r": v_r, "v_t": v_t,
                    "alt_m": alt_m, "downrange_m": theta * r_body,
                    "fuel_t": stage_fuels[0], "t_s": t, "v_rot": v_rot,
                    "elevation_m": elevation_m, "body_id": body_id,
                }
            stage_idx += 1
            stage = vehicle.stages[stage_idx]
            fuel_t = stage_fuels[stage_idx]
            dry_above_t = _current_dry_above_t(stage_idx, fairing_attached)
            mass_t = dry_above_t + fuel_t
            eta_p = nozzle_eta(p_amb, stage.eps)
            isp_eff = stage.isp_vac * eta_p
            f1_kn = stage.thrust_per_engine_kn * eta_p * disp.thrust

        raw_thr = float(cmd.get("throttle", 0.0))
        active_engines = max(1, min(stage.engines, int(cmd.get("active_engines", stage.engines))))
        pitch_deg = float(cmd.get("pitch_deg", 90.0))
        pitch_rad = math.radians(pitch_deg)
        eff_thr = min(1.0, max(MIN_THROTTLE, raw_thr)) if (raw_thr > 0.0 and fuel_t > 1e-9) else 0.0

        if eff_thr > 0.0 and stage.propellant in VACUUM_ONLY and p_amb > 1000.0:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "ascent", body_id, "rud_engine_atmospheric_block", t, step_i, alt_m, theta * r_body,
                v_r, v_t, v_surf, peak_q_pa=peak_q, peak_q_sin_aoa_pa=peak_q_sin_aoa, peak_g=peak_g,
                peak_heat_wm2=peak_heat, fuel_remaining_t=fuel_t, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s vacuum_only {stage.propellant} ignited at p_amb={p_amb:.1f} Pa", disp=disp,
            )

        # Evaluate pre-step aerodynamic/load/thermal RUD checks using commanded pitch & throttle
        fpa_rad = math.atan2(v_r, v_air_t) if v_air > 15.0 else (0.5 * math.pi)
        aoa_rad = _angle_diff(pitch_rad, fpa_rad) if v_air > 40.0 else 0.0
        last_aoa_deg = math.degrees(aoa_rad)
        q_sin_aoa = q_pa * math.sin(aoa_rad)
        q_dot = 0.0 if fairing_attached else k_sg * math.sqrt(rho / 1.5) * (v_air ** 3)

        cd_now = ascent_cd(mach, fairing_attached, fineness)
        drag_now = q_pa * cd_now * a_ref
        dr_now = -drag_now * (v_r / v_air) if v_air > 1e-6 else 0.0
        dt_now = -drag_now * (v_air_t / v_air) if v_air > 1e-6 else 0.0
        f_now = (active_engines * f1_kn * 1000.0 * eff_thr) if eff_thr > 0.0 else 0.0
        fr_now = f_now * math.sin(pitch_rad)
        ft_now = f_now * math.cos(pitch_rad)
        last_g = math.hypot(fr_now + dr_now, ft_now + dt_now) / (mass_t * 1000.0) / G0

        peak_q = max(peak_q, q_pa)
        peak_q_sin_aoa = max(peak_q_sin_aoa, q_sin_aoa)
        peak_g = max(peak_g, last_g)
        peak_heat = max(peak_heat, q_dot)

        rud_reason: str | None = None
        rud_diag = ""
        if q_pa > max_q_limit:
            rud_reason = "rud_max_q"
            rud_diag = f"t={t:.1f}s alt={alt_m:.0f}m Q={q_pa:.0f} Pa > limit {max_q_limit:.0f} Pa"
        elif q_pa > 5_000.0 and q_sin_aoa > 0.30 * max_q_limit:
            rud_reason = "rud_q_alpha"
            rud_diag = (
                f"t={t:.1f}s alt={alt_m:.0f}m Q*sin(aoa)={q_sin_aoa:.0f} Pa > "
                f"0.30*{max_q_limit:.0f} ({0.30 * max_q_limit:.0f} Pa), aoa={last_aoa_deg:.2f} deg, Q={q_pa:.0f} Pa"
            )
        elif not fairing_attached and q_dot > 280_000.0:
            rud_reason = "rud_unfaired_heat"
            rud_diag = f"t={t:.1f}s alt={alt_m:.0f}m unfaired heat={q_dot / 1000:.1f} kW/m2 > 280 kW/m2"
        elif last_g > 13.0:
            rud_reason = "rud_g_load"
            rud_diag = f"t={t:.1f}s alt={alt_m:.0f}m g_load={last_g:.2f} g > 13.0 g"

        if rud_reason is not None:
            apo, peri, ecc = _vis_viva(r, v_r, v_t, mu, r_body)
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "ascent", body_id, rud_reason, t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                apoapsis_m=apo, periapsis_m=peri, eccentricity=ecc,
                peak_q_pa=peak_q, peak_q_sin_aoa_pa=peak_q_sin_aoa, peak_g=peak_g, peak_heat_wm2=peak_heat,
                fuel_remaining_t=fuel_t, max_ops_step=max_ops, total_ops=tot_ops,
                s1_sep_state=s1_sep_state, diagnostic=rud_diag, disp=disp,
            )

        # Explicit SECO orbit insertion check (/docs/physics §4.3)
        apo, peri, ecc = _vis_viva(r, v_r, v_t, mu, r_body)
        if eff_thr < 0.01 and peri >= min_safe_peri and ecc < 0.22 and apo < 4.0 * eff_target_alt:
            booster_res = None
            if (
                booster_program is not None
                and s1_sep_state is not None
                and vehicle.stages[0].reusable
                and s1_sep_state["fuel_t"] > 0.1
            ):
                booster_res = simulate_booster_landing(
                    vehicle.stages[0],
                    booster_program,
                    init_state=s1_sep_state,
                    body_id=body_id,
                    elevation_m=elevation_m,
                    lat_deg=lat_deg,
                    azimuth_deg=azimuth_deg,
                    disp=disp,
                )
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                True, "ascent", body_id, "seco_orbit", t, step_i + 1, alt_m, theta * r_body, v_r, v_t, v_surf,
                apoapsis_m=apo, periapsis_m=peri, eccentricity=ecc,
                peak_q_pa=peak_q, peak_q_sin_aoa_pa=peak_q_sin_aoa, peak_g=peak_g, peak_heat_wm2=peak_heat,
                fuel_remaining_t=fuel_t, max_ops_step=max_ops, total_ops=tot_ops,
                booster_result=booster_res, s1_sep_state=s1_sep_state,
                diagnostic=f"SECO orbit {peri / 1000:.1f}x{apo / 1000:.1f} km (e={ecc:.4f}) at t={t:.1f}s",
                disp=disp,
            )

        # RK4 integration over DT = 0.5 s
        sin_p = math.sin(pitch_rad)
        cos_p = math.cos(pitch_rad)
        dry_above_kg = dry_above_t * 1000.0
        eng_ratio = active_engines / stage.engines
        f_vac_total_n = stage.engines * stage.thrust_per_engine_kn * 1000.0 * disp.thrust
        stage_eps = stage.eps
        stage_isp_vac = stage.isp_vac

        def _deriv(st: tuple[float, ...]) -> tuple[float, ...]:
            r_, _, vr_, vt_, mf_ = st
            alt_ = r_ - r_body
            m_kg_ = dry_above_kg + max(0.0, mf_) * 1000.0
            rho_, p_amb_, _, a_snd_ = atm.props(alt_)
            v_w_ = atm.wind(alt_, synoptic=True)
            v_at_ = vt_ - v_rot * (r_ / r_body) - v_w_
            v_a_ = math.hypot(vr_, v_at_)
            cd_ = ascent_cd(v_a_ / a_snd_, fairing_attached, fineness)
            drag_ = 0.5 * rho_ * v_a_ * v_a_ * cd_ * a_ref
            if v_a_ > 1e-6:
                d_r_ = -drag_ * (vr_ / v_a_)
                d_t_ = -drag_ * (v_at_ / v_a_)
            else:
                d_r_ = d_t_ = 0.0
            if eff_thr > 0.0 and mf_ > 1e-9:
                eta_ = nozzle_eta(p_amb_, stage_eps)
                f_n_ = f_vac_total_n * eta_ * eff_thr * eng_ratio
                f_r_ = f_n_ * sin_p
                f_t_ = f_n_ * cos_p
                dmf_ = -(f_n_ / (stage_isp_vac * eta_ * G0)) / 1000.0
            else:
                f_r_ = f_t_ = 0.0
                dmf_ = 0.0
            return (
                vr_,
                vt_ / r_ - v_rot / r_body,
                (f_r_ + d_r_) / m_kg_ - mu / (r_ * r_) + (vt_ * vt_) / r_,
                (f_t_ + d_t_) / m_kg_ - (vr_ * vt_) / r_,
                dmf_,
            )

        r, theta, v_r, v_t, mf_new = _rk4_step((r, theta, v_r, v_t, fuel_t), DT, _deriv)
        stage_fuels[stage_idx] = max(0.0, mf_new)
        t += DT

        if r < r_body:
            if t <= 2.0 and eff_thr > 0.0:
                r = r_body
                v_r = max(0.0, v_r)
            else:
                apo, peri, ecc = _vis_viva(r_body, v_r, v_t, mu, r_body)
                max_ops, tot_ops = _vm_stats(vm)
                return FlightResult(
                    False, "ascent", body_id, "rud_impact", t, step_i + 1, r - r_body, theta * r_body,
                    v_r, v_t, math.hypot(v_r, v_t - v_rot), apoapsis_m=apo, periapsis_m=peri, eccentricity=ecc,
                    peak_q_pa=peak_q, peak_q_sin_aoa_pa=peak_q_sin_aoa, peak_g=peak_g, peak_heat_wm2=peak_heat,
                    fuel_remaining_t=stage_fuels[stage_idx], max_ops_step=max_ops, total_ops=tot_ops,
                    s1_sep_state=s1_sep_state, diagnostic=f"t={t:.1f}s impacted surface (vr={v_r:.1f} m/s)", disp=disp,
                )

    apo, peri, ecc = _vis_viva(r, v_r, v_t, mu, r_body)
    max_ops, tot_ops = _vm_stats(vm)
    return FlightResult(
        False, "ascent", body_id, "timeout", t, n_steps, r - r_body, theta * r_body, v_r, v_t,
        math.hypot(v_r, v_t - v_rot * (r / r_body)), apoapsis_m=apo, periapsis_m=peri, eccentricity=ecc,
        peak_q_pa=peak_q, peak_q_sin_aoa_pa=peak_q_sin_aoa, peak_g=peak_g, peak_heat_wm2=peak_heat,
        fuel_remaining_t=stage_fuels[stage_idx], max_ops_step=max_ops, total_ops=tot_ops,
        s1_sep_state=s1_sep_state,
        diagnostic=f"timeout at t={t:.1f}s: orbit {peri / 1000:.1f}x{apo / 1000:.1f} km (e={ecc:.3f}), fuel={stage_fuels[stage_idx]:.2f}t",
        disp=disp,
    )


# -----------------------------------------------------------------------------
# 2. Booster Landing (standalone or chained from Stage-1 separation)
# -----------------------------------------------------------------------------

def simulate_booster_landing(
    stage1: StageModel,
    program: Any,
    *,
    init_state: dict[str, Any] | None = None,
    body_id: str = "earth",
    elevation_m: float = 0.0,
    lat_deg: float = 40.96,
    azimuth_deg: float = 124.73,
    disp: Dispersion = Dispersion(),
    fuel_t: float | None = None,
    max_t_s: float = 1200.0,
) -> FlightResult:
    if init_state is not None:
        body_id = str(init_state.get("body_id", body_id))
        elevation_m = float(init_state.get("elevation_m", elevation_m))

    body = _body_info(body_id)
    r_body = body["R_m"]
    mu = body["mu_m3s2"]
    k_sg = body["k_sg"]

    if not stage1.reusable:
        return FlightResult(False, "booster_landing", body_id, "not_reusable", 0.0, 0, diagnostic="stage1 reusable=False", disp=disp)

    if init_state is not None:
        v_rot = float(init_state.get("v_rot", _rot_vel(body, lat_deg, azimuth_deg)))
        r = float(init_state["r"])
        theta = float(init_state["theta"])
        v_r = float(init_state["v_r"])
        v_t = float(init_state["v_t"])
        m_fuel = float(init_state["fuel_t"] if fuel_t is None else fuel_t)
    else:
        # Standalone initial state from /docs/flight-vm §4.1
        v_rot = _rot_vel(body, lat_deg, azimuth_deg)
        r = r_body + 62_000.0
        theta = 95_000.0 / r_body
        v_r = 380.0
        v_t = v_rot + 1550.0
        m_fuel = float(0.12 * stage1.prop_t if fuel_t is None else fuel_t)

    if m_fuel <= 0.1:
        return FlightResult(
            False, "booster_landing", body_id, "insufficient_fuel", 0.0, 0, r - r_body, theta * r_body,
            v_r, v_t, math.hypot(v_r, v_t - v_rot * (r / r_body)), fuel_remaining_t=m_fuel,
            diagnostic=f"booster fuel {m_fuel:.2f} t <= 0.1 t", disp=disp,
        )

    # Zero synoptic wind term per /docs/physics §4.2
    atm = _make_atm(body_id, elevation_m, disp, live_wind_shear_ms=0.0)
    cd = 1.15
    a_ref = min(28.0, max(7.0, 6.5 + 0.045 * stage1.prop_t))

    fn, vm = _resolve_program(program)
    mem: dict[str, Any] = {}

    peak_q = 0.0
    peak_g = 0.0
    peak_heat = 0.0
    last_g = 0.0
    dry_kg = stage1.dry_t * 1000.0
    f_vac_total_n = stage1.engines * stage1.thrust_per_engine_kn * 1000.0 * disp.thrust
    stage_eps = stage1.eps
    stage_isp_vac = stage1.isp_vac

    n_steps = int(round(max_t_s / DT))
    t = 0.0

    for step_i in range(n_steps):
        alt_m = r - r_body
        mass_t = stage1.dry_t + m_fuel
        rho, p_amb, _, a_sound = atm.props(alt_m)
        v_rel_t = v_t - v_rot * (r / r_body)
        v_surf = math.hypot(v_r, v_rel_t)
        q_pa = 0.5 * rho * v_surf * v_surf
        q_dot = k_sg * math.sqrt(rho / 2.0) * (v_surf ** 3)

        eta_p = nozzle_eta(p_amb, stage_eps)
        isp_eff = stage_isp_vac * eta_p
        f1_kn = stage1.thrust_per_engine_kn * eta_p * disp.thrust
        fmax_kn = stage1.engines * f1_kn

        telem = {
            "phase": "booster_landing",
            "body_id": body_id,
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "body_radius_m": r_body,
            "body_mu_m3_s2": mu,
            "body_g_ms2": body["g0"],
            "gravity_ms2": body["g0"],
            "local_g_ms2": mu / (r * r),
            "rot_vel_ms": v_rot,
            "escape_vel_ms": math.sqrt(2.0 * mu / r),
            "target_alt_m": 0.0,
            "downrange_m": theta * r_body,
            "pad_error_m": abs(theta * r_body),
            "v_radial_ms": v_r,
            "v_tangential_ms": v_t,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_surf,
            "wind_shear_ms": 0.0,
            "orbital_speed_ms": math.hypot(v_r, v_t),
            "speed_ms": v_surf,
            "mach": v_surf / a_sound,
            "dyn_pressure_pa": q_pa,
            "max_q_limit_pa": 72_000.0,
            "aoa_deg": 0.0,
            "atm_pressure_pa": p_amb,
            "heat_flux_wm2": q_dot,
            "convective_heat_wm2": q_dot,
            "radiative_heat_wm2": 0.0,
            "ablator_remaining_t": 0.0,
            "g_load": last_g,
            "mass_t": mass_t,
            "stage_idx": 0,
            "stage_fuel_t": m_fuel,
            "engine_count": stage1.engines,
            "single_engine_thrust_kn": f1_kn,
            "min_throttle": MIN_THROTTLE,
            "max_thrust_kn": fmax_kn,
            "isp_eff_s": isp_eff,
            "nozzle_eps": stage_eps,
            "fairing_attached": False,
            "max_touchdown_speed_ms": 3.5,
        }

        try:
            cmd = fn(telem, mem)
        except (VmRuntimeError, VmCompileError, Exception) as exc:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "booster_landing", body_id, "vm_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel,
                max_ops_step=max_ops, total_ops=tot_ops, diagnostic=f"t={t:.1f}s vm_error: {exc}", disp=disp,
            )

        errs = check_command("booster_landing", cmd, stage1.engines)
        if errs:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "booster_landing", body_id, "contract_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel,
                max_ops_step=max_ops, total_ops=tot_ops, diagnostic=f"t={t:.1f}s contract: {errs}", disp=disp,
            )

        raw_thr = float(cmd.get("throttle", 0.0))
        active_engines = max(1, min(stage1.engines, int(cmd.get("active_engines", stage1.engines))))
        pitch_deg = float(cmd.get("pitch_deg", 90.0))  # neutral +90 if omitted
        pitch_rad = math.radians(pitch_deg)
        eff_thr = min(1.0, max(MIN_THROTTLE, raw_thr)) if (raw_thr > 0.0 and m_fuel > 1e-9) else 0.0

        drag_now = q_pa * cd * a_ref
        dr_now = -drag_now * (v_r / v_surf) if v_surf > 1e-6 else 0.0
        dt_now = -drag_now * (v_rel_t / v_surf) if v_surf > 1e-6 else 0.0
        f_now = (active_engines * f1_kn * 1000.0 * eff_thr) if eff_thr > 0.0 else 0.0
        fr_now = f_now * math.sin(pitch_rad)
        ft_now = f_now * math.cos(pitch_rad)
        last_g = math.hypot(fr_now + dr_now, ft_now + dt_now) / (mass_t * 1000.0) / G0

        peak_q = max(peak_q, q_pa)
        peak_g = max(peak_g, last_g)
        peak_heat = max(peak_heat, q_dot)

        if q_pa > 72_000.0:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "booster_landing", body_id, "rud_max_q", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel,
                max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s alt={alt_m:.0f}m Q={q_pa:.0f} Pa > 72000 Pa (v={v_surf:.0f} m/s)", disp=disp,
            )
        if last_g > 14.5:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "booster_landing", body_id, "rud_g_load", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel,
                max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s alt={alt_m:.0f}m g_load={last_g:.2f} g > 14.5 g", disp=disp,
            )

        sin_p = math.sin(pitch_rad)
        cos_p = math.cos(pitch_rad)
        eng_ratio = active_engines / stage1.engines

        def _deriv(st: tuple[float, ...]) -> tuple[float, ...]:
            r_, _, vr_, vt_, mf_ = st
            alt_ = r_ - r_body
            m_kg_ = dry_kg + max(0.0, mf_) * 1000.0
            rho_, p_amb_, _, _ = atm.props(alt_)
            v_rt_ = vt_ - v_rot * (r_ / r_body)
            v_s_ = math.hypot(vr_, v_rt_)
            drag_ = 0.5 * rho_ * v_s_ * v_s_ * cd * a_ref
            if v_s_ > 1e-6:
                d_r_ = -drag_ * (vr_ / v_s_)
                d_t_ = -drag_ * (v_rt_ / v_s_)
            else:
                d_r_ = d_t_ = 0.0
            if eff_thr > 0.0 and mf_ > 1e-9:
                eta_ = nozzle_eta(p_amb_, stage_eps)
                f_n_ = f_vac_total_n * eta_ * eff_thr * eng_ratio
                f_r_ = f_n_ * sin_p
                f_t_ = f_n_ * cos_p
                dmf_ = -(f_n_ / (stage_isp_vac * eta_ * G0)) / 1000.0
            else:
                f_r_ = f_t_ = 0.0
                dmf_ = 0.0
            return (
                vr_,
                vt_ / r_ - v_rot / r_body,
                (f_r_ + d_r_) / m_kg_ - mu / (r_ * r_) + (vt_ * vt_) / r_,
                (f_t_ + d_t_) / m_kg_ - (vr_ * vt_) / r_,
                dmf_,
            )

        prev_alt = alt_m
        prev_vr, prev_vrel, prev_dr = v_r, v_rel_t, theta * r_body
        r, theta, v_r, v_t, mf_new = _rk4_step((r, theta, v_r, v_t, m_fuel), DT, _deriv)
        m_fuel = max(0.0, mf_new)
        t += DT

        new_alt = r - r_body
        if new_alt <= 0.0:
            frac = prev_alt / max(1e-9, prev_alt - new_alt) if prev_alt > 0.0 else 1.0
            frac = min(1.0, max(0.0, frac))
            new_vrel = v_t - v_rot * (r / r_body)
            vr_td = prev_vr + frac * (v_r - prev_vr)
            vh_td = prev_vrel + frac * (new_vrel - prev_vrel)
            v_td = math.hypot(vr_td, vh_td)
            dr_td = prev_dr + frac * (theta * r_body - prev_dr)
            max_ops, tot_ops = _vm_stats(vm)

            if v_td > 3.5:
                return FlightResult(
                    False, "booster_landing", body_id, "rud_hard_touchdown", t, step_i + 1, 0.0, dr_td,
                    vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat,
                    touchdown_speed_ms=v_td, fuel_remaining_t=m_fuel, max_ops_step=max_ops, total_ops=tot_ops,
                    diagnostic=f"t={t:.1f}s hard touchdown v={v_td:.2f} m/s (vr={vr_td:.2f}, vh={vh_td:.2f}) > 3.5 m/s, fuel={m_fuel:.2f}t",
                    disp=disp,
                )
            if abs(dr_td) <= 1_500.0:
                zone = "touchdown_rtls"
            elif 20_000.0 <= dr_td <= 680_000.0:
                zone = "touchdown_asds"
            else:
                return FlightResult(
                    False, "booster_landing", body_id, "out_of_corridor", t, step_i + 1, 0.0, dr_td,
                    vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat,
                    touchdown_speed_ms=v_td, fuel_remaining_t=m_fuel, max_ops_step=max_ops, total_ops=tot_ops,
                    diagnostic=f"t={t:.1f}s downrange={dr_td / 1000:.1f} km outside RTLS (<=1.5) & ASDS [20..680]",
                    disp=disp,
                )
            return FlightResult(
                True, "booster_landing", body_id, zone, t, step_i + 1, 0.0, dr_td,
                vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat,
                touchdown_speed_ms=v_td, fuel_remaining_t=m_fuel, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"{zone} v={v_td:.2f} m/s dr={dr_td / 1000:.1f} km fuel={m_fuel:.2f}t peakQ={peak_q / 1000:.1f} kPa",
                disp=disp,
            )

    max_ops, tot_ops = _vm_stats(vm)
    return FlightResult(
        False, "booster_landing", body_id, "timeout", t, n_steps, r - r_body, theta * r_body,
        v_r, v_t, math.hypot(v_r, v_t - v_rot * (r / r_body)), peak_q_pa=peak_q, peak_g=peak_g,
        peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel, max_ops_step=max_ops, total_ops=tot_ops,
        diagnostic=f"timeout at t={t:.1f}s alt={r - r_body:.0f}m vr={v_r:.1f} m/s", disp=disp,
    )


# -----------------------------------------------------------------------------
# 3. Powered Descent (Moon, Mars, microgravity asteroids)
# -----------------------------------------------------------------------------

def simulate_powered_descent(
    vehicle: VehicleModel,
    program: Any,
    *,
    body_id: str = "moon",
    terrain_slope_deg: float = 12.0,
    boulder_hazard: float = 0.1,
    disp: Dispersion = Dispersion(),
    init_alt_m: float | None = None,
    init_vr_ms: float | None = None,
    init_vh_ms: float | None = None,
    payload_mass_t: float = 0.0,
    fuel_fraction: float = 1.0,
    max_t_s: float = 2400.0,
) -> FlightResult:
    body = _body_info(body_id)
    r_body = body["R_m"]
    mu = body["mu_m3s2"]
    g0_body = body["g0"]
    v_rot = float(body["rot_vel_ms"] or 0.0)
    micro = g0_body < 0.05
    v_esc_surf = math.sqrt(2.0 * mu / r_body)
    max_td_speed = min(4.5, max(1.2, 0.45 * v_esc_surf)) if micro else 7.5

    if not vehicle.stages:
        return FlightResult(False, "powered_descent", body_id, "no_stages", 0.0, 0, diagnostic="no stages", disp=disp)

    stage = vehicle.stages[-1]
    m_fuel = max(0.0, stage.prop_t * fuel_fraction)
    dry_t = stage.dry_t + vehicle.other_dry_t + payload_mass_t
    dry_kg = dry_t * 1000.0

    if init_alt_m is None:
        if micro:
            init_alt_m = 250.0
        elif body["rho0"] > 0.0:
            init_alt_m = 4_000.0
        elif body_id == "moon":
            init_alt_m = 15_000.0
        else:
            init_alt_m = min(15_000.0, 0.3 * body["parking_alt_m"])
    if init_vr_ms is None:
        if micro:
            init_vr_ms = -2.0
        elif body["rho0"] > 0.0:
            init_vr_ms = -80.0
        else:
            init_vr_ms = -20.0
    if init_vh_ms is None:
        if micro:
            init_vh_ms = min(4.0, 0.5 * v_esc_surf)
        elif body["rho0"] > 0.0:
            init_vh_ms = 150.0
        elif body_id == "moon":
            init_vh_ms = 1500.0
        else:
            init_vh_ms = 0.85 * body["v_circ_ms"]

    r = r_body + init_alt_m
    theta = 0.0
    v_r = float(init_vr_ms)
    v_t = v_rot * (r / r_body) + float(init_vh_ms)

    atm = _make_atm(body_id, 0.0, disp, live_wind_shear_ms=0.0)
    cd = 1.15
    a_ref = 12.0
    if vehicle.heatshield and float(vehicle.heatshield.get("diameter_m") or 0.0) > 0.0:
        d_s = float(vehicle.heatshield["diameter_m"])
        a_ref = math.pi * (0.5 * d_s) ** 2

    fn, vm = _resolve_program(program)
    mem: dict[str, Any] = {}

    eff_slope = float(terrain_slope_deg)
    eff_boulder = float(boulder_hazard)
    divert_dist_m = 0.0
    anchor_armed = False

    peak_q = 0.0
    peak_g = 0.0
    last_g = 0.0
    f_vac_total_n = stage.engines * stage.thrust_per_engine_kn * 1000.0 * disp.thrust
    stage_eps = stage.eps
    stage_isp_vac = stage.isp_vac

    n_steps = int(round(max_t_s / DT))
    t = 0.0

    for step_i in range(n_steps):
        alt_m = r - r_body
        mass_t = dry_t + m_fuel
        rho, p_amb, _, a_sound = atm.props(alt_m)
        v_wind = atm.wind(alt_m, synoptic=False)
        v_rel_t = v_t - v_rot * (r / r_body)
        v_air_t = v_rel_t - v_wind
        v_surf = math.hypot(v_r, v_rel_t)
        v_air = math.hypot(v_r, v_air_t)
        q_pa = 0.5 * rho * v_air * v_air

        eta_p = nozzle_eta(p_amb, stage_eps)
        isp_eff = stage_isp_vac * eta_p
        f1_kn = stage.thrust_per_engine_kn * eta_p * disp.thrust
        fmax_kn = stage.engines * f1_kn

        telem = {
            "phase": "powered_descent",
            "body_id": body_id,
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "body_radius_m": r_body,
            "body_mu_m3_s2": mu,
            "body_g_ms2": g0_body,
            "gravity_ms2": g0_body,
            "local_g_ms2": mu / (r * r),
            "rot_vel_ms": v_rot,
            "escape_vel_ms": math.sqrt(2.0 * mu / r),
            "target_alt_m": 0.0,
            "downrange_m": theta * r_body,
            "pad_error_m": abs(theta * r_body),
            "v_radial_ms": v_r,
            "v_tangential_ms": v_t,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_air,
            "wind_shear_ms": v_wind,
            "orbital_speed_ms": math.hypot(v_r, v_t),
            "speed_ms": v_surf,
            "mach": v_air / a_sound,
            "dyn_pressure_pa": q_pa,
            "max_q_limit_pa": 72_000.0,
            "aoa_deg": 0.0,
            "atm_pressure_pa": p_amb,
            "heat_flux_wm2": 0.0,
            "convective_heat_wm2": 0.0,
            "radiative_heat_wm2": 0.0,
            "ablator_remaining_t": 0.0,
            "g_load": last_g,
            "mass_t": mass_t,
            "stage_idx": len(vehicle.stages) - 1,
            "stage_fuel_t": m_fuel,
            "engine_count": stage.engines,
            "single_engine_thrust_kn": f1_kn,
            "min_throttle": MIN_THROTTLE,
            "max_thrust_kn": fmax_kn,
            "isp_eff_s": isp_eff,
            "nozzle_eps": stage_eps,
            "fairing_attached": False,
            "max_touchdown_speed_ms": max_td_speed,
            "terrain_slope_deg": eff_slope,
            "boulder_hazard": eff_boulder,
            "anchor_required_above_ms": 0.1 if micro else 999.0,
            "anchor_grapple_armed": anchor_armed,
        }

        try:
            cmd = fn(telem, mem)
        except (VmRuntimeError, VmCompileError, Exception) as exc:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "powered_descent", body_id, "vm_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope,
                anchor_grappled=anchor_armed, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s vm_error: {exc}", disp=disp,
            )

        errs = check_command("powered_descent", cmd, stage.engines)
        if errs:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "powered_descent", body_id, "contract_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope,
                anchor_grappled=anchor_armed, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s contract: {errs}", disp=disp,
            )

        raw_thr = float(cmd.get("throttle", 0.0))
        active_engines = max(1, min(stage.engines, int(cmd.get("active_engines", stage.engines))))
        pitch_deg = float(cmd.get("pitch_deg", 90.0))
        pitch_rad = math.radians(pitch_deg)
        eff_thr = min(1.0, max(MIN_THROTTLE, raw_thr)) if (raw_thr > 0.0 and m_fuel > 1e-9) else 0.0

        # Divert & microgravity grapple handling (/docs/physics §4.3)
        divert_cmd = min(12.0, max(0.0, float(cmd.get("divert_cmd_ms", 0.0))))
        if alt_m < 800.0 and divert_cmd > 0.0 and m_fuel > 1e-6:
            divert_dist_m += divert_cmd * DT
            eff_slope = max(0.0, float(terrain_slope_deg) - 0.12 * divert_dist_m)
            eff_boulder = max(0.0, float(boulder_hazard) - 0.002 * divert_dist_m)
        if alt_m < 40.0 and cmd.get("anchor_grapple") is True:
            anchor_armed = True

        drag_now = q_pa * cd * a_ref
        dr_now = -drag_now * (v_r / v_air) if v_air > 1e-6 else 0.0
        dt_now = -drag_now * (v_air_t / v_air) if v_air > 1e-6 else 0.0
        f_now = (active_engines * f1_kn * 1000.0 * eff_thr) if eff_thr > 0.0 else 0.0
        fr_now = f_now * math.sin(pitch_rad)
        ft_now = f_now * math.cos(pitch_rad)
        last_g = math.hypot(fr_now + dr_now, ft_now + dt_now) / (mass_t * 1000.0) / G0

        peak_q = max(peak_q, q_pa)
        peak_g = max(peak_g, last_g)

        if last_g > 14.5:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "powered_descent", body_id, "rud_g_load", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope,
                anchor_grappled=anchor_armed, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s alt={alt_m:.0f}m g_load={last_g:.2f} g > 14.5 g", disp=disp,
            )

        sin_p = math.sin(pitch_rad)
        cos_p = math.cos(pitch_rad)
        eng_ratio = active_engines / stage.engines

        def _deriv(st: tuple[float, ...]) -> tuple[float, ...]:
            r_, _, vr_, vt_, mf_ = st
            alt_ = r_ - r_body
            m_kg_ = dry_kg + max(0.0, mf_) * 1000.0
            rho_, p_amb_, _, _ = atm.props(alt_)
            v_w_ = atm.wind(alt_, synoptic=False)
            v_at_ = vt_ - v_rot * (r_ / r_body) - v_w_
            v_a_ = math.hypot(vr_, v_at_)
            drag_ = 0.5 * rho_ * v_a_ * v_a_ * cd * a_ref
            if v_a_ > 1e-6:
                d_r_ = -drag_ * (vr_ / v_a_)
                d_t_ = -drag_ * (v_at_ / v_a_)
            else:
                d_r_ = d_t_ = 0.0
            if eff_thr > 0.0 and mf_ > 1e-9:
                eta_ = nozzle_eta(p_amb_, stage_eps)
                f_n_ = f_vac_total_n * eta_ * eff_thr * eng_ratio
                f_r_ = f_n_ * sin_p
                f_t_ = f_n_ * cos_p
                dmf_ = -(f_n_ / (stage_isp_vac * eta_ * G0)) / 1000.0
            else:
                f_r_ = f_t_ = 0.0
                dmf_ = 0.0
            return (
                vr_,
                vt_ / r_ - v_rot / r_body,
                (f_r_ + d_r_) / m_kg_ - mu / (r_ * r_) + (vt_ * vt_) / r_,
                (f_t_ + d_t_) / m_kg_ - (vr_ * vt_) / r_,
                dmf_,
            )

        prev_alt = alt_m
        prev_vr, prev_vrel, prev_dr = v_r, v_rel_t, theta * r_body
        r, theta, v_r, v_t, mf_new = _rk4_step((r, theta, v_r, v_t, m_fuel), DT, _deriv)
        m_fuel = max(0.0, mf_new)
        t += DT

        new_alt = r - r_body
        if new_alt <= 0.0:
            frac = prev_alt / max(1e-9, prev_alt - new_alt) if prev_alt > 0.0 else 1.0
            frac = min(1.0, max(0.0, frac))
            new_vrel = v_t - v_rot * (r / r_body)
            vr_td = prev_vr + frac * (v_r - prev_vr)
            vh_td = prev_vrel + frac * (new_vrel - prev_vrel)
            v_td = math.hypot(vr_td, vh_td)
            dr_td = prev_dr + frac * (theta * r_body - prev_dr)
            max_ops, tot_ops = _vm_stats(vm)

            if v_td > max_td_speed:
                return FlightResult(
                    False, "powered_descent", body_id, "rud_hard_touchdown", t, step_i + 1, 0.0, dr_td,
                    vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, touchdown_speed_ms=v_td,
                    fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope, anchor_grappled=anchor_armed,
                    max_ops_step=max_ops, total_ops=tot_ops,
                    diagnostic=f"t={t:.1f}s hard touchdown v={v_td:.2f} m/s (vr={vr_td:.2f}, vh={vh_td:.2f}) > {max_td_speed:.2f} m/s, fuel={m_fuel:.2f}t",
                    disp=disp,
                )
            if eff_slope > 28.0:
                return FlightResult(
                    False, "powered_descent", body_id, "rud_terrain_slope", t, step_i + 1, 0.0, dr_td,
                    vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, touchdown_speed_ms=v_td,
                    fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope, anchor_grappled=anchor_armed,
                    max_ops_step=max_ops, total_ops=tot_ops,
                    diagnostic=f"t={t:.1f}s effective terrain slope {eff_slope:.1f} deg > 28.0 deg", disp=disp,
                )
            if micro and not anchor_armed:
                return FlightResult(
                    False, "powered_descent", body_id, "rud_no_anchor_grapple", t, step_i + 1, 0.0, dr_td,
                    vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, touchdown_speed_ms=v_td,
                    fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope, anchor_grappled=anchor_armed,
                    max_ops_step=max_ops, total_ops=tot_ops,
                    diagnostic=f"t={t:.1f}s microgravity touchdown without anchor_grapple below 40 m", disp=disp,
                )
            return FlightResult(
                True, "powered_descent", body_id, "touchdown", t, step_i + 1, 0.0, dr_td,
                vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, touchdown_speed_ms=v_td,
                fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope, anchor_grappled=anchor_armed,
                max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"touchdown v={v_td:.2f} m/s slope={eff_slope:.1f} deg fuel={m_fuel:.2f}t grapple={anchor_armed}",
                disp=disp,
            )

    max_ops, tot_ops = _vm_stats(vm)
    return FlightResult(
        False, "powered_descent", body_id, "timeout", t, n_steps, r - r_body, theta * r_body,
        v_r, v_t, math.hypot(v_r, v_t - v_rot * (r / r_body)), peak_q_pa=peak_q, peak_g=peak_g,
        fuel_remaining_t=m_fuel, effective_slope_deg=eff_slope, anchor_grappled=anchor_armed,
        max_ops_step=max_ops, total_ops=tot_ops,
        diagnostic=f"timeout at t={t:.1f}s alt={r - r_body:.0f}m vr={v_r:.1f} vh={v_t - v_rot * (r / r_body):.1f}",
        disp=disp,
    )


# -----------------------------------------------------------------------------
# 4. Atmospheric Reentry (Earth, Mars, Venus)
# -----------------------------------------------------------------------------

def simulate_reentry(
    vehicle: VehicleModel,
    program: Any,
    *,
    body_id: str = "earth",
    entry_speed_ms: float | None = None,
    entry_fpa_deg: float = -3.5,
    disp: Dispersion = Dispersion(),
    payload_mass_t: float = 0.0,
    fuel_fraction: float = 1.0,
    max_t_s: float = 3600.0,
) -> FlightResult:
    body = _body_info(body_id)
    r_body = body["R_m"]
    mu = body["mu_m3s2"]
    atm_top = body["atm_top_m"]
    k_sg = body["k_sg"]
    v_rot = _rot_vel(body, lat_deg=28.5, azimuth_deg=90.0)

    if atm_top <= 0.0 or body["rho0"] <= 0.0:
        return FlightResult(False, "atmospheric_reentry", body_id, "no_atmosphere", 0.0, 0, diagnostic=f"{body_id} is airless", disp=disp)

    hs = vehicle.heatshield or {}
    d_shield = max(1.0, float(hs.get("diameter_m") or 4.0))
    l_over_d_max = float(hs.get("lift_to_drag") or 0.30)
    ablator_t = float(hs.get("ablator_mass_t") or 1.5)
    has_chutes = bool(hs.get("has_chutes", True))
    r_n = max(0.5, 0.45 * d_shield)
    a_s = math.pi * (0.5 * d_shield) ** 2

    # Parachutes land <= 14.0 t on Earth/Venus and 0.0 t on Mars CO2 (/docs/physics §4.3)
    chute_max_mass_t = 14.0 if (has_chutes and body["rho0"] >= 0.5) else 0.0
    chutes_deployed = False
    drogue_deployed = False
    main_deploy_t: float | None = None
    drogue_cda = 55.0
    main_cda = 4200.0  # terminal velocity ~7.3 m/s at 14 t on Earth sea level, >10 m/s above 25 t

    stage = vehicle.stages[-1] if vehicle.stages else None
    m_fuel = max(0.0, stage.prop_t * fuel_fraction) if stage is not None else 0.0
    dry_t = (stage.dry_t if stage is not None else 0.0) + vehicle.other_dry_t + payload_mass_t
    dry_kg = dry_t * 1000.0
    n_eng = stage.engines if stage is not None else 1
    f1_vac_kn = stage.thrust_per_engine_kn if stage is not None else 0.0
    stage_eps = stage.eps if stage is not None else 16.0
    stage_isp_vac = stage.isp_vac if stage is not None else 320.0

    v_entry = float(entry_speed_ms) if entry_speed_ms is not None else 1.03 * body["v_circ_ms"]
    fpa_rad = math.radians(entry_fpa_deg)
    r = r_body + atm_top
    theta = 0.0
    v_r = v_entry * math.sin(fpa_rad)
    v_t = v_entry * math.cos(fpa_rad)

    atm = _make_atm(body_id, 0.0, disp, live_wind_shear_ms=0.0)
    fn, vm = _resolve_program(program)
    mem: dict[str, Any] = {}

    peak_q = 0.0
    peak_g = 0.0
    peak_heat = 0.0
    last_g = 0.0

    n_steps = int(round(max_t_s / DT))
    t = 0.0

    for step_i in range(n_steps):
        alt_m = r - r_body
        mass_t = dry_t + m_fuel
        rho, p_amb, _, a_sound = atm.props(alt_m)
        v_wind = atm.wind(alt_m, synoptic=False)
        v_rel_t = v_t - v_rot * (r / r_body)
        v_air_t = v_rel_t - v_wind
        v_surf = math.hypot(v_r, v_rel_t)
        v_air = math.hypot(v_r, v_air_t)
        q_pa = 0.5 * rho * v_air * v_air

        if chute_max_mass_t > 0.0:
            if not drogue_deployed and alt_m < 8_000.0 and v_air < 240.0:
                drogue_deployed = True
            if drogue_deployed and not chutes_deployed and alt_m < 3_000.0 and v_air < 95.0:
                chutes_deployed = True
                main_deploy_t = t

        if chutes_deployed and main_deploy_t is not None:
            # Reefed main-chute inflation ramp over 10 s (realistic Apollo/Dragon opening shock < 4 g)
            frac_open = min(1.0, max(0.0, (t - main_deploy_t) / 10.0))
            cur_chute_cda = drogue_cda + (main_cda - drogue_cda) * (frac_open ** 3)
        elif drogue_deployed:
            cur_chute_cda = drogue_cda
        else:
            cur_chute_cda = 0.0

        q_conv = k_sg * math.sqrt(rho / r_n) * (v_air ** 3) if rho > 0.0 else 0.0
        if v_air > 9_500.0 and rho > 0.0:
            q_rad = 1.6e4 * ((rho / 0.002) ** 1.2) * (((v_air - 8_500.0) / 1_800.0) ** 5) * min(4.0, r_n)
        else:
            q_rad = 0.0
        q_dot = q_conv + q_rad

        if q_dot > 140_000.0:
            dm_abl_kg_s = ((q_dot - 140_000.0) * a_s) / 1.8e7
            ablator_t = max(0.0, ablator_t - (dm_abl_kg_s * DT) / 1000.0)

        peak_q = max(peak_q, q_pa)
        peak_heat = max(peak_heat, q_dot)

        if ablator_t <= 0.0 and q_dot > 220_000.0:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "atmospheric_reentry", body_id, "rud_ablator_burnthrough", t, step_i, alt_m, theta * r_body,
                v_r, v_t, v_surf, peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat,
                fuel_remaining_t=m_fuel, ablator_remaining_t=0.0, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s alt={alt_m:.0f}m ablator exhausted at heat={q_dot / 1000:.1f} kW/m2", disp=disp,
            )

        eta_p = nozzle_eta(p_amb, stage_eps) if stage is not None else 1.0
        isp_eff = stage_isp_vac * eta_p
        f1_kn = f1_vac_kn * eta_p * disp.thrust
        fmax_kn = n_eng * f1_kn

        telem = {
            "phase": "atmospheric_reentry",
            "body_id": body_id,
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "body_radius_m": r_body,
            "body_mu_m3_s2": mu,
            "body_g_ms2": body["g0"],
            "gravity_ms2": body["g0"],
            "local_g_ms2": mu / (r * r),
            "rot_vel_ms": v_rot,
            "escape_vel_ms": math.sqrt(2.0 * mu / r),
            "target_alt_m": 0.0,
            "downrange_m": theta * r_body,
            "pad_error_m": abs(theta * r_body),
            "v_radial_ms": v_r,
            "v_tangential_ms": v_t,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_air,
            "wind_shear_ms": v_wind,
            "orbital_speed_ms": math.hypot(v_r, v_t),
            "speed_ms": v_surf,
            "mach": v_air / a_sound,
            "dyn_pressure_pa": q_pa,
            "max_q_limit_pa": 120_000.0,
            "aoa_deg": 0.0,
            "atm_pressure_pa": p_amb,
            "heat_flux_wm2": q_dot,
            "convective_heat_wm2": q_conv,
            "radiative_heat_wm2": q_rad,
            "ablator_remaining_t": ablator_t,
            "g_load": last_g,
            "mass_t": mass_t,
            "stage_idx": max(0, len(vehicle.stages) - 1),
            "stage_fuel_t": m_fuel,
            "engine_count": n_eng,
            "single_engine_thrust_kn": f1_kn,
            "min_throttle": MIN_THROTTLE,
            "max_thrust_kn": fmax_kn,
            "isp_eff_s": isp_eff,
            "nozzle_eps": stage_eps,
            "fairing_attached": False,
            "max_touchdown_speed_ms": 8.0,
            "chutes_deployed": chutes_deployed,
            "chute_max_mass_t": chute_max_mass_t,
        }

        try:
            cmd = fn(telem, mem)
        except (VmRuntimeError, VmCompileError, Exception) as exc:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "atmospheric_reentry", body_id, "vm_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel,
                ablator_remaining_t=ablator_t, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s vm_error: {exc}", disp=disp,
            )

        errs = check_command("atmospheric_reentry", cmd, n_eng)
        if errs:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "atmospheric_reentry", body_id, "contract_error", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel,
                ablator_remaining_t=ablator_t, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s contract: {errs}", disp=disp,
            )

        aoa_cmd = min(30.0, max(-30.0, float(cmd.get("aoa_cmd_deg", 0.0))))
        bank_deg = min(180.0, max(-180.0, float(cmd.get("bank_deg", 0.0))))
        raw_thr = float(cmd.get("throttle", 0.0))
        active_engines = max(1, min(n_eng, int(cmd.get("active_engines", n_eng))))
        eff_thr = min(1.0, max(MIN_THROTTLE, raw_thr)) if (raw_thr > 0.0 and m_fuel > 1e-9 and f1_vac_kn > 0.0) else 0.0

        cd_belly = 1.35 + 0.95 * (abs(aoa_cmd) / 30.0)
        cos_bank = math.cos(math.radians(bank_deg))
        lift_factor = 0.0 if chutes_deployed else (l_over_d_max * (aoa_cmd / 30.0) * cos_bank)
        eng_ratio = active_engines / n_eng
        f_vac_total_n = n_eng * f1_vac_kn * 1000.0 * disp.thrust

        def _forces(r_: float, vr_: float, vt_: float, mf_: float) -> tuple[float, float, float]:
            alt_ = r_ - r_body
            rho_, p_amb_, _, _ = atm.props(alt_)
            v_w_ = atm.wind(alt_, synoptic=False)
            v_rt_ = vt_ - v_rot * (r_ / r_body)
            v_at_ = v_rt_ - v_w_
            v_a_ = math.hypot(vr_, v_at_)
            v_s_ = math.hypot(vr_, v_rt_)
            q_ = 0.5 * rho_ * v_a_ * v_a_
            d_body = q_ * cd_belly * a_s
            d_chute = q_ * cur_chute_cda if cur_chute_cda > 0.0 else 0.0
            d_tot = d_body + d_chute
            if v_a_ > 1e-6:
                dr_ = -d_tot * (vr_ / v_a_)
                dt_ = -d_tot * (v_at_ / v_a_)
                l_vert = d_body * lift_factor
                sgn_t = 1.0 if v_at_ >= 0.0 else -1.0
                lr_ = l_vert * (abs(v_at_) / v_a_)
                lt_ = l_vert * (-vr_ * sgn_t / v_a_)
            else:
                dr_ = dt_ = lr_ = lt_ = 0.0

            if eff_thr > 0.0 and mf_ > 1e-9:
                eta_ = nozzle_eta(p_amb_, stage_eps)
                f_n_ = f_vac_total_n * eta_ * eff_thr * eng_ratio
                if v_s_ > 0.5:
                    fr_ = -f_n_ * (vr_ / v_s_)
                    ft_ = -f_n_ * (v_rt_ / v_s_)
                else:
                    fr_ = f_n_
                    ft_ = 0.0
                dmf_ = -(f_n_ / (stage_isp_vac * eta_ * G0)) / 1000.0
            else:
                fr_ = ft_ = 0.0
                dmf_ = 0.0
            return fr_ + dr_ + lr_, ft_ + dt_ + lt_, dmf_

        ar_tot, at_tot, _ = _forces(r, v_r, v_t, m_fuel)
        last_g = math.hypot(ar_tot, at_tot) / (mass_t * 1000.0) / G0
        peak_g = max(peak_g, last_g)

        if last_g > 14.5:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "atmospheric_reentry", body_id, "rud_g_load", t, step_i, alt_m, theta * r_body, v_r, v_t, v_surf,
                peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel,
                ablator_remaining_t=ablator_t, max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s alt={alt_m:.0f}m g_load={last_g:.2f} g > 14.5 g", disp=disp,
            )

        def _deriv(st: tuple[float, ...]) -> tuple[float, ...]:
            r_, _, vr_, vt_, mf_ = st
            m_kg_ = dry_kg + max(0.0, mf_) * 1000.0
            fr_all, ft_all, dmf_ = _forces(r_, vr_, vt_, mf_)
            return (
                vr_,
                vt_ / r_ - v_rot / r_body,
                fr_all / m_kg_ - mu / (r_ * r_) + (vt_ * vt_) / r_,
                ft_all / m_kg_ - (vr_ * vt_) / r_,
                dmf_,
            )

        prev_alt = alt_m
        prev_vr, prev_vrel, prev_dr = v_r, v_rel_t, theta * r_body
        r, theta, v_r, v_t, mf_new = _rk4_step((r, theta, v_r, v_t, m_fuel), DT, _deriv)
        m_fuel = max(0.0, mf_new)
        t += DT

        new_alt = r - r_body
        if new_alt > atm_top + 60_000.0 and v_r > 0.0:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "atmospheric_reentry", body_id, "skip_out", t, step_i + 1, new_alt, theta * r_body,
                v_r, v_t, math.hypot(v_r, v_t - v_rot * (r / r_body)), peak_q_pa=peak_q, peak_g=peak_g,
                peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel, ablator_remaining_t=ablator_t,
                max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"t={t:.1f}s skipped out of atmosphere (alt={new_alt / 1000:.1f} km, vr={v_r:.1f} m/s)",
                disp=disp,
            )

        if new_alt <= 0.0:
            frac = prev_alt / max(1e-9, prev_alt - new_alt) if prev_alt > 0.0 else 1.0
            frac = min(1.0, max(0.0, frac))
            new_vrel = v_t - v_rot * (r / r_body)
            vr_td = prev_vr + frac * (v_r - prev_vr)
            vh_td = prev_vrel + frac * (new_vrel - prev_vrel)
            v_td = math.hypot(vr_td, vh_td)
            dr_td = prev_dr + frac * (theta * r_body - prev_dr)
            max_ops, tot_ops = _vm_stats(vm)

            if v_td > 8.0:
                return FlightResult(
                    False, "atmospheric_reentry", body_id, "rud_hard_touchdown", t, step_i + 1, 0.0, dr_td,
                    vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat,
                    touchdown_speed_ms=v_td, fuel_remaining_t=m_fuel, ablator_remaining_t=ablator_t,
                    max_ops_step=max_ops, total_ops=tot_ops,
                    diagnostic=f"t={t:.1f}s hard touchdown v={v_td:.2f} m/s (vr={vr_td:.2f}, vh={vh_td:.2f}) > 8.0 m/s, fuel={m_fuel:.2f}t, chutes={chutes_deployed}",
                    disp=disp,
                )
            return FlightResult(
                True, "atmospheric_reentry", body_id, "touchdown", t, step_i + 1, 0.0, dr_td,
                vr_td, v_t, v_td, peak_q_pa=peak_q, peak_g=peak_g, peak_heat_wm2=peak_heat,
                touchdown_speed_ms=v_td, fuel_remaining_t=m_fuel, ablator_remaining_t=ablator_t,
                max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"touchdown v={v_td:.2f} m/s peakG={peak_g:.2f} g peakHeat={peak_heat / 1000:.0f} kW/m2 abl={ablator_t:.2f}t fuel={m_fuel:.2f}t",
                disp=disp,
            )

    max_ops, tot_ops = _vm_stats(vm)
    return FlightResult(
        False, "atmospheric_reentry", body_id, "timeout", t, n_steps, r - r_body, theta * r_body,
        v_r, v_t, math.hypot(v_r, v_t - v_rot * (r / r_body)), peak_q_pa=peak_q, peak_g=peak_g,
        peak_heat_wm2=peak_heat, fuel_remaining_t=m_fuel, ablator_remaining_t=ablator_t,
        max_ops_step=max_ops, total_ops=tot_ops,
        diagnostic=f"timeout at t={t:.1f}s alt={r - r_body:.0f}m v={math.hypot(v_r, v_t - v_rot * (r / r_body)):.1f} m/s",
        disp=disp,
    )


# -----------------------------------------------------------------------------
# 5. Clohessy-Wiltshire Orbital Docking
# -----------------------------------------------------------------------------

def simulate_docking(
    program: Any,
    *,
    init_x_m: float = 120.0,
    init_y_m: float = -250.0,
    init_vx_ms: float = 0.2,
    init_vy_ms: float = 0.1,
    mean_motion_rad_s: float = 0.00113,
    max_rcs_accel_ms2: float = 0.45,
    rcs_fuel_t: float = 1.0,
    vehicle_mass_t: float = 15.0,
    max_t_s: float = 900.0,
    disp: Dispersion = Dispersion(),
) -> FlightResult:
    fn, vm = _resolve_program(program)
    mem: dict[str, Any] = {}

    x = float(init_x_m)
    y = float(init_y_m)
    vx = float(init_vx_ms)
    vy = float(init_vy_ms)
    fuel = float(rcs_fuel_t)
    n = float(mean_motion_rad_s)
    amax = float(max_rcs_accel_ms2) * disp.thrust

    n_steps = int(round(max_t_s / DT))
    t = 0.0
    peak_g = 0.0

    for step_i in range(n_steps + 1):
        rng = math.hypot(x, y)
        spd = math.hypot(vx, vy)
        closing = -(x * vx + y * vy) / rng if rng > 1e-6 else 0.0
        cone_deg = math.degrees(math.atan2(abs(x), -y))

        # Capture criterion (/docs/physics §4.3)
        if rng <= 2.2 and spd <= 0.45 and cone_deg <= 18.0:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                True, "orbital_docking", "orbit", "captured", t, step_i,
                v_surface_ms=spd, touchdown_speed_ms=spd, fuel_remaining_t=fuel,
                peak_g=peak_g, range_m=rng, cone_angle_deg=cone_deg,
                max_ops_step=max_ops, total_ops=tot_ops,
                diagnostic=f"captured at t={t:.1f}s range={rng:.2f} m speed={spd:.2f} m/s cone={cone_deg:.1f} deg fuel={fuel:.3f}t",
                disp=disp,
            )

        if step_i >= n_steps:
            break

        telem = {
            "phase": "orbital_docking",
            "body_id": "orbit",
            "t": t,
            "rel_x_m": x,
            "rel_y_m": y,
            "rel_vx_ms": vx,
            "rel_vy_ms": vy,
            "range_m": rng,
            "closing_speed_ms": closing,
            "speed_ms": spd,
            "cone_angle_deg": cone_deg,
            "mean_motion_rad_s": n,
            "max_rcs_accel_ms2": max_rcs_accel_ms2,
            "rcs_fuel_t": fuel,
            "mass_t": vehicle_mass_t + fuel,
        }

        try:
            cmd = fn(telem, mem)
        except (VmRuntimeError, VmCompileError, Exception) as exc:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "orbital_docking", "orbit", "vm_error", t, step_i,
                v_surface_ms=spd, fuel_remaining_t=fuel, peak_g=peak_g, range_m=rng, cone_angle_deg=cone_deg,
                max_ops_step=max_ops, total_ops=tot_ops, diagnostic=f"t={t:.1f}s vm_error: {exc}", disp=disp,
            )

        errs = check_command("orbital_docking", cmd)
        if errs:
            max_ops, tot_ops = _vm_stats(vm)
            return FlightResult(
                False, "orbital_docking", "orbit", "contract_error", t, step_i,
                v_surface_ms=spd, fuel_remaining_t=fuel, peak_g=peak_g, range_m=rng, cone_angle_deg=cone_deg,
                max_ops_step=max_ops, total_ops=tot_ops, diagnostic=f"t={t:.1f}s contract: {errs}", disp=disp,
            )

        if fuel > 1e-9:
            tx = min(1.0, max(-1.0, float(cmd.get("thrust_x", 0.0))))
            ty = min(1.0, max(-1.0, float(cmd.get("thrust_y", 0.0))))
        else:
            tx = ty = 0.0

        ax = tx * amax
        ay = ty * amax
        a_mag = math.hypot(ax, ay)
        peak_g = max(peak_g, a_mag / G0)

        def _deriv(st: tuple[float, ...]) -> tuple[float, ...]:
            x_, _, vx_, vy_, f_ = st
            if f_ > 1e-9:
                ax_, ay_ = ax, ay
                dmf_ = -((vehicle_mass_t + f_) * a_mag) / (RCS_ISP_S * G0)
            else:
                ax_ = ay_ = 0.0
                dmf_ = 0.0
            return (
                vx_,
                vy_,
                3.0 * n * n * x_ + 2.0 * n * vy_ + ax_,
                -2.0 * n * vx_ + ay_,
                dmf_,
            )

        x, y, vx, vy, f_new = _rk4_step((x, y, vx, vy, fuel), DT, _deriv)
        fuel = max(0.0, f_new)
        t += DT

    rng = math.hypot(x, y)
    spd = math.hypot(vx, vy)
    cone_deg = math.degrees(math.atan2(abs(x), -y))
    max_ops, tot_ops = _vm_stats(vm)
    return FlightResult(
        False, "orbital_docking", "orbit", "timeout", t, n_steps,
        v_surface_ms=spd, fuel_remaining_t=fuel, peak_g=peak_g, range_m=rng, cone_angle_deg=cone_deg,
        max_ops_step=max_ops, total_ops=tot_ops,
        diagnostic=f"timeout at t={t:.1f}s pos=({x:.1f},{y:.1f})m range={rng:.1f}m speed={spd:.2f}m/s cone={cone_deg:.1f}deg fuel={fuel:.3f}t",
        disp=disp,
    )


# -----------------------------------------------------------------------------
# 6. Monte Carlo Stress Harness
# -----------------------------------------------------------------------------

def _sample_seed(seed_idx: int, base_seed: int, wind_range: tuple[float, float]) -> tuple[Dispersion, float]:
    w_lo, w_hi = float(wind_range[0]), float(wind_range[1])
    if seed_idx == 0:
        nom_w = min(w_hi, max(w_lo, 19.4))
        return Dispersion(1.0, 1.0, 0.0), nom_w
    if seed_idx == 1:
        return Dispersion(1.015, 1.010, 1.0), w_hi
    if seed_idx == 2:
        return Dispersion(0.985, 0.990, -1.0), w_hi
    rng = random.Random(base_seed + seed_idx)
    disp = Dispersion(
        atm=rng.uniform(0.985, 1.015),
        thrust=rng.uniform(0.990, 1.010),
        wind=rng.uniform(-1.0, 1.0),
    )
    wind_ms = rng.uniform(w_lo, w_hi)
    return disp, wind_ms


def _invoke_sim(sim_fn: Callable, disp: Dispersion, wind_ms: float, seed: int) -> FlightResult:
    sig = inspect.signature(sim_fn)
    params = list(sig.parameters.values())
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    pos_params = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if has_varargs or len(pos_params) >= 3:
        return sim_fn(disp, wind_ms, seed)
    if len(pos_params) == 2:
        return sim_fn(disp, wind_ms)
    if len(pos_params) == 1:
        name = pos_params[0].name
        if name == "seed":
            return sim_fn(seed)
        return sim_fn(disp)
    return sim_fn()


def run_monte_carlo(
    sim_fn: Callable[..., FlightResult],
    n_seeds: int = 50,
    *,
    wind_range: tuple[float, float] = (0.0, 48.0),
    base_seed: int = 1000,
    check_booster: bool = True,
) -> MonteCarloReport:
    results: list[FlightResult] = []
    failures: list[FlightResult] = []

    worst_q = 0.0
    worst_qa = 0.0
    worst_g = 0.0
    worst_heat = 0.0
    worst_td: float | None = None
    min_fuel = float("inf")
    max_ops = 0

    for i in range(n_seeds):
        seed = base_seed + i
        disp, wind_ms = _sample_seed(i, base_seed, wind_range)
        res = _invoke_sim(sim_fn, disp, wind_ms, seed)
        res.seed = seed
        if res.disp is None:
            res.disp = disp
        results.append(res)

        ok = res.all_ok if check_booster else res.ok
        if not ok:
            failures.append(res)

        parts = [res] + ([res.booster_result] if (check_booster and res.booster_result is not None) else [])
        for r in parts:
            worst_q = max(worst_q, r.peak_q_pa)
            worst_qa = max(worst_qa, r.peak_q_sin_aoa_pa)
            worst_g = max(worst_g, r.peak_g)
            worst_heat = max(worst_heat, r.peak_heat_wm2)
            if r.touchdown_speed_ms is not None:
                worst_td = r.touchdown_speed_ms if worst_td is None else max(worst_td, r.touchdown_speed_ms)
            min_fuel = min(min_fuel, r.fuel_remaining_t)
            max_ops = max(max_ops, r.max_ops_step)

    n_passed = n_seeds - len(failures)
    return MonteCarloReport(
        n_seeds=n_seeds,
        n_passed=n_passed,
        pass_rate=(n_passed / n_seeds) if n_seeds > 0 else 1.0,
        worst_peak_q_pa=worst_q,
        worst_peak_q_sin_aoa_pa=worst_qa,
        worst_peak_g=worst_g,
        worst_peak_heat_wm2=worst_heat,
        worst_touchdown_speed_ms=worst_td,
        min_fuel_remaining_t=0.0 if min_fuel == float("inf") else min_fuel,
        max_ops_step=max_ops,
        failures=failures,
        results=results,
    )


# -----------------------------------------------------------------------------
# Standard Test Vehicle Builders (matching Space Race blueprints)
# -----------------------------------------------------------------------------

def starter_lifter_vehicle() -> VehicleModel:
    """Exact Starter Lifter Mk-I (`bp_starter_lifter_mk1`) from fixture_telemetry_t0.json."""
    return VehicleModel(
        name="Starter Lifter Mk-I",
        stages=[
            StageModel("Booster-S1", "methalox", 410.0, 9, 890.0, 16.0, True, 31.62721739130435),
            StageModel("Upper-S2", "hydrolox", 110.0, 2, 580.0, 78.0, False, 9.988695652173911),
        ],
        fairing={"diameter_m": 4.8, "length_m": 12.5, "mass_t": 1.6153846153846154, "max_q_pa": 54_000.0},
        heatshield=None,
        other_dry_t=47.443297658862875 - 31.62721739130435 - 9.988695652173911 - 1.6153846153846154,
        cargo_capacity_t=13.5,
    )


def lunar_lander_vehicle() -> VehicleModel:
    """Methalox lunar descent stage (~3,100 m/s dv, Moon TWR ~3.5)."""
    return VehicleModel(
        name="Lunar Lander Mk-I",
        stages=[StageModel("Descent-S1", "methalox", 14.0, 2, 65.0, 60.0, False, 4.2)],
        other_dry_t=2.5,
        cargo_capacity_t=4.0,
    )


def mars_lander_vehicle() -> VehicleModel:
    """Methalox Mars terminal powered-descent lander."""
    return VehicleModel(
        name="Mars Lander Mk-I",
        stages=[StageModel("Mars-Descent", "methalox", 10.0, 3, 75.0, 45.0, False, 4.5)],
        heatshield={"diameter_m": 4.5, "ablator_mass_t": 1.2, "lift_to_drag": 0.30, "has_chutes": False},
        other_dry_t=2.5,
        cargo_capacity_t=4.0,
    )


def asteroid_lander_vehicle() -> VehicleModel:
    """Small low-thrust microgravity asteroid lander (0.32 min throttle impulse stays small)."""
    return VehicleModel(
        name="Microgravity Prospector",
        stages=[StageModel("Micro-RCS-Main", "methalox", 1.2, 2, 3.5, 45.0, False, 1.5)],
        other_dry_t=1.0,
        cargo_capacity_t=1.0,
    )


def earth_capsule_vehicle() -> VehicleModel:
    """Light Earth return capsule (<= 14 t, lands safely on parachutes)."""
    return VehicleModel(
        name="Albion Return Capsule",
        stages=[],
        heatshield={"diameter_m": 4.2, "ablator_mass_t": 1.4, "lift_to_drag": 0.32, "has_chutes": True},
        other_dry_t=8.5,
        cargo_capacity_t=2.0,
    )


def heavy_reentry_vehicle() -> VehicleModel:
    """Heavy propulsive-reentry vehicle (> 14 t Earth / Mars retro-propulsion required)."""
    return VehicleModel(
        name="Albion Heavy Returner",
        stages=[StageModel("Retro-S1", "methalox", 6.5, 4, 210.0, 18.0, True, 18.0)],
        heatshield={"diameter_m": 6.5, "ablator_mass_t": 3.5, "lift_to_drag": 0.35, "has_chutes": False},
        other_dry_t=5.0,
        cargo_capacity_t=10.0,
    )


def mars_reentry_vehicle() -> VehicleModel:
    """Mars EDL propulsive entry vehicle (0.0 t chute capacity on Mars CO2)."""
    return VehicleModel(
        name="Mars Propulsive Lander",
        stages=[StageModel("Mars-EDL", "methalox", 5.5, 3, 140.0, 28.0, True, 10.5)],
        heatshield={"diameter_m": 5.5, "ablator_mass_t": 2.2, "lift_to_drag": 0.32, "has_chutes": False},
        other_dry_t=3.0,
        cargo_capacity_t=6.0,
    )
