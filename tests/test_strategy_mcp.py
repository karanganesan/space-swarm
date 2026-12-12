"""Unit tests for groundseg.strategy.* and groundseg.mcp_server."""
from __future__ import annotations

import io
import json
import math

import pytest

from groundseg.actions import validate_action
from groundseg.mcp_server import McpServer, run_readonly_sql, serve_stdio, validate_readonly_sql
from groundseg.strategy.dashboard import build_dashboard, classify_thermal_status, format_dashboard_text
from groundseg.strategy.markets import (
    amm_impact_k,
    analyze_macro_curves,
    macro_export_price,
    orderbook_summary,
    plan_limit_orders,
    spot_buy_cost,
    spot_sell_revenue,
)
from groundseg.strategy.revenue import (
    beamed_power_roi,
    compute_thermal_factor,
    credit_decision,
    earth_pad_tariff_plan,
    mass_driver_energy_kwh,
    nev_report,
    orbital_compute_roi,
    peering_policy_plan,
    utility_tariff_plan,
    zero_g_return_roi,
)
from groundseg.strategy.rfps import RfpEvaluation, build_consortium_proposal, evaluate_rfp, list_open_rfps


def _seed_rich_db(db, snapshot):
    """Populate SQLite with realistic stream packets, snapshot, and public market snapshots."""
    db.set_meta("company_id", "co-albion")
    db.set_meta("home_spaceport_id", "earth_kourou")
    snap = dict(snapshot)
    snap["company_id"] = "co-albion"
    snap["home_spaceport_id"] = "earth_kourou"
    snap["tick"] = 100
    snap["transits"] = [{"id": "tr-1", "assembly_id": "asm-2", "from": "leo_return", "to": "llo_depot"}]
    db.save_state_snapshot(100, True, snap)

    packets = [
        {
            "seq": 1,
            "tick": 100,
            "kind": "telemetry_pulse",
            "data": {
                "tick": 100,
                "cash": 3_000_000.0,
                "credit_debt": 200_000.0,
                "beamed_power_revenue_usd": 10_000.0,
                "orbital_compute_revenue_usd": 5_000.0,
                "home_spaceport_id": "earth_kourou",
                "home_weather": {
                    "spaceport_id": "earth_kourou",
                    "wind_shear_ms": 9.5,
                    "cloud_cover": 0.2,
                    "lightning_risk": 0.01,
                    "clearance": "clear",
                    "next_clear_eta_ticks": 0,
                },
                "in_transit_count": 1,
                "command_queue_len": 1,
                "assemblies": [
                    {
                        "assembly_id": "asm-1",
                        "label": "GEO-Power-1",
                        "node_id": "geo_ring",
                        "in_transit": False,
                        "link_tier": "high_gain_pass",
                        "health": 0.98,
                        "battery_kwh": 400.0,
                        "fuel_t": 5.0,
                        "power_ratio": 1.0,
                        "bus_temp_k": 295.0,
                        "has_fault": False,
                    },
                    {
                        "assembly_id": "asm-2",
                        "label": "Luna-Tug-1",
                        "node_id": "llo_depot",
                        "in_transit": True,
                        "link_tier": "low_rate_beacon",
                        "health": 0.72,
                        "battery_kwh": 120.0,
                        "fuel_t": 12.5,
                        "power_ratio": 0.8,
                        "bus_temp_k": 401.5,
                        "has_fault": True,
                        "next_pass_tick": 115,
                    },
                ],
            },
        },
        {
            "seq": 2,
            "tick": 110,
            "kind": "telemetry_pulse",
            "data": {
                "tick": 110,
                "cash": 3_120_000.0,
                "credit_debt": 200_000.0,
                "beamed_power_revenue_usd": 22_000.0,
                "orbital_compute_revenue_usd": 17_000.0,
                "home_spaceport_id": "earth_kourou",
                "home_weather": {
                    "spaceport_id": "earth_kourou",
                    "wind_shear_ms": 14.0,
                    "cloud_cover": 0.35,
                    "lightning_risk": 0.03,
                    "clearance": "clear",
                    "next_clear_eta_ticks": 0,
                },
                "in_transit_count": 1,
                "command_queue_len": 1,
                "assemblies": [
                    {
                        "assembly_id": "asm-1",
                        "label": "GEO-Power-1",
                        "node_id": "geo_ring",
                        "in_transit": False,
                        "link_tier": "high_gain_pass",
                        "health": 0.98,
                        "battery_kwh": 420.0,
                        "fuel_t": 5.0,
                        "power_ratio": 1.0,
                        "bus_temp_k": 296.0,
                        "has_fault": False,
                    },
                    {
                        "assembly_id": "asm-2",
                        "label": "Luna-Tug-1",
                        "node_id": "llo_depot",
                        "in_transit": True,
                        "link_tier": "occluded_blackout",
                        "health": 0.70,
                        "battery_kwh": 110.0,
                        "fuel_t": 11.0,
                        "power_ratio": 0.75,
                        "bus_temp_k": 402.0,
                        "has_fault": True,
                        "next_pass_tick": 118,
                    },
                ],
            },
        },
        {
            "seq": 3,
            "tick": 110,
            "kind": "action_receipt",
            "data": {
                "company_id": "co-albion",
                "ok": True,
                "summary": "Queued scan at shackleton_rim",
                "created_id": "cmd-001",
                "command_id": "cmd-001",
                "target_node": "shackleton_rim",
                "queued_for_pass_tick": 114,
                "execute_tick": 115,
            },
        },
        {
            "seq": 4,
            "tick": 110,
            "kind": "recon_geoscan",
            "data": {
                "body_id": "moon",
                "pass_bandwidth_kbps": 140_000.0,
                "cells": [
                    {
                        "body_id": "moon",
                        "lat_deg": -89.4,
                        "lon_deg": 122.0,
                        "scanned_tick": 109,
                        "noise_sigma": 0.05,
                        "grades": {"water_ice": 0.12, "rare_earths": 0.03},
                        "terrain_slope_deg": 5.0,
                        "boulder_hazard": 0.1,
                        "horizon_sun_mask": 0.90,
                        "co2_atm_available": False,
                    },
                    {
                        "body_id": "moon",
                        "lat_deg": -85.0,
                        "lon_deg": 40.0,
                        "scanned_tick": 109,
                        "noise_sigma": 0.07,
                        "grades": {"water_ice": 0.02, "regolith": 0.9},
                        "terrain_slope_deg": 32.0,
                        "boulder_hazard": 0.5,
                        "horizon_sun_mask": 0.40,
                        "co2_atm_available": False,
                    },
                ],
            },
        },
        {
            "seq": 5,
            "tick": 110,
            "kind": "assay_discovery",
            "data": {
                "node_id": "shackleton_rim",
                "survey_level": 2,
                "direct_survey": True,
                "revealed_deposits": {"water_ice": 0.08},
                "discovered_quirk": "polar_perpetual_ridge",
            },
        },
        {
            "seq": 6,
            "tick": 110,
            "kind": "flight_playback",
            "data": {
                "id": "flt-01",
                "tick": 108,
                "assembly_id": "asm-1",
                "phase": "ascent",
                "outcome": "success",
                "from_node": "earth_kourou",
                "to_node": "leo_return",
                "diagnostic": "Orbit achieved",
                "flight_time_s": 470.0,
                "peak_q_pa": 31000.0,
                "peak_g_load": 4.2,
                "booster_recovered": True,
                "propellant_remaining_t": 22.0,
            },
        },
        {
            "seq": 7,
            "tick": 110,
            "kind": "order_fill",
            "data": {
                "id": "trd-1",
                "tick": 109,
                "node_id": "llo_depot",
                "commodity": "lox",
                "buyer_id": "co-albion",
                "seller_id": "co-rival",
                "price": 1250.0,
                "quantity": 10.0,
            },
        },
        {
            "seq": 8,
            "tick": 110,
            "kind": "event",
            "data": {
                "tick": 110,
                "severity": "warning",
                "category": "thermal_runaway",
                "message": "Assembly asm-2 exceeded 395 K",
            },
        },
        {
            "seq": 9,
            "tick": 110,
            "kind": "dm_received",
            "data": {
                "id": "msg-1",
                "tick": 110,
                "sender_id": "co-rival",
                "recipient_id": "co-albion",
                "topic": "lox_swap",
                "body": "Need 20t LOX at LLO.",
            },
        },
    ]
    db.ingest_packets(0, packets, "ws")

    db.save_market_snapshot(
        110,
        "macro",
        {
            "tick": 110,
            "batch_clearing_interval_ticks": 1,
            "clearing_fee_bps": 50,
            "sectors": {
                "beamed_energy": {"base_price_usd": 480.0, "demand_capacity": 120.0, "tick_world_supply": 30.0},
                "orbital_compute": {"base_price_usd": 620.0, "demand_capacity": 95.0, "tick_world_supply": 47.5},
                "zero_g_manufacturing": {"base_price_usd": 175000.0, "demand_capacity": 70.0, "tick_world_supply": 0.0},
                "rare_metals": {"base_price_usd": 105000.0, "demand_capacity": 140.0, "tick_world_supply": 14.0},
            },
        },
    )
    db.save_market_snapshot(
        110,
        "orderbook",
        {
            "tick": 110,
            "orders": [
                {"node_id": "llo_depot", "commodity": "lox", "side": "buy", "limit_price": 1200.0, "quantity": 40.0},
                {"node_id": "llo_depot", "commodity": "lox", "side": "buy", "limit_price": 1240.0, "quantity": 15.0},
                {"node_id": "llo_depot", "commodity": "lox", "side": "sell", "limit_price": 1300.0, "quantity": 25.0},
                {"node_id": "leo_return", "commodity": "lh2", "side": "sell", "limit_price": 4500.0, "quantity": 10.0},
            ],
            "recent_trades": [
                {"node_id": "llo_depot", "commodity": "lox", "tick": 108, "price": 1260.0, "quantity": 10.0},
                {"node_id": "llo_depot", "commodity": "lox", "tick": 109, "price": 1280.0, "quantity": 30.0},
            ],
        },
    )
    db.save_market_snapshot(
        110,
        "rfps",
        {
            "tick": 110,
            "rfps": [
                {
                    "id": "rfp-open-1",
                    "title": "Deliver 10t LOX to LLO",
                    "status": "open",
                    "ceiling_payout": 500_000.0,
                    "bid_deadline_tick": 140,
                    "bid_count": 2,
                },
                {
                    "id": "rfp-open-2",
                    "title": "Lunar Relay",
                    "status": "open",
                    "ceiling_payout": 900_000.0,
                    "bid_deadline_tick": 160,
                    "bid_count": 0,
                },
                {
                    "id": "rfp-expired",
                    "title": "Old RFP",
                    "status": "open",
                    "ceiling_payout": 700_000.0,
                    "bid_deadline_tick": 105,
                    "bid_count": 1,
                },
                {
                    "id": "rfp-settled",
                    "title": "Done RFP",
                    "status": "settled",
                    "ceiling_payout": 700_000.0,
                    "bid_deadline_tick": 200,
                    "bid_count": 3,
                },
            ],
        },
    )
    db.save_market_snapshot(
        100,
        "leaderboard",
        {
            "tick": 100,
            "leaderboard": [
                {"rank": 1, "score": {"company_id": "co-rival", "net_economic_value": 5_000_000.0}},
                {"rank": 2, "score": {"company_id": "co-albion", "net_economic_value": 4_100_000.0}},
            ],
        },
    )
    db.save_market_snapshot(
        110,
        "leaderboard",
        {
            "tick": 110,
            "leaderboard": [
                {"rank": 1, "score": {"company_id": "co-rival", "net_economic_value": 5_200_000.0}},
                {"rank": 2, "score": {"company_id": "co-albion", "net_economic_value": 4_600_000.0}},
            ],
        },
    )


