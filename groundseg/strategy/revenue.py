"""Civilizational revenue-engine ROI models, Venture Credit optimization, utility tariffs, and NEV reporting.

Physics & economic constants follow `spacerace-docs/physics.md` §5-6, `spacerace-docs/actions.md` §4.6-4.7,
and `spacerace-docs/catalog.json`.
"""
from __future__ import annotations

import json
import math
from typing import Any

from ..actions import validate_action
from ..db import GroundDB

SIM_HOURS_PER_TICK = 8.64

# Beamed solar power (`solar_power_transmitter`: 420 kWe, 68 kW heat gen, 36 kW heat reject, $68k import)
TX_POWER_KW = 420.0
TX_NET_HEAT_KW = 32.0
TX_IMPORT_COST_USD = 68_000.0
FRAME_ORBITAL_IMPORT_COST_USD = 34_000.0
RADIATOR_REJECT_KW = 180.0
RADIATOR_IMPORT_COST_USD = 9_000.0
SOLAR_ARRAY_POWER_KW = 120.0
SOLAR_ARRAY_IMPORT_COST_USD = 22_000.0

ORBITAL_BEAM_COUPLING: dict[str, float] = {
    "geo_ring": 1.00,
    "meo_ring": 0.88,
    "sso_polar": 0.88,
    "leo_equatorial": 0.62,
    "leo_return": 0.62,
    "leo_freeflyer": 0.62,
}

SUNLIT_DUTY_CYCLE: dict[str, float] = {
    "geo_ring": 0.98,
    "meo_ring": 0.86,
    "sso_polar": 0.92,
    "leo_equatorial": 0.66,
    "leo_return": 0.66,
    "leo_freeflyer": 0.66,
    "llo_depot": 0.60,
    "lmo_orbit": 0.66,
    "lunar_gateway": 1.00,
    "eml4_shipyard": 1.00,
    "sel1": 1.00,
}

# Orbital AI compute (`compute_cluster`: 180 kWe, 4.5 PFLOPs, 176 kW heat gen, 24 kW reject, $72k import)
COMPUTE_POWER_KW = 180.0
COMPUTE_NOMINAL_PFLOPS = 4.5
COMPUTE_NET_HEAT_KW = 152.0
COMPUTE_IMPORT_COST_USD = 72_000.0
COMPUTE_KBPS_PER_PFLOP = 1200.0
COMPUTE_TEMP_MIN_K = 218.0
COMPUTE_TEMP_DERATE_START_K = 335.0
COMPUTE_TEMP_CUTOFF_K = 385.0

# Zero-G manufacturing physical Earth-return export base prices ($/tonne)
ZERO_G_BASE_PRICES: dict[str, float] = {
    "zero_g_semiconductors": 137_700.0,
    "zblan_fiber": 175_000.0,
    "zero_g_biopharma": 241_800.0,
}

# Mass driver electromagnetic efficiency
MASS_DRIVER_EFFICIENCY = 0.62

# Venture Credit Line terms
CREDIT_CEILING_BASE_USD = 1_000_000.0
CREDIT_CEILING_ORBIT_USD = 2_500_000.0
CREDIT_ORIGINATION_FEE_RATE = 0.02
CREDIT_INTEREST_PER_TICK = 0.00015


def orbital_beam_coupling(node_id: str) -> float:
    """Orbital coupling multiplier for `solar_power_transmitter` beaming to Earth."""
    if node_id in ORBITAL_BEAM_COUPLING:
        return ORBITAL_BEAM_COUPLING[node_id]
    if node_id.startswith("leo_"):
        return 0.62
    return 0.0


def sunlit_duty_cycle(node_id: str) -> float:
    """Average continuous orbital sunlit duty cycle over an 8.64 h tick."""
    if node_id in SUNLIT_DUTY_CYCLE:
        return SUNLIT_DUTY_CYCLE[node_id]
    if node_id.startswith("leo_"):
        return 0.66
    if node_id.startswith("llo_"):
        return 0.60
    if node_id.startswith("lmo_"):
        return 0.66
    return 0.85


