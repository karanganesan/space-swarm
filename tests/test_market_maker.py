"""Market tests use only temporary SQLite snapshots and local dispatchers without a client."""
import json
import math
import sqlite3

import pytest

from groundseg import actions as A
from groundseg.daemon.control import Dispatcher
from groundseg.strategy.market_maker import dispatch_market_maker, main, plan_market_maker, scan_markets
from groundseg.strategy.markets import spot_buy_cost


def order(side, price, *, node="orbital", commodity="lox", company="co-other", qty=30, **other):
    return dict(node_id=node, commodity=commodity, company_id=company, side=side, limit_price=price,
                quantity=qty, **other)


def book(db, *orders, tick=12, fee=50):
    db.save_market_snapshot(tick, "orderbook", dict(tick=tick, clearing_fee_bps=fee, orders=list(orders)))


def account(db, *, tick=12, cash=1_000_000, inventory=None, orders=(), contracts=()):
    db.save_state_snapshot(tick, True, dict(tick=tick, company_id="co-us", home_spaceport_id="earth_a",
                                           cash=cash, inventories=inventory or {}, resting_orders=list(orders),
                                           p2p_contracts=list(contracts)))


def supply(lid="lst-1", node="orbital", **extra):
    return dict(id=lid, service_kind="commodity_supply", node_id=node, company_id="co-supplier",
                unit_price=60, capacity=3, **extra)


def test_catalog_only_scans_all_pairs_and_distinguishes_savings_from_profit(catalog):
    result = plan_market_maker(None, catalog)
    ports = len(catalog["earth_spaceports"])
    assert set(result["hubs"]) == set(catalog["spot_prices_by_hub"])
    assert set(result["commodities"]) == set(catalog["spot_prices_earth"])
    from groundseg.daemon.control import EARTH_SPOT_INPUTS
    available = set(result["commodities"]) & EARTH_SPOT_INPUTS
    assert result["rail_pairs_scanned"] == ports * (ports - 1) * len(available)
    assert all(row["commodity"] in available for row in result["rail_savings"])
    assert result["rail_arbitrage"] == result["actions"] == []
    assert result["rail_savings"][0]["savings_usd"] > 0
    assert "net_profit_usd" not in result["rail_savings"][0]
    assert all(d["basis"] == "catalog_mid" for d in result["depot_prices"])
    assert all(not d["node_id"].startswith("earth") for d in result["depot_prices"])
    assert result["orderbook_tick"] is None
    json.dumps(result, allow_nan=False)


def test_latest_only_remaining_qty_self_and_expired_orders_and_fees(db):
    account(db)
    book(db, order("buy", 900, node="old"), tick=10)
    book(db, order("buy", 100, remaining_qty=1.5), order("bid", 100, remaining_quantity=.5),
         order("ask", 120, remaining_qty=3), order("sell", 110, remaining_qty=0),
         order("sell", 115, expires_tick=12), order("buy", 116, company="co-us", id="own"),
         order("buy", 100, node="tight"), order("sell", 101, node="tight"),
         order("buy", 110, node="crossed"), order("sell", 100, node="crossed"),
         order("buy", 90, node="site:moon:0:1", commodity="new_element", qty=5),
         order("buy", float("nan")), order("sell", -1))
    result = scan_markets(db, {}, quantity_t=10)
    assert "old" not in result["hubs"]
    assert "new_element" in result["commodities"]
    assert result["spreads"] == [dict(node_id="orbital", commodity="lox", quantity_t=2.0, best_bid=100,
                                      best_ask=120, net_profit_usd=pytest.approx(37.8))]
    assert not scan_markets(db, {}, quantity_t=10, min_profit_usd=38)["spreads"]
    assert not plan_market_maker(db, {})["actions"]  # no duplicate or self-crossing quotes
    json.dumps(result, allow_nan=False)


