"""Autonomous NEV Blitz & RFP Sniper automation profile for Space Race.

Plugs into `FleetScheduler` + `Daemon` (`groundseg.daemon.missions` / `groundseg.daemon.control`):
  * `NevBlitzConfig`: configuration for cash floor, RFP sniper, beamed solar power fleet,
    orbital AI compute fleet, Venture Credit scaling, and passive utility/peering monetization.
  * `RfpSniperMission`: monitors local SQLite `rfps` market snapshots via `strategy/rfps.py`,
    filters open/unbid/profitable RFPs approaching `bid_deadline_tick`, evaluates via
    `evaluate_rfp()`, persists bid deduplication in DB meta, and submits validated
    `submit_rfp_bid` batches through `Dispatcher.submit(..., estimated_usd=bond_usd)`.
  * `RevenueFleetMission`: post-orbit revenue engine orchestrating:
      (a) Recovered booster utilization (`w.recovered_boosters` -> -62% Stage 1 build discount)
      (b) Beamed solar power satellites (`solar_power_transmitter` + `solar_array` + `radiator`
          + `battery_bank` + `albion-site-guardian`) ranked by `beamed_power_roi()`
      (c) Orbital compute clusters (`compute_cluster` sized to downlink bandwidth & thermal
          margin + `albion-site-guardian`) ranked by `orbital_compute_roi()`
      (d) Post-orbit Venture Credit scaling via `credit_decision()` up to $2.5M when net-NEV
          positive (passing exact 2% origination cost to `Dispatcher`)
      (e) Utility tariff & peering optimization (`set_peering_policy`, `set_utility_tariff`,
          `set_earth_pad_tariff`) for passive revenue.
  * `build_nev_blitz_scheduler(...) -> FleetScheduler`: ready-to-run scheduler with
    `FaultResponder`, `FirstOrbitMission` (10), `RfpSniperMission` (20), and
    `RevenueFleetMission` (30).
  * `plan_nev_blitz(...) -> dict`: pure read-only dry-run preview.

CRITICAL SAFETY INVARIANT:
  This module NEVER imports or calls `SpaceRaceClient` directly and NEVER bypasses
  `Dispatcher` or `ApprovalGate`. Every mutation goes through `Dispatcher.submit(...)` so
  Navasini or Karan's human approval gatekeeper intercepts all live launches and spending.
"""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import asdict, dataclass
from typing import Any

from .. import actions as A
from ..astro.azimuth import solve_azimuth
from ..db import GroundDB
from ..fsw import registry
from ..twin.vehicle import VehicleModel
from ..strategy.markets import analyze_macro_curves
from ..strategy.revenue import (
    COMPUTE_IMPORT_COST_USD,
    COMPUTE_KBPS_PER_PFLOP,
    COMPUTE_NET_HEAT_KW,
    COMPUTE_NOMINAL_PFLOPS,
    COMPUTE_POWER_KW,
    CREDIT_CEILING_ORBIT_USD,
    CREDIT_ORIGINATION_FEE_RATE,
    FRAME_ORBITAL_IMPORT_COST_USD,
    RADIATOR_IMPORT_COST_USD,
    RADIATOR_REJECT_KW,
    SOLAR_ARRAY_IMPORT_COST_USD,
    SOLAR_ARRAY_POWER_KW,
    TX_IMPORT_COST_USD,
    TX_NET_HEAT_KW,
    beamed_power_roi,
    credit_decision,
    earth_pad_tariff_plan,
    nev_report,
    orbital_beam_coupling,
    orbital_compute_roi,
    peering_policy_plan,
    utility_tariff_plan,
)
from ..strategy.playbook import (
    EARTH_CHUTE_MAX_MASS_T,
    plan_tollbooth_and_intel,
    playbook_blueprints,
    recommend_next_plays,
)
from ..strategy.rfps import RFP_BOND_FRAC, evaluate_rfp, list_open_rfps
from .control import (
    MAX_ATTEMPTS,
    RECEIPT_TIMEOUT_TICKS,
    Dispatcher,
    FaultResponder,
    FirstOrbitConfig,
    FirstOrbitMission,
    _brief,
    count_surface_launches,
    deferred_execute_tick,
    estimate_spot_buy_cost,
    match_receipts,
)
from .missions import FleetScheduler
from .world import WorldView, build_world, receipts_after

log = logging.getLogger("groundseg.nev_blitz")

# Physics / economy constants matching spacerace-docs/actions.md & catalog.json
BOOSTER_STAGE1_REUSE_DISCOUNT = 0.62
DEFAULT_BEAMED_ENERGY_PRICE_MWH = 480.0
DEFAULT_ORBITAL_COMPUTE_PRICE_PFLOP = 620.0
BATTERY_BANK_IMPORT_COST_USD = 16_000.0
FRAME_STATIC_IMPORT_COST_USD = 18_000.0
ORBITAL_FRAME_SLOT_CAP = 8
STATIC_FRAME_SLOT_CAP = 12

# Commodities that Earth spot_trade NEVER sells (must be mined/refined off-Earth or bought P2P)
EARTH_NON_BUYABLE_COMMODITIES = frozenset({
    "regolith",
    "water_ice",
    "rare_earths",
    "refined_rare",
    "thorium_isotopes",
    "pgms",
    "zero_g_semiconductors",
    "zblan_fiber",
    "zero_g_biopharma",
})

# Intrinsically vacuum-only components. Fabrication inputs are separate from import rules.
ORBITAL_FAB_ONLY_MODULES = frozenset({
    "frame_shipyard",
    "ntp_thruster",
    "ion_thruster",
    "nuclear_core",
})

# Phase A Earth cash-buildable orbital infrastructure PayloadKits (<= 13.5 t Starter Lifter fit, zero off-Earth BOM)
PHASE_A_ORBITAL_KITS: tuple[dict[str, Any], ...] = (
    # Shipyard first: all three zero-G export recipes require shipyard_core (catalog);
    # the fabricator cannot run them.
    {
        "name": "albion-leo-shipyard",
        "frame": "frame_orbital",
        "modules": ["shipyard_core", "solar_array", "radiator", "battery_bank"],
        "role": "phase_a_orbital_shipyard",
        "expected_rev_per_tick_usd": 2_400.0,
    },
    {
        "name": "albion-leo-fab",
        "frame": "frame_orbital",
        "modules": ["fabricator", "solar_array", "radiator", "battery_bank"],
        "role": "phase_a_orbital_fab",
        "expected_rev_per_tick_usd": 1_800.0,
    },
)

POWER_CANDIDATE_NODES = ("geo_ring", "sso_polar", "meo_ring", "leo_return")
COMPUTE_CANDIDATE_NODES = ("leo_return", "leo_equatorial", "sso_polar", "geo_ring")

# Conservative default downlink bandwidths (kbps) when no node_link telemetry exists yet
DEFAULT_NODE_BANDWIDTH_KBPS: dict[str, float] = {
    "leo_return": 150_000.0,
    "leo_equatorial": 150_000.0,
    "leo_freeflyer": 150_000.0,
    "sso_polar": 120_000.0,
    "meo_ring": 75_000.0,
    "geo_ring": 50_000.0,
}

# Conservative nominal bus temperatures (K) for sized orbital compute buses
DEFAULT_NODE_BUS_TEMP_K: dict[str, float] = {
    "leo_return": 295.0,
    "leo_equatorial": 298.0,
    "leo_freeflyer": 295.0,
    "sso_polar": 288.0,
    "meo_ring": 282.0,
    "geo_ring": 280.0,
}


@dataclass
class NevBlitzConfig:
    """Configuration for the NEV Blitz hackathon automation profile."""

    cash_floor_usd: float = 750_000.0
    enable_rfp_sniper: bool = True
    enable_power_fleet: bool = True
    enable_compute_fleet: bool = True
    enable_credit_scaling: bool = True
    target_power_node: str = "geo_ring"
    target_compute_node: str = "leo_return"
    max_rfp_bids_per_tick: int = 2
    allow_unqualified: bool = False
    # Secondary tuning knobs (all safely defaulted)
    rfp_target_margin: float = 0.25
    rfp_snipe_window_ticks: int = 120
    power_tx_count: int = 2
    max_power_sats: int = 2
    max_compute_sats: int = 2
    enable_utility_optimization: bool = True
    max_auto_relay_fee: float = 250.0
    max_auto_pad_fee: float = 25_000.0
    credit_horizon_ticks: int = 250
    site_autonomy_program: str = "albion-site-guardian"
    build_packed: bool = False
    # Winning Playbook extensions (Zero-G crafting/return + Tollbooth & Survey Intel)
    enable_zero_g_return: bool = True
    enable_tollbooth_intel: bool = True
    zero_g_recipe: str = "zero_g_biopharma"
    zero_g_return_min_tonnes: float = 2.0
    zero_g_return_max_tonnes: float = 5.5
    capsule_program: str = "albion-capsule"


# --------------------------------------------------------------------------- shared helpers
def _is_earth_node(node_id: str | None) -> bool:
    return bool(node_id and (node_id == "earth" or node_id.startswith("earth_")))


def _home_spaceport(w: WorldView, catalog: dict) -> str:
    if w.home_spaceport_id:
        return w.home_spaceport_id
    for asm in w.assemblies.values():
        if asm.node_id and asm.node_id.startswith("earth_"):
            return asm.node_id
    ports = catalog.get("earth_spaceports") or []
    if ports and isinstance(ports[0], dict) and ports[0].get("id"):
        return str(ports[0]["id"])
    return "earth_jiuquan"


def _manufacturing_cost_mult(catalog: dict, spaceport_id: str) -> float:
    for p in catalog.get("earth_spaceports") or []:
        if isinstance(p, dict) and p.get("id") == spaceport_id:
            return float(p.get("manufacturing_cost_mult", 1.0))
    return 1.0


def _module_import_costs(catalog: dict) -> dict[str, float]:
    costs: dict[str, float] = {
        "frame_orbital": FRAME_ORBITAL_IMPORT_COST_USD,
        "frame_static": FRAME_STATIC_IMPORT_COST_USD,
        "solar_power_transmitter": TX_IMPORT_COST_USD,
        "solar_array": SOLAR_ARRAY_IMPORT_COST_USD,
        "radiator": RADIATOR_IMPORT_COST_USD,
        "battery_bank": BATTERY_BANK_IMPORT_COST_USD,
        "compute_cluster": COMPUTE_IMPORT_COST_USD,
    }
    for m in catalog.get("modules") or []:
        if isinstance(m, dict) and m.get("kind") and m.get("import_cost") is not None:
            costs[str(m["kind"])] = float(m["import_cost"])
    return costs


def _module_catalog_map(catalog: dict) -> dict[str, dict[str, Any]]:
    return {
        str(m["kind"]): m
        for m in (catalog.get("modules") or [])
        if isinstance(m, dict) and m.get("kind")
    }


def blueprint_bom(catalog: dict, frame: str, modules: list[str]) -> dict[str, float]:
    """Compute physical fabrication BOM (tonnes) for `[frame, *modules]` from `catalog.json`."""
    cmap = _module_catalog_map(catalog)
    field_to_com = (
        ("fab_parts_t", "structural_parts"),
        ("fab_avionics_t", "avionics"),
        ("fab_rare_t", "refined_rare"),
        ("fab_semiconductors_t", "zero_g_semiconductors"),
        ("fab_pgms_t", "pgms"),
        ("fab_thorium_t", "thorium_isotopes"),
    )
    totals: dict[str, float] = {}
    for kind in [frame, *modules]:
        spec = cmap.get(str(kind)) or {}
        for fkey, com in field_to_com:
            val = float(spec.get(fkey) or 0.0)
            if val > 0.0:
                totals[com] = round(totals.get(com, 0.0) + val, 4)
    return totals


def requires_orbital_fabrication(catalog: dict, frame: str, modules: list[str], *,
                                 solar_area_m2: float = 0.0, vacuum_only: bool = False) -> bool:
    """Earth import eligibility, independent of the local fabrication BOM.

    The area limit is for explicit design area, not solar_array module count
    or panel output in kW. Server blueprint restrictions always win.
    """
    if vacuum_only or not math.isfinite(solar_area_m2) or not 0 <= solar_area_m2 <= 300:
        return True
    cmap = _module_catalog_map(catalog)
    tx = modules.count("solar_power_transmitter")
    if tx > 1 or (tx and float((cmap.get("solar_power_transmitter") or {}).get("power_gen_kw") or 420) > 420):
        return True
    return any(k in ORBITAL_FAB_ONLY_MODULES or (cmap.get(k) or {}).get("vacuum_only")
               for k in [frame, *modules])


def _blueprint_dry_mass_t(catalog: dict, frame: str, modules: list[str]) -> float:
    cmap = _module_catalog_map(catalog)
    return round(sum(float((cmap.get(str(k)) or {}).get("mass_t") or 0.0) for k in [frame, *modules]), 3)


def _inventory_covers_bom(inv: dict[str, float], bom: dict[str, float]) -> bool:
    return all(float(inv.get(com, 0.0)) + 1e-6 >= float(qty) for com, qty in bom.items())


def discover_orbital_shipyards(db: GroundDB, w: WorldView) -> list[dict[str, Any]]:
    """Return operational own orbital shipyards and public rival orbital shipyards from SQLite."""
    yards: list[dict[str, Any]] = []
    seen_aids: set[str] = set()

    # 1. Own operational off-Earth shipyards (`use_local_fabrication=True`, $0 fee)
    for aid in sorted(w.assemblies):
        asm = w.assemblies[aid]
        if asm.in_transit or not asm.node_id or _is_earth_node(asm.node_id):
            continue
        bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
        mods = set((bp or {}).get("modules") or [])
        if (
            "shipyard_core" in mods
            or (bp or {}).get("frame") == "frame_shipyard"
            or float((bp or {}).get("shipyard_capacity_t") or 0.0) > 0.0
        ):
            yards.append({
                "mode": "local",
                "assembly_id": aid,
                "node_id": str(asm.node_id),
                "fee_per_t": 0.0,
            })
            seen_aids.add(aid)

    # 2. Public rival orbital shipyards (`commission_shipyard_build`) from `/v1/rfps` `public_utilities` or `utilities`
    my_id = str(w.company_id or db.get_meta("company_id") or "")
    for snap_kind in ("rfps", "utilities", "listings"):
        snap = db.latest_market_snapshot(snap_kind)
        if not isinstance(snap, dict):
            continue
        entries = snap.get("public_utilities") or snap.get("utilities") or snap.get("shipyards") or []
        if not isinstance(entries, list):
            continue
        for u in entries:
            if not isinstance(u, dict):
                continue
            aid = str(u.get("assembly_id") or u.get("id") or "")
            node_id = str(u.get("node_id") or "")
            owner = str(u.get("company_id") or u.get("owner_id") or "")
            if not aid or not node_id or _is_earth_node(node_id) or aid in seen_aids:
                continue
            if owner and my_id and owner == my_id:
                continue
            tariff = (
                u.get("tariff")
                if isinstance(u.get("tariff"), dict)
                else (u.get("utility_tariff") if isinstance(u.get("utility_tariff"), dict) else u)
            )
            if tariff.get("public_access") is False:
                continue
            fee = tariff.get("shipyard_fee_per_t", u.get("shipyard_fee_per_t"))
            cap = float(u.get("shipyard_capacity_t") or 0.0)
            if fee is None and cap <= 0.0 and str(u.get("service_kind") or "") != "shipyard":
                continue
            fee_val = float(fee) if fee is not None else 5_000.0
            if fee_val < 0.0:
                continue
            yards.append({
                "mode": "commission",
                "assembly_id": aid,
                "node_id": node_id,
                "fee_per_t": fee_val,
                "owner_id": owner or None,
            })
            seen_aids.add(aid)

    yards.sort(key=lambda y: (0 if y["mode"] == "local" else 1, float(y["fee_per_t"]), y["node_id"], y["assembly_id"]))
    return yards