def beamed_power_roi(
    node_id: str,
    tx_count: int = 1,
    macro_price_per_mwh: float = 480.0,
    build_cost_usd: float | None = None,
) -> dict[str, Any]:
    """Compute MWh/tick, revenue/tick, payback ticks, and a validated `register_blueprint` spec."""
    if tx_count <= 0:
        raise ValueError(f"tx_count must be positive, got {tx_count}")
    if macro_price_per_mwh < 0:
        raise ValueError(f"macro_price_per_mwh must be non-negative, got {macro_price_per_mwh}")

    coupling = orbital_beam_coupling(node_id)
    duty = sunlit_duty_cycle(node_id)
    nominal_mwh_per_tx = (TX_POWER_KW / 1000.0) * SIM_HOURS_PER_TICK
    mwh_per_tick = tx_count * nominal_mwh_per_tx * coupling * duty
    revenue_per_tick = mwh_per_tick * float(macro_price_per_mwh)

    # Thermal balance: each transmitter nets +32 kW heat; orbital frame rejects 3 kW net.
    net_heat_kw = max(0.0, tx_count * TX_NET_HEAT_KW - 3.0)
    radiator_count = max(1, math.ceil(net_heat_kw / RADIATOR_REJECT_KW)) if net_heat_kw > 0 else 0
    frame = "frame_orbital" if (tx_count + radiator_count) <= 8 else "frame_static"
    modules = ["solar_power_transmitter"] * tx_count + ["radiator"] * radiator_count
    blueprint_action: dict[str, Any] = {
        "kind": "register_blueprint",
        "name": f"sbs-{node_id}-{tx_count}tx",
        "frame": frame,
        "modules": modules,
    }
    errs = validate_action(blueprint_action)
    if errs:
        raise ValueError(f"invalid register_blueprint: {'; '.join(errs)}")

    if build_cost_usd is None:
        build_cost_usd = (
            FRAME_ORBITAL_IMPORT_COST_USD
            + tx_count * TX_IMPORT_COST_USD
            + radiator_count * RADIATOR_IMPORT_COST_USD
        )
    if build_cost_usd < 0:
        raise ValueError(f"build_cost_usd must be non-negative, got {build_cost_usd}")

    payback_ticks = (float(build_cost_usd) / revenue_per_tick) if revenue_per_tick > 0 else math.inf
    return {
        "node_id": node_id,
        "tx_count": int(tx_count),
        "orbital_coupling": coupling,
        "sunlit_duty_cycle": duty,
        "mwh_per_tick": round(mwh_per_tick, 6),
        "macro_price_per_mwh": float(macro_price_per_mwh),
        "revenue_per_tick_usd": round(revenue_per_tick, 2),
        "build_cost_usd": round(float(build_cost_usd), 2),
        "payback_ticks": round(payback_ticks, 2) if math.isfinite(payback_ticks) else None,
        "radiator_count": radiator_count,
        "blueprint_action": blueprint_action,
    }


def compute_thermal_factor(bus_temp_k: float) -> float:
    """Compute-cluster thermal junction factor from `physics.md` §5.

    1.0 in [218, 335] K, linear derate from 1.0 -> 0.0 across (335, 385) K, 0.0 outside.
    """
    t = float(bus_temp_k)
    if t < COMPUTE_TEMP_MIN_K or t >= COMPUTE_TEMP_CUTOFF_K:
        return 0.0
    if t <= COMPUTE_TEMP_DERATE_START_K:
        return 1.0
    return (COMPUTE_TEMP_CUTOFF_K - t) / (COMPUTE_TEMP_CUTOFF_K - COMPUTE_TEMP_DERATE_START_K)


