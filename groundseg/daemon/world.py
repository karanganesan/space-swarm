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
    site_autonomy_program_id: str | None = None
    battery_kwh: float | None = None
    power_ratio: float | None = None
    bus_temp_k: float | None = None
    has_fault: bool = False
    active_fault: Any = None
    next_pass_tick: int | None = None
    light_lag_ticks: int | None = None
    pass_bandwidth_kbps: float | None = None
    tps_integrity: float | None = None
    hardware: dict[str, Any] = field(default_factory=dict)
    policy: dict[str, Any] = field(default_factory=dict)
    utility_tariff: dict[str, Any] = field(default_factory=dict)
    docked_children: list[Any] = field(default_factory=list)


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
    stream_epoch: int | None = None
    payload_kits: dict[str, dict] = field(default_factory=dict)
    recovered_boosters: list[Any] = field(default_factory=list)
    transits: list[dict] = field(default_factory=list)
    earth_pads: dict[str, dict] = field(default_factory=dict)
    earth_transfers: list[dict] = field(default_factory=list)
    node_links: dict[str, dict] = field(default_factory=dict)
    command_queue: list[dict] = field(default_factory=list)
    resting_orders: list[dict] = field(default_factory=list)
    p2p_contracts: list[dict] = field(default_factory=list)
    site_autonomy_programs: dict[str, Any] = field(default_factory=dict)
    intel: dict[str, dict] = field(default_factory=dict)
    rfp_progress: dict[str, Any] = field(default_factory=dict)
    rfp_wins: list[Any] = field(default_factory=list)
    space_weather_forecast: Any = None
    escrowed_cash: float | None = None
    score: dict[str, Any] = field(default_factory=dict)
    trusted_peers: list[str] = field(default_factory=list)
    max_auto_pad_fee: float | None = None
    max_auto_relay_fee: float | None = None
    redacted_inventory_nodes: list[str] = field(default_factory=list)

    @property
    def stale(self) -> bool:
        return self.ingest_age_s is None or self.ingest_age_s > 15.0

    def _pulse_is_fresher(self) -> bool:
        return self.pulse_tick is not None and (self.snapshot_tick is None or self.pulse_tick >= self.snapshot_tick)

    def node_inventory(self, node_id: str) -> dict[str, float]:
        inv = self.inventories.get(node_id) or {}
        if isinstance(inv, dict) and "items" in inv and isinstance(inv["items"], dict):
            inv = inv["items"]
        return {k: float(v) for k, v in inv.items() if isinstance(v, (int, float))}

    def assemblies_at(self, node_id: str, *, include_in_transit: bool = False) -> list[AssemblyView]:
        return [
            a for a in self.assemblies.values()
            if a.node_id == node_id and (include_in_transit or not a.in_transit)
        ]

    def node_link(self, node_id: str) -> dict[str, Any] | None:
        if node_id in self.node_links:
            return self.node_links[node_id]
        if node_id == "earth" and self.home_spaceport_id and self.home_spaceport_id in self.node_links:
            return self.node_links[self.home_spaceport_id]
        return None

    def is_high_gain(self, node_id: str) -> bool:
        asms = self.assemblies_at(node_id)
        asm_tiers = [a.link_tier for a in asms if a.link_tier is not None]
        if asm_tiers and self._pulse_is_fresher():
            return any(t == "high_gain_pass" for t in asm_tiers)
        nl = self.node_link(node_id)
        if nl and nl.get("tier") is not None:
            return nl["tier"] == "high_gain_pass"
        if asm_tiers:
            return any(t == "high_gain_pass" for t in asm_tiers)
        if node_id == "earth" or node_id.startswith("earth_"):
            return True
        return False

    def next_pass_tick(self, node_id: str) -> int | None:
        asms = self.assemblies_at(node_id)
        asm_passes = [a.next_pass_tick for a in asms if a.next_pass_tick is not None]
        if asm_passes and self._pulse_is_fresher():
            return min(asm_passes)
        nl = self.node_link(node_id)
        if nl and nl.get("next_pass_tick") is not None:
            return _int(nl["next_pass_tick"])
        if asm_passes:
            return min(asm_passes)
        return None

    def light_lag_ticks(self, node_id: str) -> int:
        asms = self.assemblies_at(node_id)
        asm_lags = [a.light_lag_ticks for a in asms if a.light_lag_ticks is not None]
        if asm_lags and self._pulse_is_fresher():
            return max(asm_lags)
        nl = self.node_link(node_id)
        if nl and nl.get("light_lag_ticks") is not None:
            return int(nl["light_lag_ticks"])
        if asm_lags:
            return max(asm_lags)
        return 0


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _int(x: Any) -> int | None:
    return int(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _snap_get(snap: dict, key: str, default: Any = None) -> Any:
    if key in snap and snap[key] is not None:
        return snap[key]
    company = snap.get("company")
    if isinstance(company, dict) and key in company and company[key] is not None:
        return company[key]
    return default


def build_world(db: GroundDB) -> WorldView:
    snap = db.latest_state_snapshot() or {}
    pulse = db.latest_pulse() or {}
    pulse_tick = _int(pulse.get("tick"))
    snap_tick = _int(snap.get("tick"))
    pulse_is_fresher = pulse_tick is not None and (snap_tick is None or pulse_tick >= snap_tick)

    assemblies: dict[str, AssemblyView] = {}
    for aid, a in (_snap_get(snap, "assemblies") or {}).items():
        tanks = {k: float(a.get(f"fuel_{k}_t") or 0.0) for k in TANKS}
        hw = dict(a.get("hardware") or {})
        bus_temp_k = _num(a.get("bus_temp_k"))
        if bus_temp_k is None:
            bus_temp_k = _num(hw.get("bus_temp_k"))
        power_ratio = _num(a.get("power_ratio"))
        if power_ratio is None:
            power_ratio = _num(a.get("last_power_ratio"))
        active_fault = a.get("active_fault")
        if a.get("has_fault") is not None:
            has_fault = bool(a["has_fault"])
        elif a.get("fault_flag") is not None:
            has_fault = bool(a["fault_flag"])
        else:
            has_fault = active_fault is not None
        assemblies[aid] = AssemblyView(
            assembly_id=aid,
            label=a.get("label"),
            blueprint_id=a.get("blueprint_id"),
            node_id=a.get("node_id"),
            in_transit=bool(a.get("in_transit")),
            link_tier=a.get("link_tier"),
            health=_num(a.get("health")),
            fuel_total_t=sum(tanks.values()),
            tanks_t=tanks,
            flight_programs=dict(a.get("flight_programs") or {}),
            raw=a,
            site_autonomy_program_id=a.get("site_autonomy_program_id"),
            battery_kwh=_num(a.get("battery_kwh")),
            power_ratio=power_ratio,
            bus_temp_k=bus_temp_k,
            has_fault=has_fault,
            active_fault=active_fault,
            next_pass_tick=_int(a.get("next_pass_tick")),
            light_lag_ticks=_int(a.get("light_lag_ticks")),
            pass_bandwidth_kbps=_num(a.get("pass_bandwidth_kbps")),
            tps_integrity=_num(a.get("tps_integrity")),
            hardware=hw,
            policy=dict(a.get("policy") or {}),
            utility_tariff=dict(a.get("utility_tariff") or {}),
            docked_children=list(a.get("docked_children") or []),
        )

    # Pulses override snapshot fields ONLY when pulse is at least as fresh as the snapshot.
    if pulse_is_fresher:
        for a in pulse.get("assemblies") or []:
            aid = a.get("assembly_id")
            if not aid:
                continue
            v = assemblies.setdefault(aid, AssemblyView(aid))
            v.label = a.get("label", v.label)
            v.blueprint_id = a.get("blueprint_id", v.blueprint_id)
            v.node_id = a.get("node_id", v.node_id)
            v.in_transit = bool(a.get("in_transit", v.in_transit))
            v.link_tier = a.get("link_tier", v.link_tier)
            if _num(a.get("health")) is not None:
                v.health = _num(a.get("health"))
            if _num(a.get("fuel_t")) is not None:
                v.fuel_total_t = _num(a.get("fuel_t"))
            if _num(a.get("battery_kwh")) is not None:
                v.battery_kwh = _num(a.get("battery_kwh"))
            pr = _num(a.get("power_ratio"))
            if pr is None:
                pr = _num(a.get("last_power_ratio"))
            if pr is not None:
                v.power_ratio = pr
            if _num(a.get("bus_temp_k")) is not None:
                v.bus_temp_k = _num(a.get("bus_temp_k"))
            if a.get("has_fault") is not None:
                v.has_fault = bool(a["has_fault"])
                if not v.has_fault and "active_fault" not in a:
                    v.active_fault = None
            elif a.get("fault_flag") is not None:
                v.has_fault = bool(a["fault_flag"])
                if not v.has_fault and "active_fault" not in a:
                    v.active_fault = None
            if "active_fault" in a:
                v.active_fault = a.get("active_fault")
            if _int(a.get("next_pass_tick")) is not None:
                v.next_pass_tick = _int(a.get("next_pass_tick"))
            if _int(a.get("light_lag_ticks")) is not None:
                v.light_lag_ticks = _int(a.get("light_lag_ticks"))
            if _num(a.get("pass_bandwidth_kbps")) is not None:
                v.pass_bandwidth_kbps = _num(a.get("pass_bandwidth_kbps"))
            if _num(a.get("tps_integrity")) is not None:
                v.tps_integrity = _num(a.get("tps_integrity"))
            if "site_autonomy_program_id" in a:
                v.site_autonomy_program_id = a.get("site_autonomy_program_id")
            if isinstance(a.get("hardware"), dict):
                v.hardware = {**v.hardware, **a["hardware"]}
            if isinstance(a.get("policy"), dict):
                v.policy = {**v.policy, **a["policy"]}
            if isinstance(a.get("utility_tariff"), dict):
                v.utility_tariff = {**v.utility_tariff, **a["utility_tariff"]}
            if isinstance(a.get("docked_children"), list):
                v.docked_children = list(a["docked_children"])

    last_ingest = db.get_meta("last_ingest_wall")
    hello = db.get_meta("last_hello") or {}
    cursor_epoch, _ = db.cursor()
    stream_epoch = cursor_epoch if cursor_epoch is not None else _int(hello.get("stream_epoch"))
    if hello.get("stream_epoch") not in (None, stream_epoch):
        hello = {}
    tick = max([t for t in (pulse_tick, snap_tick, _int(hello.get("current_tick"))) if t is not None], default=None)

    snap_cash = _num(_snap_get(snap, "cash"))
    if snap_cash is None:
        snap_cash = _num(snap.get("cash_usd"))
    snap_debt = _num(_snap_get(snap, "credit_debt"))
    snap_weather = (snap.get("home_spaceport") or {}).get("weather")
    snap_cq = _snap_get(snap, "command_queue")

    if pulse_is_fresher:
        cash = _num(pulse.get("cash")) if _num(pulse.get("cash")) is not None else snap_cash
        credit_debt = _num(pulse.get("credit_debt")) if _num(pulse.get("credit_debt")) is not None else snap_debt
        weather = pulse.get("home_weather") or snap_weather
        home_spaceport_id = (
            pulse.get("home_spaceport_id")
            or _snap_get(snap, "home_spaceport_id")
            or db.get_meta("home_spaceport_id")
        )
        command_queue_len = _int(pulse.get("command_queue_len"))
        if command_queue_len is None and isinstance(snap_cq, list):
            command_queue_len = len(snap_cq)
    else:
        cash = snap_cash if snap_cash is not None else _num(pulse.get("cash"))
        credit_debt = snap_debt if snap_debt is not None else _num(pulse.get("credit_debt"))
        weather = snap_weather or pulse.get("home_weather")
        home_spaceport_id = (
            _snap_get(snap, "home_spaceport_id")
            or pulse.get("home_spaceport_id")
            or db.get_meta("home_spaceport_id")
        )
        command_queue_len = len(snap_cq) if isinstance(snap_cq, list) else _int(pulse.get("command_queue_len"))

    return WorldView(
        tick=tick,
        company_id=_snap_get(snap, "company_id") or db.get_meta("company_id"),
        home_spaceport_id=home_spaceport_id,
        cash=cash,
        credit_debt=credit_debt,
        weather=weather,
        assemblies=assemblies,
        blueprints=dict(_snap_get(snap, "blueprints") or {}),
        inventories=dict(_snap_get(snap, "inventories") or {}),
        flight_software=dict(_snap_get(snap, "flight_software") or {}),
        snapshot_tick=snap_tick,
        pulse_tick=pulse_tick,
        ingest_age_s=(time.time() - float(last_ingest)) if last_ingest else None,
        command_queue_len=command_queue_len,
        stream_epoch=stream_epoch,
        payload_kits=dict(_snap_get(snap, "payload_kits") or {}),
        recovered_boosters=list(_snap_get(snap, "recovered_boosters") or []),
        transits=list(_snap_get(snap, "transits") or []),
        earth_pads=dict(_snap_get(snap, "earth_pads") or {}),
        earth_transfers=list(_snap_get(snap, "earth_transfers") or []),
        node_links=dict(_snap_get(snap, "node_links") or {}),
        command_queue=list(snap_cq or []),
        resting_orders=list(_snap_get(snap, "resting_orders") or []),
        p2p_contracts=list(_snap_get(snap, "p2p_contracts") or []),
        site_autonomy_programs=dict(_snap_get(snap, "site_autonomy_programs") or {}),
        intel=dict(_snap_get(snap, "intel") or {}),
        rfp_progress=dict(_snap_get(snap, "rfp_progress") or {}),
        rfp_wins=list(_snap_get(snap, "rfp_wins") or []),
        space_weather_forecast=_snap_get(snap, "space_weather_forecast"),
        escrowed_cash=_num(_snap_get(snap, "escrowed_cash")),
        score=dict(_snap_get(snap, "score") or {}),
        trusted_peers=list(_snap_get(snap, "trusted_peers") or []),
        max_auto_pad_fee=_num(_snap_get(snap, "max_auto_pad_fee")),
        max_auto_relay_fee=_num(_snap_get(snap, "max_auto_relay_fee")),
        redacted_inventory_nodes=list(_snap_get(snap, "redacted_inventory_nodes") or []),
    )


def receipts_after(db: GroundDB, tick: int, epoch: int | None = None) -> list[dict]:
    if epoch is not None:
        rows = db.conn.execute(
            "SELECT stream_epoch, seq, tick, ok, summary, created_id, command_id, target_node,"
            " queued_for_pass_tick, execute_tick, data FROM action_receipts"
            " WHERE tick > ? AND stream_epoch = ? ORDER BY seq",
            (tick, epoch),
        ).fetchall()
    else:
        rows = db.conn.execute(
            "SELECT stream_epoch, seq, tick, ok, summary, created_id, command_id, target_node,"
            " queued_for_pass_tick, execute_tick, data FROM action_receipts"
            " WHERE tick > ? ORDER BY stream_epoch, seq",
            (tick,),
        ).fetchall()
    out = []
    for r in rows:
        data = json.loads(r[10])
        q_pass = r[8] if r[8] is not None else data.get("queued_for_pass_tick")
        exec_tick = r[9] if r[9] is not None else data.get("execute_tick")
        cmd_id = r[6] if r[6] is not None else data.get("command_id")
        target_node = r[7] if r[7] is not None else data.get("target_node")
        out.append({
            "epoch": r[0],
            "seq": r[1],
            "tick": r[2],
            "ok": bool(r[3]) if r[3] is not None else None,
            "summary": r[4] or "",
            "created_id": r[5],
            "command_id": cmd_id,
            "target_node": target_node,
            "queued_for_pass_tick": int(q_pass) if q_pass is not None else None,
            "execute_tick": int(exec_tick) if exec_tick is not None else None,
            "deferred": bool(q_pass is not None or exec_tick is not None),
            "data": data,
        })
    return out