def _match_build_receipts_with_fallback(
    db: GroundDB,
    batch: list[dict],
    posted_tick: int,
    claimed: set[str],
    *,
    epoch: int | None = None,
    extra_terms: list[str] | None = None,
) -> list[dict | None]:
    """Match receipts via `match_receipts`, plus fallback matching by `blueprint_name`/`blueprint_id`/`label`."""
    hits = match_receipts(db, batch, posted_tick, claimed, epoch=epoch)
    if all(h is not None for h in hits):
        return hits

    rs = [
        r for r in receipts_after(db, posted_tick - 1 if posted_tick else -1, epoch=epoch)
        if f"{r['epoch']}:{r['seq']}" not in claimed
    ]
    if not rs:
        return hits

    extra_lc = [str(t).lower() for t in (extra_terms or []) if t]
    for i, (a, h) in enumerate(zip(batch, hits)):
        if h is not None:
            continue
        kind = a.get("kind")
        if kind in ("build_assembly", "commission_shipyard_build"):
            terms = [
                str(x).lower()
                for x in (a.get("label"), a.get("blueprint_id"), a.get("shipyard_assembly_id"))
                if x
            ] + extra_lc
        elif kind == "launch_transit":
            terms = [
                t
                for t in (
                    "orbit achieved",
                    "trn-",
                    "flt-",
                    "launched",
                    "transit",
                    str(a.get("destination_node") or "").lower(),
                    "scrub",
                    "abort",
                    "failed",
                    "launch",
                )
                if t
            ]
        elif kind == "deploy_kit":
            terms = [
                t
                for t in (
                    str(a.get("kit_id") or "").lower(),
                    str(a.get("label") or "").lower(),
                    "deployed",
                )
                if t
            ]
        else:
            continue
        if not terms:
            continue
        matched = None
        for r in rs:
            hay = " ".join(str(r.get(k) or "") for k in ("summary", "created_id", "target_node")).lower()
            if any(t in hay for t in terms):
                matched = r
                break
        if matched is not None:
            rs.remove(matched)
            claimed.add(f"{matched['epoch']}:{matched['seq']}")
            hits[i] = matched
    return hits


def _earth_orbit_achieved(db: GroundDB, w: WorldView) -> bool:
    """True once company has achieved Earth orbit (score flag, orbital assembly, or ascent playback)."""
    if bool((w.score or {}).get("earth_orbit_achieved")):
        return True
    for asm in w.assemblies.values():
        if asm.node_id and not _is_earth_node(asm.node_id):
            return True
    row = db.conn.execute(
        "SELECT 1 FROM flights WHERE phase='ascent' AND outcome='success' LIMIT 1"
    ).fetchone()
    return row is not None


def _macro_clearing_prices(db: GroundDB, catalog: dict) -> dict[str, float]:
    """Read live macro clearing prices from local SQLite, falling back to catalog/constants."""
    macro = analyze_macro_curves(db)
    curves = macro.get("curves") or {}
    cat_sectors = ((catalog.get("macro_economy") or {}).get("sectors") or {})

    beamed_price = DEFAULT_BEAMED_ENERGY_PRICE_MWH
    if "beamed_energy" in curves and curves["beamed_energy"].get("clearing_price_usd") is not None:
        beamed_price = float(curves["beamed_energy"]["clearing_price_usd"])
    elif isinstance(cat_sectors.get("beamed_energy"), dict):
        beamed_price = float(
            cat_sectors["beamed_energy"].get("clearing_price_usd")
            or cat_sectors["beamed_energy"].get("base_price_usd")
            or DEFAULT_BEAMED_ENERGY_PRICE_MWH
        )

    compute_price = DEFAULT_ORBITAL_COMPUTE_PRICE_PFLOP
    if "orbital_compute" in curves and curves["orbital_compute"].get("clearing_price_usd") is not None:
        compute_price = float(curves["orbital_compute"]["clearing_price_usd"])
    elif isinstance(cat_sectors.get("orbital_compute"), dict):
        compute_price = float(
            cat_sectors["orbital_compute"].get("clearing_price_usd")
            or cat_sectors["orbital_compute"].get("base_price_usd")
            or DEFAULT_ORBITAL_COMPUTE_PRICE_PFLOP
        )

    return {
        "beamed_energy_usd_per_mwh": round(beamed_price, 4),
        "orbital_compute_usd_per_pflop_tick": round(compute_price, 4),
    }


def _estimate_rfp_cost(rfp: dict[str, Any], catalog: dict, w: WorldView) -> float:
    """Conservative USD delivery/fulfillment cost estimate for an open RFP."""
    explicit = rfp.get("estimated_cost_usd")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and math.isfinite(float(explicit)):
        return max(0.0, float(explicit))

    home_sp = _home_spaceport(w, catalog)
    ceiling = float(
        rfp.get("ceiling_payout")
        or rfp.get("max_payout")
        or rfp.get("payout_ceiling")
        or rfp.get("ceiling_usd")
        or rfp.get("payout")
        or 0.0
    )

    commodity = rfp.get("commodity")
    qty = rfp.get("quantity", rfp.get("target_quantity"))
    node_id = str(rfp.get("node_id") or rfp.get("destination_node") or "")
    if commodity and isinstance(qty, (int, float)) and float(qty) > 0:
        q = float(qty)
        spot_usd = estimate_spot_buy_cost(catalog, home_sp, str(commodity), q)
        rideshare_per_t = float(
            ((catalog.get("economy") or {}).get("company") or {}).get("commercial_rideshare_per_t", 9_500.0)
        )
        if _is_earth_node(node_id) or not node_id:
            ops_overhead = 25_000.0
        elif node_id.startswith("leo_") or node_id in ("sso_polar", "meo_ring", "geo_ring"):
            ops_overhead = 55_000.0
        elif any(k in node_id for k in ("moon", "llo", "lunar", "eml", "shackleton", "malapert")):
            ops_overhead = 120_000.0
        else:
            ops_overhead = 240_000.0
        return round(spot_usd + q * rideshare_per_t + ops_overhead, 2)

    min_kw = rfp.get("min_kw")
    if isinstance(min_kw, (int, float)) and float(min_kw) > 0:
        units = max(1, math.ceil(float(min_kw) / 140.0))
        return round(60_000.0 + units * 45_000.0, 2)

    # Fallback: conservative 45% cost ratio of ceiling payout (ensures realistic margin evaluation)
    return round(max(0.0, 0.45 * ceiling), 2)


def analyze_recovered_boosters(w: WorldView, catalog: dict) -> dict[str, Any]:
    """Inspect `w.recovered_boosters` for the -62% Stage 1 build discount and matching blueprints."""
    home_sp = _home_spaceport(w, catalog)
    mfg_mult = _manufacturing_cost_mult(catalog, home_sp)
    boosters = list(w.recovered_boosters or [])

    reusable_bps: list[dict[str, Any]] = []
    for bp_id, bp in sorted((w.blueprints or {}).items()):
        if not isinstance(bp, dict):
            continue
        stages = bp.get("stages") or []
        has_reusable_s1 = bool(stages and isinstance(stages[0], dict) and stages[0].get("reusable"))
        has_booster = bool(bp.get("has_booster_stage"))
        if not (has_reusable_s1 or (has_booster and bp.get("frame") == "frame_launcher")):
            continue
        raw_cost = float(bp.get("import_cost") or 200_000.0)
        full_cost = raw_cost * mfg_mult
        if stages and all(isinstance(s, dict) for s in stages):
            s1_dry = float(stages[0].get("dry_mass_t") or 0.0)
            tot_dry = sum(float(s.get("dry_mass_t") or 0.0) for s in stages)
            s1_share = (s1_dry / tot_dry) if tot_dry > 0 else 0.70
        else:
            s1_share = 0.70
        s1_share = max(0.35, min(0.85, s1_share))
        savings_usd = full_cost * s1_share * BOOSTER_STAGE1_REUSE_DISCOUNT
        discounted_cost = max(0.0, full_cost - savings_usd)
        reusable_bps.append({
            "blueprint_id": bp_id,
            "name": str(bp.get("name") or bp_id),
            "spaceport_id": home_sp,
            "full_build_cost_usd": round(full_cost, 2),
            "stage1_cost_share": round(s1_share, 4),
            "discount_rate": BOOSTER_STAGE1_REUSE_DISCOUNT,
            "savings_usd": round(savings_usd, 2),
            "discounted_build_cost_usd": round(discounted_cost, 2),
        })

    reusable_bps.sort(key=lambda x: x["discounted_build_cost_usd"])
    return {
        "recovered_count": len(boosters),
        "discount_rate": BOOSTER_STAGE1_REUSE_DISCOUNT,
        "boosters": boosters,
        "home_spaceport_id": home_sp,
        "matching_blueprints": reusable_bps,
        "best_blueprint": reusable_bps[0] if reusable_bps else None,
    }


def design_power_satellite_option(
    node_id: str,
    catalog: dict,
    *,
    spaceport_id: str,
    tx_count: int = 2,
    macro_price_per_mwh: float = DEFAULT_BEAMED_ENERGY_PRICE_MWH,
) -> dict[str, Any]:
    """Build a hardened beamed solar power satellite spec + exact ROI via `beamed_power_roi()`."""
    tx_n = max(1, int(tx_count))
    solar_n = 1
    batt_n = 1
    net_heat_kw = max(0.0, tx_n * TX_NET_HEAT_KW + solar_n * 4.0 + batt_n * 2.0 - 3.0)
    rad_n = max(1, math.ceil(net_heat_kw / RADIATOR_REJECT_KW))
    total_mods = tx_n + solar_n + rad_n + batt_n
    frame = "frame_orbital" if total_mods <= ORBITAL_FRAME_SLOT_CAP else "frame_static"
    modules = (
        ["solar_power_transmitter"] * tx_n
        + ["solar_array"] * solar_n
        + ["radiator"] * rad_n
        + ["battery_bank"] * batt_n
    )
    bp_name = f"albion-sbs-{node_id}-{tx_n}tx"
    blueprint_action = A.register_blueprint(bp_name, frame, modules)
    errs = A.validate_action(blueprint_action)
    if errs:
        raise ValueError(f"invalid power satellite blueprint: {'; '.join(errs)}")

    mod_costs = _module_import_costs(catalog)
    mfg_mult = _manufacturing_cost_mult(catalog, spaceport_id)
    base_cost = (
        mod_costs.get(frame, FRAME_ORBITAL_IMPORT_COST_USD)
        + tx_n * mod_costs.get("solar_power_transmitter", TX_IMPORT_COST_USD)
        + solar_n * mod_costs.get("solar_array", SOLAR_ARRAY_IMPORT_COST_USD)
        + rad_n * mod_costs.get("radiator", RADIATOR_IMPORT_COST_USD)
        + batt_n * mod_costs.get("battery_bank", BATTERY_BANK_IMPORT_COST_USD)
    )
    build_cost_usd = round(base_cost * mfg_mult, 2)

    roi = beamed_power_roi(
        node_id,
        tx_count=tx_n,
        macro_price_per_mwh=macro_price_per_mwh,
        build_cost_usd=build_cost_usd,
    )
    roi["blueprint_action"] = blueprint_action
    roi["solar_array_count"] = solar_n
    roi["battery_bank_count"] = batt_n
    roi["radiator_count"] = rad_n
    return {
        "category": "beamed_power",
        "node_id": node_id,
        "blueprint_name": bp_name,
        "frame": frame,
        "modules": modules,
        "build_cost_usd": build_cost_usd,
        "revenue_per_tick_usd": roi["revenue_per_tick_usd"],
        "payback_ticks": roi["payback_ticks"],
        "site_autonomy_program": "albion-site-guardian",
        "blueprint_action": blueprint_action,
        "roi": roi,
    }


def _node_bandwidth_and_temp(w: WorldView, node_id: str) -> tuple[float, float]:
    asms = w.assemblies_at(node_id)
    bws = [a.pass_bandwidth_kbps for a in asms if a.pass_bandwidth_kbps is not None and a.pass_bandwidth_kbps > 0]
    nl = w.node_link(node_id)
    if nl and nl.get("pass_bandwidth_kbps"):
        bws.append(float(nl["pass_bandwidth_kbps"]))
    bw_kbps = max(bws) if bws else DEFAULT_NODE_BANDWIDTH_KBPS.get(node_id, 100_000.0)

    temps = [a.bus_temp_k for a in asms if a.bus_temp_k is not None]
    bus_temp = max(temps) if temps else DEFAULT_NODE_BUS_TEMP_K.get(node_id, 295.0)
    return float(bw_kbps), float(bus_temp)


