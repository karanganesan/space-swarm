"""Regression for the t4132 Heavy design with receipt-rounded dry mass."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.heavy_flight_check import Case, _trial, heavy_design, registry

PAD = dict(min_azimuth_deg=115, max_azimuth_deg=205, lat_deg=34.742, elevation_m=112)


def test_pad_constraints():
    with pytest.raises(ValueError):
        Case(pad=PAD, az=90)
    assert Case(pad=PAD, az=189.26).rotation < 0


def test_nominal_heavy():
    row = _trial(("sso_vandenberg", 23.4, heavy_design(), PAD, None,
                  registry.get("albion-ascent").source, registry.get("albion-booster").source))
    assert row["flight"] == "orbit" and row["booster"] == "ASDS"
    assert row["other_flight"] == row["other_recovery"] == "success"
    assert row["fuel_t"] > 10 and row["touchdown_ms"] < 2
