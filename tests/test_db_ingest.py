"""DB idempotency + full ingestor state machine against a local fake WebSocket server."""
import asyncio
import json
import urllib.parse

import pytest
import websockets

from groundseg.config import Config
from groundseg.ingest import StreamIngestor


def pkt(seq, kind="event", tick=None, **data):
    return {"seq": seq, "tick": tick if tick is not None else seq, "kind": kind, "data": data}


def test_ingest_is_idempotent_and_fans_out(db):
    p = [pkt(1, "action_receipt", ok=True, summary="Bought 10 t lox", created_id=None),
         pkt(2, "telemetry_pulse", cash=1.0, home_weather={"spaceport_id": "earth_x", "clearance": "clear"},
             assemblies=[{"assembly_id": "a1", "node_id": "earth_x", "fuel_t": 5.0, "link_tier": "high_gain_pass"}]),
         pkt(3, "recon_geoscan", body_id="moon", cells=[{"lat_deg": 1.0, "lon_deg": 2.0, "grades": {"water_ice": .1}}]),
         pkt(4, "order_fill", id="trd-1", commodity="lox", price=10.0, quantity=1.0),
         pkt(5, "flight_playback", id="flt-1", assembly_id="a1", phase="ascent", outcome="success")]
    assert db.ingest_packets(7, p, "ws") == (5, 0)
    assert db.ingest_packets(7, p, "http") == (0, 5)
    assert db.cursor() == (7, 5)
    c = db.conn
    assert c.execute("select count(*) from action_receipts").fetchone()[0] == 1
    assert c.execute("select clearance from weather").fetchone()[0] == "clear"
    assert c.execute("select fuel_t from assembly_telemetry").fetchone()[0] == 5.0
    assert c.execute("select count(*) from geoscan_cells").fetchone()[0] == 1
    assert c.execute("select outcome from flights").fetchone()[0] == "success"
    assert db.latest_pulse()["cash"] == 1.0


def test_rollback_never_returns_the_previous_epochs_higher_tick(db):
    from groundseg.daemon.world import build_world

    db.save_state_snapshot(2702, True, {"tick": 2702, "cash": 200, "inventories": {"orb": {"lox": 2}}})
    db.ingest_packets(8, [pkt(3243, "telemetry_pulse", tick=2702, cash=200)], "ws")
    assert db.latest_pulse()["cash"] == 200
    db.record_epoch_reset(9, 8, 3243, 2666, "epoch_changed")
    assert db.latest_pulse() is None
    db.ingest_packets(9, [pkt(1, "telemetry_pulse", tick=2651, cash=100),
                          pkt(2, "telemetry_pulse", tick=2652, cash=110)], "ws")
    assert db.latest_pulse()["cash"] == 110
    w = build_world(db)
    assert w.tick == 2652 and w.cash == 110 and not w.inventories and w.snapshot_tick is None
    db.save_state_snapshot(2652, True, {"tick": 2652, "redacted_inventory_nodes": ["orb"]})
    assert build_world(db).redacted_inventory_nodes == ["orb"]
    assert db.conn.execute("SELECT COUNT(*) FROM state_snapshots").fetchone()[0] == 2
    assert db.conn.execute("SELECT COUNT(*) FROM telemetry_pulses").fetchone()[0] == 3


def test_epoch_reset_resets_cursor(db):
    db.ingest_packets(1, [pkt(1), pkt(2)], "ws")
    db.record_epoch_reset(2, 1, 2, 50, "epoch_changed")
    assert db.cursor() == (2, 0)
    db.ingest_packets(2, [pkt(1)], "ws")  # same seq, new epoch -> new row
    assert db.conn.execute("select count(*) from packets").fetchone()[0] == 3


class FakeClient:
    def __init__(self, ring):
        self.ring = ring  # {"epoch": int, "packets": [...]}
        self.tickets = 0

    def mint_ws_ticket(self):
        self.tickets += 1
        return {"ticket": f"wst-{self.tickets}"}

    def stream_page(self, after_seq, limit=1000):
        pk = [p for p in self.ring["packets"] if p["seq"] > after_seq][:limit]
        return {"stream_epoch": self.ring["epoch"], "packets": pk, "has_more": False,
                "buffer_evicted_before_seq": None, "current_tick": 99}


async def _serve(ring, live_extra, lag=False):
    """Fake /ws/company/stream: hello, replay seq > after_seq, optional live frames + stream_lagged, close."""
    async def handler(ws):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(ws.request.path).query)
        assert q["ticket"][0].startswith("wst-")
        after = int(q.get("after_seq", ["0"])[0])
        latest = max([p["seq"] for p in ring["packets"]], default=0)
        await ws.send(json.dumps({"kind": "hello", "company_id": "co-test", "current_tick": 9,
                                  "home_spaceport_id": "earth_x", "stream_epoch": ring["epoch"],
                                  "latest_seq": latest, "min_available_seq": 1,
                                  "buffer_evicted_before_seq": None}))
        for p in ring["packets"]:
            if p["seq"] > after:
                await ws.send(json.dumps(p))
        for p in live_extra:
            ring["packets"].append(p)
            if not lag:
                await ws.send(json.dumps(p))
        if lag:
            await ws.send(json.dumps({"kind": "stream_lagged", "skipped": len(live_extra),
                                      "latest_seq": ring["packets"][-1]["seq"]}))
        await asyncio.sleep(0.05)

    return await websockets.serve(handler, "127.0.0.1", 0)


@pytest.mark.parametrize("lag", [False, True])
def test_ingestor_first_boot_replay_live_and_lag(db, tmp_path, lag):
    async def run():
        ring = {"epoch": 3, "packets": [pkt(1), pkt(2), pkt(3)]}
        server = await _serve(ring, [pkt(4), pkt(5)], lag=lag)
        port = server.sockets[0].getsockname()[1]
        cfg = Config("sr-test", f"http://127.0.0.1:{port}", tmp_path / "x.db", tmp_path)
        ing = StreamIngestor(cfg, db, FakeClient(ring), auto_resync=False, record_markets_every_s=0)
        await ing._session()
        server.close()
        await server.wait_closed()
        return ing
    ing = asyncio.run(run())
    assert db.cursor() == (3, 5)
    assert db.conn.execute("select count(*) from packets").fetchone()[0] == 5
    assert db.conn.execute("select reason from epochs").fetchone()[0] == "first_boot"
    if lag:
        assert ing.stats["backfills"] >= 1


def test_ingestor_detects_epoch_reset_and_backfills_from_zero(db, tmp_path):
    db.record_epoch_reset(3, None, 0, 0, "first_boot")
    db.ingest_packets(3, [pkt(i) for i in range(1, 11)], "ws")  # we were at seq 10 in epoch 3

    async def run():
        ring = {"epoch": 4, "packets": [pkt(1, tick=200), pkt(2, tick=200)]}  # server restarted
        server = await _serve(ring, [])
        port = server.sockets[0].getsockname()[1]
        cfg = Config("sr-test", f"http://127.0.0.1:{port}", tmp_path / "x.db", tmp_path)
        ing = StreamIngestor(cfg, db, FakeClient(ring), auto_resync=False, record_markets_every_s=0)
        await ing._session()
        server.close()
        await server.wait_closed()
        return ing
    ing = asyncio.run(run())
    assert ing.stats["epoch_resets"] == 1
    assert db.cursor() == (4, 2)
    assert db.conn.execute("select count(*) from packets where stream_epoch=4").fetchone()[0] == 2
    assert db.conn.execute("select count(*) from packets where stream_epoch=3").fetchone()[0] == 10
    assert db.get_meta("resync_requested")["reason"] == "hello"
