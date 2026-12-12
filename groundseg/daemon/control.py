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

import inspect
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .. import actions as A
from ..approval import ApprovalGate, ApprovalGrant, HumanApprovalRequired, classify_batch, verify_grant
from ..astro.azimuth import solve_azimuth
from ..client import AmbiguousTransportError, ApiError, SpaceRaceClient
from ..config import ROOT
from ..db import GroundDB
from ..fsw import registry
from ..twin.vehicle import VehicleModel
from .world import AssemblyView, WorldView, build_world, receipts_after

log = logging.getLogger("groundseg.daemon")

RECEIPT_TIMEOUT_TICKS = 6
MAX_ATTEMPTS = 3
MAX_ACTIONS_PER_TICK = 64
MAX_SURFACE_LAUNCHES_PER_TICK = 4

CHEMICAL_PROPELLANTS = frozenset({"lox", "lh2", "rp1", "lch4"})
PROPELLANT_COMMODITIES = frozenset({"lox", "lh2", "rp1", "lch4", "xenon"})
MANUFACTURING_COMMODITIES = frozenset({"avionics", "metals", "silicon", "structural_parts"})
# Earth valuation marks also cover raw ores and returned exports. They are
# not offers. At t3113-3117 the server rejected refined_rare but filled every
# other item in those same batches. Keep unverified inputs out of NPC buys.
EARTH_SPOT_INPUTS = PROPELLANT_COMMODITIES | MANUFACTURING_COMMODITIES
AMM_K_CHEMICAL = 0.00026
AMM_K_OTHER = 0.0052

INDUSTRIAL_MODULES = frozenset({
    "extractor",
    "processor",
    "fabricator",
    "shipyard_core",
    "mass_driver",
    "power_beamer",
    "compute_cluster",
    "solar_power_transmitter",
})
INDUSTRIAL_FRAMES = frozenset({"frame_static", "frame_mobile", "frame_shipyard"})


def load_catalog() -> dict:
    return json.loads((ROOT / "spacerace-docs" / "catalog.json").read_text())


# --------------------------------------------------------------------------- spot pricing (AMM + spaceport)
def estimate_spot_unit_price(catalog: dict, node: str | None, commodity: str, qty_t: float = 0.0) -> float:
    """Effective Earth spot buy unit price ($/t) including spread, spaceport multiplier, and AMM slippage.

    Continuous path-independent exponential AMM impact (/docs/physics §6):
      P(x) = ask * exp(k * x),  integral_0^q P(x) dx / q = ask * (exp(k * q) - 1) / (k * q)
    with k = 0.00026 for chemical propellants (lox, lh2, rp1, lch4) and k = 0.0052 for xenon/metals/parts.
    """
    hubs = catalog.get("spot_prices_by_hub") or {}
    ports = {p["id"]: p for p in catalog.get("earth_spaceports") or []}
    if node and node in hubs and commodity in hubs[node]:
        mid = float(hubs[node][commodity])
    else:
        base_hub = catalog.get("spot_prices_earth") or hubs.get("earth") or {}
        mid = float(base_hub.get(commodity, 0.0))
        port = ports.get(node or "")
        if port:
            if commodity in PROPELLANT_COMMODITIES:
                mid *= float(port.get("propellant_cost_mult", 1.0))
            elif commodity in MANUFACTURING_COMMODITIES:
                mid *= float(port.get("manufacturing_cost_mult", 1.0))
    spread = float(((catalog.get("economy") or {}).get("market") or {}).get("bid_ask_spread", 0.14))
    ask = mid * (1.0 + 0.5 * spread)
    k = AMM_K_CHEMICAL if commodity in CHEMICAL_PROPELLANTS else AMM_K_OTHER
    if qty_t > 0.0:
        kq = k * qty_t
        amm_factor = math.expm1(kq) / kq if kq > 1e-12 else 1.0
    else:
        amm_factor = 1.0
    return ask * amm_factor


def estimate_spot_buy_cost(catalog: dict, node: str | None, commodity: str, qty_t: float) -> float:
    if qty_t <= 0.0:
        return 0.0
    return qty_t * estimate_spot_unit_price(catalog, node, commodity, qty_t)


# --------------------------------------------------------------------------- validation & launch counting
def is_surface_launch(action: dict, w: WorldView | None = None, catalog: dict | None = None) -> bool:
    if action.get("kind") != "launch_transit":
        return False
    if action.get("launch_azimuth_deg") is not None:
        return True
    if w is not None:
        asm = w.assemblies.get(action.get("assembly_id", ""))
        if asm and asm.node_id:
            if asm.node_id == "earth" or asm.node_id.startswith("earth_") or asm.node_id.startswith("site:"):
                return True
            if catalog is not None:
                for n in catalog.get("nodes") or []:
                    if n.get("id") == asm.node_id:
                        return n.get("kind") == "surface"
    return False


def count_surface_launches(batch: list[dict], w: WorldView | None = None, catalog: dict | None = None) -> int:
    return sum(1 for a in batch if is_surface_launch(a, w, catalog))


def validate_batch_compat(batch: list[dict]) -> list[str]:
    """Validate batch via actions.validate_batch, tolerating dict `buy_depot_fuel.propellant`."""
    try:
        return A.validate_batch(batch)
    except TypeError:
        if not 1 <= len(batch) <= A.MAX_BATCH:
            return [f"batch must hold 1..{A.MAX_BATCH} actions (got {len(batch)})"]
        errs: list[str] = []
        comms = A.enums().get("commodities", frozenset())
        for i, a in enumerate(batch):
            if a.get("kind") == "buy_depot_fuel" and isinstance(a.get("propellant"), dict):
                prop = a["propellant"]
                if not prop:
                    errs.append(f"[{i}] buy_depot_fuel: propellant map must be non-empty")
                for k, v in prop.items():
                    if comms and k not in comms:
                        errs.append(f"[{i}] buy_depot_fuel: propellant commodity {k!r} not in commodities")
                    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)) or v <= 0:
                        errs.append(f"[{i}] buy_depot_fuel: propellant[{k!r}]={v!r} must be > 0")
                probe = dict(a)
                probe["propellant"] = next(iter(comms), "lox")
                errs += [f"[{i}] {e}" for e in A.validate_action(probe)]
            else:
                errs += [f"[{i}] {e}" for e in A.validate_action(a)]
        return errs


