"""Zero-hardcoding dynamic solar-system resolver, synodic windowing, and CW rendezvous estimator.

Loads ALL 50 Earth spaceports, ALL 96+ solar-system nodes, and arbitrary Land-Anywhere
coordinates (`site:<body_id>:<lat>:<lon>`) purely from `/v1/catalog` (`spacerace-docs/catalog.json`).
Never hardcodes any home spaceport (e.g. Jiuquan) or fixed planet roster.

Includes:
  * `SolarSystemCatalog`: dynamic body, node, and spaceport resolution + opposite-longitude
    ground-dish and equatorial spaceport selectors.
  * `synodic_window_ticks(catalog, from_node, to_node)`: exact synodic phasing period in ticks
    (Max Fagin auto-windowing for `TransferPlanner`).
  * `cw_two_impulse_dv(x0, y0, vx0, vy0, n, tof_s, x_tgt=0.0, y_tgt=-30.0)`: closed-form 2x2
    Clohessy-Wiltshire two-impulse rendezvous burn estimator.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from .constants import AU_KM, BODIES, MU_KM3S2, SIM_HOURS_PER_TICK
from .kepler import _EARTH, _JUPITER, _MOON

SOLAR_CONSTANT_WM2 = 1361.0
MAX_MATCH_TICKS = 10_080

# Heliocentric parent anchors whose primary orbital periods come from J2000 primaries
_PRIMARY_HELIOCENTRIC_PERIOD_H: dict[str, float] = {
    "earth": float(_EARTH.period_h),
    "jupiter": float(_JUPITER.period_h),
}
_EARTH_SUBSYSTEM_PARENTS = frozenset({
    "earth",
    "moon",
    "earth_moon_l1",
    "earth_moon_l2",
    "earth_moon_l4",
    "earth_moon_l5",
    "sun_earth_l1",
    "sun_earth_l2",
})


@dataclass(frozen=True)
class SpaceportInfo:
    id: str
    name: str
    region: str
    archetype: str
    lat_deg: float
    lon_deg: float
    elevation_m: float
    min_azimuth_deg: float
    max_azimuth_deg: float
    manufacturing_cost_mult: float
    propellant_cost_mult: float
    base_clear_weather_prob: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NodeInfo:
    id: str
    name: str
    kind: str
    body_id: str
    gravity_ms2: float
    radius_km: float
    has_atmosphere: bool
    ambient_temp_k: float
    solar_flux: float
    irradiance_wm2: float
    helio_r_au: float
    light_time_s: float
    is_market_hub: bool
    lighting_mode: str
    orbital_elements: dict[str, Any]
    lat_deg: float | None = None
    lon_deg: float | None = None
    is_land_anywhere: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_land_anywhere_site(node_id: str) -> tuple[str, float, float] | None:
    """Parse `site:<body_id>:<lat>:<lon>` -> `(body_id, lat_deg, lon_deg)`, or None."""
    if not isinstance(node_id, str) or not node_id.startswith("site:"):
        return None
    parts = node_id.split(":")
    if len(parts) != 4:
        return None
    body_id = parts[1].strip()
    if not body_id:
        return None
    try:
        lat = float(parts[2])
        lon = float(parts[3])
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return body_id, lat, lon


def angular_lon_separation_deg(lon1_deg: float, lon2_deg: float) -> float:
    """Shortest longitudinal angular separation in `[0, 180]` degrees."""
    diff = abs((float(lon1_deg) - float(lon2_deg) + 180.0) % 360.0 - 180.0)
    return round(diff, 4)


class SolarSystemCatalog:
    """Dynamic resolver over `/v1/catalog` spaceports, nodes, bodies, and Land-Anywhere sites."""

    def __init__(self, catalog: dict[str, Any]):
        self.catalog = catalog
        self._spaceports: dict[str, SpaceportInfo] = {}
        for p in catalog.get("earth_spaceports") or []:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            sp = SpaceportInfo(
                id=str(p["id"]),
                name=str(p.get("name") or p["id"]),
                region=str(p.get("region") or ""),
                archetype=str(p.get("archetype") or ""),
                lat_deg=float(p.get("lat_deg", 0.0)),
                lon_deg=float(p.get("lon_deg", 0.0)),
                elevation_m=float(p.get("elevation_m", 0.0)),
                min_azimuth_deg=float(p.get("min_azimuth_deg", 0.0)),
                max_azimuth_deg=float(p.get("max_azimuth_deg", 180.0)),
                manufacturing_cost_mult=float(p.get("manufacturing_cost_mult", 1.0)),
                propellant_cost_mult=float(p.get("propellant_cost_mult", 1.0)),
                base_clear_weather_prob=float(p.get("base_clear_weather_prob", 0.75)),
            )
            self._spaceports[sp.id] = sp

        self._nodes: dict[str, NodeInfo] = {}
        self._by_body: dict[str, list[NodeInfo]] = {}
        for n in catalog.get("nodes") or []:
            if not isinstance(n, dict) or not n.get("id"):
                continue
            sv = n.get("state_vector") or {}
            oe = dict(n.get("orbital_elements") or {})
            helio_r = float(sv.get("helio_r_au") or 1.0)
            solar_flux = float(n.get("solar_flux") if n.get("solar_flux") is not None else (1.0 / max(0.05, helio_r) ** 2))
            irrad = float(sv.get("irradiance_wm2") if sv.get("irradiance_wm2") is not None else (SOLAR_CONSTANT_WM2 * solar_flux))
            info = NodeInfo(
                id=str(n["id"]),
                name=str(n.get("name") or n["id"]),
                kind=str(n.get("kind") or "orbital"),
                body_id=str(n.get("body_id") or n["id"]),
                gravity_ms2=float(n.get("gravity_ms2", 0.0)),
                radius_km=float(n.get("radius_km", 0.0)),
                has_atmosphere=bool(n.get("has_atmosphere", False)),
                ambient_temp_k=float(n.get("ambient_temp_k", 250.0)),
                solar_flux=solar_flux,
                irradiance_wm2=irrad,
                helio_r_au=helio_r,
                light_time_s=float(sv.get("light_time_s", 0.0)),
                is_market_hub=bool(n.get("is_market_hub", False)),
                lighting_mode=str(n.get("lighting_mode") or "continuous_orbital"),
                orbital_elements=oe,
                lat_deg=float(oe["lat_deg"]) if oe.get("lat_deg") is not None else None,
                lon_deg=float(oe["lon_deg"]) if oe.get("lon_deg") is not None else None,
                is_land_anywhere=False,
            )
            self._nodes[info.id] = info
            self._by_body.setdefault(info.body_id, []).append(info)

    # -- Spaceports --------------------------------------------------------------------
    def all_spaceports(self) -> list[SpaceportInfo]:
        return [self._spaceports[k] for k in sorted(self._spaceports)]

    def get_spaceport(self, spaceport_id: str) -> SpaceportInfo:
        if spaceport_id not in self._spaceports:
            raise KeyError(f"unknown Earth spaceport {spaceport_id!r}")
        return self._spaceports[spaceport_id]

    def find_equatorial_spaceports(self, *, max_abs_lat_deg: float = 15.0, limit: int = 5) -> list[SpaceportInfo]:
        """Rank low-latitude spaceports for minimal GEO/interplanetary plane-change penalty."""
        cands = [sp for sp in self._spaceports.values() if abs(sp.lat_deg) <= float(max_abs_lat_deg)]
        if not cands:
            cands = list(self._spaceports.values())
        cands.sort(key=lambda sp: (abs(sp.lat_deg), sp.manufacturing_cost_mult, -sp.base_clear_weather_prob, sp.id))
        return cands[:limit]

    def find_opposite_longitude_spaceports(
        self,
        existing_spaceport_ids: str | list[str],
        *,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Select spaceports maximizing longitudinal gap from existing ground dishes for 24/7 high-gain pass."""
        if isinstance(existing_spaceport_ids, str):
            owned = [existing_spaceport_ids]
        else:
            owned = list(existing_spaceport_ids)
        owned_set = set(owned)
        owned_lons = [self._spaceports[s].lon_deg for s in owned if s in self._spaceports]
        if not owned_lons:
            owned_lons = [0.0]

        ranked: list[dict[str, Any]] = []
        for sp in self._spaceports.values():
            if sp.id in owned_set:
                continue
            min_sep = min(angular_lon_separation_deg(sp.lon_deg, lon) for lon in owned_lons)
            # Ideal antipodal placement is 180 deg for 1 dish, 120 deg for 2 dishes
            ideal_sep = 180.0 / max(1, len(owned_lons)) if len(owned_lons) <= 1 else 120.0
            dist_from_ideal = abs(min_sep - ideal_sep)
            ranked.append({
                "spaceport": sp,
                "spaceport_id": sp.id,
                "min_lon_separation_deg": round(min_sep, 2),
                "dist_from_ideal_deg": round(dist_from_ideal, 2),
                "abs_lat_deg": round(abs(sp.lat_deg), 3),
                "manufacturing_cost_mult": sp.manufacturing_cost_mult,
                "base_clear_weather_prob": sp.base_clear_weather_prob,
            })

        ranked.sort(
            key=lambda x: (
                -x["min_lon_separation_deg"],
                x["abs_lat_deg"],
                -x["base_clear_weather_prob"],
                x["manufacturing_cost_mult"],
                x["spaceport_id"],
            )
        )
        return ranked[:limit]

    # -- Nodes & Bodies ----------------------------------------------------------------
    def all_nodes(self) -> list[NodeInfo]:
        return [self._nodes[k] for k in sorted(self._nodes)]

    def all_body_ids(self) -> list[str]:
        return sorted(self._by_body)

    def nodes_for_body(self, body_id: str) -> list[NodeInfo]:
        return list(self._by_body.get(body_id, ()))

    def _reference_node_for_body(self, body_id: str) -> NodeInfo:
        if body_id in self._nodes:
            return self._nodes[body_id]
        nodes = self._by_body.get(body_id) or []
        if not nodes:
            raise KeyError(f"unknown solar-system body {body_id!r}")
        surface = [n for n in nodes if n.kind in ("surface", "asteroid")]
        return surface[0] if surface else nodes[0]

    def resolve_node(self, node_id: str) -> NodeInfo:
        """Resolve any catalog node, Earth spaceport (`earth_*`), or Land-Anywhere `site:body:lat:lon`."""
        if node_id in self._nodes:
            return self._nodes[node_id]

        if node_id in self._spaceports:
            sp = self._spaceports[node_id]
            earth = self._reference_node_for_body("earth")
            return NodeInfo(
                id=sp.id,
                name=sp.name,
                kind="surface",
                body_id="earth",
                gravity_ms2=earth.gravity_ms2,
                radius_km=earth.radius_km,
                has_atmosphere=True,
                ambient_temp_k=earth.ambient_temp_k,
                solar_flux=earth.solar_flux,
                irradiance_wm2=earth.irradiance_wm2,
                helio_r_au=earth.helio_r_au,
                light_time_s=earth.light_time_s,
                is_market_hub=True,
                lighting_mode=earth.lighting_mode,
                orbital_elements=dict(earth.orbital_elements),
                lat_deg=sp.lat_deg,
                lon_deg=sp.lon_deg,
                is_land_anywhere=False,
            )

        parsed = parse_land_anywhere_site(node_id)
        if parsed is not None:
            body_id, lat_deg, lon_deg = parsed
            ref = self._reference_node_for_body(body_id)
            oe = dict(ref.orbital_elements)
            oe["lat_deg"] = lat_deg
            oe["lon_deg"] = lon_deg
            return NodeInfo(
                id=node_id,
                name=f"Site on {body_id} ({lat_deg:+.2f}, {lon_deg:+.2f})",
                kind="surface",
                body_id=body_id,
                gravity_ms2=ref.gravity_ms2,
                radius_km=ref.radius_km,
                has_atmosphere=ref.has_atmosphere,
                ambient_temp_k=ref.ambient_temp_k,
                solar_flux=ref.solar_flux,
                irradiance_wm2=ref.irradiance_wm2,
                helio_r_au=ref.helio_r_au,
                light_time_s=ref.light_time_s,
                is_market_hub=False,
                lighting_mode=ref.lighting_mode,
                orbital_elements=oe,
                lat_deg=lat_deg,
                lon_deg=lon_deg,
                is_land_anywhere=True,
            )

        raise KeyError(f"unknown node or site {node_id!r}")

    def resolve_body(self, body_id: str) -> dict[str, Any]:
        """Resolve physical parameters for any body in `/v1/catalog`."""
        ref = self._reference_node_for_body(body_id)
        r_km = ref.radius_km
        r_m = r_km * 1000.0
        g0 = ref.gravity_ms2
        if body_id in MU_KM3S2:
            mu_km3s2 = float(MU_KM3S2[body_id])
        else:
            mu_km3s2 = (g0 * r_m * r_m) / 1e9 if (g0 > 0 and r_m > 0) else 0.0

        # Atmosphere constants from physics table when body has an atmosphere
        atm_table = BODIES.get(body_id)
        rho0 = float(atm_table[4]) if atm_table else (0.0 if not ref.has_atmosphere else 0.02)
        h_scale_m = float(atm_table[5]) if atm_table else (0.0 if not ref.has_atmosphere else 10_000.0)
        atm_top_m = float(atm_table[6]) * 1000.0 if atm_table else (0.0 if not ref.has_atmosphere else 110_000.0)
        k_sg = float(atm_table[7]) if atm_table else (0.0 if not ref.has_atmosphere else 1.9e-4)

        return {
            "body_id": body_id,
            "reference_node_id": ref.id,
            "g0": g0,
            "radius_km": r_km,
            "R_m": r_m,
            "mu_km3s2": mu_km3s2,
            "mu_m3s2": mu_km3s2 * 1e9,
            "has_atmosphere": ref.has_atmosphere,
            "ambient_temp_k": ref.ambient_temp_k,
            "rho0": rho0,
            "H_scale_m": h_scale_m,
            "atm_top_m": atm_top_m,
            "k_sg": k_sg,
            "solar_flux": ref.solar_flux,
            "irradiance_wm2": ref.irradiance_wm2,
            "helio_r_au": ref.helio_r_au,
            "light_time_s": ref.light_time_s,
            "is_microgravity": g0 < 0.05,
            "orbital_elements": dict(ref.orbital_elements),
        }


