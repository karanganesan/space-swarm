"""Tests for groundseg.strategy.playbook (NMS -> Space Race v18.4 Winning NEV Playbook)."""
from __future__ import annotations

import copy
import json

import pytest

from groundseg import actions as A
from groundseg.daemon.world import build_world
from groundseg.strategy.playbook import (
    EARTH_CHUTE_MAX_MASS_T,
    INFRA_NEV_APPRAISAL_MULT,
    STARTER_LIFTER_PAYLOAD_T,
    plan_tollbooth_and_intel,
    playbook_blueprints,
    recommend_next_plays,
    zero_g_chain_economics,
)


def _seed_world(
    db,
    snapshot,
    *,
    tick: int = 50,
    cash: float = 3_500_000.0,
    earth_orbit_achieved: bool = True,
    recovered_boosters: list | None = None,
    extra_assemblies: dict | None = None,
    extra_blueprints: dict | None = None,
):
    snap = copy.deepcopy(snapshot)
    snap["tick"] = tick
    snap["cash"] = cash
    snap["cash_usd"] = cash
    snap.setdefault("company", {})["cash"] = cash
    snap["company"]["earth_orbit_achieved"] = earth_orbit_achieved
    snap.setdefault("score", {})["earth_orbit_achieved"] = earth_orbit_achieved
    if recovered_boosters is not None:
        snap["recovered_boosters"] = list(recovered_boosters)
        snap["company"]["recovered_boosters"] = list(recovered_boosters)
    if extra_assemblies:
        snap.setdefault("assemblies", {}).update(extra_assemblies)
        snap["company"].setdefault("assemblies", {}).update(extra_assemblies)
    if extra_blueprints:
        snap.setdefault("blueprints", {}).update(extra_blueprints)
        snap["company"].setdefault("blueprints", {}).update(extra_blueprints)
    db.save_state_snapshot(tick, True, snap)
    db.set_meta("home_spaceport_id", "earth_jiuquan")
    db.set_meta("company_id", "co-36917")
    db.record_epoch_reset(1, None, 0, tick, "test_boot")


# --------------------------------------------------------------------------- 1. Catalog-backed blueprints
def test_all_six_playbook_blueprints_validate_and_balance_power_thermal_and_mass(catalog):
    bps = playbook_blueprints(catalog, spaceport_id="earth_jiuquan")
    expected_keys = {
        "albion_compute_sat",
        "albion_power_sat",
        "albion_biopharma_lab",
        "albion_return_capsule",
        "albion_relay_tollbooth",
        "albion_lunar_mass_driver",
    }
    assert set(bps) == expected_keys

    leo_bound = {
        "albion_compute_sat",
        "albion_power_sat",
        "albion_biopharma_lab",
        "albion_return_capsule",
        "albion_relay_tollbooth",
    }
    for key, bp in bps.items():
        assert A.validate_action(bp["action"]) == [], f"{key} failed schema validation"
        assert bp["thermal_balanced"] is True, f"{key} heat_reject < heat_gen"
        assert bp["heat_reject_kw"] >= bp["heat_gen_kw"]
        assert bp["power_balanced"] is True, f"{key} power_gen < power_draw"
        assert bp["power_gen_kw"] >= bp["power_draw_kw"]
        assert bp["slot_count"] <= bp["slot_capacity"]
        # Jiuquan 0.84x manufacturing discount applied
        assert bp["spaceport_build_cost_usd"] == pytest.approx(bp["base_import_cost_usd"] * 0.84, abs=0.05)
        if key in leo_bound:
            assert bp["dry_mass_t"] <= STARTER_LIFTER_PAYLOAD_T, f"{key} exceeds 13.5 t Starter Lifter cap"
            assert bp["starter_lifter_compatible"] is True

    # Specific mass/spec checks matching PLAYBOOK.md & catalog.json
    lab = bps["albion_biopharma_lab"]
    assert lab["action"]["name"] == lab["name"] == "albion_biopharma_lab_v2"
    assert lab["dry_mass_t"] == pytest.approx(12.25)
    assert all(r["required_module"] in lab["modules"] for r in catalog["recipes"] if r["vibration_sensitive"])
    assert bps["albion_compute_sat"]["dry_mass_t"] == pytest.approx(10.1, abs=0.15)
    assert bps["albion_power_sat"]["dry_mass_t"] == pytest.approx(9.8, abs=0.1)
    assert bps["albion_return_capsule"]["action"]["kind"] == "design_parametric_vehicle"
    hs = bps["albion_return_capsule"]["action"]["heatshield"]
    assert hs["has_chutes"] is True and hs["lift_to_drag"] == pytest.approx(0.35)
    assert bps["albion_return_capsule"]["max_reentry_mass_t"] <= EARTH_CHUTE_MAX_MASS_T
    assert "albion-capsule" in bps["albion_return_capsule"]["flight_programs"]