def _call_post_actions(
    client: Any,
    batch: list[dict],
    key: str,
    *,
    approval: ApprovalGrant | None = None,
    estimated_usd: float = 0.0,
) -> dict:
    """Invoke `client.post_actions` passing approval kwargs when supported (tolerating simple test mocks)."""
    try:
        sig = inspect.signature(client.post_actions)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_var_kw or "approval" in params:
            kwargs["approval"] = approval
        if has_var_kw or "estimated_usd" in params:
            kwargs["estimated_usd"] = estimated_usd
        return client.post_actions(batch, key, **kwargs)
    except (TypeError, ValueError):
        return client.post_actions(batch, key)


def _repair_exclusions(db: GroundDB, w: WorldView) -> tuple[set[str], set[str]]:
    """Reconcile lost assets and robot rejections within the active stream epoch.

    A state snapshot can predate the destruction of an entire yard. A new
    materials fill cannot restore robotic capability. Require an observation of
    a working robot after the server rejected the repair.
    """
    if w.stream_epoch is None or w.tick is None:
        return set(), set()
    lost, failures = set(), {}
    for tick, text in db.conn.execute(
        "SELECT tick,summary FROM action_receipts WHERE stream_epoch=? AND ok=0 AND tick<=? AND "
        "(summary LIKE 'unknown assembly %' OR summary LIKE 'off-Earth repair at %co-located robotic capability%')",
        (w.stream_epoch, w.tick),
    ):
        missing = re.fullmatch(r"unknown assembly '([\w-]+)'", text)
        if missing:
            lost.add(missing[1])
        robot = re.match(r"off-Earth repair at '([^']+)' requires co-located robotic capability", text)
        if robot:
            failures[robot[1]] = max(tick, failures.get(robot[1], -1))
    for (message,) in db.conn.execute(
        "SELECT message FROM events WHERE stream_epoch=? AND tick<=? AND message LIKE '%KESSLER%shattered%'",
        (w.stream_epoch, w.tick),
    ):
        hit = re.search(r"\(([\w-]+)\) shattered\b", message)
        if hit:
            lost.add(hit[1])
    pulse = db.latest_pulse() if db.cursor()[0] == w.stream_epoch else None
    if (pulse and pulse.get("tick") == w.pulse_tick and w.pulse_tick is not None
            and w.pulse_tick <= w.tick and isinstance(pulse.get("assemblies"), list)
            and (w.snapshot_tick is None or w.pulse_tick >= w.snapshot_tick)):
        observed = {a.get("assembly_id") for a in pulse["assemblies"] if isinstance(a, dict)}
        # Do not send control actions to old snapshot entries absent from
        # the current heartbeat. Keep the underlying world model intact.
        if observed and None not in observed:
            lost.update(set(w.assemblies) - observed)
    blocked = set(failures)
    for aid, asm in w.assemblies.items():
        node = asm.node_id
        if (node not in blocked or aid in lost or asm.in_transit or asm.health is None
                or not .05 < asm.health <= 1 or asm.has_fault or asm.active_fault
                or w.snapshot_tick is None or not failures[node] < w.snapshot_tick <= w.tick):
            continue
        bp = w.blueprints.get(asm.blueprint_id) or {}
        modules = set(bp.get("modules") or ())
        if bp.get("frame") == "frame_mobile" or modules.intersection(("fabricator", "shipyard_core")):
            blocked.discard(node)
    return lost, blocked


