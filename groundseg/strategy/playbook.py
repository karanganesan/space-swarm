"""No Man's Sky -> Space Race v18.4 Winning NEV Playbook & 4-Curve Capital Allocator.

Translates six proven industrial-sandbox compounding strategies into catalog-exact,
schema-validated Space Race v18.4 blueprints, crafting-chain calculators, elastic-market
diversification logic, and passive tollbooth / survey-intel monetization planners:

  1. Orbital AI Compute Farm (`albion_compute_sat` — 10.1 t, ~48-tick payback @ $2,790/tick)
  2. Space-Based Solar Power (`albion_power_sat` — 9.8 t, continuous GEO/SSO beaming)
  3. Zero-G Microgravity Biopharma / ZBLAN / Semis (`albion_biopharma_lab` + `albion_return_capsule`
     <= 14 t chute-capable return — up to 7.22x value multiplier on `zero_g_biopharma`)
  4. Passive Utility Tollbooths & Survey Intel (`albion_relay_tollbooth` + `set_utility_tariff`
     + `publish_service_listing` for `survey_intel`, `depot_fuel`, `power_supply`)
  5. Zero-Fuel Lunar Mass Driver Export (`albion_lunar_mass_driver` — up to 25 t/shot)
  6. 4-Curve Elastic Market Capital Allocator (`recommend_next_plays`) preventing single-curve
     saturation ("NMS Cobalt crash") while compounding the 1.10x active off-Earth infrastructure
     NEV appraisal bonus, -62% recovered booster discount, and $2.5M post-orbit Venture Credit.

All functions in this module are strictly read-only ($0 DSN, zero DB/HTTP mutations).
Live execution MUST still pass through `Dispatcher` + Navasini/Karan's `ApprovalGate`.
"""
from __future__ import annotations

import json
import math
from typing import Any

from .. import actions as A
from ..config import ROOT
from ..daemon.control import estimate_spot_buy_cost
from ..daemon.world import WorldView, build_world
from ..db import GroundDB
from .markets import MACRO_CURVES, analyze_macro_curves, macro_export_price
from .revenue import (
    CREDIT_CEILING_BASE_USD,
    CREDIT_CEILING_ORBIT_USD,
    ZERO_G_BASE_PRICES,
    beamed_power_roi,
    credit_decision,
    earth_pad_tariff_plan,
    orbital_compute_roi,
    utility_tariff_plan,
    zero_g_return_roi,
)
from .rfps import evaluate_rfp, list_open_rfps

STARTER_LIFTER_PAYLOAD_T = 13.5
EARTH_CHUTE_MAX_MASS_T = 14.0
BOOSTER_STAGE1_DISCOUNT = 0.62
INFRA_NEV_APPRAISAL_MULT = 1.10
SATURATION_WARN_RATIO = 0.35
SATURATION_ROTATE_RATIO = 0.65

ZERO_G_RECIPE_ALIASES: dict[str, str] = {
    "zero_g_biopharma": "zero_g_biopharma",
    "biopharma": "zero_g_biopharma",
    "zblan_optical_fiber": "zblan_optical_fiber",
    "zblan_fiber": "zblan_optical_fiber",
    "zblan": "zblan_optical_fiber",
    "fabricate_zero_g_semiconductors": "fabricate_zero_g_semiconductors",
    "zero_g_semiconductors": "fabricate_zero_g_semiconductors",
    "semiconductors": "fabricate_zero_g_semiconductors",
}

DEFAULT_ZERO_G_RECIPES: dict[str, dict[str, Any]] = {
    "zero_g_biopharma": {
        "id": "zero_g_biopharma",
        "inputs": {"refined_rare": 0.25, "silicon": 0.2, "water_ice": 0.8},
        "outputs": {"zero_g_biopharma": 0.45},
        "required_module": "shipyard_core",
    },
    "zblan_optical_fiber": {
        "id": "zblan_optical_fiber",
        "inputs": {"refined_rare": 0.45, "silicon": 0.7},
        "outputs": {"zblan_fiber": 0.6},
        "required_module": "shipyard_core",
    },
    "fabricate_zero_g_semiconductors": {
        "id": "fabricate_zero_g_semiconductors",
        "inputs": {"refined_rare": 0.35, "silicon": 0.9},
        "outputs": {"zero_g_semiconductors": 0.55},
        "required_module": "shipyard_core",
    },
}


def _load_default_catalog() -> dict[str, Any]:
    return json.loads((ROOT / "spacerace-docs" / "catalog.json").read_text())


def _module_index(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(m["kind"]): m for m in (catalog.get("modules") or []) if isinstance(m, dict) and m.get("kind")}


def _spaceport_mfg_mult(catalog: dict[str, Any], spaceport_id: str) -> float:
    for p in catalog.get("earth_spaceports") or []:
        if isinstance(p, dict) and p.get("id") == spaceport_id:
            return float(p.get("manufacturing_cost_mult", 1.0))
    return 1.0


def _is_earth_node(node_id: str | None) -> bool:
    return bool(node_id and (node_id == "earth" or node_id.startswith("earth_")))


