"""Rival intelligence is local, deterministic and unable to submit actions."""
import json
import sqlite3

import pytest

from groundseg import actions as A
from groundseg.approval import classify_action
from groundseg.strategy.intel import build_intel_report, format_intel_text, main


def test_rival_growth_uses_distinct_server_ticks_and_current_membership(db):
    db.set_meta("company_id", "ours")
    db.save_market_snapshot(9, "leaderboard", [
        {"company_id": "gone", "nev": 1200}, {"company_id": "ours", "nev": 50},
        {"company_id": "fast", "nev": 0},
    ])
    for stored_tick, slow_nev in [(11, 700), (12, 500)]:
        db.save_market_snapshot(stored_tick, "leaderboard", {
            "tick": 10, "leaderboard": [{"company_id": "slow", "net_economic_value": slow_nev}],
        })
    db.save_market_snapshot(21, "leaderboard", {
        "tick": 19,
        "leaderboard": [
            {"rank": 1, "score": {"company_id": "ours", "net_economic_value": 1200}},
            {"rank": 2, "score": {"company_id": "slow", "net_economic_value": 410}},
            {"rank": 3, "score": {"company_id": "fast", "name": "Fast", "net_economic_value": 200}},
            {"rank": 4, "score": {"company_id": "new", "net_economic_value": 10}},
            {"company_id": "malformed", "nev": True},
            {"company_id": "nan", "nev": "NaN"},
        ],
    })
    report = build_intel_report(db)
    assert [r["company_id"] for r in report["rivals"]] == ["fast", "slow", "new"]
    fast, slow, new = report["rivals"]
    assert (fast["rank"], fast["name"], fast["first_tick"], fast["last_tick"]) == (3, "Fast", 9, 19)
    assert fast["nev_delta"] == 200 and fast["nev_per_tick"] == 20
    assert slow["samples"] == 2 and slow["nev_per_tick"] == -10
    assert new["nev_per_tick"] is new["nev_delta"] is None
    assert report["source_ticks"]["leaderboard"] == 19
    assert all(r["nev_per_tick"] is None for r in build_intel_report(db, history_limit=1)["rivals"])
    assert [r["company_id"] for r in build_intel_report(db, current_tick=12)["rivals"]] == ["slow"]
    json.dumps(report, allow_nan=False)


def test_lowest_rival_tariffs_by_location_service_unit_and_fuel(db):
    db.save_state_snapshot(20, True, {"company": {"id": "ours"}})

    def utility(company_id, node_id="mars", **rates):
        return {"company_id": company_id, "node_id": node_id, "assembly_id": f"asset-{company_id}",
                "tariff": {"public_access": True, **rates}}

    db.save_market_snapshot(10, "rfps", {"public_utilities": [utility("outdated", relay_price_per_cmd=0)]})
    db.save_market_snapshot(20, "rfps", {"public_utilities": [
        utility("ours", relay_price_per_cmd=1),
        utility("private", public_access=False, relay_price_per_cmd=0),
        utility("alpha", relay_price_per_cmd=4, pad_fee_per_landing=18, shipyard_fee_per_t=40,
                depot_price_per_t={"lox": 1000, "lh2": 3100}),
        utility("beta", relay_price_per_cmd=2, pad_fee_per_landing=20,
                depot_price_per_t={"lox": 1300, "lh2": 2400}),
        utility("invalid", relay_price_per_cmd=-1, pad_fee_per_landing="NaN", shipyard_fee_per_t=True),
        utility("gamma", "jupiter_io", relay_price_per_cmd=0),
        {"spaceport_id": "earth_kourou", "company_id": "port", "public_access": True,
         "launch_fee_usd": 1200, "dish_peering_fee_usd": 0},
        {"spaceport_id": "earth_kourou", "company_id": "closed", "public_access": False, "launch_fee_usd": 0},
    ]})
    db.save_market_snapshot(20, "p2p_listings", {"listings": [
        {"id": "l1", "company_id": "other", "service_kind": "depot_fuel", "node_id": "mars",
         "unit_price": 90, "capacity": 2},
        {"id": "l2", "company_id": "other", "service_kind": "launch_rideshare", "node_id": "earth_kourou",
         "unit_price": 3, "capacity": 4},
        {"company_id": "ours", "service_kind": "depot_fuel", "node_id": "mars", "unit_price": 1},
        {"company_id": "empty", "service_kind": "depot_fuel", "node_id": "mars", "unit_price": 2, "capacity": 0},
    ]})
    report = build_intel_report(db)
    assert report["company_id"] == "ours"
    rates = {(u["kind"], u["unit"], u["node_id"], u["commodity"]): (u["company_id"], u["price_usd"])
             for u in report["cheapest_utilities"]}
    assert rates == {
        ("relay", "command", "mars", None): ("beta", 2),
        ("relay", "command", "jupiter_io", None): ("gamma", 0),
        ("pad", "landing", "mars", None): ("alpha", 18),
        ("pad", "launch", "earth_kourou", None): ("port", 1200),
        ("dish", "peering", "earth_kourou", None): ("port", 0),
        ("shipyard", "tonne", "mars", None): ("alpha", 40),
        ("depot", "tonne", "mars", "lox"): ("alpha", 1000),
        ("depot", "tonne", "mars", "lh2"): ("beta", 2400),
        ("depot", "listing unit", "mars", None): ("other", 90),
    }
    assert len(report["service_listings"]) == 2
    assert [u["node_id"] for u in report["cheapest_utilities"] if u["kind"] == "relay" and u["global_low"]] == [
        "jupiter_io"
    ]