# --------------------------------------------------------------------------- Synodic period auto-windowing
def _heliocentric_anchor(node: NodeInfo, cat: SolarSystemCatalog) -> tuple[str, float]:
    """Return `(anchor_name, heliocentric_period_hours)` for a resolved node."""
    oe = node.orbital_elements or {}
    parent = str(oe.get("parent") or "").lower()
    body = node.body_id.lower()

    if parent in _EARTH_SUBSYSTEM_PARENTS or body in ("earth", "moon"):
        return "earth", _PRIMARY_HELIOCENTRIC_PERIOD_H["earth"]
    if parent == "jupiter" or body.startswith("jupiter"):
        return "jupiter", _PRIMARY_HELIOCENTRIC_PERIOD_H["jupiter"]
    if parent == "mars" or body == "mars":
        mars_node = cat._reference_node_for_body("mars")
        t_h = float((mars_node.orbital_elements or {}).get("period_hours") or 16_487.5)
        return "mars", t_h
    if parent == "sun":
        t_h = float(oe.get("period_hours") or 0.0)
        if t_h <= 0.0 and oe.get("a"):
            a_km = float(oe["a"]) * AU_KM
            t_h = 2.0 * math.pi * math.sqrt((a_km ** 3) / MU_KM3S2["sun"]) / 3600.0
        return node.body_id, t_h

    # Fallback: resolve parent body
    if parent in cat._by_body:
        return _heliocentric_anchor(cat._reference_node_for_body(parent), cat)
    return node.body_id, float(oe.get("period_hours") or _PRIMARY_HELIOCENTRIC_PERIOD_H["earth"])


