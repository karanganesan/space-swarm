"""Action builders + local validation mirroring the server's `deny_unknown_fields` contract.

The field lists come from `spacerace-docs/schema.json` (GET /v1/schema), so validation stays in step
with the server. A batch that fails local validation is never sent: one bad field would make the
server reject the whole batch with 400.
"""
from __future__ import annotations

import hashlib
import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import ROOT

SCHEMA_PATH = ROOT / "spacerace-docs" / "schema.json"
MAX_BATCH = 64
MAX_SOURCE_BYTES = 24_576

# The docs mark these optional even though the schema lists them as required.
_DOC_OPTIONAL = {"send_comms": {"recipient_id"}}


@lru_cache(maxsize=1)
def _schema() -> dict:
    return json.loads(Path(SCHEMA_PATH).read_text())


@lru_cache(maxsize=1)
def action_specs() -> dict[str, tuple[frozenset, frozenset]]:
    """{kind: (required fields, allowed fields)} excluding 'kind'."""
    out = {}
    for a in _schema()["actions"]:
        req = set(a["required"]) - {"kind"} - _DOC_OPTIONAL.get(a["kind"], set())
        allowed = set(a["fields"]) | req
        out[a["kind"]] = (frozenset(req), frozenset(allowed))
    return out


@lru_cache(maxsize=1)
def enums() -> dict[str, frozenset]:
    e = _schema()["enums"]
    return {k: frozenset(v) for k, v in e.items() if isinstance(v, list)}


def _num(a: dict, k: str) -> float | None:
    v = a.get(k)
    if v is None:
        return None
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)):
        raise TypeError(k)
    return float(v)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _check_commodity_map(m: Any, label: str, commodities: frozenset, errs: list[str], *,
                         non_empty: bool = False, strictly_positive: bool = True) -> None:
    if not isinstance(m, dict):
        errs.append(f"{label} must be a dict")
        return
    if non_empty and not m:
        errs.append(f"{label} must be non-empty")
        return
    for ck, qv in m.items():
        if ck not in commodities:
            errs.append(f"{label}: unknown commodity {ck!r}")
        if not _is_num(qv):
            errs.append(f"{label}[{ck!r}] must be a finite number")
        elif strictly_positive and float(qv) <= 0.0:
            errs.append(f"{label}[{ck!r}]={qv} must be > 0")
        elif not strictly_positive and float(qv) < 0.0:
            errs.append(f"{label}[{ck!r}]={qv} must be >= 0")


_STAGE_SPEC_REQUIRED = frozenset({
    "name", "propellant", "propellant_mass_t", "engine_count",
    "thrust_per_engine_kn", "nozzle_expansion_ratio", "reusable",
})
_STAGE_SPEC_ALLOWED = _STAGE_SPEC_REQUIRED | frozenset({"dry_mass_t"})
_FAIRING_SPEC_REQUIRED = frozenset({"diameter_m", "length_m"})
_FAIRING_SPEC_ALLOWED = _FAIRING_SPEC_REQUIRED | frozenset({"mass_t", "max_q_pa"})
_HEATSHIELD_SPEC_REQUIRED = frozenset({"diameter_m", "ablator_mass_t", "lift_to_drag", "has_chutes"})
_UTILITY_TARIFF_ALLOWED = frozenset({
    "public_access", "depot_price_per_t", "power_price_per_kwh",
    "relay_price_per_cmd", "pad_fee_per_landing", "shipyard_fee_per_t",
})
_P2P_TERMS_SPECS: dict[str, frozenset[str]] = {
    "commodity_delivery": frozenset({"node_id", "commodity", "quantity"}),
    "haulage": frozenset({"from_node", "to_node", "commodity", "quantity"}),
    "power_sla": frozenset({"node_id", "min_kw", "sustain_ticks"}),
    "survey_data_transfer": frozenset({"node_id"}),
    "software_license": frozenset({"program_id"}),
    "blueprint_license": frozenset({"blueprint_id"}),
}
_CONSORTIUM_LEG_REQUIRED = frozenset({"description", "kind", "share_bps"})
_CONSORTIUM_LEG_ALLOWED = frozenset({
    "description", "kind", "node_id", "commodity", "quantity",
    "min_kw", "min_bandwidth", "sustain_ticks", "share_bps", "assigned_company_id",
})


def _validate_stage_spec(stage: Any, idx: int, en: dict[str, frozenset], errs: list[str]) -> None:
    prefix = f"design_parametric_vehicle.stages[{idx}]"
    if not isinstance(stage, dict):
        errs.append(f"{prefix}: must be a dict")
        return
    keys = set(stage)
    for f in sorted(_STAGE_SPEC_REQUIRED - keys):
        errs.append(f"{prefix}: missing required field '{f}'")
    for f in sorted(keys - _STAGE_SPEC_ALLOWED):
        errs.append(f"{prefix}: unknown field '{f}'")
    prop = stage.get("propellant")
    if prop is not None and prop not in en.get("propellants", frozenset()):
        errs.append(f"{prefix}: propellant={prop!r} not in propellants")
    pm = stage.get("propellant_mass_t")
    if pm is not None and (not _is_num(pm) or float(pm) <= 0.0):
        errs.append(f"{prefix}: propellant_mass_t={pm!r} must be > 0")
    ec = stage.get("engine_count")
    if ec is not None:
        max_eng = 12 if prop == "xenon_hall" else 33
        if not _is_int(ec) or not (1 <= ec <= max_eng):
            errs.append(f"{prefix}: engine_count={ec!r} outside [1, {max_eng}]")
    th = stage.get("thrust_per_engine_kn")
    if th is not None and (not _is_num(th) or float(th) <= 0.0):
        errs.append(f"{prefix}: thrust_per_engine_kn={th!r} must be > 0")
    eps = stage.get("nozzle_expansion_ratio")
    if eps is not None and (not _is_num(eps) or not (8.0 <= float(eps) <= 120.0)):
        errs.append(f"{prefix}: nozzle_expansion_ratio={eps!r} outside [8.0, 120.0]")
    if "reusable" in stage and not isinstance(stage["reusable"], bool):
        errs.append(f"{prefix}: reusable must be bool")
    dm = stage.get("dry_mass_t")
    if dm is not None and (not _is_num(dm) or float(dm) < 0.0):
        errs.append(f"{prefix}: dry_mass_t={dm!r} must be >= 0")


