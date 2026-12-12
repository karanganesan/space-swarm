import hashlib
import json
import math

import pytest

from simtwin.flight import fly
from simtwin.model import BLUEPRINT, MU, REF, ROOT, SITE, Case, R, State, rk4
from simtwin.orbit import audit, cartesian_step, coast, inertial, kepler, shell


def test_catalog_and_external_case():
    residuals = audit()
    assert residuals["catalog"]["count"] == 18
    assert residuals["catalog"]["max_m"] < 1e-3
    assert residuals["catalog"]["max_ms"] < 1e-6
    assert residuals["case02_fit"]["count"] == 481
    assert residuals["case02_fit"]["max_m"] < 1e-3
    assert residuals["case02_fit"]["max_ms"] < 1e-6
    assert 6 < residuals["case02_game_mu"]["max_m"] < 6.5
    with pytest.raises(ValueError):
        shell("earth", -1)


def test_cartesian_rk4_order():
    r = R + 400000
    v = math.sqrt(MU / r)
    start = (r, 0, 0, 0, v, 0)
    analytic, _ = kepler(start[:3], start[3:], 1200)
    errors = []
    for dt in (20, 10, 5):
        current = start
        for _ in range(1200 // dt):
            current = cartesian_step(current, dt)
        errors.append(math.dist(analytic, current[:3]))
    assert 14 < errors[0] / errors[1] < 18 and 14 < errors[1] / errors[2] < 18


def test_polar_coast_against_three_dimensional_solution():
    r = R + 300000
    s = State(r, 0, 80, 7800)
    expected, velocity = kepler([r, 0, 0], [80, 7800, 0], 3600)
    for _ in range(7200):
        s = rk4(s, 0.5, 0, 0, 0, 0, 0)
    c, sn = math.cos(s.theta), math.sin(s.theta)
    assert math.dist(expected, [s.r * c, s.r * sn, 0]) < 1e-4
    assert math.dist(velocity, [s.vr * c - s.vt * sn, s.vr * sn + s.vt * c, 0]) < 1e-7


def test_coast_from_flight():
    run = fly((ROOT / "scripts/parking.py").read_text(), Case())
    r, v = inertial(run)
    assert abs(math.hypot(*r) - R - run["summary"]["alt_m"]) < 1e-8
    assert abs(math.hypot(*v) - run["summary"]["speed_ms"]) < 1e-9
    a = coast(run, 5400.5)["trajectory"]
    b = coast(run, 5400.5, j2=True)["trajectory"]
    assert a[0] == b[0] and a[-1]["t"] == b[-1]["t"] == 5400.5
    assert math.dist(a[-1]["position_m"], b[-1]["position_m"]) > 100
    back = kepler(a[-1]["position_m"], a[-1]["velocity_ms"], -5400.5)
    assert math.dist(back[0], r) < 1e-5
    with pytest.raises(ValueError):
        kepler(r, [15000, 0, 0], 1)


def test_sources():
    fixture = json.loads((ROOT.parent / "tests/fixture_telemetry_t0.json").read_text())
    assert fixture["blueprints"][BLUEPRINT["id"]] == BLUEPRINT
    catalog = json.loads((ROOT.parent / "spacerace-docs/catalog.json").read_text())
    assert SITE in catalog["earth_spaceports"]
    for line in (REF / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest, name
