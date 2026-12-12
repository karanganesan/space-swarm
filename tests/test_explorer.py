"""Tests for Wave 2: zero-hardcoding solar-system astro resolver (`bodies.py`) & `SolarExplorerMission` (`explorer.py`)."""
from __future__ import annotations

import copy
import inspect
import math
from pathlib import Path

import pytest

from groundseg import actions as A
from groundseg.approval import ApprovalGate
from groundseg.astro.bodies import (
    SolarSystemCatalog,
    angular_lon_separation_deg,
    cw_two_impulse_dv,
    parse_land_anywhere_site,
    synodic_window_ticks,
)
from groundseg.daemon import explorer as exp_mod
from groundseg.daemon.control import Dispatcher
from groundseg.daemon.explorer import (
    EARTH_PAD_WITH_DISH_COST_USD,
    SolarExplorerConfig,
    SolarExplorerMission,
    discover_opportunities,
    explorer_blueprints,
)
from groundseg.daemon.world import build_world


class FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, list[dict], object, float]] = []

    def post_actions(self, actions, key, *, approval=None, estimated_usd=0.0):
        self.posts.append((key, actions, approval, float(estimated_usd)))
        return {"ok": True, "queued": len(actions), "deduplicated": False}


def _seed_world(
    db,
    snapshot,
    *,
    home_spaceport_id: str = "earth_cape_canaveral",
    tick: int = 100,
    cash: float = 3_500_000.0,
    earth_orbit_achieved: bool = True,
    extra_pads: dict | None = None,
    extra_assemblies: dict | None = None,
    extra_blueprints: dict | None = None,
    extra_inventories: dict | None = None,
):
    snap = copy.deepcopy(snapshot)
    snap["tick"] = tick
    snap["cash"] = cash
    snap["cash_usd"] = cash
    snap["home_spaceport_id"] = home_spaceport_id
    snap.setdefault("company", {})["cash"] = cash
    snap["company"]["home_spaceport_id"] = home_spaceport_id
    snap["company"]["earth_orbit_achieved"] = earth_orbit_achieved
    snap.setdefault("score", {})["earth_orbit_achieved"] = earth_orbit_achieved

    pads = {home_spaceport_id: {"spaceport_id": home_spaceport_id, "dish_bandwidth_mbps": 150.0, "public_access": False}}
    if extra_pads:
        pads.update(extra_pads)
    snap["earth_pads"] = pads
    snap["company"]["earth_pads"] = copy.deepcopy(pads)

    if extra_assemblies:
        snap.setdefault("assemblies", {}).update(extra_assemblies)
        snap["company"].setdefault("assemblies", {}).update(extra_assemblies)
    if extra_blueprints:
        snap.setdefault("blueprints", {}).update(extra_blueprints)
        snap["company"].setdefault("blueprints", {}).update(extra_blueprints)
    if extra_inventories:
        snap.setdefault("inventories", {}).update(extra_inventories)
        snap["company"].setdefault("inventories", {}).update(extra_inventories)

    db.save_state_snapshot(tick, True, snap)
    db.set_meta("home_spaceport_id", home_spaceport_id)
    db.set_meta("company_id", "co-36917")
    db.record_epoch_reset(1, None, 0, tick, "test_boot")
    return snap


def _emit_receipt(db, seq: int, tick: int, summary: str, *, ok: bool = True, created_id: str | None = None):
    db.ingest_packets(
        1,
        [{
            "seq": seq,
            "tick": tick,
            "kind": "action_receipt",
            "data": {"ok": ok, "summary": summary, "created_id": created_id, "tick": tick},
        }],
        "ws",
    )