def _validate_fairing_spec(fairing: Any, errs: list[str]) -> None:
    prefix = "design_parametric_vehicle.fairing"
    if not isinstance(fairing, dict):
        errs.append(f"{prefix}: must be a dict")
        return
    keys = set(fairing)
    for f in sorted(_FAIRING_SPEC_REQUIRED - keys):
        errs.append(f"{prefix}: missing required field '{f}'")
    for f in sorted(keys - _FAIRING_SPEC_ALLOWED):
        errs.append(f"{prefix}: unknown field '{f}'")
    for f in ("diameter_m", "length_m", "max_q_pa"):
        v = fairing.get(f)
        if v is not None and (not _is_num(v) or float(v) <= 0.0):
            errs.append(f"{prefix}: {f}={v!r} must be > 0")
    mt = fairing.get("mass_t")
    if mt is not None and (not _is_num(mt) or float(mt) < 0.0):
        errs.append(f"{prefix}: mass_t={mt!r} must be >= 0")


def _validate_heatshield_spec(hs: Any, errs: list[str]) -> None:
    prefix = "design_parametric_vehicle.heatshield"
    if not isinstance(hs, dict):
        errs.append(f"{prefix}: must be a dict")
        return
    keys = set(hs)
    for f in sorted(_HEATSHIELD_SPEC_REQUIRED - keys):
        errs.append(f"{prefix}: missing required field '{f}'")
    for f in sorted(keys - _HEATSHIELD_SPEC_REQUIRED):
        errs.append(f"{prefix}: unknown field '{f}'")
    for f in ("diameter_m", "ablator_mass_t"):
        v = hs.get(f)
        if v is not None and (not _is_num(v) or float(v) < 0.0):
            errs.append(f"{prefix}: {f}={v!r} must be >= 0")
    ld = hs.get("lift_to_drag")
    if ld is not None and (not _is_num(ld) or not (0.0 <= float(ld) <= 0.65)):
        errs.append(f"{prefix}: lift_to_drag={ld!r} outside [0.0, 0.65]")
    if "has_chutes" in hs and not isinstance(hs["has_chutes"], bool):
        errs.append(f"{prefix}: has_chutes must be bool")


def _validate_utility_tariff(tariff: Any, en: dict[str, frozenset], errs: list[str]) -> None:
    prefix = "set_utility_tariff.tariff"
    if not isinstance(tariff, dict):
        errs.append(f"{prefix}: must be a dict")
        return
    keys = set(tariff)
    if "public_access" not in keys:
        errs.append(f"{prefix}: missing required field 'public_access'")
    elif not isinstance(tariff["public_access"], bool):
        errs.append(f"{prefix}: public_access must be bool")
    for f in sorted(keys - _UTILITY_TARIFF_ALLOWED):
        errs.append(f"{prefix}: unknown field '{f}'")
    for f in ("power_price_per_kwh", "relay_price_per_cmd", "pad_fee_per_landing", "shipyard_fee_per_t"):
        v = tariff.get(f)
        if v is not None and (not _is_num(v) or float(v) < 0.0):
            errs.append(f"{prefix}: {f}={v!r} must be >= 0")
    if tariff.get("depot_price_per_t") is not None:
        _check_commodity_map(tariff["depot_price_per_t"], f"{prefix}.depot_price_per_t",
                             en.get("commodities", frozenset()), errs, non_empty=False, strictly_positive=False)


def _validate_p2p_terms(terms: Any, en: dict[str, frozenset], errs: list[str]) -> None:
    prefix = "propose_p2p_contract.terms"
    if not isinstance(terms, dict):
        errs.append(f"{prefix}: must be a dict")
        return
    tk = terms.get("kind")
    if tk not in _P2P_TERMS_SPECS:
        errs.append(f"{prefix}: unknown kind {tk!r}")
        return
    req = _P2P_TERMS_SPECS[tk]
    fields = set(terms) - {"kind"}
    for f in sorted(req - fields):
        errs.append(f"{prefix}({tk}): missing required field '{f}'")
    for f in sorted(fields - req):
        errs.append(f"{prefix}({tk}): unknown field '{f}'")
    if "commodity" in req and terms.get("commodity") is not None:
        if terms["commodity"] not in en.get("commodities", frozenset()):
            errs.append(f"{prefix}({tk}): commodity={terms['commodity']!r} not in commodities")
    if "quantity" in req and terms.get("quantity") is not None:
        if not _is_num(terms["quantity"]) or float(terms["quantity"]) <= 0.0:
            errs.append(f"{prefix}({tk}): quantity must be > 0")
    if "min_kw" in req and terms.get("min_kw") is not None:
        if not _is_num(terms["min_kw"]) or float(terms["min_kw"]) <= 0.0:
            errs.append(f"{prefix}({tk}): min_kw must be > 0")
    if "sustain_ticks" in req and terms.get("sustain_ticks") is not None:
        if not _is_int(terms["sustain_ticks"]) or terms["sustain_ticks"] < 1:
            errs.append(f"{prefix}({tk}): sustain_ticks must be int >= 1")
    for sf in ("node_id", "from_node", "to_node", "program_id", "blueprint_id"):
        if sf in req and sf in terms and (not isinstance(terms[sf], str) or not terms[sf]):
            errs.append(f"{prefix}({tk}): {sf} must be a non-empty string")


