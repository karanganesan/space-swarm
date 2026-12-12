"""Transfer planner: chooses `tof_hours` (and the departure tick) for `launch_transit`.

Mirrors the server's model (/docs/physics §3): 3D patched-conic Lambert evaluated at
(depart_sim_hours, tof_hours) with Oberth ejection/capture burns from circular parking orbits:

    dv_oberth = sqrt(v_inf^2 + v_esc^2) - v_circ,   v_esc = sqrt(2) v_circ

Cases
  * same heliocentric anchor (e.g. LEO -> GEO, LEO -> lunar orbit, Jupiter orbit -> Io/Europa/
    Ganymede/Callisto, LMO -> Phobos/Deimos): Lambert about the anchor body, with Oberth
    escape/capture at any non-anchor gravitating central body (Moon, Galilean moons, etc.).
  * different anchors (Earth -> Mars, Earth -> NEA, Earth -> Jupiter): heliocentric Lambert
    between anchors.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np

from .constants import BODIES, G0, MU_KM3S2, SIM_HOURS_PER_TICK
from .kepler import Ephemeris
from .lambert import lambert

VALID_TRANSFER_MODES = ("lambert", "hohmann", "fast_burn", "low_energy")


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


def sep_thrust_kn(power_kw: float, isp_s: float = 2900.0) -> float:
    """Solar-Electric Propulsion (`xenon_hall`) jet-power thrust cap in kN (/docs/physics §3)."""
    if isp_s <= 0:
        raise ValueError("isp_s must be positive")
    if power_kw <= 0:
        return 0.0
    return (2.0 * 0.65 * float(power_kw)) / (float(isp_s) * G0)


def tsiolkovsky_prop_t(m0_t: float, dv_ms: float, isp_s: float) -> float:
    """Propellant mass (tonnes) required for `dv_ms` from initial mass `m0_t` at `isp_s`."""
    if isp_s <= 0:
        raise ValueError("isp_s must be positive")
    if m0_t <= 0 or dv_ms <= 0:
        return 0.0
    return float(m0_t) * (1.0 - math.exp(-float(dv_ms) / (float(isp_s) * G0)))


def check_vehicle_feasibility(vehicle: Any, dv_ms: float, payload_t: float = 0.0,
                              stage_start: int = 0) -> dict:
    """Evaluate whether `vehicle` (VehicleModel or server blueprint dict) can perform `dv_ms`.

    Returns available stage Δv, required propellant, remaining margins, per-stage breakdown,
    and boolean `feasible`.
    """
    from ..twin.vehicle import VehicleModel

    req_dv = max(0.0, float(dv_ms))
    pay_t = max(0.0, float(payload_t))
    start_idx = max(0, int(stage_start))

    if isinstance(vehicle, dict):
        if not vehicle.get("stages") and float(vehicle.get("propellant_capacity_t") or 0.0) > 0:
            prop_cap = float(vehicle["propellant_capacity_t"])
            dry_t = float(vehicle.get("dry_mass_t") or 0.0)
            isp_s = float(vehicle.get("isp_s") or vehicle.get("high_thrust_isp_s") or 342.0)
            m0 = dry_t + prop_cap + pay_t
            mf = dry_t + pay_t
            avail_dv = (isp_s * G0 * math.log(m0 / mf)) if (m0 > mf > 0) else 0.0
            feasible = avail_dv >= req_dv
            if feasible:
                req_prop = tsiolkovsky_prop_t(m0, req_dv, isp_s)
            else:
                rem_dv = req_dv - avail_dv
                req_prop = prop_cap + (mf * (math.exp(rem_dv / (isp_s * G0)) - 1.0) if isp_s > 0 else math.inf)
            return {
                "feasible": feasible,
                "required_dv_ms": req_dv,
                "available_dv_ms": avail_dv,
                "margin_dv_ms": avail_dv - req_dv,
                "available_prop_t": prop_cap,
                "required_prop_t": req_prop,
                "remaining_prop_t": prop_cap - req_prop,
                "payload_t": pay_t,
                "stage_start": start_idx,
                "stages": [{
                    "name": vehicle.get("name", "Stage-1"),
                    "isp_vac_s": isp_s,
                    "available_dv_ms": avail_dv,
                    "prop_capacity_t": prop_cap,
                    "prop_used_t": min(prop_cap, req_prop),
                }],
            }
        vm = VehicleModel.from_blueprint(vehicle)
    else:
        vm = vehicle

    active = list(vm.stages[start_idx:])
    if not active:
        return {
            "feasible": req_dv <= 0.0,
            "required_dv_ms": req_dv,
            "available_dv_ms": 0.0,
            "margin_dv_ms": -req_dv,
            "available_prop_t": 0.0,
            "required_prop_t": 0.0 if req_dv <= 0.0 else math.inf,
            "remaining_prop_t": 0.0 if req_dv <= 0.0 else -math.inf,
            "payload_t": pay_t,
            "stage_start": start_idx,
            "stages": [],
        }

    fairing_t = float(vm.fairing.get("mass_t") or 0.0) if (start_idx == 0 and vm.fairing) else 0.0
    upper_fixed_t = vm.other_dry_t + pay_t

    stage_records: list[dict] = []
    stage_dvs: list[float] = []
    stage_m0s: list[float] = []
    stage_mfs: list[float] = []

    for i, st in enumerate(active):
        mass_above = upper_fixed_t + sum(s.dry_t + s.prop_t for s in active[i + 1:])
        if i == 0:
            mass_above += fairing_t
        m0 = mass_above + st.dry_t + st.prop_t
        mf = mass_above + st.dry_t
        isp = st.isp_vac
        dv_i = (isp * G0 * math.log(m0 / mf)) if (m0 > mf > 0 and isp > 0) else 0.0
        stage_dvs.append(dv_i)
        stage_m0s.append(m0)
        stage_mfs.append(mf)

    available_dv_ms = sum(stage_dvs)
    available_prop_t = sum(s.prop_t for s in active)
    feasible = available_dv_ms >= req_dv

    rem_dv = req_dv
    required_prop_t = 0.0
    for i, st in enumerate(active):
        if rem_dv <= 0.0:
            used = 0.0
        elif rem_dv <= stage_dvs[i]:
            used = tsiolkovsky_prop_t(stage_m0s[i], rem_dv, st.isp_vac)
            rem_dv = 0.0
        else:
            used = st.prop_t
            rem_dv -= stage_dvs[i]
        required_prop_t += used
        stage_records.append({
            "name": st.name,
            "propellant": st.propellant,
            "isp_vac_s": st.isp_vac,
            "available_dv_ms": stage_dvs[i],
            "prop_capacity_t": st.prop_t,
            "prop_used_t": used,
        })

    if rem_dv > 0.0:
        last_isp = active[-1].isp_vac
        last_mf = stage_mfs[-1]
        shortfall_t = last_mf * (math.exp(rem_dv / (last_isp * G0)) - 1.0) if last_isp > 0 else math.inf
        required_prop_t += shortfall_t

    return {
        "feasible": feasible,
        "required_dv_ms": req_dv,
        "available_dv_ms": available_dv_ms,
        "margin_dv_ms": available_dv_ms - req_dv,
        "available_prop_t": available_prop_t,
        "required_prop_t": required_prop_t,
        "remaining_prop_t": available_prop_t - required_prop_t,
        "payload_t": pay_t,
        "stage_start": start_idx,
        "stages": stage_records,
    }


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
        """Gravitating central body for `node_id` (including Moon and Galilean moons)."""
        el = self.eph.elements[node_id]
        n = self.nodes[node_id]
        body_id = n.get("body_id")
        if el.parent == "sun":
            return {"venus_orbit": "venus"}.get(node_id, node_id)
        if el.parent.startswith(("earth_moon_l", "sun_earth_l")):
            return "earth"
        if body_id and body_id != el.parent and body_id in BODIES:
            return body_id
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

    def _body_state_about(self, body: str, tick: float, centre: str) -> tuple[np.ndarray, np.ndarray]:
        br, bv = self.eph.heliocentric_body_state(body, tick)
        if centre == "sun":
            return br, bv
        cr, cv = self.eph.heliocentric_body_state(centre, tick)
        return br - cr, bv - cv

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
            c_from, c_to = self.central(from_node), self.central(to_node)
            if c_from != centre:
                r1, vb1 = self._body_state_about(c_from, depart_tick, centre)
            else:
                r1, vb1 = self._state_about(from_node, depart_tick, centre)

            if c_to != centre:
                r2, vb2 = self._body_state_about(c_to, arrive_tick, centre)
            else:
                r2, vb2 = self._state_about(to_node, arrive_tick, centre)

            v1, v2 = lambert(r1, r2, tof_s, mu, ref_normal=np.cross(r1, vb1))
            vinf1 = float(np.linalg.norm(v1 - vb1))
            vinf2 = float(np.linalg.norm(v2 - vb2))

            if c_from != centre and body_mu(c_from) > 0:
                dv1 = oberth_dv_ms(vinf1, body_mu(c_from), self.parking_radius_km(from_node))
            else:
                dv1 = vinf1 * 1000.0

            if c_to != centre and body_mu(c_to) > 0:
                dv2 = oberth_dv_ms(vinf2, body_mu(c_to), self.parking_radius_km(to_node))
            else:
                dv2 = vinf2 * 1000.0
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

    def default_tof_grid(self, from_node: str, to_node: str, transfer_mode: str = "lambert") -> list[float]:
        """Sensible TOF search range (hours) seeded from a Hohmann estimate."""
        if transfer_mode not in VALID_TRANSFER_MODES:
            raise ValueError(f"unknown transfer_mode {transfer_mode!r}; expected one of {VALID_TRANSFER_MODES}")
        a_from, a_to = self.anchor(from_node), self.anchor(to_node)
        if a_from != a_to:
            r1 = float(np.linalg.norm(self.eph.heliocentric_body_state(a_from, 0)[0]))
            r2 = float(np.linalg.norm(self.eph.heliocentric_body_state(a_to, 0)[0]))
            th, _, _ = hohmann(r1, r2, MU_KM3S2["sun"])
        else:
            mu = body_mu(a_from)
            c_from, c_to = self.central(from_node), self.central(to_node)
            r1_vec = (self._body_state_about(c_from, 0, a_from)[0]
                      if c_from != a_from else self._state_about(from_node, 0, a_from)[0])
            r2_vec = (self._body_state_about(c_to, 0, a_from)[0]
                      if c_to != a_from else self._state_about(to_node, 0, a_from)[0])
            r1 = float(np.linalg.norm(r1_vec))
            r2 = float(np.linalg.norm(r2_vec))
            if r1 < 1.0:
                r1 = self.parking_radius_km(from_node)
            if r2 < 1.0:
                r2 = self.parking_radius_km(to_node)
            th, _, _ = hohmann(r1, r2, mu)

        if transfer_mode == "fast_burn":
            lo, hi, n = max(1.0, 0.15 * th), min(200000.0, 1.05 * th), 48
        elif transfer_mode == "low_energy":
            lo, hi, n = max(1.0, 0.7 * th), min(200000.0, 3.0 * th), 64
        else:
            lo, hi, n = max(1.0, 0.4 * th), min(200000.0, 1.8 * th), 48
        if hi <= lo:
            hi = min(200000.0, lo + max(1.0, 0.5 * th))
        return [lo + (hi - lo) * k / (n - 1) for k in range(n)]

    def _collect_candidates(self, from_node: str, to_node: str, departs: list[int],
                            tofs: list[float]) -> list[TransferSolution]:
        out: list[TransferSolution] = []
        for t0 in departs:
            for tof in tofs:
                try:
                    out.append(self.evaluate(from_node, to_node, t0, tof))
                except (ValueError, ZeroDivisionError, FloatingPointError):
                    continue
        return out

    def plan(self, from_node: str, to_node: str, now_tick: int, window_ticks: int = 0,
             tof_grid: list[float] | None = None, depart_step: int = 1,
             transfer_mode: str = "lambert", max_dv_ms: float | None = None) -> TransferSolution | None:
        """Best (depart_tick, tof_hours) departing within [now+1, now+1+window].

        `transfer_mode`:
          * `"lambert"` / `"hohmann"`: minimizes total Δv (subject to optional `max_dv_ms`).
          * `"fast_burn"`: minimizes `tof_hours` subject to `max_dv_ms` (or 1.5x minimum-Δv budget if omitted).
          * `"low_energy"`: widens the TOF window toward longer low-energy transfers and minimizes Δv.
        """
        if transfer_mode not in VALID_TRANSFER_MODES:
            raise ValueError(f"unknown transfer_mode {transfer_mode!r}; expected one of {VALID_TRANSFER_MODES}")

        tofs = tof_grid or self.default_tof_grid(from_node, to_node, transfer_mode=transfer_mode)
        departs = list(range(now_tick + 1, now_tick + 2 + window_ticks, max(1, depart_step)))

        if transfer_mode in ("lambert", "hohmann", "low_energy") and max_dv_ms is None:
            best, _ = self.porkchop(from_node, to_node, departs, tofs)
            if best is None:
                return None
            step = (tofs[1] - tofs[0]) if len(tofs) > 1 else best.tof_hours * 0.1
            fine = [max(1.0, best.tof_hours + step * (k / 10.0)) for k in range(-10, 11)]
            refined, _ = self.porkchop(from_node, to_node, [best.depart_tick], fine)
            return refined if refined and refined.dv_total_ms < best.dv_total_ms else best

        candidates = self._collect_candidates(from_node, to_node, departs, tofs)
        if not candidates:
            return None

        if transfer_mode == "fast_burn":
            dv_cap = float(max_dv_ms) if max_dv_ms is not None else max(
                min(c.dv_total_ms for c in candidates) * 1.5,
                min(c.dv_total_ms for c in candidates) + 1500.0,
            )
            eligible = [c for c in candidates if c.dv_total_ms <= dv_cap]
            if not eligible:
                return None
            best = min(eligible, key=lambda c: (c.tof_hours, c.dv_total_ms))
            step = (tofs[1] - tofs[0]) if len(tofs) > 1 else best.tof_hours * 0.1
            fine = [max(1.0, best.tof_hours + step * (k / 10.0)) for k in range(-10, 11)]
            fine_cands = [c for c in self._collect_candidates(from_node, to_node, [best.depart_tick], fine)
                          if c.dv_total_ms <= dv_cap]
            if fine_cands:
                refined = min(fine_cands, key=lambda c: (c.tof_hours, c.dv_total_ms))
                if (refined.tof_hours, refined.dv_total_ms) < (best.tof_hours, best.dv_total_ms):
                    return refined
            return best

        # lambert / hohmann / low_energy with explicit max_dv_ms cap
        eligible = [c for c in candidates if c.dv_total_ms <= float(max_dv_ms)]
        if not eligible:
            return None
        best = min(eligible, key=lambda c: c.dv_total_ms)
        step = (tofs[1] - tofs[0]) if len(tofs) > 1 else best.tof_hours * 0.1
        fine = [max(1.0, best.tof_hours + step * (k / 10.0)) for k in range(-10, 11)]
        fine_cands = [c for c in self._collect_candidates(from_node, to_node, [best.depart_tick], fine)
                      if c.dv_total_ms <= float(max_dv_ms)]
        if fine_cands:
            refined = min(fine_cands, key=lambda c: c.dv_total_ms)
            if refined.dv_total_ms < best.dv_total_ms:
                return refined
        return best