# --------------------------------------------------------------------------- 1. bodies.py: Dynamic Catalog & Sites
def test_solar_system_catalog_resolves_all_spaceports_nodes_and_land_anywhere(catalog):
    sc = SolarSystemCatalog(catalog)
    assert len(sc.all_spaceports()) == 50
    assert len(sc.all_nodes()) >= 96
    assert {"earth", "moon", "mars", "belt_psyche", "nea_apophis", "jupiter_europa"}.issubset(set(sc.all_body_ids()))

    # Resolve arbitrary spaceport & Land-Anywhere sites
    kourou = sc.resolve_node("earth_kourou")
    assert kourou.body_id == "earth" and kourou.has_atmosphere is True and kourou.lat_deg == pytest.approx(5.236)

    moon_site = sc.resolve_node("site:moon:-89.4:122.0")
    assert moon_site.is_land_anywhere is True
    assert moon_site.body_id == "moon"
    assert moon_site.gravity_ms2 == pytest.approx(1.622)
    assert moon_site.has_atmosphere is False
    assert moon_site.lat_deg == pytest.approx(-89.4)
    assert moon_site.lon_deg == pytest.approx(122.0)

    mars_site = sc.resolve_node("site:mars:18.4:77.5")
    assert mars_site.body_id == "mars" and mars_site.has_atmosphere is True
    assert parse_land_anywhere_site("site:belt_psyche:10.5:-45.0") == ("belt_psyche", 10.5, -45.0)
    assert parse_land_anywhere_site("not-a-site") is None

    psyche = sc.resolve_body("belt_psyche")
    assert psyche["g0"] > 0.0 and psyche["helio_r_au"] > 2.0 and psyche["has_atmosphere"] is False

    apophis = sc.resolve_body("nea_apophis")
    assert apophis["is_microgravity"] is True

    # Dynamic opposite-longitude selection adapts to ANY home spaceport
    for home_id in ("earth_cape_canaveral", "earth_kourou", "earth_andoya", "earth_mahia"):
        home = sc.get_spaceport(home_id)
        opp = sc.find_opposite_longitude_spaceports(home_id, limit=3)
        assert opp and opp[0]["spaceport_id"] != home_id
        assert opp[0]["min_lon_separation_deg"] >= 165.0
        assert angular_lon_separation_deg(home.lon_deg, opp[0]["spaceport"].lon_deg) >= 165.0

    # Equatorial spaceport finder returns low-latitude sites
    eq = sc.find_equatorial_spaceports(max_abs_lat_deg=15.0, limit=5)
    assert len(eq) == 5 and all(abs(sp.lat_deg) <= 15.0 for sp in eq)


# --------------------------------------------------------------------------- 2. bodies.py: Synodic Windows
def test_synodic_window_ticks_matches_earth_mars_leo_moon_and_asteroids(catalog):
    # Earth -> Mars synodic period ~ 780 days / 0.36 days/tick ~ 2,167 ticks
    em_surface = synodic_window_ticks(catalog, "earth", "mars")
    em_orbital = synodic_window_ticks(catalog, "leo_return", "low_mars_orbit")
    em_site = synodic_window_ticks(catalog, "leo_return", "site:mars:18.4:77.5")
    assert 2150 <= em_surface <= 2185
    assert em_orbital == em_surface == em_site

    # LEO -> Moon / LLO / lunar Land-Anywhere ~ 655.728 h / 8.64 h/tick ~ 76 ticks
    lm_surface = synodic_window_ticks(catalog, "leo_return", "moon")
    lm_orbital = synodic_window_ticks(catalog, "leo_return", "llo_depot")
    lm_site = synodic_window_ticks(catalog, "leo_return", "site:moon:-89.4:122.0")
    assert 74 <= lm_surface <= 78
    assert lm_orbital == lm_surface == lm_site

    # Earth -> Psyche (~1.25 yr synodic -> ~1,269 ticks) & Jupiter Io -> Europa (~10 ticks)
    ep = synodic_window_ticks(catalog, "earth", "belt_psyche")
    assert 1240 <= ep <= 1300
    io_eu = synodic_window_ticks(catalog, "jupiter_io", "jupiter_europa")
    assert 8 <= io_eu <= 12


