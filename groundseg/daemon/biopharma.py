"""Opt-in, finite biopharma logistics profile. Never run alongside another scheduler.

Only the team operator stages/qualifies capsules. This profile can supply a packed
shipyard, deliver existing capsules and propellant, and sell *observed returns*.
The preview is local. A live outbound campaign also checks the public catalog
before committing resources. All actions still go through the scheduler's gate.
"""
from __future__ import annotations

import json
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR, localcontext

from .. import actions as A
from ..fsw import registry
from ..strategy.markets import MACRO_ELASTICITY
from ..strategy.revenue import ZERO_G_BASE_PRICES
from ..twin.vehicle import VehicleModel
from .cargo_shuttle import (
    EXPORT, TONNE_STEP, CargoShuttleConfig, CargoShuttleMission,
    _act, _needed, _ready, _stock, amount, biopharma_targets, floor_t,
)
from .control import EARTH_SPOT_INPUTS
from .nev_blitz import PHASE_A_ORBITAL_KITS

YARD = next(k for k in PHASE_A_ORBITAL_KITS if "shipyard_core" in k["modules"])
LAB_NAME = "albion_biopharma_lab_v2"


def export_gross(tonnes, world_supply, capacity):
    """Integrate the inverse demand curve over the entire sale before rounding."""
    with localcontext() as ctx:
        ctx.prec = 40
        quantity, supply, cap = map(amount, (tonnes, world_supply, capacity))
        if not cap:
            raise ValueError("demand capacity must be positive")
        k = amount(MACRO_ELASTICITY) / cap
        return amount(ZERO_G_BASE_PRICES[EXPORT]) * (1 + k*quantity/(1 + k*supply)).ln() / k


def _indicative_quote(db, tick, quantity):
    row = db.conn.execute(
        "SELECT tick,data FROM market_snapshots WHERE kind='macro' ORDER BY at_wall DESC,tick DESC LIMIT 1"
    ).fetchone()
    if not row or tick is None:
        return None
    try:
        data = json.loads(row["data"])
        observed = data.get("tick", row["tick"])
        if type(observed) is not int or not 0 <= tick - observed <= 5:
            return None
        sector = (data.get("macro_economy") or data)["sectors"]["zero_g_manufacturing"]
        value = export_gross(quantity, sector["tick_world_supply"], sector["demand_capacity"])
        return {"tick": observed, "tonnes": float(quantity),
                "hypothetical_gross_usd": float(value.quantize(D("0.01"), rounding=ROUND_FLOOR)),
                "assumptions": "Physical Earth return, same-tick demand, excludes costs. No stock implied."}
    except (TypeError, KeyError, ValueError, ArithmeticError, AttributeError):
        return None


def _batch_count(catalog, target):
    recipe = next((r for r in catalog["recipes"] if r["id"] == EXPORT), None)
    if not recipe or not amount(recipe["outputs"][EXPORT]):
        raise ValueError("missing or zero biopharma output")
    return int((amount(target) / amount(recipe["outputs"][EXPORT])).to_integral_value(rounding=ROUND_CEILING))


def campaign(catalog, *, cash_floor=750_000):
    # Bootstrap: 11.05 t yard + 30 t inputs for 24 batches + up to two
    # 5.715 t capsules with 2.5 t deorbit propellant each = 57.48 t in five lifts.
    one_trip = _batch_count(catalog, CargoShuttleConfig.min_return_t)
    return CargoShuttleConfig(
        campaign="biopharma", cash_floor_usd=cash_floor, kit_labels=(YARD["name"],),
        targets_t=biopharma_targets(catalog, 2 * one_trip), max_outbound=5, max_returns=2,
    )


def _kit_mass(kit, blueprint):
    measured = amount(kit.get("mass_t", kit.get("dry_mass_t")))
    dry = amount(blueprint.get("dry_mass_t"))
    if not dry or measured < dry:
        raise ValueError("packed mass inconsistent with blueprint")
    return measured


