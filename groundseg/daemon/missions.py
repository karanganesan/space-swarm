"""Multi-mission DB-persisted control framework and fleet scheduler.

Built on top of `groundseg.daemon.control` (`Dispatcher`, `FaultResponder`, `match_receipts`) and
`groundseg.daemon.world` (`WorldView`):

  * `BaseMission`: DB-persisted state machine (`meta['mission:<name>']` with `:dryrun` isolation),
    epoch-aware receipt reconciliation, store-and-forward `execute_tick` timeout extension so
    off-Earth AOS-queued commands never falsely time out, bounded retries, rate-limit deferral,
    and `preview(w)`.
  * `OrbitalTransferMission`: Lambert / Hohmann / Land-Anywhere transfers via `TransferPlanner`,
    optional origin refuel, `depart_tick - 1 - light_lag_ticks` + `high_gain_pass` gating,
    `launch_transit` dispatch, and arrival / `flight_playback` tracking.
  * `VehicleBuildMission`: `register_blueprint` or `design_parametric_vehicle`, `build_assembly`
    (with optional `packed`, `insured`, `use_local_fabrication`, `label`), plus FSW & `step_site`
    autonomy upload and binding.
  * `ProspectingMission` + `rank_geoscan_sites`: `sensor_suite` `scan_surface_swathe` grid surveys
    and weighted multi-criteria landing site ranking over persisted `geoscan_cells`.
  * `DockingAndDepotMission`: `dock_assemblies` (ensuring `albion-docking` FSW is bound first),
    `transfer_propellant`, `buy_depot_fuel`, and `deploy_kit` with pass-window gating.
  * `FleetScheduler`: runs `FaultResponder` + prioritized missions each tick inside `Daemon` while
    enforcing the server's 64 actions/tick and 4 surface launches/tick caps.
"""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any

from .. import actions as A
from ..astro.constants import BODIES
from ..astro.transfer import TransferPlanner, body_mu, hohmann
from ..db import GroundDB
from ..fsw import registry
from ..twin.vehicle import VehicleModel
from .control import (
    MAX_ACTIONS_PER_TICK,
    MAX_ATTEMPTS,
    MAX_SURFACE_LAUNCHES_PER_TICK,
    RECEIPT_TIMEOUT_TICKS,
    Dispatcher,
    FaultResponder,
    _brief,
    count_surface_launches,
    deferred_execute_tick,
    match_receipts,
)
from .world import AssemblyView, WorldView

log = logging.getLogger("groundseg.missions")