# ---------------------------------------------------------------------- markets.py
class TestMarkets:
    def test_spot_buy_amm_path_independence_and_coefficients(self):
        assert amm_impact_k("lox") == pytest.approx(0.00026)
        assert amm_impact_k("lh2") == pytest.approx(0.00026)
        assert amm_impact_k("rp1") == pytest.approx(0.00026)
        assert amm_impact_k("lch4") == pytest.approx(0.00026)
        assert amm_impact_k("xenon") == pytest.approx(0.0052)
        assert amm_impact_k("metals") == pytest.approx(0.0052)

        # Path independence of integral_0^(q1+q2) ask_0 * exp(k*q) dq
        k = amm_impact_k("lox")
        mid = 140.4
        q1, q2 = 120.0, 80.0
        c_total = spot_buy_cost(mid, q1 + q2, "lox", regional_mult=1.12, spread=0.14)
        c_split = spot_buy_cost(mid, q1, "lox", regional_mult=1.12, spread=0.14) + spot_buy_cost(
            mid * math.exp(k * q1), q2, "lox", regional_mult=1.12, spread=0.14
        )
        assert c_total == pytest.approx(c_split, rel=1e-9)

        # Small-qty limit approaches 1.07 * mid * regional_mult
        tiny = spot_buy_cost(1000.0, 1e-4, "metals", regional_mult=1.0, spread=0.14) / 1e-4
        assert tiny == pytest.approx(1070.0, rel=1e-4)

        # Bulk metals suffers much higher relative slippage than bulk lox
        slip_lox = spot_buy_cost(100.0, 200.0, "lox") / (100.0 * 1.07 * 200.0)
        slip_met = spot_buy_cost(100.0, 200.0, "metals") / (100.0 * 1.07 * 200.0)
        assert slip_met > slip_lox > 1.0
        assert spot_buy_cost(100.0, 0.0, "lox") == 0.0

    def test_spot_sell_revenue_haircut(self):
        assert spot_sell_revenue(1000.0, 10.0, is_provenance_export=False) == pytest.approx(5000.0)
        assert spot_sell_revenue(1000.0, 10.0, is_provenance_export=True) == pytest.approx(10000.0)

    def test_macro_export_price_and_analysis(self, db, snapshot):
        assert macro_export_price("beamed_energy", 0.0, 115.0) == pytest.approx(480.0)
        assert macro_export_price("beamed_energy", 115.0, 115.0) == pytest.approx(480.0 / 1.65)
        assert macro_export_price("orbital_compute", 45.0, 90.0) == pytest.approx(620.0 / (1.0 + 0.65 * 0.5))
        assert macro_export_price("zero_g_manufacturing", 0.0, 62.0) == pytest.approx(175_000.0)
        assert macro_export_price("rare_metals", 135.0, 135.0) == pytest.approx(105_000.0 / 1.65)
        with pytest.raises(ValueError):
            macro_export_price("unknown_sector", 0.0, 100.0)

        assert analyze_macro_curves(db)["available"] is False
        _seed_rich_db(db, snapshot)
        res = analyze_macro_curves(db)
        assert res["available"] is True
        assert res["tick"] == 110
        assert res["curves"]["beamed_energy"]["saturation_ratio"] == pytest.approx(0.25)
        assert res["curves"]["beamed_energy"]["clearing_price_usd"] == pytest.approx(480.0 / (1.0 + 0.65 * 0.25), rel=1e-4)
        assert res["curves"]["orbital_compute"]["headroom"] == pytest.approx(47.5)

    def test_orderbook_summary_and_limit_order_planner(self, db, snapshot):
        assert orderbook_summary(db)["available"] is False
        _seed_rich_db(db, snapshot)

        ob = orderbook_summary(db, node_id="llo_depot", commodity="lox")
        assert ob["available"] is True
        assert ob["best_bid"] == pytest.approx(1240.0)
        assert ob["best_ask"] == pytest.approx(1300.0)
        assert ob["mid"] == pytest.approx(1270.0)
        assert ob["spread"] == pytest.approx(60.0)
        assert ob["bid_depth_t"] == pytest.approx(55.0)
        assert ob["ask_depth_t"] == pytest.approx(25.0)
        book = ob["books"]["llo_depot:lox"]
        assert book["vwap"] == pytest.approx((10 * 1260 + 30 * 1280) / 40.0)
        assert book["last_trade_price"] == pytest.approx(1280.0)

        # Splitting into <= 500 t chunks and validating every action
        orders = plan_limit_orders("llo_depot", "lox", "sell", 1200.0, 1290.0, existing_resting_count=0, ttl_ticks=180)
        assert [o["quantity"] for o in orders] == [500.0, 500.0, 200.0]
        assert all(validate_action(o) == [] for o in orders)

        # Respecting 32 resting order cap
        capped = plan_limit_orders("llo_depot", "lox", "buy", 1500.0, 1200.0, existing_resting_count=30)
        assert len(capped) == 2
        assert all(validate_action(o) == [] for o in capped)
        assert plan_limit_orders("llo_depot", "lox", "buy", 100.0, 1200.0, existing_resting_count=32) == []

        with pytest.raises(ValueError):
            plan_limit_orders("llo_depot", "not_a_commodity", "buy", 10.0, 100.0)