# --------------------------------------------------------------------------- dispatcher
class Dispatcher:
    def __init__(
        self,
        db: GroundDB,
        client: SpaceRaceClient | None,
        live: bool,
        *,
        max_actions_per_tick: int = MAX_ACTIONS_PER_TICK,
        max_surface_launches_per_tick: int = MAX_SURFACE_LAUNCHES_PER_TICK,
        approval_gate: ApprovalGate | None = None,
        require_human_approval: bool = True,
    ):
        self.db, self.client, self.live = db, client, live
        self.max_actions_per_tick = max_actions_per_tick
        self.max_surface_launches_per_tick = max_surface_launches_per_tick
        self.require_human_approval = bool(require_human_approval)
        self.approval_gate: ApprovalGate = approval_gate if approval_gate is not None else ApprovalGate(db)
        self._tick_usage: dict[int, dict[str, int]] = {}

    def _usage(self, tick: int | None) -> dict[str, int]:
        if tick is None:
            return {"actions": 0, "surface_launches": 0}
        if len(self._tick_usage) > 16:
            # prune old ticks to keep memory bounded
            for old in sorted(self._tick_usage)[:-8]:
                self._tick_usage.pop(old, None)
        return self._tick_usage.setdefault(tick, {"actions": 0, "surface_launches": 0})

    def remaining_budget(self, tick: int | None) -> tuple[int, int]:
        u = self._usage(tick)
        return (
            max(0, self.max_actions_per_tick - u["actions"]),
            max(0, self.max_surface_launches_per_tick - u["surface_launches"]),
        )

    def can_submit(
        self,
        batch: list[dict],
        tick: int | None,
        *,
        surface_launches: int | None = None,
    ) -> tuple[bool, str]:
        if tick is None:
            return True, "ok"
        rem_a, rem_l = self.remaining_budget(tick)
        need_a = len(batch)
        need_l = surface_launches if surface_launches is not None else count_surface_launches(batch)
        if need_a > rem_a:
            return False, f"action cap {self.max_actions_per_tick}/tick exceeded (need {need_a}, left {rem_a})"
        if need_l > rem_l:
            return False, (
                f"surface launch cap {self.max_surface_launches_per_tick}/tick exceeded "
                f"(need {need_l}, left {rem_l})"
            )
        return True, "ok"

    def submit(
        self,
        scope: str,
        batch: list[dict],
        tick: int | None,
        intent: str,
        attempt: int = 0,
        *,
        surface_launches: int | None = None,
        estimated_usd: float = 0.0,
        approval: ApprovalGrant | None = None,
    ) -> tuple[str, str]:
        errs = validate_batch_compat(batch)
        if errs:
            raise ValueError("refusing to send invalid batch: " + "; ".join(errs))
        key = A.idempotency_key(scope, batch, salt=f"attempt{attempt}")
        prev = self.db.outbox_get(key)
        if prev is not None and prev["status"] in ("queued", "deduplicated"):
            return key, prev["status"]

        unsupported = sorted({
            a["commodity"] for a in batch if a.get("kind") == "spot_trade"
            and a["delta_tonnes"] > 0 and a["commodity"] not in EARTH_SPOT_INPUTS
        })
        if unsupported:
            # Stop the entire batch before requesting approval, even when a
            # grant already exists. Do not turn a partial fill into a retry.
            reason = "unverified Earth supply, require physical stock or P2P: " + ", ".join(unsupported)
            log.warning("HOLD %s: %s", intent, reason)
            if self.live:
                self.db.outbox_put(key, tick, intent, batch, "rejected", None, {"local_hold": reason})
            return key, "rejected"

        if self.live and any(a.get("kind") == "repair_assembly" for a in batch):
            current = build_world(self.db)
            lost, unavailable = _repair_exclusions(self.db, current)
            for action in batch:
                if action.get("kind") != "repair_assembly":
                    continue
                aid = action["assembly_id"]
                asm = current.assemblies.get(aid)
                if aid in lost or (asm and asm.node_id in unavailable):
                    reason = f"{aid}: asset missing or robotic repair unavailable"
                    log.warning("HOLD %s: %s", intent, reason)
                    self.db.outbox_put(key, tick, intent, batch, "rejected", None, {"local_hold": reason})
                    return key, "rejected"

        need_l = surface_launches if surface_launches is not None else count_surface_launches(batch)
        ok_budget, reason = self.can_submit(batch, tick, surface_launches=need_l)
        if not ok_budget:
            log.warning("RATE-LIMIT t=%s %s: %s", tick, intent, reason)
            return key, "rate_limited"

        if not self.live:
            if prev is None:
                self.db.outbox_put(key, tick, intent, batch, "dry_run")
                log.info("[DRY-RUN] %s key=%s %s", intent, key, json.dumps(_brief(batch)))
                if tick is not None:
                    u = self._usage(tick)
                    u["actions"] += len(batch)
                    u["surface_launches"] += need_l
            return key, "dry_run"

        req_scopes, est_usd = classify_batch(batch, extra_estimated_usd=estimated_usd)
        grant: ApprovalGrant | None = None
        if self.require_human_approval and req_scopes:
            if approval is not None:
                verify_grant(
                    approval,
                    required_scopes=req_scopes,
                    estimated_usd=est_usd,
                    idempotency_key=key,
                    secret=self.approval_gate._secret(),
                )
                grant = approval
            else:
                grant = self.approval_gate.find_valid_grant(
                    req_scopes,
                    estimated_usd=est_usd,
                    idempotency_key=key,
                )
            if grant is None:
                req_id = self.approval_gate.record_request(
                    scopes=req_scopes,
                    intent=intent,
                    summary=f"{intent} (scopes={','.join(req_scopes)}, est=${est_usd:,.2f})",
                    estimated_usd=est_usd,
                    actions=_brief(batch),
                    idempotency_key=key,
                )
                cmd = f"gs approve {req_id} --by navasini|karan"
                self.db.outbox_put(
                    key,
                    tick,
                    intent,
                    batch,
                    "awaiting_approval",
                    None,
                    {
                        "request_id": req_id,
                        "scopes": list(req_scopes),
                        "estimated_usd": round(est_usd, 2),
                        "approve_command": cmd,
                    },
                )
                log.warning(
                    "APPROVAL REQUIRED [Navasini/Karan] req=%s scopes=%s est=$%.2f intent=%s -> run: %s",
                    req_id,
                    ",".join(req_scopes),
                    est_usd,
                    intent,
                    cmd,
                )
                return key, "awaiting_approval"

        assert self.client is not None
        try:
            resp = _call_post_actions(
                self.client,
                batch,
                key,
                approval=grant,
                estimated_usd=est_usd,
            )
            status = "deduplicated" if resp.get("deduplicated") else "queued"
            self.db.outbox_put(key, tick, intent, batch, status, 200, resp)
            log.info("POST %s key=%s -> %s %s", intent, key, status, resp)
            if status != "deduplicated":
                if grant is not None and est_usd > 0.0:
                    self.approval_gate.consume(grant, est_usd)
                if tick is not None:
                    u = self._usage(tick)
                    u["actions"] += len(batch)
                    u["surface_launches"] += need_l
        except ApiError as e:
            self.db.outbox_put(key, tick, intent, batch, "rejected", e.status, e.body)
            log.error("POST %s rejected: %s", intent, e)
            status = "rejected"
        except AmbiguousTransportError as e:
            self.db.outbox_put(key, tick, intent, batch, "ambiguous", None, str(e))
            if tick is not None:
                u = self._usage(tick)
                u["actions"] += len(batch)
                u["surface_launches"] += need_l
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
    k = a.get("kind", "")
    raw: list[Any]
    if k == "spot_trade":
        raw = [a.get("commodity")]
    elif k == "post_market_order":
        raw = [a.get("commodity"), a.get("node_id")]
    elif k == "cancel_market_order":
        raw = [a.get("order_id")]
    elif k in (
        "refuel_assembly",
        "launch_transit",
        "bind_flight_software",
        "bind_site_autonomy",
        "set_policy",
        "repair_assembly",
        "scrap_assembly",
        "repack_assembly",
        "undock_assembly",
        "set_utility_tariff",
        "fire_mass_driver",
    ):
        raw = [a.get("assembly_id")]
    elif k == "scan_surface_swathe":
        raw = [a.get("assembly_id"), a.get("body_id")]
    elif k in ("upload_flight_software", "upload_site_autonomy", "register_blueprint", "design_parametric_vehicle"):
        raw = [a.get("name")]
    elif k in ("build_assembly", "commission_shipyard_build"):
        raw = [a.get("label")] if a.get("label") else [a.get("blueprint_id")]
    elif k == "deploy_kit":
        raw = [a.get("kit_id")]
    elif k == "dock_assemblies":
        raw = [a.get("primary_assembly_id"), a.get("secondary_assembly_id")]
    elif k in ("transfer_propellant", "transfer_power"):
        raw = [a.get("from_assembly_id"), a.get("to_assembly_id")]
    elif k == "buy_depot_fuel":
        raw = [a.get("spacecraft_id"), a.get("depot_assembly_id")]
    elif k == "subscribe_power_grid":
        raw = [a.get("provider_assembly_id"), a.get("target_node")]
    elif k == "submit_rfp_bid":
        raw = [a.get("rfp_id")]
    elif k in ("build_earth_pad", "set_earth_pad_tariff"):
        raw = [a.get("spaceport_id")]
    elif k == "earth_surface_transfer":
        raw = [a.get("assembly_id"), a.get("to_spaceport")] if a.get("assembly_id") else [a.get("to_spaceport")]
    elif k == "cancel_queued_command":
        raw = [a.get("command_id")]
    elif k == "transfer_cargo":
        raw = [a.get("node_id"), a.get("to_company_id")]
    elif k == "delete_blueprint":
        raw = [a.get("blueprint_id")]
    elif k in ("delete_flight_software", "delete_site_autonomy"):
        raw = [a.get("program_id")]
    elif k == "propose_p2p_contract":
        raw = [a.get("counterparty_id")]
    elif k in ("accept_p2p_contract", "cancel_p2p_proposal"):
        raw = [a.get("contract_id")]
    elif k == "publish_service_listing":
        raw = [a.get("service_kind"), a.get("node_id")]
    elif k == "cancel_listing":
        raw = [a.get("listing_id")]
    elif k == "propose_consortium":
        raw = [a.get("title")]
    elif k == "claim_consortium_leg":
        raw = [a.get("consortium_id")]
    elif k == "send_comms":
        raw = [a.get("topic")]
    else:
        raw = []
    return [str(t) for t in raw if t]