def test_rail_sea_distance_cost_depth_and_amm_without_double_multiplier(db):
    catalog = {
        "earth_spaceports": [
            {"id": "earth_a", "lat_deg": 0, "lon_deg": 179.5, "propellant_cost_mult": 2},
            {"id": "earth_b", "lat_deg": 0, "lon_deg": -179.5, "propellant_cost_mult": 1.1},
            {"id": "earth_c", "lat_deg": 0},  # unknown longitude must not imply free transport
        ],
        "spot_prices_earth": {"lox": 100},
        "spot_prices_by_hub": {"earth_a": {"lox": 80}, "orbital": {"lox": 1}},
        "nodes": [{"id": "earth", "radius_km": 6371}],
    }
    account(db)
    book(db, order("buy", 150, node="earth_b", remaining_qty=2), order("buy", 10000, node="earth_c"))
    result = plan_market_maker(db, catalog, quantity_t=10)
    assert len(result["rail_arbitrage"]) == 1
    r = result["rail_arbitrage"][0]
    distance = math.pi * 6371 / 180
    expected = 2 * 150 * .995 - spot_buy_cost(80, 2, "lox") - distance * .08 * 2
    assert r["buy_source"] == "spot" and r["sell_source"] == "bid"
    assert r["quantity_t"] == 2 and r["distance_km"] == pytest.approx(distance, abs=.0001)
    assert r["net_profit_usd"] == pytest.approx(expected, abs=.0001)
    assert result["rail_savings"][0]["local_usd"] == pytest.approx(spot_buy_cost(110, 10, "lox"))
    assert result["rail_pairs_scanned"] == 2
    assert not result["actions"]  # cannot sell before custody or auto-transfer


def test_rail_matches_external_books_and_charges_each_side(db):
    ports = [{"id": "a", "lat_deg": 0, "lon_deg": 0}, {"id": "b", "lat_deg": 0, "lon_deg": 1}]
    book(db, order("ask", 90, node="a", commodity="xenon", remaining_qty=.4),
         order("bid", 120, node="b", commodity="xenon", remaining_qty=.8), fee=100)
    route, = scan_markets(db, {"earth_spaceports": ports})["rail_arbitrage"]
    assert route["net_profit_usd"] == pytest.approx(.4 * (120 * .99 - 90 * 1.01 - 6371 * math.pi / 180 * .08),
                                                   abs=.0001)


def test_depot_catalog_listing_and_public_tariff_are_references_only(db):
    account(db)
    book(db, order("sell", 140, node="new_station", commodity="lh2"))
    db.save_market_snapshot(12, "rfps", {"public_utilities": [
        dict(node_id="new_station", company_id=owner, assembly_id="asm-public",
             tariff=dict(public_access=public, depot_price_per_t={"lh2": price}))
        for owner, public, price in (("co-us", True, 2), ("co-secret", False, 3), ("co-x", True, 95))
    ]})
    db.save_market_snapshot(12, "p2p_listings", {"listings": [
        dict(node_id="new_station", service_kind="depot_fuel", id="lst-depot", unit_price=105,
             capacity=100, commodity="lh2"),
        dict(node_id="other_node", service_kind="power_supply", unit_price=1)
    ]})
    result = plan_market_maker(db, {"spot_prices_by_hub": {"new_station": {"lh2": 110}}})
    d, = result["depot_prices"]
    assert d["reference_usd_per_t"] == 95 and d["basis"] == "tariff_usd_per_t"
    assert d["best_ask"] == 140 and d["listing_usd_per_t"] == 105 and d["catalog_mid_usd_per_t"] == 110
    assert "other_node" in result["hubs"]
    assert not result["contracts"] and not result["actions"]


def test_read_only_quotes_reserve_cash_and_inventory_only_at_same_node(db):
    account(db, cash=201, inventory={"orbital": {"items": {"lox": 2}}, "other": {"lox": 20}})
    book(db, order("buy", 100), order("sell", 120),
         order("buy", 100, node="elsewhere"), order("sell", 115, node="elsewhere"))
    before = db.conn.total_changes
    result = plan_market_maker(db.conn, {}, quantity_t=2, ttl_ticks=20)
    assert result["actions"] == [A.post_market_order("orbital", "lox", side, price, 2, ttl_ticks=20)
                                 for side, price in (("buy", 100), ("sell", 120))]
    assert not A.validate_batch(result["actions"])
    assert result["estimated_usd"] == 201
    assert db.conn.total_changes == before
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