# --------------------------------------------------------------------------- base mission
class BaseMission:
    """DB-persisted mission state machine with store-and-forward light-lag receipt handling."""

    def __init__(
        self,
        name: str,
        steps: list[str],
        db: GroundDB,
        dispatcher: Dispatcher,
        catalog: dict | None = None,
    ):
        if len(steps) < 2:
            raise ValueError("steps must contain at least one active step and a terminal step")
        self.name = name
        self.steps = list(steps)
        self.db = db
        self.dx = dispatcher
        self.catalog = catalog or {}
        self.key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self.key) or {
            "step": self.steps[0],
            "attempt": 0,
            "history": [],
        }

    @property
    def is_done(self) -> bool:
        return self.state.get("step") == self.steps[-1]

    @property
    def is_halted(self) -> bool:
        return bool(self.state.get("halted"))

    def save(self) -> None:
        self.db.set_meta(self.key, self.state)

    def advance(self, note: str, to_step: str | None = None) -> None:
        cur = self.state["step"]
        self.state.setdefault("history", []).append({"step": cur, "note": note, "at": time.time()})
        if to_step is not None:
            nxt = to_step
        else:
            i = self.steps.index(cur)
            nxt = self.steps[min(i + 1, len(self.steps) - 1)]
        self.state.update(step=nxt, attempt=0, pending=None)
        log.info("mission %s: %s -> %s (%s)", self.name, cur, nxt, note)

    def plan(self, w: WorldView) -> tuple[str, Any]:
        """Override in subclasses: ('act', (intent, batch)) | ('done', note) | ('wait', reason) | ('halt', reason)."""
        raise NotImplementedError

    def on_confirmed(self, batch: list[dict], hits: list[dict], w: WorldView) -> bool:
        """Hook called after all receipts in a batch succeed. Return True to advance step, False to stay."""
        return True

    def _target_nodes_for_batch(self, batch: list[dict], w: WorldView) -> set[str]:
        nodes: set[str] = set()
        for a in batch:
            for k in ("node_id", "target_node"):
                if a.get(k):
                    nodes.add(str(a[k]))
            for k in ("assembly_id", "primary_assembly_id", "from_assembly_id", "spacecraft_id"):
                aid = a.get(k)
                if aid and aid in w.assemblies and w.assemblies[aid].node_id:
                    nodes.add(str(w.assemblies[aid].node_id))
        return nodes

    def _record_uploaded_programs(self, batch: list[dict], hits: list[dict]) -> None:
        for a, h in zip(batch, hits):
            if a.get("kind") in ("upload_flight_software", "upload_site_autonomy") and h.get("created_id"):
                try:
                    prog = registry.get(a["name"])
                    registry.mark_uploaded(self.db, prog.sha256, h["created_id"], h["tick"])
                except KeyError:
                    pass

    def preview(self, w: WorldView) -> list[dict]:
        """Simulate every remaining step against the current WorldView without mutating persisted state."""
        saved = json.loads(json.dumps(self.state))
        out = []
        try:
            start = self.steps.index(self.state["step"])
            for step in self.steps[start:-1]:
                self.state["step"] = step
                verdict, payload = self.plan(w)
                if verdict == "act":
                    out.append({"step": step, "verdict": verdict, "intent": payload[0], "actions": _brief(payload[1])})
                else:
                    out.append({"step": step, "verdict": verdict, "note": payload})
        finally:
            self.state = saved
        return out

    def status(self) -> dict[str, Any]:
        pend = self.state.get("pending")
        return {
            "name": self.name,
            "step": self.state.get("step"),
            "done": self.is_done,
            "halted": self.state.get("halted"),
            "attempt": self.state.get("attempt", 0),
            "pending_intent": pend.get("intent") if isinstance(pend, dict) else None,
            "deferred_execute_tick": pend.get("deferred_execute_tick") if isinstance(pend, dict) else None,
        }

    def tick(self, w: WorldView) -> str:
        st = self.state
        if st.get("halted"):
            return f"halted: {st['halted']}"
        if self.is_done:
            return "mission complete"

        pend = st.get("pending")
        if pend:
            batch: list[dict] = pend["batch"]
            if pend["status"] == "dry_run":
                return f"[dry-run] would wait for receipts of '{pend['intent']}'"

            claimed = set(st.get("claimed", []))
            confirmed_map: dict[str, dict] = pend.setdefault("confirmed", {})
            posted_tick = pend["tick"] or 0

            # Check `commands_queued` table for store-and-forward execution scheduling
            target_nodes = self._target_nodes_for_batch(batch, w)
            def_exec = deferred_execute_tick(
                self.db,
                posted_tick,
                epoch=w.stream_epoch,
                target_nodes=target_nodes or None,
            )
            if def_exec is not None:
                pend["deferred_execute_tick"] = max(int(pend.get("deferred_execute_tick") or 0), def_exec)

            # Match only actions not yet final-confirmed
            unmatched_indices = [i for i in range(len(batch)) if str(i) not in confirmed_map]
            unmatched_batch = [batch[i] for i in unmatched_indices]
            hits = match_receipts(self.db, unmatched_batch, posted_tick, claimed, epoch=w.stream_epoch)

            deferred_seen = False
            for idx, h in zip(unmatched_indices, hits):
                if h is None:
                    continue
                if h.get("deferred") and h.get("ok") is not False:
                    # Store-and-forward deferral receipt: extend timeout to execute_tick + RECEIPT_TIMEOUT_TICKS
                    deferred_seen = True
                    exec_t = h.get("execute_tick") or h.get("queued_for_pass_tick")
                    if exec_t is not None:
                        pend["deferred_execute_tick"] = max(int(pend.get("deferred_execute_tick") or 0), int(exec_t))
                else:
                    confirmed_map[str(idx)] = h

            st["claimed"] = sorted(claimed)[-500:]

            if len(confirmed_map) == len(batch):
                final_hits = [confirmed_map[str(i)] for i in range(len(batch))]
                bad = [h for h in final_hits if not h["ok"]]
                if bad:
                    st["attempt"] += 1
                    st["pending"] = None
                    note = "; ".join(h["summary"] for h in bad)
                    st.setdefault("history", []).append({"step": st["step"], "failed": note, "at": time.time()})
                    if st["attempt"] >= MAX_ATTEMPTS:
                        st["halted"] = f"{st['step']} failed {MAX_ATTEMPTS}x: {note}"
                    self.save()
                    return f"receipt failure: {note}"

                self._record_uploaded_programs(batch, final_hits)
                should_advance = self.on_confirmed(batch, final_hits, w)
                seq_str = ", ".join(str(h["seq"]) for h in final_hits)
                if should_advance:
                    self.advance(f"confirmed by receipts {seq_str}")
                else:
                    st["pending"] = None
                    st["attempt"] = 0
                    st.setdefault("history", []).append({
                        "step": st["step"],
                        "note": f"iteration confirmed by receipts {seq_str}",
                        "at": time.time(),
                    })
                self.save()
                return "confirmed"

            # Compute effective timeout reference tick incorporating store-and-forward execute_tick
            ref_tick = max(int(posted_tick), int(pend.get("deferred_execute_tick") or 0))
            if w.tick is not None and pend["tick"] is not None and w.tick - ref_tick > RECEIPT_TIMEOUT_TICKS:
                if not pend.get("resent"):
                    surf_n = count_surface_launches(batch, w, self.catalog or None)
                    _, status = self.dx.submit(
                        f"{self.name}:{st['step']}",
                        batch,
                        w.tick,
                        pend["intent"],
                        st["attempt"],
                        surface_launches=surf_n,
                    )
                    if status == "rate_limited":
                        self.save()
                        return "rate_limited (resend deferred)"
                    if status == "awaiting_approval":
                        self.save()
                        return "awaiting_approval (resend paused)"
                    pend["resent"] = True
                    pend["resent_tick"] = w.tick
                    self.save()
                    return f"no receipt after {RECEIPT_TIMEOUT_TICKS} ticks; resent same key ({status})"
                resent_ref = max(ref_tick, int(pend.get("resent_tick") or ref_tick))
                if w.tick - resent_ref > RECEIPT_TIMEOUT_TICKS:
                    st["halted"] = f"{st['step']}: no action_receipt after resend timeout"
                    self.save()
                    return st["halted"]

            if deferred_seen or pend.get("deferred_execute_tick"):
                self.save()
                return (
                    f"waiting for deferred execution at tick {pend.get('deferred_execute_tick')} "
                    f"('{pend['intent']}')"
                )
            self.save()
            return f"waiting for receipts of '{pend['intent']}'"

        verdict, payload = self.plan(w)
        if verdict == "done":
            self.advance(payload)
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

        if len(payload) == 3:
            intent, batch, est_usd = payload
            est_usd = float(est_usd or 0.0)
        else:
            intent, batch = payload
            est_usd = float(st.get("est_cost_usd") or 0.0)
        surf_n = count_surface_launches(batch, w, self.catalog or None)
        key, status = self.dx.submit(
            f"{self.name}:{st['step']}",
            batch,
            w.tick,
            intent,
            st["attempt"],
            surface_launches=surf_n,
            estimated_usd=est_usd,
        )
        if status == "rate_limited":
            return f"{intent}: rate_limited (deferred to next tick)"
        if status == "awaiting_approval":
            if st.get("last_wait") != f"awaiting_approval:{key}":
                log.warning(
                    "mission %s [%s] paused awaiting Navasini/Karan approval (key=%s)",
                    self.name,
                    st["step"],
                    key,
                )
                st["last_wait"] = f"awaiting_approval:{key}"
                self.save()
            return f"{intent}: awaiting_approval"
        if status in ("queued", "deduplicated", "dry_run", "ambiguous", "transport_error"):
            st["pending"] = {
                "key": key,
                "batch": batch,
                "intent": intent,
                "tick": w.tick,
                "status": status,
                "confirmed": {},
            }
        else:
            st["attempt"] += 1
            if st["attempt"] >= MAX_ATTEMPTS:
                st["halted"] = f"{st['step']}: request rejected {MAX_ATTEMPTS}x"
        self.save()
        return f"{intent}: {status}"


# --------------------------------------------------------------------------- OrbitalTransferMission
@dataclass
class OrbitalTransferConfig:
    assembly_id: str
    destination_node: str | None = None
    target_body: str | None = None
    target_lat_deg: float | None = None
    target_lon_deg: float | None = None
    transfer_mode: str = "lambert"
    window_ticks: int = 0
    depart_step: int = 1
    tof_hours: float | None = None
    depart_tick: int | None = None
    cargo: dict[str, float] | None = None
    kits: list[str] | None = None
    entry_fpa_deg: float | None = None
    refuel: bool = False
    fill_fraction: float = 1.0
    require_high_gain: bool = True
    max_dv_ms: float | None = None
    name: str | None = None