def _yard(bp):
    return (bp.get("frame") == YARD["frame"]
            and set(YARD["modules"]).issubset(bp.get("modules", [])))


def _is_lab_label(label):
    return label == YARD["name"] or str(label or "").startswith("albion-biopharma-")


class BiopharmaShuttle(CargoShuttleMission):
    """One ledger owns both directions. Hold on missing or conflicting observations."""

    def _launch_environment(self, w):
        if self.dx.live:
            # No /state resync or metered request. Refresh regional quotes before
            # sizing the flight as well as the local collision risk.
            try:
                catalog = self.dx.client.catalog()
            except Exception:
                return "current catalog unavailable"
            tick = catalog.get("tick")
            if type(tick) is not int or abs(w.tick - tick) > 3:
                return "stale catalog"
            self.catalog = catalog
        node = next((n for n in self.catalog["nodes"] if n["id"] == self.cfg.orbit), {})
        risk = node.get("collision_risk_pct")
        if type(risk) not in (float, int) or not 0 <= risk < 100:
            return "destination collision risk missing or at maximum"
        if self.db.conn.execute(
            "SELECT 1 FROM events WHERE tick BETWEEN ? AND ? AND upper(message) LIKE '%KESSLER%' "
            "AND instr(message,?) > 0 LIMIT 1",
            (w.tick - 500, w.tick, "at " + self.cfg.orbit + ":"),
        ).fetchone():
            return "recent Kessler loss at destination"
        return None

    def _stage_yard(self, w):
        matches = [(i, b) for i, b in w.blueprints.items() if b.get("name") == YARD["name"]]
        if not matches:
            return _act("register_yard", "Register the orbital shipyard",
                        [A.register_blueprint(YARD["name"], YARD["frame"], YARD["modules"])])
        if len(matches) != 1 or not _yard(matches[0][1]):
            return "halt", "inspect conflicting shipyard blueprint"
        bid, bp = matches[0]
        home = w.home_spaceport_id
        pad = next((s for s in self.catalog["earth_spaceports"] if s["id"] == home), None)
        lift = w.blueprints.get(self.cfg.lifter_blueprint) or {}
        if not pad or not 0 < amount(bp.get("dry_mass_t")) <= amount(lift.get("cargo_capacity_t")):
            return "halt", "check pad and shipyard fit before construction"
        price = amount(bp.get("import_cost")) * amount(pad["manufacturing_cost_mult"])
        if not price:
            return "halt", "missing shipyard price"
        return _act("pack_yard", f"Build one packed {YARD['name']} at {home}",
                    [A.build_assembly(bid, home, label=YARD["name"], packed=True)], price)

    def _remaining(self, w, stock):
        # Credit output in orbit once. Never buy more just because the lab has
        # turned feedstock into product while launches were in progress.
        recipe = next((r for r in self.catalog["recipes"] if r["id"] == EXPORT), None)
        if not recipe or recipe.get("required_module") != "shipyard_core" or not recipe.get("inputs"):
            raise ValueError("verify the orbital production recipe")
        output = amount(recipe["outputs"][EXPORT])
        remaining = self.cfg.max_returns - self.state["returns"]
        batches = max(D(0), amount(self.cfg.min_return_t) * remaining - stock.get(EXPORT, 0)) / output
        batches = batches.to_integral_value(rounding=ROUND_CEILING)
        return {k: amount(q) * batches for k, q in recipe["inputs"].items()}

    def _route(self, w):
        c = self.cfg
        home = w.home_spaceport_id
        if not 0 <= w.tick - w.snapshot_tick <= 1 or w.pulse_tick != w.tick or w.command_queue_len is None:
            return "wait", "need current telemetry and an observed inventory snapshot (no automatic resync)"
        inv, stock = _stock(w, home), _stock(w, c.orbit)
        unsold = amount(self.state.get("landed_t", 0))
        if unsold:
            if (inv.get(EXPORT, 0) < unsold or unsold > amount(c.max_return_t)
                    or floor_t(unsold) != unsold or self.state["returns"] <= self.state.get("sales", 0)):
                return "wait", "reconcile previously landed cargo at the home pad"
            return _act("sell_export", f"Sell {unsold} t physically returned biopharma at {home}",
                        [A.spot_trade(home, EXPORT, -float(unsold))])
        if self.state["returns"] >= c.max_returns:
            return "wait", "campaign complete, reconcile sale receipts before a new campaign"
        if self.dx.live and not registry.get("albion-capsule").qualified:
            return "wait", "qualify return software before committing to the live campaign"

        # Finished inventory may be recoverable even after the lab was lost.
        back = self._return(w)
        if back and back[0] in ("act", "halt"):
            return back

        yards, capsules, yard_kits, return_kits = [], [], [], []
        for asm in w.assemblies.values():
            bp = w.blueprints.get(asm.blueprint_id) or {}
            if asm.in_transit and (asm.blueprint_id == c.lifter_blueprint
                                   or bp.get("name") == c.return_blueprint or _is_lab_label(asm.label)):
                return "wait", "campaign vehicle in transit"
            if _is_lab_label(asm.label) or bp.get("name") in (YARD["name"], LAB_NAME):
                if asm.node_id == home and not _yard(bp) and str(asm.label).startswith("albion-biopharma-"):
                    # The original domestic fabricator is not an orbital lab.
                    continue
                if not _yard(bp) or asm.node_id != c.orbit:
                    return "wait", "inspect existing shipyard location and modules before another build"
                yards.append(asm)
            if asm.node_id == c.orbit and bp.get("name") == c.return_blueprint:
                capsules.append(asm)
        for kid, kit in sorted(w.payload_kits.items()):
            bp = w.blueprints.get(kit.get("blueprint_id")) or {}
            label = kit.get("label")
            is_yard = _is_lab_label(label) or bp.get("name") in (YARD["name"], LAB_NAME)
            if not is_yard and bp.get("name") != c.return_blueprint:
                continue
            if is_yard and not _yard(bp):
                return "halt", "staged lab is missing a verified shipyard_core blueprint"
            if not label or sum(k.get("label") == label for k in w.payload_kits.values()) != 1:
                return "halt", "missing or duplicate mission kit label"
            if kit.get("in_transit") or kit.get("node_id") not in (home, c.orbit):
                return "wait", "mission kit in transit or outside this route"
            _kit_mass(kit, bp)
            (yard_kits if is_yard else return_kits).append((kid, kit, bp))
        if len(yard_kits) + len(yards) > 1:
            return "wait", "multiple labs, select one route before dispatch"
        for kid, kit, bp in return_kits:
            if kit["node_id"] == c.orbit:
                if not registry.get("albion-capsule").qualified:
                    return "wait", "capsule requires approved HITL qualification before deployment"
                if not w.is_high_gain(c.orbit):
                    return "wait", f"deploy at next pass {w.next_pass_tick(c.orbit)}"
                return _act("deploy", f"Deploy {kit['label']} at {c.orbit}",
                            [A.deploy_kit(kid, label=kit["label"])])

        if stock.get(EXPORT, 0) >= amount(c.min_return_t) and not capsules and not return_kits:
            return "wait", "stage a qualified return capsule for existing product"
        targets = self._remaining(w, stock)
        # Do not order or deploy a lab without physical access to its inputs.
        # An open order, another company's offer or expected output is not stock.
        if stock.get(EXPORT, 0) < amount(c.min_return_t):
            recipe = next(r for r in self.catalog["recipes"] if r["id"] == EXPORT)
            batches = _batch_count(self.catalog, amount(c.min_return_t) - stock.get(EXPORT, 0))
            missing = [k for k, q in recipe["inputs"].items() if k not in EARTH_SPOT_INPUTS
                       and stock.get(k, 0) + inv.get(k, 0) < amount(q) * batches]
            if missing:
                return "wait", "source actual feedstock before spending: " + ", ".join(sorted(missing))
        if not yards and not yard_kits and stock.get(EXPORT, 0) < amount(c.min_return_t):
            if self.state["outbound"] or self.state.get("packed_yard"):
                return "wait", "reconcile missing shipyard"
            reason = self._launch_environment(w)
            return ("wait", reason) if reason else self._stage_yard(w)
        for kid, kit, bp in yard_kits:
            if kit["node_id"] == c.orbit:
                if not w.is_high_gain(c.orbit):
                    return "wait", f"deploy at next pass {w.next_pass_tick(c.orbit)}"
                return _act("deploy", f"Deploy {kit['label']} at {c.orbit}",
                            [A.deploy_kit(kid, label=kit["label"])])
        if yards:
            lab = yards[0]
            if (not _ready(lab) or lab.health <= .05 or lab.bus_temp_k is None
                    or not 238 <= lab.bus_temp_k <= 345):
                return "wait", "inspect lab health, temperature and attached vehicles"
            if lab.policy.get("recipe") not in (None, "", EXPORT, "idle"):
                return "wait", "existing lab has another production assignment"
            if lab.policy.get("enabled") is False:
                return "wait", "operator-disabled lab needs review"
            if lab.policy.get("recipe") != EXPORT:
                if lab.link_tier not in (None, "high_gain_pass") or not w.is_high_gain(c.orbit):
                    return "wait", "wait for lab pass"
                return _act("recipe", f"Configure {lab.assembly_id} for biopharma",
                            [A.set_policy(lab.assembly_id, recipe=EXPORT, duty_cycle=1.0, enabled=True)])
        if self.state["outbound"] >= c.max_outbound:
            return back or ("wait", "outbound sortie limit reached")
        labels = [k["label"] for _, k, _ in yard_kits]
        reserve = {}
        slots = c.max_returns - self.state["returns"] - len(capsules)
        if not labels and return_kits and slots > 0:
            if not registry.get("albion-capsule").qualified:
                return "wait", "capsule requires approved HITL qualification before transport"
            _, kit, bp = return_kits[0]
            labels.append(kit["label"])
            order = VehicleModel.from_blueprint(bp).propellant_order()
            if not order or not (bp.get("heatshield") or {}).get("has_chutes"):
                return "halt", "missing capsule stage or parachutes"
            reserve = {k: amount(q).quantize(TONNE_STEP, rounding=ROUND_CEILING) for k, q in order.items()}
        # If a capsule was staged separately, include missing deorbit fuel too.
        if not labels and capsules:
            for asm in capsules:
                if _ready(asm):
                    for k, v in _needed(asm, w.blueprints[asm.blueprint_id]).items():
                        reserve[k] = reserve.get(k, D(0)) + v
        reserve = {k: max(D(0), v - stock.get(k, 0)) for k, v in reserve.items()}
        if not labels and not capsules and not return_kits and self.state["outbound"] >= 2:
            return "wait", "stage a qualified return capsule before more feedstock launches"
        verdict, payload = self._manifest(w, home, labels=labels, targets=targets, reserve=reserve)
        if verdict != "load":
            return back or (verdict, payload)
        reason = self._launch_environment(w)
        if reason:
            return "wait", reason
        return self._outbound(w, home, payload)

    def _confirmed(self, w, p):
        if (w.snapshot_tick is None or w.snapshot_tick <= p["tick"] or w.command_queue_len != 0 or w.command_queue
                or w.snapshot_tick > w.tick or p.get("epoch", w.stream_epoch) != w.stream_epoch
                or {w.home_spaceport_id, self.cfg.orbit}.intersection(w.redacted_inventory_nodes)):
            return False
        action = p["batch"][0]
        if p["step"] == "register_yard":
            return any(b.get("name") == action["name"] and _yard(b) for b in w.blueprints.values())
        if p["step"] == "pack_yard":
            return any(k.get("label") == action["label"] and k.get("node_id") == action["node_id"]
                       and k.get("blueprint_id") == action["blueprint_id"] for k in w.payload_kits.values())
        if p["step"] == "recipe":
            lab = w.assemblies.get(action["assembly_id"])
            return bool(lab and lab.policy.get("recipe") == EXPORT and lab.policy.get("enabled") is not False)
        if p["step"] in ("sell_export", "return"):
            now = _stock(w, w.home_spaceport_id).get(EXPORT, D(0))
            before = amount(p["stock_before"])
            if p["step"] == "sell_export":
                if now > before - amount(-action["delta_tonnes"]) + D("0.000000001"):
                    return False
                # A transfer or a disappeared inventory row is not a sale.
                return bool(self.db.conn.execute(
                    "SELECT 1 FROM action_receipts WHERE stream_epoch=? AND tick BETWEEN ? AND ? "
                    "AND ok=1 AND lower(summary) LIKE 'sold %' AND instr(lower(summary),?) > 0 "
                    "AND instr(summary,?) > 0 LIMIT 1",
                    (w.stream_epoch, p["tick"], w.snapshot_tick, EXPORT, w.home_spaceport_id),
                ).fetchone())
            if now - before + D("0.000000001") < amount(action["cargo"][EXPORT]):
                return False
        return super()._confirmed(w, p)

    def _record_effect(self, w, pending):
        super()._record_effect(w, pending)
        if pending["step"] == "pack_yard":
            self.state["packed_yard"] = True
        elif pending["step"] == "return":
            cargo = amount(pending["batch"][0]["cargo"][EXPORT])
            available = _stock(w, w.home_spaceport_id).get(EXPORT, D(0))
            self.state["landed_t"] = float(floor_t(min(cargo, available)))
        elif pending["step"] == "sell_export":
            self.state["landed_t"] = 0
            self.state["sales"] = self.state.get("sales", 0) + 1

    def progress(self, w):
        """Read only. Show the real campaign's pending step across CLI restarts."""
        saved = self.db.get_meta(self.key, {}) or {}
        for key in ("outbound", "returns", "sales", "landed_t", "packed_yard"):
            if key in saved:
                self.state[key] = saved[key]
        result = dict(tick=w.tick, snapshot_tick=w.snapshot_tick, stream_epoch=w.stream_epoch,
                      home=w.home_spaceport_id, destination=self.cfg.orbit,
                      outbound=self.state["outbound"], outbound_limit=self.cfg.max_outbound,
                      returns=self.state["returns"], return_limit=self.cfg.max_returns,
                      sales=self.state.get("sales", 0),
                      capsule_qualified=registry.get("albion-capsule").qualified)
        pending = saved.get("pending")
        if saved.get("owner") and saved["owner"] != [w.company_id, w.stream_epoch]:
            preview = {"verdict": "halt", "reason": "reconcile company or stream epoch change"}
        elif saved.get("halted"):
            preview = {"verdict": "halt", "reason": saved["halted"]}
        elif pending:
            preview = {"verdict": "wait", "step": pending["step"], "status": pending["status"],
                       "since_tick": pending["tick"]}
            if pending["status"] == "awaiting_approval":
                preview["current_plan_matches"] = self.preview(w).get("actions") == pending["batch"]
        else:
            preview = self.preview(w)
        if "actions" in preview:
            preview["actions"] = [{k: v for k, v in a.items() if k != "source"} for a in preview["actions"]]
        quantity = self.state.get("landed_t") or self.cfg.min_return_t
        batches = _batch_count(self.catalog, self.cfg.min_return_t)
        return {**result, "preview": preview,
                "minimum_return_inputs_t": biopharma_targets(self.catalog, batches),
                "indicative_sale": _indicative_quote(self.db, w.tick, quantity)}