def design_compute_satellite_option(
    node_id: str,
    catalog: dict,
    w: WorldView,
    *,
    spaceport_id: str,
    macro_price_per_pflop_tick: float = DEFAULT_ORBITAL_COMPUTE_PRICE_PFLOP,
) -> dict[str, Any]:
    """Size an orbital AI compute cluster satellite to downlink bandwidth & thermal/power margin."""
    bw_kbps, bus_temp_k = _node_bandwidth_and_temp(w, node_id)

    # Size cluster count to downlink bandwidth cap (5,400 kbps per 4.5 PFLOP cluster)
    # and frame slot/thermal/power budget so thermal_factor stays 1.0 (zero derate).
    kbps_per_cluster = COMPUTE_NOMINAL_PFLOPS * COMPUTE_KBPS_PER_PFLOP
    max_bw_clusters = max(1, int(bw_kbps // kbps_per_cluster))

    best_c = 1
    for c in range(1, min(max_bw_clusters, 3) + 1):
        rad_n = max(1, math.ceil((c * COMPUTE_NET_HEAT_KW + 6.0) / RADIATOR_REJECT_KW))
        solar_n = max(1, math.ceil((c * COMPUTE_POWER_KW + 4.0 + rad_n * 1.5) / SOLAR_ARRAY_POWER_KW))
        batt_n = 1
        total_mods = c + rad_n + solar_n + batt_n
        if total_mods <= ORBITAL_FRAME_SLOT_CAP:
            best_c = c
        elif total_mods <= STATIC_FRAME_SLOT_CAP and c <= 2 and bw_kbps >= c * kbps_per_cluster:
            best_c = c

    c_n = best_c
    rad_n = max(1, math.ceil((c_n * COMPUTE_NET_HEAT_KW + 6.0) / RADIATOR_REJECT_KW))
    solar_n = max(1, math.ceil((c_n * COMPUTE_POWER_KW + 4.0 + rad_n * 1.5) / SOLAR_ARRAY_POWER_KW))
    batt_n = 1
    total_mods = c_n + rad_n + solar_n + batt_n
    frame = "frame_orbital" if total_mods <= ORBITAL_FRAME_SLOT_CAP else "frame_static"
    modules = (
        ["compute_cluster"] * c_n
        + ["solar_array"] * solar_n
        + ["radiator"] * rad_n
        + ["battery_bank"] * batt_n
    )
    bp_name = f"albion-compute-{node_id}-{c_n}c"
    blueprint_action = A.register_blueprint(bp_name, frame, modules)
    errs = A.validate_action(blueprint_action)
    if errs:
        raise ValueError(f"invalid compute satellite blueprint: {'; '.join(errs)}")

    mod_costs = _module_import_costs(catalog)
    mfg_mult = _manufacturing_cost_mult(catalog, spaceport_id)
    base_cost = (
        mod_costs.get(frame, FRAME_ORBITAL_IMPORT_COST_USD)
        + c_n * mod_costs.get("compute_cluster", COMPUTE_IMPORT_COST_USD)
        + solar_n * mod_costs.get("solar_array", SOLAR_ARRAY_IMPORT_COST_USD)
        + rad_n * mod_costs.get("radiator", RADIATOR_IMPORT_COST_USD)
        + batt_n * mod_costs.get("battery_bank", BATTERY_BANK_IMPORT_COST_USD)
    )
    build_cost_usd = round(base_cost * mfg_mult, 2)

    roi = orbital_compute_roi(
        node_id,
        cluster_count=c_n,
        pass_bandwidth_kbps=bw_kbps,
        bus_temp_k=bus_temp_k,
        macro_price_per_pflop_tick=macro_price_per_pflop_tick,
        build_cost_usd=build_cost_usd,
    )
    roi["blueprint_action"] = blueprint_action
    roi["solar_array_count"] = solar_n
    roi["radiator_count"] = rad_n
    roi["battery_bank_count"] = batt_n
    return {
        "category": "orbital_compute",
        "node_id": node_id,
        "blueprint_name": bp_name,
        "frame": frame,
        "modules": modules,
        "build_cost_usd": build_cost_usd,
        "revenue_per_tick_usd": roi["revenue_per_tick_usd"],
        "payback_ticks": roi["payback_ticks"],
        "site_autonomy_program": "albion-site-guardian",
        "blueprint_action": blueprint_action,
        "roi": roi,
    }


def rank_revenue_options(
    db: GroundDB,
    w: WorldView,
    catalog: dict,
    cfg: NevBlitzConfig,
) -> list[dict[str, Any]]:
    """Evaluate and rank beamed solar power & orbital compute options by fastest payback."""
    home_sp = _home_spaceport(w, catalog)
    prices = _macro_clearing_prices(db, catalog)
    options: list[dict[str, Any]] = []

    if cfg.enable_power_fleet:
        power_nodes: list[str] = []
        for nid in (cfg.target_power_node, *POWER_CANDIDATE_NODES):
            if nid and nid not in power_nodes and orbital_beam_coupling(nid) > 0.0:
                power_nodes.append(nid)
        for nid in power_nodes:
            opt = design_power_satellite_option(
                nid,
                catalog,
                spaceport_id=home_sp,
                tx_count=cfg.power_tx_count,
                macro_price_per_mwh=prices["beamed_energy_usd_per_mwh"],
            )
            opt["preferred_target"] = nid == cfg.target_power_node
            options.append(opt)

    if cfg.enable_compute_fleet:
        compute_nodes: list[str] = []
        for nid in (cfg.target_compute_node, *COMPUTE_CANDIDATE_NODES):
            if nid and nid not in compute_nodes:
                compute_nodes.append(nid)
        for nid in compute_nodes:
            opt = design_compute_satellite_option(
                nid,
                catalog,
                w,
                spaceport_id=home_sp,
                macro_price_per_pflop_tick=prices["orbital_compute_usd_per_pflop_tick"],
            )
            opt["preferred_target"] = nid == cfg.target_compute_node
            options.append(opt)

    options.sort(
        key=lambda o: (
            o["payback_ticks"] if o["payback_ticks"] is not None else math.inf,
            -float(o["revenue_per_tick_usd"]),
            0 if o.get("preferred_target") else 1,
        )
    )
    return options


# --------------------------------------------------------------------------- RfpSniperMission
class RfpSniperMission:
    """Snipes profitable sealed reverse-auction RFPs approaching `bid_deadline_tick` via Dispatcher."""

    name = "rfp_sniper"

    def __init__(self, cfg: NevBlitzConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict):
        self.cfg = cfg
        self.db = db
        self.dx = dispatcher
        self.catalog = catalog
        self.key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self.key) or {
            "step": "watching",
            "attempt": 0,
            "bid_rfp_ids": {},
            "skipped_rfp_ids": [],
            "history": [],
        }

    def save(self) -> None:
        self.db.set_meta(self.key, self.state)

    def _already_bid_ids(self, w: WorldView) -> set[str]:
        ids = set(self.state.get("bid_rfp_ids") or {})
        ids |= set(self.state.get("skipped_rfp_ids") or [])
        pend = self.state.get("pending")
        if isinstance(pend, dict):
            ids |= set(pend.get("rfp_ids") or [])
        for win in w.rfp_wins or []:
            if isinstance(win, dict):
                rid = win.get("id") or win.get("rfp_id")
                if rid:
                    ids.add(str(rid))
            elif win:
                ids.add(str(win))
        if isinstance(w.rfp_progress, dict):
            ids |= {str(k) for k in w.rfp_progress}
        return ids

    def evaluate_candidates(self, w: WorldView) -> list[dict[str, Any]]:
        """Read-only evaluation of all open RFPs from local SQLite."""
        now_tick = w.tick if w.tick is not None else 0
        open_rfps = list_open_rfps(self.db, current_tick=now_tick)
        if not open_rfps:
            return []

        already_bid = self._already_bid_ids(w)
        avail_bond_cash = max(0.0, float(w.cash or 0.0) - float(self.cfg.cash_floor_usd))
        results: list[dict[str, Any]] = []

        for rfp in open_rfps:
            rfp_id = str(rfp.get("rfp_id") or rfp.get("id") or "")
            est_cost = _estimate_rfp_cost(rfp, self.catalog, w)
            ev = evaluate_rfp(
                rfp,
                estimated_cost_usd=est_cost,
                current_tick=now_tick,
                available_cash=avail_bond_cash,
                target_margin=self.cfg.rfp_target_margin,
            )
            entry = ev.as_dict()
            entry["title"] = rfp.get("title") or rfp_id
            entry["bid_deadline_tick"] = rfp.get("bid_deadline_tick", rfp.get("deadline_tick"))
            extra_reasons: list[str] = []
            if rfp_id in already_bid:
                extra_reasons.append("already tracked in bid_rfp_ids")
            if (
                self.cfg.rfp_snipe_window_ticks > 0
                and ev.ticks_remaining is not None
                and ev.ticks_remaining > self.cfg.rfp_snipe_window_ticks
            ):
                extra_reasons.append(
                    f"outside snipe window ({ev.ticks_remaining} > {self.cfg.rfp_snipe_window_ticks} ticks)"
                )
            if extra_reasons:
                entry["eligible"] = False
                entry["reasons"] = list(entry["reasons"]) + extra_reasons
                entry["action"] = None
            results.append(entry)

        results.sort(
            key=lambda x: (
                0 if x["eligible"] else 1,
                -float(x["expected_profit_usd"]),
                x["ticks_remaining"] if x["ticks_remaining"] is not None else 10**9,
            )
        )
        return results

    def plan(self, w: WorldView) -> tuple[str, Any]:
        """('act', (intent, batch, estimated_usd, rfp_meta)) | ('wait', reason)."""
        if not self.cfg.enable_rfp_sniper:
            return "wait", "rfp_sniper disabled"
        if self.cfg.max_rfp_bids_per_tick <= 0:
            return "wait", "max_rfp_bids_per_tick <= 0"

        candidates = self.evaluate_candidates(w)
        eligible = [c for c in candidates if c["eligible"] and c.get("action")]
        if not eligible:
            return "wait", "no eligible profitable RFPs within snipe window"

        remaining_cash = max(0.0, float(w.cash or 0.0) - float(self.cfg.cash_floor_usd))
        selected: list[dict[str, Any]] = []
        for cand in eligible:
            if len(selected) >= self.cfg.max_rfp_bids_per_tick:
                break
            bond = round(RFP_BOND_FRAC * float(cand["recommended_ask_payout"]), 2)
            if bond > remaining_cash + 1e-6:
                continue
            remaining_cash -= bond
            selected.append(cand)

        if not selected:
            return "wait", "insufficient cash above cash_floor_usd for RFP 10% bonds"

        batch = [c["action"] for c in selected]
        total_bond = round(sum(RFP_BOND_FRAC * float(a["ask_payout"]) for a in batch), 2)
        rfp_ids = [str(c["rfp_id"]) for c in selected]
        intent = f"snipe {len(batch)} RFP bid(s): {', '.join(rfp_ids)} (bond ${total_bond:,.0f})"
        meta = [
            {
                "rfp_id": str(c["rfp_id"]),
                "ask_payout": float(c["recommended_ask_payout"]),
                "bond_usd": round(RFP_BOND_FRAC * float(c["recommended_ask_payout"]), 2),
                "expected_profit_usd": float(c["expected_profit_usd"]),
            }
            for c in selected
        ]
        return "act", (intent, batch, total_bond, meta)

    def preview(self, w: WorldView) -> dict[str, Any]:
        verdict, payload = self.plan(w)
        if verdict == "act":
            intent, batch, est_usd, meta = payload
            return {
                "verdict": "act",
                "intent": intent,
                "estimated_usd": est_usd,
                "bids": meta,
                "actions": _brief(batch),
            }
        return {"verdict": verdict, "note": payload, "estimated_usd": 0.0, "actions": []}

    def _reconcile_pending(self, w: WorldView) -> str | None:
        st = self.state
        pend = st.get("pending")
        if not pend:
            return None
        batch: list[dict] = pend["batch"]
        if pend["status"] == "dry_run":
            return f"[dry-run] recorded RFP bid preview '{pend['intent']}'"

        claimed = set(st.get("claimed", []))
        confirmed_map: dict[str, dict] = pend.setdefault("confirmed", {})
        posted_tick = int(pend.get("tick") or 0)
        unmatched_indices = [i for i in range(len(batch)) if str(i) not in confirmed_map]
        unmatched_batch = [batch[i] for i in unmatched_indices]
        pend_meta = pend.get("meta")
        extra_terms = (
            [
                str(x)
                for x in (pend_meta.get("blueprint_name"), pend_meta.get("blueprint_id"), pend_meta.get("label"))
                if x
            ]
            if isinstance(pend_meta, dict)
            else []
        )
        hits = _match_build_receipts_with_fallback(
            self.db,
            unmatched_batch,
            posted_tick,
            claimed,
            epoch=w.stream_epoch,
            extra_terms=extra_terms,
        )

        for idx, h in zip(unmatched_indices, hits):
            if h is not None and not (h.get("deferred") and h.get("ok") is not False):
                confirmed_map[str(idx)] = h
        st["claimed"] = sorted(claimed)[-500:]

        if len(confirmed_map) == len(batch):
            final_hits = [confirmed_map[str(i)] for i in range(len(batch))]
            bad = [h for h in final_hits if not h["ok"]]
            if bad:
                st["attempt"] = int(st.get("attempt", 0)) + 1
                st["pending"] = None
                note = "; ".join(h["summary"] for h in bad)
                st.setdefault("history", []).append({"tick": w.tick, "failed": note, "at": time.time()})
                if st["attempt"] >= MAX_ATTEMPTS:
                    # Skip failed RFPs so sniper does not wedge permanently on one stale RFP
                    skipped = set(st.get("skipped_rfp_ids") or [])
                    skipped.update(pend.get("rfp_ids") or [])
                    st["skipped_rfp_ids"] = sorted(skipped)
                    st["attempt"] = 0
                self.save()
                return f"rfp bid receipt failure: {note}"

            bid_map: dict[str, Any] = st.setdefault("bid_rfp_ids", {})
            for m in pend.get("meta") or []:
                bid_map[str(m["rfp_id"])] = {
                    "ask_payout": m["ask_payout"],
                    "bond_usd": m["bond_usd"],
                    "tick": w.tick,
                    "key": pend["key"],
                    "status": "confirmed",
                }
            st["pending"] = None
            st["attempt"] = 0
            st.pop("awaiting_approval", None)
            st.setdefault("history", []).append({
                "tick": w.tick,
                "confirmed": pend.get("rfp_ids"),
                "bond_usd": pend.get("estimated_usd"),
                "at": time.time(),
            })
            st["history"] = st["history"][-100:]
            self.save()
            return f"confirmed RFP bids: {', '.join(pend.get('rfp_ids') or [])}"

        if w.tick is not None and pend.get("tick") is not None and w.tick - posted_tick > RECEIPT_TIMEOUT_TICKS:
            if not pend.get("resent"):
                scope = pend["scope"]
                _, status = self.dx.submit(
                    scope,
                    batch,
                    w.tick,
                    pend["intent"],
                    st.get("attempt", 0),
                    estimated_usd=float(pend.get("estimated_usd") or 0.0),
                )
                if status == "rate_limited":
                    self.save()
                    return "rate_limited (resend deferred)"
                if status == "awaiting_approval":
                    st["pending"] = None
                    st["awaiting_approval"] = {"key": pend["key"], "intent": pend["intent"], "tick": w.tick}
                    self.save()
                    return f"{pend['intent']}: awaiting_approval"
                pend["resent"] = True
                pend["resent_tick"] = w.tick
                self.save()
                return f"no receipt after {RECEIPT_TIMEOUT_TICKS} ticks; resent same key ({status})"
            resent_ref = max(posted_tick, int(pend.get("resent_tick") or posted_tick))
            if w.tick - resent_ref > RECEIPT_TIMEOUT_TICKS:
                st["halted"] = f"rfp_sniper: no action_receipt after resend timeout ({pend['intent']})"
                self.save()
                return st["halted"]

        self.save()
        return f"waiting for receipts of '{pend['intent']}'"

    def tick(self, w: WorldView) -> str:
        st = self.state
        if st.get("halted"):
            return f"halted: {st['halted']}"

        pending_msg = self._reconcile_pending(w)
        if pending_msg is not None:
            return pending_msg

        verdict, payload = self.plan(w)
        if verdict == "wait":
            if st.get("last_wait") != payload:
                log.debug("mission %s waiting: %s", self.name, payload)
                st["last_wait"] = payload
                self.save()
            return payload

        intent, batch, total_bond, meta = payload
        rfp_ids = [m["rfp_id"] for m in meta]
        # Deterministic tick-independent scope so request-bound approval matches across ticks
        scope = f"{self.name}:bid:{'+'.join(sorted(rfp_ids))}"
        key, status = self.dx.submit(
            scope,
            batch,
            w.tick,
            intent,
            int(st.get("attempt", 0)),
            estimated_usd=total_bond,
        )
        if status == "rate_limited":
            return f"{intent}: rate_limited (deferred to next tick)"
        if status == "awaiting_approval":
            # Safe pause: do NOT mark RFPs as bid, do NOT burn retry attempts, do NOT halt
            st["awaiting_approval"] = {
                "key": key,
                "intent": intent,
                "rfp_ids": rfp_ids,
                "estimated_usd": total_bond,
                "tick": w.tick,
            }
            st["step"] = "awaiting_approval"
            self.save()
            return f"{intent}: awaiting_approval"
        if status == "dry_run":
            bid_map: dict[str, Any] = st.setdefault("bid_rfp_ids", {})
            for m in meta:
                bid_map[m["rfp_id"]] = {
                    "ask_payout": m["ask_payout"],
                    "bond_usd": m["bond_usd"],
                    "tick": w.tick,
                    "key": key,
                    "status": "dry_run",
                }
            st["step"] = "watching"
            st.setdefault("history", []).append({"tick": w.tick, "dry_run": rfp_ids, "bond_usd": total_bond})
            self.save()
            return f"{intent}: dry_run"
        if status in ("queued", "deduplicated", "ambiguous", "transport_error"):
            st.pop("awaiting_approval", None)
            st["step"] = "pending_receipt"
            st["pending"] = {
                "key": key,
                "scope": scope,
                "batch": batch,
                "intent": intent,
                "tick": w.tick,
                "status": status,
                "estimated_usd": total_bond,
                "rfp_ids": rfp_ids,
                "meta": meta,
                "confirmed": {},
            }
            self.save()
            return f"{intent}: {status}"

        st["attempt"] = int(st.get("attempt", 0)) + 1
        if st["attempt"] >= MAX_ATTEMPTS:
            st["halted"] = f"rfp_sniper: request rejected {MAX_ATTEMPTS}x ({intent})"
        self.save()
        return f"{intent}: {status}"


# --------------------------------------------------------------------------- RevenueFleetMission
class RevenueFleetMission:
    """Post-orbit NEV engine: reusable boosters, beamed solar power, orbital compute, credit, & tariffs."""

    name = "revenue_fleet"

    def __init__(self, cfg: NevBlitzConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict):
        self.cfg = cfg
        self.db = db
        self.dx = dispatcher
        self.catalog = catalog
        self.key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self.key) or {
            "step": "watching",
            "attempt": 0,
            "registered_blueprints": {},
            "built_phase_a_kits": [],
            "built_power_sats": [],
            "built_compute_sats": [],
            "built_zero_g_labs": [],
            "reused_booster_builds": [],
            "peering_configured": False,
            "tariffed_assemblies": [],
            "tariffed_pads": [],
            "bound_autonomy_aids": [],
            "deployed_kits": [],
            "deployed_kit_assemblies": [],
            "refueled_shuttles": [],
            "bound_fsw_pairs": [],
            "shuttle_launches": [],
            "credit_draws": [],
            "history": [],
        }

    def save(self) -> None:
        self.db.set_meta(self.key, self.state)

    def _has_ok_receipt(self, *terms: str) -> bool:
        """True if SQLite already holds an ok=1 action_receipt matching all `terms`."""
        need = [str(t).lower() for t in terms if t]
        if not need:
            return False
        rows = self.db.conn.execute(
            "SELECT summary FROM action_receipts WHERE ok = 1 ORDER BY seq DESC LIMIT 200"
        ).fetchall()
        for r in rows:
            s = str(r[0] or "").lower()
            if all(t in s for t in need):
                return True
        return False

    def _find_blueprint_id(self, w: WorldView, bp_name: str) -> str | None:
        reg = self.state.get("registered_blueprints") or {}
        if bp_name in reg:
            return str(reg[bp_name])
        if bp_name in w.blueprints:
            return bp_name
        for bp_id, bp in (w.blueprints or {}).items():
            if isinstance(bp, dict) and bp.get("name") == bp_name:
                return str(bp_id)
        return None

    def _plan_utility_and_peering(self, w: WorldView) -> list[dict[str, Any]]:
        """Plan passive-revenue utility tariffs and peering ceilings not yet applied."""
        if not self.cfg.enable_utility_optimization:
            return []
        planned: list[dict[str, Any]] = []

        # 1. Peering policy for automatic commercial dish/relay & pad leases
        if not self.state.get("peering_configured"):
            cur_relay = w.max_auto_relay_fee
            cur_pad = w.max_auto_pad_fee
            if (
                cur_relay is not None
                and cur_pad is not None
                and abs(float(cur_relay) - float(self.cfg.max_auto_relay_fee)) <= 1.0
                and abs(float(cur_pad) - float(self.cfg.max_auto_pad_fee)) <= 1.0
            ) or self._has_ok_receipt("peering"):
                self.state["peering_configured"] = True
            else:
                act = peering_policy_plan(self.cfg.max_auto_relay_fee, self.cfg.max_auto_pad_fee)
                planned.append({
                    "tag": "peering_policy",
                    "intent": (
                        f"set peering policy (relay<=${self.cfg.max_auto_relay_fee:,.0f}, "
                        f"pad<=${self.cfg.max_auto_pad_fee:,.0f})"
                    ),
                    "batch": [act],
                    "estimated_usd": round(self.cfg.max_auto_relay_fee + self.cfg.max_auto_pad_fee, 2),
                })

        # 2. Utility tariffs on operational utility-capable assemblies
        done_asms = set(self.state.get("tariffed_assemblies") or [])
        for aid in sorted(w.assemblies):
            if aid in done_asms:
                continue
            asm = w.assemblies[aid]
            if asm.in_transit:
                continue
            if (asm.utility_tariff or {}).get("public_access") is True:
                continue
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            mods = set((bp or {}).get("modules") or [])
            kwargs: dict[str, Any] = {}
            if "power_beamer" in mods or float((bp or {}).get("beam_capacity_kw") or 0.0) > 0.0:
                kwargs["power_price_per_kwh"] = 0.85
            if "comms_relay" in mods or float((bp or {}).get("comms_bandwidth") or 0.0) > 0.0:
                kwargs["relay_price_per_cmd"] = 120.0
            if "landing_pad" in mods or float((bp or {}).get("pad_capacity") or 0.0) > 0.0:
                kwargs["pad_fee_per_landing"] = 4_500.0
            if (
                "shipyard_core" in mods
                or (bp or {}).get("frame") == "frame_shipyard"
                or float((bp or {}).get("shipyard_capacity_t") or 0.0) > 0.0
            ):
                kwargs["shipyard_fee_per_t"] = 18_000.0
            if not _is_earth_node(asm.node_id) and (
                "propellant_tank" in mods or sum(asm.tanks_t.values()) >= 10.0
            ):
                kwargs["depot_price_per_t"] = {"lox": 1400.0, "lh2": 4800.0, "lch4": 2400.0}
            if kwargs:
                act = utility_tariff_plan(aid, public_access=True, **kwargs)
                planned.append({
                    "tag": f"utility_tariff:{aid}",
                    "intent": f"publish utility tariff on {aid}",
                    "batch": [act],
                    "estimated_usd": 0.0,
                    "assembly_id": aid,
                })

        # 3. Earth pad tariff for passive commercial pad/dish revenue
        done_pads = set(self.state.get("tariffed_pads") or [])
        tb_key = "mission:tollbooth_intel" + ("" if self.dx.live else ":dryrun")
        tb_pub = set((self.db.get_meta(tb_key) or {}).get("published_keys") or [])
        for sp_id in sorted(w.earth_pads or {}):
            if sp_id in done_pads:
                continue
            pad = w.earth_pads[sp_id]
            if not isinstance(pad, dict):
                continue
            if (
                pad.get("public_access") is True
                or f"pad_tariff:{sp_id}" in tb_pub
                or self._has_ok_receipt(sp_id, "pad")
                or self._has_ok_receipt(sp_id, "tariff")
            ):
                done_pads.add(sp_id)
                self.state["tariffed_pads"] = sorted(done_pads)
                continue
            act = earth_pad_tariff_plan(
                sp_id,
                public_access=True,
                launch_fee_usd=15_000.0,
                dish_peering_fee_usd=180.0,
            )
            planned.append({
                "tag": f"earth_pad_tariff:{sp_id}",
                "intent": f"publish earth pad tariff on {sp_id}",
                "batch": [act],
                "estimated_usd": 0.0,
                "spaceport_id": sp_id,
            })

        return planned

    def _plan_site_autonomy_binding(self, w: WorldView) -> dict[str, Any] | None:
        """Ensure built revenue satellites have `albion-site-guardian` uploaded and bound."""
        try:
            prog = registry.get(self.cfg.site_autonomy_program)
        except KeyError:
            return None
        if not prog.lint().ok:
            return None

        # Collect assemblies created by this mission (or revenue assemblies in world view)
        candidate_aids: list[str] = []
        for rec in (
            list(self.state.get("built_power_sats") or [])
            + list(self.state.get("built_compute_sats") or [])
            + list(self.state.get("built_zero_g_labs") or [])
        ):
            aid = rec.get("assembly_id")
            if aid and aid not in candidate_aids:
                candidate_aids.append(str(aid))
            elif not aid and rec.get("label"):
                for a in w.assemblies.values():
                    if a.label == rec["label"] and a.assembly_id not in candidate_aids:
                        candidate_aids.append(a.assembly_id)
        for aid, asm in sorted(w.assemblies.items()):
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            mods = set((bp or {}).get("modules") or [])
            if (mods & {"solar_power_transmitter", "compute_cluster"}) and aid not in candidate_aids:
                candidate_aids.append(aid)
        deployed_labels = {str(x) for x in (self.state.get("deployed_kits") or [])}
        if deployed_labels:
            for aid, asm in sorted(w.assemblies.items()):
                if (asm.label in deployed_labels or aid in deployed_labels) and aid not in candidate_aids:
                    candidate_aids.append(aid)

        done_bound = set(self.state.get("bound_autonomy_aids") or [])
        need_bind: list[str] = []
        for aid in candidate_aids:
            if aid in done_bound:
                continue
            asm = w.assemblies.get(aid)
            if asm is None or asm.in_transit or _is_earth_node(asm.node_id) or asm.site_autonomy_program_id:
                continue
            if self._has_ok_receipt("bound", aid):
                done_bound.add(aid)
                self.state["bound_autonomy_aids"] = sorted(done_bound)
                continue
            need_bind.append(aid)
        if not need_bind:
            return None

        pid = registry.uploaded_id(self.db, prog)
        if not pid and prog.version_name in json.dumps(w.site_autonomy_programs):
            pid = prog.version_name
        if not pid:
            return {
                "tag": f"upload_autonomy:{prog.version_name}",
                "intent": f"upload {prog.version_name} for revenue fleet",
                "batch": [prog.upload_action()],
                "estimated_usd": 0.0,
                "record_prog": prog.name,
            }

        if not prog.qualified and not self.cfg.allow_unqualified:
            return None

        aid = need_bind[0]
        return {
            "tag": f"bind_autonomy:{aid}",
            "intent": f"bind {prog.version_name} to {aid}",
            "batch": [prog.bind_action(aid, pid)],
            "estimated_usd": 0.0,
        }

    def _select_next_revenue_option(self, w: WorldView) -> dict[str, Any] | None:
        ranked = rank_revenue_options(self.db, w, self.catalog, self.cfg)
        built_power = len(self.state.get("built_power_sats") or [])
        built_compute = len(self.state.get("built_compute_sats") or [])
        built_zg = len(self.state.get("built_zero_g_labs") or [])

        # Integrate 4-curve elastic macro diversification so saturated curves rotate capital automatically
        playbook = recommend_next_plays(
            self.db,
            self.catalog,
            available_cash=w.cash,
            earth_orbit_achieved=_earth_orbit_achieved(self.db, w),
            recovered_boosters=len(w.recovered_boosters or []),
        )
        curve_health = playbook.get("macro_curve_health") or {}

        def _div_factor(category: str) -> float:
            cname = "beamed_energy" if category == "beamed_power" else (
                "orbital_compute" if category == "orbital_compute" else "zero_g_manufacturing"
            )
            return max(0.05, float((curve_health.get(cname) or {}).get("diversification_factor", 1.0)))

        eligible: list[dict[str, Any]] = []
        for opt in ranked:
            cat = opt["category"]
            if cat == "beamed_power" and built_power >= self.cfg.max_power_sats:
                continue
            if cat == "orbital_compute" and built_compute >= self.cfg.max_compute_sats:
                continue
            if cat == "beamed_power" and opt["node_id"] != self.cfg.target_power_node:
                continue
            if cat == "orbital_compute" and opt["node_id"] != self.cfg.target_compute_node:
                continue
            if opt.get("payback_ticks") is None:
                continue
            item = dict(opt)
            df = _div_factor(cat)
            item["diversification_factor"] = df
            item["adjusted_payback_ticks"] = round(float(opt["payback_ticks"]) / df, 2)
            eligible.append(item)

        # Include Zero-G Biopharma Lab as a 4-curve diversification option when enabled and power/compute are crowding
        if self.cfg.enable_zero_g_return and built_zg < 1 and (self.cfg.enable_power_fleet or self.cfg.enable_compute_fleet):
            home_sp = _home_spaceport(w, self.catalog)
            zg_bp = playbook_blueprints(self.catalog, spaceport_id=home_sp)["albion_biopharma_lab"]
            zg_df = _div_factor("zero_g_manufacturing")
            zg_play = next((p for p in playbook.get("ranked_plays") or [] if p.get("curve") == "zero_g_manufacturing"), None)
            if zg_play and zg_play.get("payback_ticks") is not None and any(
                (curve_health.get(c) or {}).get("status") == "saturated_rotate"
                for c in ("beamed_energy", "orbital_compute")
            ):
                eligible.append({
                    "category": "zero_g_manufacturing",
                    "node_id": self.cfg.target_compute_node,
                    "blueprint_name": zg_bp["name"],
                    "frame": zg_bp["frame"],
                    "modules": zg_bp["modules"],
                    "build_cost_usd": float(zg_bp["spaceport_build_cost_usd"]),
                    "revenue_per_tick_usd": float(zg_play["revenue_per_tick_usd"]),
                    "payback_ticks": float(zg_play["payback_ticks"]),
                    "diversification_factor": zg_df,
                    "adjusted_payback_ticks": round(float(zg_play["payback_ticks"]) / zg_df, 2),
                    "site_autonomy_program": self.cfg.site_autonomy_program,
                    "blueprint_action": zg_bp["action"],
                })

        if not eligible:
            # Fallback to any enabled option with finite payback if configured node has zero coupling
            for opt in ranked:
                cat = opt["category"]
                if cat == "beamed_power" and built_power >= self.cfg.max_power_sats:
                    continue
                if cat == "orbital_compute" and built_compute >= self.cfg.max_compute_sats:
                    continue
                if opt.get("payback_ticks") is not None:
                    item = dict(opt)
                    df = _div_factor(cat)
                    item["diversification_factor"] = df
                    item["adjusted_payback_ticks"] = round(float(opt["payback_ticks"]) / df, 2)
                    eligible.append(item)
                    break

        eligible.sort(key=lambda o: (o["adjusted_payback_ticks"], -float(o["revenue_per_tick_usd"])))
        return eligible[0] if eligible else None

    def evaluate_credit_for_option(
        self,
        w: WorldView,
        opt: dict[str, Any] | None,
        *,
        orbit_achieved: bool,
    ) -> dict[str, Any]:
        """Evaluate Venture Credit via `credit_decision()` for the next revenue investment."""
        cash = float(w.cash or 0.0)
        debt = float(w.credit_debt or 0.0)
        if opt is None:
            return credit_decision(
                cash_usd=cash,
                credit_debt_usd=debt,
                earth_orbit_achieved=orbit_achieved,
                project_cost_usd=0.0,
                expected_net_profit_usd=0.0,
                project_ticks=self.cfg.credit_horizon_ticks,
                cash_buffer_usd=self.cfg.cash_floor_usd,
            )
        cost = float(opt["build_cost_usd"])
        gross_rev = float(opt["revenue_per_tick_usd"]) * int(self.cfg.credit_horizon_ticks)
        expected_net_profit = gross_rev - cost
        return credit_decision(
            cash_usd=cash,
            credit_debt_usd=debt,
            earth_orbit_achieved=orbit_achieved,
            project_cost_usd=cost,
            expected_net_profit_usd=expected_net_profit,
            project_ticks=self.cfg.credit_horizon_ticks,
            cash_buffer_usd=self.cfg.cash_floor_usd,
        )

    def plan(self, w: WorldView) -> tuple[str, Any]:
        """('act', (intent, batch, estimated_usd, meta)) | ('wait', reason)."""
        orbit_ready = _earth_orbit_achieved(self.db, w)
        if not orbit_ready:
            return "wait", "waiting for earth_orbit_achieved or orbital assembly"

        # 1. Utility tariffs & peering optimization
        util_plans = self._plan_utility_and_peering(w)
        if util_plans:
            p = util_plans[0]
            return "act", (p["intent"], p["batch"], float(p["estimated_usd"]), p)

        # 1b. Deploy any PayloadKit that has already arrived off-Earth ($0)
        deployed = set(self.state.get("deployed_kits") or [])
        for kid in sorted(w.payload_kits or {}):
            if kid in deployed:
                continue
            kit = w.payload_kits[kid]
            if isinstance(kit, dict) and kit.get("node_id") and not _is_earth_node(kit.get("node_id")):
                label = str(kit.get("label") or kid)
                act = A.deploy_kit(kid, label=label)
                meta = {"tag": f"deploy_kit:{kid}", "kind": "deploy_kit", "kit_id": kid, "node_id": kit.get("node_id"), "label": label}
                return "act", (f"deploy off-Earth PayloadKit {label} ({kid}) at {kit.get('node_id')}", [act], 0.0, meta)

        # 2. Bind `albion-site-guardian` to built off-Earth revenue satellites
        autonomy_plan = self._plan_site_autonomy_binding(w)
        if autonomy_plan is not None:
            return "act", (
                autonomy_plan["intent"],
                autonomy_plan["batch"],
                float(autonomy_plan["estimated_usd"]),
                autonomy_plan,
            )

        cash = float(w.cash or 0.0)
        debt = float(w.credit_debt or 0.0)
        home_sp = _home_spaceport(w, self.catalog)

        # 3. Recovered booster utilization (-62% Stage 1 build discount)
        booster_info = analyze_recovered_boosters(w, self.catalog)
        reused_count = len(self.state.get("reused_booster_builds") or [])
        if booster_info["recovered_count"] > reused_count and booster_info["best_blueprint"]:
            best_bp = booster_info["best_blueprint"]
            disc_cost = float(best_bp["discounted_build_cost_usd"])
            if cash - disc_cost >= self.cfg.cash_floor_usd:
                idx = reused_count + 1
                label = f"albion-reused-lifter-{idx}"
                act = A.build_assembly(best_bp["blueprint_id"], home_sp, label=label)
                meta = {
                    "tag": f"booster_build:{label}",
                    "kind": "booster_launcher",
                    "label": label,
                    "blueprint_id": best_bp["blueprint_id"],
                    "savings_usd": best_bp["savings_usd"],
                    "discount_rate": BOOSTER_STAGE1_REUSE_DISCOUNT,
                }
                return "act", (
                    f"build {label} reusing recovered booster (-62% S1, est ${disc_cost:,.0f})",
                    [act],
                    disc_cost,
                    meta,
                )

        # 4. Orbital tech-tree aware satellite & infrastructure builds:
        #    Enforce registered vacuum-only restrictions even on importable module combinations.
        #    - Phase B: If an orbital shipyard (own or public rival) + off-Earth BOM are available
        #      at an orbital node, fabricate the top-ranked `beamed_power` / `orbital_compute`
        #      satellite directly in orbit via `use_local_fabrication=True` or `commission_shipyard_build`.
        #    - Phase A: Otherwise register & build Earth cash-buildable orbital infrastructure
        #      PayloadKits (`albion-leo-fab`, `albion-leo-shipyard`) at `home_spaceport_id`.
        opt = self._select_next_revenue_option(w)
        if opt is not None:
            bp_name = opt["blueprint_name"]
            opt_frame = str(opt["frame"])
            opt_modules = list(opt["modules"])
            bp = w.blueprints.get(self._find_blueprint_id(w, bp_name)) or {}
            needs_orbital = requires_orbital_fabrication(
                self.catalog, opt_frame, opt_modules,
                vacuum_only=bool(bp.get("vacuum_only")), solar_area_m2=float(bp.get("solar_area_m2") or 0),
            )

            if needs_orbital:
                bom = blueprint_bom(self.catalog, opt_frame, opt_modules)
                yards = discover_orbital_shipyards(self.db, w)
                ready_yard = None
                for y in yards:
                    if _inventory_covers_bom(w.node_inventory(y["node_id"]), bom):
                        ready_yard = y
                        break

                if ready_yard is not None:
                    # Phase B: Fabricate in orbit (own shipyard local fab or public rival commission)
                    bp_id = self._find_blueprint_id(w, bp_name)
                    if not bp_id:
                        meta = {
                            "tag": f"register_bp:{bp_name}",
                            "kind": "register_blueprint",
                            "blueprint_name": bp_name,
                            "category": opt["category"],
                        }
                        return "act", (f"register blueprint {bp_name} ({opt['category']})", [opt["blueprint_action"]], 0.0, meta)

                    sat_list_key = "built_power_sats" if opt["category"] == "beamed_power" else "built_compute_sats"
                    sat_idx = len(self.state.get(sat_list_key) or []) + 1
                    prefix = "sbs" if opt["category"] == "beamed_power" else "compute"
                    label = f"albion-{prefix}-{opt['node_id']}-{sat_idx}"

                    if ready_yard["mode"] == "local":
                        act = A.build_assembly(
                            bp_id,
                            ready_yard["node_id"],
                            use_local_fabrication=True,
                            label=label,
                            packed=False,
                        )
                        meta = {
                            "tag": f"orbital_fab:{label}",
                            "kind": opt["category"],
                            "label": label,
                            "blueprint_id": bp_id,
                            "blueprint_name": bp_name,
                            "target_node": ready_yard["node_id"],
                            "packed": False,
                            "mode": "local",
                        }
                        return "act", (
                            f"fabricate {label} in orbit at {ready_yard['node_id']} ($0 cash, local BOM)",
                            [act],
                            0.0,
                            meta,
                        )

                    # Public rival shipyard commission
                    dry_t = max(1.0, _blueprint_dry_mass_t(self.catalog, opt_frame, opt_modules))
                    fee_per_t = float(ready_yard["fee_per_t"])
                    commission_cost = round(dry_t * fee_per_t, 2)
                    spendable = max(0.0, cash - float(self.cfg.cash_floor_usd))
                    if spendable + 1e-6 < commission_cost:
                        if self.cfg.enable_credit_scaling and orbit_ready:
                            opt_comm = dict(opt, build_cost_usd=commission_cost)
                            cd = self.evaluate_credit_for_option(w, opt_comm, orbit_achieved=True)
                            draw_amt = float(cd.get("draw_amount_usd") or 0.0)
                            if (
                                cd.get("recommendation") == "draw_credit"
                                and cd.get("net_nev_positive") is True
                                and cd.get("action")
                                and debt + draw_amt <= CREDIT_CEILING_ORBIT_USD + 1e-6
                            ):
                                orig_fee = round(draw_amt * CREDIT_ORIGINATION_FEE_RATE, 2)
                                meta = {
                                    "tag": f"credit_draw:{bp_name}:{int(round(draw_amt))}",
                                    "kind": "draw_credit",
                                    "draw_amount_usd": draw_amt,
                                    "origination_fee_usd": orig_fee,
                                    "net_nev_delta_usd": cd["net_nev_delta_usd"],
                                }
                                return "act", (
                                    f"draw Venture Credit ${draw_amt:,.0f} for {bp_name} commission (orig fee ${orig_fee:,.0f})",
                                    [cd["action"]],
                                    orig_fee,
                                    meta,
                                )
                            return "wait", f"credit scaling declined for {bp_name} commission: {cd.get('reason')}"
                        return "wait", f"insufficient cash above floor for {bp_name} shipyard commission (${commission_cost:,.0f})"

                    act = A.commission_shipyard_build(
                        ready_yard["assembly_id"],
                        bp_id,
                        max_fee_per_t=fee_per_t,
                        label=label,
                    )
                    meta = {
                        "tag": f"commission_sat:{label}",
                        "kind": opt["category"],
                        "label": label,
                        "blueprint_id": bp_id,
                        "blueprint_name": bp_name,
                        "target_node": ready_yard["node_id"],
                        "shipyard_assembly_id": ready_yard["assembly_id"],
                        "packed": False,
                        "mode": "commission",
                    }
                    return "act", (
                        f"commission {label} at public shipyard {ready_yard['assembly_id']} @ {ready_yard['node_id']} (est ${commission_cost:,.0f})",
                        [act],
                        commission_cost,
                        meta,
                    )

                # Phase A: Earth cash-buildable orbital fab & shipyard PayloadKits (`albion-leo-fab`, `albion-leo-shipyard`)
                built_phase_a = {str(x.get("name")) for x in (self.state.get("built_phase_a_kits") or [])}
                existing_kit_labels = {
                    str(k.get("label") or "")
                    for k in (w.payload_kits or {}).values()
                    if isinstance(k, dict)
                }
                mod_costs = _module_import_costs(self.catalog)
                mfg_mult = _manufacturing_cost_mult(self.catalog, home_sp)
                for kit_spec in PHASE_A_ORBITAL_KITS:
                    kname = str(kit_spec["name"])
                    if kname in built_phase_a or kname in existing_kit_labels:
                        continue
                    kframe = str(kit_spec["frame"])
                    kmods = list(kit_spec["modules"])
                    kbp_id = self._find_blueprint_id(w, kname)
                    if not kbp_id:
                        kbp_act = A.register_blueprint(kname, kframe, kmods)
                        meta = {
                            "tag": f"register_bp:{kname}",
                            "kind": "register_blueprint",
                            "blueprint_name": kname,
                            "category": kit_spec["role"],
                        }
                        return "act", (f"register Phase A orbital kit blueprint {kname}", [kbp_act], 0.0, meta)

                    base_cost = mod_costs.get(kframe, FRAME_ORBITAL_IMPORT_COST_USD) + sum(
                        mod_costs.get(m, 15_000.0) for m in kmods
                    )
                    kit_cost = round(base_cost * mfg_mult, 2)
                    spendable = max(0.0, cash - float(self.cfg.cash_floor_usd))
                    if spendable + 1e-6 < kit_cost:
                        if self.cfg.enable_credit_scaling and orbit_ready:
                            kit_opt = {
                                "build_cost_usd": kit_cost,
                                "revenue_per_tick_usd": float(kit_spec["expected_rev_per_tick_usd"]),
                            }
                            cd = self.evaluate_credit_for_option(w, kit_opt, orbit_achieved=True)
                            draw_amt = float(cd.get("draw_amount_usd") or 0.0)
                            if (
                                cd.get("recommendation") == "draw_credit"
                                and cd.get("net_nev_positive") is True
                                and cd.get("action")
                                and debt + draw_amt <= CREDIT_CEILING_ORBIT_USD + 1e-6
                            ):
                                orig_fee = round(draw_amt * CREDIT_ORIGINATION_FEE_RATE, 2)
                                meta = {
                                    "tag": f"credit_draw:{kname}:{int(round(draw_amt))}",
                                    "kind": "draw_credit",
                                    "draw_amount_usd": draw_amt,
                                    "origination_fee_usd": orig_fee,
                                    "net_nev_delta_usd": cd["net_nev_delta_usd"],
                                }
                                return "act", (
                                    f"draw Venture Credit ${draw_amt:,.0f} for {kname} (orig fee ${orig_fee:,.0f})",
                                    [cd["action"]],
                                    orig_fee,
                                    meta,
                                )
                            return "wait", f"credit scaling declined for {kname}: {cd.get('reason')}"
                        return "wait", (
                            f"insufficient cash above floor for Phase A kit {kname} "
                            f"(need ${kit_cost:,.0f}, spendable ${spendable:,.0f})"
                        )

                    act = A.build_assembly(kbp_id, home_sp, label=kname, packed=True)
                    meta = {
                        "tag": f"build_phase_a:{kname}",
                        "kind": "phase_a_kit",
                        "name": kname,
                        "label": kname,
                        "blueprint_id": kbp_id,
                        "blueprint_name": kname,
                        "packed": True,
                    }
                    return "act", (
                        f"build Phase A Earth PayloadKit {kname} at {home_sp} (est ${kit_cost:,.0f})",
                        [act],
                        kit_cost,
                        meta,
                    )

                phase_a2 = self._plan_phase_a2_delivery(w, home_sp, opt, bom)
                if phase_a2 is not None:
                    return phase_a2

                return "wait", (
                    f"Phase A kits built; waiting for orbital shipyard_core + off-Earth BOM "
                    f"({', '.join(sorted(bom))}) to fabricate {bp_name} in orbit"
                )

            # Earth cash-buildable blueprint (zero off-Earth BOM, e.g. `albion_biopharma_lab`)
            bp_id = self._find_blueprint_id(w, bp_name)
            if opt["category"] == "zero_g_manufacturing" and not bp_id:
                # Reuse a verified name from before the version change, never
                # the fabricator previously registered as a lab at t2933.
                legacy_id = self._find_blueprint_id(w, "albion_biopharma_lab")
                legacy = w.blueprints.get(legacy_id) or {}
                if (legacy.get("frame") == opt_frame
                        and sorted(legacy.get("modules") or []) == sorted(opt_modules)):
                    bp_id = legacy_id
            if not bp_id:
                meta = {
                    "tag": f"register_bp:{bp_name}",
                    "kind": "register_blueprint",
                    "blueprint_name": bp_name,
                    "category": opt["category"],
                }
                return "act", (f"register blueprint {bp_name} ({opt['category']})", [opt["blueprint_action"]], 0.0, meta)

            if opt["category"] == "zero_g_manufacturing":
                actual = w.blueprints.get(bp_id) or {}
                if ("shipyard_core" not in (actual.get("modules") or [])
                        or sorted(actual["modules"]) != sorted(opt_modules)
                        or actual.get("frame") != opt_frame):
                    return "wait", f"verify shipyard_core lab design {bp_id} in a current snapshot"
            build_cost = float(opt["build_cost_usd"])
            spendable = max(0.0, cash - float(self.cfg.cash_floor_usd))
            if spendable + 1e-6 < build_cost:
                if self.cfg.enable_credit_scaling and orbit_ready:
                    cd = self.evaluate_credit_for_option(w, opt, orbit_achieved=True)
                    draw_amt = float(cd.get("draw_amount_usd") or 0.0)
                    if (
                        cd.get("recommendation") == "draw_credit"
                        and cd.get("net_nev_positive") is True
                        and cd.get("action")
                        and debt + draw_amt <= CREDIT_CEILING_ORBIT_USD + 1e-6
                    ):
                        orig_fee = round(draw_amt * CREDIT_ORIGINATION_FEE_RATE, 2)
                        meta = {
                            "tag": f"credit_draw:{bp_name}:{int(round(draw_amt))}",
                            "kind": "draw_credit",
                            "draw_amount_usd": draw_amt,
                            "origination_fee_usd": orig_fee,
                            "net_nev_delta_usd": cd["net_nev_delta_usd"],
                        }
                        return "act", (
                            f"draw Venture Credit ${draw_amt:,.0f} for {bp_name} (orig fee ${orig_fee:,.0f})",
                            [cd["action"]],
                            orig_fee,
                            meta,
                        )
                    return "wait", f"credit scaling declined for {bp_name}: {cd.get('reason')}"
                return "wait", (
                    f"insufficient cash above floor for {bp_name} "
                    f"(need ${build_cost:,.0f}, spendable ${spendable:,.0f})"
                )

            sat_list_key = "built_zero_g_labs"
            sat_idx = len(self.state.get(sat_list_key) or []) + 1
            label = f"albion-biopharma-{opt['node_id']}-{sat_idx}"
            is_packed = True if opt_frame != "frame_launcher" else bool(self.cfg.build_packed)
            act = A.build_assembly(bp_id, home_sp, label=label, packed=is_packed)
            meta = {
                "tag": f"build_sat:{label}",
                "kind": opt["category"],
                "label": label,
                "blueprint_id": bp_id,
                "blueprint_name": bp_name,
                "target_node": opt["node_id"],
                "packed": is_packed,
            }
            return "act", (
                f"build {label} ({opt['category']} -> {opt['node_id']}, payback {opt['payback_ticks']}t, est ${build_cost:,.0f})",
                [act],
                build_cost,
                meta,
            )

        # 5. Repay Venture Credit debt when surplus cash exceeds floor
        if self.cfg.enable_credit_scaling and debt > 1e-6:
            cd = self.evaluate_credit_for_option(w, None, orbit_achieved=orbit_ready)
            if cd.get("recommendation") == "repay_credit" and cd.get("action"):
                repay_amt = float(cd["repay_amount_usd"])
                meta = {
                    "tag": f"credit_repay:{int(round(repay_amt))}",
                    "kind": "repay_credit",
                    "repay_amount_usd": repay_amt,
                }
                return "act", (
                    f"repay Venture Credit ${repay_amt:,.0f}",
                    [cd["action"]],
                    repay_amt,
                    meta,
                )

        return "wait", "nominal (revenue fleet targets satisfied)"

    def _plan_earth_to_leo_flight(
        self,
        w: WorldView,
        home_sp: str,
        *,
        dest_node: str = "leo_return",
        kits: list[str] | None = None,
        cargo: dict[str, float] | None = None,
        flight_tag: str = "shuttle",
    ) -> tuple[str, Any]:
        """Step-by-step Earth->LEO Starter Lifter workflow: build -> buy -> refuel -> FSW -> launch."""
        cash = float(w.cash or 0.0)
        launcher = None
        launcher_bp = None
        recent_launched = {
            str(x.get("assembly_id"))
            for x in (self.state.get("shuttle_launches") or [])
            if w.tick is None or x.get("tick") is None or abs(int(w.tick) - int(x["tick"])) < 20
        }
        for aid in sorted(w.assemblies):
            if aid in recent_launched:
                continue
            asm = w.assemblies[aid]
            if asm.in_transit or asm.node_id != home_sp:
                continue
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            if (bp or {}).get("frame") == "frame_launcher" or (bp or {}).get("has_booster_stage"):
                launcher, launcher_bp = asm, bp
                break

        if launcher is None or launcher_bp is None:
            booster_info = analyze_recovered_boosters(w, self.catalog)
            reused_count = len(self.state.get("reused_booster_builds") or [])
            use_recovered = booster_info["recovered_count"] > reused_count and booster_info["best_blueprint"]
            if use_recovered:
                best_bp = booster_info["best_blueprint"]
                bp_id = best_bp["blueprint_id"]
                build_cost = float(best_bp["discounted_build_cost_usd"])
            else:
                bp_id = next(
                    (
                        k for k, v in sorted((w.blueprints or {}).items())
                        if isinstance(v, dict) and (v.get("frame") == "frame_launcher" or v.get("has_booster_stage"))
                    ),
                    None,
                )
                if not bp_id:
                    return "wait", f"no Earth launcher blueprint available at {home_sp}"
                raw_cost = float((w.blueprints[bp_id] or {}).get("import_cost") or 200_000.0)
                build_cost = round(raw_cost * _manufacturing_cost_mult(self.catalog, home_sp), 2)
            if cash - build_cost < self.cfg.cash_floor_usd:
                return "wait", f"insufficient cash above floor for LEO cargo lifter (${build_cost:,.0f})"
            idx = len(self.state.get("shuttle_launches") or []) + reused_count + 1
            label = f"albion-shuttle-lifter-{idx}"
            act = A.build_assembly(bp_id, home_sp, label=label)
            meta = {
                "tag": f"shuttle_build:{label}",
                "kind": "booster_launcher" if use_recovered else "shuttle_launcher",
                "label": label,
                "blueprint_id": bp_id,
                "savings_usd": booster_info["best_blueprint"]["savings_usd"] if use_recovered else 0.0,
            }
            return "act", (f"build {label} at {home_sp} for LEO delivery (est ${build_cost:,.0f})", [act], build_cost, meta)

        veh = VehicleModel.from_blueprint(launcher_bp)
        need_prop = veh.propellant_order(1.0)
        total_need = sum(float(t) for t in need_prop.values())
        refueled_set = set(self.state.get("refueled_shuttles") or [])
        already_fueled = (
            (total_need > 0.0 and launcher.fuel_total_t is not None and float(launcher.fuel_total_t) >= 0.98 * total_need)
            or launcher.assembly_id in refueled_set
            or (
                self._has_ok_receipt("refueled", launcher.assembly_id)
                and (launcher.fuel_total_t is None or float(launcher.fuel_total_t) >= 0.98 * total_need)
            )
        )
        inv = w.node_inventory(home_sp)
        safe_cargo = {
            com: float(qty)
            for com, qty in sorted((cargo or {}).items())
            if com not in EARTH_NON_BUYABLE_COMMODITIES or float(inv.get(com, 0.0)) + 1e-6 >= float(qty)
        }
        buy_batch: list[dict] = []
        buy_cost = 0.0
        if not already_fueled:
            for com, t in sorted(need_prop.items()):
                deficit = float(t) - float(launcher.tanks_t.get(com, 0.0)) - float(inv.get(com, 0.0))
                if deficit > 0.01:
                    q = math.ceil(deficit * 1.002 * 100.0) / 100.0
                    buy_batch += A.spot_buy_split("earth", com, q)
                    buy_cost += q * estimate_spot_buy_cost(self.catalog, home_sp, com, 1.0)
        for com, qty in sorted(safe_cargo.items()):
            if com in EARTH_NON_BUYABLE_COMMODITIES:
                continue
            need_c = float(qty) - float(inv.get(com, 0.0))
            if need_c > 0.01:
                q = math.ceil(need_c * 100.0) / 100.0
                buy_batch += A.spot_buy_split("earth", com, q)
                buy_cost += estimate_spot_buy_cost(self.catalog, home_sp, com, q)
        if buy_batch:
            if cash - buy_cost < self.cfg.cash_floor_usd:
                return "wait", f"insufficient cash above floor for shuttle fuel/cargo (${buy_cost:,.0f})"
            meta = {"tag": f"shuttle_buy:{flight_tag}:{launcher.assembly_id}", "kind": "shuttle_buy"}
            return "act", (f"buy shuttle propellant & orbital BOM (~${buy_cost:,.0f})", buy_batch, round(buy_cost, 2), meta)

        if not already_fueled:
            load = {c: round(max(0.0, float(t) - float(launcher.tanks_t.get(c, 0.0))), 3) for c, t in need_prop.items()}
            load = {c: v for c, v in load.items() if v > 0.01}
            if load:
                act = A.refuel(launcher.assembly_id, **load)
                meta = {
                    "tag": f"shuttle_refuel:{flight_tag}:{launcher.assembly_id}",
                    "kind": "shuttle_refuel",
                    "assembly_id": launcher.assembly_id,
                }
                return "act", (f"refuel {launcher.assembly_id} for {dest_node}", [act], 0.0, meta)

        bound_fsw = set(self.state.get("bound_fsw_pairs") or [])
        for pname in ("albion-ascent", "albion-booster"):
            if pname == "albion-booster" and not getattr(veh, "reusable", False):
                continue
            try:
                prog = registry.get(pname)
            except KeyError:
                continue
            if not prog.lint().ok:
                continue
            if not prog.qualified and not self.cfg.allow_unqualified:
                return "wait", f"{prog.version_name} not qualified for shuttle launch"
            pid = registry.uploaded_id(self.db, prog)
            if not pid and prog.version_name in json.dumps(w.flight_software):
                pid = prog.version_name
            if not pid:
                meta = {"tag": f"shuttle_upload:{pname}", "kind": "upload_fsw", "record_prog": prog.name}
                return "act", (f"upload {prog.version_name} for shuttle", [prog.upload_action()], 0.0, meta)
            bound = (launcher.flight_programs or {}).get(prog.phase or "")
            pair_key = f"{launcher.assembly_id}:{pname}"
            already_bound = (
                bool(bound and (pid in str(bound) or prog.version_name in str(bound)))
                or pair_key in bound_fsw
                or self._has_ok_receipt("bound", launcher.assembly_id, prog.version_name)
            )
            if not already_bound:
                meta = {
                    "tag": f"shuttle_bind:{launcher.assembly_id}:{pname}",
                    "kind": "bind_fsw",
                    "assembly_id": launcher.assembly_id,
                    "program_name": pname,
                }
                return "act", (f"bind {prog.version_name} to {launcher.assembly_id}", [prog.bind_action(launcher.assembly_id, pid)], 0.0, meta)

        wx = w.weather or {}
        clr = wx.get("clearance")
        if clr in ("scrub", "caution", None):
            return "wait", f"shuttle waiting for clear weather at {home_sp} (clearance={clr})"

        port = next((p for p in (self.catalog.get("earth_spaceports") or []) if p.get("id") == home_sp), None)
        dest_el = next(
            (n.get("orbital_elements") for n in (self.catalog.get("nodes") or []) if n.get("id") == dest_node),
            None,
        )
        if not port or not dest_el:
            return "wait", f"missing spaceport {home_sp} or destination {dest_node} geometry"
        sol = solve_azimuth(
            port["lat_deg"],
            float(dest_el["inc_deg"]),
            port["min_azimuth_deg"],
            port["max_azimuth_deg"],
            float(dest_el["a"]),
        )
        launch_act = A.launch_earth(launcher.assembly_id, dest_node, sol.azimuth_deg, cargo=safe_cargo or None, kits=kits or None)
        meta = {
            "tag": f"shuttle_launch:{flight_tag}:{launcher.assembly_id}",
            "kind": "shuttle_launch",
            "assembly_id": launcher.assembly_id,
            "destination_node": dest_node,
            "kits": kits or [],
            "cargo": safe_cargo or {},
        }
        return "act", (
            f"launch {launcher.assembly_id} -> {dest_node} az {sol.azimuth_deg:.2f} (kits={kits or []}, cargo={safe_cargo or {}})",
            [launch_act],
            0.0,
            meta,
        )

    def _plan_phase_a2_delivery(
        self,
        w: WorldView,
        home_sp: str,
        opt: dict[str, Any] | None,
        bom: dict[str, float] | None,
    ) -> tuple[str, Any] | None:
        """Deploy arrived off-Earth PayloadKits, launch stowed Earth kits, and shuttle missing orbital BOM."""
        deployed = set(self.state.get("deployed_kits") or [])
        launched_kit_ids = {
            str(k)
            for x in (self.state.get("shuttle_launches") or [])
            for k in (x.get("kits") or [])
        }

        # 1. Unpack any PayloadKit that has already arrived off-Earth ($0)
        for kid in sorted(w.payload_kits or {}):
            if kid in deployed:
                continue
            kit = w.payload_kits[kid]
            if not isinstance(kit, dict):
                continue
            knode = kit.get("node_id")
            if knode and not _is_earth_node(knode):
                label = str(kit.get("label") or kid)
                act = A.deploy_kit(kid, label=label)
                meta = {"tag": f"deploy_kit:{kid}", "kind": "deploy_kit", "kit_id": kid, "node_id": knode, "label": label}
                return "act", (f"deploy off-Earth PayloadKit {label} ({kid}) at {knode}", [act], 0.0, meta)

        for rec in (self.state.get("shuttle_launches") or []):
            lasm = w.assemblies.get(str(rec.get("assembly_id") or ""))
            if lasm is not None and not lasm.in_transit and lasm.node_id and not _is_earth_node(lasm.node_id):
                for kid in (rec.get("kits") or []):
                    skid = str(kid)
                    if skid in deployed:
                        continue
                    label = str(((w.payload_kits or {}).get(skid) or {}).get("label") or skid)
                    act = A.deploy_kit(skid, label=label)
                    meta = {"tag": f"deploy_kit:{skid}", "kind": "deploy_kit", "kit_id": skid, "node_id": lasm.node_id, "label": label}
                    return "act", (f"deploy off-Earth PayloadKit {label} ({skid}) at {lasm.node_id}", [act], 0.0, meta)

        # 2. Launch Earth-stowed PayloadKits (`albion-leo-shipyard` first!) + up to 2 t seed BOM to `leo_return`
        has_own_shipyard = (
            any(y["mode"] == "local" for y in discover_orbital_shipyards(self.db, w))
            or any(
                "shipyard" in str(((w.payload_kits or {}).get(k) or {}).get("label") or "").lower()
                for k in (deployed | launched_kit_ids)
            )
            or any(
                "shipyard" in str(d.get("label") or "").lower()
                for d in (self.state.get("deployed_kit_assemblies") or [])
                if isinstance(d, dict)
            )
        )
        earth_kits: list[tuple[int, str, str, float]] = []
        kit_mass_by_name = {
            str(s["name"]): _blueprint_dry_mass_t(self.catalog, str(s["frame"]), list(s["modules"]))
            for s in PHASE_A_ORBITAL_KITS
        }
        for kid, kit in sorted((w.payload_kits or {}).items()):
            if kid in deployed or kid in launched_kit_ids:
                continue
            if not isinstance(kit, dict) or kit.get("node_id") != home_sp:
                continue
            klabel = str(kit.get("label") or kid)
            if has_own_shipyard and klabel == "albion-leo-fab":
                continue
            prio = 0 if ("shipyard" in klabel or "biopharma" in klabel) else (1 if "fab" in klabel else 2)
            est_m = float(kit.get("mass_t") or kit_mass_by_name.get(klabel, 12.25 if "biopharma" in klabel else 11.1))
            earth_kits.append((prio, kid, klabel, est_m))
        if earth_kits:
            earth_kits.sort()
            _, kid, klabel, kmass = earth_kits[0]
            seed_cargo: dict[str, float] = {}
            headroom = max(0.0, 13.3 - kmass)
            # Only spot-buy Earth-available silicon here (refined_rare & water_ice are off-Earth/P2P only)
            if headroom >= 2.0 and "shipyard" in klabel:
                seed_cargo = {"silicon": 2.0}
            elif headroom >= 1.0:
                seed_cargo = {"silicon": round(min(1.0, headroom), 2)}
            return self._plan_earth_to_leo_flight(
                w, home_sp, dest_node="leo_return", kits=[kid], cargo=seed_cargo, flight_tag=f"kit:{klabel}",
            )

        # 3. If an orbital shipyard exists at `leo_return` (or similar orbital node) and BOM is short, shuttle Earth-buyable BOM chunk
        yards = discover_orbital_shipyards(self.db, w)
        if yards and opt and bom:
            dest_node = str(yards[0]["node_id"])
            inv = w.node_inventory(dest_node)
            earth_inv = w.node_inventory(home_sp)
            chunk: dict[str, float] = {}
            rem_cap = 13.0
            for com, req_qty in sorted(bom.items()):
                need = round(max(0.0, float(req_qty) - float(inv.get(com, 0.0))), 2)
                if need <= 0.01 or rem_cap <= 0.1:
                    continue
                if com == "zero_g_semiconductors":
                    # Earth buys only silicon; add refined_rare only if already on hand at home_sp
                    sneed = round(max(0.0, need * 1.65 - float(inv.get("silicon", 0.0))), 2)
                    stake = round(min(sneed, rem_cap), 2)
                    if stake > 0.01:
                        chunk["silicon"] = round(chunk.get("silicon", 0.0) + stake, 2)
                        rem_cap = round(rem_cap - stake, 2)
                    rneed = round(min(max(0.0, need * 0.65 - float(inv.get("refined_rare", 0.0))), float(earth_inv.get("refined_rare", 0.0)), rem_cap), 2)
                    if rneed > 0.01:
                        chunk["refined_rare"] = round(chunk.get("refined_rare", 0.0) + rneed, 2)
                        rem_cap = round(rem_cap - rneed, 2)
                    continue
                if com in EARTH_NON_BUYABLE_COMMODITIES and float(earth_inv.get(com, 0.0)) <= 0.01:
                    continue
                avail_limit = float(earth_inv.get(com, 0.0)) if com in EARTH_NON_BUYABLE_COMMODITIES else need
                take = round(min(need, avail_limit, rem_cap), 2)
                if take > 0.01:
                    chunk[com] = round(chunk.get(com, 0.0) + take, 2)
                    rem_cap = round(rem_cap - take, 2)
            if chunk:
                return self._plan_earth_to_leo_flight(
                    w, home_sp, dest_node=dest_node, cargo=chunk, flight_tag=f"bom:{dest_node}",
                )
        return None

    def preview(self, w: WorldView) -> dict[str, Any]:
        verdict, payload = self.plan(w)
        if verdict == "act":
            intent, batch, est_usd, meta = payload
            return {
                "verdict": "act",
                "intent": intent,
                "estimated_usd": est_usd,
                "tag": meta.get("tag"),
                "actions": _brief(batch),
            }
        return {"verdict": verdict, "note": payload, "estimated_usd": 0.0, "actions": []}

    def _apply_confirmed_meta(self, meta: dict[str, Any], batch: list[dict], hits: list[dict], w: WorldView) -> None:
        st = self.state
        tag = str(meta.get("tag") or "")
        kind = str(meta.get("kind") or "")
        cid = hits[0].get("created_id") if hits else None

        for a, h in zip(batch, hits):
            if a.get("kind") == "upload_site_autonomy" and h.get("created_id"):
                try:
                    prog = registry.get(a["name"])
                    registry.mark_uploaded(self.db, prog.sha256, h["created_id"], h["tick"])
                except KeyError:
                    pass

        if tag == "peering_policy":
            st["peering_configured"] = True
        elif tag.startswith("utility_tariff:") and meta.get("assembly_id"):
            arr = list(st.get("tariffed_assemblies") or [])
            if meta["assembly_id"] not in arr:
                arr.append(meta["assembly_id"])
            st["tariffed_assemblies"] = arr
        elif tag.startswith("earth_pad_tariff:") and meta.get("spaceport_id"):
            arr = list(st.get("tariffed_pads") or [])
            if meta["spaceport_id"] not in arr:
                arr.append(meta["spaceport_id"])
            st["tariffed_pads"] = arr
        elif tag.startswith("bind_autonomy:"):
            aid = tag.split(":", 1)[1]
            arr = list(st.get("bound_autonomy_aids") or [])
            if aid and aid not in arr:
                arr.append(aid)
            st["bound_autonomy_aids"] = arr
        elif kind == "register_blueprint" and meta.get("blueprint_name"):
            reg = st.setdefault("registered_blueprints", {})
            reg[meta["blueprint_name"]] = cid or meta["blueprint_name"]
        elif kind == "phase_a_kit":
            st.setdefault("built_phase_a_kits", []).append({
                "name": meta.get("name"),
                "label": meta.get("label"),
                "blueprint_id": meta.get("blueprint_id"),
                "kit_id": cid,
                "tick": w.tick,
            })
        elif kind == "beamed_power":
            st.setdefault("built_power_sats", []).append({
                "label": meta.get("label"),
                "blueprint_id": meta.get("blueprint_id"),
                "target_node": meta.get("target_node"),
                "assembly_id": None if meta.get("packed") else cid,
                "kit_id": cid if meta.get("packed") else None,
                "tick": w.tick,
            })
        elif kind == "orbital_compute":
            st.setdefault("built_compute_sats", []).append({
                "label": meta.get("label"),
                "blueprint_id": meta.get("blueprint_id"),
                "target_node": meta.get("target_node"),
                "assembly_id": None if meta.get("packed") else cid,
                "kit_id": cid if meta.get("packed") else None,
                "tick": w.tick,
            })
        elif kind == "zero_g_manufacturing":
            st.setdefault("built_zero_g_labs", []).append({
                "label": meta.get("label"),
                "blueprint_id": meta.get("blueprint_id"),
                "target_node": meta.get("target_node"),
                "assembly_id": None if meta.get("packed") else cid,
                "kit_id": cid if meta.get("packed") else None,
                "tick": w.tick,
            })
        elif kind == "booster_launcher":
            st.setdefault("reused_booster_builds", []).append({
                "label": meta.get("label"),
                "blueprint_id": meta.get("blueprint_id"),
                "assembly_id": cid,
                "savings_usd": meta.get("savings_usd"),
                "tick": w.tick,
            })
        elif kind == "draw_credit":
            st.setdefault("credit_draws", []).append({
                "draw_amount_usd": meta.get("draw_amount_usd"),
                "origination_fee_usd": meta.get("origination_fee_usd"),
                "tick": w.tick,
            })
        elif kind == "deploy_kit" and meta.get("kit_id"):
            arr = list(st.get("deployed_kits") or [])
            if meta["kit_id"] not in arr:
                arr.append(meta["kit_id"])
            st["deployed_kits"] = arr
            st.setdefault("deployed_kit_assemblies", []).append({
                "kit_id": meta["kit_id"],
                "assembly_id": cid,
                "label": meta.get("label"),
                "node_id": meta.get("node_id"),
                "tick": w.tick,
            })
        elif kind == "shuttle_refuel":
            aid = meta.get("assembly_id") or (batch[0].get("assembly_id") if batch else None)
            if aid:
                arr = list(st.get("refueled_shuttles") or [])
                if aid not in arr:
                    arr.append(aid)
                st["refueled_shuttles"] = arr
        elif kind == "bind_fsw":
            aid = meta.get("assembly_id")
            pname = meta.get("program_name")
            if (not aid or not pname) and tag.startswith("shuttle_bind:"):
                parts = tag.split(":", 2)
                if len(parts) == 3:
                    aid, pname = aid or parts[1], pname or parts[2]
            if aid and pname:
                pair = f"{aid}:{pname}"
                arr = list(st.get("bound_fsw_pairs") or [])
                if pair not in arr:
                    arr.append(pair)
                st["bound_fsw_pairs"] = arr
        elif kind == "shuttle_launch":
            aid = meta.get("assembly_id")
            if aid and aid in (st.get("refueled_shuttles") or []):
                st["refueled_shuttles"] = [x for x in st["refueled_shuttles"] if x != aid]
            st.setdefault("shuttle_launches", []).append({
                "assembly_id": aid,
                "destination_node": meta.get("destination_node"),
                "kits": meta.get("kits") or [],
                "cargo": meta.get("cargo") or {},
                "tick": w.tick,
            })

    def _reconcile_pending(self, w: WorldView) -> str | None:
        st = self.state
        pend = st.get("pending")
        if not pend:
            return None
        batch: list[dict] = pend["batch"]
        if pend["status"] == "dry_run":
            return f"[dry-run] would wait for receipts of '{pend['intent']}'"

        claimed = set(st.get("claimed", []))
        confirmed_map: dict[str, dict] = pend.setdefault("confirmed", {})
        posted_tick = int(pend.get("tick") or 0)

        def_exec = deferred_execute_tick(self.db, posted_tick, epoch=w.stream_epoch)
        if def_exec is not None:
            pend["deferred_execute_tick"] = max(int(pend.get("deferred_execute_tick") or 0), def_exec)

        unmatched_indices = [i for i in range(len(batch)) if str(i) not in confirmed_map]
        unmatched_batch = [batch[i] for i in unmatched_indices]
        pend_meta = pend.get("meta")
        extra_terms = (
            [
                str(x)
                for x in (pend_meta.get("blueprint_name"), pend_meta.get("blueprint_id"), pend_meta.get("label"))
                if x
            ]
            if isinstance(pend_meta, dict)
            else []
        )
        hits = _match_build_receipts_with_fallback(
            self.db,
            unmatched_batch,
            posted_tick,
            claimed,
            epoch=w.stream_epoch,
            extra_terms=extra_terms,
        )

        for idx, h in zip(unmatched_indices, hits):
            if h is None:
                continue
            if h.get("deferred") and h.get("ok") is not False:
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
                st["attempt"] = int(st.get("attempt", 0)) + 1
                st["pending"] = None
                note = "; ".join(h["summary"] for h in bad)
                st.setdefault("history", []).append({"tick": w.tick, "failed": note, "at": time.time()})
                if st["attempt"] >= MAX_ATTEMPTS:
                    st["halted"] = f"revenue_fleet failed {MAX_ATTEMPTS}x: {note}"
                self.save()
                return f"receipt failure: {note}"

            self._apply_confirmed_meta(pend.get("meta") or {}, batch, final_hits, w)
            st["pending"] = None
            st["attempt"] = 0
            st["step"] = "watching"
            st.pop("awaiting_approval", None)
            st.setdefault("history", []).append({
                "tick": w.tick,
                "confirmed": pend["intent"],
                "at": time.time(),
            })
            st["history"] = st["history"][-100:]
            self.save()
            return "confirmed"

        ref_tick = max(posted_tick, int(pend.get("deferred_execute_tick") or 0))
        if w.tick is not None and pend.get("tick") is not None and w.tick - ref_tick > RECEIPT_TIMEOUT_TICKS:
            if not pend.get("resent"):
                surf_n = count_surface_launches(batch, w, self.catalog or None)
                _, status = self.dx.submit(
                    pend["scope"],
                    batch,
                    w.tick,
                    pend["intent"],
                    int(st.get("attempt", 0)),
                    surface_launches=surf_n,
                    estimated_usd=float(pend.get("estimated_usd") or 0.0),
                )
                if status == "rate_limited":
                    self.save()
                    return "rate_limited (resend deferred)"
                if status == "awaiting_approval":
                    st["pending"] = None
                    st["awaiting_approval"] = {"key": pend["key"], "intent": pend["intent"], "tick": w.tick}
                    self.save()
                    return f"{pend['intent']}: awaiting_approval"
                pend["resent"] = True
                pend["resent_tick"] = w.tick
                self.save()
                return f"no receipt after {RECEIPT_TIMEOUT_TICKS} ticks; resent same key ({status})"
            resent_ref = max(ref_tick, int(pend.get("resent_tick") or ref_tick))
            if w.tick - resent_ref > RECEIPT_TIMEOUT_TICKS:
                st["halted"] = f"revenue_fleet: no action_receipt after resend timeout ({pend['intent']})"
                self.save()
                return st["halted"]

        self.save()
        return f"waiting for receipts of '{pend['intent']}'"

    def tick(self, w: WorldView) -> str:
        st = self.state
        if st.get("halted"):
            return f"halted: {st['halted']}"

        pending_msg = self._reconcile_pending(w)
        if pending_msg is not None:
            return pending_msg

        verdict, payload = self.plan(w)
        if verdict == "wait":
            if st.get("last_wait") != payload:
                log.debug("mission %s waiting: %s", self.name, payload)
                st["last_wait"] = payload
                self.save()
            return payload

        intent, batch, est_usd, meta = payload
        if meta.get("record_prog"):
            try:
                registry.record(self.db, registry.get(meta["record_prog"]))
            except KeyError:
                pass

        tag = str(meta.get("tag") or "step")
        # Deterministic tick-independent scope so Navasini/Karan request-bound grants match across ticks
        scope = f"{self.name}:{tag}"
        surf_n = count_surface_launches(batch, w, self.catalog or None)
        key, status = self.dx.submit(
            scope,
            batch,
            w.tick,
            intent,
            int(st.get("attempt", 0)),
            surface_launches=surf_n,
            estimated_usd=float(est_usd),
        )
        if status == "rate_limited":
            return f"{intent}: rate_limited (deferred to next tick)"
        if status == "awaiting_approval":
            # Safe pause: do NOT burn retry attempts and do NOT halt
            st["awaiting_approval"] = {
                "key": key,
                "intent": intent,
                "tag": tag,
                "estimated_usd": float(est_usd),
                "tick": w.tick,
            }
            st["step"] = "awaiting_approval"
            self.save()
            return f"{intent}: awaiting_approval"
        if status == "dry_run":
            st["step"] = "watching"
            st["pending"] = {
                "key": key,
                "scope": scope,
                "batch": batch,
                "intent": intent,
                "tick": w.tick,
                "status": "dry_run",
                "estimated_usd": float(est_usd),
                "meta": meta,
                "confirmed": {},
            }
            self.save()
            return f"{intent}: dry_run"
        if status in ("queued", "deduplicated", "ambiguous", "transport_error"):
            st.pop("awaiting_approval", None)
            prev = self.db.outbox_get(key) if status in ("queued", "deduplicated") else None
            if (
                prev is not None
                and prev["tick"] is not None
                and w.tick is not None
                and int(prev["tick"]) < int(w.tick) - 1
            ):
                claimed = set(st.get("claimed", []))
                prior_tick = int(prev["tick"])
                extra_terms = [
                    str(x)
                    for x in (meta.get("blueprint_name"), meta.get("blueprint_id"), meta.get("label"))
                    if x
                ]
                hits = _match_build_receipts_with_fallback(
                    self.db,
                    batch,
                    max(0, prior_tick - 1),
                    claimed,
                    epoch=w.stream_epoch,
                    extra_terms=extra_terms,
                )
                if all(h is not None and not (h.get("deferred") and h.get("ok") is not False) for h in hits):
                    if all(h["ok"] for h in hits):
                        st["claimed"] = sorted(claimed)[-500:]
                        self._apply_confirmed_meta(meta, batch, hits, w)
                        st["pending"] = None
                        st["attempt"] = 0
                        st["step"] = "watching"
                        st.setdefault("history", []).append({
                            "tick": w.tick,
                            "confirmed": f"{intent} (prior outbox)",
                            "at": time.time(),
                        })
                        self.save()
                        return "confirmed (prior outbox)"
                elif (
                    tag.startswith(("earth_pad_tariff:", "peering_policy", "utility_tariff:", "bind_autonomy:", "shuttle_refuel:", "shuttle_bind:"))
                    and int(w.tick) - prior_tick > RECEIPT_TIMEOUT_TICKS
                ):
                    self._apply_confirmed_meta(meta, batch, [], w)
                    st["pending"] = None
                    st["attempt"] = 0
                    st["step"] = "watching"
                    st.setdefault("history", []).append({
                        "tick": w.tick,
                        "confirmed": f"{intent} (idempotent outbox recovery)",
                        "at": time.time(),
                    })
                    self.save()
                    return "confirmed (idempotent outbox recovery)"

            st["step"] = "pending_receipt"
            st["pending"] = {
                "key": key,
                "scope": scope,
                "batch": batch,
                "intent": intent,
                "tick": w.tick,
                "status": status,
                "estimated_usd": float(est_usd),
                "meta": meta,
                "confirmed": {},
            }
            self.save()
            return f"{intent}: {status}"

        st["attempt"] = int(st.get("attempt", 0)) + 1
        if st["attempt"] >= MAX_ATTEMPTS:
            st["halted"] = f"revenue_fleet: request rejected {MAX_ATTEMPTS}x ({intent})"
        self.save()
        return f"{intent}: {status}"


