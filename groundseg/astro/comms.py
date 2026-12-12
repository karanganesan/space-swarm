"""3-tier ground-station pass & Friis 1/r^2 communications link model (/docs/physics §5).

Models:
  * Rotating Earth ground dishes (150 Mbps default, +-118 deg longitudinal pass cone)
  * Tier 1 `high_gain_pass`: Friis 1/r^2 downlink bandwidth (capped 500 Mbps, floor 25 Mbps cislunar / 80 kbps deep space)
  * Tier 2 `low_rate_beacon`: 8.0 kbps housekeeping beacon; remote commands queue for next pass
  * Tier 3 `occluded_blackout`: lunar far-side without lunar/L2/L4 relay, or 3.5 deg solar conjunction without non-collinear relay
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Iterable

import numpy as np

from .constants import AU_KM, EARTH_ROT_DEG_PER_TICK, LIGHT_SPEED_KMS, SEC_PER_TICK
from .kepler import Ephemeris

LOW_RATE_BEACON_KBPS = 8.0
EARTH_SURFACE_LINK_KBPS = 10_000_000.0
DEFAULT_PASS_HALF_ANGLE_DEG = 118.0
DEFAULT_SOLAR_CONJUNCTION_DEG = 3.5


@dataclass(frozen=True)
class LinkPrediction:
    node_id: str
    tick: int
    tier: str
    pass_bandwidth_kbps: float
    light_lag_ticks: int
    distance_km: float
    distance_au: float
    target_ecliptic_lon_deg: float
    occluded_reason: str | None = None
    relay_boosted: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class PassWindow:
    node_id: str
    from_tick: int
    pass_tick: int | None
    wait_ticks: int | None
    prediction: LinkPrediction | None

    def as_dict(self) -> dict:
        d = asdict(self)
        return d


def dish_longitude_deg(base_lon_deg: float, tick: float) -> float:
    """Instantaneous ecliptic-aligned longitude (deg in [-180, 180)) of an Earth ground dish at `tick`."""
    lon = (float(base_lon_deg) + EARTH_ROT_DEG_PER_TICK * float(tick) + 180.0) % 360.0 - 180.0
    return lon


def angular_diff_deg(a: float, b: float) -> float:
    """Shortest unsigned angular separation in degrees within [0, 180]."""
    return abs((float(a) - float(b) + 180.0) % 360.0 - 180.0)


def is_in_pass_cone(dish_lon_deg: float, target_ecliptic_lon_deg: float, tick: float,
                    half_angle_deg: float = DEFAULT_PASS_HALF_ANGLE_DEG) -> bool:
    """True if the rotating ground dish at `dish_lon_deg` sees `target_ecliptic_lon_deg` at `tick`."""
    rotated = dish_longitude_deg(dish_lon_deg, tick)
    return angular_diff_deg(rotated, target_ecliptic_lon_deg) <= float(half_angle_deg)


def friis_bandwidth_kbps(r_au: float, dish_mbps: float = 150.0, relay_boosted: bool = False) -> float:
    """Exact Space Race Friis 1/r^2 high-gain pass bandwidth (kbps) from /docs/physics §5."""
    r = max(0.0, float(r_au))
    bw_raw = (max(25.0, float(dish_mbps)) * 1000.0) / (max(0.015, r) ** 2 * 400.0)
    bw = bw_raw * (1.35 if relay_boosted else 1.0)
    floor_kbps = 25000.0 if r <= 0.02 else 80.0
    return max(floor_kbps, min(500000.0, bw))


def round_trip_light_lag_ticks(dist_km: float) -> int:
    """Round-trip light lag in discrete simulation ticks: ceil(2 * (dist_km / c) / SEC_PER_TICK)."""
    d = float(dist_km)
    if d <= 0.0:
        return 0
    light_time_s = d / LIGHT_SPEED_KMS
    return int(math.ceil(2.0 * light_time_s / SEC_PER_TICK))


def is_solar_conjunction(earth_pos_km, target_pos_km,
                         sun_angle_deg: float = DEFAULT_SOLAR_CONJUNCTION_DEG) -> bool:
    """True when the target lies within `sun_angle_deg` of the Sun as viewed from Earth.

    Works in any consistent heliocentric coordinate frame (Sun at origin).
    Targets inside Earth's immediate neighborhood (distance < 5% of Earth's heliocentric radius,
    e.g. LEO, Moon, Earth-Moon/Sun-Earth Lagrange points) are not treated as interplanetary conjunctions.
    """
    e = np.asarray(earth_pos_km, dtype=float)
    t = np.asarray(target_pos_km, dtype=float)
    v_es = -e
    v_et = t - e
    n_es = float(np.linalg.norm(v_es))
    n_et = float(np.linalg.norm(v_et))
    if n_es <= 0.0 or n_et <= 0.0:
        return False
    if n_et <= 0.05 * n_es:
        return False
    cos_theta = max(-1.0, min(1.0, float(np.dot(v_es, v_et)) / (n_es * n_et)))
    angle_deg = math.degrees(math.acos(cos_theta))
    return angle_deg <= float(sun_angle_deg)


def _parse_dynamic_site(node_id: str) -> tuple[str, float, float] | None:
    """Parse Land Anywhere node id `site:<body_id>:<lat>:<lon>` if applicable."""
    if not node_id or not node_id.startswith("site:"):
        return None
    parts = node_id.split(":")
    if len(parts) != 4:
        return None
    try:
        return parts[1], float(parts[2]), float(parts[3])
    except ValueError:
        return None


def is_lunar_farside(lat_deg: float | None = None, lon_deg: float | None = None,
                     node_id: str | None = None) -> bool:
    """True if a lunar surface coordinate or node is on the Earth-occluded lunar far side."""
    if node_id == "farside_relay":
        return True
    if (lat_deg is None or lon_deg is None) and node_id:
        parsed = _parse_dynamic_site(node_id)
        if parsed and parsed[0] == "moon":
            _, lat_deg, lon_deg = parsed
    if lat_deg is None or lon_deg is None:
        return False
    return math.cos(math.radians(float(lat_deg))) * math.cos(math.radians(float(lon_deg))) < -0.05


class CommsPredictor:
    """Predicts 3-tier comms link state and next high-gain pass window for any catalog or dynamic node."""

    def __init__(self, catalog: dict):
        self.eph = Ephemeris(catalog)
        self.nodes = self.eph.nodes

    def _is_earth_surface(self, node_id: str) -> bool:
        if node_id == "earth" or node_id.startswith("earth_"):
            return True
        node = self.nodes.get(node_id)
        if node and node.get("kind") == "surface" and node.get("body_id") == "earth":
            return True
        parsed = _parse_dynamic_site(node_id)
        return bool(parsed and parsed[0] == "earth")

    def _target_geometry(self, node_id: str, tick: int) -> tuple[np.ndarray, str | None, float | None, float | None]:
        """Return (heliocentric_pos_km, body_id, lat_deg, lon_deg)."""
        parsed = _parse_dynamic_site(node_id)
        if parsed:
            body_id, lat_deg, lon_deg = parsed
            r, _ = self.eph.heliocentric_body_state(body_id, tick)
            return r, body_id, lat_deg, lon_deg
        r, _ = self.eph.state(node_id, tick)
        node = self.nodes.get(node_id, {})
        return r, node.get("body_id"), node.get("lat_deg"), node.get("lon_deg")

    def predict_link(self, node_id: str, tick: int, dish_lons_deg: Iterable[float],
                     dish_mbps: float = 150.0, has_lunar_relay: bool = False,
                     has_noncollinear_relay: bool = False) -> LinkPrediction:
        tick_i = int(tick)
        if self._is_earth_surface(node_id):
            return LinkPrediction(
                node_id=node_id,
                tick=tick_i,
                tier="high_gain_pass",
                pass_bandwidth_kbps=EARTH_SURFACE_LINK_KBPS,
                light_lag_ticks=0,
                distance_km=0.0,
                distance_au=0.0,
                target_ecliptic_lon_deg=0.0,
                occluded_reason=None,
                relay_boosted=False,
            )

        r_earth, _ = self.eph.frame_state("earth", tick_i)
        r_target, body_id, lat_deg, lon_deg = self._target_geometry(node_id, tick_i)
        rel = r_target - r_earth
        dist_km = float(np.linalg.norm(rel))
        r_au = dist_km / AU_KM
        target_lon_deg = math.degrees(math.atan2(float(rel[1]), float(rel[0]))) % 360.0
        lag = round_trip_light_lag_ticks(dist_km)

        is_lunar = body_id == "moon" or node_id == "farside_relay"
        if is_lunar and is_lunar_farside(lat_deg, lon_deg, node_id=node_id) and not has_lunar_relay:
            return LinkPrediction(
                node_id=node_id,
                tick=tick_i,
                tier="occluded_blackout",
                pass_bandwidth_kbps=0.0,
                light_lag_ticks=lag,
                distance_km=dist_km,
                distance_au=r_au,
                target_ecliptic_lon_deg=target_lon_deg,
                occluded_reason="lunar_farside",
                relay_boosted=False,
            )

        if is_solar_conjunction(r_earth, r_target) and not has_noncollinear_relay:
            return LinkPrediction(
                node_id=node_id,
                tick=tick_i,
                tier="occluded_blackout",
                pass_bandwidth_kbps=0.0,
                light_lag_ticks=lag,
                distance_km=dist_km,
                distance_au=r_au,
                target_ecliptic_lon_deg=target_lon_deg,
                occluded_reason="solar_conjunction",
                relay_boosted=False,
            )

        dishes = list(dish_lons_deg)
        in_pass = any(is_in_pass_cone(dlon, target_lon_deg, tick_i) for dlon in dishes)
        relay_boosted = (has_lunar_relay and is_lunar) or has_noncollinear_relay
        if in_pass:
            bw = friis_bandwidth_kbps(r_au, dish_mbps=dish_mbps, relay_boosted=relay_boosted)
            tier = "high_gain_pass"
        else:
            bw = LOW_RATE_BEACON_KBPS
            tier = "low_rate_beacon"

        return LinkPrediction(
            node_id=node_id,
            tick=tick_i,
            tier=tier,
            pass_bandwidth_kbps=bw,
            light_lag_ticks=lag,
            distance_km=dist_km,
            distance_au=r_au,
            target_ecliptic_lon_deg=target_lon_deg,
            occluded_reason=None,
            relay_boosted=relay_boosted if in_pass else False,
        )

    def next_high_gain_pass(self, node_id: str, from_tick: int, dish_lons_deg: Iterable[float],
                            horizon_ticks: int = 64, dish_mbps: float = 150.0,
                            has_lunar_relay: bool = False, has_noncollinear_relay: bool = False) -> PassWindow:
        dishes = list(dish_lons_deg)
        start = int(from_tick)
        for dt in range(max(0, int(horizon_ticks)) + 1):
            t = start + dt
            pred = self.predict_link(
                node_id, t, dishes,
                dish_mbps=dish_mbps,
                has_lunar_relay=has_lunar_relay,
                has_noncollinear_relay=has_noncollinear_relay,
            )
            if pred.tier == "high_gain_pass":
                return PassWindow(
                    node_id=node_id,
                    from_tick=start,
                    pass_tick=t,
                    wait_ticks=dt,
                    prediction=pred,
                )
        return PassWindow(
            node_id=node_id,
            from_tick=start,
            pass_tick=None,
            wait_ticks=None,
            prediction=None,
        )