# --------------------------------------------------------------------------- 2. Zero-G crafting chain economics
def test_zero_g_chain_economics_matches_catalog_multipliers(catalog):
    bio = zero_g_chain_economics(catalog, recipe_id="zero_g_biopharma", batch_tonnes=10.0, launch_cost_usd=180_000.0)
    assert bio["recipe_id"] == "zero_g_biopharma"
    assert bio["output_commodity"] == "zero_g_biopharma"
    assert bio["export_unit_price_usd"] == pytest.approx(241_800.0, abs=1.0)
    assert bio["value_multiplier"] == pytest.approx(7.22, abs=0.05)
    assert bio["profitable"] is True
    assert bio["net_nev_profit_usd"] > 1_500_000.0

    zblan = zero_g_chain_economics(catalog, recipe_id="zblan_fiber", batch_tonnes=10.0, launch_cost_usd=180_000.0)
    assert zblan["recipe_id"] == "zblan_optical_fiber"
    assert zblan["value_multiplier"] == pytest.approx(3.81, abs=0.05)
    assert zblan["profitable"] is True

    semis = zero_g_chain_economics(catalog, recipe_id="zero_g_semiconductors", batch_tonnes=10.0, launch_cost_usd=180_000.0)
    assert semis["recipe_id"] == "fabricate_zero_g_semiconductors"
    assert semis["value_multiplier"] == pytest.approx(3.43, abs=0.05)
    assert semis["profitable"] is True

    # Macro price compression lowers net profit monotonically
    bio_depressed = zero_g_chain_economics(catalog, recipe_id="zero_g_biopharma", batch_tonnes=10.0, launch_cost_usd=180_000.0, macro_mult=0.5)
    assert bio_depressed["net_nev_profit_usd"] < bio["net_nev_profit_usd"]

    with pytest.raises(ValueError):
        zero_g_chain_economics(catalog, recipe_id="unknown_recipe")


