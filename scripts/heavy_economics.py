"""Catalog-backed, read-only Heavy payload quotes. No credit or booster discounts assumed."""
from __future__ import annotations

import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from groundseg import actions as A
from groundseg.daemon.control import estimate_spot_buy_cost
from groundseg.daemon.nev_blitz import requires_orbital_fabrication

SOLAR_NAME = "albion-sbs-lite-1tx"
COMPUTE_NAME = "albion_compute_3s"
SOLAR_MODULES = ("solar_power_transmitter", "radiator")
COMPUTE_MODULES = ("compute_cluster", "solar_array", "solar_array", "solar_array", "radiator", "battery_bank")
# t4132 design receipt gives the non-reuse base price rounded to a dollar.
# Allow a dollar for receipt precision, never assume a recovered core.
HEAVY_BASE_BUDGET = Decimal(313442)
FUEL_PURCHASES = {"lox": 696.54, "lch4": 143.50, "lh2": 31.96}
COMPUTE_SWITCH_PRICE = 145.0
COMPUTE_SWITCH_RATIO = 3.5
CENT = Decimal(".01")


def _positive(n):
    if isinstance(n, bool) or not isinstance(n, (float, int, Decimal)):
        raise ValueError("missing catalog quote")
    value = Decimal(str(n))
    if not value.is_finite() or value <= 0:
        raise ValueError("invalid catalog quote")
    return value


def _budget(n):
    return float(n.quantize(CENT, rounding=ROUND_CEILING))


def _sector(macro, name):
    macro = macro or {}
    sectors = (macro.get("macro_economy") or {}).get("sectors") or macro.get("sectors") or {}
    if isinstance(sectors, list):
        return next((r for r in sectors if isinstance(r, dict) and r.get("sector_id") == name), {})
    return sectors.get(name) or {}


def sector_price(macro, sector):
    try:
        return float(_positive(_sector(macro, sector).get("clearing_price_usd")))
    except (AttributeError, ValueError):
        return None


def area_risk(catalog, dest):
    row = next((n for n in catalog.get("nodes") or [] if n.get("id") == dest), {})
    risk = row.get("collision_risk_pct")
    if type(risk) not in (int, float) or not math.isfinite(risk) or not 0 <= risk <= 100:
        return None
    return float(risk)


def payload_blueprint(compute):
    return A.register_blueprint(COMPUTE_NAME if compute else SOLAR_NAME, "frame_orbital",
                                list(COMPUTE_MODULES if compute else SOLAR_MODULES))


def payload_quote(catalog, route, *, compute=False):
    """Price a complete wave at current hub mids including continuous AMM slippage.

    The quote is a point-in-time estimate, not a binding fill. The existing higher
    planning reserve is kept when prices decline. Each commodity is integrated
    only once, even when its order has to be split into 500 t chunks.
    """
    if compute and (route["spaceport"], route["dest"]) != ("earth_jiuquan", "leo_return"):
        raise ValueError("32.85 t compute payload is twin-tested only on leo_jiuquan")
    site = route["spaceport"]
    pad = next((p for p in catalog["earth_spaceports"] if p["id"] == site), {})
    mult = _positive(pad.get("manufacturing_cost_mult"))
    parts = {r["kind"]: r for r in catalog["modules"]}
    design = payload_blueprint(compute)
    if A.validate_action(design) or requires_orbital_fabrication(catalog, design["frame"], design["modules"]):
        raise ValueError("invalid or orbital-only hardware")
    kinds = [design["frame"], *design["modules"]]
    if any(k not in parts for k in kinds) or len(kinds)-1 > parts[design["frame"]]["slot_capacity"]:
        raise ValueError("invalid module or slot count")
    rows = [parts[k] for k in kinds]
    mass = sum(_positive(r.get("mass_t")) for r in rows)
    count = 3 if compute else route["sats_per_launch"]
    if mass != Decimal("10.95" if compute else "7.8") or count*mass > Decimal(36):
        raise ValueError("payload differs from tested Heavy mass")
    kit = mult * sum(_positive(r.get("import_cost")) for r in rows)
    heavy = mult * HEAVY_BASE_BUDGET
    fuel = {}
    for name, qty in FUEL_PURCHASES.items():
        _positive(catalog["spot_prices_by_hub"].get(site, {}).get(name))
        fuel[name] = _budget(_positive(estimate_spot_buy_cost(catalog, site, name, qty)))
    cost = _budget(kit * count + heavy + sum(Decimal(str(v)) for v in fuel.values()))
    return {
        "source_tick": catalog.get("tick"), "design": design, "count": count,
        "kit_t": float(mass), "payload_t": float(mass * count),
        "kit_usd": _budget(kit), "new_heavy_budget_usd": _budget(heavy),
        "fuel_t": dict(FUEL_PURCHASES), "fuel_usd": fuel, "build_and_fuel_usd": cost,
        "wave_budget_usd": max(route["est_wave_usd"], cost),
        "collision_risk_pct": area_risk(catalog, route["dest"]),
    }


def compute_economics(macro, quote):
    """Optimistic ceiling only. Real performance depends on temperature, pass and health."""
    energy = sector_price(macro, "beamed_energy")
    price = sector_price(macro, "orbital_compute")
    ratio = _sector(macro, "beamed_energy").get("saturation_ratio")
    saturated = type(ratio) in (int, float) and math.isfinite(ratio) and ratio >= COMPUTE_SWITCH_RATIO
    switch = (energy is not None and energy < COMPUTE_SWITCH_PRICE) or saturated
    # Server /docs/physics: one cluster delivers at most 4.5 PFLOP-ticks and
    # 1200 kbps/PFLOP must be available during a high-gain pass.
    capacity = Decimal("4.5") * quote["count"]
    ceiling = Decimal(str(price)) * capacity if price else None
    ticks = ((Decimal(str(quote["build_and_fuel_usd"])) / ceiling)
             .to_integral_value(rounding=ROUND_CEILING)) if ceiling else None
    return {"beamed_switch": bool(switch), "compute_price_usd": price,
            "max_pflop_ticks": float(capacity), "required_kbps_per_sat": 5400,
            "gross_usd_per_tick_at_full_rate": float(ceiling.quantize(CENT, rounding=ROUND_FLOOR)) if ceiling else None,
            "minimum_ticks_to_cover_build_and_fuel_at_current_price": int(ticks) if ticks is not None else None,
            "assumptions": "Continuous full-rate downlink, no eclipse, wear, loss, interest or price change."}