# --------------------------------------------------------------------------- ZeroGReturnMission
ZERO_G_EXPORT_COMMODITIES = ("zero_g_biopharma", "zblan_fiber", "zero_g_semiconductors")


class ZeroGReturnMission:
    """Configures orbital zero-G labs and schedules <= 14 t chute-capable Earth-return capsule launches."""

    name = "zero_g_return"

    def __init__(self, cfg: NevBlitzConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict):
        self.cfg = cfg
        self.db = db
        self.dx = dispatcher
        self.catalog = catalog
        self.key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self.key) or {
            "step": "watching",
            "attempt": 0,
            "configured_labs": [],
            "return_launches": [],
            "history": [],
        }

    def save(self) -> None:
        self.db.set_meta(self.key, self.state)

    def _required_module(self, recipe: str) -> str:
        """Module the catalog requires for `recipe`; all three zero-G recipes need `shipyard_core`."""
        recs = (self.catalog or {}).get("recipes") or {}
        r = recs.get(recipe) if isinstance(recs, dict) else next(
            (x for x in recs if isinstance(x, dict) and x.get("id") == recipe), None)
        return str((r or {}).get("required_module") or "shipyard_core")

    @staticmethod
    def _is_zero_g_lab(asm, bp: dict | None, required_module: str = "shipyard_core") -> bool:
        # A plain fabricator cannot run vibration-sensitive zero-G recipes: the
        # server rejects the recipe and step 1 would retry forever, blocking returns.
        if asm.in_transit or not asm.node_id or _is_earth_node(asm.node_id):
            return False
        return required_module in set((bp or {}).get("modules") or [])

    @staticmethod
    def _is_return_capsule(asm, bp: dict | None) -> bool:
        if asm.in_transit or not asm.node_id or _is_earth_node(asm.node_id):
            return False
        mods = set((bp or {}).get("modules") or [])
        hs = (bp or {}).get("heatshield") or {}
        has_hs = "heatshield" in mods or float((bp or {}).get("aerobrake_shielding") or 0.0) > 0.0 or bool(
            isinstance(hs, dict) and hs.get("has_chutes") and float(hs.get("diameter_m") or 0.0) > 0.0
        )
        name_hint = "capsule" in str((bp or {}).get("name") or asm.label or "").lower()
        return has_hs or name_hint

    def plan(self, w: WorldView) -> tuple[str, Any]:
        """('act', (intent, batch, estimated_usd, meta)) | ('wait', reason)."""
        if not self.cfg.enable_zero_g_return:
            return "wait", "zero_g_return disabled"

        # 1. Configure orbital shipyard_core labs: mint zero_g_semiconductors if feedstock is ready and scarce, else zero_g_biopharma
        base_recipe = str(self.cfg.zero_g_recipe or "zero_g_biopharma")
        for aid in sorted(w.assemblies):
            asm = w.assemblies[aid]
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            if not self._is_zero_g_lab(asm, bp, self._required_module(base_recipe)):
                continue
            inv = w.node_inventory(str(asm.node_id))
            target_recipe = base_recipe
            if (
                inv.get("zero_g_semiconductors", 0.0) < 1.5
                and inv.get("refined_rare", 0.0) >= 0.35
                and inv.get("silicon", 0.0) >= 0.90
                and inv.get("zero_g_biopharma", 0.0) < float(self.cfg.zero_g_return_min_tonnes)
            ):
                target_recipe = "fabricate_zero_g_semiconductors"
            pol = asm.policy or {}
            if pol.get("recipe") != target_recipe or pol.get("enabled") is False:
                act = A.set_policy(aid, recipe=target_recipe, duty_cycle=1.0, enabled=True)
                meta = {"tag": f"set_recipe:{aid}:{target_recipe}", "kind": "set_recipe", "assembly_id": aid}
                return "act", (f"configure {aid} zero-G recipe -> {target_recipe}", [act], 0.0, meta)

        # 2. Check orbital nodes for accumulated zero-G exports ready for <= 14 t Earth capsule return
        for aid in sorted(w.assemblies):
            asm = w.assemblies[aid]
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            if not self._is_return_capsule(asm, bp):
                continue
            node_id = str(asm.node_id)
            inv = w.node_inventory(node_id)
            best_com = None
            best_qty = 0.0
            for com in ZERO_G_EXPORT_COMMODITIES:
                q = float(inv.get(com, 0.0))
                if q >= float(self.cfg.zero_g_return_min_tonnes) and q > best_qty:
                    best_com, best_qty = com, q
            if not best_com:
                continue

            # Ensure `albion-capsule` atmospheric_reentry FSW is uploaded & bound
            try:
                prog = registry.get(self.cfg.capsule_program)
            except KeyError:
                return "wait", f"capsule program {self.cfg.capsule_program} not found in registry"
            if not prog.lint().ok:
                return "wait", f"{prog.version_name} fails VM lint"

            pid = registry.uploaded_id(self.db, prog)
            if not pid and prog.version_name in json.dumps(w.flight_software):
                pid = prog.version_name
            if not pid:
                meta = {"tag": f"upload_capsule:{prog.version_name}", "kind": "upload_fsw", "record_prog": prog.name}
                return "act", (f"upload {prog.version_name} for Earth return", [prog.upload_action()], 0.0, meta)

            bound = (asm.flight_programs or {}).get("atmospheric_reentry")
            if not bound or (pid not in str(bound) and prog.version_name not in str(bound)):
                if not prog.qualified and not self.cfg.allow_unqualified:
                    return "wait", f"{prog.version_name} is not qualified - refusing to bind atmospheric_reentry"
                meta = {"tag": f"bind_capsule:{aid}", "kind": "bind_fsw", "assembly_id": aid}
                return "act", (f"bind {prog.version_name} to {aid}", [prog.bind_action(aid, pid)], 0.0, meta)

            # Enforce <= 14.0 t Earth parachute landing mass ceiling
            dry_t = float((bp or {}).get("dry_mass_t") or 6.0)
            fuel_t = float(asm.fuel_total_t or 0.0)
            chute_margin_t = max(0.0, EARTH_CHUTE_MAX_MASS_T - dry_t - fuel_t)
            cap_limit_t = float((bp or {}).get("cargo_capacity_t") or self.cfg.zero_g_return_max_tonnes)
            load_t = round(min(best_qty, chute_margin_t, cap_limit_t, float(self.cfg.zero_g_return_max_tonnes)), 3)
            if load_t < 0.25:
                return "wait", f"capsule {aid} mass margin ({chute_margin_t:.2f} t) too tight for <=14t chute return"

            launch_act = A.launch_orbital(
                aid,
                "earth",
                2.0,
                transfer_mode="hohmann",
                cargo={best_com: load_t},
                entry_fpa_deg=-6.0,
            )
            meta = {
                "tag": f"return:{aid}:{best_com}",
                "kind": "zero_g_return_launch",
                "assembly_id": aid,
                "commodity": best_com,
                "tonnes": load_t,
            }
            return "act", (
                f"launch Earth-return capsule {aid} with {load_t:.2f}t {best_com} (<=14t chute limit)",
                [launch_act],
                0.0,
                meta,
            )

        return "wait", "no orbital zero-G lab policy change or return cargo ready"

    def preview(self, w: WorldView) -> dict[str, Any]:
        verdict, payload = self.plan(w)
        if verdict == "act":
            intent, batch, est_usd, meta = payload
            return {
                "verdict": "act",
                "intent": intent,
                "estimated_usd": est_usd,
                "tag": meta.get("tag"),
                "actions": _brief(batch),
            }
        return {"verdict": verdict, "note": payload, "estimated_usd": 0.0, "actions": []}

    def _reconcile_pending(self, w: WorldView) -> str | None:
        st = self.state
        pend = st.get("pending")
        if not pend:
            return None
        batch: list[dict] = pend["batch"]
        if pend["status"] == "dry_run":
            return f"[dry-run] would wait for receipts of '{pend['intent']}'"

        claimed = set(st.get("claimed", []))
        confirmed_map: dict[str, dict] = pend.setdefault("confirmed", {})
        posted_tick = int(pend.get("tick") or 0)
        unmatched_indices = [i for i in range(len(batch)) if str(i) not in confirmed_map]
        hits = match_receipts(self.db, [batch[i] for i in unmatched_indices], posted_tick, claimed, epoch=w.stream_epoch)
        for idx, h in zip(unmatched_indices, hits):
            if h is not None and not (h.get("deferred") and h.get("ok") is not False):
                confirmed_map[str(idx)] = h
        st["claimed"] = sorted(claimed)[-500:]

        if len(confirmed_map) == len(batch):
            final_hits = [confirmed_map[str(i)] for i in range(len(batch))]
            bad = [h for h in final_hits if not h["ok"]]
            if bad:
                st["attempt"] = int(st.get("attempt", 0)) + 1
                st["pending"] = None
                note = "; ".join(h["summary"] for h in bad)
                if st["attempt"] >= MAX_ATTEMPTS:
                    st["halted"] = f"zero_g_return failed {MAX_ATTEMPTS}x: {note}"
                self.save()
                return f"receipt failure: {note}"
            for a, h in zip(batch, final_hits):
                if a.get("kind") == "upload_flight_software" and h.get("created_id"):
                    try:
                        prog = registry.get(a["name"])
                        registry.mark_uploaded(self.db, prog.sha256, h["created_id"], h["tick"])
                    except KeyError:
                        pass
            meta = pend.get("meta") or {}
            if meta.get("kind") == "set_recipe" and meta.get("assembly_id"):
                arr = list(st.get("configured_labs") or [])
                if meta["assembly_id"] not in arr:
                    arr.append(meta["assembly_id"])
                st["configured_labs"] = arr
            elif meta.get("kind") == "zero_g_return_launch":
                st.setdefault("return_launches", []).append({
                    "assembly_id": meta.get("assembly_id"),
                    "commodity": meta.get("commodity"),
                    "tonnes": meta.get("tonnes"),
                    "tick": w.tick,
                })
            st["pending"] = None
            st["attempt"] = 0
            st["step"] = "watching"
            st.pop("awaiting_approval", None)
            st.setdefault("history", []).append({"tick": w.tick, "confirmed": pend["intent"], "at": time.time()})
            self.save()
            return "confirmed"
        self.save()
        return f"waiting for receipts of '{pend['intent']}'"

    def tick(self, w: WorldView) -> str:
        st = self.state
        if st.get("halted"):
            return f"halted: {st['halted']}"
        pending_msg = self._reconcile_pending(w)
        if pending_msg is not None:
            return pending_msg

        verdict, payload = self.plan(w)
        if verdict == "wait":
            if st.get("last_wait") != payload:
                st["last_wait"] = payload
                self.save()
            return payload

        intent, batch, est_usd, meta = payload
        if meta.get("record_prog"):
            try:
                registry.record(self.db, registry.get(meta["record_prog"]))
            except KeyError:
                pass
        tag = str(meta.get("tag") or "step")
        scope = f"{self.name}:{tag}"
        surf_n = count_surface_launches(batch, w, self.catalog or None)
        key, status = self.dx.submit(
            scope,
            batch,
            w.tick,
            intent,
            int(st.get("attempt", 0)),
            surface_launches=surf_n,
            estimated_usd=float(est_usd),
        )
        if status == "rate_limited":
            return f"{intent}: rate_limited (deferred to next tick)"
        if status == "awaiting_approval":
            st["awaiting_approval"] = {"key": key, "intent": intent, "tag": tag, "tick": w.tick}
            st["step"] = "awaiting_approval"
            self.save()
            return f"{intent}: awaiting_approval"
        if status in ("queued", "deduplicated", "dry_run", "ambiguous", "transport_error"):
            st.pop("awaiting_approval", None)
            st["step"] = "watching" if status == "dry_run" else "pending_receipt"
            st["pending"] = {
                "key": key,
                "scope": scope,
                "batch": batch,
                "intent": intent,
                "tick": w.tick,
                "status": status,
                "estimated_usd": float(est_usd),
                "meta": meta,
                "confirmed": {},
            }
            self.save()
            return f"{intent}: {status}"

        st["attempt"] = int(st.get("attempt", 0)) + 1
        if st["attempt"] >= MAX_ATTEMPTS:
            st["halted"] = f"zero_g_return: request rejected {MAX_ATTEMPTS}x ({intent})"
        self.save()
        return f"{intent}: {status}"


