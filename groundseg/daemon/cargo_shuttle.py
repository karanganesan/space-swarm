"""Manifest-driven Earth / LEO logistics for the existing single FleetScheduler.

Run `python -m groundseg.daemon.cargo_shuttle --rehearse` for a disposable,
offline exercise. The generic mission assumes Phase A supplied kits. This
mission transports and deploys the kits, tops up specified orbital inventories,
and uses a separate, qualified capsule for the downward leg. Recovered cores
reduce only the matched S1 share of a new build. Never fly an expended upper
stage back as if it were a reusable launcher.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

from .. import actions as A
from ..astro.azimuth import solve_azimuth
from ..db import GroundDB
from ..fsw import registry
from ..twin.vehicle import VehicleModel
from .control import EARTH_SPOT_INPUTS, Dispatcher, estimate_spot_buy_cost, load_catalog
from .nev_blitz import PHASE_A_ORBITAL_KITS
from .world import AssemblyView, WorldView

D = Decimal
TONNE_STEP = D("0.0001")  # precision of spot_trade/refuel actions
CHUTE_LIMIT = D("14")
RETURN_LIMIT = D("5.5")
EXPORT = "zero_g_biopharma"


def amount(x) -> Decimal:
    """Keep sums and hard caps in decimal tonnes. Reject incomplete telemetry."""
    if isinstance(x, bool) or not isinstance(x, (int, float, Decimal)):
        raise TypeError("missing quantity")
    v = D(str(x))
    if not v.is_finite() or v < 0:
        raise ValueError("negative or nonfinite quantity")
    return v


def floor_t(x: Decimal) -> Decimal:
    return x.quantize(TONNE_STEP, rounding=ROUND_FLOOR)


def return_load_t(available, dry, fuel, capacity, limit=5.5) -> float:
    """No credit for forecast deorbit burn. Round down even on a partial manifest."""
    margin = CHUTE_LIMIT - amount(dry) - amount(fuel)
    if not amount(dry):
        raise ValueError("capsule dry mass unavailable")
    return float(
        floor_t(max(D(0), min(amount(available), amount(capacity), amount(limit), RETURN_LIMIT, margin)))
    )


@dataclass(frozen=True)
class CargoShuttleConfig:
    # The orbit and blueprint are the current competition route. The pad comes from telemetry.
    orbit: str = "leo_return"
    lifter_blueprint: str = "bp_starter_lifter_mk1"
    kit_labels: tuple[str, ...] = tuple(
        k["name"] for k in sorted(PHASE_A_ORBITAL_KITS, key=lambda k: "shipyard_core" not in k["modules"])
    )
    # Desired stock in orbit, not a recurring per-tick purchase.
    targets_t: dict[str, float] = field(default_factory=dict)
    cash_floor_usd: float = 0.0
    return_blueprint: str = "albion_return_capsule"
    min_return_t: float = 5.4
    max_return_t: float = 5.5
    entry_fpa_deg: float = -3.5
    return_tof_hours: float = 2.0
    # A finite campaign prevents unbounded launches as orbital factories consume inputs.
    max_outbound: int = 2
    max_returns: int = 1
    campaign: str = "phase-a"

    def __post_init__(self):
        if not self.campaign or not self.orbit or not self.lifter_blueprint:
            raise ValueError("missing campaign or route")
        if any(type(x) is not int or x < 0 for x in (self.max_outbound, self.max_returns)):
            raise ValueError("invalid sortie limit")
        if not 0 < amount(self.min_return_t) <= amount(self.max_return_t) <= RETURN_LIMIT:
            raise ValueError("return cargo must be positive and at most 5.5 t")
        if not (-89 <= self.entry_fpa_deg <= -0.1 and 1 <= self.return_tof_hours <= 200000):
            raise ValueError("invalid reentry settings")
        amount(self.cash_floor_usd)
        for name, t in self.targets_t.items():
            if name not in A.enums()["commodities"] or name == EXPORT or amount(t) != floor_t(amount(t)):
                raise ValueError(f"invalid orbital stock target for {name}")


def _program_step(w, asm, names):
    """Match an actual version ID or exact name, never a substring."""
    for name in names:
        p = registry.get(name)
        if not p.qualified or not p.lint().ok:
            return "wait", f"{p.version_name} needs human-reviewed qualification"
        versions = {p.version_name}
        for pid, info in w.flight_software.items():
            if isinstance(info, dict) and info.get("name") == p.version_name:
                if info.get("phase", p.phase) != p.phase or info.get("sha256", p.sha256) != p.sha256:
                    return "halt", f"conflicting version for {p.version_name}"
                versions.add(pid)
        bound = asm.flight_programs.get(p.phase)
        if isinstance(bound, dict):
            bound = bound.get("program_id") or bound.get("id") or bound.get("name")
        if bound in versions:
            continue
        if len(versions) == 1 and p.version_name not in w.flight_software:
            return _act("upload", f"Upload {p.version_name}", [p.upload_action()])
        return _act(
            "bind",
            f"Bind {p.version_name} to {asm.assembly_id}",
            [p.bind_action(asm.assembly_id, p.version_name)],
        )
    return None


def _act(step, intent, batch, cost=0):
    errors = A.validate_batch(batch)
    if errors:
        return "halt", ", ".join(errors)
    usd = float(amount(cost).quantize(D("0.01"), rounding=ROUND_CEILING))
    return "act", (intent, batch, usd, {"step": step})


def _stock(w, node):
    if node in w.redacted_inventory_nodes:
        raise ValueError(f"inventory redacted at {node}")
    inv = w.inventories.get(node, {})
    if not isinstance(inv, dict) or not isinstance(inv.get("items", inv), dict):
        raise TypeError(f"invalid inventory at {node}")
    return {k: amount(v) for k, v in inv.get("items", inv).items() if k in A.enums()["commodities"]}


def _needed(asm, bp):
    order = VehicleModel.from_blueprint(bp).propellant_order()
    if not order or not asm.tanks_t:
        raise ValueError("missing propellant specification or tank readings")
    total = sum(map(amount, asm.tanks_t.values()), D(0))
    if abs(total - amount(asm.fuel_total_t)) > TONNE_STEP:
        raise ValueError("tank details disagree with latest total")
    need = {}
    for k, t in order.items():
        # VehicleModel derives mixture fractions with binary64; serialize once at API precision.
        required = amount(t).quantize(TONNE_STEP)
        delta = required - amount(asm.tanks_t.get(k, 0))
        if delta >= TONNE_STEP:
            need[k] = floor_t(delta)
    return need


def _ready(asm):
    return (
        not asm.in_transit
        and not asm.has_fault
        and not asm.active_fault
        and not asm.docked_children
        and asm.health is not None
        and asm.health > 0
        and not asm.raw.get("stages_expended")
    )


class CargoShuttleMission:
    """Offer one dependency-ready batch. A post never proves a delivery."""

    name = "cargo_shuttle"

    def __init__(self, cfg: CargoShuttleConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict):
        if dispatcher.db is not db or not dispatcher.require_human_approval:
            raise ValueError("cargo requires the dispatcher's database and ApprovalGate")
        self.cfg, self.db, self.dx, self.catalog = cfg, db, dispatcher, catalog
        self.key = f"cargo_shuttle:{cfg.campaign}"
        self.state = db.get_meta(self.key, {}) if dispatcher.live else {}
        self.state.setdefault("outbound", 0)
        self.state.setdefault("returns", 0)

    def _manifest(self, w, home, *, labels=None, targets=None, reserve=None):
        """First-fit whole kits, then fill remaining capacity with physical inventory shortfalls."""
        c = self.cfg
        bp = w.blueprints.get(c.lifter_blueprint)
        if not bp or not bp.get("stages") or bp.get("vacuum_only"):
            return "wait", "missing usable lifter blueprint"
        capacity = amount(bp.get("cargo_capacity_t"))
        left = capacity
        kits = []
        for label in c.kit_labels if labels is None else labels:
            for kid, kit in sorted(w.payload_kits.items()):
                if (
                    not isinstance(kit, dict)
                    or kit.get("label") != label
                    or kid in kits
                    or kit.get("in_transit")
                    or kit.get("node_id") != home
                ):
                    continue
                source = w.blueprints.get(kit.get("blueprint_id"), {})
                mass = amount(kit.get("mass_t", kit.get("dry_mass_t", source.get("dry_mass_t"))))
                if not 0 < mass <= capacity:
                    return "halt", f"invalid or oversized kit {kid}"
                if mass <= left:
                    left -= mass
                    kits.append(kid)
        cargo = {}
        for k, value in (reserve or {}).items():
            v = amount(value)
            if v > left or floor_t(v) != v:
                return "halt", "required cargo exceeds residual lift capacity or precision"
            if v:
                cargo[k] = float(v)
                left -= v
        stock = _stock(w, c.orbit)
        # Split scarce lift capacity proportionally. Alphabetical loading can leave
        # a new shipyard with just one of its three required inputs.
        needs = c.targets_t if targets is None else targets
        deficits = {k: max(D(0), amount(t) - stock.get(k, D(0))) for k, t in needs.items()}
        total = sum(deficits.values(), D(0))
        booked = min(left, total)
        for k, deficit in sorted(deficits.items()):
            qty = floor_t(min(left, deficit * booked / total)) if total else D(0)
            if qty > 0:
                cargo[k] = float(amount(cargo.get(k, 0)) + qty)
                left -= qty
        if not cargo and not kits:
            return "wait", "no staged kit or orbital stock deficit"
        return "load", (kits, cargo, capacity - left)

    def _return(self, w):
        c = self.cfg
        if self.state["returns"] >= c.max_returns:
            return None
        stock = _stock(w, c.orbit)
        if stock.get(EXPORT, 0) < amount(c.min_return_t):
            return None
        choices = []
        for asm in sorted(w.assemblies_at(c.orbit), key=lambda a: (
                not _ready(a), a.link_tier != "high_gain_pass", a.assembly_id)):
            bp = w.blueprints.get(asm.blueprint_id, {})
            if c.return_blueprint not in (asm.blueprint_id, bp.get("name")):
                continue
            choices.append(self._capsule(w, asm, bp, stock))
        # A damaged or out-of-pass capsule must not starve its ready sibling.
        order = {"return": 0, "refuel_return": 1, "bind": 2, "upload": 3}
        return min(choices, key=lambda r: order[r[1][3]["step"]] if r[0] == "act"
                   else 4 if r[0] == "halt" else 5, default=None)

    def _capsule(self, w, asm, bp, stock):
        c = self.cfg
        shield = bp.get("heatshield") or {}
        if not _ready(asm) or not shield.get("has_chutes") or not amount(shield.get("ablator_mass_t")):
            return "wait", "capsule needs healthy hardware, ablator and parachutes"
        if not w.is_high_gain(c.orbit) or asm.link_tier not in (None, "high_gain_pass"):
            return "wait", f"capsule needs pass at {w.next_pass_tick(c.orbit)}"
        if asm.tps_integrity is not None and asm.tps_integrity < 1:
            return "wait", "inspect damaged capsule heatshield"
        need = _needed(asm, bp)
        fuel = amount(asm.fuel_total_t) + sum(need.values())
        cargo = return_load_t(
            stock[EXPORT], bp.get("dry_mass_t"), fuel, bp.get("cargo_capacity_t"), c.max_return_t
        )
        if amount(cargo) < amount(c.min_return_t):
            return "wait", "insufficient chute margin or cargo"
        step = _program_step(w, asm, ["albion-capsule"])
        if step:
            return step
        if need:
            if any(stock.get(k, 0) < t for k, t in need.items()):
                return "wait", "insufficient orbital deorbit propellants"
            return _act("refuel_return", "Load capsule propellant", [A.refuel(asm.assembly_id, **need)])
        action = A.launch_orbital(
            asm.assembly_id,
            "earth",
            c.return_tof_hours,
            transfer_mode="hohmann",
            entry_fpa_deg=c.entry_fpa_deg,
            cargo={EXPORT: cargo},
        )
        return _act("return", f"Return {cargo:g} t biopharma from {c.orbit}", [action])

    def _outbound(self, w, home, load):
        kits, cargo, mass = load
        c = self.cfg
        stock = _stock(w, home)
        missing = sorted(k for k, v in cargo.items() if k not in EARTH_SPOT_INPUTS
                         and stock.get(k, 0) < amount(v))
        if missing:
            return "wait", "source physical inventory before any lift purchases: " + ", ".join(missing)
        bp = w.blueprints[c.lifter_blueprint]
        port = next((p for p in self.catalog["earth_spaceports"] if p["id"] == home), None)
        dest = next((n for n in self.catalog["nodes"] if n["id"] == c.orbit), None)
        if not port or not dest or (dest.get("orbital_elements") or {}).get("parent") != "earth":
            return "halt", "unknown pad or non-Earth destination"
        el = dest["orbital_elements"]
        sol = solve_azimuth(
            port["lat_deg"], el["inc_deg"], port["min_azimuth_deg"], port["max_azimuth_deg"], el["a"]
        )
        if not sol.exact:
            return "wait", "no direct inclination inside the pad corridor"
        lifters = [a for a in w.assemblies_at(home) if a.blueprint_id == c.lifter_blueprint]
        ready = [a for a in lifters if _ready(a)]
        if not ready:
            if lifters:
                return "wait", "ground lifter needs inspection"
            if any(a.blueprint_id == c.lifter_blueprint and a.in_transit for a in w.assemblies.values()):
                return "wait", "lifter in transit"
            if any(a.node_id == home and not a.blueprint_id for a in w.assemblies.values()):
                return "wait", "unknown assembly on pad"
            # Never budget a blanket 62% discount. Matched cores save only on stage one.
            cost = amount(bp["import_cost"]) * amount(port["manufacturing_cost_mult"])
            if not cost:
                raise ValueError("missing rebuild price")
            label = f"cargo-{c.campaign}-{self.state['outbound'] + 1}"
            if any(a.label == label for a in w.assemblies.values()):
                return "wait", f"reconcile prior lifter {label}"
            return _act(
                "build",
                f"Rebuild {label} at {home}, full-price ceiling",
                [A.build_assembly(c.lifter_blueprint, home, label=label)],
                cost,
            )
        asm = min(ready, key=lambda a: a.assembly_id)
        if asm.link_tier not in (None, "high_gain_pass") or not w.is_high_gain(home):
            return "wait", "no ground pass"
        need = _needed(asm, bp)
        buys, cost = [], D(0)
        # Count cargo and onboard needs together when carrying propellant as freight.
        for k in sorted(need.keys() | cargo.keys()):
            deficit = need.get(k, D(0)) + amount(cargo.get(k, 0)) - stock.get(k, D(0))
            if deficit > 0:
                q = float(deficit.quantize(TONNE_STEP, rounding=ROUND_CEILING))
                quote = amount(estimate_spot_buy_cost(self.catalog, home, k, q))
                if not quote:
                    return "wait", f"no spot quote for {k}"
                buys.extend(A.spot_buy_split(home, k, q))
                cost += quote
        if buys:
            return _act("supply", f"Buy fuel and material shortfalls at {home}", buys, cost)
        if need:
            return _act("refuel", f"Refuel {asm.assembly_id}", [A.refuel(asm.assembly_id, **need)])
        step = _program_step(w, asm, ["albion-ascent", "albion-booster"])
        if step:
            return step
        wx = w.weather or {}
        if wx.get("clearance") != "clear" or wx.get("spaceport_id", home) != home:
            return "wait", f"awaiting clear weather at {home}"
        action = A.launch_earth(asm.assembly_id, c.orbit, sol.azimuth_deg, kits=kits, cargo=cargo)
        if not port["min_azimuth_deg"] <= action["launch_azimuth_deg"] <= port["max_azimuth_deg"]:
            return "halt", "serialized azimuth outside corridor"
        return _act("outbound", f"Carry {mass} t to {c.orbit} on {asm.assembly_id}", [action])

    def _next(self, w):
        c = self.cfg
        if w.tick is None or not w.company_id or w.snapshot_tick is None or not w.home_spaceport_id:
            return "wait", "missing company, pad or physical inventory snapshot"
        if w.stale or w.command_queue_len or w.command_queue:
            return "wait", "stale ingest or outstanding uplink"
        if c.orbit in w.redacted_inventory_nodes or w.home_spaceport_id in w.redacted_inventory_nodes:
            return "wait", "inventory redacted, need an observed stock reading"
        if self.dx.live and (
            w.tick - w.snapshot_tick > 1 or w.snapshot_tick > w.tick or w.pulse_tick != w.tick
        ):
            return "wait", "need current, observed inventory before dispatch"
        if any(
            k.get("assembly_id") in w.assemblies
            and w.assemblies[k["assembly_id"]].blueprint_id == c.lifter_blueprint
            for k in w.transits
            if isinstance(k, dict)
        ):
            return "wait", "cargo delivery in progress"
        return self._route(w)

    def _route(self, w):
        c = self.cfg
        for kid, kit in sorted(w.payload_kits.items()):
            if (
                isinstance(kit, dict)
                and kit.get("node_id") == c.orbit
                and not kit.get("in_transit")
                and kit.get("label") in c.kit_labels
            ):
                if not w.is_high_gain(c.orbit):
                    return "wait", f"deploy at next pass {w.next_pass_tick(c.orbit)}"
                return _act("deploy", f"Deploy {kit['label']} at {c.orbit}", [A.deploy_kit(kid)])
        back = self._return(w)
        if back and back[0] in ("act", "halt"):
            return back
        if self.state["outbound"] >= c.max_outbound:
            return back or ("wait", "outbound sortie limit reached")
        verdict, payload = self._manifest(w, w.home_spaceport_id)
        if verdict == "load":
            return self._outbound(w, w.home_spaceport_id, payload)
        return back if back and verdict == "wait" else (verdict, payload)

    def plan(self, w: WorldView):
        """Return ('act', (intent,batch,estimated_usd,metadata)) or a reason to wait."""
        try:
            verdict, data = self._next(w)
            if (
                verdict == "act"
                and data[2]
                and amount(w.cash) < amount(data[2]) + amount(self.cfg.cash_floor_usd)
            ):
                return "wait", "purchase would cross cash floor"
            return verdict, data
        except (ValueError, TypeError, ArithmeticError, KeyError, AttributeError) as exc:
            return "halt", f"invalid shuttle input: {exc}"

    def preview(self, w):
        verdict, data = self.plan(w)
        if verdict != "act":
            return {"verdict": verdict, "reason": data}
        intent, batch, cost, meta = data
        return dict(verdict=verdict, intent=intent, actions=batch, estimated_usd=cost, **meta)

    def _confirmed(self, w, p):
        """Confirm the actual effect on a newer snapshot. Queued receipts are insufficient."""
        if (w.snapshot_tick is None or w.snapshot_tick <= p["tick"] or w.command_queue_len or w.command_queue
                or self.cfg.orbit in w.redacted_inventory_nodes or w.home_spaceport_id in w.redacted_inventory_nodes):
            return False
        a = p["batch"][0]
        step = p["step"]
        asm = w.assemblies.get(a.get("assembly_id"))
        if step in ("return", "outbound"):
            dest = a["destination_node"]
            if (
                not asm
                or asm.in_transit
                or asm.node_id not in (dest, w.home_spaceport_id if dest == "earth" else dest)
            ):
                return False
            phase = "ascent" if step == "outbound" else "atmospheric_reentry"
            if "epoch" in p:
                hit = self.db.conn.execute(
                    "SELECT json_extract(data,'$.outcome') FROM packets WHERE stream_epoch=? "
                    "AND kind='flight_playback' AND tick BETWEEN ? AND ? "
                    "AND json_extract(data,'$.assembly_id')=? AND json_extract(data,'$.phase')=? "
                    "ORDER BY seq LIMIT 1", (p["epoch"], p["tick"], w.snapshot_tick, asm.assembly_id, phase)
                ).fetchone()
            else:
                hit = self.db.conn.execute(
                    "SELECT outcome FROM flights WHERE assembly_id=? AND tick>=? AND phase=? ORDER BY tick LIMIT 1",
                    (asm.assembly_id, p["tick"], phase),
                ).fetchone()
            return bool(hit and hit[0] == "success")
        if step == "deploy":
            return a["kit_id"] not in w.payload_kits and any(
                x.label == p["label"] for x in w.assemblies_at(self.cfg.orbit)
            )
        if step == "build":
            return any(
                x.label == a["label"] and x.blueprint_id == a["blueprint_id"]
                for x in w.assemblies_at(a["node_id"])
            )
        if step == "supply":
            inv = w.node_inventory(a["node_id"])
            return all(inv.get(k, 0) >= v for k, v in p["stock_after"].items())
        if step.startswith("refuel"):
            return bool(asm and not _needed(asm, w.blueprints[asm.blueprint_id]))
        if step == "upload":
            return any(isinstance(r, dict) and r.get("name") == a["name"] for r in w.flight_software.values())
        if step == "bind" and asm:
            bound = asm.flight_programs.get(a["phase"])
            if isinstance(bound, dict):
                bound = bound.get("program_id") or bound.get("name")
            info = w.flight_software.get(bound, {})
            return bound == a["program_id"] or info.get("name") == a["program_id"]
        return False

    def _record_effect(self, w, pending):
        if pending["step"] in ("outbound", "return"):
            self.state["returns" if pending["step"] == "return" else "outbound"] += 1

    def tick(self, w: WorldView) -> str:
        """Use the host's sole Dispatcher. Never resend a possibly executed batch."""
        if not self.dx.require_human_approval:
            raise PermissionError("human approval required")
        st = self.state
        if st.get("halted"):
            return st["halted"]
        if self.dx.live and (w.stale or not w.company_id or w.stream_epoch is None):
            return "waiting for stream identity"
        if st.get("owner") and st["owner"] != [w.company_id, w.stream_epoch]:
            return "company or stream epoch changed, reconcile campaign"
        if self.dx.live:
            epoch = self.db.conn.execute(
                "SELECT stream_epoch,at_wall FROM epochs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if epoch:
                snap = self.db.conn.execute(
                    "SELECT tick,at_wall FROM state_snapshots ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if epoch[0] != w.stream_epoch or not snap or snap[1] < epoch[1] or snap[0] != w.snapshot_tick:
                    return "waiting for inventory from the current stream epoch"
        p = st.get("pending")
        if p and p["status"] != "awaiting_approval":
            try:
                confirmed = self._confirmed(w, p)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                confirmed = False
            if not confirmed:
                return f"waiting for observed {p['step']} effect ({p['status']})"
            self._record_effect(w, p)
            st["pending"] = None
            st["sequence"] = st.get("sequence", 0) + 1
            self.db.set_meta(self.key, st)
            return "confirmed " + p["step"]
        verdict, data = self.plan(w)
        if verdict != "act":
            return f"{verdict}: {data}"
        intent, batch, cost, meta = data
        step = meta["step"]
        if p and (p["batch"] != batch or p["usd"] != cost):
            return "plan changed while awaiting approval, reconcile prior request"
        scope = f"{self.key}:{w.company_id}:{w.stream_epoch}:{st.get('sequence', 0)}:{step}"
        pending = {"step": step, "batch": batch, "tick": w.tick, "epoch": w.stream_epoch,
                   "usd": cost, "status": "submitting"}
        if step == "deploy":
            kit = w.payload_kits[batch[0]["kit_id"]]
            pending["label"] = batch[0].get("label") or kit["label"]
        if step in ("return", "sell_export"):
            pending["stock_before"] = float(_stock(w, w.home_spaceport_id).get(EXPORT, 0))
        if step == "supply":
            inv = _stock(w, w.home_spaceport_id)
            after = {}
            for a in batch:
                k = a["commodity"]
                after[k] = after.get(k, inv.get(k, D(0))) + amount(a["delta_tonnes"])
            pending["stock_after"] = {k: float(v) for k, v in after.items()}
        if self.dx.live:
            st.update(owner=[w.company_id, w.stream_epoch], step=step, pending=pending)
            self.db.set_meta(self.key, st)
        key, status = self.dx.submit(scope, batch, w.tick, intent, estimated_usd=cost)
        if self.dx.live:
            pending.update(key=key, status=status)
            if status == "rate_limited":
                st["pending"] = p
            elif status == "rejected":
                st["halted"] = f"rejected {step}, inspect outbox before resuming"
            self.db.set_meta(self.key, st)
        return f"{step}: {status}"


def biopharma_targets(catalog: dict, batches: int = 12) -> dict[str, float]:
    """Read the live-format recipe. Twelve current batches yield 5.4 tonnes."""
    if type(batches) is not int or batches <= 0:
        raise ValueError("expected a positive number of batches")
    spec = next((r for r in catalog["recipes"] if r["id"] == EXPORT), None)
    if not spec or spec["required_module"] != "shipyard_core" or not spec.get("inputs"):
        raise ValueError("verify the current orbital recipe and required module")
    return {k: float(amount(v) * batches) for k, v in spec["inputs"].items()}


def rehearse_cargo(catalog=None):
    """Assume successful arrivals in a disposable logistics fixture, never fake qualification."""
    from ..strategy.playbook import playbook_blueprints
    from .nev_blitz import _blueprint_dry_mass_t

    cat = load_catalog() if catalog is None else catalog
    template = json.loads((Path(__file__).parents[2] / "tests/fixture_telemetry_t0.json").read_text())
    home = template["home_spaceport_id"]
    cfg = CargoShuttleConfig(targets_t=biopharma_targets(cat), max_outbound=3)
    ship = cfg.lifter_blueprint
    world = WorldView(
        tick=1,
        company_id="rehearsal",
        home_spaceport_id=home,
        cash=4e6,
        credit_debt=0,
        weather={"spaceport_id": home, "clearance": "clear"},
        assemblies={},
        blueprints={ship: template["blueprints"][ship]},
        inventories={home: {}, cfg.orbit: {}},
        flight_software={},
        snapshot_tick=1,
        pulse_tick=1,
        ingest_age_s=0,
        command_queue_len=0,
        stream_epoch=1,
        node_links={cfg.orbit: {"tier": "high_gain_pass"}},
    )
    for spec in PHASE_A_ORBITAL_KITS:
        name = spec["name"]
        world.payload_kits[name] = {
            "label": name,
            "node_id": home,
            "mass_t": _blueprint_dry_mass_t(cat, spec["frame"], spec["modules"]),
        }
    for name in ("albion-ascent", "albion-booster"):
        prog = registry.get(name)
        if not prog.qualified:
            return {"dry_run": True, "assumed_arrivals": False, "trips": [], "verdict": "wait",
                    "reason": f"{prog.version_name} needs human-reviewed qualification"}
        world.flight_software[name] = {"name": prog.version_name, "phase": prog.phase}
    trips = []
    sequence = []
    with tempfile.TemporaryDirectory(prefix="cargo-rehearsal-") as folder:
        db = GroundDB(Path(folder) / "offline.sqlite3")
        try:
            mission = CargoShuttleMission(cfg, db, Dispatcher(db, None, live=False), cat)
            source, orbit = world.inventories[home], world.inventories[cfg.orbit]
            # An offline logistics exercise, not a proof of profitable sourcing.
            # Never model an NPC purchase of the export rejected at live t3113.
            staged = {k: t for k, t in cfg.targets_t.items() if k not in EARTH_SPOT_INPUTS}
            source.update(staged)
            for _ in range(64):
                preview = mission.preview(world)
                if preview["verdict"] != "act":
                    break
                result = mission.tick(world)
                if not result.endswith("dry_run"):
                    raise RuntimeError(result)
                step = preview["step"]
                sequence.append(step)
                world.cash -= preview["estimated_usd"]
                for a in preview["actions"]:
                    if step == "build":
                        aid = a["label"]
                        world.assemblies[aid] = AssemblyView(
                            aid,
                            label=aid,
                            node_id=home,
                            blueprint_id=ship,
                            link_tier="high_gain_pass",
                            health=1,
                            fuel_total_t=0,
                            tanks_t={"lox": 0, "lh2": 0, "lch4": 0},
                        )
                    elif step == "supply":
                        k = a["commodity"]
                        source[k] = float(amount(source.get(k, 0)) + amount(a["delta_tonnes"]))
                    elif step == "refuel":
                        asm = world.assemblies[a["assembly_id"]]
                        for k in asm.tanks_t:
                            value = a[k + "_tonnes"]
                            source[k] = float(amount(source[k]) - amount(value))
                            asm.tanks_t[k] = value
                        asm.fuel_total_t = sum(asm.tanks_t.values())
                    elif step == "bind":
                        world.assemblies[a["assembly_id"]].flight_programs[a["phase"]] = a["program_id"]
                    elif step == "outbound":
                        mission.state["outbound"] += 1
                        world.assemblies[a["assembly_id"]].node_id = cfg.orbit
                        mass = D(0)
                        for k in a.get("kits", []):
                            kit = world.payload_kits[k]
                            mass += amount(kit["mass_t"])
                            kit["node_id"] = cfg.orbit
                        for k, v in a.get("cargo", {}).items():
                            mass += amount(v)
                            orbit[k] = float(amount(orbit.get(k, 0)) + amount(v))
                            source[k] = float(amount(source[k]) - amount(v))
                        trips.append(
                            {
                                "payload_t": float(mass),
                                "kits": a.get("kits", []),
                                "cargo": a.get("cargo", {}),
                                "azimuth_deg": a["launch_azimuth_deg"],
                            }
                        )
                    elif step == "deploy":
                        world.payload_kits.pop(a["kit_id"])
                    else:
                        raise RuntimeError(f"unexpected rehearsal step {step}")
                world.tick += 1
                world.snapshot_tick = world.pulse_tick = world.tick
            if world.payload_kits or any(orbit.get(k, 0) < v for k, v in cfg.targets_t.items()):
                raise RuntimeError(f"incomplete delivery: {preview.get('reason', 'step limit')}")
            # Deliberately separate the illustrative capsule from the outbound stock ledger.
            summary = playbook_blueprints(cat, spaceport_id=home)[cfg.return_blueprint]
            bp = {**summary["action"], "dry_mass_t": summary["dry_mass_t"]}
            order = VehicleModel.from_blueprint(bp).propellant_order()
            world.blueprints["capsule"] = bp
            world.assemblies["capsule"] = AssemblyView(
                "capsule",
                blueprint_id="capsule",
                node_id=cfg.orbit,
                link_tier="high_gain_pass",
                health=1,
                tanks_t=order,
                fuel_total_t=sum(order.values()),
            )
            orbit[EXPORT] = 6.0
            back = mission.preview(world)
            load = return_load_t(orbit[EXPORT], bp["dry_mass_t"], sum(order.values()), bp["cargo_capacity_t"])
            return {
                "dry_run": True,
                "assumed_arrivals": True,
                "assumed_preexisting_stock_excluded_from_cost_t": staged,
                "steps": sequence,
                "trips": trips,
                "estimated_lifter_fuel_and_stock_usd": round(4e6 - world.cash, 2),
                "supplied_t": {k: orbit[k] for k in cfg.targets_t},
                "illustrative_return_t": load,
                "illustrative_return_total_t": float(
                    amount(bp["dry_mass_t"]) + amount(sum(order.values())) + amount(load)
                ),
                "return_status": back.get("reason", back.get("step")),
            }
        finally:
            db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rehearse", required=True, action="store_true", help="simulate logistics offline")
    parser.parse_args()
    print(json.dumps(rehearse_cargo(), indent=2, allow_nan=False))