# ---------------------------------------------------------------------- rfps.py
class TestRfps:
    def test_list_open_rfps_and_evaluation(self, db, snapshot):
        _seed_rich_db(db, snapshot)
        rfps = list_open_rfps(db, current_tick=110)
        assert [r["id"] for r in rfps] == ["rfp-open-1", "rfp-open-2"]
        assert rfps[0]["ticks_remaining"] == 30

        # Eligible evaluation: more competition lowers recommended ask
        ev0 = evaluate_rfp(rfps[1], estimated_cost_usd=200_000.0, current_tick=110, available_cash=500_000.0)
        assert isinstance(ev0, RfpEvaluation)
        assert ev0.eligible is True
        assert ev0.min_bid <= ev0.recommended_ask_payout <= ev0.max_bid
        assert ev0.performance_bond_usd == pytest.approx(0.10 * ev0.recommended_ask_payout, abs=0.02)
        assert ev0.action is not None and validate_action(ev0.action) == []

        rfp_more_bids = {**rfps[1], "bid_count": 5}
        ev5 = evaluate_rfp(rfp_more_bids, estimated_cost_usd=200_000.0, current_tick=110, available_cash=500_000.0)
        assert ev5.eligible is True
        assert ev5.recommended_ask_payout < ev0.recommended_ask_payout

        # Insufficient bond cash -> ineligible
        ev_poor = evaluate_rfp(rfps[1], estimated_cost_usd=200_000.0, current_tick=110, available_cash=1_000.0)
        assert ev_poor.eligible is False
        assert ev_poor.bond_affordable is False
        assert ev_poor.action is None

        # Past deadline -> ineligible
        ev_late = evaluate_rfp(rfps[0], estimated_cost_usd=100_000.0, current_tick=140, available_cash=500_000.0)
        assert ev_late.eligible is False
        assert ev_late.action is None

        # Unprofitable -> ineligible
        ev_loss = evaluate_rfp(rfps[0], estimated_cost_usd=600_000.0, current_tick=110, available_cash=500_000.0)
        assert ev_loss.eligible is False
        assert ev_loss.action is None

    def test_consortium_proposal_validation(self):
        legs = [
            {
                "description": "Deliver 12t refined_rare to earth",
                "kind": "commodity_delivery",
                "node_id": "earth",
                "commodity": "refined_rare",
                "quantity": 12.0,
                "share_bps": 6000,
            },
            {
                "description": "Provide relay coverage at moon",
                "kind": "relay_coverage",
                "node_id": "llo_depot",
                "min_bandwidth": 100.0,
                "sustain_ticks": 200,
                "share_bps": 4000,
            },
        ]
        action = build_consortium_proposal("Lunar Rare Consortium", legs, target_rfp_id="rfp-open-1", sponsor_bounty=5000.0)
        assert validate_action(action) == []
        assert sum(leg["share_bps"] for leg in action["legs"]) == 10_000

        bad_legs = [{**legs[0], "share_bps": 5000}, {**legs[1], "share_bps": 4000}]
        with pytest.raises(ValueError, match="10000"):
            build_consortium_proposal("Bad Split", bad_legs)