def orbital_compute_roi(
    node_id: str,
    cluster_count: int = 1,
    pass_bandwidth_kbps: float = 150_000.0,
    bus_temp_k: float = 295.0,
    macro_price_per_pflop_tick: float = 620.0,
    build_cost_usd: float | None = None,
) -> dict[str, Any]:
    """Model orbital AI compute clusters: 180 kWe, 4.5 PFLOPs nominal × thermal × downlink cap."""
    if cluster_count <= 0:
        raise ValueError(f"cluster_count must be positive, got {cluster_count}")
    if pass_bandwidth_kbps < 0:
        raise ValueError(f"pass_bandwidth_kbps must be non-negative, got {pass_bandwidth_kbps}")
    if macro_price_per_pflop_tick < 0:
        raise ValueError(f"macro_price_per_pflop_tick must be non-negative, got {macro_price_per_pflop_tick}")

    thermal_factor = compute_thermal_factor(bus_temp_k)
    power_draw_kw = cluster_count * COMPUTE_POWER_KW
    raw_pflops = cluster_count * COMPUTE_NOMINAL_PFLOPS * thermal_factor
    bw_cap_pflops = float(pass_bandwidth_kbps) / COMPUTE_KBPS_PER_PFLOP
    effective_pflops = min(raw_pflops, bw_cap_pflops)
    revenue_per_tick = effective_pflops * float(macro_price_per_pflop_tick)

    if thermal_factor == 0.0:
        bottleneck = "thermal_shutdown"
    elif thermal_factor < 1.0:
        bottleneck = "thermal_derate"
    elif bw_cap_pflops < raw_pflops:
        bottleneck = "downlink_bandwidth"
    else:
        bottleneck = "nominal"

    rad_count = max(1, math.ceil((cluster_count * COMPUTE_NET_HEAT_KW) / RADIATOR_REJECT_KW))
    solar_count = max(1, math.ceil((power_draw_kw + 4.0) / SOLAR_ARRAY_POWER_KW))
    total_mods = cluster_count + rad_count + solar_count
    frame = "frame_orbital" if total_mods <= 8 else "frame_static"
    modules = ["compute_cluster"] * cluster_count + ["radiator"] * rad_count + ["solar_array"] * solar_count
    blueprint_action: dict[str, Any] = {
        "kind": "register_blueprint",
        "name": f"compute-{node_id}-{cluster_count}c",
        "frame": frame,
        "modules": modules,
    }
    errs = validate_action(blueprint_action)
    if errs:
        raise ValueError(f"invalid register_blueprint: {'; '.join(errs)}")

    if build_cost_usd is None:
        build_cost_usd = (
            FRAME_ORBITAL_IMPORT_COST_USD
            + cluster_count * COMPUTE_IMPORT_COST_USD
            + rad_count * RADIATOR_IMPORT_COST_USD
            + solar_count * SOLAR_ARRAY_IMPORT_COST_USD
        )
    if build_cost_usd < 0:
        raise ValueError(f"build_cost_usd must be non-negative, got {build_cost_usd}")

    payback_ticks = (float(build_cost_usd) / revenue_per_tick) if revenue_per_tick > 0 else math.inf
    return {
        "node_id": node_id,
        "cluster_count": int(cluster_count),
        "power_draw_kw": round(power_draw_kw, 2),
        "bus_temp_k": float(bus_temp_k),
        "thermal_factor": round(thermal_factor, 4),
        "raw_pflops": round(raw_pflops, 4),
        "bandwidth_cap_pflops": round(bw_cap_pflops, 4),
        "effective_pflops": round(effective_pflops, 4),
        "bottleneck": bottleneck,
        "macro_price_per_pflop_tick": float(macro_price_per_pflop_tick),
        "revenue_per_tick_usd": round(revenue_per_tick, 2),
        "build_cost_usd": round(float(build_cost_usd), 2),
        "payback_ticks": round(payback_ticks, 2) if math.isfinite(payback_ticks) else None,
        "blueprint_action": blueprint_action,
    }


