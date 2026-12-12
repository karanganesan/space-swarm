import math

import numpy as np
import pytest

from groundseg.astro.azimuth import achieved_inclination, solve_azimuth
from groundseg.astro.kepler import solve_kepler, validate_against_catalog
from groundseg.astro.lambert import lambert
from groundseg.astro.transfer import TransferPlanner, hohmann, oberth_dv_ms


def test_kepler_equation_roundtrip():
    for e in (0.0, 0.1, 0.5, 0.9):
        for M in np.linspace(-3, 3, 13):
            E = solve_kepler(M, e)
            assert abs(E - e * math.sin(E) - math.remainder(M, 2 * math.pi)) < 1e-11


def test_lambert_curtis_example_5_2():
    v1, v2 = lambert(np.array([5000., 10000., 2100.]), np.array([-14600., 2500., 7000.]), 3600., 398600.)
    assert np.allclose(v1, [-5.9925, 1.9254, 3.2456], atol=2e-4)
    assert np.allclose(v2, [-3.3125, -4.1966, -0.38529], atol=2e-4)


def test_ephemeris_matches_server_catalog(catalog):
    res = {nid: err for nid, err, _ in validate_against_catalog(catalog)}
    # heliocentric nodes are exact; Earth fitted to 0.15 km
    for nid in ("mars", "venus", "belt_ceres", "nea_apophis", "low_mars_orbit"):
        assert res[nid] < 1.0, nid
    for nid in ("leo_return", "geo_ring", "llo_depot", "sso_polar"):
        assert res[nid] < 5.0, nid
    assert res["lunar_gateway"] < 100.0


def test_azimuth_leo_return_from_jiuquan():
    sol = solve_azimuth(40.96, 51.64, 40.0, 175.0, 6778.0)
    assert sol.exact and sol.dv_plane_ms == 0.0
    assert 40.0 <= sol.azimuth_deg <= 175.0
    assert abs(achieved_inclination(40.96, sol.azimuth_deg) - 51.64) < 1e-6
    assert sol.v_rot_ms == pytest.approx(465.1 * math.cos(math.radians(40.96)) * math.sin(math.radians(sol.azimuth_deg)))


def test_azimuth_unreachable_inclination_minimises_penalty():
    sol = solve_azimuth(40.96, 2.5, 40.0, 175.0, 6778.0)
    assert not sol.exact
    assert sol.azimuth_deg == pytest.approx(90.0, abs=0.1)  # lowest reachable inclination = latitude


def test_hohmann_leo_geo():
    tof_h, dv1, dv2 = hohmann(6778.0, 42164.0, 398600.4418)
    assert tof_h == pytest.approx(5.29, abs=0.01)
    assert dv1 + dv2 == pytest.approx(3854, abs=5)


def test_oberth_formula():
    # v_inf = 0 -> escape burn from circular orbit = (sqrt2 - 1) v_circ
    vc = math.sqrt(398600.4418 / 6778.0)
    assert oberth_dv_ms(0.0, 398600.4418, 6778.0) == pytest.approx((math.sqrt(2) - 1) * vc * 1000)


def test_transfer_planner_returns_server_ready_tof(catalog):
    tp = TransferPlanner(catalog)
    s = tp.plan("leo_return", "llo_depot", now_tick=0)
    assert s is not None and 1.0 <= s.tof_hours <= 200000.0
    assert s.depart_tick == 1 and s.dv_total_ms > 0
    s2 = tp.plan("leo_return", "mars", now_tick=0, window_ticks=200, depart_step=20)
    assert s2 is not None and s2.frame == "heliocentric"