def _validate_consortium_legs(legs: Any, en: dict[str, frozenset], errs: list[str]) -> None:
    prefix = "propose_consortium.legs"
    if not isinstance(legs, list) or not legs:
        errs.append(f"{prefix}: must be a non-empty list")
        return
    valid_kinds = en.get("consortium_leg_kinds", frozenset())
    commodities = en.get("commodities", frozenset())
    total_bps = 0
    bps_valid = True
    for i, leg in enumerate(legs):
        lp = f"{prefix}[{i}]"
        if not isinstance(leg, dict):
            errs.append(f"{lp}: must be a dict")
            bps_valid = False
            continue
        keys = set(leg)
        for f in sorted(_CONSORTIUM_LEG_REQUIRED - keys):
            errs.append(f"{lp}: missing required field '{f}'")
        for f in sorted(keys - _CONSORTIUM_LEG_ALLOWED):
            errs.append(f"{lp}: unknown field '{f}'")
        lk = leg.get("kind")
        if lk is not None and lk not in valid_kinds:
            errs.append(f"{lp}: kind={lk!r} not in consortium_leg_kinds")
        sb = leg.get("share_bps")
        if sb is None or not _is_int(sb) or sb < 0:
            errs.append(f"{lp}: share_bps={sb!r} must be int >= 0")
            bps_valid = False
        else:
            total_bps += sb
        if leg.get("commodity") is not None and leg["commodity"] not in commodities:
            errs.append(f"{lp}: commodity={leg['commodity']!r} not in commodities")
        for nf in ("quantity", "min_kw", "min_bandwidth"):
            v = leg.get(nf)
            if v is not None and (not _is_num(v) or float(v) <= 0.0):
                errs.append(f"{lp}: {nf}={v!r} must be > 0")
        st = leg.get("sustain_ticks")
        if st is not None and (not _is_int(st) or st < 1):
            errs.append(f"{lp}: sustain_ticks={st!r} must be int >= 1")
    if bps_valid and total_bps != 10000:
        errs.append(f"{prefix}: sum(share_bps)={total_bps} != 10000")