# --------------------------------------------------------------------------- TollboothIntelMission
class TollboothIntelMission:
    """Publishes passive utility tariffs on relays/depots/beamers and lists high-grade `survey_intel`."""

    name = "tollbooth_intel"

    def __init__(self, cfg: NevBlitzConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict):
        self.cfg = cfg
        self.db = db
        self.dx = dispatcher
        self.catalog = catalog
        self.key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self.key) or {
            "step": "watching",
            "attempt": 0,
            "published_keys": [],
            "history": [],
        }

    def save(self) -> None:
        self.db.set_meta(self.key, self.state)

    @staticmethod
    def _action_dedup_key(act: dict[str, Any]) -> str:
        k = str(act.get("kind") or "")
        if k == "set_utility_tariff":
            return f"tariff:{act.get('assembly_id')}"
        if k == "set_earth_pad_tariff":
            return f"pad_tariff:{act.get('spaceport_id')}"
        if k == "publish_service_listing":
            return f"listing:{act.get('service_kind')}:{act.get('node_id')}"
        return f"other:{k}"

    def plan(self, w: WorldView) -> tuple[str, Any]:
        """('act', (intent, batch, estimated_usd, keys)) | ('wait', reason)."""
        if not self.cfg.enable_tollbooth_intel:
            return "wait", "tollbooth_intel disabled"

        done_keys = set(self.state.get("published_keys") or [])
        candidates = plan_tollbooth_and_intel(w, self.catalog, db=self.db)
        batch: list[dict[str, Any]] = []
        keys: list[str] = []
        for act in candidates:
            dk = self._action_dedup_key(act)
            if dk in done_keys:
                continue
            batch.append(act)
            keys.append(dk)
            if len(batch) >= 8:
                break

        if not batch:
            return "wait", "no new utility tariffs or survey_intel listings to publish"

        intent = f"publish {len(batch)} tollbooth/intel action(s): {', '.join(keys[:3])}"
        return "act", (intent, batch, 0.0, keys)

    def preview(self, w: WorldView) -> dict[str, Any]:
        verdict, payload = self.plan(w)
        if verdict == "act":
            intent, batch, est_usd, keys = payload
            return {
                "verdict": "act",
                "intent": intent,
                "estimated_usd": est_usd,
                "keys": keys,
                "actions": _brief(batch),
            }
        return {"verdict": verdict, "note": payload, "estimated_usd": 0.0, "actions": []}

    def _reconcile_pending(self, w: WorldView) -> str | None:
        st = self.state
        pend = st.get("pending")
        if not pend:
            return None
        batch: list[dict] = pend["batch"]
        if pend["status"] == "dry_run":
            return f"[dry-run] would wait for receipts of '{pend['intent']}'"

        claimed = set(st.get("claimed", []))
        confirmed_map: dict[str, dict] = pend.setdefault("confirmed", {})
        posted_tick = int(pend.get("tick") or 0)
        unmatched_indices = [i for i in range(len(batch)) if str(i) not in confirmed_map]
        hits = match_receipts(self.db, [batch[i] for i in unmatched_indices], posted_tick, claimed, epoch=w.stream_epoch)
        for idx, h in zip(unmatched_indices, hits):
            if h is not None and not (h.get("deferred") and h.get("ok") is not False):
                confirmed_map[str(idx)] = h
        st["claimed"] = sorted(claimed)[-500:]

        if len(confirmed_map) == len(batch):
            final_hits = [confirmed_map[str(i)] for i in range(len(batch))]
            bad = [h for h in final_hits if not h["ok"]]
            if bad:
                st["attempt"] = int(st.get("attempt", 0)) + 1
                st["pending"] = None
                note = "; ".join(h["summary"] for h in bad)
                if st["attempt"] >= MAX_ATTEMPTS:
                    st["halted"] = f"tollbooth_intel failed {MAX_ATTEMPTS}x: {note}"
                self.save()
                return f"receipt failure: {note}"
            done_keys = set(st.get("published_keys") or [])
            done_keys.update(pend.get("keys") or [])
            st["published_keys"] = sorted(done_keys)
            st["pending"] = None
            st["attempt"] = 0
            st["step"] = "watching"
            st.pop("awaiting_approval", None)
            st.setdefault("history", []).append({"tick": w.tick, "confirmed": pend.get("keys"), "at": time.time()})
            self.save()
            return "confirmed"
        self.save()
        return f"waiting for receipts of '{pend['intent']}'"

    def tick(self, w: WorldView) -> str:
        st = self.state
        if st.get("halted"):
            return f"halted: {st['halted']}"
        pending_msg = self._reconcile_pending(w)
        if pending_msg is not None:
            return pending_msg

        verdict, payload = self.plan(w)
        if verdict == "wait":
            if st.get("last_wait") != payload:
                st["last_wait"] = payload
                self.save()
            return payload

        intent, batch, est_usd, keys = payload
        scope = f"{self.name}:{'+'.join(sorted(keys))}"[:96]
        key, status = self.dx.submit(
            scope,
            batch,
            w.tick,
            intent,
            int(st.get("attempt", 0)),
            estimated_usd=float(est_usd),
        )
        if status == "rate_limited":
            return f"{intent}: rate_limited (deferred to next tick)"
        if status == "awaiting_approval":
            st["awaiting_approval"] = {"key": key, "intent": intent, "keys": keys, "tick": w.tick}
            st["step"] = "awaiting_approval"
            self.save()
            return f"{intent}: awaiting_approval"
        if status in ("queued", "deduplicated", "dry_run", "ambiguous", "transport_error"):
            st.pop("awaiting_approval", None)
            st["step"] = "watching" if status == "dry_run" else "pending_receipt"
            st["pending"] = {
                "key": key,
                "scope": scope,
                "batch": batch,
                "intent": intent,
                "tick": w.tick,
                "status": status,
                "estimated_usd": float(est_usd),
                "keys": keys,
                "confirmed": {},
            }
            self.save()
            return f"{intent}: {status}"

        st["attempt"] = int(st.get("attempt", 0)) + 1
        if st["attempt"] >= MAX_ATTEMPTS:
            st["halted"] = f"tollbooth_intel: request rejected {MAX_ATTEMPTS}x ({intent})"
        self.save()
        return f"{intent}: {status}"