class OrbitalTransferMission(BaseMission):
    """Orbital, interplanetary, or Land-Anywhere transfer planned with `TransferPlanner`."""

    TRANSFER_STEPS = ["plan_transfer", "refuel", "launch", "in_transit", "done"]

    def __init__(self, cfg: OrbitalTransferConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict):
        target_label = cfg.destination_node or f"{cfg.target_body}_{cfg.target_lat_deg}_{cfg.target_lon_deg}"
        mname = cfg.name or f"transfer_{cfg.assembly_id}_{target_label}"
        super().__init__(mname, self.TRANSFER_STEPS, db, dispatcher, catalog)
        self.cfg = cfg
        self.planner = TransferPlanner(catalog)
        self.nodes = {n["id"]: n for n in catalog.get("nodes") or []}

    def _is_land_anywhere(self) -> bool:
        return (
            self.cfg.destination_node is None
            and self.cfg.target_body is not None
            and self.cfg.target_lat_deg is not None
            and self.cfg.target_lon_deg is not None
        )

    def _target_desc(self) -> str:
        if self._is_land_anywhere():
            return f"site:{self.cfg.target_body}:{self.cfg.target_lat_deg}:{self.cfg.target_lon_deg}"
        return str(self.cfg.destination_node)

    def _at_destination(self, asm: AssemblyView) -> bool:
        if asm.in_transit or not asm.node_id:
            return False
        if self.cfg.destination_node:
            return asm.node_id == self.cfg.destination_node
        if self._is_land_anywhere():
            return asm.node_id.startswith(f"site:{self.cfg.target_body}:")
        return False

    def _compute_transfer(self, from_node: str, now_tick: int) -> dict[str, Any] | None:
        if self.cfg.tof_hours is not None:
            dep = self.cfg.depart_tick if self.cfg.depart_tick is not None else now_tick + 1
            return {
                "from_node": from_node,
                "to_node": self._target_desc(),
                "depart_tick": int(dep),
                "tof_hours": float(self.cfg.tof_hours),
                "dv_total_ms": None,
                "frame": "manual",
            }
        plan_to = self.cfg.destination_node or self.cfg.target_body
        if not plan_to or plan_to not in self.nodes or from_node not in self.nodes:
            return None

        # Same-body orbit-to-surface descent (e.g. low_mars_orbit -> mars or llo_depot -> moon)
        c_from = self.planner.central(from_node)
        c_to = self.planner.central(plan_to)
        if c_from == c_to and self.nodes[plan_to].get("kind") == "surface" and self.nodes[from_node].get("kind") == "orbital":
            mu = body_mu(c_from)
            r_park = self.planner.parking_radius_km(from_node)
            r_body = BODIES[c_from][1] if c_from in BODIES else max(1.0, r_park * 0.85)
            tof_h, dv1, dv2 = hohmann(r_park, r_body, mu) if mu > 0 else (2.0, 0.0, 0.0)
            dep = self.cfg.depart_tick if self.cfg.depart_tick is not None else now_tick + 1
            return {
                "from_node": from_node,
                "to_node": self._target_desc(),
                "depart_tick": int(dep),
                "tof_hours": max(1.0, round(tof_h, 4)),
                "dv_total_ms": round(dv1 + dv2, 2),
                "frame": f"{c_from}-descent",
            }

        try:
            sol = self.planner.plan(
                from_node,
                plan_to,
                now_tick,
                window_ticks=self.cfg.window_ticks,
                depart_step=self.cfg.depart_step,
            )
        except (ValueError, ZeroDivisionError, KeyError):
            return None
        if sol is None:
            return None
        d = sol.as_dict()
        if self.cfg.depart_tick is not None:
            d["depart_tick"] = int(self.cfg.depart_tick)
        d["to_node"] = self._target_desc()
        return d

    def _build_launch_action(self, tof_hours: float) -> dict[str, Any]:
        if self._is_land_anywhere():
            action: dict[str, Any] = {
                "kind": "launch_transit",
                "assembly_id": self.cfg.assembly_id,
                "target_body": self.cfg.target_body,
                "target_lat_deg": round(float(self.cfg.target_lat_deg), 4),
                "target_lon_deg": round(float(self.cfg.target_lon_deg), 4),
                "tof_hours": round(float(tof_hours), 4),
            }
            if self.cfg.transfer_mode:
                action["transfer_mode"] = self.cfg.transfer_mode
            if self.cfg.cargo:
                action["cargo"] = self.cfg.cargo
            if self.cfg.kits:
                action["kits"] = self.cfg.kits
            if self.cfg.entry_fpa_deg is not None:
                action["entry_fpa_deg"] = self.cfg.entry_fpa_deg
            return action
        return A.launch_orbital(
            self.cfg.assembly_id,
            str(self.cfg.destination_node),
            tof_hours,
            transfer_mode=self.cfg.transfer_mode,
            cargo=self.cfg.cargo,
            kits=self.cfg.kits,
            entry_fpa_deg=self.cfg.entry_fpa_deg,
        )

    def on_confirmed(self, batch: list[dict], hits: list[dict], w: WorldView) -> bool:
        if self.state["step"] == "launch":
            self.state["launch_tick"] = w.tick or 0
            if hits and hits[0].get("created_id"):
                self.state["transit_id"] = hits[0]["created_id"]
        return True

    def plan(self, w: WorldView) -> tuple[str, Any]:
        step = self.state["step"]
        asm = w.assemblies.get(self.cfg.assembly_id)
        if asm is None:
            return "wait", f"assembly {self.cfg.assembly_id} not in world view"

        if step == "plan_transfer":
            if self._at_destination(asm):
                self.advance(f"already at {asm.node_id}", to_step="done")
                return "wait", "mission complete"
            if asm.in_transit:
                return "done", "assembly already in transit"
            if not asm.node_id:
                return "wait", "assembly origin node unknown"
            if not self.cfg.destination_node and not self._is_land_anywhere():
                return "halt", "neither destination_node nor Land-Anywhere coordinates specified"
            now_t = w.tick if w.tick is not None else 0
            sol = self._compute_transfer(asm.node_id, now_t)
            if sol is None:
                return "halt", f"no feasible transfer from {asm.node_id} to {self._target_desc()}"
            if self.cfg.max_dv_ms is not None and sol.get("dv_total_ms") is not None:
                if float(sol["dv_total_ms"]) > self.cfg.max_dv_ms:
                    return "halt", f"transfer dv {sol['dv_total_ms']:.0f} m/s exceeds max {self.cfg.max_dv_ms:.0f} m/s"
            self.state["transfer"] = sol
            return "done", (
                f"planned {asm.node_id} -> {self._target_desc()} depart={sol['depart_tick']} "
                f"tof={sol['tof_hours']:.2f}h"
            )

        if step == "refuel":
            if not self.cfg.refuel or asm.in_transit:
                return "done", "origin refuel skipped"
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            if not bp:
                return "wait", "blueprint unknown for refuel"
            veh = VehicleModel.from_blueprint(bp)
            need = veh.propellant_order(self.cfg.fill_fraction)
            inv = w.node_inventory(asm.node_id or "")
            load: dict[str, float] = {}
            for c, t in need.items():
                deficit = max(0.0, t - asm.tanks_t.get(c, 0.0))
                avail = inv.get(c, 0.0)
                if deficit > 0.01 and avail > 0.01:
                    load[c] = round(min(deficit, avail), 3)
                elif deficit > 0.01:
                    return "wait", f"insufficient {c} at {asm.node_id} (need {deficit:.2f}t, have {avail:.2f}t)"
            if not load:
                return "done", "tanks already at target fill"
            if self.cfg.require_high_gain and asm.node_id and not w.is_high_gain(asm.node_id):
                return "wait", f"waiting for high_gain_pass at {asm.node_id} to refuel"
            return "act", (f"refuel {self.cfg.assembly_id} at {asm.node_id}", [A.refuel(self.cfg.assembly_id, **load)])

        if step == "launch":
            if asm.in_transit:
                return "done", "already in transit"
            if w.stale and self.dx.live:
                return "wait", "stream ingest stale"
            sol = self.state.get("transfer")
            if not sol:
                sol = self._compute_transfer(asm.node_id or "", w.tick or 0)
                if not sol:
                    return "halt", "transfer plan missing"
                self.state["transfer"] = sol

            node = asm.node_id or ""
            lag = w.light_lag_ticks(node) if node else 0
            depart_tick = int(sol["depart_tick"])
            # If window passed while waiting for refuel/pass and departure was not pinned, recompute from now
            if w.tick is not None and self.cfg.depart_tick is None and self.cfg.tof_hours is None and w.tick > depart_tick:
                recomputed = self._compute_transfer(node, w.tick)
                if recomputed:
                    sol = recomputed
                    self.state["transfer"] = sol
                    depart_tick = int(sol["depart_tick"])

            send_tick = depart_tick - 1 - lag
            if w.tick is not None and w.tick < send_tick:
                return "wait", f"waiting for departure window (t={w.tick} < send_tick={send_tick}, depart={depart_tick}, lag={lag})"
            if self.cfg.require_high_gain and node and not w.is_high_gain(node):
                return "wait", f"waiting for high_gain_pass at {node} (next pass {w.next_pass_tick(node)})"

            action = self._build_launch_action(float(sol["tof_hours"]))
            return "act", (
                f"launch {self.cfg.assembly_id} -> {self._target_desc()} (tof={sol['tof_hours']:.2f}h)",
                [action],
            )

        if step == "in_transit":
            launch_t = int(self.state.get("launch_tick") or 0)
            row = self.db.conn.execute(
                "SELECT phase, outcome, diagnostic, to_node FROM flights"
                " WHERE assembly_id=? AND tick >= ? ORDER BY tick DESC LIMIT 1",
                (self.cfg.assembly_id, launch_t),
            ).fetchone()
            if row:
                phase, outcome, diag, to_node = row[0], row[1], row[2], row[3]
                if outcome != "success":
                    return "halt", f"transit {phase} {outcome}: {diag}"
                if not asm.in_transit or self._at_destination(asm):
                    return "done", f"arrived at {asm.node_id or to_node} ({phase}: {diag})"
            if self._at_destination(asm):
                return "done", f"arrived at {asm.node_id}"
            return "wait", f"in transit to {self._target_desc()}"

        return "wait", "mission complete"