def zero_g_return_roi(
    commodity: str,
    tonnes_per_batch: float,
    launch_and_reentry_cost_usd: float,
    macro_mult: float = 1.0,
) -> dict[str, Any]:
    """Compute economics of physical Earth-return zero-G manufacturing batches."""
    if commodity not in ZERO_G_BASE_PRICES:
        raise ValueError(f"unsupported zero-g export {commodity!r}; expected one of {sorted(ZERO_G_BASE_PRICES)}")
    if tonnes_per_batch <= 0 or not math.isfinite(tonnes_per_batch):
        raise ValueError(f"tonnes_per_batch must be positive and finite, got {tonnes_per_batch}")
    if launch_and_reentry_cost_usd < 0 or not math.isfinite(launch_and_reentry_cost_usd):
        raise ValueError(f"launch_and_reentry_cost_usd must be non-negative, got {launch_and_reentry_cost_usd}")
    if macro_mult < 0 or not math.isfinite(macro_mult):
        raise ValueError(f"macro_mult must be non-negative, got {macro_mult}")

    base_price = ZERO_G_BASE_PRICES[commodity]
    unit_price = base_price * float(macro_mult)
    gross_revenue = unit_price * float(tonnes_per_batch)
    net_profit = gross_revenue - float(launch_and_reentry_cost_usd)
    roi = (net_profit / float(launch_and_reentry_cost_usd)) if launch_and_reentry_cost_usd > 0 else math.inf
    breakeven_tonnes = (float(launch_and_reentry_cost_usd) / unit_price) if unit_price > 0 else math.inf
    return {
        "commodity": commodity,
        "tonnes_per_batch": float(tonnes_per_batch),
        "base_price_per_t": base_price,
        "macro_mult": float(macro_mult),
        "unit_price_per_t": round(unit_price, 2),
        "gross_revenue_usd": round(gross_revenue, 2),
        "launch_and_reentry_cost_usd": round(float(launch_and_reentry_cost_usd), 2),
        "net_profit_usd": round(net_profit, 2),
        "roi": round(roi, 4) if math.isfinite(roi) else None,
        "profitable": net_profit > 0,
        "breakeven_tonnes": round(breakeven_tonnes, 4) if math.isfinite(breakeven_tonnes) else None,
    }


def mass_driver_energy_kwh(mass_tonnes: float, v_launch_ms: float) -> float:
    """Electrical energy (kWh) required to fling `mass_tonnes` at `v_launch_ms` via mass driver.

        E_kWh = (0.5 * m_tonnes * 1000 * v^2) / (3.6e6 * 0.62)
    """
    if mass_tonnes < 0 or not math.isfinite(mass_tonnes):
        raise ValueError(f"mass_tonnes must be non-negative and finite, got {mass_tonnes}")
    if v_launch_ms < 0 or not math.isfinite(v_launch_ms):
        raise ValueError(f"v_launch_ms must be non-negative and finite, got {v_launch_ms}")
    return (0.5 * float(mass_tonnes) * 1000.0 * (float(v_launch_ms) ** 2)) / (3.6e6 * MASS_DRIVER_EFFICIENCY)


