"""J2000 Keplerian ephemeris (/docs/physics §3).

  M(t) = M0 + 2*pi * t_hours / T_hours,   t_hours = tick * 8.64
  E - e sin E = M ;  perifocal -> rotated by (inc, Omega, omega) ; hierarchical parent frames.

Internal frame: heliocentric J2000 *ecliptic* (x, y, z) in km and km/s.
The server's `state_vector.pos_km` is Y-up: server = (x_ecl, z_ecl, -y_ecl)  (see `to_server`).

Primary bodies that are not catalog nodes (Earth, Moon, Jupiter) use standard J2000 elements;
`validate_against_catalog` reports residuals versus the catalog's own state vectors.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

import numpy as np

from .constants import AU_KM, MU_KM3S2, SIM_HOURS_PER_TICK

TAU = 2.0 * math.pi
D2R = math.pi / 180.0


@dataclass(frozen=True)
class Elements:
    a_km: float
    e: float
    inc_deg: float
    raan_deg: float
    argp_deg: float
    m0_deg: float
    period_h: float
    parent: str

    def mean_anomaly(self, t_hours: float) -> float:
        if self.period_h <= 0:
            return self.m0_deg * D2R
        return (self.m0_deg * D2R + TAU * t_hours / self.period_h) % TAU


def solve_kepler(M: float, e: float, tol: float = 1e-13) -> float:
    """Eccentric anomaly for 0 <= e < 1 (Newton with a robust start)."""
    M = math.remainder(M, TAU)
    E = M if e < 0.8 else math.copysign(math.pi, M) if M != 0 else 0.0
    for _ in range(60):
        f = E - e * math.sin(E) - M
        fp = 1.0 - e * math.cos(E)
        dE = -f / fp
        E += dE
        if abs(dE) < tol:
            break
    return E


def true_from_mean(M: float, e: float) -> float:
    E = solve_kepler(M, e)
    return 2.0 * math.atan2(math.sqrt(1 + e) * math.sin(E / 2), math.sqrt(1 - e) * math.cos(E / 2))


def _rot(raan: float, inc: float, argp: float) -> np.ndarray:
    cO, sO, ci, si, cw, sw = math.cos(raan), math.sin(raan), math.cos(inc), math.sin(inc), math.cos(argp), math.sin(argp)
    return np.array([
        [cO * cw - sO * sw * ci, -cO * sw - sO * cw * ci, sO * si],
        [sO * cw + cO * sw * ci, -sO * sw + cO * cw * ci, -cO * si],
        [sw * si, cw * si, ci],
    ])


def state_from_elements(el: Elements, t_hours: float, mu_km3s2: float | None,
                        nu_offset_rad: float = 0.0, a_override_km: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Position/velocity relative to the parent (ecliptic axes, km, km/s)."""
    a = a_override_km if a_override_km is not None else el.a_km
    e = el.e
    M = el.mean_anomaly(t_hours)
    E = solve_kepler(M, e)
    if nu_offset_rad:
        nu = 2.0 * math.atan2(math.sqrt(1 + e) * math.sin(E / 2), math.sqrt(1 - e) * math.cos(E / 2)) + nu_offset_rad
        E = 2.0 * math.atan2(math.sqrt(1 - e) * math.sin(nu / 2), math.sqrt(1 + e) * math.cos(nu / 2))
    x_p = a * (math.cos(E) - e)
    y_p = a * math.sqrt(1 - e * e) * math.sin(E)
    # mean motion from the published period (what the server propagates with)
    n = TAU / (el.period_h * 3600.0) if el.period_h > 0 else 0.0
    if mu_km3s2 and n == 0.0:
        n = math.sqrt(mu_km3s2 / a ** 3)
    Edot = n / (1 - e * math.cos(E)) if n else 0.0
    vx_p = -a * math.sin(E) * Edot
    vy_p = a * math.sqrt(1 - e * e) * math.cos(E) * Edot
    R = _rot(el.raan_deg * D2R, el.inc_deg * D2R, el.argp_deg * D2R)
    return R @ np.array([x_p, y_p, 0.0]), R @ np.array([vx_p, vy_p, 0.0])


def to_server(v: np.ndarray) -> np.ndarray:
    return np.array([v[0], v[2], -v[1]])


def from_server(v: Iterable[float]) -> np.ndarray:
    x, y, z = v
    return np.array([x, -z, y])


# J2000 elements of primaries that are not catalog nodes (a in km).
# Earth: fitted to the server's catalog state vectors at tick 0 to 0.15 km
# (a, e from JPL; i, Omega, varpi, L from the Standish table).
_EARTH = Elements(1.00000261 * AU_KM, 0.01671123, 0.00005, -11.26064, 102.94719 + 11.26064,
                  100.46435 - 102.94719, 0.0, "sun")
_MOON = Elements(384_400.0, 0.0549, 5.145, 125.08, 318.15, 135.27, 655.728, "earth")
_JUPITER = Elements(5.20288700 * AU_KM, 0.04838624, 1.30439695, 100.47390909, 14.72847983 - 100.47390909,
                    34.39644051 - 14.72847983, 0.0, "sun")


def _period_h(a_km: float, mu: float) -> float:
    return TAU * math.sqrt(a_km ** 3 / mu) / 3600.0