# --------------------------------------------------------------------------- VehicleBuildMission
@dataclass
class VehicleBuildConfig:
    blueprint_name: str
    node_id: str
    blueprint_spec: dict[str, Any]
    label: str | None = None
    packed: bool = False
    insured: bool = False
    use_local_fabrication: bool = False
    flight_programs: list[str] = field(default_factory=list)
    site_autonomy_program: str | None = None
    allow_unqualified: bool = False
    name: str | None = None


class VehicleBuildMission(BaseMission):
    """Register/design blueprint -> build assembly -> upload & bind FSW and/or site autonomy."""

    BUILD_STEPS = ["register_blueprint", "build_assembly", "upload_software", "bind_software", "done"]
    _PARAMETRIC_KEYS = frozenset({
        "stages",
        "fairing",
        "heatshield",
        "solar_area_m2",
        "radiator_area_m2",
        "cargo_capacity_t",
        "vacuum_only",
    })

    def __init__(self, cfg: VehicleBuildConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict | None = None):
        mname = cfg.name or f"build_{cfg.label or cfg.blueprint_name}"
        super().__init__(mname, self.BUILD_STEPS, db, dispatcher, catalog)
        self.cfg = cfg

    def _find_blueprint_id(self, w: WorldView) -> str | None:
        if self.state.get("blueprint_id"):
            return str(self.state["blueprint_id"])
        if self.cfg.blueprint_name in w.blueprints:
            return self.cfg.blueprint_name
        for bp_id, bp in w.blueprints.items():
            if isinstance(bp, dict) and bp.get("name") == self.cfg.blueprint_name:
                return str(bp_id)
        return None

    def _blueprint_action(self) -> dict[str, Any]:
        spec = dict(self.cfg.blueprint_spec)
        kind = spec.get("kind")
        if not kind:
            kind = "design_parametric_vehicle" if (set(spec) & self._PARAMETRIC_KEYS) else "register_blueprint"
        action: dict[str, Any] = {"kind": kind, "name": self.cfg.blueprint_name}
        for k, v in spec.items():
            if k not in ("kind", "name") and v is not None:
                action[k] = v
        return action

    def _configured_programs(self) -> list[str]:
        progs = list(self.cfg.flight_programs)
        if self.cfg.site_autonomy_program:
            progs.append(self.cfg.site_autonomy_program)
        return progs

    def on_confirmed(self, batch: list[dict], hits: list[dict], w: WorldView) -> bool:
        for a, h in zip(batch, hits):
            k = a.get("kind")
            cid = h.get("created_id")
            if k in ("register_blueprint", "design_parametric_vehicle") and cid:
                self.state["blueprint_id"] = cid
            elif k == "build_assembly" and cid:
                if self.cfg.packed:
                    self.state["created_kit_id"] = cid
                else:
                    self.state["created_assembly_id"] = cid
        return True

    def plan(self, w: WorldView) -> tuple[str, Any]:
        step = self.state["step"]

        if step == "register_blueprint":
            bp_id = self._find_blueprint_id(w)
            if bp_id:
                self.state["blueprint_id"] = bp_id
                return "done", f"blueprint {bp_id} already registered"
            action = self._blueprint_action()
            return "act", (f"register blueprint {self.cfg.blueprint_name}", [action])

        if step == "build_assembly":
            if self.cfg.packed and self.state.get("created_kit_id"):
                return "done", f"kit {self.state['created_kit_id']} already built"
            if not self.cfg.packed and self.state.get("created_assembly_id"):
                return "done", f"assembly {self.state['created_assembly_id']} already built"
            bp_id = self._find_blueprint_id(w) or self.cfg.blueprint_name
            action: dict[str, Any] = {
                "kind": "build_assembly",
                "blueprint_id": bp_id,
                "node_id": self.cfg.node_id,
            }
            if self.cfg.label is not None:
                action["label"] = self.cfg.label
            if self.cfg.packed:
                action["packed"] = True
            if self.cfg.insured:
                action["insured"] = True
            if self.cfg.use_local_fabrication:
                action["use_local_fabrication"] = True
            return "act", (f"build {self.cfg.label or self.cfg.blueprint_name} at {self.cfg.node_id}", [action])

        if step == "upload_software":
            prog_names = self._configured_programs()
            if self.cfg.packed or not prog_names:
                return "done", "no onboard software to upload"
            batch: list[dict] = []
            for pname in prog_names:
                prog = registry.get(pname)
                if not prog.lint().ok:
                    return "halt", f"{prog.version_name} fails VM lint"
                registry.record(self.db, prog)
                store = w.site_autonomy_programs if prog.kind == "site" else w.flight_software
                if registry.uploaded_id(self.db, prog) or prog.version_name in json.dumps(store):
                    continue
                batch.append(prog.upload_action())
            if not batch:
                return "done", "all configured software already uploaded"
            return "act", (f"upload {len(batch)} software program(s)", batch)

        if step == "bind_software":
            prog_names = self._configured_programs()
            if self.cfg.packed or not prog_names:
                return "done", "no onboard software to bind"
            aid = self.state.get("created_assembly_id")
            if not aid and self.cfg.label:
                for a in w.assemblies.values():
                    if a.label == self.cfg.label and a.node_id == self.cfg.node_id:
                        aid = a.assembly_id
                        self.state["created_assembly_id"] = aid
                        break
            if not aid:
                return "wait", "waiting for created assembly_id"
            asm = w.assemblies.get(aid)
            batch = []
            for pname in prog_names:
                prog = registry.get(pname)
                if not prog.qualified and not self.cfg.allow_unqualified:
                    return "wait", f"{prog.version_name} is not qualified - refusing to bind"
                pid = registry.uploaded_id(self.db, prog) or prog.version_name
                if asm is not None:
                    if prog.kind == "site":
                        cur_bound = asm.site_autonomy_program_id
                    else:
                        cur_bound = (asm.flight_programs or {}).get(prog.phase or "")
                    if cur_bound and (cur_bound == pid or prog.version_name in str(cur_bound)):
                        continue
                batch.append(prog.bind_action(aid, pid))
            if not batch:
                return "done", f"all configured software already bound to {aid}"
            return "act", (f"bind {len(batch)} program(s) to {aid}", batch)

        return "wait", "mission complete"