def credit_decision(
    cash_usd: float,
    credit_debt_usd: float,
    earth_orbit_achieved: bool,
    project_cost_usd: float,
    expected_net_profit_usd: float,
    project_ticks: int,
    cash_buffer_usd: float = 0.0,
) -> dict[str, Any]:
    """Recommend `draw_credit`, `repay_credit`, `self_fund`, or `decline` based on net-NEV impact.

    Credit ceiling is $1.0M pre-orbit and $2.5M post-orbit, with 2% origination fee
    plus 0.00015/tick interest on principal.
    """
    if credit_debt_usd < 0 or project_cost_usd < 0 or project_ticks < 0 or cash_buffer_usd < 0:
        raise ValueError("credit_debt_usd, project_cost_usd, project_ticks, and cash_buffer_usd must be >= 0")

    ceiling = CREDIT_CEILING_ORBIT_USD if earth_orbit_achieved else CREDIT_CEILING_BASE_USD
    available_credit = max(0.0, ceiling - float(credit_debt_usd))
    spendable_cash = max(0.0, float(cash_usd) - float(cash_buffer_usd))
    shortfall = max(0.0, float(project_cost_usd) - spendable_cash)

    if shortfall <= 1e-6:
        # Cash already covers the project (and buffer). Consider repaying existing debt if surplus cash remains.
        surplus_after_project = max(0.0, spendable_cash - float(project_cost_usd))
        if credit_debt_usd > 1e-6 and surplus_after_project > 1e-6:
            repay_amount = round(min(float(credit_debt_usd), surplus_after_project), 2)
            interest_saved = round(repay_amount * CREDIT_INTEREST_PER_TICK * max(1, int(project_ticks)), 2)
            action: dict[str, Any] = {"kind": "repay_credit", "amount": repay_amount}
            errs = validate_action(action)
            if errs:
                raise ValueError(f"invalid repay_credit: {'; '.join(errs)}")
            return {
                "recommendation": "repay_credit",
                "credit_ceiling_usd": ceiling,
                "available_credit_usd": round(available_credit, 2),
                "shortfall_usd": 0.0,
                "draw_amount_usd": 0.0,
                "repay_amount_usd": repay_amount,
                "origination_fee_usd": 0.0,
                "interest_cost_usd": 0.0,
                "interest_saved_usd": interest_saved,
                "total_financing_cost_usd": 0.0,
                "net_nev_delta_usd": round(float(expected_net_profit_usd) + interest_saved, 2),
                "net_nev_positive": True,
                "action": action,
                "reason": f"Surplus cash after project covers ${repay_amount:,.2f} debt repayment (saves ${interest_saved:,.2f} interest).",
            }
        return {
            "recommendation": "self_fund",
            "credit_ceiling_usd": ceiling,
            "available_credit_usd": round(available_credit, 2),
            "shortfall_usd": 0.0,
            "draw_amount_usd": 0.0,
            "repay_amount_usd": 0.0,
            "origination_fee_usd": 0.0,
            "interest_cost_usd": 0.0,
            "interest_saved_usd": 0.0,
            "total_financing_cost_usd": 0.0,
            "net_nev_delta_usd": round(float(expected_net_profit_usd), 2),
            "net_nev_positive": float(expected_net_profit_usd) > 0,
            "action": None,
            "reason": "Liquid cash covers project cost without drawing Venture Credit.",
        }

    draw_amount = round(shortfall, 2)
    origination_fee = round(draw_amount * CREDIT_ORIGINATION_FEE_RATE, 2)
    interest_cost = round(draw_amount * CREDIT_INTEREST_PER_TICK * int(project_ticks), 2)
    total_financing = round(origination_fee + interest_cost, 2)
    net_nev_delta = round(float(expected_net_profit_usd) - total_financing, 2)

    if draw_amount > available_credit + 1e-6:
        return {
            "recommendation": "decline",
            "credit_ceiling_usd": ceiling,
            "available_credit_usd": round(available_credit, 2),
            "shortfall_usd": draw_amount,
            "draw_amount_usd": draw_amount,
            "repay_amount_usd": 0.0,
            "origination_fee_usd": origination_fee,
            "interest_cost_usd": interest_cost,
            "interest_saved_usd": 0.0,
            "total_financing_cost_usd": total_financing,
            "net_nev_delta_usd": net_nev_delta,
            "net_nev_positive": False,
            "action": None,
            "reason": f"Shortfall ${draw_amount:,.2f} exceeds available credit ${available_credit:,.2f}.",
        }

    if net_nev_delta <= 0:
        return {
            "recommendation": "decline",
            "credit_ceiling_usd": ceiling,
            "available_credit_usd": round(available_credit, 2),
            "shortfall_usd": draw_amount,
            "draw_amount_usd": draw_amount,
            "repay_amount_usd": 0.0,
            "origination_fee_usd": origination_fee,
            "interest_cost_usd": interest_cost,
            "interest_saved_usd": 0.0,
            "total_financing_cost_usd": total_financing,
            "net_nev_delta_usd": net_nev_delta,
            "net_nev_positive": False,
            "action": None,
            "reason": f"Financing cost ${total_financing:,.2f} exceeds expected profit ${expected_net_profit_usd:,.2f}.",
        }

    action = {"kind": "draw_credit", "amount": draw_amount}
    errs = validate_action(action)
    if errs:
        raise ValueError(f"invalid draw_credit: {'; '.join(errs)}")
    return {
        "recommendation": "draw_credit",
        "credit_ceiling_usd": ceiling,
        "available_credit_usd": round(available_credit, 2),
        "shortfall_usd": draw_amount,
        "draw_amount_usd": draw_amount,
        "repay_amount_usd": 0.0,
        "origination_fee_usd": origination_fee,
        "interest_cost_usd": interest_cost,
        "interest_saved_usd": 0.0,
        "total_financing_cost_usd": total_financing,
        "net_nev_delta_usd": net_nev_delta,
        "net_nev_positive": True,
        "action": action,
        "reason": f"Net-NEV positive (+${net_nev_delta:,.2f} after ${total_financing:,.2f} financing cost).",
    }