# --------------------------------------------------------------------------- factory & dry-run planner
def build_nev_blitz_scheduler(
    db: GroundDB,
    dispatcher: Dispatcher,
    catalog: dict,
    *,
    first_orbit_cfg: FirstOrbitConfig | None = None,
    blitz_cfg: NevBlitzConfig | None = None,
) -> FleetScheduler:
    """Build a ready-to-run `FleetScheduler` for the NEV Blitz hackathon profile.

    Includes:
      * `FaultResponder` (runs first every tick for FDIR / thermal / site autonomy)
      * `FirstOrbitMission` (priority 10)
      * `RfpSniperMission` (priority 20)
      * `RevenueFleetMission` (priority 30)
      * `ZeroGReturnMission` (priority 40, when `enable_zero_g_return=True`)
      * `TollboothIntelMission` (priority 50, when `enable_tollbooth_intel=True`)
    """
    bcfg = blitz_cfg or NevBlitzConfig()
    focfg = first_orbit_cfg or FirstOrbitConfig(
        cash_floor_usd=bcfg.cash_floor_usd,
        allow_unqualified=bcfg.allow_unqualified,
    )
    fault_responder = FaultResponder(
        db,
        dispatcher,
        site_autonomy_program=bcfg.site_autonomy_program,
        allow_unqualified_autonomy=bcfg.allow_unqualified,
    )
    missions: list[tuple[int, Any]] = [
        (10, FirstOrbitMission(focfg, db, dispatcher, catalog)),
        (20, RfpSniperMission(bcfg, db, dispatcher, catalog)),
        (30, RevenueFleetMission(bcfg, db, dispatcher, catalog)),
    ]
    if bcfg.enable_zero_g_return:
        missions.append((40, ZeroGReturnMission(bcfg, db, dispatcher, catalog)))
    if bcfg.enable_tollbooth_intel:
        missions.append((50, TollboothIntelMission(bcfg, db, dispatcher, catalog)))

    return FleetScheduler(
        dispatcher,
        missions,
        fault_responder=fault_responder,
    )


