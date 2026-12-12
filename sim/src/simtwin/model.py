"""Earth ascent dynamics for Space Race v18.4 §4. SI except for kN and tonnes."""

import json
import math
import random
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from groundseg.astro.constants import G0, body, earth_rot_vel_ms
from groundseg.twin.physics import Atmosphere, Dispersion, ascent_cd, nozzle_eta
from groundseg.twin.vehicle import VehicleModel

ROOT = Path(__file__).resolve().parents[2]
REF = ROOT / "reference"
SITE = json.loads((REF / "jiuquan.json").read_text())
BLUEPRINT = json.loads((REF / "starter.json").read_text())
EARTH = body("earth")
MU, R, DT = EARTH["mu_m3s2"], EARTH["R_m"], 0.5
FLOOR = EARTH["min_safe_peri_m"]


@dataclass(frozen=True)
class Case:
    az: float = 90.0
    wind: float = 0.0
    payload: float = 0.0
    fuel: float = 1.0
    target: float = EARTH["parking_alt_m"]
    seed: int | None = None
    duration: float = 1200.0
    pad: dict | None = None
    blueprint: dict | None = None

    @property
    def site(self):
        return SITE if self.pad is None else self.pad

    @property
    def design(self):
        return BLUEPRINT if self.blueprint is None else self.blueprint

    def __post_init__(self):
        if self.pad is not None:
            for key in ("min_azimuth_deg", "max_azimuth_deg", "lat_deg", "elevation_m"):
                if type(self.pad.get(key)) not in (float, int) or not math.isfinite(self.pad[key]):
                    raise ValueError(f"invalid pad {key}")
            if not -90 <= self.pad["lat_deg"] <= 90:
                raise ValueError("invalid pad latitude")
        for key, lo, hi in [
            ("az", self.site["min_azimuth_deg"], self.site["max_azimuth_deg"]),
            ("wind", 0, math.inf),
            ("payload", 0, 10000),
            ("fuel", 0, 1),
            ("target", 0, math.inf),
            ("duration", DT, 86400),
        ]:
            value = getattr(self, key)
            if not math.isfinite(value) or not lo <= value <= hi:
                raise ValueError(f"{key} must be finite and in [{lo}, {hi}]")
        if self.duration % DT:
            raise ValueError("duration must be a multiple of 0.5 s")
        if self.seed is not None and (type(self.seed) is not int or not 0 <= self.seed < 2**64):
            raise ValueError("seed must be a u64")

    @property
    def rotation(self):
        return earth_rot_vel_ms(self.site["lat_deg"]) * math.sin(math.radians(self.az))

    def draws(self):
        if self.seed is None:
            return Dispersion()
        rng = random.Random(self.seed)
        return Dispersion(rng.uniform(0.985, 1.015), rng.uniform(0.99, 1.01), rng.uniform(-1, 1))


class State(NamedTuple):
    r: float
    theta: float
    vr: float
    vt: float


class Orbit(NamedTuple):
    energy_j_kg: float
    eccentricity: float
    periapsis_m: float | None
    apoapsis_m: float | None
    e_vector_norm: float

    def accepts(self, target, throttle):
        return (
            throttle == 0
            and self.energy_j_kg < 0
            and self.periapsis_m >= FLOOR
            and self.eccentricity < 0.22
            and self.apoapsis_m < 4 * max(target, FLOOR)
        )


def elements(s: State) -> Orbit:
    r, _, vr, vt = s
    energy = 0.5 * (vr * vr + vt * vt) - MU / r
    h = r * vt
    e = math.sqrt(max(0.0, 1.0 + 2.0 * energy * h * h / (MU * MU)))
    # Independent diagnostic for cancellation at a nearly circular orbit.
    e_vec = math.hypot(vt * h / MU - 1.0, vr * h / MU)
    if energy >= 0:
        return Orbit(energy, e, None, None, e_vec)
    a = -MU / (2 * energy)
    return Orbit(energy, e, a * (1 - e) - R, a * (1 + e) - R, e_vec)


