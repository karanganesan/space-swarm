"""SQLite persistence for the Ground Segment.

Every stream packet is stored idempotently under PRIMARY KEY (stream_epoch, seq) and the
stream cursor is updated in the *same* transaction, so a crash can never advance the cursor
past an unpersisted packet. Derived tables (receipts, weather, geoscans, flights, ...) are
fanned out only when a packet is inserted for the first time.

WAL mode lets the control daemon read while the ingestor writes.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA = r"""
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS epochs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  stream_epoch  INTEGER NOT NULL,
  prev_epoch    INTEGER,
  prev_seq      INTEGER,
  server_tick   INTEGER,
  reason        TEXT NOT NULL,
  at_wall       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS gaps (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  stream_epoch  INTEGER NOT NULL,
  from_seq      INTEGER NOT NULL,
  to_seq        INTEGER,
  server_tick   INTEGER,
  reason        TEXT NOT NULL,
  at_wall       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS packets (
  stream_epoch  INTEGER NOT NULL,
  seq           INTEGER NOT NULL,
  tick          INTEGER NOT NULL,
  kind          TEXT NOT NULL,
  data          TEXT NOT NULL,
  source        TEXT NOT NULL,
  received_at   REAL NOT NULL,
  PRIMARY KEY (stream_epoch, seq)
);
CREATE INDEX IF NOT EXISTS packets_kind_tick ON packets(kind, tick);

CREATE TABLE IF NOT EXISTS action_receipts (
  stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
  ok INTEGER, summary TEXT, created_id TEXT, command_id TEXT, target_node TEXT,
  queued_for_pass_tick INTEGER, execute_tick INTEGER, data TEXT NOT NULL,
  PRIMARY KEY (stream_epoch, seq)
);
CREATE INDEX IF NOT EXISTS receipts_tick ON action_receipts(tick);

CREATE TABLE IF NOT EXISTS commands_queued (
  command_id TEXT PRIMARY KEY, target_node TEXT, queued_tick INTEGER,
  queued_for_pass_tick INTEGER, execute_tick INTEGER, stream_epoch INTEGER, seq INTEGER
);

CREATE TABLE IF NOT EXISTS telemetry_pulses (
  stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
  cash REAL, credit_debt REAL, beamed_power_revenue_usd REAL, orbital_compute_revenue_usd REAL,
  in_transit_count INTEGER, command_queue_len INTEGER, home_spaceport_id TEXT,
  PRIMARY KEY (stream_epoch, seq)
);
CREATE INDEX IF NOT EXISTS pulses_tick ON telemetry_pulses(tick);

CREATE TABLE IF NOT EXISTS weather (
  spaceport_id TEXT NOT NULL, tick INTEGER NOT NULL,
  wind_shear_ms REAL, cloud_cover REAL, lightning_risk REAL, clearance TEXT,
  next_clear_eta_ticks INTEGER,
  PRIMARY KEY (spaceport_id, tick)
);

CREATE TABLE IF NOT EXISTS assembly_telemetry (
  tick INTEGER NOT NULL, assembly_id TEXT NOT NULL,
  label TEXT, node_id TEXT, in_transit INTEGER, link_tier TEXT,
  health REAL, battery_kwh REAL, fuel_t REAL, power_ratio REAL, bus_temp_k REAL,
  has_fault INTEGER, next_pass_tick INTEGER, data TEXT NOT NULL,
  PRIMARY KEY (tick, assembly_id)
);
CREATE INDEX IF NOT EXISTS asm_telem_id ON assembly_telemetry(assembly_id, tick);

CREATE TABLE IF NOT EXISTS geoscan_cells (
  body_id TEXT NOT NULL, lat_deg REAL NOT NULL, lon_deg REAL NOT NULL, scanned_tick INTEGER NOT NULL,
  noise_sigma REAL, grades TEXT, terrain_slope_deg REAL, boulder_hazard REAL,
  horizon_sun_mask REAL, co2_atm_available INTEGER, pass_bandwidth_kbps REAL,
  stream_epoch INTEGER, seq INTEGER,
  PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick)
);

CREATE TABLE IF NOT EXISTS assays (
  stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
  node_id TEXT, survey_level INTEGER, direct_survey INTEGER,
  revealed_deposits TEXT, discovered_quirk TEXT,
  PRIMARY KEY (stream_epoch, seq)
);

