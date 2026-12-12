"""Comprehensive tests for client Keep-Alive pooling, DB extensions, ingestor polling,
all 48 action builders & nested validators, 3-tier comms model, and transfer planner upgrades.
"""
from __future__ import annotations

import asyncio
import gzip
import http.server
import json
import math
import socketserver
import threading
import time

import numpy as np
import pytest

from groundseg import actions as A
from groundseg.astro import comms as C
from groundseg.astro.constants import AU_KM, EARTH_ROT_DEG_PER_TICK, G0, LIGHT_SPEED_KMS, SEC_PER_TICK
from groundseg.astro.transfer import (
    TransferPlanner,
    check_vehicle_feasibility,
    sep_thrust_kn,
    tsiolkovsky_prop_t,
)
from groundseg.client import AmbiguousTransportError, ApiError, SpaceRaceClient
from groundseg.config import Config
from groundseg.ingest import StreamIngestor
from groundseg.twin.vehicle import VehicleModel


# ============================================================================
# 1. HTTP/1.1 Keep-Alive connection pool & client transport tests
# ============================================================================
class _CountingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler_cls):
        super().__init__(addr, handler_cls)
        self.connections_accepted = 0
        self.requests_handled = 0
        self.lock = threading.Lock()
        self.fail_next_get_close = False
        self.retry_429_remaining = 0
        self.drop_next_post = False
        self.post_count = 0

    def get_request(self):
        sock, addr = super().get_request()
        with self.lock:
            self.connections_accepted += 1
        return sock, addr


class _KeepAliveHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict, *, use_gzip: bool = False, extra_headers: dict | None = None):
        raw = json.dumps(payload).encode()
        if use_gzip:
            raw = gzip.compress(raw)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        srv: _CountingServer = self.server  # type: ignore[assignment]
        with srv.lock:
            srv.requests_handled += 1
            if srv.fail_next_get_close:
                srv.fail_next_get_close = False
                self.close_connection = True
                # Abruptly drop socket without sending response to simulate stale keep-alive
                self.connection.close()
                return
            if srv.retry_429_remaining > 0:
                srv.retry_429_remaining -= 1
                self._send_json(429, {"error": "rate_limited"}, extra_headers={"Retry-After": "0.01"})
                return
        use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        self._send_json(200, {"ok": True, "path": self.path, "req": srv.requests_handled}, use_gzip=use_gz)

    def do_POST(self):
        srv: _CountingServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length > 0 else b"{}"
        with srv.lock:
            srv.requests_handled += 1
            srv.post_count += 1
            if srv.drop_next_post:
                srv.drop_next_post = False
                self.close_connection = True
                self.connection.close()
                return
        self._send_json(200, {"ok": True, "received": json.loads(body.decode())})


