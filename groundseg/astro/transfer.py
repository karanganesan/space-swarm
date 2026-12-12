"""Transfer planner: chooses `tof_hours` (and the departure tick) for `launch_transit`.

Mirrors the server's model (/docs/physics §3): 3D patched-conic Lambert evaluated at
(depart_sim_hours, tof_hours) with Oberth ejection/capture burns from circular parking orbits:

    dv_oberth = sqrt(v_inf^2 + v_esc^2) - v_circ,   v_esc = sqrt(2) v_circ

Cases
  * same heliocentric anchor (e.g. LEO -> GEO, LEO -> lunar orbit): Lambert about the anchor body
    (Earth), capture at the destination's central body (Moon) if it differs.
  * different anchors (Earth -> Mars, Earth -> NEA): heliocentric Lambert between anchors.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np

from .constants import BODIES, MU_KM3S2, SIM_HOURS_PER_TICK
from .kepler import Ephemeris
from .lambert import lambert


@dataclass
class TransferSolution:
    from_node: str
    to_node: str
    depart_tick: int
    tof_hours: float
    dv_depart_ms: float
    dv_arrive_ms: float
    dv_total_ms: float
    v_inf_depart_kms: float
    v_inf_arrive_kms: float
    frame: str
    arrive_tick: float

    def as_dict(self) -> dict:
        return asdict(self)


def hohmann(r1_km: float, r2_km: float, mu_km3s2: float) -> tuple[float, float, float]:
    """(tof_hours, dv1_ms, dv2_ms) for a coplanar circular Hohmann transfer."""
    at = 0.5 * (r1_km + r2_km)
    tof_s = math.pi * math.sqrt(at ** 3 / mu_km3s2)
    v1 = math.sqrt(mu_km3s2 / r1_km)
    v2 = math.sqrt(mu_km3s2 / r2_km)
    vp = math.sqrt(mu_km3s2 * (2 / r1_km - 1 / at))
    va = math.sqrt(mu_km3s2 * (2 / r2_km - 1 / at))
    return tof_s / 3600.0, abs(vp - v1) * 1000.0, abs(v2 - va) * 1000.0


def body_mu(body_id: str) -> float:
    if body_id in MU_KM3S2:
        return MU_KM3S2[body_id]
    if body_id in BODIES:
        g0, r_km = BODIES[body_id][0], BODIES[body_id][1]
        return g0 * (r_km * 1000.0) ** 2 / 1e9
    return 0.0


def oberth_dv_ms(v_inf_kms: float, mu: float, r_park_km: float) -> float:
    if mu <= 0 or r_park_km <= 0:
        return v_inf_kms * 1000.0
    v_circ = math.sqrt(mu / r_park_km)
    v_esc = math.sqrt(2.0) * v_circ
    return (math.sqrt(v_inf_kms ** 2 + v_esc ** 2) - v_circ) * 1000.0


class TransferPlanner:
    def __init__(self, catalog: dict):
        self.eph = Ephemeris(catalog)
        self.nodes = self.eph.nodes

    # ------------------------------------------------------------------ geometry helpers
    def anchor(self, node_id: str) -> str:
        """Body that orbits the Sun at the top of this node's hierarchy."""
        el = self.eph.elements[node_id]
        p = el.parent
        if p == "sun":
            return node_id if node_id != "venus_orbit" else "venus"
        if p in ("moon",) or p.startswith(("earth_moon_l", "sun_earth_l")) or p == "earth":
            return "earth"
        return p  # mars, jupiter

    def central(self, node_id: str) -> str:
        el = self.eph.elements[node_id]
        if el.parent == "sun":
            return {"venus_orbit": "venus"}.get(node_id, node_id)
        if el.parent.startswith(("earth_moon_l", "sun_earth_l")):
            return "earth"
        return el.parent

    def parking_radius_km(self, node_id: str) -> float:
        n = self.nodes[node_id]
        el = self.eph.elements[node_id]
        c = self.central(node_id)
        if n.get("kind") == "surface" or c == node_id:
            # treat as departure/arrival from the body's parking orbit
            if c in BODIES:
                return BODIES[c][1] + BODIES[c][8]
            return float(n.get("radius_km") or 1.0) * 1.2
        return el.a_km

    def _anchor_park_km(self, anchor: str, node_id: str) -> float:
        """Parking radius about the heliocentric anchor used for the Oberth burn."""
        if self.central(node_id) == anchor and self.nodes[node_id].get("kind") == "orbital":
            return self.eph.elements[node_id].a_km
        if anchor in BODIES:
            return BODIES[anchor][1] + BODIES[anchor][8]
        n = self.nodes.get(anchor) or self.nodes[node_id]
        return float(n.get("radius_km") or 1.0) * 1.2

    def _state_about(self, node_id: str, tick: float, centre: str) -> tuple[np.ndarray, np.ndarray]:
        r, v = self.eph.state(node_id, tick)
        if centre == "sun":
            return r, v
        cr, cv = self.eph.heliocentric_body_state(centre, tick)
        return r - cr, v - cv

    # ------------------------------------------------------------------ evaluation
    def evaluate(self, from_node: str, to_node: str, depart_tick: float, tof_hours: float) -> TransferSolution:
        a_from, a_to = self.anchor(from_node), self.anchor(to_node)
        arrive_tick = depart_tick + tof_hours / SIM_HOURS_PER_TICK
        tof_s = tof_hours * 3600.0
        if a_from != a_to:
            # heliocentric leg between anchors, Oberth burns at each end
            r1, v_p1 = self.eph.heliocentric_body_state(a_from, depart_tick)
            r2, v_p2 = self.eph.heliocentric_body_state(a_to, arrive_tick)
            v1, v2 = lambert(r1, r2, tof_s, MU_KM3S2["sun"])
            vinf1 = float(np.linalg.norm(v1 - v_p1))
            vinf2 = float(np.linalg.norm(v2 - v_p2))
            dv1 = oberth_dv_ms(vinf1, body_mu(a_from), self._anchor_park_km(a_from, from_node))
            dv2 = oberth_dv_ms(vinf2, body_mu(a_to), self._anchor_park_km(a_to, to_node))
            frame = "heliocentric"
        else:
            centre = a_from
            mu = body_mu(centre)
            r1, vn1 = self._state_about(from_node, depart_tick, centre)
            c_to = self.central(to_node)
            if c_to not in (centre,) and c_to in ("moon",):
                # aim at the Moon's centre, capture into the destination orbit
                r2, vb2 = self.eph.heliocentric_body_state("moon", arrive_tick)
                cr, cv = self.eph.heliocentric_body_state(centre, arrive_tick)
                r2, vb2 = r2 - cr, vb2 - cv
                v1, v2 = lambert(r1, r2, tof_s, mu, ref_normal=np.cross(r1, vn1))
                vinf2 = float(np.linalg.norm(v2 - vb2))
                dv2 = oberth_dv_ms(vinf2, body_mu("moon"), self.parking_radius_km(to_node))
            else:
                r2, vn2 = self._state_about(to_node, arrive_tick, centre)
                v1, v2 = lambert(r1, r2, tof_s, mu, ref_normal=np.cross(r1, vn1))
                vinf2 = float(np.linalg.norm(v2 - vn2))
                dv2 = vinf2 * 1000.0
            vinf1 = float(np.linalg.norm(v1 - vn1))
            dv1 = vinf1 * 1000.0
            frame = f"{centre}-centred"
        return TransferSolution(from_node, to_node, int(depart_tick), float(tof_hours), dv1, dv2, dv1 + dv2,
                                vinf1, vinf2, frame, arrive_tick)

    def porkchop(self, from_node: str, to_node: str, depart_ticks: list[int], tof_hours: list[float]
                 ) -> tuple[TransferSolution | None, np.ndarray]:
        """Grid search; returns (best solution, dv grid [len(depart) x len(tof)] in m/s, NaN = infeasible)."""
        grid = np.full((len(depart_ticks), len(tof_hours)), np.nan)
        best = None
        for i, t0 in enumerate(depart_ticks):
            for j, tof in enumerate(tof_hours):
                try:
                    s = self.evaluate(from_node, to_node, t0, tof)
                except (ValueError, ZeroDivisionError, FloatingPointError):
                    continue
                grid[i, j] = s.dv_total_ms
                if best is None or s.dv_total_ms < best.dv_total_ms:
                    best = s
        return best, grid

    def default_tof_grid(self, from_node: str, to_node: str) -> list[float]:
        """Sensible TOF search range (hours) seeded from a Hohmann estimate."""
        a_from, a_to = self.anchor(from_node), self.anchor(to_node)
        if a_from != a_to:
            r1 = float(np.linalg.norm(self.eph.heliocentric_body_state(a_from, 0)[0]))
            r2 = float(np.linalg.norm(self.eph.heliocentric_body_state(a_to, 0)[0]))
            th, _, _ = hohmann(r1, r2, MU_KM3S2["sun"])
        else:
            mu = body_mu(a_from)
            r1 = float(np.linalg.norm(self._state_about(from_node, 0, a_from)[0]))
            if self.central(to_node) == "moon":
                r2 = float(np.linalg.norm(self._state_about("llo_depot", 0, a_from)[0]))
            else:
                r2 = float(np.linalg.norm(self._state_about(to_node, 0, a_from)[0]))
            th, _, _ = hohmann(r1, r2, mu)
        lo, hi = max(1.0, 0.4 * th), min(200000.0, 1.8 * th)
        n = 48
        return [lo + (hi - lo) * k / (n - 1) for k in range(n)]

    def plan(self, from_node: str, to_node: str, now_tick: int, window_ticks: int = 0,
             tof_grid: list[float] | None = None, depart_step: int = 1) -> TransferSolution | None:
        """Best (depart_tick, tof_hours) departing within [now+1, now+1+window]."""
        tofs = tof_grid or self.default_tof_grid(from_node, to_node)
        departs = list(range(now_tick + 1, now_tick + 2 + window_ticks, max(1, depart_step)))
        best, _ = self.porkchop(from_node, to_node, departs, tofs)
        if best is None:
            return None
        # local refinement around the best TOF
        step = (tofs[1] - tofs[0]) if len(tofs) > 1 else best.tof_hours * 0.1
        fine = [max(1.0, best.tof_hours + step * (k / 10.0)) for k in range(-10, 11)]
        refined, _ = self.porkchop(from_node, to_node, [best.depart_tick], fine)
        return refined if refined and refined.dv_total_ms < best.dv_total_ms else best