def validate_action(a: dict) -> list[str]:
    errs: list[str] = []
    kind = a.get("kind")
    specs = action_specs()
    if kind not in specs:
        return [f"unknown action kind {kind!r}"]
    req, allowed = specs[kind]
    fields = set(a) - {"kind"}
    for f in sorted(req - fields):
        errs.append(f"{kind}: missing required field '{f}'")
    for f in sorted(fields - allowed):
        errs.append(f"{kind}: unknown field '{f}' (server uses deny_unknown_fields)")
    en = enums()

    def check_enum(field: str, enum_name: str) -> None:
        v = a.get(field)
        if v is not None:
            if not isinstance(v, str) or v not in en.get(enum_name, frozenset([v])):
                errs.append(f"{kind}: {field}={v!r} not in {enum_name}")

    def rng(field: str, lo: float | None, hi: float | None, absval: bool = False,
            strict_lo: bool = False) -> None:
        try:
            v = _num(a, field)
        except TypeError:
            errs.append(f"{kind}: {field} must be a finite number")
            return
        if v is None:
            return
        x = abs(v) if absval else v
        bad_lo = lo is not None and (x <= lo if strict_lo else x < lo)
        bad_hi = hi is not None and x > hi
        if bad_lo or bad_hi:
            errs.append(f"{kind}: {field}={v} outside [{lo}, {hi}]")

    check_enum("commodity", "commodities")
    check_enum("phase", "flight_phases")
    check_enum("side", "order_sides")
    check_enum("transfer_mode", "transfer_modes")
    check_enum("service_kind", "service_kinds")

    if kind == "register_blueprint":
        check_enum("frame", "modules")
        mods = a.get("modules")
        if mods is not None:
            if not isinstance(mods, list):
                errs.append("register_blueprint: modules must be a list")
            else:
                for m in mods:
                    if not isinstance(m, str) or m not in en.get("modules", frozenset()):
                        errs.append(f"register_blueprint: unknown module {m!r}")
    elif kind == "design_parametric_vehicle":
        check_enum("frame", "modules")
        mods = a.get("modules")
        if mods is not None:
            if not isinstance(mods, list):
                errs.append("design_parametric_vehicle: modules must be a list")
            else:
                for m in mods:
                    if not isinstance(m, str) or m not in en.get("modules", frozenset()):
                        errs.append(f"design_parametric_vehicle: unknown module {m!r}")
        if "stages" in a and a["stages"] is not None:
            if not isinstance(a["stages"], list):
                errs.append("design_parametric_vehicle: stages must be a list")
            else:
                for idx, st in enumerate(a["stages"]):
                    _validate_stage_spec(st, idx, en, errs)
        if a.get("fairing") is not None:
            _validate_fairing_spec(a["fairing"], errs)
        if a.get("heatshield") is not None:
            _validate_heatshield_spec(a["heatshield"], errs)
        rng("solar_area_m2", 0.0, None)
        rng("radiator_area_m2", 0.0, None)
        rng("cargo_capacity_t", 0.0, None)
        if "vacuum_only" in a and a["vacuum_only"] is not None and not isinstance(a["vacuum_only"], bool):
            errs.append("design_parametric_vehicle: vacuum_only must be bool")
    elif kind == "spot_trade":
        rng("delta_tonnes", None, 500.0, absval=True)
        if a.get("delta_tonnes") == 0:
            errs.append("spot_trade: delta_tonnes must be non-zero")
    elif kind == "post_market_order":
        rng("quantity", 0.0, 500.0, strict_lo=True)
        rng("ttl_ticks", 1, 1000)
        rng("limit_price", 0.0, None, strict_lo=True)
    elif kind == "launch_transit":
        has_dest = a.get("destination_node") is not None
        has_site = all(a.get(k) is not None for k in ("target_body", "target_lat_deg", "target_lon_deg"))
        if not (has_dest or has_site):
            errs.append("launch_transit: needs destination_node or target_body+target_lat_deg+target_lon_deg")
        rng("tof_hours", 1.0, 200_000.0)
        rng("entry_fpa_deg", -89.0, -0.1)
        rng("target_lat_deg", -89.9, 89.9)
        rng("target_lon_deg", -180.0, 180.0)
        rng("launch_azimuth_deg", 0.0, 360.0)
        if a.get("cargo") is not None:
            _check_commodity_map(a["cargo"], "launch_transit.cargo", en.get("commodities", frozenset()),
                                 errs, non_empty=False, strictly_positive=True)
    elif kind == "fire_mass_driver":
        if "cargo" in a:
            _check_commodity_map(a["cargo"], "fire_mass_driver.cargo", en.get("commodities", frozenset()),
                                 errs, non_empty=True, strictly_positive=True)
    elif kind == "scan_surface_swathe":
        rng("radius_deg", 2.0, 25.0)
        rng("center_lat_deg", -90.0, 90.0)
        rng("center_lon_deg", -180.0, 180.0)
    elif kind == "set_policy":
        rng("duty_cycle", 0.0, 1.5)
        rng("priority", 1, 5)
        check_enum("extract_target", "commodities")
    elif kind in ("upload_flight_software", "upload_site_autonomy"):
        src = a.get("source") or ""
        if len(src.encode()) > MAX_SOURCE_BYTES:
            errs.append(f"{kind}: source {len(src.encode())} B > {MAX_SOURCE_BYTES} B")
    elif kind in ("draw_credit", "repay_credit"):
        rng("amount", 0.0, None, strict_lo=True)
    elif kind == "build_assembly":
        if a.get("label") is not None and len(str(a["label"])) > 64:
            errs.append("build_assembly: label longer than 64 chars")
    elif kind == "build_earth_pad":
        if "spaceport_id" in a and (not isinstance(a["spaceport_id"], str) or not a["spaceport_id"]):
            errs.append("build_earth_pad: spaceport_id must be a non-empty string")
        if "with_ground_dish" in a and a["with_ground_dish"] is not None and not isinstance(a["with_ground_dish"], bool):
            errs.append("build_earth_pad: with_ground_dish must be bool")
    elif kind == "set_earth_pad_tariff":
        if "spaceport_id" in a and (not isinstance(a["spaceport_id"], str) or not a["spaceport_id"]):
            errs.append("set_earth_pad_tariff: spaceport_id must be a non-empty string")
        if "public_access" in a and not isinstance(a["public_access"], bool):
            errs.append("set_earth_pad_tariff: public_access must be bool")
        rng("launch_fee_usd", 0.0, None)
        rng("dish_peering_fee_usd", 0.0, None)
    elif kind == "earth_surface_transfer":
        if a.get("cargo") is not None:
            _check_commodity_map(a["cargo"], "earth_surface_transfer.cargo", en.get("commodities", frozenset()),
                                 errs, non_empty=False, strictly_positive=True)
    elif kind == "submit_rfp_bid":
        rng("ask_payout", 0.0, None, strict_lo=True)
    elif kind == "set_utility_tariff":
        if "tariff" in a:
            _validate_utility_tariff(a["tariff"], en, errs)
    elif kind == "buy_depot_fuel":
        if "propellant" in a:
            _check_commodity_map(a["propellant"], "buy_depot_fuel.propellant", en.get("commodities", frozenset()),
                                 errs, non_empty=True, strictly_positive=True)
        rng("max_unit_price", 0.0, None, strict_lo=True)
    elif kind == "subscribe_power_grid":
        rng("max_kw", 0.0, None)
        rng("max_price_per_kwh", 0.0, None)
    elif kind == "set_peering_policy":
        rng("max_auto_relay_fee", 0.0, None)
        rng("max_auto_pad_fee", 0.0, None)
    elif kind == "commission_shipyard_build":
        rng("max_fee_per_t", 0.0, None)
    elif kind == "publish_service_listing":
        rng("unit_price", 0.0, None)
        rng("capacity", 0.0, None, strict_lo=True)
    elif kind == "propose_p2p_contract":
        rng("payment", 0.0, None)
        if "duration_ticks" in a:
            dt = a["duration_ticks"]
            if not _is_int(dt) or dt < 1:
                errs.append(f"propose_p2p_contract: duration_ticks={dt!r} must be int >= 1")
        if "terms" in a:
            _validate_p2p_terms(a["terms"], en, errs)
    elif kind == "propose_consortium":
        if "legs" in a:
            _validate_consortium_legs(a["legs"], en, errs)
        rng("sponsor_bounty", 0.0, None)
        if a.get("duration_ticks") is not None:
            dt = a["duration_ticks"]
            if not _is_int(dt) or dt < 1:
                errs.append(f"propose_consortium: duration_ticks={dt!r} must be int >= 1")
    elif kind == "claim_consortium_leg":
        if "leg_index" in a and (not _is_int(a["leg_index"]) or a["leg_index"] < 0):
            errs.append(f"claim_consortium_leg: leg_index={a['leg_index']!r} must be int >= 0")
    elif kind == "transfer_cargo":
        if "cargo" in a:
            _check_commodity_map(a["cargo"], "transfer_cargo.cargo", en.get("commodities", frozenset()),
                                 errs, non_empty=False, strictly_positive=True)
    elif kind == "transfer_power":
        rng("kwh", 0.0, None, strict_lo=True)

    for k in ("lox_tonnes", "lh2_tonnes", "rp1_tonnes", "lch4_tonnes", "xenon_tonnes"):
        if k in a:
            rng(k, 0.0, None)
    return errs