def _summarize_modular_bp(
    *,
    key: str,
    name: str,
    role: str,
    frame: str,
    modules: list[str],
    target_nodes: list[str],
    mods_cat: dict[str, dict[str, Any]],
    mfg_mult: float,
    site_autonomy_program: str | None = "albion-site-guardian",
    flight_programs: list[str] | None = None,
    notes: str = "",
) -> dict[str, Any]:
    action = A.register_blueprint(name, frame, modules)
    errs = A.validate_action(action)
    if errs:
        raise ValueError(f"invalid playbook blueprint {key}: {'; '.join(errs)}")

    parts = [frame] + list(modules)
    dry_mass = sum(float((mods_cat.get(p) or {}).get("mass_t", 0.0)) for p in parts)
    p_gen = sum(float((mods_cat.get(p) or {}).get("power_gen_kw", 0.0)) for p in parts)
    p_draw = sum(float((mods_cat.get(p) or {}).get("power_draw_kw", 0.0)) for p in parts)
    h_gen = sum(float((mods_cat.get(p) or {}).get("heat_gen_kw", 0.0)) for p in parts)
    h_rej = sum(float((mods_cat.get(p) or {}).get("heat_reject_kw", 0.0)) for p in parts)
    base_cost = sum(float((mods_cat.get(p) or {}).get("import_cost", 0.0)) for p in parts)
    slot_cap = int((mods_cat.get(frame) or {}).get("slot_capacity", 8))

    return {
        "key": key,
        "name": name,
        "role": role,
        "frame": frame,
        "modules": list(modules),
        "target_nodes": list(target_nodes),
        "slot_count": len(modules),
        "slot_capacity": slot_cap,
        "dry_mass_t": round(dry_mass, 3),
        "starter_lifter_compatible": dry_mass <= STARTER_LIFTER_PAYLOAD_T + 1e-6,
        "power_gen_kw": round(p_gen, 2),
        "power_draw_kw": round(p_draw, 2),
        "power_balanced": p_gen >= p_draw,
        "heat_gen_kw": round(h_gen, 2),
        "heat_reject_kw": round(h_rej, 2),
        "thermal_balanced": h_rej >= h_gen,
        "base_import_cost_usd": round(base_cost, 2),
        "spaceport_build_cost_usd": round(base_cost * mfg_mult, 2),
        "site_autonomy_program": site_autonomy_program,
        "flight_programs": list(flight_programs or []),
        "notes": notes,
        "action": action,
    }


