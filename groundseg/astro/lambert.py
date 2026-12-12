"""Zero-revolution Lambert solver (universal variables, Bate-Mueller-White / Curtis Alg. 5.2)
with a bracketed Newton/bisection iteration on z so it never diverges."""
from __future__ import annotations

import math

import numpy as np


def _stumpff_c(z: float) -> float:
    if z > 1e-8:
        s = math.sqrt(z)
        return 2.0 * math.sin(s / 2.0) ** 2 / z  # == (1 - cos s)/z without cancellation
    if z < -1e-8:
        s = math.sqrt(-z)
        return (math.cosh(s) - 1) / (-z)
    return 0.5 - z / 24 + z * z / 720


def _stumpff_s(z: float) -> float:
    if z > 1e-8:
        s = math.sqrt(z)
        return (s - math.sin(s)) / (s ** 3)
    if z < -1e-8:
        s = math.sqrt(-z)
        return (math.sinh(s) - s) / (s ** 3)
    return 1 / 6 - z / 120 + z * z / 5040


def lambert(r1: np.ndarray, r2: np.ndarray, tof_s: float, mu: float, prograde: bool = True,
            ref_normal: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Return (v1, v2) for a 0-rev transfer from r1 to r2 in tof_s seconds.

    `prograde` is judged against `ref_normal` (defaults to +z, the ecliptic pole).
    Raises ValueError if no solution exists.
    """
    r1n, r2n = float(np.linalg.norm(r1)), float(np.linalg.norm(r2))
    cross = np.cross(r1, r2)
    nz = float(np.dot(cross, ref_normal if ref_normal is not None else np.array([0.0, 0.0, 1.0])))
    cos_dth = float(np.clip(np.dot(r1, r2) / (r1n * r2n), -1.0, 1.0))
    dth = math.acos(cos_dth)
    if (prograde and nz < 0) or (not prograde and nz >= 0):
        dth = 2 * math.pi - dth
    A = math.sin(dth) * math.sqrt(r1n * r2n / (1 - cos_dth)) if abs(1 - cos_dth) > 1e-12 else 0.0
    if abs(A) < 1e-12:
        raise ValueError("degenerate geometry (180 deg or 0 deg transfer)")

    def y(z: float) -> float:
        return r1n + r2n + A * (z * _stumpff_s(z) - 1) / math.sqrt(_stumpff_c(z))

    def F(z: float) -> float:
        yz = y(z)
        if yz < 0:
            return float("nan")
        return (yz / _stumpff_c(z)) ** 1.5 * _stumpff_s(z) + A * math.sqrt(yz) - math.sqrt(mu) * tof_s

    # TOF(z) is monotonic increasing: bracket between the feasible lower boundary
    # (y(z) >= 0, deep hyperbolic) and the 0-rev limit z -> 4 pi^2.
    hi = 4 * math.pi ** 2 - 1e-6
    lo = -400.0
    if y(hi) < 0:
        raise ValueError("no feasible 0-rev transfer")
    if y(lo) < 0:
        a, b = lo, hi
        for _ in range(200):
            m = 0.5 * (a + b)
            if y(m) < 0:
                a = m
            else:
                b = m
        lo = b
    if F(lo) > 0:
        raise ValueError("tof too short")
    if F(hi) < 0:
        raise ValueError("tof too long for 0-rev transfer")
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        fm = F(mid)
        if math.isnan(fm) or fm > 0:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-11:
            break
    z = 0.5 * (lo + hi)
    yz = y(z)
    f = 1 - yz / r1n
    g = A * math.sqrt(yz / mu)
    gdot = 1 - yz / r2n
    v1 = (r2 - f * r1) / g
    v2 = (gdot * r2 - r1) / g
    return v1, v2