# ---------------------------------------------------------------------- revenue.py
class TestRevenue:
    def test_beamed_power_roi(self):
        geo = beamed_power_roi("geo_ring", tx_count=2, macro_price_per_mwh=480.0, build_cost_usd=300_000.0)
        meo = beamed_power_roi("meo_ring", tx_count=2, macro_price_per_mwh=480.0, build_cost_usd=300_000.0)
        sso = beamed_power_roi("sso_polar", tx_count=2, macro_price_per_mwh=480.0, build_cost_usd=300_000.0)
        leo = beamed_power_roi("leo_return", tx_count=2, macro_price_per_mwh=480.0, build_cost_usd=300_000.0)

        assert geo["mwh_per_tick"] == pytest.approx(2 * 0.42 * 8.64 * 1.00 * 0.98, rel=1e-5)
        assert geo["mwh_per_tick"] > sso["mwh_per_tick"] > meo["mwh_per_tick"] > leo["mwh_per_tick"]
        assert geo["payback_ticks"] < leo["payback_ticks"]
        assert validate_action(geo["blueprint_action"]) == []

    def test_orbital_compute_roi_thermal_and_bandwidth(self):
        assert compute_thermal_factor(217.9) == 0.0
        assert compute_thermal_factor(218.0) == 1.0
        assert compute_thermal_factor(335.0) == 1.0
        assert compute_thermal_factor(360.0) == pytest.approx(0.5)
        assert compute_thermal_factor(385.0) == 0.0

        nom = orbital_compute_roi("geo_ring", cluster_count=2, pass_bandwidth_kbps=150_000.0, bus_temp_k=295.0)
        assert nom["power_draw_kw"] == 360.0
        assert nom["effective_pflops"] == pytest.approx(9.0)
        assert nom["revenue_per_tick_usd"] == pytest.approx(9.0 * 620.0)
        assert nom["bottleneck"] == "nominal"
        assert validate_action(nom["blueprint_action"]) == []

        hot = orbital_compute_roi("leo_return", cluster_count=2, pass_bandwidth_kbps=150_000.0, bus_temp_k=360.0)
        assert hot["effective_pflops"] == pytest.approx(4.5)
        assert hot["bottleneck"] == "thermal_derate"

        bw = orbital_compute_roi("mars_orbit", cluster_count=2, pass_bandwidth_kbps=2400.0, bus_temp_k=295.0)
        assert bw["effective_pflops"] == pytest.approx(2.0)
        assert bw["bottleneck"] == "downlink_bandwidth"

    def test_zero_g_and_mass_driver(self):
        biopharma = zero_g_return_roi("zero_g_biopharma", 5.0, 400_000.0, macro_mult=1.0)
        assert biopharma["gross_revenue_usd"] == pytest.approx(5.0 * 241_800.0)
        assert biopharma["profitable"] is True

        semi = zero_g_return_roi("zero_g_semiconductors", 2.0, 500_000.0, macro_mult=0.9)
        assert semi["unit_price_per_t"] == pytest.approx(137_700.0 * 0.9)
        assert semi["profitable"] is False

        zblan = zero_g_return_roi("zblan_fiber", 4.0, 500_000.0)
        assert zblan["gross_revenue_usd"] == pytest.approx(700_000.0)

        expected_kwh = (0.5 * 20.0 * 1000.0 * (1700.0 ** 2)) / (3.6e6 * 0.62)
        assert mass_driver_energy_kwh(20.0, 1700.0) == pytest.approx(expected_kwh, rel=1e-12)

    def test_credit_decision_and_tariffs(self):
        # Net-NEV positive draw within post-orbit $2.5M ceiling
        dec = credit_decision(
            cash_usd=200_000.0,
            credit_debt_usd=500_000.0,
            earth_orbit_achieved=True,
            project_cost_usd=1_500_000.0,
            expected_net_profit_usd=400_000.0,
            project_ticks=200,
        )
        assert dec["recommendation"] == "draw_credit"
        assert dec["credit_ceiling_usd"] == 2_500_000.0
        assert dec["draw_amount_usd"] == pytest.approx(1_300_000.0)
        assert dec["origination_fee_usd"] == pytest.approx(26_000.0)
        assert dec["interest_cost_usd"] == pytest.approx(1_300_000.0 * 0.00015 * 200)
        assert dec["action"] is not None and validate_action(dec["action"]) == []

        # Pre-orbit ceiling blocks $1.3M draw
        blocked = credit_decision(
            cash_usd=200_000.0,
            credit_debt_usd=0.0,
            earth_orbit_achieved=False,
            project_cost_usd=1_500_000.0,
            expected_net_profit_usd=400_000.0,
            project_ticks=200,
        )
        assert blocked["recommendation"] == "decline"
        assert blocked["action"] is None

        # Unprofitable after interest -> decline
        neg = credit_decision(
            cash_usd=0.0,
            credit_debt_usd=0.0,
            earth_orbit_achieved=False,
            project_cost_usd=500_000.0,
            expected_net_profit_usd=5_000.0,
            project_ticks=200,
        )
        assert neg["recommendation"] == "decline"

        # Surplus cash with existing debt -> repay_credit
        repay = credit_decision(
            cash_usd=900_000.0,
            credit_debt_usd=250_000.0,
            earth_orbit_achieved=True,
            project_cost_usd=300_000.0,
            expected_net_profit_usd=100_000.0,
            project_ticks=100,
        )
        assert repay["recommendation"] == "repay_credit"
        assert repay["repay_amount_usd"] == pytest.approx(250_000.0)
        assert validate_action(repay["action"]) == []

        # Tariffs & peering actions pass validate_action
        u_act = utility_tariff_plan(
            "asm-depot-1",
            public_access=True,
            depot_price_per_t={"lox": 1400.0, "lh2": 4800.0},
            power_price_per_kwh=0.85,
            relay_price_per_cmd=120.0,
            pad_fee_per_landing=4500.0,
            shipyard_fee_per_t=18000.0,
        )
        assert validate_action(u_act) == []
        e_act = earth_pad_tariff_plan("earth_kourou", public_access=True, launch_fee_usd=15000.0, dish_peering_fee_usd=500.0)
        assert validate_action(e_act) == []
        e_act2 = utility_tariff_plan(spaceport_id="earth_kourou", public_access=True, launch_fee_usd=15000.0)
        assert validate_action(e_act2) == []
        p_act = peering_policy_plan(max_auto_relay_fee=250.0, max_auto_pad_fee=5000.0)
        assert validate_action(p_act) == []

    def test_nev_report(self, db, snapshot):
        _seed_rich_db(db, snapshot)
        rep = nev_report(db)
        assert rep["tick"] == 110
        assert rep["cash_usd"] == pytest.approx(3_120_000.0)
        assert rep["credit_debt_usd"] == pytest.approx(200_000.0)
        assert rep["beamed_power_revenue_usd"] == pytest.approx(22_000.0)
        assert rep["orbital_compute_revenue_usd"] == pytest.approx(17_000.0)
        assert rep["beamed_power_revenue_per_tick"] == pytest.approx(1_200.0)
        assert rep["leaderboard_rank"] == 2
        assert rep["leaderboard_nev"] == pytest.approx(4_600_000.0)
        assert rep["nev_delta"] == pytest.approx(500_000.0)
        assert rep["nev_per_tick"] == pytest.approx(50_000.0)
        assert rep["nev_gap_to_leader"] == pytest.approx(600_000.0)