# --------------------------------------------------------------------------- 3. bodies.py: Closed-Form CW 2-Impulse
def test_cw_two_impulse_dv_exact_state_transition_roundtrip():
    n = 0.00113  # LEO mean motion (rad/s)
    tof_s = 450.0
    x0, y0, vx0, vy0 = 25.0, -140.0, -0.15, 0.30
    x_tgt, y_tgt = 0.0, -30.0

    sol = cw_two_impulse_dv(x0, y0, vx0, vy0, n, tof_s, x_tgt=x_tgt, y_tgt=y_tgt)
    assert sol["dv_total_ms"] > 0.0
    assert sol["dv_total_ms"] == pytest.approx(sol["dv1_mag_ms"] + sol["dv2_mag_ms"], abs=1e-5)

    # Forward-propagate (r0, v1_plus) through exact CW equations to verify exact arrival at (x_tgt, y_tgt)
    vx1, vy1 = sol["v1_plus_ms"]
    tau = n * tof_s
    c, s = math.cos(tau), math.sin(tau)
    x_end = (4.0 - 3.0 * c) * x0 + (s / n) * vx1 + (2.0 * (1.0 - c) / n) * vy1
    y_end = 6.0 * (s - tau) * x0 + y0 - (2.0 * (1.0 - c) / n) * vx1 + ((4.0 * s - 3.0 * tau) / n) * vy1
    vx_end = 3.0 * n * s * x0 + c * vx1 + 2.0 * s * vy1
    vy_end = 6.0 * n * (c - 1.0) * x0 - 2.0 * s * vx1 + (4.0 * c - 3.0) * vy1

    assert x_end == pytest.approx(x_tgt, abs=1e-4)
    assert y_end == pytest.approx(y_tgt, abs=1e-4)
    assert vx_end + sol["dv2_ms"][0] == pytest.approx(0.0, abs=1e-4)
    assert vy_end + sol["dv2_ms"][1] == pytest.approx(0.0, abs=1e-4)

    # Free-space limit (n = 0)
    free = cw_two_impulse_dv(10.0, -50.0, 0.0, 0.0, 0.0, 100.0, x_tgt=0.0, y_tgt=-30.0)
    assert free["v1_plus_ms"] == pytest.approx([-0.1, 0.2], abs=1e-6)
    assert free["dv2_ms"] == pytest.approx([0.1, -0.2], abs=1e-6)

    # Singular transfer time (n * tof = 2*pi) raises ValueError cleanly
    with pytest.raises(ValueError, match="singular"):
        cw_two_impulse_dv(10.0, -50.0, 0.0, 0.0, n, 2.0 * math.pi / n)


# --------------------------------------------------------------------------- 4. explorer.py: Safety & Discovery
def test_explorer_never_imports_or_bypasses_client():
    src = Path(inspect.getsourcefile(exp_mod)).read_text()
    assert "SpaceRaceClient" not in src or all(
        line.strip().startswith(("#", '"', "'", "*")) or "NEVER" in line
        for line in src.splitlines()
        if "SpaceRaceClient" in line
    )
    assert "post_actions(" not in src