def test_caps_account_for_existing_orders_without_reusing_cancellation_slots(db):
    own = [order("buy", 1, node=f"site-{i}", company="co-us", id=f"o-{i}") for i in range(31)]
    account(db, orders=own, inventory={"orbital": {"lox": 500}})
    book(db, own[0], order("buy", 100, qty=500), order("buy", 100, qty=400),
         order("sell", 200, qty=500), order("sell", 200, qty=400))
    result = plan_market_maker(db, {}, quantity_t=1200)
    assert result["available_slots"] == 1 and result["resting_orders"] == 31
    assert len(result["actions"]) == 1 and result["actions"][0]["quantity"] == 500
    own.append(order("buy", 1, node="new", company="co-us", id="o-new"))
    account(db, orders=own)
    assert not plan_market_maker(db, {})["actions"]
    assert plan_market_maker(db, {}, cancel_order_ids=["o-1", "o-1"])["actions"] == [A.cancel_market_order("o-1")]
    with pytest.raises(ValueError, match="company orders"):
        plan_market_maker(db, {}, cancel_order_ids=["someone-else"])


def test_supply_metadata_delivery_and_proposal_cap(db):
    account(db, cash=1000, contracts=[{"id": f"p-{i}", "status": "proposed"} for i in range(15)])
    book(db, order("buy", 100, remaining_qty=2), order("buy", 120, node="next"))
    db.save_market_snapshot(12, "p2p_listings", {"listings": [
        supply(description="LOX assortment"), supply("lst-2", "next", commodity="lox"),
        {**supply("mine", commodity="lox"), "company_id": "co-us"},
        supply("expired", commodity="lox", expires_tick=11),
    ]})
    report = plan_market_maker(db, {}, quantity_t=10)
    assert len(report["unassigned_listings"]) == 1 and len(report["contracts"]) == 1
    report = plan_market_maker(db, {}, quantity_t=10, listing_commodities={"lst-1": "lox"}, ttl_ticks=100)
    assert len(report["contracts"]) == 2
    assert report["contracts"][1]["net_profit_usd"] == pytest.approx(79)
    assert report["estimated_usd"] == 180
    assert report["actions"] == [A.propose_p2p_contract("co-supplier", {
        "kind": "commodity_delivery", "node_id": "next", "commodity": "lox", "quantity": 3}, 180, 100)]
    assert not A.validate_batch(report["actions"])
    db.save_market_snapshot(12, "p2p_contracts", {"contracts": [
        {"id": str(i), "status": "pending"} for i in range(16)]})
    assert not plan_market_maker(db, {})["actions"]