_EARTH = Elements(**{**_EARTH.__dict__, "period_h": _period_h(_EARTH.a_km, MU_KM3S2["sun"])})
_JUPITER = Elements(**{**_JUPITER.__dict__, "period_h": _period_h(_JUPITER.a_km, MU_KM3S2["sun"])})


class Ephemeris:
    """Heliocentric ecliptic positions of catalog nodes and parent frames at any tick."""

    def __init__(self, catalog: dict):
        self.nodes = {n["id"]: n for n in catalog["nodes"]}
        self.elements: dict[str, Elements] = {}
        for nid, n in self.nodes.items():
            oe = n.get("orbital_elements")
            if not oe:
                continue
            parent = oe.get("parent") or "sun"
            a = float(oe["a"]) * (AU_KM if parent == "sun" else 1.0)
            self.elements[nid] = Elements(a, float(oe["e"]), float(oe["inc_deg"]), float(oe["lon_asc_node_deg"]),
                                          float(oe["arg_periapsis_deg"]), float(oe["mean_anomaly_0_deg"]),
                                          float(oe["period_hours"]), parent)
        mars = self.elements.get("mars")
        self.primaries: dict[str, Elements] = {"earth": _EARTH, "moon": _MOON, "jupiter": _JUPITER}
        if mars:
            self.primaries["mars"] = mars

    # -------------------------------------------------------------- frames
    def frame_state(self, frame: str, tick: float) -> tuple[np.ndarray, np.ndarray]:
        """Heliocentric state of a parent frame's origin."""
        t = tick * SIM_HOURS_PER_TICK
        if frame == "sun":
            return np.zeros(3), np.zeros(3)
        if frame in ("earth", "mars", "jupiter"):
            return state_from_elements(self.primaries[frame], t, MU_KM3S2["sun"])
        if frame == "moon":
            er, ev = self.frame_state("earth", tick)
            r, v = state_from_elements(_MOON, t, MU_KM3S2["earth"])
            return er + r, ev + v
        if frame.startswith("earth_moon_l"):
            # Lagrange frames ride the Earth-Moon line; the node's own elements carry the geometry.
            return self.frame_state("earth", tick)
        if frame in ("sun_earth_l1", "sun_earth_l2"):
            return self.frame_state("earth", tick)
        raise KeyError(f"unknown parent frame {frame}")

    def state(self, node_id: str, tick: float) -> tuple[np.ndarray, np.ndarray]:
        """Heliocentric ecliptic (km, km/s) of a node at a (fractional) tick."""
        el = self.elements[node_id]
        n = self.nodes[node_id]
        t = tick * SIM_HOURS_PER_TICK
        parent = el.parent
        if n.get("kind") == "surface" and parent in ("earth", "moon") and el.period_h >= 0 and node_id not in ("mars", "venus"):
            # surface sites sit on the parent body: use the body centre (+ radius offset is irrelevant for transfers)
            return self.frame_state(parent, tick)
        if parent == "sun":
            return state_from_elements(el, t, MU_KM3S2["sun"])
        if parent.startswith("earth_moon_l"):
            er, ev = self.frame_state("earth", tick)
            which = parent[-1]
            if which in ("4", "5"):
                r, v = state_from_elements(_MOON, t, MU_KM3S2["earth"],
                                           nu_offset_rad=(60.0 if which == "4" else -60.0) * D2R)
            else:
                r, v = state_from_elements(_MOON, t, MU_KM3S2["earth"])
                r, v = r * (el.a_km / _MOON.a_km), v * (el.a_km / _MOON.a_km)
            return er + r, ev + v
        if parent in ("sun_earth_l1", "sun_earth_l2"):
            er, ev = self.frame_state("earth", tick)
            u = er / np.linalg.norm(er)
            sign = -1.0 if parent.endswith("1") else 1.0
            return er + sign * el.a_km * u, ev
        pr, pv = self.frame_state(parent, tick)
        mu = MU_KM3S2.get(parent)
        r, v = state_from_elements(el, t, mu)
        return pr + r, pv + v

    def central_body(self, node_id: str) -> str:
        """Which gravitating body a node orbits (for patched conics)."""
        el = self.elements[node_id]
        if el.parent == "sun":
            return node_id if node_id in ("mars", "venus", "mercury") else "sun"
        if el.parent.startswith(("earth_moon_l", "sun_earth_l")):
            return "earth"
        return el.parent

    def heliocentric_body_state(self, body: str, tick: float) -> tuple[np.ndarray, np.ndarray]:
        if body in self.primaries:
            return self.frame_state(body, tick)
        return self.state(body, tick)


def validate_against_catalog(catalog: dict) -> list[tuple[str, float, float]]:
    """[(node_id, position error km, error as fraction of earth_dist)] at the catalog's tick."""
    eph = Ephemeris(catalog)
    tick = float(catalog.get("tick", 0))
    out = []
    for nid, n in eph.nodes.items():
        sv = n.get("state_vector")
        if not sv or nid not in eph.elements:
            continue
        mine = to_server(eph.state(nid, tick)[0])
        err = float(np.linalg.norm(mine - np.array(sv["pos_km"])))
        dist = max(1.0, float(sv.get("earth_dist_km") or 1.0))
        out.append((nid, err, err / dist))
    return sorted(out, key=lambda x: -x[1])
