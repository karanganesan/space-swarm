"""White-box physics primitives transcribed from /docs/physics §4.2 (atmosphere, wind, drag, nozzle)."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..astro.constants import G0, body as body_constants

ISP_BASE = {"kerolox": 342.0, "methalox": 378.0, "hydrolox": 455.0, "lh2_ntp": 880.0, "xenon_hall": 2900.0}
TANK_MASS_FRAC = {"kerolox": 0.042, "methalox": 0.048, "hydrolox": 0.075, "lh2_ntp": 0.115, "xenon_hall": 0.110}
LOX_FRAC = {"kerolox": 0.720, "methalox": 0.780, "hydrolox": 0.857, "lh2_ntp": 0.0, "xenon_hall": 0.0}
FUEL_COMMODITY = {"kerolox": "rp1", "methalox": "lch4", "hydrolox": "lh2", "lh2_ntp": "lh2", "xenon_hall": "xenon"}
VACUUM_ONLY = {"lh2_ntp", "xenon_hall"}
MIN_THROTTLE = 0.32

# jet-stream (peak_alt_m, width_m, amp_ms)
JET = {"earth": (11500.0, 4200.0, 26.0), "venus": (18000.0, 6000.0, 38.0), "mars": (9000.0, 4500.0, 14.0)}


@dataclass(frozen=True)
class Dispersion:
    atm: float = 1.0      # [0.985, 1.015]
    thrust: float = 1.0   # [0.990, 1.010]
    wind: float = 0.0     # [-1, 1]


def eps_norm(eps: float) -> float:
    return min(1.0, max(0.0, math.log(eps / 8.0) / math.log(15.0)))


def isp_vac(propellant: str, eps: float) -> float:
    return ISP_BASE[propellant] * (0.91 + 0.13 * eps_norm(eps))


def nozzle_eta(p_amb: float, eps: float) -> float:
    loss = min(0.72, max(0.0, (p_amb / 101325.0) * (0.045 + 0.0072 * eps)))
    return max(0.20, 1.0 - loss)


def stage_dry_floor(prop_t: float, propellant: str, engines: int, thrust_kn: float, eps: float,
                    reusable: bool, vacuum_built: bool = False) -> float:
    f_total = engines * thrust_kn
    if propellant == "lh2_ntp":
        m_eng = 3.2 + f_total / 95.0
    elif propellant == "xenon_hall":
        m_eng = 0.8 + 0.45 * f_total
    else:
        m_eng = max(f_total / 1150.0, 0.08 * engines)
    m_reuse = min(4.5, 0.6 + 0.012 * prop_t) if reusable else 0.0
    return max(0.6, prop_t * TANK_MASS_FRAC[propellant] * (0.82 if vacuum_built else 1.0) + m_eng
               + 0.004 * (eps - 8.0) + m_reuse + 0.45)


class Atmosphere:
    def __init__(self, body_id: str, elevation_m: float = 0.0, disp: Dispersion = Dispersion(),
                 live_wind_shear_ms: float = 0.0):
        self.b = body_constants(body_id)
        self.body_id = body_id
        self.elev = max(0.0, elevation_m)
        self.disp = disp
        self.live_wind = live_wind_shear_ms

    def h_asl(self, alt_m: float) -> float:
        return max(0.0, alt_m) + self.elev

    def props(self, alt_m: float) -> tuple[float, float, float, float]:
        """(rho, p_amb, T, a_sound) at geometric altitude above R_body."""
        b = self.b
        h = self.h_asl(alt_m)
        top = b["atm_top_m"]
        if b["rho0"] <= 0 or top <= 0:
            return 0.0, 0.0, b["temp0_k"], 300.0
        if h >= top:
            T = max(190.0, b["temp0_k"] - 0.0055 * 12000.0)
            return 0.0, 0.0, T, max(180.0, math.sqrt(b["gamma_R"] * T))
        h_eff = (1.04 if h < 12000.0 else 0.90) * b["H_scale_m"]
        tau = min(1.0, max(0.0, (top - h) / 6000.0))
        ex = math.exp(-h / h_eff) * tau * self.disp.atm
        T = max(190.0, b["temp0_k"] - 0.0055 * min(h, 12000.0))
        return b["rho0"] * ex, b["p0_pa"] * ex, T, max(180.0, math.sqrt(b["gamma_R"] * T))

    def wind(self, alt_m: float, synoptic: bool = True) -> float:
        if self.body_id not in JET:
            return 0.0
        peak, width, amp = JET[self.body_id]
        h = self.h_asl(alt_m)
        z = (h - peak) / width
        if synoptic and self.live_wind != 0.0:
            sign = -1.0 if self.disp.wind < -0.15 else 1.0
            fade = min(1.0, max(0.0, (self.b["atm_top_m"] - h) / 35000.0))
            return sign * self.live_wind * (0.32 + 0.68 * math.exp(-0.5 * z * z)) * fade * (1.0 + 0.10 * self.disp.wind)
        return self.disp.wind * amp * math.exp(-0.5 * z * z)


def ascent_cd(mach: float, fairing_attached: bool, fineness: float) -> float:
    f = min(12.0, max(1.5, fineness))
    cd_base = min(0.34, max(0.14, 0.34 / math.sqrt(f)))
    cd_trans = 0.28 * math.exp(-(((mach - 1.05) / 0.32) ** 2))
    cd_sup = 0.13 / math.sqrt(max(0.3, mach * mach - 0.85)) if mach > 1.25 else 0.0
    return (cd_base + cd_trans + cd_sup) * (1.0 if fairing_attached else 2.75)


def g0() -> float:
    return G0