def utility_tariff_plan(
    assembly_id: str | None = None,
    *,
    public_access: bool = True,
    depot_price_per_t: dict[str, float] | None = None,
    power_price_per_kwh: float | None = None,
    relay_price_per_cmd: float | None = None,
    pad_fee_per_landing: float | None = None,
    shipyard_fee_per_t: float | None = None,
    spaceport_id: str | None = None,
    launch_fee_usd: float | None = None,
    dish_peering_fee_usd: float | None = None,
) -> dict[str, Any]:
    """Build a validated `set_utility_tariff` (or `set_earth_pad_tariff` if `spaceport_id` is given) action."""
    if spaceport_id is not None and assembly_id is None:
        return earth_pad_tariff_plan(
            spaceport_id,
            public_access=public_access,
            launch_fee_usd=launch_fee_usd,
            dish_peering_fee_usd=dish_peering_fee_usd,
        )
    if not assembly_id:
        raise ValueError("assembly_id is required for set_utility_tariff (or pass spaceport_id for earth pad tariff)")

    tariff: dict[str, Any] = {"public_access": bool(public_access)}
    if depot_price_per_t is not None:
        for k, v in depot_price_per_t.items():
            if float(v) < 0:
                raise ValueError(f"depot_price_per_t[{k!r}] must be non-negative")
        tariff["depot_price_per_t"] = {str(k): round(float(v), 4) for k, v in depot_price_per_t.items()}
    else:
        tariff["depot_price_per_t"] = {}
    for field_name, val in (
        ("power_price_per_kwh", power_price_per_kwh),
        ("relay_price_per_cmd", relay_price_per_cmd),
        ("pad_fee_per_landing", pad_fee_per_landing),
        ("shipyard_fee_per_t", shipyard_fee_per_t),
    ):
        if val is not None:
            if float(val) < 0:
                raise ValueError(f"{field_name} must be non-negative, got {val}")
            tariff[field_name] = round(float(val), 4)

    action: dict[str, Any] = {
        "kind": "set_utility_tariff",
        "assembly_id": str(assembly_id),
        "tariff": tariff,
    }
    errs = validate_action(action)
    if errs:
        raise ValueError(f"invalid set_utility_tariff: {'; '.join(errs)}")
    return action


def earth_pad_tariff_plan(
    spaceport_id: str,
    *,
    public_access: bool = True,
    launch_fee_usd: float | None = None,
    dish_peering_fee_usd: float | None = None,
) -> dict[str, Any]:
    """Build a validated `set_earth_pad_tariff` action."""
    if not spaceport_id:
        raise ValueError("spaceport_id must be non-empty")
    action: dict[str, Any] = {
        "kind": "set_earth_pad_tariff",
        "spaceport_id": str(spaceport_id),
        "public_access": bool(public_access),
    }
    if launch_fee_usd is not None:
        if float(launch_fee_usd) < 0:
            raise ValueError(f"launch_fee_usd must be non-negative, got {launch_fee_usd}")
        action["launch_fee_usd"] = round(float(launch_fee_usd), 2)
    if dish_peering_fee_usd is not None:
        if float(dish_peering_fee_usd) < 0:
            raise ValueError(f"dish_peering_fee_usd must be non-negative, got {dish_peering_fee_usd}")
        action["dish_peering_fee_usd"] = round(float(dish_peering_fee_usd), 2)

    errs = validate_action(action)
    if errs:
        raise ValueError(f"invalid set_earth_pad_tariff: {'; '.join(errs)}")
    return action


