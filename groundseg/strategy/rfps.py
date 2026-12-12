"""Sealed reverse-auction RFP evaluation and multi-company consortium proposal builders.

Follows `spacerace-docs/actions.md` §4.6–4.7:
  * RFP bids are sealed in [35%, 100%] of ceiling payout, submitted before `bid_deadline_tick`,
    with a 10% performance bond escrowed on submission.
  * Consortium proposals require `sum(share_bps) == 10000`.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from typing import Any

from ..actions import validate_action
from ..db import GroundDB

RFP_MIN_FRAC = 0.35
RFP_MAX_FRAC = 1.00
RFP_BOND_FRAC = 0.10

CLOSED_RFP_STATUSES = frozenset({"settled", "awarded", "closed", "expired", "cancelled", "completed", "defaulted"})
CONSORTIUM_LEG_KINDS = frozenset({"commodity_delivery", "sustained_power", "relay_coverage", "body_survey"})
CONSORTIUM_SHARE_TOTAL_BPS = 10_000


@dataclass
class RfpEvaluation:
    rfp_id: str
    eligible: bool
    reasons: list[str]
    ceiling_payout: float
    min_bid: float
    max_bid: float
    recommended_ask_payout: float
    estimated_cost_usd: float
    expected_profit_usd: float
    expected_margin: float
    performance_bond_usd: float
    bond_affordable: bool
    ticks_remaining: int | None
    bid_count: int
    action: dict[str, Any] | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _infer_current_tick(db: GroundDB, fallback: int | None = None) -> int | None:
    row = db.conn.execute(
        "SELECT tick FROM telemetry_pulses ORDER BY tick DESC, seq DESC LIMIT 1"
    ).fetchone()
    if row and row[0] is not None:
        return int(row[0])
    row = db.conn.execute(
        "SELECT tick FROM state_snapshots ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row and row[0] is not None:
        return int(row[0])
    return fallback


def list_open_rfps(db: GroundDB, current_tick: int | None = None) -> list[dict[str, Any]]:
    """Return open sealed-bid RFPs from the latest `rfps` market snapshot."""
    row = db.conn.execute(
        "SELECT tick, data FROM market_snapshots WHERE kind='rfps' ORDER BY tick DESC LIMIT 1"
    ).fetchone()
    if not row:
        return []
    snap_tick = int(row[0])
    snap = json.loads(row[1])
    if isinstance(snap, list):
        raw_rfps = snap
    elif isinstance(snap, dict):
        raw_rfps = snap.get("rfps") if snap.get("rfps") is not None else (snap.get("open_rfps") or [])
    else:
        return []

    now_tick = current_tick if current_tick is not None else _infer_current_tick(db, fallback=snap_tick)

    out: list[dict[str, Any]] = []
    for r in raw_rfps:
        if not isinstance(r, dict):
            continue
        status = str(r.get("status") or "open").strip().lower()
        if status in CLOSED_RFP_STATUSES:
            continue
        deadline = r.get("bid_deadline_tick", r.get("deadline_tick"))
        if deadline is not None and now_tick is not None and int(now_tick) >= int(deadline):
            continue
        item = dict(r)
        if "rfp_id" not in item and "id" in item:
            item["rfp_id"] = item["id"]
        if deadline is not None and now_tick is not None:
            item["ticks_remaining"] = int(deadline) - int(now_tick)
        out.append(item)

    out.sort(
        key=lambda x: (
            int(x.get("bid_deadline_tick", x.get("deadline_tick", 10**9))),
            -float(x.get("ceiling_payout", x.get("max_payout", x.get("payout_ceiling", 0.0))) or 0.0),
        )
    )
    return out


def evaluate_rfp(
    rfp: dict[str, Any],
    estimated_cost_usd: float,
    current_tick: int,
    available_cash: float,
    target_margin: float = 0.25,
) -> RfpEvaluation:
    """Evaluate an RFP for profitability, deadline, and 10% bond affordability.

    Recommends a competitive `ask_payout` clamped to `[0.35 * ceiling, 1.00 * ceiling]`,
    shading down slightly as `bid_count` increases, and returns a validated `submit_rfp_bid`
    action when eligible.
    """
    if estimated_cost_usd < 0 or not math.isfinite(estimated_cost_usd):
        raise ValueError(f"estimated_cost_usd must be non-negative and finite, got {estimated_cost_usd}")
    if available_cash < 0 or not math.isfinite(available_cash):
        raise ValueError(f"available_cash must be non-negative and finite, got {available_cash}")
    if target_margin < 0 or not math.isfinite(target_margin):
        raise ValueError(f"target_margin must be non-negative and finite, got {target_margin}")

    rfp_id = str(rfp.get("id") or rfp.get("rfp_id") or "")
    ceiling = float(
        rfp.get("ceiling_payout")
        or rfp.get("max_payout")
        or rfp.get("payout_ceiling")
        or rfp.get("ceiling_usd")
        or rfp.get("payout")
        or 0.0
    )
    deadline_raw = rfp.get("bid_deadline_tick", rfp.get("deadline_tick"))
    ticks_remaining = (int(deadline_raw) - int(current_tick)) if deadline_raw is not None else None
    bid_count = max(0, int(rfp.get("bid_count") or 0))
    status = str(rfp.get("status") or "open").strip().lower()

    min_bid = round(RFP_MIN_FRAC * ceiling, 2)
    max_bid = round(RFP_MAX_FRAC * ceiling, 2)

    reasons: list[str] = []
    if not rfp_id:
        reasons.append("missing rfp_id")
    if status in CLOSED_RFP_STATUSES:
        reasons.append(f"rfp status is {status!r}")
    if ceiling <= 0:
        reasons.append("non-positive ceiling payout")
    if ticks_remaining is not None and ticks_remaining <= 0:
        reasons.append(f"bid deadline passed (ticks_remaining={ticks_remaining})")
    if rfp.get("my_bid") is not None:
        reasons.append("already submitted a bid for this RFP")

    # Competitive shading: fewer rival bids -> bid closer to ceiling; more bids -> shade toward cost*(1+margin).
    floor_bid = float(estimated_cost_usd) * (1.0 + float(target_margin))
    competition_factor = max(0.65, 0.96 - 0.04 * bid_count)
    competitive_ask = ceiling * competition_factor
    raw_ask = max(floor_bid, competitive_ask)
    recommended = round(max(min_bid, min(max_bid, raw_ask)), 2) if ceiling > 0 else 0.0

    expected_profit = round(recommended - float(estimated_cost_usd), 2)
    expected_margin = (expected_profit / float(estimated_cost_usd)) if estimated_cost_usd > 0 else (
        1.0 if expected_profit > 0 else 0.0
    )
    bond = round(RFP_BOND_FRAC * recommended, 2)
    bond_affordable = float(available_cash) >= bond and ceiling > 0

    if ceiling > 0 and expected_profit <= 0:
        reasons.append(f"unprofitable at ceiling (ask={recommended:.2f} <= cost={estimated_cost_usd:.2f})")
    elif ceiling > 0 and recommended < floor_bid - 1e-6:
        reasons.append(
            f"below target margin ({expected_margin:.1%} < {target_margin:.1%}; ceiling capped at {ceiling:.2f})"
        )
    if not bond_affordable:
        reasons.append(f"insufficient cash for 10% bond ({available_cash:.2f} < {bond:.2f})")

    eligible = len(reasons) == 0
    action: dict[str, Any] | None = None
    if eligible:
        action = {
            "kind": "submit_rfp_bid",
            "rfp_id": rfp_id,
            "ask_payout": recommended,
        }
        errs = validate_action(action)
        if errs:
            reasons.extend(errs)
            eligible = False
            action = None

    return RfpEvaluation(
        rfp_id=rfp_id,
        eligible=eligible,
        reasons=reasons,
        ceiling_payout=round(ceiling, 2),
        min_bid=min_bid,
        max_bid=max_bid,
        recommended_ask_payout=recommended,
        estimated_cost_usd=round(float(estimated_cost_usd), 2),
        expected_profit_usd=expected_profit,
        expected_margin=round(expected_margin, 4),
        performance_bond_usd=bond,
        bond_affordable=bond_affordable,
        ticks_remaining=ticks_remaining,
        bid_count=bid_count,
        action=action,
    )


def build_consortium_proposal(
    title: str,
    legs: list[dict[str, Any]],
    target_rfp_id: str | None = None,
    sponsor_bounty: float = 0.0,
    duration_ticks: int = 1200,
) -> dict[str, Any]:
    """Build and validate a `propose_consortium` action with `sum(share_bps) == 10000`."""
    if not title or not str(title).strip():
        raise ValueError("title must be non-empty")
    if not legs:
        raise ValueError("legs must contain at least one ConsortiumLegSpec")
    if sponsor_bounty < 0 or not math.isfinite(sponsor_bounty):
        raise ValueError(f"sponsor_bounty must be non-negative and finite, got {sponsor_bounty}")
    if int(duration_ticks) <= 0:
        raise ValueError(f"duration_ticks must be positive, got {duration_ticks}")

    normalized_legs: list[dict[str, Any]] = []
    total_bps = 0
    for idx, leg in enumerate(legs):
        if not isinstance(leg, dict):
            raise ValueError(f"leg[{idx}] must be a dict")
        kind = leg.get("kind")
        if kind not in CONSORTIUM_LEG_KINDS:
            raise ValueError(f"leg[{idx}].kind={kind!r} not in {sorted(CONSORTIUM_LEG_KINDS)}")
        node_id = leg.get("node_id")
        if not node_id:
            raise ValueError(f"leg[{idx}] missing node_id")
        desc = leg.get("description")
        if not desc:
            raise ValueError(f"leg[{idx}] missing description")
        share_bps = leg.get("share_bps")
        if isinstance(share_bps, bool) or not isinstance(share_bps, int) or share_bps <= 0:
            raise ValueError(f"leg[{idx}].share_bps must be a positive integer, got {share_bps!r}")
        total_bps += share_bps
        normalized_legs.append(
            {
                "description": str(desc),
                "kind": str(kind),
                "node_id": str(node_id),
                "commodity": leg.get("commodity"),
                "quantity": float(leg["quantity"]) if leg.get("quantity") is not None else None,
                "min_kw": float(leg["min_kw"]) if leg.get("min_kw") is not None else None,
                "min_bandwidth": float(leg["min_bandwidth"]) if leg.get("min_bandwidth") is not None else None,
                "sustain_ticks": int(leg["sustain_ticks"]) if leg.get("sustain_ticks") is not None else None,
                "share_bps": share_bps,
                "assigned_company_id": leg.get("assigned_company_id"),
            }
        )

    if total_bps != CONSORTIUM_SHARE_TOTAL_BPS:
        raise ValueError(f"sum(share_bps) must equal {CONSORTIUM_SHARE_TOTAL_BPS}, got {total_bps}")

    action: dict[str, Any] = {
        "kind": "propose_consortium",
        "title": str(title).strip(),
        "legs": normalized_legs,
        "sponsor_bounty": round(float(sponsor_bounty), 2),
        "duration_ticks": int(duration_ticks),
    }
    if target_rfp_id is not None:
        action["target_rfp_id"] = str(target_rfp_id)

    errs = validate_action(action)
    if errs:
        raise ValueError(f"invalid propose_consortium: {'; '.join(errs)}")
    return action