@pytest.fixture
def http_server():
    srv = _CountingServer(("127.0.0.1", 0), _KeepAliveHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _make_client(port: int, tmp_path) -> SpaceRaceClient:
    cfg = Config(token="sr-testtoken", base_url=f"http://127.0.0.1:{port}",
                 db_path=tmp_path / "c.db", docs_dir=tmp_path)
    return SpaceRaceClient(cfg, timeout_s=5.0)


def test_client_reuses_keep_alive_connection_and_decodes_gzip(http_server, tmp_path):
    port = http_server.server_address[1]
    with _make_client(port, tmp_path) as client:
        for i in range(5):
            r = client.health()
            assert r["ok"] is True and r["path"] == "/v1/health"
        assert http_server.requests_handled == 5
        assert http_server.connections_accepted == 1


def test_client_reconnects_automatically_on_stale_pooled_connection(http_server, tmp_path):
    port = http_server.server_address[1]
    with _make_client(port, tmp_path) as client:
        assert client.health()["ok"] is True
        assert http_server.connections_accepted == 1
        # Simulate server dropping the idle keep-alive socket on next reuse
        http_server.fail_next_get_close = True
        assert client.health()["ok"] is True
        assert http_server.connections_accepted == 2


def test_client_thread_safe_pool_and_retries(http_server, tmp_path, monkeypatch):
    monkeypatch.setattr("groundseg.client.BACKOFF_S", (0.01, 0.02))
    port = http_server.server_address[1]
    with _make_client(port, tmp_path) as client:
        # 429 retry-safe GET succeeds
        http_server.retry_429_remaining = 1
        assert client.whoami()["ok"] is True

        # Concurrent GETs across threads
        results = []
        errors = []

        def worker():
            try:
                for _ in range(4):
                    results.append(client.health()["ok"])
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert len(results) == 16 and all(results)


def test_client_non_retryable_post_raises_ambiguous_and_metered_guards(http_server, tmp_path, db):
    from groundseg.approval import ApprovalGate
    grant = ApprovalGate(db).issue_grant(approver="navasini", scopes=("spend",), max_usd=100_000.0, reason="test")
    port = http_server.server_address[1]
    with _make_client(port, tmp_path) as client:
        # Metered guards preserved
        with pytest.raises(PermissionError):
            client.telemetry_snapshot()
        with pytest.raises(PermissionError):
            client.test_stand_flight({})
        with pytest.raises(PermissionError):
            client.test_stand_autonomy({})

        # Non-retryable POST without idempotency_key raises AmbiguousTransportError without retrying
        http_server.drop_next_post = True
        with pytest.raises(AmbiguousTransportError):
            client.post_actions([A.spot_trade("earth", "lox", 1.0)], idempotency_key=None, approval=grant)
        assert http_server.post_count == 1

        # Idempotent POST retries safely on dropped connection
        http_server.drop_next_post = True
        resp = client.post_actions([A.spot_trade("earth", "lox", 1.0)], idempotency_key="k-1", approval=grant)
        assert resp["ok"] is True
        assert http_server.post_count == 3


def test_client_proxy_detection(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert SpaceRaceClient._use_proxy("https", "space-race.durableintel.com") is True


# ============================================================================
# 2. DB extensions & Ingestor market-loop tests
# ============================================================================
def test_db_new_tables_and_helpers(db):
    # comms
    n = db.save_comms({
        "messages": [
            {"id": "c-1", "tick": 10, "sender_id": "co-a", "topic": "lox", "body": "selling lox"},
            {"tick": 11, "sender_id": "co-b", "topic": "fuel", "body": "no explicit id"},
        ]
    })
    assert n == 2
    # idempotent re-save
    assert db.save_comms([{"id": "c-1", "tick": 10, "sender_id": "co-a", "topic": "lox", "body": "selling lox"}]) == 1
    assert db.conn.execute("SELECT COUNT(*) FROM comms").fetchone()[0] == 2

    # p2p_contracts
    assert db.save_p2p_contracts(
        {"contracts": [{"id": "ctr-1", "status": "proposed", "payment": 5000.0}]}, tick=10
    ) == 1
    assert db.save_p2p_contracts([{"id": "ctr-1", "status": "active", "payment": 5000.0}], tick=12) == 1
    row = db.conn.execute("SELECT status, updated_tick FROM p2p_contracts WHERE id='ctr-1'").fetchone()
    assert row["status"] == "active" and row["updated_tick"] == 12

    # hitl_runs
    run_id = db.record_hitl_run(
        "albion-ascent", "deadbeef", "flight", "ascent", 2000.0, "success",
        diagnostic="Orbit achieved", data={"peak_q_pa": 31000.0},
    )
    assert run_id >= 1
    hr = db.conn.execute("SELECT * FROM hitl_runs WHERE id=?", (run_id,)).fetchone()
    assert hr["program_name"] == "albion-ascent" and hr["fee_usd"] == 2000.0 and hr["outcome"] == "success"

    # market_snapshots helpers
    db.save_market_snapshot(10, "macro", {"tick": 10, "beamed_energy": 480.0})
    db.save_market_snapshot(12, "macro", {"tick": 12, "beamed_energy": 475.0})
    db.save_market_snapshot(15, "macro", {"tick": 15, "beamed_energy": 470.0})
    assert db.latest_market_snapshot("macro")["tick"] == 15
    assert db.latest_market_snapshot("missing") is None
    hist = db.market_history("macro", limit=2)
    assert [h["tick"] for h in hist] == [15, 12]

    # pending_queued_commands
    db.ingest_packets(1, [
        {"seq": 1, "tick": 10, "kind": "command_queued",
         "data": {"command_id": "cmd-1", "target_node": "shackleton_rim",
                  "queued_tick": 10, "queued_for_pass_tick": 12, "execute_tick": 13}},
        {"seq": 2, "tick": 10, "kind": "command_queued",
         "data": {"command_id": "cmd-2", "target_node": "mars",
                  "queued_tick": 10, "queued_for_pass_tick": 20, "execute_tick": 22}},
        {"seq": 3, "tick": 14, "kind": "telemetry_pulse", "data": {"tick": 14, "cash": 100.0}},
    ], "ws")
    pending = db.pending_queued_commands()
    assert [c["command_id"] for c in pending] == ["cmd-2"]
    assert len(db.pending_queued_commands(current_tick=10)) == 2

    # recent_events
    db.ingest_packets(1, [
        {"seq": 4, "tick": 14, "kind": "event", "data": {"tick": 14, "severity": "info", "category": "a", "message": "m1"}},
        {"seq": 5, "tick": 15, "kind": "event", "data": {"tick": 15, "severity": "warn", "category": "b", "message": "m2"}},
    ], "ws")
    assert len(db.recent_events()) == 2
    evs = db.recent_events(stream_epoch=1, since_seq=4)
    assert len(evs) == 1 and evs[0]["seq"] == 5 and evs[0]["category"] == "b"


def test_ingestor_market_loop_polls_comms_contracts_and_isolates_errors(db, cfg):
    class FakeMarketClient:
        def market_macro(self): return {"beamed_energy": 480.0}
        def orderbook(self): raise RuntimeError("transient orderbook 503")
        def rfps(self): return {"rfps": []}
        def p2p_listings(self): return {"listings": []}
        def leaderboard(self): return {"leaderboard": []}
        def comms(self): return {"messages": [{"id": "m-1", "tick": 42, "sender_id": "co-x", "topic": "hi", "body": "hello"}]}
        def p2p_contracts(self): return {"contracts": [{"id": "p2p-1", "status": "proposed"}]}

    ing = StreamIngestor(cfg, db, FakeMarketClient(), auto_resync=False, record_markets_every_s=0.01)
    ing.server_tick = 42

    async def run_once():
        task = asyncio.create_task(ing._market_loop())
        for _ in range(100):
            if db.latest_market_snapshot("p2p_contracts") is not None:
                break
            await asyncio.sleep(0.01)
        ing.stop()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(run_once())
    # orderbook failed, yet all other endpoints succeeded and persisted
    assert db.latest_market_snapshot("orderbook") is None
    assert db.latest_market_snapshot("macro") == {"beamed_energy": 480.0}
    assert db.latest_market_snapshot("comms")["messages"][0]["id"] == "m-1"
    assert db.latest_market_snapshot("p2p_contracts")["contracts"][0]["id"] == "p2p-1"
    assert db.conn.execute("SELECT body FROM comms WHERE id='m-1'").fetchone()[0] == "hello"
    assert db.conn.execute("SELECT status FROM p2p_contracts WHERE id='p2p-1'").fetchone()[0] == "proposed"


# ============================================================================
# 3. All 48 action builders & nested schema validation tests
# ============================================================================
def test_all_48_action_builders_produce_valid_actions():
    stage = A.stage_spec("S1", "methalox", 410.0, 9, 1100.0, 22.0, reusable=True)
    fairing = A.fairing_spec(5.0, 12.0, mass_t=1.5, max_q_pa=52000.0)
    hs = A.heatshield_spec(4.5, 1.2, 0.25, has_chutes=True)
    tariff = A.utility_tariff(True, depot_price_per_t={"lox": 1400.0}, power_price_per_kwh=0.8)
    legs = [
        A.consortium_leg("Leg 1", "commodity_delivery", 6000, node_id="earth", commodity="refined_rare", quantity=5.0),
        A.consortium_leg("Leg 2", "sustained_power", 4000, node_id="shackleton_rim", min_kw=50.0, sustain_ticks=20),
    ]
    all_actions = [
        # 4.1 (3)
        A.register_blueprint("Lunar Miner", "frame_static", ["solar_array", "extractor", "battery_bank"]),
        A.design_parametric_vehicle("Heavy-1", frame="frame_launcher", stages=[stage], fairing=fairing,
                                    heatshield=hs, modules=["avionics"] if False else ["cargo_bay"],
                                    solar_area_m2=10.0, radiator_area_m2=8.0, cargo_capacity_t=25.0, vacuum_only=False),
        A.delete_blueprint("bp-1"),
        # 4.2 (6)
        A.upload_flight_software("asc", "ascent", "def step(telem, mem):\n    return {}\n"),
        A.bind_flight_software("asm-1", "ascent", "gnc-1"),
        A.delete_flight_software("gnc-1"),
        A.upload_site_autonomy("site1", "def step_site(telem, mem):\n    return {}\n"),
        A.bind_site_autonomy("asm-1", "edge-1"),
        A.delete_site_autonomy("edge-1"),
        # 4.3 (4)
        A.build_earth_pad("earth_kourou", with_ground_dish=True),
        A.set_earth_pad_tariff("earth_kourou", True, launch_fee_usd=15000.0, dish_peering_fee_usd=250.0),
        A.earth_surface_transfer("earth_kourou", "earth_jiuquan", cargo={"lox": 10.0}, assembly_id="asm-1"),
        A.cancel_queued_command("cmd-1"),
        # 4.4 (10)
        A.build_assembly("bp-1", "earth_kourou", label="Lifter-1", packed=False, insured=True),
        A.deploy_kit("kit-1", label="Rig-1"),
        A.repack_assembly("asm-1"),
        A.scrap_assembly("asm-1"),
        A.repair_assembly("asm-1"),
        A.refuel_assembly("asm-1", lox_tonnes=100.0, lch4_tonnes=28.0),
        A.transfer_propellant("asm-1", "asm-2", to_company_id="co-peer", lox_tonnes=20.0),
        A.dock_assemblies("asm-1", "asm-2"),
        A.undock_assembly("asm-1"),
        A.commission_shipyard_build("asm-yard", "bp-tug", 18000.0, label="Tug-1"),
        # 4.5 (4)
        A.launch_transit("asm-1", destination_node="leo_return", launch_azimuth_deg=51.6),
        A.fire_mass_driver("asm-md", "llo_depot", {"regolith": 15.0}),
        A.scan_surface_swathe("asm-sat", "moon", -89.2, 120.0, radius_deg=10.0),
        A.set_policy("asm-rig", duty_cycle=1.0, extract_target="water_ice", priority=2, enabled=True),
        # 4.6 (6)
        A.spot_trade("earth", "lox", 50.0),
        A.post_market_order("llo_depot", "lox", "sell", 1400.0, 20.0, ttl_ticks=120),
        A.cancel_market_order("ord-1"),
        A.draw_credit(250_000.0),
        A.repay_credit(100_000.0),
        A.submit_rfp_bid("rfp-1", 450_000.0),
        # 4.7 (15)
        A.set_utility_tariff("asm-depot", tariff),
        A.buy_depot_fuel("asm-ship", "asm-depot", {"lox": 15.0, "lh2": 2.5}, 1500.0),
        A.subscribe_power_grid("shackleton_rim", "asm-beamer", 80.0, 0.9),
        A.set_peering_policy(500.0, 5000.0),
        A.publish_service_listing("haulage", "leo_return", 5000.0, 20.0, "LEO to LLO", destination_node="llo_depot"),
        A.cancel_listing("lst-1"),
        A.propose_p2p_contract("co-peer", {"kind": "commodity_delivery", "node_id": "llo_depot",
                                          "commodity": "lox", "quantity": 10.0}, 15000.0, 100),
        A.accept_p2p_contract("ctr-1"),
        A.cancel_p2p_proposal("ctr-1"),
        A.propose_consortium("Lunar Rare Earths", legs, sponsor_bounty=50000.0, duration_ticks=800),
        A.claim_consortium_leg("cons-1", 1),
        A.set_trusted_peers(trusted_companies=["co-peer"], allow_all_transfers=False),
        A.transfer_cargo("llo_depot", "co-peer", {"lox": 5.0}, kits=["kit-1"]),
        A.transfer_power("asm-1", "asm-2", 50.0, to_company_id="co-peer"),
        A.send_comms("market", "Selling LOX at LLO", recipient_id=None),
    ]

    covered = {a["kind"] for a in all_actions}
    assert covered == set(A.action_specs().keys()), f"missing: {set(A.action_specs()) - covered}"
    assert len(covered) == 48
    for a in all_actions:
        errs = A.validate_action(a)
        assert errs == [], (a["kind"], errs)

    # Also verify convenience builders
    assert A.validate_action(A.launch_earth("asm-1", "leo_return", 51.6)) == []
    assert A.validate_action(A.launch_orbital("asm-1", "llo_depot", 96.0)) == []
    assert A.validate_action(A.launch_land_anywhere("asm-1", "moon", -89.4, 122.0, tof_hours=96.0)) == []
    assert A.validate_action(A.refuel("asm-1", lox=10.0, lh2=2.0)) == []


def test_nested_schema_validations():
    # StageSpec errors
    bad_stage = A.design_parametric_vehicle("Bad", stages=[
        A.stage_spec("S1", "unobtanium", -5.0, 40, 0.0, 200.0, reusable=True)
    ])
    errs = A.validate_action(bad_stage)
    assert any("propellant=" in e for e in errs)
    assert any("propellant_mass_t" in e for e in errs)
    assert any("engine_count" in e for e in errs)
    assert any("thrust_per_engine_kn" in e for e in errs)
    assert any("nozzle_expansion_ratio" in e for e in errs)

    # xenon_hall engine_count cap = 12
    bad_xenon = A.design_parametric_vehicle("Ion", stages=[
        A.stage_spec("IonS1", "xenon_hall", 10.0, 13, 0.02, 20.0, reusable=False)
    ])
    assert any("engine_count" in e for e in A.validate_action(bad_xenon))
    ok_xenon = A.design_parametric_vehicle("Ion", stages=[
        A.stage_spec("IonS1", "xenon_hall", 10.0, 12, 0.02, 20.0, reusable=False)
    ])
    assert A.validate_action(ok_xenon) == []

    # FairingSpec & HeatshieldSpec errors
    bad_fh = A.design_parametric_vehicle(
        "BadFH",
        fairing={"diameter_m": 0.0, "length_m": -1.0},
        heatshield={"diameter_m": -1.0, "ablator_mass_t": -0.5, "lift_to_drag": 0.9, "has_chutes": True},
    )
    errs = A.validate_action(bad_fh)
    assert any("fairing: diameter_m" in e for e in errs)
    assert any("fairing: length_m" in e for e in errs)
    assert any("heatshield: lift_to_drag" in e for e in errs)
    assert any("heatshield: diameter_m" in e for e in errs)
    assert any("heatshield: ablator_mass_t" in e for e in errs)

    # UtilityTariff
    bad_tariff = A.set_utility_tariff("asm-1", {"public_access": "yes", "power_price_per_kwh": -1.0,
                                                "depot_price_per_t": {"bad_fuel": 10.0}})
    errs = A.validate_action(bad_tariff)
    assert any("public_access" in e for e in errs)
    assert any("power_price_per_kwh" in e for e in errs)
    assert any("unknown commodity" in e for e in errs)

    # P2pTerms: all 6 variants valid
    valid_terms = [
        {"kind": "commodity_delivery", "node_id": "earth", "commodity": "lox", "quantity": 5.0},
        {"kind": "haulage", "from_node": "leo_return", "to_node": "llo_depot", "commodity": "lox", "quantity": 5.0},
        {"kind": "power_sla", "node_id": "shackleton_rim", "min_kw": 25.0, "sustain_ticks": 10},
        {"kind": "survey_data_transfer", "node_id": "shackleton_rim"},
        {"kind": "software_license", "program_id": "gnc-1"},
        {"kind": "blueprint_license", "blueprint_id": "bp-1"},
    ]
    for t in valid_terms:
        assert A.validate_action(A.propose_p2p_contract("co-x", t, 1000.0, 50)) == []

    assert A.validate_action(A.propose_p2p_contract("co-x", {"kind": "bogus"}, 1000.0, 50)) != []
    assert A.validate_action(A.propose_p2p_contract("co-x", valid_terms[0], -10.0, 0)) != []

    # ConsortiumLegSpec sum(share_bps) == 10000
    bad_cons = A.propose_consortium("Bad", [
        A.consortium_leg("L1", "body_survey", 6000),
        A.consortium_leg("L2", "relay_coverage", 3000),
    ])
    assert any("10000" in e for e in A.validate_action(bad_cons))
    bad_kind_cons = A.propose_consortium("BadKind", [A.consortium_leg("L1", "invalid_kind", 10000)])
    assert any("consortium_leg_kinds" in e for e in A.validate_action(bad_kind_cons))

    # Specific action constraints
    assert A.validate_action(A.submit_rfp_bid("rfp-1", 0.0)) != []
    assert A.validate_action(A.transfer_power("a1", "a2", 0.0)) != []
    assert A.validate_action(A.fire_mass_driver("a1", "llo_depot", {})) != []
    assert A.validate_action(A.fire_mass_driver("a1", "llo_depot", {"regolith": -2.0})) != []
    assert A.validate_action(A.set_earth_pad_tariff("earth_kourou", True, launch_fee_usd=-1.0)) != []
    assert A.validate_action({"kind": "build_earth_pad", "spaceport_id": "earth_kourou", "with_ground_dish": "yes"}) != []


# ============================================================================
# 4. 3-tier Comms & Friis 1/r^2 model tests
# ============================================================================
def test_comms_primitives():
    assert C.angular_diff_deg(359.0, 1.0) == pytest.approx(2.0)
    assert C.angular_diff_deg(-179.0, 179.0) == pytest.approx(2.0)
    assert C.dish_longitude_deg(10.0, 0) == pytest.approx(10.0)
    lon1 = C.dish_longitude_deg(10.0, 1)
    assert C.angular_diff_deg(lon1, 10.0 + EARTH_ROT_DEG_PER_TICK) < 1e-9

    # Pass cone check
    assert C.is_in_pass_cone(0.0, 100.0, tick=0) is True
    assert C.is_in_pass_cone(0.0, 150.0, tick=0) is False

    # Friis exact formula
    # Cislunar (r <= 0.02 AU): capped at 500000 kbps
    assert C.friis_bandwidth_kbps(0.0025, dish_mbps=150.0) == pytest.approx(500000.0)
    # Cislunar floor 25000 kbps even with tiny dish (clamped to 25 Mbps -> 25000/(0.02^2*400) = 156250)
    assert C.friis_bandwidth_kbps(0.02, dish_mbps=25.0) >= 25000.0
    # 1 AU: (150*1000) / (1^2 * 400) = 375 kbps; relay_boosted = 506.25 kbps
    assert C.friis_bandwidth_kbps(1.0, dish_mbps=150.0, relay_boosted=False) == pytest.approx(375.0)
    assert C.friis_bandwidth_kbps(1.0, dish_mbps=150.0, relay_boosted=True) == pytest.approx(506.25)
    # Jupiter (~5.2 AU): floored at 80 kbps
    assert C.friis_bandwidth_kbps(5.2, dish_mbps=150.0) == pytest.approx(80.0)

    # Round-trip light lag
    assert C.round_trip_light_lag_ticks(0.0) == 0
    assert C.round_trip_light_lag_ticks(384_400.0) == 1
    # 5 AU light time ~ 2495s -> round trip ~ 4990s < 31104s -> 1 tick; 35 AU -> > 1 tick
    far_km = LIGHT_SPEED_KMS * SEC_PER_TICK * 0.75
    assert C.round_trip_light_lag_ticks(far_km) == 2

    # Solar conjunction
    assert C.is_solar_conjunction([AU_KM, 0.0, 0.0], [-1.5 * AU_KM, 0.0, 0.0]) is True
    assert C.is_solar_conjunction([AU_KM, 0.0, 0.0], [1.5 * AU_KM, 0.0, 0.0]) is False
    # 5 degrees off Sun -> False
    ang = math.radians(5.0)
    assert C.is_solar_conjunction([AU_KM, 0.0, 0.0], [-AU_KM, 2.0 * AU_KM * math.tan(ang), 0.0]) is False
    # Earth-Moon neighborhood (SEL1 / Moon) -> False
    assert C.is_solar_conjunction([AU_KM, 0.0, 0.0], [0.99 * AU_KM, 0.0, 0.0]) is False

    # Lunar farside
    assert C.is_lunar_farside(0.0, 180.0) is True
    assert C.is_lunar_farside(0.0, 0.0) is False
    assert C.is_lunar_farside(None, None, node_id="farside_relay") is True
    assert C.is_lunar_farside(None, None, node_id="site:moon:0.0:170.0") is True
    assert C.is_lunar_farside(None, None, node_id="site:moon:0.0:10.0") is False


def test_comms_predictor_with_catalog(catalog):
    cp = C.CommsPredictor(catalog)

    # Earth surface always high_gain_pass, 0 lag
    e = cp.predict_link("earth_jiuquan", tick=0, dish_lons_deg=[])
    assert e.tier == "high_gain_pass" and e.light_lag_ticks == 0

    # Farside blackout without relay, cleared with lunar relay
    fs_blackout = cp.predict_link("farside_relay", tick=0, dish_lons_deg=[0.0, 120.0, -120.0], has_lunar_relay=False)
    assert fs_blackout.tier == "occluded_blackout" and fs_blackout.occluded_reason == "lunar_farside"
    fs_ok = cp.predict_link("farside_relay", tick=0, dish_lons_deg=[0.0, 120.0, -120.0], has_lunar_relay=True)
    assert fs_ok.tier == "high_gain_pass" and fs_ok.relay_boosted is True

    # Single dish rotating should find a high-gain pass to llo_depot within a few ticks
    pw = cp.next_high_gain_pass("llo_depot", from_tick=0, dish_lons_deg=[100.0], horizon_ticks=16)
    assert pw.pass_tick is not None and pw.wait_ticks is not None and pw.wait_ticks <= 4
    assert pw.prediction is not None and pw.prediction.tier == "high_gain_pass"

    # Permanently occluded farside without relay -> pass_tick is None
    pw_none = cp.next_high_gain_pass("farside_relay", from_tick=0, dish_lons_deg=[0.0], horizon_ticks=10)
    assert pw_none.pass_tick is None and pw_none.prediction is None

    # No dishes -> low_rate_beacon (8.0 kbps) for non-occluded off-Earth node
    beacon = cp.predict_link("llo_depot", tick=0, dish_lons_deg=[])
    assert beacon.tier == "low_rate_beacon" and beacon.pass_bandwidth_kbps == 8.0


# ============================================================================
# 5. Transfer planner intra-system capture, SEP, Tsiolkovsky & modes tests
# ============================================================================
def test_transfer_planner_intra_system_moons(catalog):
    tp = TransferPlanner(catalog)

    # Moon departure and arrival (both directions)
    s_to_moon = tp.plan("leo_return", "llo_depot", now_tick=0)
    s_from_moon = tp.plan("llo_depot", "leo_return", now_tick=0)
    assert s_to_moon is not None and s_to_moon.frame == "earth-centred"
    assert s_from_moon is not None and s_from_moon.frame == "earth-centred"
    # Departure from Moon uses Moon Oberth burn (dv1 != vinf1*1000)
    assert s_from_moon.dv_depart_ms != pytest.approx(s_from_moon.v_inf_depart_kms * 1000.0)

    # Mars moons
    s_phobos = tp.plan("low_mars_orbit", "mars_phobos", now_tick=0)
    s_deimos = tp.plan("low_mars_orbit", "mars_deimos", now_tick=0)
    assert s_phobos is not None and s_phobos.frame == "mars-centred" and s_phobos.dv_total_ms > 0
    assert s_deimos is not None and s_deimos.frame == "mars-centred" and s_deimos.dv_total_ms > 0

    # Jovian moons (Io, Europa, Ganymede, Callisto)
    for moon in ("jupiter_io", "jupiter_europa", "jupiter_ganymede", "jupiter_callisto"):
        assert tp.central(moon) == moon
        sol = tp.plan("jupiter_orbit", moon, now_tick=0)
        assert sol is not None and sol.frame == "jupiter-centred"
        assert 1.0 <= sol.tof_hours <= 200000.0
        # Arrival capture uses Oberth burn at the Galilean moon
        assert sol.dv_arrive_ms != pytest.approx(sol.v_inf_arrive_kms * 1000.0)

    # Moon-to-moon inside Jupiter system
    s_io_eu = tp.plan("jupiter_io", "jupiter_europa", now_tick=0)
    assert s_io_eu is not None and s_io_eu.frame == "jupiter-centred"
    assert s_io_eu.dv_depart_ms != pytest.approx(s_io_eu.v_inf_depart_kms * 1000.0)
    assert s_io_eu.dv_arrive_ms != pytest.approx(s_io_eu.v_inf_arrive_kms * 1000.0)


def test_transfer_modes_lambert_fast_burn_low_energy(catalog):
    tp = TransferPlanner(catalog)
    s_lam = tp.plan("leo_return", "llo_depot", now_tick=0, transfer_mode="lambert")
    s_hoh = tp.plan("leo_return", "llo_depot", now_tick=0, transfer_mode="hohmann")
    s_fast = tp.plan("leo_return", "llo_depot", now_tick=0, transfer_mode="fast_burn")
    s_low = tp.plan("leo_return", "llo_depot", now_tick=0, transfer_mode="low_energy")

    assert s_lam is not None and s_hoh is not None and s_fast is not None and s_low is not None
    assert s_lam.dv_total_ms == pytest.approx(s_hoh.dv_total_ms)
    assert s_fast.tof_hours < s_lam.tof_hours
    # Explicit tight max_dv_ms returns None when impossible
    assert tp.plan("leo_return", "llo_depot", now_tick=0, transfer_mode="fast_burn", max_dv_ms=100.0) is None
    # Explicit generous max_dv_ms finds a fast solution under cap
    s_fast_cap = tp.plan("leo_return", "llo_depot", now_tick=0, transfer_mode="fast_burn",
                         max_dv_ms=s_lam.dv_total_ms * 1.3)
    assert s_fast_cap is not None and s_fast_cap.dv_total_ms <= s_lam.dv_total_ms * 1.3
    # low_energy grid extends to longer TOFs than lambert grid
    assert max(tp.default_tof_grid("leo_return", "llo_depot", "low_energy")) > max(
        tp.default_tof_grid("leo_return", "llo_depot", "lambert")
    )
    with pytest.raises(ValueError):
        tp.plan("leo_return", "llo_depot", now_tick=0, transfer_mode="warp_drive")


def test_sep_tsiolkovsky_and_vehicle_feasibility(snapshot):
    # SEP thrust cap: (2 * 0.65 * power_kw) / (isp_s * G0)
    assert sep_thrust_kn(100.0, 2900.0) == pytest.approx((2.0 * 0.65 * 100.0) / (2900.0 * G0))
    assert sep_thrust_kn(0.0) == 0.0
    with pytest.raises(ValueError):
        sep_thrust_kn(50.0, 0.0)

    # Tsiolkovsky propellant formula
    m_prop = tsiolkovsky_prop_t(100.0, 3000.0, 350.0)
    assert m_prop == pytest.approx(100.0 * (1.0 - math.exp(-3000.0 / (350.0 * G0))))
    assert tsiolkovsky_prop_t(100.0, 0.0, 350.0) == 0.0

    # Vehicle feasibility on Starter Lifter Mk-I (both raw dict and VehicleModel)
    bp = snapshot["blueprints"]["bp_starter_lifter_mk1"]
    vm = VehicleModel.from_blueprint(bp)

    res_dict = check_vehicle_feasibility(bp, dv_ms=4000.0, payload_t=10.0, stage_start=1)
    res_vm = check_vehicle_feasibility(vm, dv_ms=4000.0, payload_t=10.0, stage_start=1)
    assert res_dict["feasible"] is True
    assert res_dict["available_dv_ms"] == pytest.approx(res_vm["available_dv_ms"])
    assert res_dict["required_prop_t"] == pytest.approx(res_vm["required_prop_t"])
    assert res_dict["margin_dv_ms"] > 0 and res_dict["remaining_prop_t"] > 0

    # Impossible Δv on upper stage alone -> feasible=False, negative margin
    res_fail = check_vehicle_feasibility(bp, dv_ms=15000.0, payload_t=10.0, stage_start=1)
    assert res_fail["feasible"] is False
    assert res_fail["margin_dv_ms"] < 0
    assert res_fail["remaining_prop_t"] < 0

    # Full 2-stage stack from stage_start=0 has > 10 km/s available Δv
    res_full = check_vehicle_feasibility(bp, dv_ms=9500.0, payload_t=10.0, stage_start=0)
    assert res_full["feasible"] is True
    assert len(res_full["stages"]) == 2
    assert res_full["available_dv_ms"] > res_dict["available_dv_ms"]