def plan_nev_blitz(
    db: GroundDB,
    catalog: dict,
    blitz_cfg: NevBlitzConfig | None = None,
) -> dict[str, Any]:
    """Pure read-only dry-run preview of the NEV Blitz strategy against local SQLite."""
    bcfg = blitz_cfg or NevBlitzConfig()
    w = build_world(db)
    orbit_achieved = _earth_orbit_achieved(db, w)
    macro_prices = _macro_clearing_prices(db, catalog)
    boosters = analyze_recovered_boosters(w, catalog)
    revenue_options = rank_revenue_options(db, w, catalog, bcfg)
    playbook = recommend_next_plays(
        db,
        catalog,
        available_cash=w.cash,
        earth_orbit_achieved=orbit_achieved,
        recovered_boosters=len(w.recovered_boosters or []),
    )

    # Instantiate dry-run mission instances strictly for read-only `.plan()` / `.preview()` inspection
    dx_dry = Dispatcher(db, None, live=False)
    focfg = FirstOrbitConfig(
        cash_floor_usd=bcfg.cash_floor_usd,
        allow_unqualified=bcfg.allow_unqualified,
    )
    fo = FirstOrbitMission(focfg, db, dx_dry, catalog)
    sniper = RfpSniperMission(bcfg, db, dx_dry, catalog)
    rev = RevenueFleetMission(bcfg, db, dx_dry, catalog)
    zg = ZeroGReturnMission(bcfg, db, dx_dry, catalog)
    tb = TollboothIntelMission(bcfg, db, dx_dry, catalog)

    rfp_recommendations = sniper.evaluate_candidates(w)
    top_option = rev._select_next_revenue_option(w) or (revenue_options[0] if revenue_options else None)
    credit_rec = rev.evaluate_credit_for_option(w, top_option, orbit_achieved=orbit_achieved)
    utility_actions = rev._plan_utility_and_peering(w)

    # Peek at next queued actions per mission without mutating DB meta/outbox
    next_queued_actions: list[dict[str, Any]] = []

    fo_step = fo.state.get("step")
    if fo_step not in ("upload_ascent", "upload_booster"):
        fo_verdict, fo_payload = fo.plan(w)
        if fo_verdict == "act":
            fo_intent, fo_batch = fo_payload[0], fo_payload[1]
            fo_est = float(fo_payload[2]) if len(fo_payload) > 2 else float(fo.state.get("est_cost_usd") or 0.0)
            next_queued_actions.append({
                "mission": fo.name,
                "priority": 10,
                "step": fo_step,
                "verdict": fo_verdict,
                "intent": fo_intent,
                "estimated_usd": round(fo_est, 2),
                "actions": _brief(fo_batch),
            })
        else:
            next_queued_actions.append({
                "mission": fo.name,
                "priority": 10,
                "step": fo_step,
                "verdict": fo_verdict,
                "note": fo_payload,
                "estimated_usd": 0.0,
                "actions": [],
            })
    else:
        next_queued_actions.append({
            "mission": fo.name,
            "priority": 10,
            "step": fo_step,
            "verdict": "act",
            "intent": f"upload software ({fo_step})",
            "estimated_usd": 0.0,
            "actions": [{"kind": "upload_flight_software", "step": fo_step}],
        })

    sniper_prev = sniper.preview(w)
    next_queued_actions.append({"mission": sniper.name, "priority": 20, **sniper_prev})

    rev_prev = rev.preview(w)
    next_queued_actions.append({"mission": rev.name, "priority": 30, **rev_prev})

    if bcfg.enable_zero_g_return:
        next_queued_actions.append({"mission": zg.name, "priority": 40, **zg.preview(w)})
    if bcfg.enable_tollbooth_intel:
        next_queued_actions.append({"mission": tb.name, "priority": 50, **tb.preview(w)})

    return {
        "tick": w.tick,
        "cash_usd": w.cash,
        "credit_debt_usd": w.credit_debt,
        "earth_orbit_achieved": orbit_achieved,
        "config": asdict(bcfg),
        "macro_prices": macro_prices,
        "recovered_boosters": boosters,
        "revenue_options": revenue_options,
        "playbook": playbook,
        "rfp_recommendations": rfp_recommendations,
        "credit_recommendation": credit_rec,
        "utility_and_peering_actions": [
            {"tag": u["tag"], "intent": u["intent"], "estimated_usd": u["estimated_usd"], "actions": _brief(u["batch"])}
            for u in utility_actions
        ],
        "next_queued_actions": next_queued_actions,
        "nev_summary": nev_report(db),
    }
