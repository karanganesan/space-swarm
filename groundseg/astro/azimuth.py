"""Earth launch azimuth solver (/docs/physics §2).

  cos(inc_achieved) = cos(lat) * sin(az)
  v_rot             = 465.1 * cos(lat) * sin(az)            (m/s)
  dv_plane          = 2 * v_orb * sin(|inc_achieved - inc_target| / 2)

The server has no auto-azimuth: every Earth launch must carry `launch_azimuth_deg`
inside the spaceport's [min_azimuth_deg, max_azimuth_deg] corridor.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from .constants import EARTH_ROT_VEL_EQ_MS, MU_KM3S2

R_EARTH_KM = 6371.0


@dataclass
class AzimuthSolution:
    azimuth_deg: float
    inc_achieved_deg: float
    inc_target_deg: float
    dv_plane_ms: float
    v_rot_ms: float
    exact: bool
    corridor: tuple[float, float]

    def as_dict(self) -> dict:
        return asdict(self)


def achieved_inclination(lat_deg: float, az_deg: float) -> float:
    c = math.cos(math.radians(lat_deg)) * math.sin(math.radians(az_deg))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def rot_assist_ms(lat_deg: float, az_deg: float) -> float:
    return EARTH_ROT_VEL_EQ_MS * math.cos(math.radians(lat_deg)) * math.sin(math.radians(az_deg))


def plane_change_ms(v_orb_ms: float, inc_a: float, inc_t: float) -> float:
    return 2.0 * v_orb_ms * math.sin(math.radians(abs(inc_a - inc_t)) / 2.0)


def solve_azimuth(lat_deg: float, target_inc_deg: float, min_az: float, max_az: float,
                  target_sma_km: float = 6778.0) -> AzimuthSolution:
    """Best azimuth inside the corridor for a target inclination.

    Exact solutions (zero plane change) are preferred, tie-broken towards due east (more assist).
    Otherwise the corridor is scanned for minimum (plane-change dv - rotational assist).
    """
    v_orb = math.sqrt(MU_KM3S2["earth"] / target_sma_km) * 1000.0
    corridor = (float(min_az), float(max_az))

    def in_corr(az: float) -> bool:
        return min_az - 1e-9 <= az <= max_az + 1e-9

    x = math.cos(math.radians(target_inc_deg)) / math.cos(math.radians(lat_deg))
    exact = []
    if -1.0 <= x <= 1.0:
        a1 = math.degrees(math.asin(x)) % 360.0
        a2 = (180.0 - math.degrees(math.asin(x))) % 360.0
        exact = sorted({round(a, 9) for a in (a1, a2) if in_corr(a)}, key=lambda a: abs(a - 90.0))
    if exact:
        az = exact[0]
        return AzimuthSolution(az, achieved_inclination(lat_deg, az), target_inc_deg, 0.0,
                               rot_assist_ms(lat_deg, az), True, corridor)

    best = None
    steps = max(1, int((max_az - min_az) / 0.05))
    for k in range(steps + 1):
        az = min_az + (max_az - min_az) * k / steps
        inc = achieved_inclination(lat_deg, az)
        dvp = plane_change_ms(v_orb, inc, target_inc_deg)
        cost = dvp - rot_assist_ms(lat_deg, az)
        if best is None or cost < best[0]:
            best = (cost, az, inc, dvp)
    _, az, inc, dvp = best
    return AzimuthSolution(round(az, 3), inc, target_inc_deg, dvp, rot_assist_ms(lat_deg, az), False, corridor)


def best_shell_from_spaceport(spaceport: dict, shells: dict[str, tuple[float, float]]) -> list[tuple[str, AzimuthSolution]]:
    """Rank Earth orbital shells {node_id: (inc_deg, sma_km)} by plane-change penalty from a spaceport."""
    out = []
    for nid, (inc, sma) in shells.items():
        sol = solve_azimuth(spaceport["lat_deg"], inc, spaceport["min_azimuth_deg"], spaceport["max_azimuth_deg"], sma)
        out.append((nid, sol))
    return sorted(out, key=lambda t: t[1].dv_plane_ms - t[1].v_rot_ms)


EARTH_SHELLS = {
    "leo_equatorial": (2.5, 6778.0),
    "leo_return": (51.64, 6778.0),
    "leo_freeflyer": (28.5, 6938.0),
    "sso_polar": (97.6, 6998.0),
    "meo_ring": (55.0, 26578.0),
    "geo_ring": (0.2, 42164.0),
}