def test_no_live_submit_or_write_on_default_cli(tmp_path, db, capsys):
    account(db)
    book(db, order("buy", 100), order("sell", 120))
    cat = tmp_path / "catalog.json"
    cat.write_text("{}")
    assert main(["--db", str(db.path), "--catalog", str(cat), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["actions"]) == 1
    assert not db.conn.execute("SELECT 1 FROM outbox").fetchone()
    missing = tmp_path / "missing"
    with pytest.raises(SystemExit):
        main(["--db", str(missing)])
    assert not missing.exists()


def test_optional_tables_and_stale_snapshots(db):
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE market_snapshots(tick INTEGER, kind TEXT, data TEXT)")
        conn.execute("INSERT INTO market_snapshots VALUES(12,'orderbook',?)", (json.dumps({
            "orders": [order("buy", 100), order("sell", 150)]}),))
        conn.execute("PRAGMA query_only=ON")
        report = plan_market_maker(conn, {})
        assert len(report["spreads"]) == 1 and not report["actions"]
    finally:
        conn.close()
    account(db, tick=20)
    book(db, order("buy", 100), order("sell", 120))
    assert not plan_market_maker(db, {})["actions"]
    book(db, order("buy", 100), order("sell", 120), tick=20)
    db.save_market_snapshot(19, "p2p_listings", {"listings": [supply(commodity="lox")]})
    assert [a["kind"] for a in plan_market_maker(db, {})["actions"]] == ["post_market_order"]


@pytest.mark.parametrize("options", [
    {"quantity_t": 0}, {"quantity_t": float("nan")}, {"quantity_t": float("inf")},
    {"min_profit_usd": -1}, {"ttl_ticks": False}, {"ttl_ticks": 12.5}, {"ttl_ticks": 1001},
])
def test_invalid_controls(options):
    with pytest.raises(ValueError):
        plan_market_maker(None, {}, **options)


@pytest.mark.parametrize("cancel", [False, True])
def test_dispatch_uses_gate_without_any_client_or_grant(db, cancel):
    account(db, orders=[order("buy", 1, node="elsewhere", id="owned", company="co-us")])
    book(db, order("buy", 100), order("sell", 120))
    opts = {"cancel_order_ids": ["owned"]} if cancel else {}
    key, status = dispatch_market_maker(Dispatcher(db, None, live=False), {}, **opts)
    assert status == "dry_run" and db.outbox_get(key)["status"] == "dry_run"
    dispatcher = Dispatcher(db, None, live=True)
    assert dispatch_market_maker(dispatcher, {}, **opts) == (key, "awaiting_approval")
    assert dispatch_market_maker(dispatcher, {}, **opts) == (key, "awaiting_approval")
    row = db.outbox_get(key)
    assert row["status"] == "awaiting_approval"
    response = json.loads(row["response"])
    requests = dispatcher.approval_gate.list_requests()
    assert len(requests) == 1 and requests[0]["id"] == response["request_id"]
    assert requests[0]["scopes"] == ["spend"]
    assert requests[0]["estimated_usd"] == pytest.approx(0 if cancel else 100.5)
    assert not dispatcher.approval_gate.list_grants()


def test_stale_balances_do_not_authorize_fresh_book_and_pulse_does_not_refresh_stock(db):
    account(db, tick=11, cash=500, inventory={"orbital": {"lox": 100}})
    book(db, order("buy", 100), order("sell", 120))
    assert not plan_market_maker(db, {})["actions"]
    db.ingest_packets(1, [{"seq": 1, "tick": 12, "kind": "telemetry_pulse",
                           "data": {"tick": 12, "cash": 200}}], "test")
    assert plan_market_maker(db, {})["actions"] == [A.post_market_order("orbital", "lox", "buy", 100, 1, ttl_ticks=240)]


def test_freight_demand_must_survive_minimum_transit_time(db):
    ports = [{"id": "a", "lat_deg": 0, "lon_deg": 0}, {"id": "b", "lat_deg": 0, "lon_deg": 1}]
    book(db, order("sell", 10, node="a"), order("buy", 1000, node="b", expires_tick=14),
         order("buy", 25, node="b", expires_tick=80))
    route, = scan_markets(db, {"earth_spaceports": ports})["rail_arbitrage"]
    assert route["revenue_usd"] == pytest.approx(25 * .995)


def test_market_batch_within_company_caps_at_many_dynamic_hubs(db):
    nodes = [f"site:moon:{i}:0" for i in range(80)]
    account(db, inventory={node: {"lox": 5} for node in nodes})
    orders = [order(side, price, node=node) for node in nodes for side, price in (("buy", 100), ("sell", 120))]
    book(db, *reversed(orders))
    result = plan_market_maker(db, {}, quantity_t=5)
    assert len(result["spreads"]) == 80 and len(result["actions"]) == 32
    assert not A.validate_batch(result["actions"])
    book(db, *orders)
    assert plan_market_maker(db, {}, quantity_t=5)["actions"] == result["actions"]


def test_queued_batch_reserves_slots_until_next_book(db):
    account(db)
    book(db, order("buy", 100), order("sell", 120))
    key, _ = dispatch_market_maker(Dispatcher(db, None, live=False), {})
    db.outbox_put(key, 12, "test", plan_market_maker(db, {})["actions"], "queued")
    dispatcher = Dispatcher(db, None, live=True)
    assert dispatch_market_maker(dispatcher, {}) == (key, "queued")
    assert dispatch_market_maker(dispatcher, {}, quantity_t=2) == (None, "awaiting_market_refresh")
    assert not dispatcher.approval_gate.list_requests()


def test_contract_escrow_uses_same_gate_and_only_once_per_pair(db):
    account(db, cash=150)
    book(db, order("buy", 100), order("sell", 120))
    db.save_market_snapshot(12, "p2p_listings", {"listings": [supply(commodity="lox")]})
    dispatcher = Dispatcher(db, None, live=True)
    key, status = dispatch_market_maker(dispatcher, {}, quantity_t=2)
    assert status == "awaiting_approval"
    batch = json.loads(db.outbox_get(key)["batch"])
    assert [a["kind"] for a in batch] == ["propose_p2p_contract"]
    assert dispatcher.approval_gate.list_requests()[0]["estimated_usd"] == 120


def test_fractional_contract_lot_is_never_rounded_above_declared_capacity(db):
    account(db)
    book(db, order("buy", 1_000, node="earth"), order("sell", 1_100, node="earth_a"))
    db.save_market_snapshot(12, "p2p_listings", {"listings": [
        {**supply(node="earth", commodity="lox"), "capacity": 0.000399, "unit_price": 100}
    ]})
    report = plan_market_maker(db, {}, quantity_t=.000399)
    assert report["contracts"][0]["quantity_t"] == .0003
    assert report["actions"][0]["terms"]["quantity"] == .0003
    assert report["actions"][0]["terms"]["node_id"] == "earth_a"


def test_pending_key_survives_human_review_but_changed_payload_needs_new_request(db):
    dispatcher = Dispatcher(db, None, live=True)
    account(db)
    book(db, order("buy", 100), order("sell", 120))
    key, status = dispatch_market_maker(dispatcher, {})
    assert status == "awaiting_approval"
    account(db, tick=13)
    book(db, order("buy", 100), order("sell", 120), tick=13)
    assert dispatch_market_maker(dispatcher, {}) == (key, "awaiting_approval")
    assert len(dispatcher.approval_gate.list_requests()) == 1
    book(db, order("buy", 101), order("sell", 120), tick=13)
    other, status = dispatch_market_maker(dispatcher, {})
    assert status == "awaiting_approval" and other != key
    assert len(dispatcher.approval_gate.list_requests()) == 2


def test_recent_trade_identifies_hub_but_never_creates_liquidity(db):
    account(db)
    db.save_market_snapshot(12, "orderbook", {"orders": [], "recent_trades": [
        dict(node_id="lunar_west", commodity="rp1", price=1400, quantity=4, tick=11),
        dict(node_id="lunar_west", commodity="rp1", price=1200, quantity=2, tick=3),
    ]})
    db.save_market_snapshot(12, "p2p_listings", {"listings": [supply(node="lunar_west", commodity="rp1")]})
    result = plan_market_maker(db, {})
    assert "lunar_west" in result["hubs"] and "rp1" in result["commodities"]
    ref, = result["depot_prices"]
    assert ref["basis"] == "last_trade" and ref["reference_usd_per_t"] == 1400
    assert not result["actions"] and not result["contracts"] and not result["spreads"]


def test_cancel_requires_current_ownership_and_unfilled_quantity(db):
    own = order("buy", 100, company="co-us", id="our-order")
    account(db, tick=11, orders=[own])
    for entries in ([], [{**own, "remaining_qty": 0}], [{**own, "company_id": "co-other"}]):
        book(db, *entries)
        with pytest.raises(ValueError, match="company orders"):
            plan_market_maker(db, {}, cancel_order_ids=["our-order"])
    book(db, own)
    assert plan_market_maker(db, {}, cancel_order_ids=["our-order"])["actions"] == [A.cancel_market_order("our-order")]

def test_earth_marks_never_create_phantom_supply_but_real_player_asks_work(db):
    ports = [{"id": "earth_a", "lat_deg": 0, "lon_deg": 0},
             {"id": "earth_b", "lat_deg": 0, "lon_deg": 1}]
    cat = {"earth_spaceports": ports, "spot_prices_earth": {"refined_rare": 100}}
    bid = order("buy", 10000, node="earth_b", commodity="refined_rare")
    book(db, bid)
    assert not scan_markets(db, cat)["rail_arbitrage"]
    book(db, bid, order("sell", 6000, node="earth_a", commodity="refined_rare"), tick=101)
    result = scan_markets(db, cat)
    assert result["rail_arbitrage"][0]["buy_source"] == "ask"
    assert result["rail_arbitrage"][0]["sell_source"] == "bid"


def test_dispatcher_blocks_whole_mixed_batch_before_approval_or_post(db):
    from groundseg import actions as actions
    from groundseg.daemon.control import Dispatcher
    dx = Dispatcher(db, None, live=True)
    batch = [actions.spot_trade("earth", "silicon", 1.3), actions.spot_trade("earth", "refined_rare", .7)]
    key, status = dx.submit("mixed", batch, 3115, "hold partial fill risk")
    assert status == "rejected" and not dx.approval_gate.list_requests()
    assert "refined_rare" in str(dict(db.outbox_get(key)))
    # No change to selling physically returned goods or player-to-player trading.
    _, status = dx.submit("export", [actions.spot_trade("earth", "refined_rare", -.7)], 3115, "sale")
    assert status == "awaiting_approval" and len(dx.approval_gate.list_requests()) == 1

def test_feedstock_matches_one_recipe_target_across_hubs(db, catalog):
    from decimal import Decimal
    from groundseg.strategy.market_maker import plan_feedstock_bids, FEEDSTOCK_HUBS

    account(db, cash=3_300_000, inventory={"leo_return": {"silicon": 2}})
    book(db)
    p = plan_feedstock_bids(db, catalog)
    assert not p["holds"] and len(p["actions"]) == 6 and not A.validate_batch(p["actions"])
    assert {a["node_id"] for a in p["actions"]} == set(FEEDSTOCK_HUBS)
    assert p["estimated_usd"] == 288234 and p["sourcing_gap_t"]["silicon"] == .4
    for com, target in [("refined_rare", 3), ("water_ice", 9.6)]:
        assert sum(Decimal(str(a["quantity"])) for a in p["actions"] if a["commodity"] == com) == Decimal(str(target))
    assert all(a["side"] == "buy" and a["kind"] == "post_market_order" for a in p["actions"])
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_feedstock_competing_bids_ask_limits_and_transport(db, catalog):
    from groundseg.strategy.market_maker import plan_feedstock_bids

    account(db, cash=3_300_000, inventory={"llo_depot": {"items": {"refined_rare": .25}},
                                          "leo_return": {"zero_g_biopharma": .45}},
            orders=[order("buy", 9000, company="co-us", node="leo_return", commodity="water_ice", qty=.8)])
    book(db, order("buy", 120000, node="leo_freeflyer", commodity="refined_rare"),
         order("sell", 91000, node="leo_return", commodity="refined_rare"),
         order("sell", 23000, node="llo_depot", commodity="water_ice"),
         order("buy", 14999.999, node="leo_freeflyer", commodity="water_ice"))
    p = plan_feedstock_bids(db, catalog)
    assert p["sourcing_gap_t"]["refined_rare"] == 2.5 and p["sourcing_gap_t"]["water_ice"] == 8.0
    quotes = {(a["node_id"], a["commodity"]): a["limit_price"] for a in p["actions"]}
    assert ("leo_return", "water_ice") not in quotes and ("leo_freeflyer", "refined_rare") not in quotes
    assert quotes["leo_return", "refined_rare"] == 91000
    assert quotes["leo_freeflyer", "water_ice"] <= 15000
    assert any("physical transport" in w for w in p["warnings"])
    assert any("ceiling" in w for w in p["warnings"])


def test_feedstock_cap_floor_and_redaction(db, catalog):
    from groundseg.strategy.market_maker import plan_feedstock_bids

    book(db)
    assert not plan_feedstock_bids(db, catalog)["actions"]
    account(db, cash=750123.01)
    p = plan_feedstock_bids(db, catalog, batches=12, hubs=["leo_return"])
    assert 0 < p["estimated_usd"] <= 123.01
    assert not plan_feedstock_bids(db, catalog, budget_usd=0)["actions"]
    assert not plan_feedstock_bids(db, catalog, cash_floor_usd=1e6)["actions"]
    db.save_state_snapshot(12, True, {"tick": 12, "company_id": "co-us", "cash": 3e6,
                                      "resting_orders": [], "redacted_inventory_nodes": ["llo_depot"]})
    assert not plan_feedstock_bids(db, catalog)["actions"]
    account(db, cash=3e6, orders=[order("buy", 8, company="co-us", id=f"ord-{i}") for i in range(32)])
    assert not plan_feedstock_bids(db, catalog)["actions"]
    book(db, tick=22)
    assert not plan_feedstock_bids(db, catalog)["actions"]


def test_feedstock_guarded_dispatch_reuses_single_approval_and_requires_current_epoch(db, catalog):
    import time
    from groundseg.strategy.market_maker import dispatch_feedstock_bids, plan_feedstock_bids

    db.set_meta("company_id", "co-us")
    db.record_epoch_reset(7, None, 0, 12, "boot")
    db.set_meta("last_ingest_wall", time.time())
    account(db, cash=3e6)
    book(db)
    dx = Dispatcher(db, None, live=True)
    key, status = dispatch_feedstock_bids(dx, catalog, hubs=["leo_return"])
    assert status == "awaiting_approval"
    assert dispatch_feedstock_bids(dx, catalog, hubs=["leo_return"]) == (key, status)
    assert len(dx.approval_gate.list_requests()) == 1
    req, = dx.approval_gate.list_requests()
    assert req["estimated_usd"] == 288234 and not dx.approval_gate.list_grants()
    assert dispatch_feedstock_bids(dx, catalog, batches=8)[1] == "changed_plan_review_pending"
    db.set_meta("last_ingest_wall", 1)
    assert dispatch_feedstock_bids(dx, catalog)[1] == "stale_telemetry"
    db.record_epoch_reset(8, 7, 9, 5, "rollback")
    assert not plan_feedstock_bids(db, catalog)["actions"]
    account(db, tick=5, cash=3e6)
    book(db, tick=5)
    assert plan_feedstock_bids(db, catalog)["tick"] == 5


@pytest.mark.parametrize("kw", [{"batches": False}, {"batches": 0}, {"ttl_ticks": 1001}, {"hubs": ["earth"]},
                                {"budget_usd": -1}, {"cash_floor_usd": float("nan")}])
def test_feedstock_input_validation(db, catalog, kw):
    from groundseg.strategy.market_maker import plan_feedstock_bids
    with pytest.raises(ValueError):
        plan_feedstock_bids(db, catalog, **kw)


def test_feedstock_read_only_cli_and_no_implicit_submission(db, tmp_path, capsys):
    account(db, cash=3e6)
    book(db)
    path = db.conn.execute("PRAGMA database_list").fetchone()[2]
    assert main(["--db", path, "--feedstock-bids", "--hub", "leo_return"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["actions"]) == 2 and data["estimated_usd"] == 288234
    assert not db.conn.execute("SELECT count(*) FROM outbox").fetchone()[0]
    with pytest.raises(SystemExit):
        main(["--submit-feedstock"])