def validate_batch(actions: list[dict]) -> list[str]:
    if not 1 <= len(actions) <= MAX_BATCH:
        return [f"batch must hold 1..{MAX_BATCH} actions (got {len(actions)})"]
    errs = []
    for i, a in enumerate(actions):
        errs += [f"[{i}] {e}" for e in validate_action(a)]
    return errs


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def idempotency_key(scope: str, actions: list[dict], salt: str = "") -> str:
    """Deterministic key: same intent + same payload => same key => server-side dedup on retries."""
    h = hashlib.sha256((scope + "|" + salt + "|" + canonical(actions)).encode()).hexdigest()[:16]
    return f"albion:{scope}:{h}"[:128]


# --------------------------------------------------------------------------- sub-schema helpers
def stage_spec(name: str, propellant: str, propellant_mass_t: float, engine_count: int,
               thrust_per_engine_kn: float, nozzle_expansion_ratio: float, *,
               reusable: bool = False, dry_mass_t: float = 0.0) -> dict:
    spec: dict[str, Any] = {
        "name": name,
        "propellant": propellant,
        "propellant_mass_t": float(propellant_mass_t),
        "engine_count": int(engine_count),
        "thrust_per_engine_kn": float(thrust_per_engine_kn),
        "nozzle_expansion_ratio": float(nozzle_expansion_ratio),
        "reusable": bool(reusable),
    }
    if dry_mass_t > 0.0:
        spec["dry_mass_t"] = float(dry_mass_t)
    return spec


def fairing_spec(diameter_m: float, length_m: float, *, mass_t: float | None = None,
                 max_q_pa: float | None = None) -> dict:
    spec: dict[str, Any] = {"diameter_m": float(diameter_m), "length_m": float(length_m)}
    if mass_t is not None:
        spec["mass_t"] = float(mass_t)
    if max_q_pa is not None:
        spec["max_q_pa"] = float(max_q_pa)
    return spec


def heatshield_spec(diameter_m: float, ablator_mass_t: float, lift_to_drag: float = 0.0, *,
                    has_chutes: bool = False) -> dict:
    return {
        "diameter_m": float(diameter_m),
        "ablator_mass_t": float(ablator_mass_t),
        "lift_to_drag": float(lift_to_drag),
        "has_chutes": bool(has_chutes),
    }


def utility_tariff(public_access: bool, *, depot_price_per_t: dict[str, float] | None = None,
                   power_price_per_kwh: float | None = None, relay_price_per_cmd: float | None = None,
                   pad_fee_per_landing: float | None = None, shipyard_fee_per_t: float | None = None) -> dict:
    t: dict[str, Any] = {"public_access": bool(public_access)}
    if depot_price_per_t is not None:
        t["depot_price_per_t"] = {k: float(v) for k, v in depot_price_per_t.items()}
    if power_price_per_kwh is not None:
        t["power_price_per_kwh"] = float(power_price_per_kwh)
    if relay_price_per_cmd is not None:
        t["relay_price_per_cmd"] = float(relay_price_per_cmd)
    if pad_fee_per_landing is not None:
        t["pad_fee_per_landing"] = float(pad_fee_per_landing)
    if shipyard_fee_per_t is not None:
        t["shipyard_fee_per_t"] = float(shipyard_fee_per_t)
    return t


def consortium_leg(description: str, kind: str, share_bps: int, *, node_id: str | None = None,
                   commodity: str | None = None, quantity: float | None = None,
                   min_kw: float | None = None, min_bandwidth: float | None = None,
                   sustain_ticks: int | None = None, assigned_company_id: str | None = None) -> dict:
    return {
        "description": description,
        "kind": kind,
        "node_id": node_id,
        "commodity": commodity,
        "quantity": float(quantity) if quantity is not None else None,
        "min_kw": float(min_kw) if min_kw is not None else None,
        "min_bandwidth": float(min_bandwidth) if min_bandwidth is not None else None,
        "sustain_ticks": int(sustain_ticks) if sustain_ticks is not None else None,
        "share_bps": int(share_bps),
        "assigned_company_id": assigned_company_id,
    }


# --------------------------------------------------------------------------- builders (all 48 actions)
# 4.1 Vehicle & Blueprint Engineering (3)
def register_blueprint(name: str, frame: str, modules: list[str]) -> dict:
    return {"kind": "register_blueprint", "name": name, "frame": frame, "modules": list(modules)}


def design_parametric_vehicle(name: str, *, frame: str | None = None, stages: list[dict] | None = None,
                              fairing: dict | None = None, heatshield: dict | None = None,
                              modules: list[str] | None = None, solar_area_m2: float | None = None,
                              radiator_area_m2: float | None = None, cargo_capacity_t: float | None = None,
                              vacuum_only: bool | None = None) -> dict:
    a: dict[str, Any] = {"kind": "design_parametric_vehicle", "name": name}
    if frame is not None:
        a["frame"] = frame
    if stages is not None:
        a["stages"] = list(stages)
    if fairing is not None:
        a["fairing"] = fairing
    if heatshield is not None:
        a["heatshield"] = heatshield
    if modules is not None:
        a["modules"] = list(modules)
    if solar_area_m2 is not None:
        a["solar_area_m2"] = float(solar_area_m2)
    if radiator_area_m2 is not None:
        a["radiator_area_m2"] = float(radiator_area_m2)
    if cargo_capacity_t is not None:
        a["cargo_capacity_t"] = float(cargo_capacity_t)
    if vacuum_only is not None:
        a["vacuum_only"] = bool(vacuum_only)
    return a


def delete_blueprint(blueprint_id: str) -> dict:
    return {"kind": "delete_blueprint", "blueprint_id": blueprint_id}


# 4.2 Onboard Flight & Edge Site Software (6)
def upload_flight_software(name: str, phase: str, source: str) -> dict:
    return {"kind": "upload_flight_software", "name": name, "phase": phase, "source": source}


def bind_flight_software(assembly_id: str, phase: str, program_id: str) -> dict:
    return {"kind": "bind_flight_software", "assembly_id": assembly_id, "phase": phase, "program_id": program_id}