# ---------------------------------------------------------------------- dashboard.py
class TestDashboard:
    def test_build_and_format_dashboard(self, db, snapshot, catalog):
        assert classify_thermal_status(200.0) == "freeze"
        assert classify_thermal_status(230.0) == "cold_derate"
        assert classify_thermal_status(295.0) == "nominal"
        assert classify_thermal_status(360.0) == "thermal_throttle"
        assert classify_thermal_status(402.0) == "thermal_runaway"

        _seed_rich_db(db, snapshot)
        dash = build_dashboard(db, catalog)
        assert dash["dsn_cost_usd"] == 0.0
        assert dash["meta"]["tick"] == 110
        assert dash["meta"]["company_id"] == "co-albion"
        assert dash["fleet"]["summary"]["faulted"] == 1
        assert dash["fleet"]["summary"]["thermal_alerts"] == 1
        assert dash["rfps"]["open_count"] == 2
        assert dash["recon"]["geoscan_cell_count"] == 2
        assert dash["recon"]["top_geoscan_sites"][0]["lat_deg"] == pytest.approx(-89.4)
        assert dash["flights"]["success_count"] == 1
        assert len(dash["comms"]["recent_events"]) == 1
        assert len(dash["comms"]["recent_dms"]) == 1

        txt = format_dashboard_text(dash)
        for header in ("FINANCE", "WEATHER", "FLEET", "MARKETS", "RFPS", "RECON", "FLIGHTS", "COMMS"):
            assert header in txt