def test_claims_honor_assignment_status_deadline_and_original_index(db):
    db.set_meta("company_id", "mine")
    spec = A.consortium_leg("Survey Mars", "body_survey", 2500, node_id="mars")
    db.save_market_snapshot(8, "rfps", {"consortiums": [
        {"id": "open", "status": "forming", "deadline_tick": 13, "legs": [
            {"spec": spec, "claimed_by": "other"}, {"spec": {**spec, "assigned_company_id": "other"}},
            {"spec": spec, "status": "open"}, {**spec, "assigned_company_id": "mine", "status": "assigned"},
            {"spec": spec, "status": "complete"}, {"spec": spec, "claimed_tick": 0},
            {}, {"spec": spec, "status": "assigned"}, {"spec": spec, "claimed_company_id": "mine"},
        ]},
        {"id": "closed", "status": "settled", "legs": [spec]},
        {"id": "expired", "expires_tick": 12, "legs": [spec]},
        {"id": "broken", "expires_tick": "?", "legs": [spec]},
    ]})
    db.ingest_packets(1, [{"seq": 1, "tick": 12, "kind": "telemetry_pulse", "data": {"tick": 12}}], "ws")
    report = build_intel_report(db)
    assert report["tick"] == 12
    assert [c["action"] for c in report["claimable_legs"]] == [A.claim_consortium_leg("open", i) for i in (2, 3)]
    for c in report["claimable_legs"]:
        assert c["draft_only"] and c["approval_scopes"] == ["spend"]
        assert c["node_id"] == "mars" and not A.validate_batch([c["action"]])
    assert not build_intel_report(db, current_tick=13)["claimable_legs"]


def test_deep_space_proposals_use_open_rfps_and_preserve_contract_requirements(db):
    rfp = {"id": "cargo", "title": "Ice supply", "target_node": "belt_ceres", "kind": "commodity_delivery",
           "commodity": "water_ice", "quantity": 17, "bid_deadline_tick": 130, "deadline_tick": 400}
    relay = {"id": "relay", "title": "Relay SLA", "target_node": "low_mars_orbit", "kind": "comms_coverage",
             "min_bandwidth": 115, "sustain_ticks": 220, "bid_deadline_tick": 140, "deadline_tick": 900}
    db.save_market_snapshot(100, "rfps", {
        "rfps": [rfp, relay, {**relay, "id": "alone", "target_node": "jupiter_orbit"},
                 {**rfp, "id": "expired", "bid_deadline_tick": 100},
                 {**rfp, "id": "awarded", "awarded_bidders": {"somebody": 100}},
                 {**rfp, "id": "closed", "status": "settled"},
                 {**rfp, "id": "mine", "my_bid": 1200},
                 {**rfp, "id": "future", "release_tick": 101},
                 {**rfp, "id": "other", "target_node": "leo_return"},
                 {**rfp, "id": "already_targeted"}],
        "consortiums": [{"id": "existing", "target_rfp_id": "already_targeted", "status": "open"}],
    })
    db.save_market_snapshot(100, "p2p_listings", {"listings": [
        {"id": "l1", "company_id": "partner", "service_kind": "survey_intel", "node_id": "low_mars_orbit",
         "unit_price": 500, "capacity": 3},
        {"company_id": "self", "service_kind": "survey_intel", "node_id": "jupiter_orbit", "unit_price": 10},
    ]})
    report = build_intel_report(db, company_id="self")
    proposals = {p["rfp_id"]: p for p in report["proposals"]}
    assert set(proposals) == {"cargo", "relay", "alone"}
    assert proposals["alone"]["action"] is None
    assert proposals["relay"]["partner_candidates"] == ["partner"]
    for rid in ("cargo", "relay"):
        action = proposals[rid]["action"]
        assert action["kind"] == "propose_consortium" and action["target_rfp_id"] == rid
        assert not A.validate_action(action)
        assert classify_action(action)[0] == {"spend"}
        assert action["sponsor_bounty"] == 0
        assert sum(leg["share_bps"] for leg in action["legs"]) == 10_000
        assert [leg["assigned_company_id"] for leg in action["legs"]] == ["self", None]
    assert sum(leg["quantity"] for leg in proposals["cargo"]["action"]["legs"]) == rfp["quantity"]
    assert proposals["cargo"]["action"]["duration_ticks"] == 300
    sla = proposals["relay"]["action"]["legs"][0]
    assert (sla["kind"], sla["min_bandwidth"], sla["sustain_ticks"]) == ("relay_coverage", 115, 220)
    assert not build_intel_report(db, company_id="self", current_tick=150)["proposals"]
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


