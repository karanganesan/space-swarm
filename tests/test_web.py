"""Local-only dashboard contracts. Nothing in these tests contacts the game."""
import gzip
import http.client
import json
import sqlite3
import threading

import pytest

from groundseg.approval import ApprovalGate
from web.demo import example
from web.server import GroundHTTP
from web.snapshot import readonly, snapshot


def pulse(seq, tick, cash, debt, solar, compute, *ships):
    return {"kind": "telemetry_pulse", "tick": tick, "seq": seq, "data": {
        "cash": cash, "credit_debt": debt, "beamed_power_revenue_usd": solar,
        "orbital_compute_revenue_usd": compute,
        "assemblies": [{"assembly_id": ship, "bus_temp_k": 300} for ship in ships],
    }}


def test_wal_snapshot_is_consistent_read_only_and_does_not_create(tmp_path, db):
    missing = tmp_path / "ghost.sqlite3"
    with pytest.raises(sqlite3.OperationalError), readonly(missing):
        pass
    assert not missing.exists()
    with readonly(db.path) as reader:
        assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
        assert snapshot(reader)["status"] == "waiting"
        db.set_meta("last_ingest_wall", 100)
        assert snapshot(reader)["status"] == "waiting"
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("DELETE FROM meta")
    with readonly(db.path) as reader:
        assert snapshot(reader, now=114)["status"] == "live"
        assert snapshot(reader, now=115)["status"] == "stale"


def test_current_epoch_only_and_rates_use_elapsed_ticks(db):
    db.ingest_packets(1, [pulse(1, 31, 50000, 0, 5, None, "lost"),
                          pulse(2, 33, 50100, 0, 10, None, "lost")], "test")
    db.record_epoch_reset(2, 1, 2, 1, "test")
    assert snapshot(db.conn)["pulse"] is None
    db.ingest_packets(2, [pulse(1, 5, 1, 1, 0, None),
                          pulse(2, 11, 10, 30, 1, 10),
                          pulse(3, 31, 30.01, 32.21, 6.49, 20.96, "new")], "test")
    data = snapshot(db.conn)
    assert data["income"] == {"ticks": 20, "start": 11, "end": 31, "cash": 1.00, "debt": .11,
                              "solar": .27, "compute": .55, "cash_less_debt": .89}
    assert [ship["assembly_id"] for ship in data["fleet"]] == ["new"]
    db.ingest_packets(2, [pulse(4, 32, 30, None, 8, None)], "test")
    data = snapshot(db.conn)
    assert data["income"]["compute"] is None
    assert data["income"]["cash_less_debt"] is None
    assert not data["fleet"]


def test_proposals_are_not_income_and_purchases_are_not_sales(db):
    db.set_meta("company_id", "ours")
    db.ingest_packets(2, [pulse(1, 20, 40, 0, 0, 0), {"kind": "event", "tick": 18, "seq": 2,
        "data": {"message": "P2P contract p2p-1 settled: buyer paid ours $12,000"}}], "test")
    sale = {"id": "p2p-1", "status": "completed", "payment": 12000, "proposer_id": "buyer",
            "counterparty_id": "ours", "terms": {"kind": "software_license", "program_id": "gnc-a"}}
    db.save_p2p_contracts([sale, {**sale, "id": "out", "counterparty_id": "other", "proposer_id": "ours"},
        {**sale, "id": "pending", "status": "proposed", "deadline_tick": 21},
        {**sale, "id": "expired", "status": "proposed", "deadline_tick": 19}], 20)
    db.save_market_snapshot(20, "p2p_listings", {"listings": [
        {"company_id": "ours", "id": "ad"}, {"company_id": "other", "id": "foreign"}]})
    db.save_p2p_contracts([sale], 21)
    sales = snapshot(db.conn)["sales"]
    assert sales["total_usd"] == 12000
    assert [r["id"] for r in sales["ads"]] == ["ad"]
    assert [r["id"] for r in sales["proposals"]] == ["pending"]
    assert [r["settled_tick"] for r in sales["completed"]] == [18]


def test_resting_orders_exclude_expired_foreign_and_filled(db):
    db.set_meta("company_id", "ours")
    db.ingest_packets(1, [pulse(1, 20, 10, 0, 0, 0)], "test")
    order = {"id": "sell", "company_id": "ours", "side": "sell", "quantity": 5,
             "remaining_qty": 2, "limit_price": 5500, "expires_tick": 22, "private": "HIDDEN"}
    db.save_market_snapshot(18, "orderbook", {"orders": [
        order, {**order, "expires_tick": 20}, {**order, "remaining_qty": 0},
        {**order, "company_id": "foreign"}, {**order, "remaining_qty": True}, None]})
    sales = snapshot(db.conn)["sales"]
    assert sales["book_tick"] == 18
    assert [o["remaining_qty"] for o in sales["open_orders"]] == [2]
    assert "HIDDEN" not in json.dumps(sales)
    assert not sales["fills"] and sales["total_usd"] == 0