def peering_policy_plan(
    max_auto_relay_fee: float,
    max_auto_pad_fee: float,
) -> dict[str, Any]:
    """Build a validated `set_peering_policy` action."""
    if max_auto_relay_fee < 0 or not math.isfinite(max_auto_relay_fee):
        raise ValueError(f"max_auto_relay_fee must be non-negative, got {max_auto_relay_fee}")
    if max_auto_pad_fee < 0 or not math.isfinite(max_auto_pad_fee):
        raise ValueError(f"max_auto_pad_fee must be non-negative, got {max_auto_pad_fee}")
    action: dict[str, Any] = {
        "kind": "set_peering_policy",
        "max_auto_relay_fee": round(float(max_auto_relay_fee), 2),
        "max_auto_pad_fee": round(float(max_auto_pad_fee), 2),
    }
    errs = validate_action(action)
    if errs:
        raise ValueError(f"invalid set_peering_policy: {'; '.join(errs)}")
    return action


def _extract_lb_row_fields(entry: dict[str, Any]) -> tuple[str | None, int | None, float | None]:
    score = entry.get("score") if isinstance(entry.get("score"), dict) else entry
    cid = entry.get("company_id") or score.get("company_id")
    rank = entry.get("rank")
    nev = (
        score.get("net_economic_value")
        if score.get("net_economic_value") is not None
        else score.get("nev")
    )
    if nev is None:
        nev = entry.get("net_economic_value", entry.get("nev"))
    return (
        str(cid) if cid is not None else None,
        int(rank) if rank is not None else None,
        float(nev) if nev is not None else None,
    )