def playbook_blueprints(
    catalog: dict[str, Any] | None = None,
    *,
    spaceport_id: str = "earth_jiuquan",
) -> dict[str, dict[str, Any]]:
    """Return all 6 catalog-backed, thermally/power-balanced, schema-validated playbook blueprints."""
    cat = catalog if catalog is not None else _load_default_catalog()
    mods_cat = _module_index(cat)
    mfg_mult = _spaceport_mfg_mult(cat, spaceport_id)

    bps: dict[str, dict[str, Any]] = {}

    # 1. Orbital AI Compute Sat (10.1 t <= 13.5 t, 240 kW gen >= 185.5 kW draw, 210 kW rej >= 189 kW heat)
    bps["albion_compute_sat"] = _summarize_modular_bp(
        key="albion_compute_sat",
        name="albion_compute_sat",
        role="orbital_compute",
        frame="frame_orbital",
        modules=["compute_cluster", "solar_array", "solar_array", "radiator", "battery_bank"],
        target_nodes=["leo_return", "leo_equatorial", "sso_polar"],
        mods_cat=mods_cat,
        mfg_mult=mfg_mult,
        notes="1x compute_cluster (4.5 PFLOPs @ $2,790/tick nominal, ~48-tick payback at Jiuquan).",
    )

    # 2. Space-Based Solar Power Sat (9.8 t <= 13.5 t, 420 kW self-gen >= 17.5 kW draw, 222 kW rej >= 73 kW heat)
    bps["albion_power_sat"] = _summarize_modular_bp(
        key="albion_power_sat",
        name="albion_power_sat",
        role="beamed_energy",
        frame="frame_orbital",
        modules=["solar_power_transmitter", "radiator", "battery_bank"],
        target_nodes=["geo_ring", "sso_polar", "meo_ring"],
        mods_cat=mods_cat,
        mfg_mult=mfg_mult,
        notes="1x solar_power_transmitter (420 kW self-gen, 9.8 t single Starter Lifter launch to SSO/GEO).",
    )

    # 3. Zero-G Biopharma / ZBLAN / Semiconductor Microgravity Lab (12.25 t <= 13.5 t).
    # The catalog requires shipyard_core for all three zero-G recipes; a fabricator cannot run them.
    # The old name already resolves to a fabricator in the live blueprint registry.
    # Keep the strategy key stable but never select that incompatible server design.
    bps["albion_biopharma_lab"] = _summarize_modular_bp(
        key="albion_biopharma_lab",
        name="albion_biopharma_lab_v2",
        role="zero_g_manufacturing",
        frame="frame_orbital",
        modules=["shipyard_core", "solar_array", "radiator", "battery_bank", "cargo_bay"],
        target_nodes=["leo_return", "leo_freeflyer"],
        mods_cat=mods_cat,
        mfg_mult=mfg_mult,
        notes=(
            "Microgravity zero-G manufacturing lab (12.25 t Starter Lifter fit, shipyard_core) for zero_g_biopharma "
            "($241.8k/t, 7.22x chain), zblan_fiber ($175k/t), and zero_g_semiconductors ($137.7k/t)."
        ),
    )

    # 4. <= 14 t Chute-Capable Earth-Return Capsule (`design_parametric_vehicle` for `albion-capsule`)
    deorbit_stage = A.stage_spec(
        "Deorbit-S1",
        "hydrolox",
        2.5,
        1,
        60.0,
        45.0,
        reusable=False,
    )
    hs = A.heatshield_spec(diameter_m=3.6, ablator_mass_t=0.85, lift_to_drag=0.35, has_chutes=True)
    cap_action = A.design_parametric_vehicle(
        "albion_return_capsule",
        frame="frame_orbital",
        stages=[deorbit_stage],
        heatshield=hs,
        modules=["radiator"],
        solar_area_m2=10.0,
        radiator_area_m2=6.0,
        cargo_capacity_t=6.0,
        vacuum_only=False,
    )
    cap_errs = A.validate_action(cap_action)
    if cap_errs:
        raise ValueError(f"invalid albion_return_capsule: {'; '.join(cap_errs)}")

    # Exact physical dry mass floor from spacerace-docs/physics.md §3
    s_dry = max(0.6, 2.5 * 0.075 + max(60.0 / 1150.0, 0.08) + 0.004 * (45.0 - 8.0) + 0.45)
    cap_dry_mass = (
        float((mods_cat.get("frame_orbital") or {}).get("mass_t", 3.0))
        + float((mods_cat.get("radiator") or {}).get("mass_t", 1.0))
        + s_dry
        + 0.85  # ablator mass
    )
    cap_base_cost = (
        float((mods_cat.get("frame_orbital") or {}).get("import_cost", 34_000.0))
        + float((mods_cat.get("radiator") or {}).get("import_cost", 9_000.0))
        + float((mods_cat.get("heatshield") or {}).get("import_cost", 12_000.0))
        + 21_000.0  # hydrolox deorbit propulsion
    )
    cap_p_gen = 10.0 * 0.30 * 1.36  # ~4.1 kW + frame/solar margin
    # Give enough solar_area_m2 so solar gen >= 5.5 kW draw: 10 m2 at 1 AU yields ~14 kW gross (~3.5 kW elec);
    # bump solar_area_m2=24.0 (~8.5 kW elec) for generous power balance!
    cap_action["solar_area_m2"] = 24.0
    assert A.validate_action(cap_action) == []
    cap_p_gen = 24.0 * 0.35
    cap_p_draw = float((mods_cat.get("frame_orbital") or {}).get("power_draw_kw", 4.0)) + float(
        (mods_cat.get("radiator") or {}).get("power_draw_kw", 1.5)
    )
    cap_h_gen = float((mods_cat.get("frame_orbital") or {}).get("heat_gen_kw", 3.0))
    cap_h_rej = (
        float((mods_cat.get("frame_orbital") or {}).get("heat_reject_kw", 6.0))
        + float((mods_cat.get("radiator") or {}).get("heat_reject_kw", 180.0))
    )
    bps["albion_return_capsule"] = {
        "key": "albion_return_capsule",
        "name": "albion_return_capsule",
        "role": "zero_g_return",
        "frame": "frame_orbital",
        "modules": ["radiator"],
        "target_nodes": ["leo_return", "earth"],
        "slot_count": 1,
        "slot_capacity": int((mods_cat.get("frame_orbital") or {}).get("slot_capacity", 8)),
        "dry_mass_t": round(cap_dry_mass, 3),
        "max_reentry_mass_t": EARTH_CHUTE_MAX_MASS_T,
        "starter_lifter_compatible": cap_dry_mass <= STARTER_LIFTER_PAYLOAD_T + 1e-6,
        "power_gen_kw": round(cap_p_gen, 2),
        "power_draw_kw": round(cap_p_draw, 2),
        "power_balanced": cap_p_gen >= cap_p_draw,
        "heat_gen_kw": round(cap_h_gen, 2),
        "heat_reject_kw": round(cap_h_rej, 2),
        "thermal_balanced": cap_h_rej >= cap_h_gen,
        "base_import_cost_usd": round(cap_base_cost, 2),
        "spaceport_build_cost_usd": round(cap_base_cost * mfg_mult, 2),
        "site_autonomy_program": None,
        "flight_programs": ["albion-capsule"],
        "notes": "Chute-capable (<=14 t Earth reentry) lifting capsule (L/D=0.35, 0.85 t ablator) for zero-G export return.",
        "action": cap_action,
    }

    # 5. Relay Tollbooth & Survey Intel Orbiter (8.55 t <= 13.5 t)
    bps["albion_relay_tollbooth"] = _summarize_modular_bp(
        key="albion_relay_tollbooth",
        name="albion_relay_tollbooth",
        role="tollbooth_intel",
        frame="frame_orbital",
        modules=["comms_relay", "sensor_suite", "solar_array", "battery_bank", "radiator"],
        target_nodes=["farside_relay", "low_mars_orbit", "llo_depot"],
        mods_cat=mods_cat,
        mfg_mult=mfg_mult,
        notes="Dual-purpose comms tollbooth ($120/cmd relay tariff) + orbital geoscan survey_intel publisher.",
    )

    # 6. Zero-Fuel Lunar Mass Driver Export Base (15.4 t lunar surface installation, <= 25 t/shot)
    bps["albion_lunar_mass_driver"] = _summarize_modular_bp(
        key="albion_lunar_mass_driver",
        name="albion_lunar_mass_driver",
        role="rare_metals",
        frame="frame_static",
        modules=["mass_driver", "extractor", "solar_array", "solar_array", "battery_bank", "radiator"],
        target_nodes=["shackleton_rim", "malapert_ridge", "moon"],
        mods_cat=mods_cat,
        mfg_mult=mfg_mult,
        notes="Zero-propellant lunar ballistic exporter (up to 25 t/shot, 62% EM efficiency, 240 kW solar).",
    )

    return bps