def test_discover_opportunities_zero_hardcoding_spaceports_deep_space_and_rivals(db, snapshot, catalog):
    # Use a non-Jiuquan spaceport (Vandenberg) to prove zero home-spaceport hardcoding!
    _seed_world(db, snapshot, home_spaceport_id="earth_vandenberg", tick=120, cash=3_000_000.0, earth_orbit_achieved=True)

    # Seed lunar geoscan, rival leaderboard, public listings, and open consortium
    db.ingest_packets(
        1,
        [{
            "seq": 1,
            "tick": 120,
            "kind": "recon_geoscan",
            "data": {
                "body_id": "moon",
                "cells": [{
                    "body_id": "moon",
                    "lat_deg": -88.9,
                    "lon_deg": 15.0,
                    "scanned_tick": 120,
                    "noise_sigma": 0.02,
                    "grades": {"water_ice": 0.92, "rare_earths": 0.55},
                    "terrain_slope_deg": 4.0,
                    "boulder_hazard": 0.1,
                    "horizon_sun_mask": 0.94,
                    "co2_atm_available": False,
                }],
            },
        }],
        "ws",
    )
    db.save_market_snapshot(
        120,
        "leaderboard",
        {"tick": 120, "leaderboard": [{"rank": 1, "score": {"company_id": "co-rival-alpha", "net_economic_value": 6_000_000.0}}]},
    )
    db.save_market_snapshot(
        120,
        "listings",
        {"tick": 120, "listings": [{"id": "lst-1", "company_id": "co-rival-beta", "service_kind": "depot_fuel", "node_id": "llo_depot", "unit_price": 1350.0, "capacity": 40.0}]},
    )
    db.save_market_snapshot(
        120,
        "consortiums",
        {
            "tick": 120,
            "consortiums": [{
                "id": "cons-lunar-1",
                "title": "Lunar Polar Power & Ice",
                "status": "open",
                "sponsor_id": "co-rival-alpha",
                "sponsor_bounty": 100_000.0,
                "legs": [
                    {"kind": "sustained_power", "node_id": "shackleton_rim", "share_bps": 6000, "assigned_company_id": "co-rival-alpha"},
                    {"kind": "commodity_delivery", "node_id": "llo_depot", "share_bps": 4000, "assigned_company_id": None},
                ],
            }],
        },
    )

    opp = discover_opportunities(db, catalog)
    assert opp["home_spaceport"]["id"] == "earth_vandenberg"
    assert opp["total_catalog_spaceports"] == 50
    assert opp["total_catalog_nodes"] >= 96
    assert opp["ground_network"]["home_needs_equatorial_partner"] is True
    # Opposite-longitude dish for Vandenberg (-120.6 deg) must be ~+50..+70 deg (Baikonur/Yasny/Semnan)
    top_dish = opp["ground_network"]["opposite_longitude_dishes"][0]
    assert top_dish["min_lon_separation_deg"] >= 165.0

    # Deep-space discovery
    ds = opp["deep_space_opportunities"]
    assert ds["lunar_mass_driver"][0]["node_id"] == "site:moon:-88.9:15.0"
    assert 74 <= ds["lunar_mass_driver"][0]["synodic_window_ticks"] <= 78
    assert any("shipyard" in n["node_id"] for n in ds["orbital_vacuum_shipyard"])
    assert 2150 <= ds["mars_sabatier_isru"][0]["synodic_window_ticks"] <= 2185
    assert any("psyche" in a["node_id"] for a in ds["asteroid_pgm_thorium"])

    # Rival ecosystem discovery
    eco = opp["rival_ecosystem"]
    assert eco["rivals_count"] >= 2
    assert len(eco["public_listings"]) == 1
    assert len(eco["claimable_consortium_legs"]) == 1
    assert eco["claimable_consortium_legs"][0]["action"] == {
        "kind": "claim_consortium_leg",
        "consortium_id": "cons-lunar-1",
        "leg_index": 1,
    }

    # Every recommended action is schema-valid, and discover_opportunities is 100% read-only
    for rec in opp["recommended_actions"]:
        assert A.validate_action(rec["action"]) == []
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0

    # Equatorial home spaceport (Kourou, lat 5.2 deg) does NOT need an equatorial partner
    _seed_world(db, snapshot, home_spaceport_id="earth_kourou", tick=125)
    opp_eq = discover_opportunities(db, catalog)
    assert opp_eq["home_spaceport"]["id"] == "earth_kourou"
    assert opp_eq["ground_network"]["home_needs_equatorial_partner"] is False