def nev_report(db: GroundDB) -> dict[str, Any]:
    """Summarize cash, debt, macro revenue streams, and leaderboard rank/NEV trend from SQLite."""
    company_id = db.get_meta("company_id")
    snap = db.latest_state_snapshot() or {}
    if not company_id:
        company_id = snap.get("company_id")

    pulses = db.conn.execute(
        "SELECT tick, cash, credit_debt, beamed_power_revenue_usd, orbital_compute_revenue_usd "
        "FROM telemetry_pulses ORDER BY tick ASC, seq ASC"
    ).fetchall()

    latest_pulse = pulses[-1] if pulses else None
    first_pulse = pulses[0] if pulses else None

    tick = int(latest_pulse["tick"]) if latest_pulse else snap.get("tick")
    cash = (
        float(latest_pulse["cash"])
        if latest_pulse and latest_pulse["cash"] is not None
        else (float(snap["cash"]) if snap.get("cash") is not None else None)
    )
    debt = (
        float(latest_pulse["credit_debt"])
        if latest_pulse and latest_pulse["credit_debt"] is not None
        else (float(snap["credit_debt"]) if snap.get("credit_debt") is not None else 0.0)
    )
    beamed_rev = (
        float(latest_pulse["beamed_power_revenue_usd"])
        if latest_pulse and latest_pulse["beamed_power_revenue_usd"] is not None
        else float(snap.get("beamed_power_revenue_usd") or 0.0)
    )
    compute_rev = (
        float(latest_pulse["orbital_compute_revenue_usd"])
        if latest_pulse and latest_pulse["orbital_compute_revenue_usd"] is not None
        else float(snap.get("orbital_compute_revenue_usd") or 0.0)
    )

    cash_per_tick: float | None = None
    beamed_per_tick: float | None = None
    compute_per_tick: float | None = None
    if len(pulses) >= 2 and first_pulse is not None and latest_pulse is not None:
        dt = int(latest_pulse["tick"]) - int(first_pulse["tick"])
        if dt > 0:
            if latest_pulse["cash"] is not None and first_pulse["cash"] is not None:
                cash_per_tick = round((float(latest_pulse["cash"]) - float(first_pulse["cash"])) / dt, 2)
            if (
                latest_pulse["beamed_power_revenue_usd"] is not None
                and first_pulse["beamed_power_revenue_usd"] is not None
            ):
                beamed_per_tick = round(
                    (float(latest_pulse["beamed_power_revenue_usd"]) - float(first_pulse["beamed_power_revenue_usd"]))
                    / dt,
                    2,
                )
            if (
                latest_pulse["orbital_compute_revenue_usd"] is not None
                and first_pulse["orbital_compute_revenue_usd"] is not None
            ):
                compute_per_tick = round(
                    (
                        float(latest_pulse["orbital_compute_revenue_usd"])
                        - float(first_pulse["orbital_compute_revenue_usd"])
                    )
                    / dt,
                    2,
                )

    lb_rows = db.conn.execute(
        "SELECT tick, data FROM market_snapshots WHERE kind='leaderboard' ORDER BY tick ASC"
    ).fetchall()

    nev_trend: list[dict[str, Any]] = []
    latest_rank: int | None = None
    latest_nev: float | None = None
    leader_nev: float | None = None
    total_companies: int | None = None

    for row in lb_rows:
        snap_tick = int(row["tick"])
        payload = json.loads(row["data"])
        entries = payload.get("leaderboard") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            continue
        lb_tick = int(payload.get("tick", snap_tick)) if isinstance(payload, dict) else snap_tick
        total_companies = len(entries)
        top_nev = None
        my_rank = None
        my_nev = None
        for idx, entry in enumerate(entries, start=1):
            if not isinstance(entry, dict):
                continue
            cid, rank, nev = _extract_lb_row_fields(entry)
            eff_rank = rank if rank is not None else idx
            if nev is not None and (top_nev is None or nev > top_nev):
                top_nev = nev
            if company_id and cid == company_id:
                my_rank = eff_rank
                my_nev = nev
        leader_nev = top_nev
        if my_nev is not None:
            latest_rank = my_rank
            latest_nev = my_nev
            nev_trend.append({"tick": lb_tick, "rank": my_rank, "nev": round(my_nev, 2)})

    # Fallback to snapshot score if no leaderboard snapshot matched yet
    if latest_nev is None and isinstance(snap.get("score"), dict):
        s_nev = snap["score"].get("net_economic_value")
        if s_nev is not None:
            latest_nev = float(s_nev)

    nev_delta: float | None = None
    nev_per_tick: float | None = None
    if len(nev_trend) >= 2:
        nev_delta = round(nev_trend[-1]["nev"] - nev_trend[0]["nev"], 2)
        dt_lb = nev_trend[-1]["tick"] - nev_trend[0]["tick"]
        if dt_lb > 0:
            nev_per_tick = round(nev_delta / dt_lb, 2)

    return {
        "tick": tick,
        "company_id": company_id,
        "cash_usd": round(cash, 2) if cash is not None else None,
        "credit_debt_usd": round(debt, 2) if debt is not None else None,
        "net_cash_usd": round(cash - debt, 2) if (cash is not None and debt is not None) else None,
        "beamed_power_revenue_usd": round(beamed_rev, 2),
        "orbital_compute_revenue_usd": round(compute_rev, 2),
        "total_macro_service_revenue_usd": round(beamed_rev + compute_rev, 2),
        "cash_delta_per_tick": cash_per_tick,
        "beamed_power_revenue_per_tick": beamed_per_tick,
        "orbital_compute_revenue_per_tick": compute_per_tick,
        "leaderboard_rank": latest_rank,
        "leaderboard_total_companies": total_companies,
        "leaderboard_nev": round(latest_nev, 2) if latest_nev is not None else None,
        "leader_nev": round(leader_nev, 2) if leader_nev is not None else None,
        "nev_gap_to_leader": (
            round(leader_nev - latest_nev, 2) if (leader_nev is not None and latest_nev is not None) else None
        ),
        "nev_delta": nev_delta,
        "nev_per_tick": nev_per_tick,
        "nev_trend": nev_trend[-32:],
        "pulse_history_count": len(pulses),
    }