def test_power_sla_checks_remaining_service_time_after_auction(db):
    target = {"target_node": "shackleton_crater", "kind": "sustained_power", "min_kw": 65,
              "sustain_ticks": 180, "bid_deadline_tick": 340, "deadline_tick": 520}
    db.save_market_snapshot(200, "rfps", {"rfps": [
        {**target, "id": "ok"}, {**target, "id": "late", "deadline_tick": 519},
    ]})
    db.save_market_snapshot(200, "p2p_listings", {"listings": [
        {"company_id": "rival", "service_kind": "survey_intel", "node_id": "shackleton_crater",
         "unit_price": 10, "capacity": 2},
    ]})
    report = build_intel_report(db, company_id="mine")
    proposals = {p["rfp_id"]: p for p in report["proposals"]}
    ok, late = proposals["ok"], proposals["late"]
    assert ok["action"]["legs"][0]["min_kw"] == 65
    assert ok["action"]["legs"][0]["sustain_ticks"] == 180
    assert late["action"] is None and "does not fit" in late["recommendation"]
    assert late["requirements"] == {"min_kw": 65, "sustain_ticks": 180}


def test_hello_tick_and_raw_market_fallbacks_when_tables_are_empty(db):
    db.set_meta("last_hello", {"company_id": "mine", "current_tick": 500})
    db.save_market_snapshot(460, "rfps", {
        "consortiums": [{"id": "too-late", "deadline_tick": 480, "legs": [{"status": "open"}]}],
    })
    db.save_market_snapshot(460, "comms", {"comms": [
        {"id": "ours", "sender_id": "mine", "tick": 457, "body": "Offer"},
        {"id": "incoming", "sender_id": "them", "tick": 459, "body": "Hello"},
    ]})
    db.save_market_snapshot(460, "p2p_contracts", {"p2p_contracts": {
        "deal": {"status": "proposed", "counterparty_id": "mine", "proposer_id": "them"},
    }})
    report = build_intel_report(db)
    assert report["company_id"] == "mine" and report["tick"] == 500
    assert not report["claimable_legs"]
    assert [a["id"] for a in report["alerts"]] == ["incoming"]
    assert report["contracts"][0]["contract_id"] == "deal"
    assert report["contracts"][0]["direction"] == "incoming"


def test_untrusted_display_names_and_message_excerpts_are_redacted(db):
    token_shape = "sr-" + "synthetic" * 4
    db.save_market_snapshot(10, "leaderboard", [{"company_id": "remote", "name": token_shape, "nev": 100}])
    db.save_comms([{"id": "c", "tick": 10, "sender_id": "remote", "body": f"Hello {token_shape}!"}])
    db.save_market_snapshot(10, "rfps", {"public_utilities": [
        {"node_id": "moon", "company_id": "remote", "company_name": token_shape, "relay_price_per_cmd": 5},
    ]})
    report = build_intel_report(db, company_id="mine")
    assert token_shape not in json.dumps(report)
    assert token_shape not in format_intel_text(report)
    assert report["rivals"][0]["name"] == "[redacted]"
    assert report["alerts"][0]["summary"] == "Hello [redacted]!"