def test_market_fills_deduplicate_and_never_inflate_contracts(db):
    db.set_meta("company_id", "ours")
    buy = {"id": "first", "buyer_id": "ours", "seller_id": "other", "quantity": 3.669, "price": 4500}
    sell = {**buy, "id": "second", "seller_id": "ours", "buyer_id": "other", "quantity": .9}
    items = [buy, sell, sell, {**buy, "id": "foreign", "buyer_id": "other2"},
             {**buy, "id": "self", "seller_id": "ours"}, {**sell, "id": "empty", "quantity": 0}]
    db.ingest_packets(1, [{"kind": "order_fill", "seq": n, "tick": n, "data": r}
                          for n, r in enumerate(items, 1)], "test")
    sales = snapshot(db.conn)["sales"]
    assert sales["total_usd"] == 0
    assert [(r["side"], r["gross_usd"]) for r in sales["fills"]] == [
        ("sell", 4050), ("buy", 16510.50)]


def test_queue_only_copies_real_pending_ids_and_hides_action_bodies(db):
    gate = ApprovalGate(db)
    request = gate.record_request(scopes=["spend"], intent="build", summary="example",
                                  actions=[{"kind": "build_assembly", "data": "PRIVATE"}])
    gate.record_request(scopes=["spend"], intent="accept", summary="already closed",
                        actions=[{"kind": "accept_p2p_contract", "contract_id": "done"}])
    db.save_p2p_contracts([{"id": "done", "status": "completed"}], 2)
    rows = snapshot(db.conn)["approvals"]
    assert len(rows) == 1
    assert rows[0]["commands"] == {name: f"gs approve {request} --by {name}" for name in ("karan", "navasini")}
    assert "PRIVATE" not in json.dumps(rows)
    db.conn.execute("UPDATE approval_requests SET id=? WHERE id=?", ("req-abcdef12 extra", request))
    assert snapshot(db.conn)["approvals"][0]["commands"] == {}


def test_demo_is_labeled_and_never_produces_approval_commands():
    with example() as con:
        data = snapshot(con, demo=True)
    assert data["status"] == "demo"
    assert len(data["fleet"]) == 5
    assert len(data["macro"]["sectors"]) == 4
    assert len(data["board"]["ticks"]) == 120
    assert len(data["scans"]["cells"]) == 360
    assert len(data["approvals"]) == 3
    assert not any(row["commands"] for row in data["approvals"])


def test_local_browser_api(tmp_path):
    path = tmp_path / "absent.sqlite3"
    with GroundHTTP(path, demo=True) as srv:
        assert srv.server_address[0] == "127.0.0.1"
        worker = threading.Thread(target=srv.serve_forever, args=(.01,), daemon=True)
        worker.start()

        def fetch(path, method="GET", **headers):
            conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
            try:
                conn.request(method, path, headers=headers)
                r = conn.getresponse()
                return r.status, r.headers, r.read()
            finally:
                conn.close()

        try:
            status, headers, body = fetch("/")
            assert status == 200 and b"Space Swarm" in body
            assert headers["Cache-Control"] == "no-store"
            assert "connect-src 'self'" in headers["Content-Security-Policy"]
            for asset in ["/app.js", "/style.css", "/mark.svg"]:
                assert fetch(asset)[0] == 200
            status, headers, body = fetch("/api/snapshot", **{"Accept-Encoding": "gzip"})
            assert headers["Content-Encoding"] == "gzip"
            assert status == 200 and json.loads(gzip.decompress(body))["status"] == "demo"
            for view in ["/api/markets", "/api/intel"]:
                assert fetch(view)[0] == 200
            assert fetch("/api/snapshot", Host="foreign.invalid")[0] == 403
            assert fetch("/api/snapshot", Origin="https://foreign.invalid")[0] == 403
            assert fetch("/api/markets", **{"Sec-Fetch-Site": "cross-site"})[0] == 403
            assert fetch("/api/approve", "POST")[0] == 501
            assert fetch("/../data/groundseg.sqlite3")[0] == 404
        finally:
            srv.shutdown()
            worker.join(2)
    assert not path.exists()