# ---------------------------------------------------------------------- mcp_server.py
class TestMcpServer:
    def test_jsonrpc_lifecycle_and_all_tools(self, db, snapshot, catalog):
        _seed_rich_db(db, snapshot)
        srv = McpServer(db, catalog)

        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp["result"]["serverInfo"]["name"] == "groundseg-mcp"
        assert "tools" in init_resp["result"]["capabilities"]

        # Notification returns None
        assert srv.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

        # Ping
        ping_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        assert ping_resp["result"] == {}

        # tools/list exposes >= 11 expected tools
        list_resp = srv.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        expected = {
            "dashboard",
            "fleet_health",
            "plan_azimuth",
            "plan_transfer",
            "market_summary",
            "open_rfps",
            "nev_report",
            "top_geoscan_sites",
            "fsw_status",
            "recent_events",
            "sql_readonly",
        }
        assert expected.issubset(tool_names)

        def call(name, arguments=None):
            resp = srv.handle_request(
                {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
            )
            assert "result" in resp, resp
            assert resp["result"]["isError"] is False, resp
            text = resp["result"]["content"][0]["text"]
            return text

        assert json.loads(call("dashboard"))["meta"]["tick"] == 110
        assert "FINANCE" in call("dashboard", {"format": "text"})
        assert json.loads(call("fleet_health"))["summary"]["faulted"] == 1

        az = json.loads(call("plan_azimuth", {"target_node": "leo_return", "spaceport_id": "earth_kourou"}))
        assert az["exact"] is True
        assert 0.0 <= az["azimuth_deg"] <= 360.0

        tr = json.loads(call("plan_transfer", {"from_node": "leo_return", "to_node": "geo_ring", "now_tick": 110}))
        assert tr["feasible"] is True
        assert tr["tof_hours"] > 0

        mkt = json.loads(call("market_summary", {"node_id": "llo_depot", "commodity": "lox"}))
        assert mkt["macro"]["available"] is True
        assert mkt["orderbook"]["best_bid"] == pytest.approx(1240.0)

        rfps = json.loads(call("open_rfps", {"current_tick": 110, "estimated_cost_usd": 150_000.0}))
        assert rfps["count"] == 2
        assert len(rfps["evaluations"]) == 2

        nev = json.loads(call("nev_report"))
        assert nev["leaderboard_rank"] == 2

        sites = json.loads(call("top_geoscan_sites", {"body_id": "moon", "max_slope_deg": 20.0}))
        assert sites["count"] == 1
        assert sites["sites"][0]["lat_deg"] == pytest.approx(-89.4)

        fsw = json.loads(call("fsw_status"))
        assert fsw["count"] >= 1
        assert all(p["lint_ok"] for p in fsw["programs"])

        evts = json.loads(call("recent_events", {"category": "thermal_runaway"}))
        assert len(evts["events"]) == 1
        assert len(evts["action_receipts"]) >= 1
        assert len(evts["dms"]) == 1

        sql_res = json.loads(call("sql_readonly", {"sql": "SELECT kind, COUNT(*) AS n FROM packets GROUP BY kind"}))
        assert sql_res["row_count"] >= 5

        cte_res = json.loads(
            call("sql_readonly", {"sql": "WITH p AS (SELECT tick, cash FROM telemetry_pulses) SELECT MAX(cash) AS max_cash FROM p"})
        )
        assert cte_res["rows"][0]["max_cash"] == pytest.approx(3_120_000.0)

    @pytest.mark.parametrize(
        "bad_sql",
        [
            "DELETE FROM packets",
            "INSERT INTO meta(key, value) VALUES('x', '1')",
            "UPDATE meta SET value='2' WHERE key='company_id'",
            "DROP TABLE packets",
            "CREATE TABLE evil(x INT)",
            "ALTER TABLE meta ADD COLUMN z INT",
            "PRAGMA journal_mode=DELETE",
            "ATTACH DATABASE '/tmp/x.db' AS x",
            "SELECT 1; DROP TABLE packets",
            "   -- comment\nDELETE FROM events",
        ],
    )
    def test_sql_readonly_rejects_mutations(self, db, snapshot, catalog, bad_sql):
        _seed_rich_db(db, snapshot)
        before_packets = db.conn.execute("SELECT COUNT(*) FROM packets").fetchone()[0]

        with pytest.raises(ValueError):
            validate_readonly_sql(bad_sql)

        srv = McpServer(db, catalog)
        resp = srv.handle_request(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "sql_readonly", "arguments": {"sql": bad_sql}}}
        )
        assert resp["result"]["isError"] is True

        # Ensure DB was completely untouched
        after_packets = db.conn.execute("SELECT COUNT(*) FROM packets").fetchone()[0]
        assert after_packets == before_packets

    def test_serve_stdio_roundtrip(self, db, snapshot, catalog):
        _seed_rich_db(db, snapshot)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nev_report", "arguments": {}}},
        ]
        stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
        stdout = io.StringIO()
        serve_stdio(db, catalog, stdin=stdin, stdout=stdout)
        lines = [ln for ln in stdout.getvalue().splitlines() if ln.strip()]
        assert len(lines) == 3  # notification produces no response
        r1, r2, r3 = (json.loads(ln) for ln in lines)
        assert r1["id"] == 1 and r1["result"]["serverInfo"]["name"] == "groundseg-mcp"
        assert r2["id"] == 2 and r2["result"] == {}
        assert r3["id"] == 3 and json.loads(r3["result"]["content"][0]["text"])["tick"] == 110

    def test_run_readonly_sql_authorizer_directly(self, db, snapshot):
        _seed_rich_db(db, snapshot)
        res = run_readonly_sql(db, "SELECT assembly_id FROM assembly_telemetry ORDER BY assembly_id", limit=2)
        assert res["row_count"] == 2
        assert res["truncated"] is True