# --------------------------------------------------------------------------- Zero-G Crafting Chain Economics
def zero_g_chain_economics(
    catalog: dict[str, Any],
    recipe_id: str = "zero_g_biopharma",
    batch_tonnes: float = 10.0,
    launch_cost_usd: float = 180_000.0,
    macro_mult: float = 1.0,
    *,
    spaceport_id: str | None = None,
) -> dict[str, Any]:
    """Compute exact catalog input BOM cost, export revenue, multiplier, and net NEV profit."""
    if batch_tonnes <= 0 or not math.isfinite(batch_tonnes):
        raise ValueError(f"batch_tonnes must be positive and finite, got {batch_tonnes}")
    if launch_cost_usd < 0 or not math.isfinite(launch_cost_usd):
        raise ValueError(f"launch_cost_usd must be non-negative and finite, got {launch_cost_usd}")
    if macro_mult < 0 or not math.isfinite(macro_mult):
        raise ValueError(f"macro_mult must be non-negative and finite, got {macro_mult}")

    canon_id = ZERO_G_RECIPE_ALIASES.get(str(recipe_id).strip().lower())
    if canon_id is None:
        raise ValueError(f"unsupported zero-G recipe {recipe_id!r}; expected one of {sorted(ZERO_G_RECIPE_ALIASES)}")

    recipe = None
    for r in catalog.get("recipes") or []:
        if isinstance(r, dict) and r.get("id") == canon_id:
            recipe = r
            break
    if recipe is None:
        recipe = DEFAULT_ZERO_G_RECIPES[canon_id]

    outputs = recipe.get("outputs") or {}
    output_commodity, output_per_cycle = next(iter(outputs.items()))
    output_per_cycle = float(output_per_cycle)
    cycles_needed = float(batch_tonnes) / output_per_cycle

    earth_spot = catalog.get("spot_prices_earth") or (catalog.get("spot_prices_by_hub") or {}).get("earth") or {}
    input_bom: dict[str, dict[str, float]] = {}
    bom_mid_cost = 0.0
    bom_ask_cost = 0.0
    total_input_tonnes = 0.0

    for com, per_cycle_qty in sorted((recipe.get("inputs") or {}).items()):
        qty_t = float(per_cycle_qty) * cycles_needed
        total_input_tonnes += qty_t
        mid_unit = float(earth_spot.get(com, 0.0))
        mid_usd = mid_unit * qty_t
        ask_usd = (
            estimate_spot_buy_cost(catalog, spaceport_id or "earth", com, qty_t)
            if mid_unit > 0
            else 0.0
        )
        bom_mid_cost += mid_usd
        bom_ask_cost += ask_usd
        input_bom[str(com)] = {
            "tonnes": round(qty_t, 4),
            "mid_unit_price_usd": round(mid_unit, 2),
            "mid_cost_usd": round(mid_usd, 2),
            "ask_amm_cost_usd": round(ask_usd, 2),
        }

    base_out_price = float(earth_spot.get(output_commodity, ZERO_G_BASE_PRICES[output_commodity]))
    effective_out_price = base_out_price * float(macro_mult)
    gross_export_usd = effective_out_price * float(batch_tonnes)

    # Pure crafting-chain value multiplier (catalog spot export / catalog spot BOM)
    bom_per_t_mid = bom_mid_cost / float(batch_tonnes)
    value_multiplier = (effective_out_price / bom_per_t_mid) if bom_per_t_mid > 0 else math.inf

    total_cost_usd = bom_ask_cost + float(launch_cost_usd)
    net_nev_profit_usd = gross_export_usd - total_cost_usd
    net_roi = (net_nev_profit_usd / total_cost_usd) if total_cost_usd > 0 else math.inf

    return_check = zero_g_return_roi(
        output_commodity,
        tonnes_per_batch=float(batch_tonnes),
        launch_and_reentry_cost_usd=float(launch_cost_usd) + bom_ask_cost,
        macro_mult=float(macro_mult),
    )

    return {
        "recipe_id": canon_id,
        "output_commodity": str(output_commodity),
        "required_module": recipe.get("required_module", "shipyard_core"),
        "batch_tonnes": round(float(batch_tonnes), 4),
        "cycles_required": round(cycles_needed, 4),
        "total_input_tonnes": round(total_input_tonnes, 4),
        "input_bom": input_bom,
        "bom_mid_cost_usd": round(bom_mid_cost, 2),
        "bom_ask_amm_cost_usd": round(bom_ask_cost, 2),
        "bom_cost_per_output_t_usd": round(bom_per_t_mid, 2),
        "export_unit_price_usd": round(effective_out_price, 2),
        "gross_export_value_usd": round(gross_export_usd, 2),
        "value_multiplier": round(value_multiplier, 3) if math.isfinite(value_multiplier) else None,
        "launch_cost_usd": round(float(launch_cost_usd), 2),
        "total_landed_cost_usd": round(total_cost_usd, 2),
        "net_nev_profit_usd": round(net_nev_profit_usd, 2),
        "net_roi": round(net_roi, 4) if math.isfinite(net_roi) else None,
        "profitable": net_nev_profit_usd > 0,
        "breakeven_tonnes": return_check["breakeven_tonnes"],
    }