def _receipt_haystack(r: dict) -> str:
    return " ".join(
        str(x)
        for x in (
            r.get("summary") or "",
            r.get("created_id") or "",
            r.get("target_node") or "",
            r.get("command_id") or "",
        )
        if x
    ).lower()


def match_receipts(
    db: GroundDB,
    batch: list[dict],
    posted_tick: int,
    claimed: set[str],
    epoch: int | None = None,
) -> list[dict | None]:
    """Pair each action of a batch with its action_receipt (term match first, then order).

    Prefers non-deferred execution receipts over store-and-forward deferral receipts when both exist,
    and ensures every returned receipt carries `deferred`, `queued_for_pass_tick`, and `execute_tick`.
    """
    rs = [
        r for r in receipts_after(db, posted_tick - 1 if posted_tick else -1, epoch=epoch)
        if f"{r['epoch']}:{r['seq']}" not in claimed
    ]
    out: list[dict | None] = []
    for a in batch:
        terms = [t.lower() for t in _terms(a)]
        hit = None
        if terms:
            # Pass 1: exact all-terms match, preferring non-deferred execution receipts
            exact = [r for r in rs if all(t in _receipt_haystack(r) for t in terms)]
            if exact:
                non_def = [r for r in exact if not r.get("deferred")]
                hit = non_def[0] if non_def else exact[0]
            elif len(terms) > 1:
                # Pass 2: partial match when an action has 2+ identifiers and summary only echoes one
                scored = []
                for r in rs:
                    hay = _receipt_haystack(r)
                    cnt = sum(1 for t in terms if t in hay)
                    if cnt > 0:
                        scored.append((cnt, 0 if r.get("deferred") else 1, r))
                if scored:
                    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    hit = scored[0][2]
        elif rs:
            non_def = [r for r in rs if not r.get("deferred")]
            hit = non_def[0] if non_def else rs[0]
        if hit is not None:
            rs.remove(hit)
            claimed.add(f"{hit['epoch']}:{hit['seq']}")
        out.append(hit)
    return out


def deferred_execute_tick(
    db: GroundDB,
    posted_tick: int,
    epoch: int | None = None,
    target_nodes: set[str] | None = None,
) -> int | None:
    """Return latest scheduled execute_tick (or queued_for_pass_tick) for deferred commands since posted_tick."""
    min_tick = posted_tick - 1 if posted_tick else -1
    if epoch is not None:
        rows = db.conn.execute(
            "SELECT target_node, queued_for_pass_tick, execute_tick FROM commands_queued"
            " WHERE queued_tick >= ? AND stream_epoch = ?",
            (min_tick, epoch),
        ).fetchall()
    else:
        rows = db.conn.execute(
            "SELECT target_node, queued_for_pass_tick, execute_tick FROM commands_queued"
            " WHERE queued_tick >= ?",
            (min_tick,),
        ).fetchall()
    best: int | None = None
    for r in rows:
        if target_nodes and r[0] and r[0] not in target_nodes:
            continue
        t = r[2] if r[2] is not None else r[1]
        if t is not None and (best is None or int(t) > best):
            best = int(t)
    return best