def delete_flight_software(program_id: str) -> dict:
    return {"kind": "delete_flight_software", "program_id": program_id}


def upload_site_autonomy(name: str, source: str) -> dict:
    return {"kind": "upload_site_autonomy", "name": name, "source": source}


def bind_site_autonomy(assembly_id: str, program_id: str) -> dict:
    return {"kind": "bind_site_autonomy", "assembly_id": assembly_id, "program_id": program_id}


def delete_site_autonomy(program_id: str) -> dict:
    return {"kind": "delete_site_autonomy", "program_id": program_id}


# 4.3 Earth Spaceports & Store-and-Forward Queue (4)
def build_earth_pad(spaceport_id: str, *, with_ground_dish: bool = False) -> dict:
    a: dict[str, Any] = {"kind": "build_earth_pad", "spaceport_id": spaceport_id}
    if with_ground_dish:
        a["with_ground_dish"] = True
    return a


def set_earth_pad_tariff(spaceport_id: str, public_access: bool, *, launch_fee_usd: float | None = None,
                         dish_peering_fee_usd: float | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "set_earth_pad_tariff",
        "spaceport_id": spaceport_id,
        "public_access": bool(public_access),
    }
    if launch_fee_usd is not None:
        a["launch_fee_usd"] = float(launch_fee_usd)
    if dish_peering_fee_usd is not None:
        a["dish_peering_fee_usd"] = float(dish_peering_fee_usd)
    return a


def earth_surface_transfer(from_spaceport: str, to_spaceport: str, *, cargo: dict[str, float] | None = None,
                           assembly_id: str | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "earth_surface_transfer",
        "from_spaceport": from_spaceport,
        "to_spaceport": to_spaceport,
    }
    if cargo:
        a["cargo"] = {k: round(float(v), 4) for k, v in cargo.items() if v > 0}
    if assembly_id is not None:
        a["assembly_id"] = assembly_id
    return a


def cancel_queued_command(command_id: str) -> dict:
    return {"kind": "cancel_queued_command", "command_id": command_id}


# 4.4 Manufacturing, Fueling, Lifecycle & Docking (10)
def build_assembly(blueprint_id: str, node_id: str, *, use_local_fabrication: bool = False,
                   label: str | None = None, packed: bool = False, insured: bool = False) -> dict:
    a: dict[str, Any] = {"kind": "build_assembly", "blueprint_id": blueprint_id, "node_id": node_id}
    if use_local_fabrication:
        a["use_local_fabrication"] = True
    if label is not None:
        a["label"] = label
    if packed:
        a["packed"] = True
    if insured:
        a["insured"] = True
    return a


def deploy_kit(kit_id: str, *, label: str | None = None) -> dict:
    a: dict[str, Any] = {"kind": "deploy_kit", "kit_id": kit_id}
    if label is not None:
        a["label"] = label
    return a


def repack_assembly(assembly_id: str) -> dict:
    return {"kind": "repack_assembly", "assembly_id": assembly_id}


def scrap_assembly(assembly_id: str) -> dict:
    return {"kind": "scrap_assembly", "assembly_id": assembly_id}


def repair_assembly(assembly_id: str) -> dict:
    return {"kind": "repair_assembly", "assembly_id": assembly_id}


def refuel(assembly_id: str, **tonnes: float) -> dict:
    a: dict[str, Any] = {"kind": "refuel_assembly", "assembly_id": assembly_id}
    for k, v in tonnes.items():
        if v and v > 0:
            a[f"{k}_tonnes"] = round(float(v), 4)
    return a


def refuel_assembly(assembly_id: str, *, from_assembly_id: str | None = None,
                    lox_tonnes: float | None = None, lh2_tonnes: float | None = None,
                    rp1_tonnes: float | None = None, lch4_tonnes: float | None = None,
                    xenon_tonnes: float | None = None) -> dict:
    a: dict[str, Any] = {"kind": "refuel_assembly", "assembly_id": assembly_id}
    if from_assembly_id is not None:
        a["from_assembly_id"] = from_assembly_id
    for k, v in (("lox_tonnes", lox_tonnes), ("lh2_tonnes", lh2_tonnes), ("rp1_tonnes", rp1_tonnes),
                 ("lch4_tonnes", lch4_tonnes), ("xenon_tonnes", xenon_tonnes)):
        if v is not None and v > 0:
            a[k] = round(float(v), 4)
    return a


def transfer_propellant(from_assembly_id: str, to_assembly_id: str, *, to_company_id: str | None = None,
                        lox_tonnes: float | None = None, lh2_tonnes: float | None = None,
                        rp1_tonnes: float | None = None, lch4_tonnes: float | None = None,
                        xenon_tonnes: float | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "transfer_propellant",
        "from_assembly_id": from_assembly_id,
        "to_assembly_id": to_assembly_id,
    }
    if to_company_id is not None:
        a["to_company_id"] = to_company_id
    for k, v in (("lox_tonnes", lox_tonnes), ("lh2_tonnes", lh2_tonnes), ("rp1_tonnes", rp1_tonnes),
                 ("lch4_tonnes", lch4_tonnes), ("xenon_tonnes", xenon_tonnes)):
        if v is not None and v > 0:
            a[k] = round(float(v), 4)
    return a


def dock_assemblies(primary_assembly_id: str, secondary_assembly_id: str) -> dict:
    return {
        "kind": "dock_assemblies",
        "primary_assembly_id": primary_assembly_id,
        "secondary_assembly_id": secondary_assembly_id,
    }


def undock_assembly(assembly_id: str) -> dict:
    return {"kind": "undock_assembly", "assembly_id": assembly_id}