# --------------------------------------------------------------------------- Tollbooth & Survey Intel Planner
def plan_tollbooth_and_intel(
    world: WorldView,
    catalog: dict[str, Any],
    *,
    db: GroundDB | None = None,
) -> list[dict[str, Any]]:
    """Generate validated `set_utility_tariff`, `set_earth_pad_tariff`, and `publish_service_listing` actions."""
    actions: list[dict[str, Any]] = []
    listed_keys: set[tuple[str, str]] = set()

    # 1. Utility tariffs + matching P2P service listings on operational utility-capable assemblies
    for aid in sorted(world.assemblies):
        asm = world.assemblies[aid]
        if asm.in_transit or not asm.node_id:
            continue
        bp = world.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
        mods = set((bp or {}).get("modules") or [])

        tariff_kwargs: dict[str, Any] = {}
        has_power = "power_beamer" in mods or float((bp or {}).get("beam_capacity_kw") or 0.0) > 0.0
        has_relay = "comms_relay" in mods or float((bp or {}).get("comms_bandwidth") or 0.0) > 0.0
        has_pad = "landing_pad" in mods or float((bp or {}).get("pad_capacity") or 0.0) > 0.0
        has_shipyard = (
            "shipyard_core" in mods
            or (bp or {}).get("frame") == "frame_shipyard"
            or float((bp or {}).get("shipyard_capacity_t") or 0.0) > 0.0
        )
        has_depot = not _is_earth_node(asm.node_id) and (
            "propellant_tank" in mods or sum(asm.tanks_t.values()) >= 10.0
        )

        if has_power:
            tariff_kwargs["power_price_per_kwh"] = 0.85
        if has_relay:
            tariff_kwargs["relay_price_per_cmd"] = 120.0
        if has_pad:
            tariff_kwargs["pad_fee_per_landing"] = 4_500.0
        if has_shipyard:
            tariff_kwargs["shipyard_fee_per_t"] = 18_000.0
        if has_depot:
            tariff_kwargs["depot_price_per_t"] = {"lox": 1400.0, "lh2": 4800.0, "lch4": 2400.0}

        if tariff_kwargs and (asm.utility_tariff or {}).get("public_access") is not True:
            actions.append(utility_tariff_plan(aid, public_access=True, **tariff_kwargs))

        if has_power and ("power_supply", asm.node_id) not in listed_keys:
            cap_kw = max(140.0, float((bp or {}).get("beam_capacity_kw") or 140.0))
            lst = A.publish_service_listing(
                "power_supply",
                asm.node_id,
                0.85,
                cap_kw,
                f"Albion {cap_kw:.0f} kW wireless power beaming at {asm.node_id}",
            )
            if not A.validate_action(lst):
                actions.append(lst)
                listed_keys.add(("power_supply", asm.node_id))

        if has_depot and ("depot_fuel", asm.node_id) not in listed_keys:
            fuel_t = max(10.0, round(sum(asm.tanks_t.values()), 2))
            lst = A.publish_service_listing(
                "depot_fuel",
                asm.node_id,
                1400.0,
                fuel_t,
                f"Albion cryogenic propellant depot at {asm.node_id} ({fuel_t:.1f} t available)",
            )
            if not A.validate_action(lst):
                actions.append(lst)
                listed_keys.add(("depot_fuel", asm.node_id))

    # 2. Earth pad tariffs for passive launch/ground-dish peering fees
    for sp_id in sorted(world.earth_pads or {}):
        pad = world.earth_pads[sp_id]
        if isinstance(pad, dict) and pad.get("public_access") is not True:
            actions.append(
                earth_pad_tariff_plan(
                    sp_id,
                    public_access=True,
                    launch_fee_usd=15_000.0,
                    dish_peering_fee_usd=180.0,
                )
            )

    # 3. Monetize scanned high-grade geoscan cells / direct surveys via `survey_intel` listings
    surveyed_bodies: dict[str, float] = {}
    if db is not None:
        rows = db.conn.execute(
            "SELECT body_id, grades FROM geoscan_cells ORDER BY scanned_tick DESC LIMIT 200"
        ).fetchall()
        for r in rows:
            bid = str(r[0] or "")
            if not bid or _is_earth_node(bid):
                continue
            grades = json.loads(r[1]) if r[1] else {}
            best_g = max((float(v) for v in grades.values() if isinstance(v, (int, float))), default=0.0)
            if best_g >= 0.25:
                surveyed_bodies[bid] = max(surveyed_bodies.get(bid, 0.0), best_g)

    for nid, intel in sorted((world.intel or {}).items()):
        if _is_earth_node(nid) or not isinstance(intel, dict):
            continue
        if intel.get("direct_survey") and int(intel.get("survey_level") or 0) >= 2:
            surveyed_bodies.setdefault(str(nid), 0.50)

    valid_nodes = {str(n["id"]) for n in (catalog.get("nodes") or []) if isinstance(n, dict) and n.get("id")}
    for body_node, best_grade in sorted(surveyed_bodies.items()):
        if ("survey_intel", body_node) in listed_keys:
            continue
        if valid_nodes and body_node not in valid_nodes:
            continue
        price = round(18_000.0 + 40_000.0 * min(1.0, best_grade), 2)
        lst = A.publish_service_listing(
            "survey_intel",
            body_node,
            price,
            1.0,
            f"Albion high-grade orbital geoscan & landing site assay for {body_node} (peak grade {best_grade:.2f})",
        )
        if not A.validate_action(lst):
            actions.append(lst)
            listed_keys.add(("survey_intel", body_node))

    return actions


# --------------------------------------------------------------------------- 4-Curve Elastic Capital Allocator
def _db_orbit_achieved(db: GroundDB, w: WorldView) -> bool:
    if bool((w.score or {}).get("earth_orbit_achieved")):
        return True
    for asm in w.assemblies.values():
        if asm.node_id and not _is_earth_node(asm.node_id):
            return True
    row = db.conn.execute("SELECT 1 FROM flights WHERE phase='ascent' AND outcome='success' LIMIT 1").fetchone()
    return row is not None


def _curve_state(macro: dict[str, Any], catalog: dict[str, Any], curve_name: str) -> dict[str, float]:
    curves = macro.get("curves") or {}
    if curve_name in curves:
        c = curves[curve_name]
        p_base = float(c["base_price_usd"])
        p_clear = float(c["clearing_price_usd"])
        sat = float(c["saturation_ratio"])
        q_world = float(c["q_world"])
        q_cap = float(c["q_cap"])
    else:
        cat_s = ((catalog.get("macro_economy") or {}).get("sectors") or {}).get(curve_name) or {}
        d = MACRO_CURVES[curve_name]
        p_base = float(cat_s.get("base_price_usd", d["base_price_usd"]))
        q_cap = float(cat_s.get("demand_capacity", d["q_cap_initial"]))
        q_world = float(cat_s.get("tick_world_supply", 0.0))
        p_clear = float(cat_s.get("clearing_price_usd", macro_export_price(curve_name, q_world, q_cap, p_base=p_base)))
        sat = q_world / q_cap if q_cap > 0 else 0.0
    price_ratio = (p_clear / p_base) if p_base > 0 else 1.0
    return {
        "base_price_usd": round(p_base, 4),
        "clearing_price_usd": round(p_clear, 4),
        "q_world": round(q_world, 4),
        "q_cap": round(q_cap, 4),
        "saturation_ratio": round(sat, 4),
        "price_ratio": round(price_ratio, 4),
    }


def _saturation_penalty(sat_ratio: float) -> float:
    """NMS Cobalt-crash guard: smoothly penalize saturated macro curves so capital diversifies."""
    if sat_ratio <= SATURATION_WARN_RATIO:
        return 1.0
    excess = sat_ratio - SATURATION_WARN_RATIO
    return 1.0 / (1.0 + 1.8 * excess + 0.9 * (excess ** 2))