# --------------------------------------------------------------------------- fault responder
class FaultResponder:
    """Autonomous safety & FDIR responder inspecting WorldView every tick.

    Priority order:
      1. Thermal runaway (`bus_temp_k > 370 K`) -> duty-cycle throttle / disable via `set_policy`
      2. Active faults (`has_fault` / `active_fault`) -> `repair_assembly` (or safe-mode if unrepairable)
      3. Low health (`health < 0.85` on Earth or with local `structural_parts`) -> `repair_assembly`
      4. Off-Earth industrial assemblies missing `site_autonomy_program_id` -> upload/bind `albion-site-guardian`
    """

    name = "fault_responder"

    def __init__(
        self,
        db: GroundDB,
        dispatcher: Dispatcher,
        *,
        thermal_warn_k: float = 370.0,
        thermal_critical_k: float = 390.0,
        low_health_threshold: float = 0.85,
        site_autonomy_program: str = "albion-site-guardian",
        allow_unqualified_autonomy: bool = True,
    ):
        self.db = db
        self.dx = dispatcher
        self.thermal_warn_k = thermal_warn_k
        self.thermal_critical_k = thermal_critical_k
        self.low_health_threshold = low_health_threshold
        self.site_autonomy_program = site_autonomy_program
        self.allow_unqualified_autonomy = allow_unqualified_autonomy
        self._key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self._key) or {"cooldowns": {}, "history": []}

    def _save(self) -> None:
        self.db.set_meta(self._key, self.state)

    @staticmethod
    def _is_earth(node_id: str | None) -> bool:
        return bool(node_id and (node_id == "earth" or node_id.startswith("earth_")))

    @staticmethod
    def _is_industrial(asm: AssemblyView, bp: dict | None) -> bool:
        if bp:
            if any(m in INDUSTRIAL_MODULES for m in (bp.get("modules") or [])):
                return True
            if any(
                float(bp.get(f) or 0.0) > 0.0
                for f in ("extraction_rate_t", "process_rate", "fab_rate", "shipyard_capacity_t", "beam_capacity_kw")
            ):
                return True
            if bp.get("frame") in INDUSTRIAL_FRAMES:
                return True
            return False
        pol = asm.policy or {}
        return bool(pol.get("recipe") or pol.get("extract_target") or pol.get("power_beam_target_node"))

    def _repair_shortages(self, w: WorldView) -> set[str]:
        """Rearm a rejected node only when one complete repair is covered.

        Receipts name the node but not the vehicle. Never combine the cheaper
        parts requirement of one repair with the avionics of another. Old
        server receipts required only parts. Epoch 10 reports both components.
        """
        if w.stream_epoch is None or w.tick is None:
            return set()
        rows = self.db.conn.execute(
            "SELECT tick,summary FROM action_receipts WHERE stream_epoch=? AND ok=0 AND tick<=? "
            "AND summary LIKE 'off-Earth robotic repair at %' ORDER BY seq DESC",
            (w.stream_epoch, w.tick),
        )
        latest: dict[str, tuple[int, dict, list]] = {}
        for tick, summary in rows:
            match = re.fullmatch(r"off-Earth robotic repair at '([^']+)' requires (.+)", summary)
            if not match:
                continue
            node, bill = match.groups()
            if node in latest and tick != latest[node][0]:
                continue
            need, have = {}, {}
            for part in bill.split(" + "):
                item = re.fullmatch(r"(\d+(?:\.\d+)?)t ([a-z_]+) \(have (\d+(?:\.\d+)?)t\)", part)
                if not item:
                    break
                required, commodity, stock = item.groups()
                need[commodity], have[commodity] = Decimal(required), Decimal(stock)
            else:
                if need:
                    _, amounts, alternatives = latest.setdefault(node, (tick, have, []))
                    if amounts == have and need not in alternatives:
                        alternatives.append(need)

        blocked = set()
        for node, (tick, observed, alternatives) in latest.items():
            # Credit only observed inventory, never a resting bid. A newer
            # snapshot supersedes older fills. Both sides of a fill matter.
            since = tick
            available = observed.copy()
            if w.snapshot_tick is not None and w.snapshot_tick > tick:
                since = w.snapshot_tick
                inv = w.node_inventory(node)
                available = {k: Decimal(str(inv.get(k, 0))) for k in observed}
            if w.company_id:
                fills = self.db.conn.execute(
                    "SELECT data FROM packets WHERE stream_epoch=? AND kind='order_fill' "
                    "AND tick>? AND tick<=?", (w.stream_epoch, since, w.tick),
                )
                for (raw,) in fills:
                    order = json.loads(raw)
                    if not isinstance(order, dict) or order.get("node_id") != node:
                        continue
                    k, qty = order.get("commodity"), order.get("quantity")
                    if (not isinstance(k, str) or k not in observed or type(qty) not in (float, int)
                            or not math.isfinite(qty) or qty <= 0):
                        continue
                    sign = int(order.get("buyer_id") == w.company_id) - int(order.get("seller_id") == w.company_id)
                    available[k] += sign * Decimal(str(qty))
            # A repair may have consumed a previous fill. The receipt gives
            # its assembly rather than its node. Require a newer observation
            # for an unknown location instead of spending the same stock twice.
            used = self.db.conn.execute(
                "SELECT summary FROM action_receipts WHERE stream_epoch=? AND tick>? AND tick<=? "
                "AND ok=1 AND summary LIKE 'robotic repair restored %'", (w.stream_epoch, since, w.tick),
            )
            for (summary,) in used:
                aid = summary.split()[3]
                target = w.assemblies.get(aid)
                if target and target.node_id and target.node_id != node:
                    continue
                amounts = re.findall(r"(\d+(?:\.\d+)?)t (parts|avionics)\b", summary)
                if not amounts:
                    blocked.add(node)
                    break
                for quantity, name in amounts:
                    key = "structural_parts" if name == "parts" else name
                    if key in available:
                        available[key] -= Decimal(quantity)
            # Rejected quantities are rounded to 0.01 t. A change smaller
            # than half a display unit does not prove replenishment.
            if not any(all(available[k].is_finite() and available[k] >= qty and
                           (observed[k] >= qty or available[k] > observed[k] + Decimal("0.005"))
                           for k, qty in need.items()) and
                       any(available[k] > observed[k] + Decimal("0.005") for k in need)
                       for need in alternatives):
                blocked.add(node)
        return blocked

    @staticmethod
    def _prioritize_repairs(w: WorldView, findings: list[dict]) -> list[dict]:
        """Protect scarce local parts from simultaneous claims on the same stock."""
        winners = {}
        for f in findings:
            node = f["node_id"]
            if f["action"]["kind"] != "repair_assembly" or not node or FaultResponder._is_earth(node):
                continue
            a = w.assemblies[f["assembly_id"]]
            bp = w.blueprints.get(a.blueprint_id) or {}
            # Telemetry pulses may omit all blueprint fields.
            producing = bool({"solar_power_transmitter", "compute_cluster"}.intersection(bp.get("modules") or []))
            if not bp:
                producing = str(a.label or "").startswith(("albion-sbs-", "albion-hsbs-", "albion-compute-"))
            rank = (not producing, f["priority"], a.health if a.health is not None else 1, a.assembly_id)
            if node not in winners or rank < winners[node][0]:
                winners[node] = (rank, f)
        return [f for f in findings if f["action"]["kind"] != "repair_assembly"
                or f["node_id"] not in winners or winners[f["node_id"]][1] is f]

    def _can_repair(self, w: WorldView, asm: AssemblyView, blocked: set[str]) -> bool:
        if not asm.node_id:
            return False
        if self._is_earth(asm.node_id):
            return True
        if asm.health is not None and asm.health <= 0.05:
            return False
        if asm.node_id in blocked or asm.node_id in w.redacted_inventory_nodes:
            return False
        stock = w.node_inventory(asm.node_id).get("structural_parts", 0.0)
        return math.isfinite(stock) and stock > 0.0

    def _confirmed_site_actions(self, w: WorldView, version: str) -> tuple[str | None, set[str]]:
        """Pulses omit edge bindings. Overlay successful executions since the last snapshot.

        Example receipt: bound Edge Site Autonomy 'NAME' (edge-39156) to ASM
        (0-lag local control active). Do not confuse a queued uplink with a bind.
        """
        if w.stream_epoch is None or w.tick is None:
            return None, set()
        rows = self.db.conn.execute(
            "SELECT summary FROM action_receipts WHERE stream_epoch=? AND ok=1 "
            "AND tick>? AND tick<=? AND (summary LIKE 'bound Edge Site Autonomy %' "
            "OR summary LIKE 'compiled & uploaded Edge Site Autonomy %') ORDER BY seq",
            (w.stream_epoch, w.snapshot_tick if w.snapshot_tick is not None else -1, w.tick),
        )
        program_id, bound = None, set()
        for (summary,) in rows:
            found = re.fullmatch(
                r"(bound|compiled & uploaded) Edge Site Autonomy '([^']+)' \((edge-[\w-]+)\)"
                r"(?: to ([\w-]+)(?: \([^)]*\))?)?", summary,
            )
            if not found:
                continue
            verb, name, pid, aid = found.groups()
            if name == version:
                program_id = pid
            if verb == "bound" and aid:
                bound.add(aid)
        return program_id, bound

    def diagnose(self, w: WorldView) -> list[dict[str, Any]]:
        """Return prioritized corrective items without mutating state."""
        findings: list[dict[str, Any]] = []
        repaired_aids: set[str] = set()
        policy_aids: set[str] = set()
        need_upload_site = False
        site_prog = None
        site_pid = None
        confirmed_binds: set[str] = set()
        lost, robot_shortage = _repair_exclusions(self.db, w)
        blocked_repairs = self._repair_shortages(w) | robot_shortage

        try:
            site_prog = registry.get(self.site_autonomy_program)
            observed_pid, confirmed_binds = self._confirmed_site_actions(w, site_prog.version_name)
            site_pid = observed_pid or registry.uploaded_id(self.db, site_prog)
            if not site_pid:
                # A previous version contains the base name too. The server
                # rejects that bare alias and an old ID binds different code.
                for pid, item in w.site_autonomy_programs.items():
                    info = item if isinstance(item, dict) else {}
                    name = info.get("name", item if isinstance(item, str) else pid)
                    if name == site_prog.version_name and info.get("sha256", site_prog.sha256) == site_prog.sha256:
                        site_pid = pid if pid.startswith("edge-") else site_prog.version_name
                        break
        except KeyError:
            site_prog = None

        for aid in sorted(w.assemblies):
            asm = w.assemblies[aid]
            if asm.in_transit or aid in lost:
                continue
            # Stream pulses never echo `policy`, so overlay what this responder
            # already sent; otherwise an accepted set_policy repeats every 2 ticks
            # forever ($25 per uplink on each ground pass).
            sent = (self.state.get("sent_policy") or {}).get(aid) or {}
            pol = {**(asm.policy or {}), **(sent.get("policy") or {})}

            # 1. Thermal runaway (highest priority)
            if asm.bus_temp_k is not None and asm.bus_temp_k > self.thermal_warn_k:
                if asm.bus_temp_k > self.thermal_critical_k:
                    if pol.get("enabled") is not False or float(pol.get("duty_cycle", 1.0)) > 0.0:
                        findings.append({
                            "priority": 1,
                            "fault_type": "thermal_runaway",
                            "assembly_id": aid,
                            "node_id": asm.node_id,
                            "reason": f"bus_temp_k={asm.bus_temp_k:.1f}K > {self.thermal_critical_k:.0f}K (shutdown)",
                            "action": {"kind": "set_policy", "assembly_id": aid, "duty_cycle": 0.0, "enabled": False},
                        })
                        policy_aids.add(aid)
                else:
                    cur_dc = pol.get("duty_cycle")
                    if cur_dc is None or float(cur_dc) > 0.25:
                        findings.append({
                            "priority": 1,
                            "fault_type": "thermal_runaway",
                            "assembly_id": aid,
                            "node_id": asm.node_id,
                            "reason": f"bus_temp_k={asm.bus_temp_k:.1f}K > {self.thermal_warn_k:.0f}K (throttle)",
                            "action": {"kind": "set_policy", "assembly_id": aid, "duty_cycle": 0.25},
                        })
                        policy_aids.add(aid)

            # 2. Active fault
            has_autonomy = bool(asm.site_autonomy_program_id) or (
                self.db.conn.execute(
                    "SELECT 1 FROM action_receipts WHERE ok=1 AND summary LIKE ? AND summary LIKE '%Edge Site Autonomy%' LIMIT 1",
                    (f"%to {aid}%",),
                ).fetchone()
                is not None
            )
            if asm.has_fault or asm.active_fault is not None:
                if self._can_repair(w, asm, blocked_repairs):
                    findings.append({
                        "priority": 2,
                        "fault_type": "active_fault",
                        "assembly_id": aid,
                        "node_id": asm.node_id,
                        "reason": f"active fault ({asm.active_fault or 'flag'}) -> repair",
                        "action": {"kind": "repair_assembly", "assembly_id": aid},
                    })
                    repaired_aids.add(aid)
                elif not has_autonomy and aid not in policy_aids and (pol.get("enabled") is not False or float(pol.get("duty_cycle", 1.0)) > 0.0):
                    findings.append({
                        "priority": 2,
                        "fault_type": "active_fault",
                        "assembly_id": aid,
                        "node_id": asm.node_id,
                        "reason": f"active fault ({asm.active_fault or 'flag'}) without parts/autonomy -> safe mode",
                        "action": {"kind": "set_policy", "assembly_id": aid, "duty_cycle": 0.0, "enabled": False},
                    })
                    policy_aids.add(aid)
            elif (
                aid not in policy_aids
                and pol.get("enabled") is False
                and (asm.bus_temp_k is None or asm.bus_temp_k < 345.0)
                and (asm.health is None or asm.health > 0.15)
            ):
                findings.append({
                    "priority": 2,
                    "fault_type": "restore_enabled",
                    "assembly_id": aid,
                    "node_id": asm.node_id,
                    "reason": "healthy disabled assembly -> restore enabled=True, duty_cycle=1.0",
                    "action": {"kind": "set_policy", "assembly_id": aid, "duty_cycle": 1.0, "enabled": True},
                })
                policy_aids.add(aid)

            # 3. Low health (< 0.85) with local structural_parts or on Earth
            if (
                aid not in repaired_aids
                and asm.health is not None
                and 0.05 < asm.health < self.low_health_threshold
                and self._can_repair(w, asm, blocked_repairs)
            ):
                findings.append({
                    "priority": 3,
                    "fault_type": "low_health",
                    "assembly_id": aid,
                    "node_id": asm.node_id,
                    "reason": f"health={asm.health:.2f} < {self.low_health_threshold:.2f}",
                    "action": {"kind": "repair_assembly", "assembly_id": aid},
                })
                repaired_aids.add(aid)

            # A more recent snapshot explicitly showing a missing binding, or a
            # new epoch, supersedes a prior in-flight request. A successful
            # receipt covers omissions in subsequent pulses and process restarts.
            sent_bind = (self.state.get("sent_bind") or {}).get(aid) or {}
            binding_in_flight = (
                sent_bind.get("epoch") == w.stream_epoch and sent_bind.get("tick") is not None
                and site_prog is not None and sent_bind.get("program_id") in (site_pid, site_prog.version_name)
                and (w.snapshot_tick is None or sent_bind["tick"] >= w.snapshot_tick)
            )
            # 4. Off-Earth industrial or faulted assembly missing site_autonomy_program_id
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            if (
                asm.node_id
                and not self._is_earth(asm.node_id)
                and not asm.site_autonomy_program_id
                and aid not in confirmed_binds
                and not binding_in_flight
                and (self._is_industrial(asm, bp) or asm.has_fault or asm.active_fault is not None)
                and site_prog is not None
                and (site_prog.qualified or self.allow_unqualified_autonomy)
                and site_prog.lint().ok
            ):
                if site_pid is None:
                    need_upload_site = True
                bind_pid = site_pid or site_prog.version_name
                findings.append({
                    "priority": 4,
                    "fault_type": "missing_site_autonomy",
                    "assembly_id": aid,
                    "node_id": asm.node_id,
                    "reason": f"off-Earth industrial assembly missing site_autonomy -> bind {bind_pid}",
                    "action": site_prog.bind_action(aid, bind_pid),
                })

        if need_upload_site and site_prog is not None:
            registry.record(self.db, site_prog)
            findings.append({
                "priority": 3.5,
                "fault_type": "upload_site_autonomy",
                "assembly_id": "__site_autonomy__",
                "node_id": None,
                "reason": f"upload {site_prog.version_name} for off-Earth robotics",
                "action": site_prog.upload_action(),
            })

        findings = self._prioritize_repairs(w, findings)
        findings.sort(key=lambda f: (f["priority"], f["assembly_id"]))
        return findings

    def tick(self, w: WorldView) -> str:
        findings = self.diagnose(w)
        if not findings:
            return "nominal"
        now_t = w.tick if w.tick is not None else 0
        cooldowns: dict[str, int] = self.state.setdefault("cooldowns", {})
        eligible = []
        for f in findings:
            ckey = f"{f['assembly_id']}:{f['action']['kind']}"
            if cooldowns.get(ckey, -1) > now_t:
                continue
            eligible.append(f)
        if not eligible:
            return "faults on cooldown"

        rem_actions, _ = self.dx.remaining_budget(w.tick)
        if rem_actions <= 0:
            return "rate_limited (no action budget)"
        selected = eligible[:rem_actions]
        batch = [f["action"] for f in selected]
        intent = "FDIR: " + ", ".join(f"{f['fault_type']}({f['assembly_id']})" for f in selected[:4])
        if len(selected) > 4:
            intent += f" +{len(selected) - 4} more"
        key, status = self.dx.submit(f"{self.name}:t{now_t}", batch, w.tick, intent)
        if status in ("queued", "deduplicated", "dry_run", "ambiguous"):
            for f in selected:
                ckey = f"{f['assembly_id']}:{f['action']['kind']}"
                lag = w.light_lag_ticks(f["node_id"]) if f.get("node_id") else 0
                cooldowns[ckey] = now_t + max(2, lag + 2)
                act = f["action"]
                if act.get("kind") == "bind_site_autonomy":
                    self.state.setdefault("sent_bind", {})[f["assembly_id"]] = {
                        "tick": now_t, "epoch": w.stream_epoch, "program_id": act.get("program_id")}
                if act.get("kind") == "set_policy":
                    sent_policy = self.state.setdefault("sent_policy", {})
                    prior = (sent_policy.get(f["assembly_id"]) or {}).get("policy") or {}
                    sent_policy[f["assembly_id"]] = {
                        "tick": now_t,
                        "policy": {**prior, **{k: v for k, v in act.items() if k not in ("kind", "assembly_id")}},
                    }
            self.state.setdefault("history", []).append({
                "tick": now_t,
                "key": key,
                "status": status,
                "count": len(selected),
                "intent": intent,
            })
            self.state["history"] = self.state["history"][-100:]
            self._save()
        return f"{intent}: {status}"

    def status(self, w: WorldView) -> dict[str, Any]:
        findings = self.diagnose(w)
        return {
            "active_findings": len(findings),
            "findings": [
                {"fault_type": f["fault_type"], "assembly_id": f["assembly_id"], "reason": f["reason"]}
                for f in findings
            ],
        }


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