def rk4(
    s: State,
    dt: float,
    rot: float,
    wind: float,
    drag_factor: float,
    ar: float,
    at: float,
    *,
    aero=None,
) -> State:
    """Hold the step's thrust and mass, updating the atmosphere at all four RK stages."""

    def rate(r, vr, vt):
        surface = vt - rot * (r / R)
        if aero is None:
            # Keep the constant-coefficient kernel for vacuum coasts and cookbook checks.
            u = surface - wind
            speed = math.hypot(vr, u)
            drag = drag_factor * speed if speed > 1e-6 else 0.0
        else:
            u, drag = aero(r - R, vr, surface)
        return (
            vr,
            vt / r - rot / R,
            ar - drag * vr - MU / (r * r) + vt * vt / r,
            at - drag * u - vr * vt / r,
        )

    r, _, vr, vt = s
    half = dt * 0.5
    a = rate(r, vr, vt)
    b = rate(r + half * a[0], vr + half * a[2], vt + half * a[3])
    c = rate(r + half * b[0], vr + half * b[2], vt + half * b[3])
    d = rate(r + dt * c[0], vr + dt * c[2], vt + dt * c[3])
    return State(*(x + dt / 6 * (k + 2 * k2 + 2 * m + n) for x, k, k2, m, n in zip(s, a, b, c, d)))