def _local_period_hours(node: NodeInfo) -> float:
    """Orbital period (hours) of `node` around its local central anchor."""
    oe = node.orbital_elements or {}
    parent = str(oe.get("parent") or "").lower()
    body = node.body_id.lower()
    if body == "moon" or parent == "moon":
        return float(_MOON.period_h)  # 655.728 h around Earth
    t_h = float(oe.get("period_hours") or 0.0)
    if t_h > 0.0:
        return t_h
    if parent in ("earth_moon_l1", "earth_moon_l2", "earth_moon_l4", "earth_moon_l5"):
        return float(_MOON.period_h)
    return 0.0


def synodic_window_ticks(
    catalog: dict[str, Any],
    from_node: str,
    to_node: str,
    *,
    min_ticks: int = 1,
    max_ticks: int = MAX_MATCH_TICKS,
) -> int:
    """Compute exact synodic phasing window in ticks (`8.64 h/tick`) between any two nodes/sites.

    * Different heliocentric anchors (e.g., Earth -> Mars ~ 2,167 ticks, Earth -> Psyche ~ 1,269 ticks):
      `T_syn = 1 / |1/T1 - 1/T2|` around the Sun.
    * Same heliocentric anchor (e.g., LEO -> Moon/LLO ~ 76 ticks, LEO -> GEO ~ 3 ticks,
      Jupiter Io -> Europa ~ 10 ticks): uses local orbital periods around the shared primary.
      When an inner parking orbit has `T_inner < SIM_HOURS_PER_TICK` (completing multiple revolutions
      per tick, e.g. LEO 1.54 h -> Moon 655.7 h), returns the outer body's full phase cycle `T_outer`.
    """
    cat = SolarSystemCatalog(catalog)
    n1 = cat.resolve_node(from_node)
    n2 = cat.resolve_node(to_node)
    if n1.id == n2.id:
        return max(1, int(min_ticks))

    a1, t_helio_1 = _heliocentric_anchor(n1, cat)
    a2, t_helio_2 = _heliocentric_anchor(n2, cat)

    if a1 != a2:
        if t_helio_1 <= 0.0 or t_helio_2 <= 0.0:
            return max(min_ticks, min(max_ticks, 256))
        denom = abs(1.0 / t_helio_1 - 1.0 / t_helio_2)
        if denom < 1e-12:
            return max(min_ticks, min(max_ticks, int(math.ceil(max(t_helio_1, t_helio_2) / SIM_HOURS_PER_TICK))))
        t_syn_h = 1.0 / denom
        ticks = int(math.ceil(t_syn_h / SIM_HOURS_PER_TICK))
        return max(int(min_ticks), min(int(max_ticks), ticks))

    # Same heliocentric anchor (e.g. Earth-Moon, Jupiter Galilean system, Mars-Phobos/Deimos)
    if n1.body_id == n2.body_id and (n1.kind == "surface" or n2.kind == "surface"):
        # Same-body orbit <-> surface descent/ascent
        t_orb = max(_local_period_hours(n1), _local_period_hours(n2))
        ticks = int(math.ceil(max(SIM_HOURS_PER_TICK, t_orb) / SIM_HOURS_PER_TICK))
        return max(int(min_ticks), min(int(max_ticks), ticks))

    t1 = _local_period_hours(n1)
    t2 = _local_period_hours(n2)
    if t1 <= 0.0 and t2 <= 0.0:
        return max(int(min_ticks), 12)
    if t1 <= 0.0 or t2 <= 0.0:
        t_outer = max(t1, t2)
        return max(int(min_ticks), min(int(max_ticks), int(math.ceil(t_outer / SIM_HOURS_PER_TICK))))

    t_inner, t_outer = (t1, t2) if t1 <= t2 else (t2, t1)
    if t_inner < SIM_HOURS_PER_TICK:
        # Inner parking orbit completes >= 1 rev/tick -> transfer geometry repeats with outer body period
        ticks = int(math.ceil(t_outer / SIM_HOURS_PER_TICK))
        return max(int(min_ticks), min(int(max_ticks), ticks))

    denom = abs(1.0 / t_inner - 1.0 / t_outer)
    if denom < 1e-12:
        ticks = int(math.ceil(t_outer / SIM_HOURS_PER_TICK))
    else:
        ticks = int(math.ceil((1.0 / denom) / SIM_HOURS_PER_TICK))
    return max(int(min_ticks), min(int(max_ticks), ticks))


