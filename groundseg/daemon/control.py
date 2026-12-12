"""Deterministic fast-loop control daemon (1 s cadence).

* Reads only the local DB (fed by the stream ingestor) - never polls /v1/company/state.
* Every batch carries a deterministic idempotency_key (scope + payload + attempt), so restarts and
  transport retries cannot double-execute. HTTP 200 = queued; success is confirmed only by the
  matching `action_receipt` packet.
* DRY-RUN by default: plans are written to the outbox with status `dry_run` and logged. `live=True`
  is required to POST anything.
* Missions are explicit state machines persisted in the DB (`meta['mission:<name>']`), so the daemon
  resumes exactly where it stopped.
"""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import actions as A
from ..astro.azimuth import solve_azimuth
from ..client import AmbiguousTransportError, ApiError, SpaceRaceClient
from ..config import ROOT
from ..db import GroundDB
from ..fsw import registry
from ..twin.vehicle import VehicleModel
from .world import WorldView, build_world, receipts_after

log = logging.getLogger("groundseg.daemon")

RECEIPT_TIMEOUT_TICKS = 6
MAX_ATTEMPTS = 3


def load_catalog() -> dict:
    return json.loads((ROOT / "spacerace-docs" / "catalog.json").read_text())


# --------------------------------------------------------------------------- dispatcher
class Dispatcher:
    def __init__(self, db: GroundDB, client: SpaceRaceClient | None, live: bool):
        self.db, self.client, self.live = db, client, live

    def submit(self, scope: str, batch: list[dict], tick: int | None, intent: str, attempt: int = 0) -> tuple[str, str]:
        errs = A.validate_batch(batch)
        if errs:
            raise ValueError("refusing to send invalid batch: " + "; ".join(errs))
        key = A.idempotency_key(scope, batch, salt=f"attempt{attempt}")
        prev = self.db.outbox_get(key)
        if prev is not None and prev["status"] in ("queued", "deduplicated"):
            return key, prev["status"]
        if not self.live:
            if prev is None:
                self.db.outbox_put(key, tick, intent, batch, "dry_run")
                log.info("[DRY-RUN] %s key=%s %s", intent, key, json.dumps(_brief(batch)))
            return key, "dry_run"
        assert self.client is not None
        try:
            resp = self.client.post_actions(batch, key)
            status = "deduplicated" if resp.get("deduplicated") else "queued"
            self.db.outbox_put(key, tick, intent, batch, status, 200, resp)
            log.info("POST %s key=%s -> %s %s", intent, key, status, resp)
        except ApiError as e:
            self.db.outbox_put(key, tick, intent, batch, "rejected", e.status, e.body)
            log.error("POST %s rejected: %s", intent, e)
            status = "rejected"
        except AmbiguousTransportError as e:
            self.db.outbox_put(key, tick, intent, batch, "ambiguous", None, str(e))
            status = "ambiguous"
        except OSError as e:  # transport failure on a keyed request: safe to resend same key later
            self.db.outbox_put(key, tick, intent, batch, "transport_error", None, repr(e))
            log.warning("POST %s transport error %r (will resend same key)", intent, e)
            status = "transport_error"
        return key, status


def _brief(batch: list[dict]) -> list[dict]:
    out = []
    for a in batch:
        b = dict(a)
        if "source" in b:
            b["source"] = f"<{len(b['source'])} B>"
        out.append(b)
    return out


# --------------------------------------------------------------------------- receipt matching
def _terms(a: dict) -> list[str]:
    k = a["kind"]
    if k == "spot_trade":
        return [a["commodity"]]
    if k in ("refuel_assembly", "launch_transit", "bind_flight_software"):
        return [a["assembly_id"]]
    if k in ("upload_flight_software", "upload_site_autonomy"):
        return [a["name"]]
    return []


def match_receipts(db: GroundDB, batch: list[dict], posted_tick: int, claimed: set[str]) -> list[dict | None]:
    """Pair each action of a batch with its action_receipt (term match first, then order)."""
    rs = [r for r in receipts_after(db, posted_tick - 1 if posted_tick else -1)
          if f"{r['epoch']}:{r['seq']}" not in claimed]
    out: list[dict | None] = []
    for a in batch:
        terms = [t.lower() for t in _terms(a)]
        hit = None
        for r in rs:
            s = (r["summary"] + " " + str(r.get("created_id") or "")).lower()
            if terms and all(t in s for t in terms):
                hit = r
                break
        if hit is None and not terms and rs:
            hit = rs[0]
        if hit is not None:
            rs.remove(hit)
            claimed.add(f"{hit['epoch']}:{hit['seq']}")
        out.append(hit)
    return out


