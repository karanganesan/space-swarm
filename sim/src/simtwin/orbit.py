"""Keep catalog conventions separate from physical inertial propagation."""

import csv
import json
import math
from dataclasses import replace

from groundseg.astro.constants import MU_KM3S2, SIM_HOURS_PER_TICK
from groundseg.astro.kepler import Ephemeris, state_from_elements, to_server

from .model import MU, REF, SITE, Case, R

# Fitted to case 02, not the μ used for game flight.
NESC_MU = 398600436000000.0
SHELLS = json.loads((REF / "earth_shells.json").read_text())


def shell(node: str, tick: float):
    """Sun-relative position and Earth-relative velocity, both in server axes."""
    if not math.isfinite(tick) or tick < 0 or node not in SHELLS["orbital_elements"]:
        raise ValueError("expected a captured Earth shell and nonnegative finite tick")
    eph = Ephemeris(
        {
            "nodes": [
                {"id": key, "kind": "orbital", "orbital_elements": elem}
                for key, elem in SHELLS["orbital_elements"].items()
            ]
        }
    )
    eph.primaries["earth"] = replace(eph.primaries["earth"], period_h=8766.0)
    el = eph.elements[node]
    pos, _ = eph.state(node, tick)
    mu = MU_KM3S2["earth"]
    local, v = state_from_elements(el, tick * SIM_HOURS_PER_TICK, mu)
    period_h = math.tau * math.sqrt(el.a_km**3 / mu) / 3600.0
    return {
        "node": node,
        "tick": tick,
        "pos_km": to_server(pos).tolist(),
        "vel_kms": to_server(v * (el.period_h / period_h)).tolist(),
        "earth_dist_km": math.hypot(*local),
    }


def kepler(r0, v0, seconds, mu=MU):
    """Elliptic Lagrange f,g propagation from Cartesian vectors in m and m/s."""
    if len(r0) != 3 or len(v0) != 3 or mu <= 0 or not all(map(math.isfinite, (*r0, *v0, seconds, mu))):
        raise ValueError("expected finite 3-vectors, time and positive mu")
    radius = math.hypot(*r0)
    if not radius:
        raise ValueError("zero radius")
    denom = 2 * mu / radius - math.fsum(v * v for v in v0)
    if denom <= 0:
        raise ValueError("elliptic orbits only")
    a = mu / denom
    n = math.sqrt(mu / a**3)
    alpha = 1 - radius / a
    # The ground segment also runs the orbit checks under Python 3.11.
    dot = math.sumprod(r0, v0) if hasattr(math, "sumprod") else math.fsum(x * y for x, y in zip(r0, v0))
    beta = dot / math.sqrt(mu * a)
    if math.hypot(alpha, beta) >= 1:
        raise ValueError("degenerate orbit")
    dt = math.remainder(seconds, math.tau / n)
    mean = n * dt
    # The anomaly residual is monotone. Bracket Newton for highly eccentric cases.
    lo, hi = mean - 4, mean + 4
    E = mean
    for _ in range(80):
        sn, cs = math.sin(E), math.cos(E)
        delta = E - alpha * sn + beta * (1 - cs) - mean
        if abs(delta) < 1e-15:
            break
        if delta > 0:
            hi = E
        else:
            lo = E
        step = E - delta / (1 - alpha * cs + beta * sn)
        E = step if lo < step < hi else (lo + hi) * 0.5
    else:
        raise ArithmeticError("eccentric anomaly did not converge")
    f = 1 - a / radius * (1 - cs)
    g = dt + (sn - E) / n
    r = tuple(f * x + g * y for x, y in zip(r0, v0))
    rr = math.hypot(*r)
    fdot = -math.sqrt(mu * a) * sn / (rr * radius)
    gdot = 1 - a / rr * (1 - cs)
    return r, tuple(fdot * x + gdot * y for x, y in zip(r0, v0))


