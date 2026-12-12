"""Local white-box 0.5 s polar 2D RK4 flight twin (/docs/physics §4, /docs/flight-vm §2).

State (r, theta, v_r, v_t, m):
  dr/dt      = v_r
  dtheta/dt  = v_t / r - v_rot / R
  dv_r/dt    = (F_r + D_r)/m - mu/r^2 + v_t^2/r
  dv_t/dt    = (F_t + D_t)/m - v_r v_t / r
  dm/dt      = -F / (Isp_eff g0)
Thrust F_r = F sin(pitch), F_t = F cos(pitch); drag opposes the air-relative velocity.

Phases implemented: `ascent` (with staging, fairing, Max-Q / AoA / heating / g RUD envelopes and the
explicit-SECO success rule) and `booster_landing` (booster drag model, RTLS/ASDS touchdown rules),
plus `powered_descent` on airless/atmospheric bodies from a supplied initial state.
The onboard program is called every step through the VM sandbox, exactly like the server.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from ..astro.constants import G0, body as body_constants
from .physics import (MIN_THROTTLE, VACUUM_ONLY, Atmosphere, Dispersion, ascent_cd, nozzle_eta)
from .vehicle import StageModel, VehicleModel
from .vm import VmRuntimeError

Program = Callable[[dict, dict], dict]


@dataclass
class FlightConfig:
    body_id: str = "earth"
    lat_deg: float = 0.0
    elevation_m: float = 0.0
    azimuth_deg: float = 90.0
    live_wind_shear_ms: float = 0.0
    target_alt_m: float = 400_000.0
    payload_t: float = 0.0
    fuel_fraction: float = 1.0
    dispersion: Dispersion = field(default_factory=Dispersion)
    dt: float = 0.5
    t_max_s: float = 7_200.0
    record_every_s: float = 2.0
    run_booster: bool = True
    terrain_slope_deg: float = 0.0
    boulder_hazard: float = 0.0


@dataclass
class FlightResult:
    phase: str
    outcome: str                       # success | rud | crash | timeout | vm_error | hard_landing | missed_zone
    reason: str
    t: float
    apoapsis_m: float | None = None
    periapsis_m: float | None = None
    eccentricity: float | None = None
    peak_q_pa: float = 0.0
    peak_mach: float = 0.0
    peak_g: float = 0.0
    peak_heat_wm2: float = 0.0
    peak_q_aoa_pa: float = 0.0
    delta_v_ms: float = 0.0
    propellant_used_t: float = 0.0
    propellant_remaining_t: float = 0.0
    downrange_m: float = 0.0
    touchdown_ms: float | None = None
    events: list[str] = field(default_factory=list)
    telemetry: list[dict] = field(default_factory=list)
    booster: "FlightResult | None" = None
    max_ops_per_step: int = 0

    @property
    def ok(self) -> bool:
        return self.outcome == "success"

    def summary(self) -> dict:
        d = {k: getattr(self, k) for k in ("phase", "outcome", "reason", "t", "apoapsis_m", "periapsis_m",
                                           "eccentricity", "peak_q_pa", "peak_mach", "peak_g", "peak_heat_wm2",
                                           "peak_q_aoa_pa", "delta_v_ms", "propellant_used_t",
                                           "propellant_remaining_t", "downrange_m", "touchdown_ms",
                                           "max_ops_per_step")}
        for k, v in list(d.items()):
            if isinstance(v, float):
                d[k] = round(v, 3)
        if self.booster:
            d["booster"] = self.booster.summary()
        return d


class _Craft:
    """Mutable vehicle stack: stages from `idx` onward are attached."""

    def __init__(self, stages: list[StageModel], fuel: list[float], other_dry_t: float, payload_t: float,
                 fairing: dict | None):
        self.stages = stages
        self.fuel_t = fuel
        self.idx = 0
        self.other_dry_t = other_dry_t
        self.payload_t = payload_t
        self.fairing = fairing
        self.fairing_attached = fairing is not None

    @property
    def stage(self) -> StageModel:
        return self.stages[self.idx]

    def mass_kg(self) -> float:
        m = self.other_dry_t + self.payload_t
        for i in range(self.idx, len(self.stages)):
            m += self.stages[i].dry_t + self.fuel_t[i]
        if self.fairing_attached and self.fairing:
            m += float(self.fairing.get("mass_t") or 0.0)
        return m * 1000.0

    def total_fuel_t(self) -> float:
        return sum(self.fuel_t[self.idx:])


class FlightTwin:
    def __init__(self, vehicle: VehicleModel, cfg: FlightConfig):
        self.v = vehicle
        self.cfg = cfg
        self.b = body_constants(cfg.body_id)
        self.R = self.b["R_m"]
        self.mu = self.b["mu_m3s2"]
        self.atm = Atmosphere(cfg.body_id, cfg.elevation_m, cfg.dispersion, cfg.live_wind_shear_ms)
        if cfg.body_id == "earth":
            self.v_rot = 465.1 * math.cos(math.radians(cfg.lat_deg)) * math.sin(math.radians(cfg.azimuth_deg))
        else:
            self.v_rot = float(self.b["rot_vel_ms"] or 0.0)

    # ------------------------------------------------------------------ helpers
    def orbit(self, r: float, vr: float, vt: float) -> tuple[float | None, float | None, float]:
        E = 0.5 * (vr * vr + vt * vt) - self.mu / r
        h = r * vt
        e = math.sqrt(max(0.0, 1.0 + 2.0 * E * h * h / (self.mu * self.mu)))
        if E >= 0:
            return None, None, e
        a = -self.mu / (2.0 * E)
        return a * (1 + e) - self.R, a * (1 - e) - self.R, e

    def _aero(self, phase: str, r: float, vr: float, vt: float, craft: _Craft, pitch_rad: float):
        alt = r - self.R
        rho, p, T, a_snd = self.atm.props(alt)
        vw = self.atm.wind(alt, synoptic=(phase == "ascent"))
        vat = vt - self.v_rot * (r / self.R) - vw
        vair = math.hypot(vr, vat)
        mach = vair / a_snd
        q = 0.5 * rho * vair * vair
        if phase == "ascent":
            if craft.fairing_attached and craft.fairing:
                dfa = float(craft.fairing["diameter_m"])
                A = math.pi * (max(1.0, dfa) / 2.0) ** 2
                fin = float(craft.fairing.get("length_m") or dfa) / max(dfa, 1e-6)
            else:
                A, fin = 16.0, 2.8
            cd = ascent_cd(mach, craft.fairing_attached, fin)
            heat = self.b["k_sg"] * math.sqrt(rho / 1.5) * vair ** 3 if rho > 0 else 0.0
        else:  # booster recovery / descent drag
            A = min(28.0, max(7.0, 6.5 + 0.045 * craft.stages[0].prop_t))
            cd = 1.15
            heat = self.b["k_sg"] * math.sqrt(rho / 2.0) * vair ** 3 if rho > 0 else 0.0
        D = q * cd * A
        if vair > 1e-9:
            dr, dt_ = -D * vr / vair, -D * vat / vair
        else:
            dr = dt_ = 0.0
        fpa = math.atan2(vr, vat) if vair > 15.0 else math.pi / 2
        aoa = min(math.pi, abs(pitch_rad - fpa)) if vair > 40.0 else 0.0
        return dict(alt=alt, rho=rho, p=p, vair=vair, vat=vat, mach=mach, q=q, heat=heat, Dr=dr, Dt=dt_, aoa=aoa,
                    fpa=fpa, wind=vw)

    def _thrust(self, craft: _Craft, p_amb: float, throttle: float, active: int) -> tuple[float, float, float]:
        """(F newtons, mdot kg/s, isp_eff) for the current stage."""
        st = craft.stage
        if throttle <= 0.0 or craft.fuel_t[craft.idx] <= 0.0:
            return 0.0, 0.0, 0.0
        eta = nozzle_eta(p_amb, st.eps)
        fmax = st.engines * st.thrust_per_engine_kn * 1000.0 * eta * self.cfg.dispersion.thrust
        F = fmax * min(1.0, max(MIN_THROTTLE, throttle)) * (active / st.engines)
        isp_eff = st.isp_vac * eta
        return F, F / (isp_eff * G0), isp_eff

    def _deriv(self, phase, s, craft, throttle, active, pitch_rad, extra_acc=(0.0, 0.0)):
        r, th, vr, vt, m = s
        ae = self._aero(phase, r, vr, vt, craft, pitch_rad)
        F, mdot, _ = self._thrust(craft, ae["p"], throttle, active)
        Fr, Ft = F * math.sin(pitch_rad), F * math.cos(pitch_rad)
        dvr = (Fr + ae["Dr"]) / m - self.mu / (r * r) + vt * vt / r + extra_acc[0]
        dvt = (Ft + ae["Dt"]) / m - vr * vt / r + extra_acc[1]
        return (vr, vt / r - self.v_rot / self.R, dvr, dvt, -mdot), ae, F

    def _rk4(self, phase, s, craft, throttle, active, pitch, dt):
        k1, ae, F = self._deriv(phase, s, craft, throttle, active, pitch)
        s2 = tuple(s[i] + 0.5 * dt * k1[i] for i in range(5))
        k2, _, _ = self._deriv(phase, s2, craft, throttle, active, pitch)
        s3 = tuple(s[i] + 0.5 * dt * k2[i] for i in range(5))
        k3, _, _ = self._deriv(phase, s3, craft, throttle, active, pitch)
        s4 = tuple(s[i] + dt * k3[i] for i in range(5))
        k4, _, _ = self._deriv(phase, s4, craft, throttle, active, pitch)
        return tuple(s[i] + dt / 6.0 * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]) for i in range(5)), ae, F

    def telem(self, phase: str, t: float, s, craft: _Craft, ae: dict, max_q_limit: float, g_load: float) -> dict:
        r, th, vr, vt, m = s
        st = craft.stage
        eta = nozzle_eta(ae["p"], st.eps)
        fmax_kn = st.engines * st.thrust_per_engine_kn * eta * self.cfg.dispersion.thrust
        vrel_t = vt - self.v_rot * (r / self.R)
        surface = math.hypot(vr, vrel_t)
        downrange = th * self.R
        return {
            "phase": phase, "body_id": self.cfg.body_id, "t": t, "alt_m": r - self.R, "r_m": r,
            "body_radius_m": self.R, "body_mu_m3_s2": self.mu, "body_g_ms2": self.b["g0"],
            "gravity_ms2": self.b["g0"], "local_g_ms2": self.mu / (r * r), "rot_vel_ms": self.v_rot,
            "escape_vel_ms": math.sqrt(2 * self.mu / r), "target_alt_m": self.cfg.target_alt_m,
            "downrange_m": downrange, "pad_error_m": abs(downrange), "v_radial_ms": vr, "v_tangential_ms": vt,
            "v_rel_tangential_ms": vrel_t, "v_surface_ms": surface, "v_air_ms": ae["vair"],
            "wind_shear_ms": ae["wind"], "orbital_speed_ms": math.hypot(vr, vt),
            "speed_ms": math.hypot(vr, vt) if phase == "ascent" else surface,
            "mach": ae["mach"], "dyn_pressure_pa": ae["q"], "max_q_limit_pa": max_q_limit,
            "aoa_deg": math.degrees(ae["aoa"]), "atm_pressure_pa": ae["p"], "heat_flux_wm2": ae["heat"],
            "convective_heat_wm2": ae["heat"], "radiative_heat_wm2": 0.0, "ablator_remaining_t": 0.0,
            "g_load": g_load, "mass_t": m / 1000.0, "stage_idx": craft.idx, "stage_fuel_t": craft.fuel_t[craft.idx],
            "engine_count": st.engines, "single_engine_thrust_kn": fmax_kn / st.engines, "min_throttle": MIN_THROTTLE,
            "max_thrust_kn": fmax_kn, "isp_eff_s": st.isp_vac * eta, "nozzle_eps": st.eps,
            "fairing_attached": craft.fairing_attached, "max_touchdown_speed_ms": 3.5 if phase == "booster_landing" else 7.5,
            "terrain_slope_deg": self.cfg.terrain_slope_deg, "boulder_hazard": self.cfg.boulder_hazard,
        }

    @staticmethod
    def _cmd(cmd: dict, phase: str, engines: int) -> tuple[float, float, int]:
        thr = float(cmd.get("throttle", 0.0) or 0.0)
        if not math.isfinite(thr) or thr < 0.01:
            thr = 0.0
        else:
            thr = min(1.0, max(MIN_THROTTLE, thr))
        lo, hi = (-90.0, 90.0) if phase == "ascent" else (-180.0, 180.0)
        pitch = cmd.get("pitch_deg", 90.0)
        pitch = 90.0 if pitch is None or not math.isfinite(float(pitch)) else min(hi, max(lo, float(pitch)))
        act = cmd.get("active_engines", engines)
        act = engines if act is None else int(min(engines, max(1, int(act))))
        return thr, pitch, act

    # ------------------------------------------------------------------ ascent
    def run_ascent(self, program: Program, booster_program: Program | None = None) -> FlightResult:
        cfg = self.cfg
        craft = _Craft(self.v.stages, [s.prop_t * cfg.fuel_fraction for s in self.v.stages], self.v.other_dry_t,
                       cfg.payload_t, self.v.fairing)
        fuel0 = craft.total_fuel_t()
        max_q_limit = float(self.v.fairing.get("max_q_pa") or 52000.0) if self.v.fairing else 52000.0
        s = (self.R, 0.0, 0.0, self.v_rot, craft.mass_kg())
        mem: dict = {}
        res = FlightResult("ascent", "timeout", "flight time limit reached", 0.0)
        t, dv, lifted, g_load = 0.0, 0.0, False, 0.0
        next_rec = 0.0
        ae = self._aero("ascent", s[0], s[2], s[3], craft, math.pi / 2)
        sep_state = None
        atm_top = self.b["atm_top_m"]
        target_alt = max(cfg.target_alt_m, atm_top + (35_000.0 if atm_top > 0 else 15_000.0))
        min_peri = atm_top + 35_000.0 if atm_top > 0 else max(5_000.0, 0.45 * self.b["parking_alt_m"])
        while t < cfg.t_max_s:
            tel = self.telem("ascent", t, s, craft, ae, max_q_limit, g_load)
            try:
                cmd = program(tel, mem)
            except VmRuntimeError as e:
                res.outcome, res.reason = "vm_error", str(e)
                break
            thr, pitch, act = self._cmd(cmd, "ascent", craft.stage.engines)
            if cmd.get("fairing_jettison") and craft.fairing_attached:
                craft.fairing_attached = False
                # The RK4 mass state must drop the fairing even without stage separation.
                s = (*s[:4], craft.mass_kg())
                if tel["alt_m"] + cfg.elevation_m < atm_top:
                    max_q_limit = 14_000.0
                res.events.append(f"T+{t:.1f}s fairing jettison at {tel['alt_m']/1000:.1f} km (q={ae['q']:.0f} Pa)")
            if cmd.get("stage_sep") and craft.idx < len(craft.stages) - 1:
                st = craft.stage
                sep_state = (s, craft.fuel_t[craft.idx], st)
                res.events.append(f"T+{t:.1f}s stage {craft.idx + 1} separation, {craft.fuel_t[craft.idx]:.2f} t "
                                  f"left, alt {tel['alt_m']/1000:.1f} km, v {tel['orbital_speed_ms']:.0f} m/s")
                craft.idx += 1
                s = (s[0], s[1], s[2], s[3], craft.mass_kg())
            # vacuum-only ignition in atmosphere
            if thr > 0 and craft.stage.propellant in VACUUM_ONLY and ae["p"] > 1000.0:
                res.outcome, res.reason = "rud", "rud_engine_atmospheric_block"
                break
            # explicit SECO success rule
            if thr == 0.0 and lifted:
                apo, peri, ecc = self.orbit(s[0], s[2], s[3])
                if apo is not None and peri >= min_peri and ecc < 0.22 and apo < 4 * target_alt:
                    res.outcome = "success"
                    res.reason = f"SECO: orbit {peri/1000:.1f} x {apo/1000:.1f} km"
                    res.events.append(f"T+{t:.1f}s SECO - stable orbit {peri/1000:.1f} x {apo/1000:.1f} km")
                    break
            pitch_rad = math.radians(pitch)
            fuel_before = craft.fuel_t[craft.idx]
            s_new, ae_mid, F = self._rk4("ascent", s, craft, thr, act, pitch_rad, cfg.dt)
            burned_t = (s[4] - s_new[4]) / 1000.0
            if burned_t > fuel_before:
                # flame-out mid-step: integrate the burn portion then coast
                frac = fuel_before / burned_t if burned_t > 0 else 0.0
                s_new, ae_mid, F = self._rk4("ascent", s, craft, thr, act, pitch_rad, cfg.dt * frac)
                craft.fuel_t[craft.idx] = 0.0
                s_new = (*s_new[:4], craft.mass_kg())
                s_new, ae_mid, _ = self._rk4("ascent", s_new, craft, 0.0, act, pitch_rad, cfg.dt * (1 - frac))
                res.events.append(f"T+{t:.1f}s stage {craft.idx + 1} propellant depleted")
                burned_t = fuel_before
            else:
                craft.fuel_t[craft.idx] = fuel_before - burned_t
            if F > 0 and s[4] > 0:
                isp = craft.stage.isp_vac * nozzle_eta(ae_mid["p"], craft.stage.eps)
                dv += isp * G0 * math.log(s[4] / max(1.0, s[4] - burned_t * 1000.0)) if burned_t > 0 else 0.0
            # pad hold-down: cannot sink into the pad before liftoff
            if not lifted:
                if s_new[0] <= self.R:
                    s_new = (self.R, s_new[1], 0.0, self.v_rot, s_new[4])
                else:
                    lifted = True
                    res.events.append(f"T+{t:.1f}s liftoff")
            s = s_new
            t += cfg.dt
            ae = self._aero("ascent", s[0], s[2], s[3], craft, pitch_rad)
            g_load = math.hypot(F * math.sin(pitch_rad) + ae["Dr"], F * math.cos(pitch_rad) + ae["Dt"]) / s[4] / G0
            res.peak_q_pa = max(res.peak_q_pa, ae["q"])
            res.peak_mach = max(res.peak_mach, ae["mach"])
            res.peak_g = max(res.peak_g, g_load)
            qa = ae["q"] * math.sin(ae["aoa"]) if ae["q"] > 5000.0 else 0.0
            res.peak_q_aoa_pa = max(res.peak_q_aoa_pa, qa)
            if not craft.fairing_attached:
                res.peak_heat_wm2 = max(res.peak_heat_wm2, ae["heat"])
            # RUD envelopes
            reason = None
            if ae["q"] > max_q_limit:
                reason = f"max_q exceeded ({ae['q']:.0f} > {max_q_limit:.0f} Pa)"
            elif ae["q"] > 5000.0 and qa > 0.30 * max_q_limit:
                reason = f"aero load q*sin(aoa) {qa:.0f} Pa > {0.3*max_q_limit:.0f} Pa"
            elif not craft.fairing_attached and ae["heat"] > 280_000.0:
                reason = f"unfaired heating {ae['heat']:.0f} W/m2"
            elif g_load > 13.0:
                reason = f"axial load {g_load:.2f} g"
            elif lifted and s[0] < self.R:
                res.outcome, res.reason = "crash", "impacted terrain"
                break
            if reason:
                res.outcome, res.reason = "rud", reason
                res.events.append(f"T+{t:.1f}s RUD: {reason}")
                break
            if t >= next_rec:
                res.telemetry.append({k: round(v, 3) if isinstance(v, float) else v for k, v in {
                    "t": t, "alt_m": s[0] - self.R, "downrange_m": s[1] * self.R, "v_r": s[2], "v_t": s[3],
                    "mass_t": s[4] / 1000, "q": ae["q"], "mach": ae["mach"], "pitch": pitch, "throttle": thr,
                    "stage": craft.idx, "g": g_load, "aoa_deg": math.degrees(ae["aoa"])}.items()})
                next_rec = t + cfg.record_every_s
        apo, peri, ecc = self.orbit(s[0], s[2], s[3])
        res.t, res.apoapsis_m, res.periapsis_m, res.eccentricity = t, apo, peri, ecc
        res.delta_v_ms = dv
        res.propellant_remaining_t = craft.total_fuel_t()
        res.propellant_used_t = fuel0 - res.propellant_remaining_t - (sep_state[1] if sep_state else 0.0)
        res.downrange_m = s[1] * self.R
        res.max_ops_per_step = getattr(program, "max_ops_seen", 0)
        if cfg.run_booster and booster_program and sep_state and sep_state[2].reusable and sep_state[1] > 0.1:
            res.booster = self.run_booster(booster_program, sep_state[0], sep_state[2], sep_state[1])
        return res

    # ------------------------------------------------------------------ booster landing / descent
    def run_booster(self, program: Program, state, stage: StageModel, fuel_t: float,
                    phase: str = "booster_landing", t_max_s: float = 1500.0) -> FlightResult:
        craft = _Craft([stage], [fuel_t], 0.0, 0.0, None)
        r, th, vr, vt, _ = state
        s = (r, th, vr, vt, craft.mass_kg())
        res = FlightResult(phase, "timeout", "no touchdown within time limit", 0.0)
        mem: dict = {}
        t, g_load = 0.0, 0.0
        ae = self._aero(phase, s[0], s[2], s[3], craft, math.pi / 2)
        q_lim, g_lim, td_lim = 72_000.0, 14.5, 3.5 if phase == "booster_landing" else 7.5
        next_rec = 0.0
        while t < t_max_s:
            tel = self.telem(phase, t, s, craft, ae, q_lim, g_load)
            try:
                cmd = program(tel, mem)
            except VmRuntimeError as e:
                res.outcome, res.reason = "vm_error", str(e)
                break
            thr, pitch, act = self._cmd(cmd, phase, stage.engines)
            pitch_rad = math.radians(pitch)
            fuel_before = craft.fuel_t[0]
            s_prev = s
            s_new, _, F = self._rk4(phase, s, craft, thr, act, pitch_rad, self.cfg.dt)
            burned = (s[4] - s_new[4]) / 1000.0
            if burned > fuel_before:
                frac = fuel_before / burned if burned > 0 else 0.0
                s_new, _, F = self._rk4(phase, s, craft, thr, act, pitch_rad, self.cfg.dt * frac)
                craft.fuel_t[0] = 0.0
                s_new = (*s_new[:4], craft.mass_kg())
                s_new, _, _ = self._rk4(phase, s_new, craft, 0.0, act, pitch_rad, self.cfg.dt * (1 - frac))
                res.events.append(f"T+{t:.1f}s booster propellant depleted")
            else:
                craft.fuel_t[0] = fuel_before - burned
            s = s_new
            t += self.cfg.dt
            ae = self._aero(phase, s[0], s[2], s[3], craft, pitch_rad)
            g_load = math.hypot(F * math.sin(pitch_rad) + ae["Dr"], F * math.cos(pitch_rad) + ae["Dt"]) / s[4] / G0
            res.peak_q_pa = max(res.peak_q_pa, ae["q"])
            res.peak_g = max(res.peak_g, g_load)
            res.peak_heat_wm2 = max(res.peak_heat_wm2, ae["heat"])
            res.peak_mach = max(res.peak_mach, ae["mach"])
            if t >= next_rec:
                res.telemetry.append({k: round(v, 3) if isinstance(v, float) else v for k, v in {
                    "t": t, "alt_m": s[0] - self.R, "downrange_m": s[1] * self.R, "v_r": s[2],
                    "v_rel_t": s[3] - self.v_rot * s[0] / self.R, "q": ae["q"], "throttle": thr, "pitch": pitch,
                    "fuel_t": craft.fuel_t[0], "g": g_load}.items()})
                next_rec = t + self.cfg.record_every_s
            if ae["q"] > q_lim:
                res.outcome, res.reason = "rud", f"booster max_q {ae['q']:.0f} Pa > 72 kPa"
                break
            if g_load > g_lim:
                res.outcome, res.reason = "rud", f"booster load {g_load:.1f} g > 14.5 g"
                break
            if s[0] <= self.R:
                # interpolate to the instant of ground contact inside the 0.5 s step
                prev = s_prev
                f = (prev[0] - self.R) / max(1e-9, prev[0] - s[0])
                vr_c = prev[2] + f * (s[2] - prev[2])
                vt_c = prev[3] + f * (s[3] - prev[3])
                vsurf = math.hypot(vr_c, vt_c - self.v_rot)
                down = (prev[1] + f * (s[1] - prev[1])) * self.R
                res.touchdown_ms = vsurf
                if vsurf > td_lim:
                    res.outcome, res.reason = "hard_landing", f"touchdown {vsurf:.2f} m/s > {td_lim} m/s"
                elif phase == "booster_landing" and not (abs(down) <= 1500.0 or 20_000.0 <= down <= 680_000.0):
                    res.outcome, res.reason = "missed_zone", f"landed {down/1000:.1f} km downrange (no RTLS/ASDS)"
                else:
                    zone = "RTLS" if abs(down) <= 1500.0 else "ASDS"
                    res.outcome, res.reason = "success", f"{zone} touchdown {vsurf:.2f} m/s at {down/1000:.1f} km"
                break
        res.t = t
        res.downrange_m = s[1] * self.R
        res.propellant_remaining_t = craft.fuel_t[0]
        res.propellant_used_t = fuel_t - craft.fuel_t[0]
        res.max_ops_per_step = getattr(program, "max_ops_seen", 0)
        return res

    def standalone_booster_state(self) -> tuple:
        """HITL standalone booster_landing start: 62 km alt, 95 km downrange, v_r=+380, v_t=v_rot+1550."""
        r = self.R + 62_000.0
        return (r, 95_000.0 / self.R, 380.0, self.v_rot + 1550.0, 0.0)