# --------------------------------------------------------------------------- missions
@dataclass
class FirstOrbitConfig:
    assembly_id: str = "asm_starter_lifter_1"
    destination: str = "leo_return"
    ascent_program: str = "albion-ascent"
    booster_program: str = "albion-booster"
    fill_fraction: float = 1.0
    cash_floor_usd: float = 750_000.0
    allow_unqualified: bool = False
    allow_caution_weather: bool = False
    recover_booster: bool = True


STEPS = ["buy_propellant", "refuel", "upload_ascent", "upload_booster", "bind_ascent", "bind_booster", "launch",
         "in_flight", "done"]


class FirstOrbitMission:
    """Dry Starter Lifter on the home pad -> fuelled, software bound -> launched to an Earth orbit shell."""

    name = "first_orbit"

    def __init__(self, cfg: FirstOrbitConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict):
        self.cfg, self.db, self.dx, self.catalog = cfg, db, dispatcher, catalog
        self.nodes = {n["id"]: n for n in catalog["nodes"]}
        self.ports = {p["id"]: p for p in catalog["earth_spaceports"]}
        # dry-run state is kept apart so a later live run starts clean
        self.key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self.key) or {"step": STEPS[0], "attempt": 0, "history": []}

    def save(self) -> None:
        self.db.set_meta(self.key, self.state)

    def _advance(self, note: str) -> None:
        i = STEPS.index(self.state["step"])
        self.state["history"].append({"step": self.state["step"], "note": note, "at": time.time()})
        self.state.update(step=STEPS[min(i + 1, len(STEPS) - 1)], attempt=0, pending=None)
        log.info("mission %s: %s -> %s (%s)", self.name, STEPS[i], self.state["step"], note)

    # -- planning helpers --------------------------------------------------------------
    def vehicle(self, w: WorldView) -> VehicleModel | None:
        asm = w.assemblies.get(self.cfg.assembly_id)
        bp = w.blueprints.get(asm.blueprint_id) if asm and asm.blueprint_id else None
        return VehicleModel.from_blueprint(bp) if bp else None

    def _price(self, node: str, commodity: str) -> float:
        hub = self.catalog.get("spot_prices_by_hub", {}).get(node) or self.catalog.get("spot_prices_earth", {})
        return float(hub.get(commodity, 0.0)) * 1.07  # ask = mid * (1 + spread/2)

    def plan(self, w: WorldView) -> tuple[str, Any]:
        """('act', (intent, batch)) | ('done', note) | ('wait', reason) | ('halt', reason)"""
        step = self.state["step"]
        asm = w.assemblies.get(self.cfg.assembly_id)
        if asm is None:
            return "wait", f"assembly {self.cfg.assembly_id} not in world view (need a state snapshot)"
        veh = self.vehicle(w)
        node = asm.node_id or w.home_spaceport_id
        if step == "buy_propellant":
            if veh is None:
                return "wait", "blueprint unknown"
            need = veh.propellant_order(self.cfg.fill_fraction)
            inv = w.node_inventory(node)
            batch, cost = [], 0.0
            for com, t in sorted(need.items()):
                deficit = t - asm.tanks_t.get(com, 0.0) - inv.get(com, 0.0)
                if deficit > 0.01:
                    q = math.ceil(deficit * 1.002 * 100) / 100
                    batch += A.spot_buy_split("earth", com, q)
                    cost += q * self._price(node, com)
            if not batch:
                return "done", "propellant already on hand"
            if w.cash is not None and w.cash - cost < self.cfg.cash_floor_usd:
                return "wait", f"cash {w.cash:,.0f} - est. {cost:,.0f} below floor"
            self.state["est_cost_usd"] = round(cost, 2)
            return "act", (f"buy propellant (~${cost:,.0f})", batch)
        if step == "refuel":
            if veh is None:
                return "wait", "blueprint unknown"
            need = veh.propellant_order(self.cfg.fill_fraction)
            load = {c: max(0.0, t - asm.tanks_t.get(c, 0.0)) for c, t in need.items()}
            load = {c: round(v, 3) for c, v in load.items() if v > 0.01}
            if not load:
                return "done", "tanks already full"
            return "act", ("refuel lifter", [A.refuel(self.cfg.assembly_id, **load)])
        if step in ("upload_ascent", "upload_booster"):
            pname = self.cfg.ascent_program if step == "upload_ascent" else self.cfg.booster_program
            if step == "upload_booster" and not self.cfg.recover_booster:
                return "done", "booster recovery disabled"
            prog = registry.get(pname)
            if not prog.lint().ok:
                return "halt", f"{prog.version_name} fails VM lint"
            registry.record(self.db, prog)
            if registry.uploaded_id(self.db, prog) or prog.version_name in json.dumps(w.flight_software):
                return "done", f"{prog.version_name} already uploaded"
            return "act", (f"upload {prog.version_name}", [prog.upload_action()])
        if step in ("bind_ascent", "bind_booster"):
            pname = self.cfg.ascent_program if step == "bind_ascent" else self.cfg.booster_program
            if step == "bind_booster" and not self.cfg.recover_booster:
                return "done", "booster recovery disabled"
            prog = registry.get(pname)
            if not prog.qualified and not self.cfg.allow_unqualified:
                if step == "bind_booster":
                    return "done", f"{prog.version_name} unqualified - booster will be expended"
                return "wait", f"{prog.version_name} is not qualified (twin/HITL) - refusing to bind"
            bound = (asm.flight_programs or {}).get(prog.phase or "")
            pid = registry.uploaded_id(self.db, prog) or prog.version_name
            if bound and (bound == pid or prog.version_name in str(bound)):
                return "done", "already bound"
            return "act", (f"bind {prog.version_name}", [prog.bind_action(self.cfg.assembly_id, pid)])
        if step == "launch":
            if asm.in_transit:
                return "done", "already in transit"
            if w.stale and self.dx.live:
                return "wait", "stream ingest stale - not launching blind"
            wx = w.weather or {}
            clr = wx.get("clearance")
            if clr == "scrub" or (clr == "caution" and not self.cfg.allow_caution_weather) or clr is None:
                return "wait", f"weather {clr} (next clear in {wx.get('next_clear_eta_ticks')} ticks)"
            if veh is not None and asm.fuel_total_t is not None:
                cap = sum(s.prop_t for s in veh.stages) * self.cfg.fill_fraction
                if asm.fuel_total_t < 0.98 * cap:
                    return "wait", f"fuel {asm.fuel_total_t:.1f} t < 98% of {cap:.1f} t"
            port = self.ports.get(node)
            dest = self.nodes.get(self.cfg.destination, {}).get("orbital_elements") or {}
            if not port or not dest:
                return "halt", f"unknown spaceport {node} or destination {self.cfg.destination}"
            sol = solve_azimuth(port["lat_deg"], float(dest["inc_deg"]), port["min_azimuth_deg"],
                                port["max_azimuth_deg"], float(dest["a"]))
            self.state["azimuth"] = sol.as_dict()
            return "act", (f"launch -> {self.cfg.destination} az {sol.azimuth_deg:.2f}",
                           [A.launch_earth(self.cfg.assembly_id, self.cfg.destination, sol.azimuth_deg)])
        if step == "in_flight":
            row = self.db.conn.execute("SELECT outcome, diagnostic FROM flights WHERE assembly_id=? AND phase='ascent'"
                                       " ORDER BY tick DESC LIMIT 1", (self.cfg.assembly_id,)).fetchone()
            if row:
                if row[0] == "success":
                    return "done", f"orbit achieved: {row[1]}"
                return "halt", f"ascent {row[0]}: {row[1]}"
            return "wait", "awaiting flight_playback"
        return "wait", "mission complete"

    def preview(self, w: WorldView) -> list[dict]:
        """Plan every remaining step against the current world view, assuming each succeeds."""
        saved = json.loads(json.dumps(self.state))
        out = []
        try:
            start = STEPS.index(self.state["step"])
            for step in STEPS[start:-1]:
                self.state["step"] = step
                verdict, payload = self.plan(w)
                if verdict == "act":
                    out.append({"step": step, "verdict": verdict, "intent": payload[0], "actions": _brief(payload[1])})
                else:
                    out.append({"step": step, "verdict": verdict, "note": payload})
        finally:
            self.state = saved
        return out

    # -- execution ---------------------------------------------------------------------
    def tick(self, w: WorldView) -> str:
        st = self.state
        if st.get("halted"):
            return f"halted: {st['halted']}"
        pend = st.get("pending")
        if pend:
            batch = pend["batch"]
            if pend["status"] == "dry_run":
                return f"[dry-run] would wait for receipts of '{pend['intent']}'"
            claimed = set(st.get("claimed", []))
            hits = match_receipts(self.db, batch, pend["tick"] or 0, claimed)
            if all(h is not None for h in hits):
                st["claimed"] = sorted(claimed)[-500:]
                bad = [h for h in hits if not h["ok"]]
                if bad:
                    st["attempt"] += 1
                    st["pending"] = None
                    note = "; ".join(h["summary"] for h in bad)
                    st["history"].append({"step": st["step"], "failed": note, "at": time.time()})
                    if st["attempt"] >= MAX_ATTEMPTS:
                        st["halted"] = f"{st['step']} failed {MAX_ATTEMPTS}x: {note}"
                    self.save()
                    return f"receipt failure: {note}"
                for a, h in zip(batch, hits):
                    if a["kind"] == "upload_flight_software" and h.get("created_id"):
                        prog = registry.get(a["name"])
                        registry.mark_uploaded(self.db, prog.sha256, h["created_id"], h["tick"])
                self._advance("confirmed by receipts " + ", ".join(str(h["seq"]) for h in hits))
                self.save()
                return "confirmed"
            if w.tick is not None and pend["tick"] is not None and w.tick - pend["tick"] > RECEIPT_TIMEOUT_TICKS:
                if not pend.get("resent"):
                    key, status = self.dx.submit(self.name + ":" + st["step"], batch, w.tick, pend["intent"], st["attempt"])
                    pend["resent"] = True
                    self.save()
                    return f"no receipt after {RECEIPT_TIMEOUT_TICKS} ticks; resent same key ({status})"
                st["halted"] = f"{st['step']}: no action_receipt within {2*RECEIPT_TIMEOUT_TICKS} ticks"
                self.save()
                return st["halted"]
            return f"waiting for receipts of '{pend['intent']}'"

        verdict, payload = self.plan(w)
        if verdict == "done":
            self._advance(payload)
            self.save()
            return payload
        if verdict == "halt":
            st["halted"] = payload
            self.save()
            return f"HALT: {payload}"
        if verdict == "wait":
            if st.get("last_wait") != payload:
                log.info("mission %s [%s] waiting: %s", self.name, st["step"], payload)
                st["last_wait"] = payload
                self.save()
            return payload
        intent, batch = payload
        key, status = self.dx.submit(self.name + ":" + st["step"], batch, w.tick, intent, st["attempt"])
        if status in ("queued", "deduplicated", "dry_run", "ambiguous", "transport_error"):
            st["pending"] = {"key": key, "batch": batch, "intent": intent, "tick": w.tick, "status": status}
        else:
            st["attempt"] += 1
            if st["attempt"] >= MAX_ATTEMPTS:
                st["halted"] = f"{st['step']}: request rejected {MAX_ATTEMPTS}x"
        self.save()
        return f"{intent}: {status}"


