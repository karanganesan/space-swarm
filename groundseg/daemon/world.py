"""World view assembled from the ground segment's own database (never from polling /state).

Sources, freshest wins:
  * telemetry_pulse packets (every tick): cash, weather, pass-gated assembly summaries
  * cold-recovery state snapshots (budgeted): blueprints, per-commodity tanks, inventories, programs
  * action_receipt packets: confirmations of our own actions
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from ..db import GroundDB

TANKS = ("lox", "lh2", "rp1", "lch4", "xenon")


@dataclass
class AssemblyView:
    assembly_id: str
    label: str | None = None
    blueprint_id: str | None = None
    node_id: str | None = None
    in_transit: bool = False
    link_tier: str | None = None
    health: float | None = None
    fuel_total_t: float | None = None
    tanks_t: dict[str, float] = field(default_factory=dict)
    flight_programs: dict[str, Any] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


@dataclass
class WorldView:
    tick: int | None
    company_id: str | None
    home_spaceport_id: str | None
    cash: float | None
    credit_debt: float | None
    weather: dict | None
    assemblies: dict[str, AssemblyView]
    blueprints: dict[str, dict]
    inventories: dict[str, dict]
    flight_software: dict[str, Any]
    snapshot_tick: int | None
    pulse_tick: int | None
    ingest_age_s: float | None
    command_queue_len: int | None

    @property
    def stale(self) -> bool:
        return self.ingest_age_s is None or self.ingest_age_s > 15.0

    def node_inventory(self, node_id: str) -> dict[str, float]:
        inv = self.inventories.get(node_id) or {}
        if isinstance(inv, dict) and "items" in inv and isinstance(inv["items"], dict):
            inv = inv["items"]
        return {k: float(v) for k, v in inv.items() if isinstance(v, (int, float))}


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def build_world(db: GroundDB) -> WorldView:
    snap = db.latest_state_snapshot() or {}
    pulse = db.latest_pulse() or {}
    pulse_tick = pulse.get("tick")
    snap_tick = snap.get("tick")
    assemblies: dict[str, AssemblyView] = {}
    for aid, a in (snap.get("assemblies") or {}).items():
        tanks = {k: float(a.get(f"fuel_{k}_t") or 0.0) for k in TANKS}
        assemblies[aid] = AssemblyView(aid, a.get("label"), a.get("blueprint_id"), a.get("node_id"),
                                       bool(a.get("in_transit")), a.get("link_tier"), _num(a.get("health")),
                                       sum(tanks.values()), tanks, a.get("flight_programs") or {}, a)
    # pulses are newer than snapshots for the fields they carry
    if pulse_tick is not None and (snap_tick is None or pulse_tick >= snap_tick):
        for a in pulse.get("assemblies") or []:
            aid = a.get("assembly_id")
            if not aid:
                continue
            v = assemblies.setdefault(aid, AssemblyView(aid))
            v.label = a.get("label", v.label)
            v.node_id = a.get("node_id", v.node_id)
            v.in_transit = bool(a.get("in_transit", v.in_transit))
            v.link_tier = a.get("link_tier", v.link_tier)
            if _num(a.get("health")) is not None:
                v.health = _num(a.get("health"))
            if _num(a.get("fuel_t")) is not None:
                v.fuel_total_t = _num(a.get("fuel_t"))
    last_ingest = db.get_meta("last_ingest_wall")
    hello = db.get_meta("last_hello") or {}
    tick = max([t for t in (pulse_tick, snap_tick, hello.get("current_tick")) if t is not None], default=None)
    weather = pulse.get("home_weather") or (snap.get("home_spaceport") or {}).get("weather")
    return WorldView(
        tick=tick,
        company_id=snap.get("company_id") or db.get_meta("company_id"),
        home_spaceport_id=pulse.get("home_spaceport_id") or snap.get("home_spaceport_id") or db.get_meta("home_spaceport_id"),
        cash=_num(pulse.get("cash")) if pulse else _num(snap.get("cash")),
        credit_debt=_num(pulse.get("credit_debt")) if pulse else _num(snap.get("credit_debt")),
        weather=weather,
        assemblies=assemblies,
        blueprints=snap.get("blueprints") or {},
        inventories=snap.get("inventories") or {},
        flight_software=snap.get("flight_software") or {},
        snapshot_tick=snap_tick,
        pulse_tick=pulse_tick,
        ingest_age_s=(time.time() - float(last_ingest)) if last_ingest else None,
        command_queue_len=pulse.get("command_queue_len"),
    )


def receipts_after(db: GroundDB, tick: int) -> list[dict]:
    rows = db.conn.execute("SELECT stream_epoch, seq, tick, ok, summary, created_id, data FROM action_receipts"
                           " WHERE tick > ? ORDER BY stream_epoch, seq", (tick,)).fetchall()
    return [{"epoch": r[0], "seq": r[1], "tick": r[2], "ok": bool(r[3]) if r[3] is not None else None,
             "summary": r[4] or "", "created_id": r[5], "data": json.loads(r[6])} for r in rows]