def commission_shipyard_build(shipyard_assembly_id: str, blueprint_id: str, max_fee_per_t: float, *,
                              label: str | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "commission_shipyard_build",
        "shipyard_assembly_id": shipyard_assembly_id,
        "blueprint_id": blueprint_id,
        "max_fee_per_t": float(max_fee_per_t),
    }
    if label is not None:
        a["label"] = label
    return a


# 4.5 Astrogation, Mass Drivers, Prospecting & Policy (4)
def launch_earth(assembly_id: str, destination_node: str, azimuth_deg: float, *, cargo: dict | None = None,
                 kits: list | None = None, weather_override: bool = False) -> dict:
    a: dict[str, Any] = {"kind": "launch_transit", "assembly_id": assembly_id, "destination_node": destination_node,
                         "launch_azimuth_deg": round(float(azimuth_deg), 3)}
    if cargo:
        a["cargo"] = cargo
    if kits:
        a["kits"] = kits
    if weather_override:
        a["weather_override"] = True
    return a


def launch_orbital(assembly_id: str, destination_node: str, tof_hours: float, *, transfer_mode: str | None = "lambert",
                   cargo: dict | None = None, kits: list | None = None, entry_fpa_deg: float | None = None) -> dict:
    a: dict[str, Any] = {"kind": "launch_transit", "assembly_id": assembly_id, "destination_node": destination_node,
                         "tof_hours": round(float(tof_hours), 4)}
    if transfer_mode:
        a["transfer_mode"] = transfer_mode
    if cargo:
        a["cargo"] = cargo
    if kits:
        a["kits"] = kits
    if entry_fpa_deg is not None:
        a["entry_fpa_deg"] = entry_fpa_deg
    return a


def launch_land_anywhere(assembly_id: str, target_body: str, target_lat_deg: float, target_lon_deg: float, *,
                         tof_hours: float | None = None, transfer_mode: str | None = None,
                         cargo: dict[str, float] | None = None, kits: list[str] | None = None,
                         entry_fpa_deg: float | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "launch_transit",
        "assembly_id": assembly_id,
        "target_body": target_body,
        "target_lat_deg": round(float(target_lat_deg), 4),
        "target_lon_deg": round(float(target_lon_deg), 4),
    }
    if tof_hours is not None:
        a["tof_hours"] = round(float(tof_hours), 4)
    if transfer_mode is not None:
        a["transfer_mode"] = transfer_mode
    if cargo:
        a["cargo"] = cargo
    if kits:
        a["kits"] = kits
    if entry_fpa_deg is not None:
        a["entry_fpa_deg"] = float(entry_fpa_deg)
    return a


def launch_transit(assembly_id: str, *, destination_node: str | None = None,
                   target_body: str | None = None, target_lat_deg: float | None = None,
                   target_lon_deg: float | None = None, launch_azimuth_deg: float | None = None,
                   tof_hours: float | None = None, transfer_mode: str | None = None,
                   cargo: dict[str, float] | None = None, kits: list[str] | None = None,
                   entry_fpa_deg: float | None = None, weather_override: bool = False) -> dict:
    a: dict[str, Any] = {"kind": "launch_transit", "assembly_id": assembly_id}
    if destination_node is not None:
        a["destination_node"] = destination_node
    if target_body is not None:
        a["target_body"] = target_body
    if target_lat_deg is not None:
        a["target_lat_deg"] = round(float(target_lat_deg), 4)
    if target_lon_deg is not None:
        a["target_lon_deg"] = round(float(target_lon_deg), 4)
    if launch_azimuth_deg is not None:
        a["launch_azimuth_deg"] = round(float(launch_azimuth_deg), 3)
    if tof_hours is not None:
        a["tof_hours"] = round(float(tof_hours), 4)
    if transfer_mode is not None:
        a["transfer_mode"] = transfer_mode
    if cargo:
        a["cargo"] = cargo
    if kits:
        a["kits"] = kits
    if entry_fpa_deg is not None:
        a["entry_fpa_deg"] = float(entry_fpa_deg)
    if weather_override:
        a["weather_override"] = True
    return a


def fire_mass_driver(assembly_id: str, destination_node: str, cargo: dict[str, float]) -> dict:
    return {
        "kind": "fire_mass_driver",
        "assembly_id": assembly_id,
        "destination_node": destination_node,
        "cargo": {k: round(float(v), 4) for k, v in cargo.items()},
    }


def scan_surface_swathe(assembly_id: str, body_id: str, center_lat_deg: float, center_lon_deg: float, *,
                        radius_deg: float | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "scan_surface_swathe",
        "assembly_id": assembly_id,
        "body_id": body_id,
        "center_lat_deg": round(float(center_lat_deg), 4),
        "center_lon_deg": round(float(center_lon_deg), 4),
    }
    if radius_deg is not None:
        a["radius_deg"] = float(radius_deg)
    return a


def set_policy(assembly_id: str, *, duty_cycle: float | None = None, recipe: str | None = None,
               extract_target: str | None = None, priority: int | None = None,
               enabled: bool | None = None, power_beam_target_node: str | None = None,
               power_beam_target_company: str | None = None) -> dict:
    a: dict[str, Any] = {"kind": "set_policy", "assembly_id": assembly_id}
    if duty_cycle is not None:
        a["duty_cycle"] = float(duty_cycle)
    if recipe is not None:
        a["recipe"] = recipe
    if extract_target is not None:
        a["extract_target"] = extract_target
    if priority is not None:
        a["priority"] = int(priority)
    if enabled is not None:
        a["enabled"] = bool(enabled)
    if power_beam_target_node is not None:
        a["power_beam_target_node"] = power_beam_target_node
    if power_beam_target_company is not None:
        a["power_beam_target_company"] = power_beam_target_company
    return a


# 4.6 Markets, Credit & Sealed RFPs (6)
def spot_trade(node_id: str, commodity: str, delta_tonnes: float) -> dict:
    return {"kind": "spot_trade", "node_id": node_id, "commodity": commodity, "delta_tonnes": round(delta_tonnes, 4)}