# --------------------------------------------------------------------------- ProspectingMission + geoscan ranker
def rank_geoscan_sites(
    db: GroundDB,
    body_id: str,
    target_commodities: dict[str, float] | list[str] | None = None,
    *,
    max_slope_deg: float = 25.0,
    max_boulder_hazard: float = 1.0,
    min_sun_mask: float = 0.0,
    require_co2: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Score persisted `geoscan_cells` for `body_id` by mineral grade, low slope, low boulders, and high sunlight."""
    rows = db.conn.execute(
        "SELECT lat_deg, lon_deg, scanned_tick, noise_sigma, grades, terrain_slope_deg,"
        " boulder_hazard, horizon_sun_mask, co2_atm_available"
        " FROM geoscan_cells WHERE body_id=? ORDER BY scanned_tick DESC",
        (body_id,),
    ).fetchall()

    # Keep freshest scan per (lat_deg, lon_deg)
    latest_by_cell: dict[tuple[float, float], Any] = {}
    for r in rows:
        key = (round(float(r[0]), 4), round(float(r[1]), 4))
        if key not in latest_by_cell:
            latest_by_cell[key] = r

    weights: dict[str, float] | None
    if target_commodities is None:
        weights = None
    elif isinstance(target_commodities, dict):
        weights = {str(k): float(v) for k, v in target_commodities.items()}
    else:
        weights = {str(c): 1.0 for c in target_commodities}

    ranked: list[dict[str, Any]] = []
    for r in latest_by_cell.values():
        lat, lon, scanned_tick = float(r[0]), float(r[1]), int(r[2])
        noise_sigma = float(r[3]) if r[3] is not None else 0.0
        grades = json.loads(r[4]) if r[4] else {}
        slope = float(r[5]) if r[5] is not None else 0.0
        boulder = float(r[6]) if r[6] is not None else 0.0
        sun_mask = float(r[7]) if r[7] is not None else 0.5
        co2 = bool(r[8]) if r[8] is not None else False

        if slope > max_slope_deg:
            continue
        if boulder > max_boulder_hazard:
            continue
        if sun_mask < min_sun_mask:
            continue
        if require_co2 and not co2:
            continue

        if weights is None:
            grade_score = sum(float(v) for v in grades.values() if isinstance(v, (int, float)))
        else:
            grade_score = sum(float(grades.get(c, 0.0)) * wt for c, wt in weights.items())

        slope_factor = max(0.0, 1.0 - slope / max(max_slope_deg, 1.0))
        boulder_factor = max(0.0, 1.0 - min(1.0, max(0.0, boulder)))
        sun_factor = max(0.0, min(1.0, sun_mask))
        noise_factor = 1.0 / (1.0 + max(0.0, noise_sigma))

        site_quality = 0.40 * slope_factor + 0.30 * boulder_factor + 0.30 * sun_factor
        score = (grade_score * (0.50 + 0.50 * site_quality) + 0.10 * site_quality) * noise_factor

        ranked.append({
            "body_id": body_id,
            "lat_deg": lat,
            "lon_deg": lon,
            "scanned_tick": scanned_tick,
            "score": round(score, 6),
            "grade_score": round(grade_score, 6),
            "grades": grades,
            "terrain_slope_deg": slope,
            "boulder_hazard": boulder,
            "horizon_sun_mask": sun_mask,
            "co2_atm_available": co2,
            "noise_sigma": noise_sigma,
        })

    ranked.sort(key=lambda x: (-x["score"], x["terrain_slope_deg"], x["boulder_hazard"]))
    return ranked[:limit]


@dataclass
class ProspectingConfig:
    assembly_id: str
    body_id: str
    targets: list[tuple[float, float] | dict[str, float]] = field(default_factory=list)
    radius_deg: float = 12.0
    target_commodities: dict[str, float] | list[str] | None = None
    max_slope_deg: float = 25.0
    require_high_gain: bool = True
    name: str | None = None


class ProspectingMission(BaseMission):
    """Orchestrates `scan_surface_swathe` grids from a `sensor_suite` orbiter and ranks landing sites."""

    PROSPECT_STEPS = ["scan_grid", "rank_sites", "done"]

    def __init__(self, cfg: ProspectingConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict | None = None):
        mname = cfg.name or f"prospect_{cfg.body_id}_{cfg.assembly_id}"
        super().__init__(mname, self.PROSPECT_STEPS, db, dispatcher, catalog)
        self.cfg = cfg
        self._targets = self._normalize_targets(cfg.targets, cfg.radius_deg)

    @staticmethod
    def _normalize_targets(
        targets: list[tuple[float, float] | dict[str, float]],
        default_radius: float,
    ) -> list[dict[str, float]]:
        if not targets:
            # Default polar + mid-latitude survey grid
            targets = [(-85.0, 0.0), (-85.0, 180.0), (0.0, 0.0), (0.0, 90.0)]
        out: list[dict[str, float]] = []
        for t in targets:
            if isinstance(t, dict):
                out.append({
                    "lat_deg": float(t.get("lat_deg", t.get("lat", 0.0))),
                    "lon_deg": float(t.get("lon_deg", t.get("lon", 0.0))),
                    "radius_deg": float(t.get("radius_deg", default_radius)),
                })
            else:
                out.append({
                    "lat_deg": float(t[0]),
                    "lon_deg": float(t[1]),
                    "radius_deg": float(default_radius),
                })
        return out

    def on_confirmed(self, batch: list[dict], hits: list[dict], w: WorldView) -> bool:
        if self.state["step"] == "scan_grid":
            idx = int(self.state.get("target_index", 0)) + 1
            self.state["target_index"] = idx
            return idx >= len(self._targets)
        return True

    def best_sites(self, limit: int = 5) -> list[dict[str, Any]]:
        return rank_geoscan_sites(
            self.db,
            self.cfg.body_id,
            self.cfg.target_commodities,
            max_slope_deg=self.cfg.max_slope_deg,
            limit=limit,
        )

    def plan(self, w: WorldView) -> tuple[str, Any]:
        step = self.state["step"]

        if step == "scan_grid":
            asm = w.assemblies.get(self.cfg.assembly_id)
            if asm is None:
                return "wait", f"orbiter {self.cfg.assembly_id} not in world view"
            if asm.in_transit:
                return "wait", f"orbiter {self.cfg.assembly_id} is in transit"
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            if bp is not None:
                has_sensor = "sensor_suite" in (bp.get("modules") or []) or float(bp.get("sensor_power") or 0.0) > 0.0
                if not has_sensor:
                    return "halt", f"assembly {self.cfg.assembly_id} lacks a sensor_suite"

            idx = int(self.state.get("target_index", 0))
            if idx >= len(self._targets):
                return "done", f"completed {len(self._targets)} swathes over {self.cfg.body_id}"

            if self.cfg.require_high_gain and asm.node_id and not w.is_high_gain(asm.node_id):
                return "wait", f"waiting for high_gain_pass at {asm.node_id} (next pass {w.next_pass_tick(asm.node_id)})"

            tgt = self._targets[idx]
            rad = max(2.0, min(25.0, float(tgt["radius_deg"])))
            action = {
                "kind": "scan_surface_swathe",
                "assembly_id": self.cfg.assembly_id,
                "body_id": self.cfg.body_id,
                "center_lat_deg": round(tgt["lat_deg"], 4),
                "center_lon_deg": round(tgt["lon_deg"], 4),
                "radius_deg": round(rad, 3),
            }
            return "act", (
                f"scan {self.cfg.body_id} swathe {idx + 1}/{len(self._targets)} "
                f"({tgt['lat_deg']:.1f}, {tgt['lon_deg']:.1f})",
                [action],
            )

        if step == "rank_sites":
            sites = rank_geoscan_sites(
                self.db,
                self.cfg.body_id,
                self.cfg.target_commodities,
                max_slope_deg=self.cfg.max_slope_deg,
                limit=10,
            )
            self.state["ranked_sites"] = sites
            self.state["best_site"] = sites[0] if sites else None
            return "done", f"ranked {len(sites)} candidate sites on {self.cfg.body_id}"

        return "wait", "mission complete"


# --------------------------------------------------------------------------- DockingAndDepotMission
@dataclass
class DockingAndDepotConfig:
    operation: str  # dock | transfer_propellant | buy_depot_fuel | deploy_kit
    node_id: str | None = None
    # dock
    primary_assembly_id: str | None = None
    secondary_assembly_id: str | None = None
    docking_program: str = "albion-docking"
    allow_unqualified: bool = False
    # transfer_propellant
    from_assembly_id: str | None = None
    to_assembly_id: str | None = None
    to_company_id: str | None = None
    propellant: dict[str, float] = field(default_factory=dict)
    # buy_depot_fuel
    spacecraft_id: str | None = None
    depot_assembly_id: str | None = None
    max_unit_price: float = 0.0
    # deploy_kit
    kit_id: str | None = None
    label: str | None = None
    # common
    require_high_gain: bool = True
    name: str | None = None


class DockingAndDepotMission(BaseMission):
    """Orbital docking (with FSW bind prerequisite), ship-to-ship transfer, depot buy, or kit deploy."""

    OPS_STEPS = ["prepare", "execute", "verify", "done"]
    VALID_OPS = frozenset({"dock", "transfer_propellant", "buy_depot_fuel", "deploy_kit"})

    def __init__(self, cfg: DockingAndDepotConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict | None = None):
        if cfg.operation not in self.VALID_OPS:
            raise ValueError(f"unsupported operation {cfg.operation!r}; expected one of {sorted(self.VALID_OPS)}")
        subject = (
            cfg.primary_assembly_id
            or cfg.from_assembly_id
            or cfg.spacecraft_id
            or cfg.kit_id
            or "op"
        )
        mname = cfg.name or f"{cfg.operation}_{subject}"
        super().__init__(mname, self.OPS_STEPS, db, dispatcher, catalog)
        self.cfg = cfg

    def _resolve_node(self, w: WorldView) -> str | None:
        if self.cfg.node_id:
            return self.cfg.node_id
        for aid in (self.cfg.primary_assembly_id, self.cfg.from_assembly_id, self.cfg.spacecraft_id):
            if aid and aid in w.assemblies and w.assemblies[aid].node_id:
                return w.assemblies[aid].node_id
        if self.cfg.kit_id:
            kit = w.payload_kits.get(self.cfg.kit_id)
            if isinstance(kit, dict) and kit.get("node_id"):
                return str(kit["node_id"])
            for k in w.payload_kits.values():
                if isinstance(k, dict) and k.get("label") == self.cfg.kit_id and k.get("node_id"):
                    return str(k["node_id"])
        return None

    def _pass_gate(self, w: WorldView) -> str | None:
        node = self._resolve_node(w)
        if self.cfg.require_high_gain and node and not w.is_high_gain(node):
            return f"waiting for high_gain_pass at {node} (next pass {w.next_pass_tick(node)})"
        return None

    def on_confirmed(self, batch: list[dict], hits: list[dict], w: WorldView) -> bool:
        step = self.state["step"]
        if step == "prepare" and batch and batch[0].get("kind") == "upload_flight_software":
            # Stay in `prepare` so next tick binds the newly uploaded `gnc-*` program ID
            return False
        if step == "execute":
            self.state["executed_tick"] = w.tick or 0
            if self.cfg.operation == "deploy_kit" and hits and hits[0].get("created_id"):
                self.state["deployed_assembly_id"] = hits[0]["created_id"]
        return True

    def plan(self, w: WorldView) -> tuple[str, Any]:
        step = self.state["step"]
        op = self.cfg.operation

        if step == "prepare":
            if op == "dock":
                if not self.cfg.primary_assembly_id or not self.cfg.secondary_assembly_id:
                    return "halt", "dock requires primary_assembly_id and secondary_assembly_id"
                p = w.assemblies.get(self.cfg.primary_assembly_id)
                s = w.assemblies.get(self.cfg.secondary_assembly_id)
                if p is None or s is None:
                    return "wait", "waiting for primary and secondary assemblies in world view"
                if p.in_transit or s.in_transit:
                    return "wait", "cannot dock while an assembly is in transit"
                if p.node_id != s.node_id:
                    return "wait", f"assemblies not co-located ({p.node_id} vs {s.node_id})"

                prog = registry.get(self.cfg.docking_program)
                if not prog.lint().ok:
                    return "halt", f"{prog.version_name} fails VM lint"
                registry.record(self.db, prog)
                if not prog.qualified and not self.cfg.allow_unqualified:
                    return "wait", f"{prog.version_name} is not qualified - refusing to bind orbital_docking"

                pid = registry.uploaded_id(self.db, prog)
                if not pid and prog.version_name in json.dumps(w.flight_software):
                    pid = prog.version_name
                bound = (p.flight_programs or {}).get("orbital_docking")
                if bound and ((pid and bound == pid) or prog.version_name in str(bound)):
                    return "done", "orbital_docking software already bound"
                if not pid:
                    return "act", (f"upload {prog.version_name}", [prog.upload_action()])
                gate = self._pass_gate(w)
                if gate:
                    return "wait", gate
                return "act", (
                    f"bind {prog.version_name} to {p.assembly_id}",
                    [prog.bind_action(p.assembly_id, pid)],
                )

            if op == "transfer_propellant":
                if not self.cfg.from_assembly_id or not self.cfg.to_assembly_id:
                    return "halt", "transfer_propellant requires from_assembly_id and to_assembly_id"
                src = w.assemblies.get(self.cfg.from_assembly_id)
                if src is None:
                    return "wait", f"assembly {self.cfg.from_assembly_id} not in world view"
                if src.in_transit:
                    return "wait", f"assembly {self.cfg.from_assembly_id} is in transit"
                if not self.cfg.to_company_id:
                    dst = w.assemblies.get(self.cfg.to_assembly_id)
                    if dst is None:
                        return "wait", f"assembly {self.cfg.to_assembly_id} not in world view"
                    if dst.in_transit or dst.node_id != src.node_id:
                        return "wait", f"target {self.cfg.to_assembly_id} not idle at {src.node_id}"
                if not any(v > 0 for v in self.cfg.propellant.values()):
                    return "halt", "transfer_propellant requires positive propellant amounts"
                return "done", "transfer_propellant preconditions met"

            if op == "buy_depot_fuel":
                if not self.cfg.spacecraft_id or not self.cfg.depot_assembly_id:
                    return "halt", "buy_depot_fuel requires spacecraft_id and depot_assembly_id"
                sc = w.assemblies.get(self.cfg.spacecraft_id)
                if sc is None:
                    return "wait", f"spacecraft {self.cfg.spacecraft_id} not in world view"
                if sc.in_transit:
                    return "wait", f"spacecraft {self.cfg.spacecraft_id} is in transit"
                if not self.cfg.propellant or self.cfg.max_unit_price <= 0:
                    return "halt", "buy_depot_fuel requires propellant and positive max_unit_price"
                return "done", "buy_depot_fuel preconditions met"

            if op == "deploy_kit":
                if not self.cfg.kit_id:
                    return "halt", "deploy_kit requires kit_id"
                return "done", "deploy_kit preconditions met"

        if step == "execute":
            gate = self._pass_gate(w)
            if gate:
                return "wait", gate

            if op == "dock":
                action = {
                    "kind": "dock_assemblies",
                    "primary_assembly_id": self.cfg.primary_assembly_id,
                    "secondary_assembly_id": self.cfg.secondary_assembly_id,
                }
                return "act", (
                    f"dock {self.cfg.secondary_assembly_id} -> {self.cfg.primary_assembly_id}",
                    [action],
                )

            if op == "transfer_propellant":
                action = {
                    "kind": "transfer_propellant",
                    "from_assembly_id": self.cfg.from_assembly_id,
                    "to_assembly_id": self.cfg.to_assembly_id,
                }
                if self.cfg.to_company_id:
                    action["to_company_id"] = self.cfg.to_company_id
                for k, v in self.cfg.propellant.items():
                    if v and v > 0:
                        field_name = k if k.endswith("_tonnes") else f"{k}_tonnes"
                        action[field_name] = round(float(v), 4)
                return "act", (
                    f"transfer propellant {self.cfg.from_assembly_id} -> {self.cfg.to_assembly_id}",
                    [action],
                )

            if op == "buy_depot_fuel":
                prop_payload = {k: round(float(v), 4) for k, v in self.cfg.propellant.items() if v and v > 0}
                action = {
                    "kind": "buy_depot_fuel",
                    "spacecraft_id": self.cfg.spacecraft_id,
                    "depot_assembly_id": self.cfg.depot_assembly_id,
                    "propellant": prop_payload,
                    "max_unit_price": float(self.cfg.max_unit_price),
                }
                return "act", (
                    f"buy depot fuel for {self.cfg.spacecraft_id} from {self.cfg.depot_assembly_id}",
                    [action],
                )

            if op == "deploy_kit":
                action = {"kind": "deploy_kit", "kit_id": self.cfg.kit_id}
                if self.cfg.label is not None:
                    action["label"] = self.cfg.label
                return "act", (f"deploy kit {self.cfg.kit_id}", [action])

        if step == "verify":
            if op == "dock":
                p = w.assemblies.get(self.cfg.primary_assembly_id or "")
                if p and self.cfg.secondary_assembly_id in (p.docked_children or []):
                    return "done", f"docked {self.cfg.secondary_assembly_id} to {p.assembly_id}"
                exec_t = int(self.state.get("executed_tick") or 0)
                row = self.db.conn.execute(
                    "SELECT outcome, diagnostic FROM flights"
                    " WHERE phase='orbital_docking' AND assembly_id IN (?, ?) AND tick >= ?"
                    " ORDER BY tick DESC LIMIT 1",
                    (self.cfg.primary_assembly_id, self.cfg.secondary_assembly_id, exec_t),
                ).fetchone()
                if row:
                    if row[0] == "success":
                        return "done", f"orbital docking succeeded: {row[1]}"
                    return "halt", f"orbital docking {row[0]}: {row[1]}"
                return "wait", "awaiting orbital_docking playback or docked_children confirmation"
            return "done", f"{op} verified"

        return "wait", "mission complete"


# --------------------------------------------------------------------------- FleetScheduler
class FleetScheduler:
    """Runs FaultResponder + prioritized missions each tick while enforcing per-tick server caps."""

    name = "fleet_scheduler"

    def __init__(
        self,
        dispatcher: Dispatcher,
        missions: list[tuple[int, Any] | Any] | None = None,
        *,
        fault_responder: FaultResponder | None = None,
        max_actions_per_tick: int = MAX_ACTIONS_PER_TICK,
        max_surface_launches_per_tick: int = MAX_SURFACE_LAUNCHES_PER_TICK,
    ):
        self.dx = dispatcher
        self.dx.max_actions_per_tick = min(self.dx.max_actions_per_tick, max_actions_per_tick)
        self.dx.max_surface_launches_per_tick = min(
            self.dx.max_surface_launches_per_tick, max_surface_launches_per_tick
        )
        self.fault_responder = fault_responder
        self._seq = 0
        self._entries: list[tuple[int, int, Any]] = []
        self._last_results: dict[str, str] = {}
        for item in missions or []:
            if isinstance(item, tuple) and len(item) == 2:
                self.add_mission(item[1], priority=int(item[0]))
            else:
                self.add_mission(item, priority=50)

    def add_mission(self, mission: Any, priority: int = 50) -> None:
        self._seq += 1
        self._entries.append((int(priority), self._seq, mission))

    def remove_mission(self, name: str) -> bool:
        before = len(self._entries)
        self._entries = [e for e in self._entries if getattr(e[2], "name", None) != name]
        return len(self._entries) < before

    def _ordered_missions(self) -> list[tuple[int, int, Any]]:
        return sorted(self._entries, key=lambda e: (e[0], e[1]))

    def remaining_budget(self, tick: int | None) -> dict[str, int]:
        rem_a, rem_l = self.dx.remaining_budget(tick)
        return {
            "actions": rem_a,
            "surface_launches": rem_l,
            "max_actions": self.dx.max_actions_per_tick,
            "max_surface_launches": self.dx.max_surface_launches_per_tick,
        }

    def tick(self, w: WorldView) -> dict[str, str]:
        results: dict[str, str] = {}
        if self.fault_responder is not None:
            results[self.fault_responder.name] = self.fault_responder.tick(w)
        for _, _, m in self._ordered_missions():
            results[m.name] = m.tick(w)
        self._last_results = results
        return results

    def fleet_status(self, w: WorldView) -> dict[str, Any]:
        missions_out = []
        for prio, _, m in self._ordered_missions():
            st = getattr(m, "state", None) or {}
            done = m.is_done if hasattr(m, "is_done") else (st.get("step") == "done")
            missions_out.append({
                "name": m.name,
                "priority": prio,
                "step": st.get("step"),
                "done": bool(done),
                "halted": st.get("halted"),
                "pending": bool(st.get("pending")),
            })
        return {
            "tick": w.tick,
            "stream_epoch": w.stream_epoch,
            "cash": w.cash,
            "budget": self.remaining_budget(w.tick),
            "assemblies": {
                "total": len(w.assemblies),
                "in_transit": sum(1 for a in w.assemblies.values() if a.in_transit),
                "faulted": [a.assembly_id for a in w.assemblies.values() if a.has_fault or a.active_fault is not None],
                "overheating": [
                    a.assembly_id for a in w.assemblies.values()
                    if a.bus_temp_k is not None and a.bus_temp_k > 370.0
                ],
                "low_health": [
                    a.assembly_id for a in w.assemblies.values()
                    if a.health is not None and a.health < 0.85
                ],
            },
            "fault_responder": self.fault_responder.status(w) if self.fault_responder else None,
            "missions": missions_out,
            "last_tick_results": dict(self._last_results),
        }