# --------------------------------------------------------------------------- 5. SolarExplorerMission & ApprovalGate
def test_solar_explorer_mission_enforces_navasini_karan_approval_and_local_fab(db, snapshot, catalog):
    _seed_world(
        db,
        snapshot,
        home_spaceport_id="earth_cape_canaveral",
        tick=150,
        cash=3_200_000.0,
        earth_orbit_achieved=True,
    )
    db.save_market_snapshot(
        150,
        "consortiums",
        {
            "tick": 150,
            "consortiums": [{
                "id": "cons-1",
                "title": "Deep Space Relay",
                "status": "open",
                "sponsor_id": "co-other",
                "sponsor_bounty": 50_000.0,
                "legs": [{"kind": "relay_coverage", "node_id": "farside_relay", "share_bps": 5000}],
            }],
        },
    )

    client = FakeClient()
    gate = ApprovalGate(db)
    dx = Dispatcher(db, client, live=True, approval_gate=gate, require_human_approval=True)
    mission = SolarExplorerMission(SolarExplorerConfig(cash_floor_usd=1_000_000.0), db, dx, catalog)

    # 1. Claiming consortium leg is spend-gated -> pauses cleanly on awaiting_approval
    for _ in range(3):
        out = mission.tick(build_world(db))
        assert "awaiting_approval" in out
    assert client.posts == [] and mission.state.get("halted") is None and mission.state.get("attempt", 0) == 0

    req1 = gate.list_requests(status="pending")[0]
    gate.issue_grant(approver="navasini", scopes=("spend",), request_id=req1["id"], reason="Approve consortium leg")
    assert "queued" in mission.tick(build_world(db))
    assert client.posts[-1][1][0] == {"kind": "claim_consortium_leg", "consortium_id": "cons-1", "leg_index": 0}
    _emit_receipt(db, 1, 151, "Claimed consortium leg cons-1")
    assert mission.tick(build_world(db)) == "confirmed"

    # 2. Next action: build opposite-longitude secondary pad + dish ($900,000) -> pauses on awaiting_approval
    posts_before = len(client.posts)
    out2 = mission.tick(build_world(db))
    assert "awaiting_approval" in out2 and len(client.posts) == posts_before
    req2 = gate.list_requests(status="pending")[0]
    assert req2["estimated_usd"] == pytest.approx(EARTH_PAD_WITH_DISH_COST_USD, abs=1.0)

    # Karan approves -> executes build_earth_pad with opposite-longitude spaceport!
    gate.issue_grant(approver="karan", scopes=("spend",), request_id=req2["id"], reason="Approve 24/7 ground dish")
    assert "queued" in mission.tick(build_world(db))
    pad_act = client.posts[-1][1][0]
    assert pad_act["kind"] == "build_earth_pad" and pad_act["with_ground_dish"] is True
    assert pad_act["spaceport_id"] != "earth_cape_canaveral"
    assert client.posts[-1][2].approver == "karan"
    _emit_receipt(db, 2, 152, f"Started pad build at {pad_act['spaceport_id']}")
    assert mission.tick(build_world(db)) == "confirmed"

    # 3. Verify all explorer blueprints validate and off-Earth vacuum shipyard uses use_local_fabrication=True
    bps = explorer_blueprints(catalog, mfg_mult=1.0)
    for b in bps.values():
        assert A.validate_action(b["action"]) == []

    # Add an operational off-Earth shipyard + local BOM -> registers & fabricates vacuum shipyard with $0 cash!
    snap = _seed_world(
        db,
        snapshot,
        home_spaceport_id="earth_cape_canaveral",
        tick=160,
        cash=1_050_000.0,
        earth_orbit_achieved=True,
        extra_pads={"earth_jiuquan": {"spaceport_id": "earth_jiuquan", "dish_bandwidth_mbps": 150.0}},
        extra_blueprints={
            "bp_yard_existing": {"id": "bp_yard_existing", "name": "Existing Yard", "frame": "frame_shipyard", "modules": ["shipyard_core"], "shipyard_capacity_t": 240.0},
            "bp_vac_yard": {"id": "bp_vac_yard", "name": "albion_vacuum_shipyard", "frame": "frame_shipyard", "modules": ["shipyard_core"]},
        },
        extra_assemblies={
            "asm_yard": {"assembly_id": "asm_yard", "blueprint_id": "bp_yard_existing", "node_id": "eml4_shipyard", "in_transit": False, "policy": {}, "utility_tariff": {}},
        },
        extra_inventories={
            "eml4_shipyard": {"structural_parts": 40.0, "avionics": 10.0, "metals": 50.0},
        },
    )
    assert snap["tick"] == 160
    gate.issue_grant(approver="navasini", scopes=("spend",), max_usd=50_000.0, reason="Local fab test")
    mission2 = SolarExplorerMission(SolarExplorerConfig(enable_consortium_claims=False, enable_secondary_dish=False), db, dx, catalog)
    assert "queued" in mission2.tick(build_world(db))
    fab_act = client.posts[-1][1][0]
    assert fab_act["kind"] == "build_assembly"
    assert fab_act["node_id"] == "eml4_shipyard"
    assert fab_act["use_local_fabrication"] is True
    assert client.posts[-1][3] == pytest.approx(0.0)