# --------------------------------------------------------------------------- 3. 4-Curve Elastic Capital Allocator
def test_recommend_next_plays_diversifies_away_from_saturated_curves(db, snapshot, catalog):
    _seed_world(
        db,
        snapshot,
        tick=120,
        cash=2_000_000.0,
        earth_orbit_achieved=True,
        recovered_boosters=[{"id": "bst-1"}],
    )

    # Case A: All curves open -> orbital_compute & beamed_energy healthy, no saturation alerts
    db.save_market_snapshot(
        120,
        "macro",
        {
            "tick": 120,
            "sectors": {
                "orbital_compute": {"base_price_usd": 620.0, "demand_capacity": 90.0, "tick_world_supply": 5.0},
                "beamed_energy": {"base_price_usd": 480.0, "demand_capacity": 115.0, "tick_world_supply": 5.0},
                "zero_g_manufacturing": {"base_price_usd": 175_000.0, "demand_capacity": 62.0, "tick_world_supply": 0.0},
                "rare_metals": {"base_price_usd": 105_000.0, "demand_capacity": 135.0, "tick_world_supply": 0.0},
            },
        },
    )
    open_rec = recommend_next_plays(db, catalog)
    assert open_rec["home_spaceport_id"] == "earth_jiuquan"
    assert open_rec["manufacturing_cost_mult"] == pytest.approx(0.84)
    assert open_rec["earth_orbit_achieved"] is True
    assert open_rec["recovered_boosters"] == 1
    assert open_rec["booster_reuse_savings_usd"] > 0.0
    assert open_rec["infra_nev_appraisal_mult"] == pytest.approx(INFRA_NEV_APPRAISAL_MULT)
    assert open_rec["credit_headroom_usd"] == pytest.approx(2_500_000.0)
    assert open_rec["diversification_alerts"] == []

    # Case B: NMS Cobalt-crash test — saturate orbital_compute AND beamed_energy heavily!
    db.save_market_snapshot(
        125,
        "macro",
        {
            "tick": 125,
            "sectors": {
                "orbital_compute": {"base_price_usd": 620.0, "demand_capacity": 90.0, "tick_world_supply": 250.0},
                "beamed_energy": {"base_price_usd": 480.0, "demand_capacity": 115.0, "tick_world_supply": 300.0},
                "zero_g_manufacturing": {"base_price_usd": 175_000.0, "demand_capacity": 62.0, "tick_world_supply": 0.0},
                "rare_metals": {"base_price_usd": 105_000.0, "demand_capacity": 135.0, "tick_world_supply": 0.0},
            },
        },
    )
    sat_rec = recommend_next_plays(db, catalog)
    assert len(sat_rec["diversification_alerts"]) == 2
    assert sat_rec["macro_curve_health"]["orbital_compute"]["status"] == "saturated_rotate"
    assert sat_rec["macro_curve_health"]["beamed_energy"]["status"] == "saturated_rotate"

    macro_plays = [
        p for p in sat_rec["ranked_plays"]
        if p["curve"] in ("orbital_compute", "beamed_energy", "zero_g_manufacturing", "rare_metals")
    ]
    # Un-saturated curves (zero_g_manufacturing / rare_metals) must outrank saturated compute/power!
    assert macro_plays[0]["curve"] in ("zero_g_manufacturing", "rare_metals")
    sat_scores = {p["curve"]: p["score"] for p in macro_plays}
    assert sat_scores["zero_g_manufacturing"] > sat_scores["orbital_compute"]
    assert sat_scores["zero_g_manufacturing"] > sat_scores["beamed_energy"]

    # Read-only invariant: zero outbox / approval_requests mutations
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


# --------------------------------------------------------------------------- 4. Tollbooth & Survey Intel Planner
def test_plan_tollbooth_and_intel_generates_validated_tariffs_and_listings(db, snapshot, catalog):
    extra_bp = {
        "bp_tb": {
            "id": "bp_tb",
            "name": "Albion Relay Depot",
            "frame": "frame_orbital",
            "modules": ["comms_relay", "power_beamer", "propellant_tank", "sensor_suite"],
            "comms_bandwidth": 125.0,
            "beam_capacity_kw": 140.0,
        }
    }
    extra_asm = {
        "asm_tb_1": {
            "assembly_id": "asm_tb_1",
            "label": "Farside Tollbooth",
            "blueprint_id": "bp_tb",
            "node_id": "farside_relay",
            "in_transit": False,
            "fuel_lox_t": 25.0,
            "utility_tariff": {"public_access": False},
            "policy": {},
        }
    }
    _seed_world(db, snapshot, tick=90, extra_blueprints=extra_bp, extra_assemblies=extra_asm)

    # Seed high-grade lunar geoscan cell in SQLite
    db.ingest_packets(
        1,
        [{
            "seq": 1,
            "tick": 90,
            "kind": "recon_geoscan",
            "data": {
                "body_id": "moon",
                "pass_bandwidth_kbps": 80_000.0,
                "cells": [{
                    "body_id": "moon",
                    "lat_deg": -89.4,
                    "lon_deg": 120.0,
                    "scanned_tick": 90,
                    "noise_sigma": 0.04,
                    "grades": {"water_ice": 0.85, "rare_earths": 0.42},
                    "terrain_slope_deg": 4.0,
                    "boulder_hazard": 0.1,
                    "horizon_sun_mask": 0.9,
                    "co2_atm_available": False,
                }],
            },
        }],
        "ws",
    )

    actions = plan_tollbooth_and_intel(build_world(db), catalog, db=db)
    assert len(actions) >= 4
    for act in actions:
        assert A.validate_action(act) == [], f"Invalid action: {act}"

    kinds = [a["kind"] for a in actions]
    assert "set_utility_tariff" in kinds
    assert "set_earth_pad_tariff" in kinds
    listings = [a for a in actions if a["kind"] == "publish_service_listing"]
    service_kinds = {a["service_kind"] for a in listings}
    assert {"power_supply", "depot_fuel", "survey_intel"}.issubset(service_kinds)