def test_incoming_only_messages_contract_priorities_and_bounded_alerts(db):
    db.set_meta("company_id", "self")
    db.save_comms([
        {"id": "a", "sender_id": "self", "tick": 15, "body": "Our advertisement"},
        {"id": "b", "sender_id": "alpha", "tick": 12, "topic": "Depot", "body": "Check\nrelay fee"},
        {"id": "c", "sender_id": "beta", "tick": 8, "topic": "Fuel offer"},
    ])
    db.ingest_packets(1, [
        {"seq": 1, "tick": 12, "kind": "dm_received", "data": {
            "sender_id": "rival", "recipient_id": "self", "topic": "Consortium", "body": "A" * 300}},
        {"seq": 2, "tick": 14, "kind": "dm_received", "data": {
            "sender_id": "rival", "recipient_id": "third", "body": "Other recipient"}},
        {"seq": 3, "tick": 16, "kind": "dm_received", "data": {
            "sender_id": "self", "recipient_id": "self", "body": "Ignore self"}},
    ], "ws")
    db.save_p2p_contracts([
        {"id": "in", "proposer_id": "rival", "counterparty_id": "self", "status": "proposed", "payment": 1200,
         "terms": {"kind": "commodity_delivery", "node_id": "mars"}, "deadline_tick": 20},
        {"id": "out", "proposer_id": "self", "counterparty_id": "alpha", "status": "proposed"},
    ], tick=14)
    report = build_intel_report(db, alert_limit=2)
    assert [a["source"] for a in report["alerts"]] == ["dm", "comms"]
    dm, comm = report["alerts"]
    assert dm["category"] == "consortium" and len(dm["summary"]) == 180
    assert comm["category"] == "utility" and comm["summary"] == "Check relay fee"
    assert all(a["draft_only"] and "Draft only" in a["recommendation"] for a in report["alerts"])
    incoming, outgoing = report["contracts"]
    assert incoming["direction"] == "incoming" and incoming["payment_usd"] == 1200
    assert "escrow" in incoming["recommendation"] and outgoing["direction"] == "outgoing"
    assert not build_intel_report(db, alert_limit=0)["alerts"]
    assert "Other recipient" not in format_intel_text(report)
    assert "Deadline reached" in build_intel_report(db, current_tick=20)["contracts"][0]["recommendation"]


def test_raw_connection_partial_schema_invalid_cache_and_no_mutations():
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE market_snapshots (tick INTEGER, kind TEXT, data TEXT)")
        db.executemany("INSERT INTO market_snapshots VALUES (?,?,?)", [
            (7, "leaderboard", "bad"), (7, "rfps", "null"), (7, "p2p_listings", "{}"),
            (7, "comms", json.dumps({"messages": [{"id": "pub", "tick": 7, "sender_id": "a", "body": "Offer"}]})),
            (7, "p2p_contracts", json.dumps({"contracts": [{"id": "test", "status": "active"}]})),
        ])
        db.execute("PRAGMA query_only=ON")
        before = db.total_changes
        report = build_intel_report(db)
        assert db.total_changes == before
        assert report["dry_run"] and not report["rivals"] and not report["claimable_legs"]
        assert report["alerts"][0]["id"] == "pub"
        assert report["contracts"][0]["contract_id"] == "test"
        assert any("malformed" in w for w in report["warnings"])
        assert any("dms" in w for w in report["warnings"])
        assert any("unknown" in w for w in report["warnings"])
    finally:
        db.close()


def test_cli_read_only_json_text_missing_file_and_no_live_mode(db, capsys, tmp_path):
    db.save_market_snapshot(5, "leaderboard", [{"company_id": "rival", "nev": 22}])
    args = ["--db", str(db.path), "--company-id", "mine"]
    assert main([*args, "--dry-run", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["rivals"][0]["nev"] == 22 and output["dry_run"]
    assert main(args) == 0
    assert "Dry run only" in capsys.readouterr().out
    missing = tmp_path / "never-created.sqlite"
    with pytest.raises(SystemExit):
        main(["--db", str(missing)])
    assert not missing.exists()
    with pytest.raises(SystemExit):
        main([*args, "--live"])
    assert db.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_cli_missing_default_database_has_empty_report_and_creates_nothing(tmp_path, capsys, monkeypatch):
    path = tmp_path / "unconfigured" / "groundseg.sqlite3"
    monkeypatch.setenv("SPACERACE_DB", str(path))
    assert main(["--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["tick"] is None and output["dry_run"] and output["warnings"]
    assert all(not output[key] for key in ("rivals", "claimable_legs", "cheapest_utilities", "proposals", "alerts"))
    assert not path.parent.exists()