def recommend_next_plays(
    db: GroundDB,
    catalog: dict[str, Any],
    *,
    available_cash: float | None = None,
    credit_headroom: float | None = None,
    earth_orbit_achieved: bool | None = None,
    recovered_boosters: int | None = None,
) -> dict[str, Any]:
    """Rank all 4 elastic macro curves + tollbooths + RFPs with saturation diversification & NEV math.

    Strictly read-only ($0 DSN, zero DB mutations). Auto-reads local SQLite world state for any
    omitted keyword arguments.
    """
    w = build_world(db)
    home_sp = w.home_spaceport_id or "earth_jiuquan"
    mfg_mult = _spaceport_mfg_mult(catalog, home_sp)

    orbit = _db_orbit_achieved(db, w) if earth_orbit_achieved is None else bool(earth_orbit_achieved)
    boosters = len(w.recovered_boosters or []) if recovered_boosters is None else max(0, int(recovered_boosters))
    cash = float(w.cash if w.cash is not None else 0.0) if available_cash is None else float(available_cash)
    debt = float(w.credit_debt or 0.0)
    ceiling = CREDIT_CEILING_ORBIT_USD if orbit else CREDIT_CEILING_BASE_USD
    headroom = max(0.0, ceiling - debt) if credit_headroom is None else max(0.0, float(credit_headroom))

    # Stage 1 booster reuse discount lowers Earth-to-LEO launch marginal cost significantly
    base_launch_ops_usd = 180_000.0 * mfg_mult
    booster_savings_usd = round(base_launch_ops_usd * 0.70 * BOOSTER_STAGE1_DISCOUNT, 2) if boosters > 0 else 0.0
    effective_launch_usd = round(max(45_000.0, base_launch_ops_usd - booster_savings_usd), 2)

    bps = playbook_blueprints(catalog, spaceport_id=home_sp)
    macro = analyze_macro_curves(db)

    curve_health: dict[str, dict[str, Any]] = {}
    diversification_alerts: list[str] = []
    for cname in ("orbital_compute", "beamed_energy", "zero_g_manufacturing", "rare_metals"):
        cs = _curve_state(macro, catalog, cname)
        pen = _saturation_penalty(cs["saturation_ratio"])
        status = (
            "saturated_rotate"
            if cs["saturation_ratio"] >= SATURATION_ROTATE_RATIO
            else ("crowding" if cs["saturation_ratio"] >= SATURATION_WARN_RATIO else "open")
        )
        cs["diversification_factor"] = round(pen, 4)
        cs["status"] = status
        curve_health[cname] = cs
        if status == "saturated_rotate":
            diversification_alerts.append(
                f"{cname} is saturated ({cs['saturation_ratio']:.0%} of Q_cap, price {cs['price_ratio']:.0%} of base) — rotate capital to less-saturated curves."
            )

    horizon_ticks = 250
    plays: list[dict[str, Any]] = []

    def _add_credit_leverage(cost_usd: float, horizon_net_profit_usd: float) -> dict[str, Any]:
        cd = credit_decision(
            cash_usd=cash,
            credit_debt_usd=max(0.0, ceiling - headroom),
            earth_orbit_achieved=orbit,
            project_cost_usd=cost_usd,
            expected_net_profit_usd=horizon_net_profit_usd,
            project_ticks=horizon_ticks,
            cash_buffer_usd=500_000.0,
        )
        return {
            "recommendation": cd["recommendation"],
            "draw_amount_usd": cd["draw_amount_usd"],
            "total_financing_cost_usd": cd["total_financing_cost_usd"],
            "net_nev_positive": cd["net_nev_positive"],
        }

    # --- Curve 1: Orbital AI Compute (`albion_compute_sat`) ---
    c_comp = curve_health["orbital_compute"]
    comp_bp = bps["albion_compute_sat"]
    comp_build = float(comp_bp["spaceport_build_cost_usd"])
    comp_roi = orbital_compute_roi(
        "leo_return",
        cluster_count=1,
        pass_bandwidth_kbps=150_000.0,
        bus_temp_k=295.0,
        macro_price_per_pflop_tick=c_comp["clearing_price_usd"],
        build_cost_usd=comp_build,
    )
    comp_rev_tick = float(comp_roi["revenue_per_tick_usd"])
    comp_capex = round(comp_build + effective_launch_usd * 0.40, 2)
    comp_infra_bonus = round(comp_build * (INFRA_NEV_APPRAISAL_MULT - 1.0), 2)
    comp_nev_250 = round(comp_rev_tick * horizon_ticks + comp_infra_bonus - comp_capex, 2)
    comp_payback = round(comp_capex / comp_rev_tick, 2) if comp_rev_tick > 0 else None
    comp_score = round((comp_nev_250 / max(1.0, comp_capex)) * c_comp["diversification_factor"] * 100.0, 2)
    plays.append({
        "play_id": "orbital_compute_farm",
        "curve": "orbital_compute",
        "title": "Orbital AI Compute Farm (LEO)",
        "blueprint": "albion_compute_sat",
        "target_node": "leo_return",
        "capex_usd": comp_capex,
        "build_cost_usd": comp_build,
        "revenue_per_tick_usd": comp_rev_tick,
        "payback_ticks": comp_payback,
        "infra_nev_bonus_usd": comp_infra_bonus,
        "horizon_net_nev_usd": comp_nev_250,
        "saturation_ratio": c_comp["saturation_ratio"],
        "diversification_factor": c_comp["diversification_factor"],
        "score": comp_score,
        "affordable_with_cash": cash >= comp_capex,
        "affordable_with_credit": (cash + headroom) >= comp_capex,
        "credit_leverage": _add_credit_leverage(comp_capex, comp_nev_250),
    })

    # --- Curve 2: Space-Based Solar Power (`albion_power_sat`) ---
    c_pow = curve_health["beamed_energy"]
    pow_bp = bps["albion_power_sat"]
    pow_build = float(pow_bp["spaceport_build_cost_usd"])
    pow_roi = beamed_power_roi(
        "geo_ring",
        tx_count=1,
        macro_price_per_mwh=c_pow["clearing_price_usd"],
        build_cost_usd=pow_build,
    )
    pow_rev_tick = float(pow_roi["revenue_per_tick_usd"])
    pow_capex = round(pow_build + effective_launch_usd * 0.55, 2)
    pow_infra_bonus = round(pow_build * (INFRA_NEV_APPRAISAL_MULT - 1.0), 2)
    pow_nev_250 = round(pow_rev_tick * horizon_ticks + pow_infra_bonus - pow_capex, 2)
    pow_payback = round(pow_capex / pow_rev_tick, 2) if pow_rev_tick > 0 else None
    pow_score = round((pow_nev_250 / max(1.0, pow_capex)) * c_pow["diversification_factor"] * 100.0, 2)
    plays.append({
        "play_id": "beamed_solar_power",
        "curve": "beamed_energy",
        "title": "Beamed Solar Power Satellite (GEO/SSO)",
        "blueprint": "albion_power_sat",
        "target_node": "geo_ring",
        "capex_usd": pow_capex,
        "build_cost_usd": pow_build,
        "revenue_per_tick_usd": pow_rev_tick,
        "payback_ticks": pow_payback,
        "infra_nev_bonus_usd": pow_infra_bonus,
        "horizon_net_nev_usd": pow_nev_250,
        "saturation_ratio": c_pow["saturation_ratio"],
        "diversification_factor": c_pow["diversification_factor"],
        "score": pow_score,
        "affordable_with_cash": cash >= pow_capex,
        "affordable_with_credit": (cash + headroom) >= pow_capex,
        "credit_leverage": _add_credit_leverage(pow_capex, pow_nev_250),
    })

    # --- Curve 3: Zero-G Biopharma / ZBLAN Crafting Chain (`albion_biopharma_lab` + `albion_return_capsule`) ---
    c_zg = curve_health["zero_g_manufacturing"]
    zg_lab_bp = bps["albion_biopharma_lab"]
    zg_cap_bp = bps["albion_return_capsule"]
    zg_econ = zero_g_chain_economics(
        catalog,
        recipe_id="zero_g_biopharma",
        batch_tonnes=5.0,
        launch_cost_usd=effective_launch_usd,
        macro_mult=c_zg["price_ratio"],
        spaceport_id=home_sp,
    )
    zg_build = round(float(zg_lab_bp["spaceport_build_cost_usd"]) + float(zg_cap_bp["spaceport_build_cost_usd"]), 2)
    zg_capex = round(zg_build + float(zg_econ["total_landed_cost_usd"]), 2)
    zg_infra_bonus = round(zg_build * (INFRA_NEV_APPRAISAL_MULT - 1.0), 2)
    # 5 t batch every ~60 ticks -> ~4 batches over 250 ticks
    zg_batches_250 = 4.0
    zg_rev_tick = round(float(zg_econ["net_nev_profit_usd"]) / 60.0, 2)
    zg_nev_250 = round(float(zg_econ["net_nev_profit_usd"]) * zg_batches_250 + zg_infra_bonus - zg_build, 2)
    zg_payback = round(zg_capex / zg_rev_tick, 2) if zg_rev_tick > 0 else None
    zg_score = round((zg_nev_250 / max(1.0, zg_capex)) * c_zg["diversification_factor"] * 100.0, 2)
    plays.append({
        "play_id": "zero_g_biopharma_chain",
        "curve": "zero_g_manufacturing",
        "title": "Zero-G Biopharma 7.22x Crafting + Capsule Return",
        "blueprint": "albion_biopharma_lab",
        "companion_blueprint": "albion_return_capsule",
        "target_node": "leo_return",
        "capex_usd": zg_capex,
        "build_cost_usd": zg_build,
        "revenue_per_tick_usd": zg_rev_tick,
        "payback_ticks": zg_payback,
        "infra_nev_bonus_usd": zg_infra_bonus,
        "horizon_net_nev_usd": zg_nev_250,
        "value_multiplier": zg_econ["value_multiplier"],
        "saturation_ratio": c_zg["saturation_ratio"],
        "diversification_factor": c_zg["diversification_factor"],
        "score": zg_score,
        "affordable_with_cash": cash >= zg_capex,
        "affordable_with_credit": (cash + headroom) >= zg_capex,
        "credit_leverage": _add_credit_leverage(zg_capex, zg_nev_250),
    })

    # --- Curve 4: Rare Metals / Zero-Fuel Lunar Mass Driver (`albion_lunar_mass_driver`) ---
    c_rm = curve_health["rare_metals"]
    md_bp = bps["albion_lunar_mass_driver"]
    md_build = float(md_bp["spaceport_build_cost_usd"])
    md_capex = round(md_build + effective_launch_usd * 1.35, 2)
    md_infra_bonus = round(md_build * (INFRA_NEV_APPRAISAL_MULT - 1.0), 2)
    # Conservative 15 t/shot of refined_rare / rare metals exported every 40 ticks -> 0.375 t/tick
    rm_unit_price = 58_500.0 * c_rm["price_ratio"]
    md_rev_tick = round(0.15 * rm_unit_price, 2)
    md_nev_250 = round(md_rev_tick * horizon_ticks + md_infra_bonus - md_capex, 2)
    md_payback = round(md_capex / md_rev_tick, 2) if md_rev_tick > 0 else None
    md_score = round((md_nev_250 / max(1.0, md_capex)) * c_rm["diversification_factor"] * 100.0, 2)
    plays.append({
        "play_id": "lunar_mass_driver_export",
        "curve": "rare_metals",
        "title": "Zero-Fuel Lunar Mass Driver Export (Shackleton/Malapert)",
        "blueprint": "albion_lunar_mass_driver",
        "target_node": "shackleton_rim",
        "capex_usd": md_capex,
        "build_cost_usd": md_build,
        "revenue_per_tick_usd": md_rev_tick,
        "payback_ticks": md_payback,
        "infra_nev_bonus_usd": md_infra_bonus,
        "horizon_net_nev_usd": md_nev_250,
        "saturation_ratio": c_rm["saturation_ratio"],
        "diversification_factor": c_rm["diversification_factor"],
        "score": md_score,
        "affordable_with_cash": cash >= md_capex,
        "affordable_with_credit": (cash + headroom) >= md_capex,
        "credit_leverage": _add_credit_leverage(md_capex, md_nev_250),
    })

    # --- Play 5: Passive Tollbooth & Survey Intel (`albion_relay_tollbooth`) ---
    tb_actions = plan_tollbooth_and_intel(w, catalog, db=db)
    tb_bp = bps["albion_relay_tollbooth"]
    tb_build = float(tb_bp["spaceport_build_cost_usd"])
    tb_capex = 0.0 if tb_actions else round(tb_build + effective_launch_usd * 0.5, 2)
    tb_rev_tick = 850.0 if tb_actions else 1_150.0
    tb_infra_bonus = 0.0 if tb_actions else round(tb_build * (INFRA_NEV_APPRAISAL_MULT - 1.0), 2)
    tb_nev_250 = round(tb_rev_tick * horizon_ticks + tb_infra_bonus - tb_capex, 2)
    tb_score = round((tb_nev_250 / max(25_000.0, tb_capex)) * 100.0, 2)
    plays.append({
        "play_id": "tollbooth_and_survey_intel",
        "curve": "p2p_utility",
        "title": "Passive Relay/Depot Tollbooth & Survey Intel Listings",
        "blueprint": "albion_relay_tollbooth",
        "target_node": "farside_relay",
        "capex_usd": tb_capex,
        "build_cost_usd": 0.0 if tb_actions else tb_build,
        "revenue_per_tick_usd": tb_rev_tick,
        "payback_ticks": round(tb_capex / tb_rev_tick, 2) if (tb_capex > 0 and tb_rev_tick > 0) else 0.0,
        "infra_nev_bonus_usd": tb_infra_bonus,
        "horizon_net_nev_usd": tb_nev_250,
        "pending_tollbooth_actions": len(tb_actions),
        "saturation_ratio": 0.0,
        "diversification_factor": 1.0,
        "score": tb_score,
        "affordable_with_cash": cash >= tb_capex,
        "affordable_with_credit": (cash + headroom) >= tb_capex,
        "credit_leverage": _add_credit_leverage(tb_capex, tb_nev_250),
    })

    # --- Play 6: Open Sealed-Bid RFPs ---
    now_tick = w.tick if w.tick is not None else 0
    open_rfps = list_open_rfps(db, current_tick=now_tick)
    best_rfp_ev = None
    for rfp in open_rfps:
        ceiling_p = float(rfp.get("ceiling_payout") or rfp.get("max_payout") or rfp.get("payout_ceiling") or 0.0)
        est_c = float(rfp.get("estimated_cost_usd") or (0.45 * ceiling_p))
        ev = evaluate_rfp(rfp, est_c, now_tick, max(0.0, cash - 500_000.0), target_margin=0.25)
        if ev.eligible and (best_rfp_ev is None or ev.expected_profit_usd > best_rfp_ev.expected_profit_usd):
            best_rfp_ev = ev
    if best_rfp_ev is not None:
        rfp_capex = best_rfp_ev.performance_bond_usd
        rfp_score = round((best_rfp_ev.expected_profit_usd / max(1.0, rfp_capex)) * 100.0, 2)
        plays.append({
            "play_id": f"rfp_snipe:{best_rfp_ev.rfp_id}",
            "curve": "rfp_auction",
            "title": f"Sealed-Bid RFP Snipe ({best_rfp_ev.rfp_id})",
            "blueprint": None,
            "target_node": None,
            "capex_usd": rfp_capex,
            "build_cost_usd": 0.0,
            "revenue_per_tick_usd": round(best_rfp_ev.expected_profit_usd / max(1, best_rfp_ev.ticks_remaining or 50), 2),
            "payback_ticks": best_rfp_ev.ticks_remaining,
            "infra_nev_bonus_usd": 0.0,
            "horizon_net_nev_usd": best_rfp_ev.expected_profit_usd,
            "recommended_ask_payout": best_rfp_ev.recommended_ask_payout,
            "performance_bond_usd": best_rfp_ev.performance_bond_usd,
            "saturation_ratio": 0.0,
            "diversification_factor": 1.0,
            "score": rfp_score,
            "affordable_with_cash": best_rfp_ev.bond_affordable,
            "affordable_with_credit": True,
            "credit_leverage": _add_credit_leverage(rfp_capex, best_rfp_ev.expected_profit_usd),
        })

    plays.sort(key=lambda p: (-float(p["score"]), -float(p["horizon_net_nev_usd"])))

    return {
        "tick": w.tick,
        "home_spaceport_id": home_sp,
        "manufacturing_cost_mult": round(mfg_mult, 4),
        "available_cash_usd": round(cash, 2),
        "credit_headroom_usd": round(headroom, 2),
        "earth_orbit_achieved": orbit,
        "recovered_boosters": boosters,
        "booster_reuse_savings_usd": booster_savings_usd,
        "effective_launch_cost_usd": effective_launch_usd,
        "infra_nev_appraisal_mult": INFRA_NEV_APPRAISAL_MULT,
        "macro_curve_health": curve_health,
        "diversification_alerts": diversification_alerts,
        "ranked_plays": plays,
        "top_play": plays[0] if plays else None,
        "blueprints_summary": {
            k: {
                "dry_mass_t": v["dry_mass_t"],
                "starter_lifter_compatible": v["starter_lifter_compatible"],
                "power_balanced": v["power_balanced"],
                "thermal_balanced": v["thermal_balanced"],
                "spaceport_build_cost_usd": v["spaceport_build_cost_usd"],
            }
            for k, v in bps.items()
        },
        "approval_reminder": "All live launches & cash spends require Navasini or Karan approval via `gs approve <req_id> --by navasini|karan`.",
    }