STEPS = [
    "buy_propellant",
    "refuel",
    "upload_ascent",
    "upload_booster",
    "bind_ascent",
    "bind_booster",
    "launch",
    "in_flight",
    "done",
]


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

    def _price(self, node: str, commodity: str, qty_t: float = 0.0) -> float:
        return estimate_spot_unit_price(self.catalog, node, commodity, qty_t)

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
                    cost += q * self._price(node, com, q)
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
            sol = solve_azimuth(
                port["lat_deg"],
                float(dest["inc_deg"]),
                port["min_azimuth_deg"],
                port["max_azimuth_deg"],
                float(dest["a"]),
            )
            self.state["azimuth"] = sol.as_dict()
            return "act", (
                f"launch -> {self.cfg.destination} az {sol.azimuth_deg:.2f}",
                [A.launch_earth(self.cfg.assembly_id, self.cfg.destination, sol.azimuth_deg)],
            )
        if step == "in_flight":
            row = self.db.conn.execute(
                "SELECT outcome, diagnostic FROM flights WHERE assembly_id=? AND phase='ascent'"
                " ORDER BY tick DESC LIMIT 1",
                (self.cfg.assembly_id,),
            ).fetchone()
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
            hits = match_receipts(self.db, batch, pend["tick"] or 0, claimed, epoch=w.stream_epoch)
            def_exec = deferred_execute_tick(self.db, pend["tick"] or 0, epoch=w.stream_epoch)
            if def_exec is not None:
                pend["deferred_execute_tick"] = max(int(pend.get("deferred_execute_tick") or 0), def_exec)
            if all(h is not None for h in hits):
                if any(h.get("deferred") and h.get("ok") is not False for h in hits):
                    for h in hits:
                        if h.get("deferred"):
                            t = h.get("execute_tick") or h.get("queued_for_pass_tick")
                            if t is not None:
                                pend["deferred_execute_tick"] = max(int(pend.get("deferred_execute_tick") or 0), int(t))
                    st["claimed"] = sorted(claimed)[-500:]
                    self.save()
                    return f"waiting for deferred execution at tick {pend.get('deferred_execute_tick')}"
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
            ref_tick = max(int(pend["tick"] or 0), int(pend.get("deferred_execute_tick") or 0))
            if w.tick is not None and pend["tick"] is not None and w.tick - ref_tick > RECEIPT_TIMEOUT_TICKS:
                if not pend.get("resent"):
                    est_usd = float(st.get("est_cost_usd") or 0.0) if st["step"] == "buy_propellant" else 0.0
                    key, status = self.dx.submit(
                        self.name + ":" + st["step"],
                        batch,
                        w.tick,
                        pend["intent"],
                        st["attempt"],
                        estimated_usd=est_usd,
                    )
                    if status == "rate_limited":
                        return "rate_limited (resend deferred)"
                    if status == "awaiting_approval":
                        return "awaiting_approval (resend paused)"
                    pend["resent"] = True
                    self.save()
                    return f"no receipt after {RECEIPT_TIMEOUT_TICKS} ticks; resent same key ({status})"
                st["halted"] = f"{st['step']}: no action_receipt within {2 * RECEIPT_TIMEOUT_TICKS} ticks"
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
        est_usd = float(st.get("est_cost_usd") or 0.0) if st["step"] == "buy_propellant" else 0.0
        key, status = self.dx.submit(
            self.name + ":" + st["step"],
            batch,
            w.tick,
            intent,
            st["attempt"],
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

    def check_alerts(self, since_seq: int | None = None) -> int:
        """Log new events using an epoch-aware (stream_epoch, seq) cursor persisted in `daemon_alert_cursor`.

        Maintains backward compatibility with `check_alerts(since_seq)` while ensuring epoch resets
        (where `seq` restarts at 1) NEVER silence alerts from the new epoch.
        """
        cur = self.db.get_meta("daemon_alert_cursor")
        current_epoch, _ = self.db.cursor()

        if isinstance(cur, dict) and cur.get("epoch") is not None:
            cur_epoch = int(cur["epoch"])
            cur_seq = int(cur.get("seq", 0))
            if since_seq is not None and (current_epoch is None or current_epoch == cur_epoch):
                query_seq = int(since_seq)
            else:
                query_seq = cur_seq
            rows = self.db.conn.execute(
                "SELECT stream_epoch, seq, tick, severity, category, message FROM events"
                " WHERE (stream_epoch > ?) OR (stream_epoch = ? AND seq > ?)"
                " ORDER BY stream_epoch, seq",
                (cur_epoch, cur_epoch, query_seq),
            ).fetchall()
            last_epoch = cur_epoch
            last_seq = query_seq
        elif since_seq is not None:
            rows = self.db.conn.execute(
                "SELECT stream_epoch, seq, tick, severity, category, message FROM events"
                " WHERE seq > ? ORDER BY stream_epoch, seq",
                (int(since_seq),),
            ).fetchall()
            last_epoch = current_epoch
            last_seq = int(since_seq)
        else:
            rows = self.db.conn.execute(
                "SELECT stream_epoch, seq, tick, severity, category, message FROM events"
                " ORDER BY stream_epoch, seq"
            ).fetchall()
            last_epoch = current_epoch
            last_seq = 0

        for r in rows:
            ev_epoch, ev_seq, ev_tick, severity, category, message = r[0], r[1], r[2], r[3], r[4], r[5]
            lvl = logging.WARNING if (severity or "").lower() in ("warning", "critical", "error") else logging.INFO
            log.log(lvl, "EVENT t=%s [%s/%s] %s", ev_tick, severity, category, message)
            last_epoch, last_seq = int(ev_epoch), int(ev_seq)

        if rows:
            self.db.set_meta("daemon_alert_cursor", {"epoch": last_epoch, "seq": last_seq})
            self.db.set_meta("daemon_alert_seq", last_seq)
        elif current_epoch is not None and (not isinstance(cur, dict) or cur.get("epoch") != current_epoch):
            reset_seq = 0 if isinstance(cur, dict) else (int(since_seq) if since_seq is not None else 0)
            self.db.set_meta("daemon_alert_cursor", {"epoch": int(current_epoch), "seq": reset_seq})
            self.db.set_meta("daemon_alert_seq", reset_seq)
            last_seq = reset_seq

        return last_seq

    def run(self, iterations: int | None = None) -> None:
        last_tick, n = None, 0
        log.info(
            "daemon starting (%s) missions=%s",
            "LIVE" if self.live else "DRY-RUN",
            [m.name for m in self.missions],
        )
        while iterations is None or n < iterations:
            n += 1
            w = build_world(self.db)
            self.check_alerts()
            if w.tick != last_tick or iterations is not None:
                for m in self.missions:
                    out = m.tick(w)
                    log.debug("t=%s %s: %s", w.tick, m.name, out)
                last_tick = w.tick
                self.db.set_meta("daemon_heartbeat", {"tick": w.tick, "at": time.time(), "live": self.live})
            if iterations is None or n < iterations:
                time.sleep(self.period_s)