class Stack:
    """Mass is reconstructed from attached components, never integrated twice."""

    def __init__(self, case: Case, disp: Dispersion):
        self.case = case
        self.vehicle = VehicleModel.from_blueprint(case.design)
        if not self.vehicle.stages or not self.vehicle.fairing:
            raise ValueError("ascent requires a staged launcher and fairing")
        self.air = Atmosphere("earth", case.site["elevation_m"], disp, case.wind)
        self.rot = case.rotation
        self.s = State(R, 0.0, 0.0, self.rot)
        self.fuel = [stage.prop_t * case.fuel for stage in self.vehicle.stages]
        self.faired = True
        self.i = 0
        self.pitch = math.pi / 2
        self.load = self.burned = self.dropped = self.reserve = 0.0
        self.initial = self.mass
        d = self.vehicle.fairing["diameter_m"]
        self.faired_geometry = (
            math.pi * (max(1.0, d) / 2.0) ** 2,
            self.vehicle.fairing["length_m"] / d,
            True,
        )

    @property
    def geometry(self):
        return self.faired_geometry if self.faired else (16.0, 2.8, False)

    @property
    def stage(self):
        return self.vehicle.stages[self.i]

    @property
    def mass(self):
        v = self.vehicle
        return math.fsum(
            [
                v.other_dry_t,
                min(self.case.payload, 5000.0),
                v.fairing["mass_t"] if self.faired else 0.0,
                *self.fuel[self.i :],
                *(st.dry_t for st in v.stages[self.i :]),
            ]
        )

    def release(self, cmd):
        events = []
        if cmd.get("stage_sep"):
            if self.i + 1 >= len(self.vehicle.stages):
                raise ValueError("no next stage")
            self.reserve = self.fuel[self.i]
            self.dropped += self.stage.dry_t + self.reserve
            self.i += 1
            events.append("separation")
        if cmd.get("fairing_jettison") and self.faired:
            self.faired = False
            self.dropped += self.vehicle.fairing["mass_t"]
            events.append("fairing")
        return events

    def sample(self, t):
        r, angle, vr, vt = self.s
        alt = r - R
        rho, pressure, _, sound = self.air.props(alt)
        wind = self.air.wind(alt)
        surface_t = vt - self.rot * (r / R)
        u = surface_t - wind
        v = math.hypot(vr, u)
        speed = math.hypot(vr, vt)
        # The vacuum display convention in the live ascent playback is 300 m/s.
        mach = v / (sound if rho else 300.0)
        fpa = math.atan2(vr, u) if v > 15 else math.pi / 2
        aoa = min(math.pi, abs(self.pitch - fpa)) if v > 40 else 0.0
        q = 0.5 * rho * v * v
        area, fineness, _ = self.geometry
        # Heating is reported through the fairing. Only an exposed payload trips the limit.
        heat = EARTH["k_sg"] * math.sqrt(rho / 1.5) * v**3
        limit = self.vehicle.fairing["max_q_pa"] if self.faired else (14000.0 if rho else 52000.0)
        cda = area * ascent_cd(mach, self.faired, fineness)
        st = self.stage
        eta = nozzle_eta(pressure, st.eps)
        thrust = st.thrust_vac_kn * eta * self.air.disp.thrust
        telem = {
            "phase": "ascent",
            "body_id": "earth",
            "t": t,
            "alt_m": alt,
            "r_m": r,
            "body_radius_m": R,
            "body_mu_m3_s2": MU,
            "body_g_ms2": G0,
            "gravity_ms2": G0,
            "local_g_ms2": MU / (r * r),
            "rot_vel_ms": self.rot,
            "escape_vel_ms": math.sqrt(2 * MU / R),
            "target_alt_m": max(FLOOR, self.case.target),
            "downrange_m": angle * R,
            "pad_error_m": abs(angle * R),
            "v_radial_ms": vr,
            "v_tangential_ms": vt,
            "v_rel_tangential_ms": surface_t,
            "v_surface_ms": math.hypot(vr, surface_t),
            "v_air_ms": v,
            "wind_shear_ms": wind,
            "orbital_speed_ms": speed,
            "speed_ms": speed,
            "mach": mach,
            "dyn_pressure_pa": q,
            "max_q_limit_pa": limit,
            "aoa_deg": math.degrees(aoa),
            "atm_pressure_pa": pressure,
            "heat_flux_wm2": heat,
            "convective_heat_wm2": heat,
            "radiative_heat_wm2": 0.0,
            "ablator_remaining_t": 0.0,
            "g_load": self.load,
            "mass_t": self.mass,
            "stage_idx": float(self.i),
            "stage_fuel_t": self.fuel[self.i],
            "engine_count": float(st.engines),
            "single_engine_thrust_kn": thrust / st.engines,
            "min_throttle": 0.32,
            "max_thrust_kn": thrust,
            "isp_eff_s": st.isp_vac * eta,
            "nozzle_eps": st.eps,
            "fairing_attached": self.faired,
        }
        diag = dict(
            rho_kg_m3=rho,
            cda_m2=cda,
            lateral_q_pa=q * math.sin(aoa),
            burned_t=self.burned,
            dropped_t=self.dropped,
            **elements(self.s)._asdict(),
        )
        return telem, diag

    def advance(self, telem, diag, cmd, step_mass):
        st = self.stage
        n = cmd.get("active_engines", st.engines)
        thrust = telem["max_thrust_kn"] * cmd["throttle"] * (n / st.engines)
        mdot = thrust / (G0 * telem["isp_eff_s"])
        fuel = self.fuel[self.i]
        powered = min(DT, fuel / mdot) if mdot else 0.0
        consumed = fuel if mdot and fuel <= DT * mdot else powered * mdot
        # Flight playback matches the mass sampled before issuing the release command.
        # The physical ledger already excludes detached components.
        accel = thrust / step_mass if powered else 0.0
        ar, at = accel * math.sin(self.pitch), accel * math.cos(self.pitch)
        drag_kn = telem["dyn_pressure_pa"] * diag["cda_m2"] / 1000.0
        # The game reports the sum of the magnitudes. Forces in rk4 remain signed vectors.
        self.load = (accel + drag_kn / step_mass) / G0
        area, fineness, faired = self.geometry
        mass_t = step_mass

        def aero(alt, vr, surface):
            rho, _, _, sound = self.air.props(alt)
            if not rho:
                return surface, 0.0
            u = surface - self.air.wind(alt)
            speed = math.hypot(vr, u)
            cd = ascent_cd(speed / sound, faired, fineness)
            return u, 0.5 * rho * speed * cd * area / (mass_t * 1000.0)

        if powered:
            self.s = rk4(self.s, powered, self.rot, 0, 0, ar, at, aero=aero)
            self.fuel[self.i] -= consumed
            self.burned += consumed
        if powered < DT:
            if powered:
                mass_t = self.mass
            self.s = rk4(self.s, DT - powered, self.rot, 0, 0, 0, 0, aero=aero)
        return powered, thrust if powered else 0.0