CREATE TABLE IF NOT EXISTS flights (
  id TEXT PRIMARY KEY, tick INTEGER, assembly_id TEXT, phase TEXT, outcome TEXT,
  from_node TEXT, to_node TEXT, diagnostic TEXT, flight_time_s REAL,
  peak_q_pa REAL, peak_g_load REAL, achieved_apoapsis_m REAL, achieved_periapsis_m REAL,
  booster_recovered INTEGER, propellant_remaining_t REAL, data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_fills (
  id TEXT PRIMARY KEY, tick INTEGER, node_id TEXT, commodity TEXT,
  buyer_id TEXT, seller_id TEXT, price REAL, quantity REAL
);

CREATE TABLE IF NOT EXISTS events (
  stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
  severity TEXT, category TEXT, message TEXT,
  PRIMARY KEY (stream_epoch, seq)
);
CREATE INDEX IF NOT EXISTS events_cat ON events(category, tick);

CREATE TABLE IF NOT EXISTS dms (
  id TEXT PRIMARY KEY, tick INTEGER, sender_id TEXT, recipient_id TEXT, topic TEXT, body TEXT
);

CREATE TABLE IF NOT EXISTS outbox (
  idempotency_key TEXT PRIMARY KEY,
  tick            INTEGER,
  intent          TEXT,
  batch           TEXT NOT NULL,
  status          TEXT NOT NULL,     -- planned | dry_run | queued | deduplicated | rejected | ambiguous
  http_status     INTEGER,
  response        TEXT,
  created_at      REAL NOT NULL,
  updated_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS market_snapshots (
  tick INTEGER NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL, at_wall REAL NOT NULL,
  PRIMARY KEY (tick, kind)
);

CREATE TABLE IF NOT EXISTS state_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tick INTEGER, compact INTEGER, data TEXT NOT NULL,
  at_wall REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS fsw_programs (
  sha256 TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, phase TEXT,
  source TEXT NOT NULL, lint_ok INTEGER, twin_report TEXT, created_at REAL NOT NULL,
  uploaded_program_id TEXT, uploaded_tick INTEGER
);

CREATE TABLE IF NOT EXISTS comms (
  id TEXT PRIMARY KEY, tick INTEGER, sender_id TEXT, topic TEXT, body TEXT, data TEXT
);
CREATE INDEX IF NOT EXISTS comms_tick ON comms(tick);

CREATE TABLE IF NOT EXISTS p2p_contracts (
  id TEXT PRIMARY KEY, status TEXT, updated_tick INTEGER, data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hitl_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, program_name TEXT, sha256 TEXT,
  stand TEXT, phase_or_scenario TEXT, fee_usd REAL, outcome TEXT, diagnostic TEXT,
  data TEXT NOT NULL, at_wall REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS hitl_runs_prog ON hitl_runs(program_name, at_wall);

CREATE TABLE IF NOT EXISTS approval_requests (
  id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, scopes TEXT NOT NULL,
  intent TEXT, summary TEXT, actions TEXT, estimated_usd REAL NOT NULL DEFAULT 0.0,
  status TEXT NOT NULL, created_at REAL NOT NULL, resolved_at REAL,
  resolved_by TEXT, grant_id TEXT
);

CREATE TABLE IF NOT EXISTS approval_grants (
  id TEXT PRIMARY KEY, approver TEXT NOT NULL, scopes TEXT NOT NULL,
  max_usd REAL NOT NULL, spent_usd REAL NOT NULL DEFAULT 0.0,
  request_id TEXT, idempotency_key TEXT, reason TEXT, signature TEXT,
  created_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL
);
"""


class GroundDB:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ------------------------------------------------------------------ meta / cursor
    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def _set_meta(self, c: sqlite3.Connection, key: str, value: Any) -> None:
        c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))

    def set_meta(self, key: str, value: Any) -> None:
        with self.tx() as c:
            self._set_meta(c, key, value)

    def cursor(self) -> tuple[int | None, int]:
        """(stream_epoch, last_seq). epoch None means never connected."""
        return self.get_meta("stream_epoch"), int(self.get_meta("last_seq", 0))

    def record_epoch_reset(self, new_epoch: int, prev_epoch: int | None, prev_seq: int,
                           server_tick: int | None, reason: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO epochs(stream_epoch,prev_epoch,prev_seq,server_tick,reason,at_wall)"
                      " VALUES(?,?,?,?,?,?)", (new_epoch, prev_epoch, prev_seq, server_tick, reason, time.time()))
            self._set_meta(c, "stream_epoch", new_epoch)
            self._set_meta(c, "last_seq", 0)

    def record_gap(self, epoch: int, from_seq: int, to_seq: int | None, server_tick: int | None, reason: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO gaps(stream_epoch,from_seq,to_seq,server_tick,reason,at_wall) VALUES(?,?,?,?,?,?)",
                      (epoch, from_seq, to_seq, server_tick, reason, time.time()))

    # ------------------------------------------------------------------ packets
    def ingest_packets(self, epoch: int, packets: Iterable[dict], source: str) -> tuple[int, int]:
        """Persist packets + fan-out + advance cursor atomically. Returns (inserted, duplicates)."""
        inserted = dupes = 0
        now = time.time()
        with self.tx() as c:
            last = int(self.get_meta("last_seq", 0))
            for p in packets:
                seq = p.get("seq")
                if seq is None:
                    continue  # control frame
                cur = c.execute(
                    "INSERT OR IGNORE INTO packets(stream_epoch,seq,tick,kind,data,source,received_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (epoch, int(seq), int(p.get("tick", 0)), p.get("kind", "?"),
                     json.dumps(p.get("data"), separators=(",", ":")), source, now))
                if cur.rowcount == 1:
                    inserted += 1
                    _fanout(c, epoch, p)
                else:
                    dupes += 1
                if int(seq) > last:
                    last = int(seq)
            self._set_meta(c, "stream_epoch", epoch)
            self._set_meta(c, "last_seq", last)
            self._set_meta(c, "last_ingest_wall", now)
        return inserted, dupes

    # ------------------------------------------------------------------ outbox
    def outbox_get(self, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM outbox WHERE idempotency_key=?", (key,)).fetchone()

    def outbox_put(self, key: str, tick: int | None, intent: str, batch: list[dict], status: str,
                   http_status: int | None = None, response: Any = None) -> None:
        now = time.time()
        with self.tx() as c:
            c.execute(
                "INSERT INTO outbox(idempotency_key,tick,intent,batch,status,http_status,response,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(idempotency_key) DO UPDATE SET status=excluded.status,"
                " http_status=excluded.http_status, response=excluded.response, updated_at=excluded.updated_at",
                (key, tick, intent, json.dumps(batch), status, http_status,
                 json.dumps(response) if response is not None else None, now, now))

    # ------------------------------------------------------------------ misc
    def save_market_snapshot(self, tick: int, kind: str, data: Any) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO market_snapshots(tick,kind,data,at_wall) VALUES(?,?,?,?)",
                      (tick, kind, json.dumps(data), time.time()))

    def latest_market_snapshot(self, kind: str) -> dict | None:
        row = self.conn.execute(
            "SELECT data FROM market_snapshots WHERE kind=? ORDER BY tick DESC LIMIT 1", (kind,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def market_history(self, kind: str, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT tick, data, at_wall FROM market_snapshots WHERE kind=? ORDER BY tick DESC LIMIT ?",
            (kind, int(limit)),
        ).fetchall()
        return [{"tick": r["tick"], "at_wall": r["at_wall"], "data": json.loads(r["data"])} for r in rows]

    def save_comms(self, messages: Any) -> int:
        """Persist public broadcast comms idempotently. Accepts list[dict] or endpoint payload dict."""
        if isinstance(messages, dict):
            items = messages.get("messages")
            if items is None:
                items = messages.get("comms")
            if items is None:
                items = []
        else:
            items = list(messages or [])
        saved = 0
        with self.tx() as c:
            for m in items:
                if not isinstance(m, dict):
                    continue
                mid = m.get("id")
                if not mid:
                    raw = json.dumps(m, sort_keys=True, separators=(",", ":")).encode()
                    mid = f"comm-{hashlib.sha256(raw).hexdigest()[:16]}"
                c.execute(
                    "INSERT OR REPLACE INTO comms(id,tick,sender_id,topic,body,data) VALUES(?,?,?,?,?,?)",
                    (str(mid), m.get("tick"), m.get("sender_id"), m.get("topic"), m.get("body"),
                     json.dumps(m, separators=(",", ":"))),
                )
                saved += 1
        return saved

    def save_p2p_contracts(self, contracts: Any, tick: int) -> int:
        """Upsert bilateral P2P contracts. Accepts list[dict], wrapper dict, or {id: contract} map."""
        if isinstance(contracts, dict):
            if "contracts" in contracts and isinstance(contracts["contracts"], list):
                items = contracts["contracts"]
            elif "p2p_contracts" in contracts and isinstance(contracts["p2p_contracts"], list):
                items = contracts["p2p_contracts"]
            else:
                items = [
                    ({"id": k, **v} if isinstance(v, dict) and "id" not in v else v)
                    for k, v in contracts.items()
                    if isinstance(v, dict)
                ]
        else:
            items = list(contracts or [])
        saved = 0
        with self.tx() as c:
            for item in items:
                if not isinstance(item, dict):
                    continue
                cid = item.get("id") or item.get("contract_id")
                if not cid:
                    continue
                c.execute(
                    "INSERT OR REPLACE INTO p2p_contracts(id,status,updated_tick,data) VALUES(?,?,?,?)",
                    (str(cid), item.get("status"), int(tick), json.dumps(item, separators=(",", ":"))),
                )
                saved += 1
        return saved

    def record_hitl_run(self, program_name: str, sha256: str | None, stand: str,
                        phase_or_scenario: str, fee_usd: float, outcome: str,
                        diagnostic: str | None = None, data: Any = None) -> int:
        """Record a metered HITL flight or autonomy test-stand run; returns inserted row id."""
        payload = json.dumps(data if data is not None else {}, separators=(",", ":"))
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO hitl_runs(program_name,sha256,stand,phase_or_scenario,fee_usd,outcome,"
                "diagnostic,data,at_wall) VALUES(?,?,?,?,?,?,?,?,?)",
                (program_name, sha256, stand, phase_or_scenario, float(fee_usd), outcome,
                 diagnostic, payload, time.time()),
            )
            return int(cur.lastrowid)

    def pending_queued_commands(self, current_tick: int | None = None) -> list[dict]:
        """Return store-and-forward queued commands not yet past their execution tick."""
        if current_tick is None:
            row = self.conn.execute("SELECT MAX(tick) FROM telemetry_pulses").fetchone()
            current_tick = row[0] if row and row[0] is not None else None
        if current_tick is None:
            rows = self.conn.execute(
                "SELECT * FROM commands_queued ORDER BY queued_for_pass_tick ASC, queued_tick ASC"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM commands_queued "
                "WHERE (execute_tick IS NULL AND (queued_for_pass_tick IS NULL OR queued_for_pass_tick >= ?)) "
                "   OR execute_tick > ? "
                "ORDER BY queued_for_pass_tick ASC, queued_tick ASC",
                (int(current_tick), int(current_tick)),
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_events(self, stream_epoch: int | None = None, since_seq: int = 0) -> list[dict]:
        """Return events after `since_seq` for `stream_epoch` (defaults to current epoch if set)."""
        if stream_epoch is None:
            stream_epoch = self.cursor()[0]
        if stream_epoch is None:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE seq > ? ORDER BY stream_epoch ASC, seq ASC",
                (int(since_seq),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE stream_epoch = ? AND seq > ? ORDER BY seq ASC",
                (int(stream_epoch), int(since_seq)),
            ).fetchall()
        return [dict(r) for r in rows]

    def save_state_snapshot(self, tick: int, compact: bool, data: Any) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO state_snapshots(tick,compact,data,at_wall) VALUES(?,?,?,?)",
                      (tick, int(compact), json.dumps(data), time.time()))

    def latest_state_snapshot(self) -> dict | None:
        # Snapshots do not carry an epoch column. After a reset the old inventory
        # must not override a lower-tick, current pulse in build_world().
        row = self.conn.execute(
            "SELECT data FROM state_snapshots WHERE at_wall >= COALESCE(("
            "SELECT at_wall FROM epochs WHERE prev_epoch IS NOT NULL ORDER BY id DESC LIMIT 1"
            "), 0) ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0]) if row else None

    def latest_pulse(self) -> dict | None:
        # A server rollback can restart the stream at a lower world tick. Never
        # present an old epoch's cash or weather as current during that interval.
        row = self.conn.execute(
            "SELECT data, tick FROM packets WHERE kind='telemetry_pulse' "
            "AND stream_epoch=(SELECT CAST(value AS INTEGER) FROM meta WHERE key='stream_epoch') "
            "ORDER BY tick DESC, seq DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        pulse = json.loads(row[0])
        pulse.setdefault("tick", row[1])
        return pulse

    def receipts_since(self, tick: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM action_receipts WHERE tick>=? ORDER BY seq", (tick,)).fetchall()

    def counts(self) -> dict[str, int]:
        return {k: v for k, v in self.conn.execute("SELECT kind, COUNT(*) FROM packets GROUP BY kind")}


# ---------------------------------------------------------------------- fan-out
def _fanout(c: sqlite3.Connection, epoch: int, p: dict) -> None:
    kind, seq, tick = p.get("kind"), int(p["seq"]), int(p.get("tick", 0))
    d = p.get("data") or {}
    j = lambda x: json.dumps(x, separators=(",", ":")) if x is not None else None  # noqa: E731

    if kind == "action_receipt":
        c.execute("INSERT OR IGNORE INTO action_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (epoch, seq, tick, _b(d.get("ok")), d.get("summary"), d.get("created_id"), d.get("command_id"),
                   d.get("target_node"), d.get("queued_for_pass_tick"), d.get("execute_tick"), j(d)))
        if d.get("command_id"):
            c.execute("INSERT OR REPLACE INTO commands_queued VALUES(?,?,?,?,?,?,?)",
                      (d["command_id"], d.get("target_node"), tick, d.get("queued_for_pass_tick"),
                       d.get("execute_tick"), epoch, seq))
    elif kind == "command_queued":
        c.execute("INSERT OR REPLACE INTO commands_queued VALUES(?,?,?,?,?,?,?)",
                  (d.get("command_id"), d.get("target_node"), d.get("queued_tick", tick),
                   d.get("queued_for_pass_tick"), d.get("execute_tick"), epoch, seq))
    elif kind == "telemetry_pulse":
        c.execute("INSERT OR IGNORE INTO telemetry_pulses VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (epoch, seq, tick, d.get("cash"), d.get("credit_debt"), d.get("beamed_power_revenue_usd"),
                   d.get("orbital_compute_revenue_usd"), d.get("in_transit_count"), d.get("command_queue_len"),
                   d.get("home_spaceport_id")))
        w = d.get("home_weather")
        if w:
            c.execute("INSERT OR REPLACE INTO weather VALUES(?,?,?,?,?,?,?)",
                      (w.get("spaceport_id"), tick, w.get("wind_shear_ms"), w.get("cloud_cover"),
                       w.get("lightning_risk"), w.get("clearance"), w.get("next_clear_eta_ticks")))
        for a in d.get("assemblies") or []:
            fault = a.get("has_fault", a.get("fault_flag"))
            c.execute("INSERT OR REPLACE INTO assembly_telemetry VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tick, a.get("assembly_id"), a.get("label"), a.get("node_id"), _b(a.get("in_transit")),
                       a.get("link_tier"), a.get("health"), a.get("battery_kwh"), a.get("fuel_t"),
                       a.get("power_ratio"), a.get("bus_temp_k"), _b(fault), a.get("next_pass_tick"), j(a)))
    elif kind == "recon_geoscan":
        bw = d.get("pass_bandwidth_kbps")
        for cell in d.get("cells") or []:
            c.execute("INSERT OR REPLACE INTO geoscan_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (cell.get("body_id", d.get("body_id")), cell.get("lat_deg"), cell.get("lon_deg"),
                       cell.get("scanned_tick", tick), cell.get("noise_sigma"), j(cell.get("grades")),
                       cell.get("terrain_slope_deg"), cell.get("boulder_hazard"), cell.get("horizon_sun_mask"),
                       _b(cell.get("co2_atm_available")), bw, epoch, seq))
    elif kind == "assay_discovery":
        c.execute("INSERT OR IGNORE INTO assays VALUES(?,?,?,?,?,?,?,?)",
                  (epoch, seq, tick, d.get("node_id"), d.get("survey_level"), _b(d.get("direct_survey")),
                   j(d.get("revealed_deposits")), d.get("discovered_quirk")))
    elif kind == "flight_playback":
        c.execute("INSERT OR REPLACE INTO flights VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (d.get("id") or f"flt-{epoch}-{seq}", d.get("tick", tick), d.get("assembly_id"), d.get("phase"),
                   d.get("outcome"), d.get("from_node"), d.get("to_node"), d.get("diagnostic"),
                   d.get("flight_time_s"), d.get("peak_q_pa"), d.get("peak_g_load"), d.get("achieved_apoapsis_m"),
                   d.get("achieved_periapsis_m"), _b(d.get("booster_recovered")), d.get("propellant_remaining_t"),
                   j(d)))
    elif kind == "order_fill":
        c.execute("INSERT OR IGNORE INTO order_fills VALUES(?,?,?,?,?,?,?,?)",
                  (d.get("id") or f"trd-{epoch}-{seq}", d.get("tick", tick), d.get("node_id"), d.get("commodity"),
                   d.get("buyer_id"), d.get("seller_id"), d.get("price"), d.get("quantity")))
    elif kind == "event":
        c.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?)",
                  (epoch, seq, d.get("tick", tick), d.get("severity"), d.get("category"), d.get("message")))
    elif kind == "dm_received":
        c.execute("INSERT OR IGNORE INTO dms VALUES(?,?,?,?,?,?)",
                  (d.get("id") or f"msg-{epoch}-{seq}", d.get("tick", tick), d.get("sender_id"),
                   d.get("recipient_id"), d.get("topic"), d.get("body")))


def _b(v: Any) -> int | None:
    return None if v is None else int(bool(v))