# --------------------------------------------------------------------------- daemon loop
@dataclass
class Daemon:
    db: GroundDB
    client: SpaceRaceClient | None
    live: bool = False
    missions: list = field(default_factory=list)
    period_s: float = 1.0

    def check_alerts(self, since_seq: int) -> int:
        rows = self.db.conn.execute("SELECT seq, tick, severity, category, message FROM events WHERE seq > ?"
                                    " ORDER BY seq", (since_seq,)).fetchall()
        for r in rows:
            lvl = logging.WARNING if (r[2] or "").lower() in ("warning", "critical", "error") else logging.INFO
            log.log(lvl, "EVENT t=%s [%s/%s] %s", r[1], r[2], r[3], r[4])
            since_seq = max(since_seq, r[0])
        return since_seq

    def run(self, iterations: int | None = None) -> None:
        last_tick, alert_seq, n = None, int(self.db.get_meta("daemon_alert_seq", 0)), 0
        log.info("daemon starting (%s) missions=%s", "LIVE" if self.live else "DRY-RUN",
                 [m.name for m in self.missions])
        while iterations is None or n < iterations:
            n += 1
            w = build_world(self.db)
            alert_seq = self.check_alerts(alert_seq)
            self.db.set_meta("daemon_alert_seq", alert_seq)
            if w.tick != last_tick or iterations is not None:
                for m in self.missions:
                    out = m.tick(w)
                    log.debug("t=%s %s: %s", w.tick, m.name, out)
                last_tick = w.tick
                self.db.set_meta("daemon_heartbeat", {"tick": w.tick, "at": time.time(), "live": self.live})
            if iterations is None or n < iterations:
                time.sleep(self.period_s)
