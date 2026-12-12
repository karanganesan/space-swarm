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
        if v is not None and v not in en.get(enum_name, frozenset([v])):
            errs.append(f"{kind}: {field}={v!r} not in {enum_name}")

    def rng(field: str, lo: float | None, hi: float | None, absval: bool = False) -> None:
        try:
            v = _num(a, field)
        except TypeError:
            errs.append(f"{kind}: {field} must be a finite number")
            return
        if v is None:
            return
        x = abs(v) if absval else v
        if (lo is not None and x < lo) or (hi is not None and x > hi):
            errs.append(f"{kind}: {field}={v} outside [{lo}, {hi}]")

    check_enum("commodity", "commodities")
    check_enum("phase", "flight_phases")
    check_enum("side", "order_sides")
    check_enum("transfer_mode", "transfer_modes")
    check_enum("service_kind", "service_kinds")
    if kind == "buy_depot_fuel":
        check_enum("propellant", "commodities")

    if kind == "spot_trade":
        rng("delta_tonnes", None, 500.0, absval=True)
        if a.get("delta_tonnes") == 0:
            errs.append("spot_trade: delta_tonnes must be non-zero")
    elif kind == "post_market_order":
        rng("quantity", 1e-9, 500.0)
        rng("ttl_ticks", 1, 1000)
        rng("limit_price", 1e-9, None)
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
    elif kind == "scan_surface_swathe":
        rng("radius_deg", 2.0, 25.0)
    elif kind == "set_policy":
        rng("duty_cycle", 0.0, 1.5)
        rng("priority", 1, 5)
    elif kind in ("upload_flight_software", "upload_site_autonomy"):
        src = a.get("source") or ""
        if len(src.encode()) > MAX_SOURCE_BYTES:
            errs.append(f"{kind}: source {len(src.encode())} B > {MAX_SOURCE_BYTES} B")
    elif kind in ("draw_credit", "repay_credit"):
        rng("amount", 1e-9, None)
    elif kind == "build_assembly":
        if a.get("label") is not None and len(str(a["label"])) > 64:
            errs.append("build_assembly: label longer than 64 chars")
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


# --------------------------------------------------------------------------- builders
def spot_trade(node_id: str, commodity: str, delta_tonnes: float) -> dict:
    return {"kind": "spot_trade", "node_id": node_id, "commodity": commodity, "delta_tonnes": round(delta_tonnes, 4)}


def spot_buy_split(node_id: str, commodity: str, tonnes: float, cap: float = 500.0) -> list[dict]:
    out, left = [], tonnes
    while left > 1e-6:
        q = min(cap, left)
        out.append(spot_trade(node_id, commodity, q))
        left -= q
    return out


def refuel(assembly_id: str, **tonnes: float) -> dict:
    a: dict[str, Any] = {"kind": "refuel_assembly", "assembly_id": assembly_id}
    for k, v in tonnes.items():
        if v and v > 0:
            a[f"{k}_tonnes"] = round(float(v), 4)
    return a


def upload_flight_software(name: str, phase: str, source: str) -> dict:
    return {"kind": "upload_flight_software", "name": name, "phase": phase, "source": source}


def bind_flight_software(assembly_id: str, phase: str, program_id: str) -> dict:
    return {"kind": "bind_flight_software", "assembly_id": assembly_id, "phase": phase, "program_id": program_id}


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