def inertial(run):
    """Embed the 2D SECO state in a 3D plane. Zero initial inertial pad longitude."""
    if not run["summary"]["success"]:
        raise ValueError("coast requires a successful local insertion")
    end = run["trajectory"][-1]
    case = Case(**run["case"])
    lat, az = map(math.radians, (SITE["lat_deg"], case.az))
    angle = (end["downrange_m"] + case.rotation * end["t"]) / R
    c, s = math.cos(angle), math.sin(angle)
    radial = (math.cos(lat), 0, math.sin(lat))
    horizontal = (-math.sin(lat) * math.cos(az), math.sin(az), math.cos(lat) * math.cos(az))
    vr, vt = end["v_radial_ms"], end["v_tangential_ms"]
    position, velocity = [], []
    for x, y in zip(radial, horizontal):
        u, w = c * x + s * y, c * y - s * x
        position.append(end["r_m"] * u)
        velocity.append(vr * u + vt * w)
    return position, velocity


def cartesian_step(state, dt, j2=0.0):
    """Cartesian RK4 with optional Earth oblateness. Inertial z is north."""

    def rate(z):
        x, y, h, vx, vy, vz = z
        radius = math.hypot(x, y, h)
        central = -MU / radius**3
        k = -1.5 * central * j2 * (6378137.0 / radius) ** 2
        xy = central + k * (5 * (h / radius) ** 2 - 1)
        return vx, vy, vz, x * xy, y * xy, h * (xy - 2 * k)

    def offset(rate, dt):
        return tuple(x + dt * y for x, y in zip(state, rate))

    a = rate(state)
    b = rate(offset(a, dt / 2))
    c = rate(offset(b, dt / 2))
    d = rate(offset(c, dt))
    return offset((i + 2 * j + 2 * k + k4 for i, j, k, k4 in zip(a, b, c, d)), dt / 6)


def coast(run, seconds, *, j2=False, interval=60):
    """Return states sampled at interval seconds and the exact requested endpoint."""
    if not math.isfinite(seconds) or not 0 <= seconds <= 604800 or interval <= 0:
        raise ValueError("seconds must be in [0,604800] and interval must be positive")
    r, v = inertial(run)
    state = (*r, *v)
    rows = []
    t = 0.0
    while True:
        rows.append(
            {
                "t": t,
                "position_m": state[:3],
                "velocity_ms": state[3:],
                "radius_m": math.hypot(*state[:3]),
            }
        )
        if t >= seconds:
            break
        target = min(t + interval, seconds)
        if j2:
            while t < target:
                dt = min(5.0, target - t)
                state = cartesian_step(state, dt, j2=1.08262668e-3)
                t += dt
        else:
            t = target
            pos, vel = kepler(r, v, t)
            state = (*pos, *vel)
    return {
        "model": "J2 RK4" if j2 else "Kepler",
        "frame": "geocentric inertial, pad lon=0 at ignition",
        "epoch_s": run["summary"]["t"],
        "trajectory": rows,
    }


def audit():
    residuals = []
    for epoch in SHELLS["epochs"]:
        for node, data in epoch["states"].items():
            pred = shell(node, epoch["tick"])
            residuals.append(
                (
                    math.dist(data["pos_km"], pred["pos_km"]) * 1e3,
                    math.dist(data["vel_kms"], pred["vel_kms"]) * 1e3,
                )
            )
    report = {
        "catalog": {
            "count": len(residuals),
            "max_m": max(x[0] for x in residuals),
            "max_ms": max(x[1] for x in residuals),
        }
    }
    with (REF / "independent/orbit_02_analytical.csv").open() as f:
        reader = csv.reader(f)
        next(reader)
        data = [list(map(float, row[:7])) for row in reader]
    for key, mu in (("case02_fit", NESC_MU), ("case02_game_mu", MU)):
        dx, dv = [], []
        for row in data:
            pos, vel = kepler(data[0][1:4], data[0][4:7], row[0], mu)
            dx.append(math.dist(row[1:4], pos))
            dv.append(math.dist(row[4:7], vel))
        report[key] = {"count": len(data), "mu": mu, "max_m": max(dx), "max_ms": max(dv)}
    return report