# --------------------------------------------------------------------------- Closed-form 2x2 CW Two-Impulse Estimator
def cw_two_impulse_dv(
    x0: float,
    y0: float,
    vx0: float,
    vy0: float,
    n: float,
    tof_s: float,
    x_tgt: float = 0.0,
    y_tgt: float = -30.0,
    *,
    vx_tgt: float = 0.0,
    vy_tgt: float = 0.0,
) -> dict[str, Any]:
    """Closed-form 2x2 Clohessy-Wiltshire two-impulse rendezvous burn estimator.

    Matches `/docs/physics` §4.3:
        d^2x/dt^2 = 3*n^2*x + 2*n*vy + a_x
        d^2y/dt^2 = -2*n*vx + a_y

    Solves `r(tof) = Phi_rr * r0 + Phi_rv * v1_plus = r_tgt` for `dv1 = v1_plus - v0`,
    then computes arrival velocity `v2_minus = Phi_vr * r0 + Phi_vv * v1_plus` and
    braking impulse `dv2 = v_tgt - v2_minus`.
    """
    t = float(tof_s)
    if t <= 0.0 or not math.isfinite(t):
        raise ValueError(f"tof_s must be positive and finite, got {tof_s}")
    n_val = float(n)
    if n_val < 0.0 or not math.isfinite(n_val):
        raise ValueError(f"n must be non-negative and finite, got {n}")

    x0_f, y0_f = float(x0), float(y0)
    vx0_f, vy0_f = float(vx0), float(vy0)
    xt, yt = float(x_tgt), float(y_tgt)
    vxt, vyt = float(vx_tgt), float(vy_tgt)

    tau = n_val * t
    if tau < 1e-7:
        # Exact free-space limit (n -> 0): r(t) = r0 + v1_plus * t
        vx1 = (xt - x0_f) / t
        vy1 = (yt - y0_f) / t
        vx2_m, vy2_m = vx1, vy1
    else:
        c = math.cos(tau)
        s = math.sin(tau)
        # Phi_rr * r0
        rx_free = (4.0 - 3.0 * c) * x0_f
        ry_free = 6.0 * (s - tau) * x0_f + y0_f
        rhs_x = xt - rx_free
        rhs_y = yt - ry_free

        # M = n * Phi_rv = [[s, 2(1-c)], [-2(1-c), 4s - 3*tau]]
        m00 = s
        m01 = 2.0 * (1.0 - c)
        m10 = -m01
        m11 = 4.0 * s - 3.0 * tau
        det = m00 * m11 - m01 * m10
        if abs(det) < 1e-10:
            raise ValueError(
                f"singular CW transfer time tof_s={t} (n*tof={tau:.4f} rad is near a multiple of 2*pi)"
            )

        # v1_plus = n * M^{-1} * rhs
        vx1 = n_val * (m11 * rhs_x - m01 * rhs_y) / det
        vy1 = n_val * (-m10 * rhs_x + m00 * rhs_y) / det

        # v2_minus = Phi_vr * r0 + Phi_vv * v1_plus
        vx2_m = 3.0 * n_val * s * x0_f + c * vx1 + 2.0 * s * vy1
        vy2_m = 6.0 * n_val * (c - 1.0) * x0_f - 2.0 * s * vx1 + (4.0 * c - 3.0) * vy1

    dv1_x = vx1 - vx0_f
    dv1_y = vy1 - vy0_f
    dv2_x = vxt - vx2_m
    dv2_y = vyt - vy2_m

    dv1_mag = math.hypot(dv1_x, dv1_y)
    dv2_mag = math.hypot(dv2_x, dv2_y)
    dv_total = dv1_mag + dv2_mag

    return {
        "dv1_ms": [round(dv1_x, 9), round(dv1_y, 9)],
        "dv2_ms": [round(dv2_x, 9), round(dv2_y, 9)],
        "dv1_mag_ms": round(dv1_mag, 9),
        "dv2_mag_ms": round(dv2_mag, 9),
        "dv_total_ms": round(dv_total, 9),
        "v1_plus_ms": [round(vx1, 9), round(vy1, 9)],
        "v2_minus_ms": [round(vx2_m, 9), round(vy2_m, 9)],
        "tof_s": round(t, 3),
        "n_rad_s": n_val,
        "target_m": [xt, yt],
    }