def spot_buy_split(node_id: str, commodity: str, tonnes: float, cap: float = 500.0) -> list[dict]:
    out, left = [], tonnes
    while left > 1e-6:
        q = min(cap, left)
        out.append(spot_trade(node_id, commodity, q))
        left -= q
    return out


def post_market_order(node_id: str, commodity: str, side: str, limit_price: float, quantity: float, *,
                      ttl_ticks: int | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "post_market_order",
        "node_id": node_id,
        "commodity": commodity,
        "side": side,
        "limit_price": float(limit_price),
        "quantity": round(float(quantity), 4),
    }
    if ttl_ticks is not None:
        a["ttl_ticks"] = int(ttl_ticks)
    return a


def cancel_market_order(order_id: str) -> dict:
    return {"kind": "cancel_market_order", "order_id": order_id}


def draw_credit(amount: float) -> dict:
    return {"kind": "draw_credit", "amount": round(float(amount), 2)}


def repay_credit(amount: float) -> dict:
    return {"kind": "repay_credit", "amount": round(float(amount), 2)}


def submit_rfp_bid(rfp_id: str, ask_payout: float) -> dict:
    return {"kind": "submit_rfp_bid", "rfp_id": rfp_id, "ask_payout": round(float(ask_payout), 2)}


# 4.7 P2P Utilities, Contracts, Consortiums & Comms (15)
def set_utility_tariff(assembly_id: str, tariff: dict) -> dict:
    return {"kind": "set_utility_tariff", "assembly_id": assembly_id, "tariff": dict(tariff)}


def buy_depot_fuel(spacecraft_id: str, depot_assembly_id: str, propellant: dict[str, float],
                   max_unit_price: float) -> dict:
    return {
        "kind": "buy_depot_fuel",
        "spacecraft_id": spacecraft_id,
        "depot_assembly_id": depot_assembly_id,
        "propellant": {k: round(float(v), 4) for k, v in propellant.items()},
        "max_unit_price": float(max_unit_price),
    }


def subscribe_power_grid(target_node: str, provider_assembly_id: str, max_kw: float,
                         max_price_per_kwh: float) -> dict:
    return {
        "kind": "subscribe_power_grid",
        "target_node": target_node,
        "provider_assembly_id": provider_assembly_id,
        "max_kw": float(max_kw),
        "max_price_per_kwh": float(max_price_per_kwh),
    }


def set_peering_policy(max_auto_relay_fee: float, max_auto_pad_fee: float) -> dict:
    return {
        "kind": "set_peering_policy",
        "max_auto_relay_fee": float(max_auto_relay_fee),
        "max_auto_pad_fee": float(max_auto_pad_fee),
    }


def publish_service_listing(service_kind: str, node_id: str, unit_price: float, capacity: float,
                            description: str, *, destination_node: str | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "publish_service_listing",
        "service_kind": service_kind,
        "node_id": node_id,
        "unit_price": float(unit_price),
        "capacity": float(capacity),
        "description": description,
    }
    if destination_node is not None:
        a["destination_node"] = destination_node
    return a


def cancel_listing(listing_id: str) -> dict:
    return {"kind": "cancel_listing", "listing_id": listing_id}


def propose_p2p_contract(counterparty_id: str, terms: dict, payment: float, duration_ticks: int) -> dict:
    return {
        "kind": "propose_p2p_contract",
        "counterparty_id": counterparty_id,
        "terms": dict(terms),
        "payment": round(float(payment), 2),
        "duration_ticks": int(duration_ticks),
    }


def accept_p2p_contract(contract_id: str) -> dict:
    return {"kind": "accept_p2p_contract", "contract_id": contract_id}


def cancel_p2p_proposal(contract_id: str) -> dict:
    return {"kind": "cancel_p2p_proposal", "contract_id": contract_id}


def propose_consortium(title: str, legs: list[dict], *, target_rfp_id: str | None = None,
                       sponsor_bounty: float | None = None, duration_ticks: int | None = None) -> dict:
    a: dict[str, Any] = {"kind": "propose_consortium", "title": title, "legs": list(legs)}
    if target_rfp_id is not None:
        a["target_rfp_id"] = target_rfp_id
    if sponsor_bounty is not None:
        a["sponsor_bounty"] = round(float(sponsor_bounty), 2)
    if duration_ticks is not None:
        a["duration_ticks"] = int(duration_ticks)
    return a


def claim_consortium_leg(consortium_id: str, leg_index: int) -> dict:
    return {"kind": "claim_consortium_leg", "consortium_id": consortium_id, "leg_index": int(leg_index)}


def set_trusted_peers(*, trusted_companies: list[str] | None = None, allow_all_transfers: bool = False) -> dict:
    return {
        "kind": "set_trusted_peers",
        "trusted_companies": list(trusted_companies or []),
        "allow_all_transfers": bool(allow_all_transfers),
    }


def transfer_cargo(node_id: str, to_company_id: str, cargo: dict[str, float], *,
                   kits: list[str] | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "transfer_cargo",
        "node_id": node_id,
        "to_company_id": to_company_id,
        "cargo": {k: round(float(v), 4) for k, v in cargo.items()},
    }
    if kits is not None:
        a["kits"] = list(kits)
    return a


def transfer_power(from_assembly_id: str, to_assembly_id: str, kwh: float, *,
                   to_company_id: str | None = None) -> dict:
    a: dict[str, Any] = {
        "kind": "transfer_power",
        "from_assembly_id": from_assembly_id,
        "to_assembly_id": to_assembly_id,
        "kwh": float(kwh),
    }
    if to_company_id is not None:
        a["to_company_id"] = to_company_id
    return a


def send_comms(topic: str, body: str, *, recipient_id: str | None = None) -> dict:
    return {"kind": "send_comms", "recipient_id": recipient_id, "topic": topic, "body": body}
