"""Read-only rival and consortium intelligence from the ground segment's SQLite cache.

Run with `python -m groundseg.strategy.intel --db PATH [--json]`. Candidate actions
are individual review drafts. This module has no dispatch, messaging or approval
path. Any subsequent execution must use Dispatcher and its human ApprovalGate.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Any

from .. import actions as A
from ..approval import classify_action
from ..config import ROOT
from ..db import GroundDB
from .rfps import build_consortium_proposal

Record = dict[str, Any]
_TOKEN = re.compile(r"\bsr-[a-z0-9_-]{12,}", re.IGNORECASE)


def redact_display(value: str) -> str:
    """Mask token-shaped text in untrusted public names and message excerpts."""
    return _TOKEN.sub("[redacted]", value)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _integer(value: Any) -> int | None:
    n = _number(value)
    return int(n) if n is not None and n.is_integer() and n >= 0 else None


def _decode(data: Any, source: str, warnings: list[str]) -> Any:
    try:
        return json.loads(data)
    except (TypeError, ValueError):
        warning = f"Ignored malformed JSON from {source}."
        if warning not in warnings:
            warnings.append(warning)
        return None


def _records(data: Any, key: str | None = None) -> list[Record]:
    """Accept endpoint lists, wrapped lists and maps keyed by record ID."""
    if key and isinstance(data, dict):
        data = data.get(key)
    if isinstance(data, dict):
        return [{"id": k, **v} for k, v in data.items() if isinstance(v, dict)]
    return [v for v in data if isinstance(v, dict)] if isinstance(data, list) else []


def _rivals(history: list[tuple[int, Any]], company_id: str | None) -> list[Record]:
    """Use actual elapsed ticks between each current rival's first and last observations."""
    rivals: dict[str, Record] = {}
    current: set[str] = set()
    for tick, snapshot in sorted(history, key=lambda item: item[0]):
        current.clear()
        for index, entry in enumerate(_records(snapshot, "leaderboard"), 1):
            score = entry.get("score") if isinstance(entry.get("score"), dict) else entry
            cid = _text(entry.get("company_id") or score.get("company_id"))
            nev = _number(score.get("net_economic_value", score.get("nev")))
            if nev is None:
                nev = _number(entry.get("net_economic_value", entry.get("nev")))
            if not cid or cid == company_id or nev is None or cid in current:
                continue
            current.add(cid)
            row = rivals.setdefault(cid, {"company_id": cid, "first_tick": tick, "first_nev": nev, "samples": 0})
            row.update(
                name=redact_display(_text(score.get("name") or entry.get("name"))) or None,
                rank=_integer(entry.get("rank")) or index,
                nev=nev, last_tick=tick, samples=row["samples"] + 1,
            )
    result = [r for r in rivals.values() if r["company_id"] in current]
    for row in result:
        dt = row["last_tick"] - row["first_tick"]
        delta = _number(row["nev"] - row["first_nev"]) if dt else None
        row["nev_delta"] = delta
        row["nev_per_tick"] = delta / dt if delta is not None else None
    return sorted(result, key=lambda r: (
        r["nev_per_tick"] is None, -(r["nev_per_tick"] or 0), r["rank"], r["company_id"]
    ))


def _deadline(*items: Record) -> int | None:
    """Treat an unreadable deadline as closed so it cannot produce a draft."""
    fields = ("deadline_tick", "expires_tick", "expiry_tick", "claim_deadline_tick", "bid_deadline_tick")
    return min((_integer(item[k]) or 0 for item in items for k in fields if item.get(k) is not None), default=None)


def _available(item: Record, now: int, states: set[str]) -> bool:
    status = item.get("status") or item.get("state")
    if status is not None and _text(status).lower() not in states:
        return False
    if any(item.get(k, True) is not True for k in ("active", "available", "public_access")):
        return False
    deadline = _deadline(item)
    if deadline is not None and deadline <= now:
        return False
    if item.get("release_tick") is not None:
        release = _integer(item["release_tick"])
        if release is None or release > now:
            return False
    return True


_TARIFF_FIELDS = {
    "relay_price_per_cmd": ("relay", "command"),
    "pad_fee_per_landing": ("pad", "landing"),
    "launch_fee_usd": ("pad", "launch"),
    "dish_peering_fee_usd": ("dish", "peering"),
    "shipyard_fee_per_t": ("shipyard", "tonne"),
}


def _offers(rfps: Record, listings: Any, company_id: str | None, now: int) -> tuple[list[Record], list[Record]]:
    """Compare like-for-like local tariffs. General P2P offers are separate from leases."""
    cheapest: dict[tuple, Record] = {}
    services = []

    def quote(provider: Record, kind: str, unit: str, amount: Any, commodity: str | None = None) -> None:
        price = _number(amount)
        if price is None or price < 0:
            return
        key = (kind, unit, commodity or "", provider["node_id"])
        old = cheapest.get(key)
        if old is None or (price, provider["company_id"], provider["asset_id"] or "") < (
            old["price_usd"], old["company_id"], old["asset_id"] or ""
        ):
            cheapest[key] = {**provider, "kind": kind, "unit": unit, "price_usd": price, "commodity": commodity}

    for source, rows in (
        ("public_utilities", _records(rfps, "public_utilities")),
        ("p2p_listings", _records(listings, "listings")),
    ):
        for item in rows:
            cid = _text(item.get("company_id") or item.get("owner_company_id")
                        or item.get("provider_company_id") or item.get("provider_id"))
            node = _text(item.get("node_id") or item.get("spaceport_id"))
            if not cid or cid == company_id or not node or not _available(item, now, {"active", "open", "listed"}):
                continue
            provider = {
                "company_id": cid, "name": redact_display(_text(item.get("company_name"))) or None,
                "node_id": node, "source": source,
                "asset_id": _text(item.get("assembly_id") or item.get("spaceport_id") or item.get("id")) or None,
            }
            if source == "p2p_listings":
                kind = _text(item.get("service_kind"))
                price, capacity = _number(item.get("unit_price")), _number(item.get("capacity"))
                if not kind or price is None or price < 0:
                    continue
                if item.get("capacity") is not None and (capacity is None or capacity <= 0):
                    continue
                commodity = _text(item.get("commodity") or item.get("propellant")) or None
                services.append({
                    **provider, "service_kind": kind, "commodity": commodity,
                    "destination_node": _text(item.get("destination_node")) or None,
                    "unit_price": price, "capacity": capacity,
                })
                if kind == "depot_fuel":
                    # A listing does not guarantee a particular fuel or a per-tonne rate.
                    quote(provider, "depot", _text(item.get("unit")) or "listing unit", price, commodity)
                continue
            tariff = item.get("tariff", item.get("utility_tariff", item))
            if not isinstance(tariff, dict) or tariff.get("public_access", True) is not True:
                continue
            for field, (kind, unit) in _TARIFF_FIELDS.items():
                if kind != "dish" or item.get("has_ground_dish") is not False:
                    quote(provider, kind, unit, tariff.get(field))
            fuel = tariff.get("depot_price_per_t")
            if isinstance(fuel, dict):
                for commodity, price in fuel.items():
                    if _text(commodity):
                        quote(provider, "depot", "tonne", price, commodity)

    # The first result for each unit and commodity is the cheapest across all nodes.
    utilities = sorted(cheapest.values(), key=lambda u: (
        u["kind"], u["unit"], u["commodity"] or "", u["price_usd"], u["node_id"]
    ))
    minima = {}
    for u in utilities:
        group = (u["kind"], u["unit"], u["commodity"])
        u["global_low"] = u["price_usd"] == minima.setdefault(group, u["price_usd"])
    return utilities, sorted(services, key=lambda x: (x["service_kind"], x["node_id"], x["unit_price"]))


def _draft(action: Record) -> Record:
    """Keep approval requirements next to each schema-checked preview."""
    errors = A.validate_batch([action])
    if errors:
        raise ValueError(", ".join(errors))
    scopes, _ = classify_action(action)
    return {"action": action, "approval_scopes": sorted(scopes), "draft_only": True}


def _requirements(item: Record) -> Record:
    """Surface concrete obligations even when there is too little evidence for an action."""
    fields = {
        "commodity": _text(item.get("commodity")) or None,
        "quantity": _number(item.get("quantity")),
        "min_kw": _number(item.get("min_kw")),
        "min_bandwidth": _number(item.get("min_bandwidth")),
        "sustain_ticks": _integer(item.get("sustain_ticks")),
        "min_nodes_surveyed": _integer(item.get("min_nodes_surveyed")),
    }
    return {k: v for k, v in fields.items() if v is not None}


def _claims(consortiums: list[Record], company_id: str | None, now: int) -> list[Record]:
    claims = []
    for consortium in consortiums:
        cid = _text(consortium.get("id") or consortium.get("consortium_id"))
        legs = consortium.get("legs")
        if not cid or not isinstance(legs, list):
            continue
        for index, raw in enumerate(legs):
            if not isinstance(raw, dict) or not raw:
                continue
            leg = {**raw["spec"], **raw} if isinstance(raw.get("spec"), dict) else raw
            if not _available(leg, now, {"open", "unclaimed", "available", "assigned"}):
                continue
            if any(leg.get(k) for k in ("claimed", "claimed_by", "claimed_by_company_id", "claimant_id",
                                         "claimed_company_id", "claimant_company_id", "completed", "fulfilled")):
                continue
            if any(leg.get(k) is not None for k in ("claimed_tick", "completed_tick", "fulfilled_tick")):
                continue
            assigned = leg.get("assigned_company_id")
            if assigned is not None and assigned != company_id:
                continue
            status = _text(leg.get("status") or leg.get("state")).lower()
            if (status == "assigned" and not assigned) or not (status or leg.get("kind") or leg.get("description")):
                continue
            leg_index = _integer(leg.get("leg_index", index))
            if leg_index is None:
                continue
            claims.append({
                "consortium_id": cid, "title": redact_display(_text(consortium.get("title"))),
                "leg_index": leg_index, "assigned_company_id": assigned or None,
                "node_id": _text(leg.get("node_id")) or None, "kind": _text(leg.get("kind")),
                "description": redact_display(_text(leg.get("description"))), "share_bps": _integer(leg.get("share_bps")),
                "deadline_tick": _deadline(leg, consortium), "requirements": _requirements(leg),
                **_draft(A.claim_consortium_leg(cid, leg_index)),
            })
    return sorted(claims, key=lambda c: (c["deadline_tick"] or math.inf, c["consortium_id"], c["leg_index"]))


@lru_cache(maxsize=1)
def _node_bodies() -> dict[str, str]:
    catalog = json.loads((ROOT / "spacerace-docs" / "catalog.json").read_text())
    return {n["id"]: n["body_id"] for n in catalog["nodes"]}


def _proposals(
    rfps: list[Record], consortiums: list[Record], services: list[Record], company_id: str | None, now: int,
) -> list[Record]:
    """Flag opportunities beyond Earth orbit. Never divide an SLA into weaker promises."""
    targeted = {_text(c.get("target_rfp_id")) for c in consortiums}
    result = []
    for rfp in rfps:
        rid = _text(rfp.get("id") or rfp.get("rfp_id"))
        node = _text(rfp.get("target_node") or rfp.get("node_id"))
        if not rid or rid in targeted or not node or rfp.get("my_bid") is not None:
            continue
        if not _available(rfp, now, {"open", "bidding", "active"}) or rfp.get("winners") or rfp.get("awarded_bidders"):
            continue
        body = _node_bodies().get(node) or _text(rfp.get("body_id"))
        if not body or body == "earth":
            continue
        title = redact_display(_text(rfp.get("title"))) or rid
        kind = _text(rfp.get("kind"))
        if kind == "comms_coverage":
            kind = "relay_coverage"
        commodity = _text(rfp.get("commodity"))
        partner_services = {
            "commodity_delivery": {"commodity_supply", "haulage"},
            "sustained_power": {"power_supply", "survey_intel"},
            "relay_coverage": {"survey_intel"},
            "body_survey": {"survey_intel"},
        }.get(kind, set())
        candidates = [
            s for s in services
            if (s["destination_node"] or s["node_id"]) == node
            and s["service_kind"] in partner_services
            and (not s["commodity"] or not commodity or s["commodity"] == commodity)
        ]
        deadline = _integer(rfp.get("deadline_tick"))
        bid_deadline = _integer(rfp.get("bid_deadline_tick"))
        proposal = {
            "rfp_id": rid, "title": title, "node_id": node, "kind": kind,
            "bid_deadline_tick": bid_deadline, "deadline_tick": deadline, "requirements": _requirements(rfp),
            "partner_candidates": sorted({s["company_id"] for s in candidates}),
            "action": None, "draft_only": True,
            "recommendation": "Draft only. Confirm partner terms and a second leg before proposing.",
        }
        legs = []
        quantity = _number(rfp.get("quantity"))
        if kind == "commodity_delivery" and commodity and quantity and quantity > 0:
            # A negotiation starting point, never a reported or agreed payout split.
            legs = [
                A.consortium_leg(f"Deliver {quantity / 2:g} t {commodity} to {node}", kind, 5000,
                                 node_id=node, commodity=commodity, quantity=quantity / 2, assigned_company_id=party)
                for party in (company_id, None)
            ]
            proposal["recommendation"] = "Draft only. Negotiate a 50/50 split of tonnage and payout with a partner."
        elif kind in {"relay_coverage", "sustained_power"}:
            field = "min_kw" if kind == "sustained_power" else "min_bandwidth"
            threshold, duration = _number(rfp.get(field)), _integer(rfp.get("sustain_ticks"))
            survey = next((s for s in candidates if s["service_kind"] == "survey_intel"), None)
            if deadline and duration and deadline - (bid_deadline or now) < duration:
                proposal["recommendation"] = "Draft only. The service period does not fit after the bid deadline."
            elif survey and threshold and threshold > 0 and duration:
                legs = [
                    A.consortium_leg(title, kind, 5000, node_id=node, sustain_ticks=duration,
                                     assigned_company_id=company_id, **{field: threshold}),
                    A.consortium_leg(f"Survey {node}", "body_survey", 5000, node_id=node),
                ]
                proposal["recommendation"] = (
                    "Draft only. Verify the survey provider can perform an additional survey leg. "
                    "Negotiate the suggested 50/50 payout split."
                )
        if legs and company_id:
            try:
                duration_ticks = deadline - now if deadline else max(1200, _integer(rfp.get("sustain_ticks")) or 0)
                action = build_consortium_proposal(
                    title, legs, target_rfp_id=rid, duration_ticks=duration_ticks,
                )
            except ValueError:
                proposal["recommendation"] = "Draft only. Check the RFP terms against the local action schema."
            else:
                proposal.update(_draft(action))
        result.append(proposal)
    return sorted(result, key=lambda p: (p["bid_deadline_tick"] or math.inf, p["rfp_id"]))


def _excerpt(value: Any, limit: int = 180) -> str:
    text = " ".join(redact_display(_text(value)).split())
    text = "".join(ch for ch in text if ch.isprintable())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _alert(message: Record, source: str) -> Record:
    topic, summary = _excerpt(message.get("topic"), 70), _excerpt(message.get("body"))
    content = (topic + " " + summary).lower()
    for category, terms, advice in (
        ("consortium", ("consortium", "partner", "rfp", "leg "), "Check deadlines, assignments and payout shares."),
        ("contract", ("contract", "escrow", "proposal"), "Verify parties, payment and delivery terms in contracts."),
        ("utility", ("relay", "pad ", "dish", "shipyard", "depot"), "Compare the advertised fee with local tariffs."),
        ("trade", ("sell", "buy", "supply", "haul", "offer", "fuel"), "Check node, capacity and unit price in listings."),
    ):
        if any(term in content for term in terms):
            break
    else:
        category, advice = "general", "Review the message before considering a reply."
    return {
        "source": source, "id": _text(message.get("id")), "tick": _integer(message.get("tick")),
        "sender_id": _text(message.get("sender_id")), "topic": topic, "summary": summary,
        "category": category, "recommendation": f"Draft only. {advice}", "draft_only": True,
    }


def _contract(item: Record, company_id: str | None, now: int) -> Record:
    proposer, counterparty = _text(item.get("proposer_id")), _text(item.get("counterparty_id"))
    terms = item.get("terms") if isinstance(item.get("terms"), dict) else {}
    status = _text(item.get("status")).lower()
    direction = "incoming" if company_id == counterparty else "outgoing" if company_id == proposer else "unknown"
    deadline = _integer(item.get("deadline_tick", item.get("expires_tick")))
    advice = "Review obligations and latest settlement status."
    if deadline is not None and deadline <= now:
        advice = "Deadline reached. Check the latest settlement status."
    elif status == "proposed" and direction == "incoming":
        advice = "Check escrow, delivery capability and the deadline before considering acceptance."
    elif status == "proposed" and direction == "outgoing":
        advice = "Monitor the counterparty's response and escrow expiry."
    return {
        "contract_id": _text(item.get("id") or item.get("contract_id")), "status": status,
        "proposer_id": proposer or None, "counterparty_id": counterparty or None, "direction": direction,
        "kind": _text(terms.get("kind")), "payment_usd": _number(item.get("payment")), "requirements": _requirements(terms),
        "node_id": _text(terms.get("node_id") or terms.get("to_node")) or None,
        "deadline_tick": deadline, "updated_tick": _integer(item.get("updated_tick")),
        "recommendation": f"Draft only. {advice}",
    }


def build_intel_report(
    db: GroundDB | sqlite3.Connection, *, company_id: str | None = None, current_tick: int | None = None,
    history_limit: int = 50, alert_limit: int = 20,
) -> Record:
    """Read cached observations only. All rates are USD per simulation tick.

    The latest board determines membership. Repeated observations of the same
    server tick count once. An explicit current_tick acts as an as-of cutoff.
    """
    if history_limit < 1 or alert_limit < 0 or (current_tick is not None and current_tick < 0):
        raise ValueError("history_limit must be positive and alert_limit and current_tick non-negative")
    conn = db.conn if isinstance(db, GroundDB) else db
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    warnings = [
        f"No local {table} table." for table in ("market_snapshots", "comms", "dms", "p2p_contracts")
        if table not in tables
    ]
    company_id = _text(company_id)
    hello_tick = None
    if "meta" in tables:
        meta = {k: _decode(v, f"meta.{k}", warnings) for k, v in conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('company_id','last_hello')"
        )}
        hello = meta.get("last_hello") if isinstance(meta.get("last_hello"), dict) else {}
        hello_tick = _integer(hello.get("current_tick"))
        company_id = company_id or _text(meta.get("company_id")) or _text(hello.get("company_id"))
    if not company_id and "state_snapshots" in tables:
        row = conn.execute(
            "SELECT data FROM state_snapshots WHERE (? IS NULL OR tick<=?) ORDER BY tick DESC LIMIT 1",
            (current_tick, current_tick),
        ).fetchone()
        snap = _decode(row[0], "state_snapshots", warnings) if row else None
        if isinstance(snap, dict):
            company = snap.get("company") if isinstance(snap.get("company"), dict) else {}
            score = snap.get("score") if isinstance(snap.get("score"), dict) else {}
            company_id = _text(snap.get("company_id") or company.get("id") or score.get("company_id"))
    if not company_id:
        company_id = None
        warnings.append("Company ID unknown. Results may include our company. Use --company-id to filter it.")

    source_ticks = {}

    def snapshots(kind: str, limit: int = 1) -> list[tuple[int, Any]]:
        if "market_snapshots" not in tables:
            return []
        rows = conn.execute(
            "SELECT tick, data FROM market_snapshots WHERE kind=? AND (? IS NULL OR tick<=?) "
            "ORDER BY tick DESC LIMIT ?", (kind, current_tick, current_tick, limit),
        )
        observations: dict[int, Any] = {}
        for stored_tick, data in rows:
            payload = _decode(data, kind, warnings)
            if not isinstance(payload, (dict, list)):
                continue
            tick = _integer(payload.get("tick")) if isinstance(payload, dict) else None
            tick = _integer(stored_tick) if tick is None else tick
            if tick is not None and (current_tick is None or tick <= current_tick):
                observations.setdefault(tick, payload)
        if observations:
            source_ticks[kind] = max(observations)
        elif kind in {"leaderboard", "rfps", "p2p_listings"}:
            warnings.append(f"No usable {kind} snapshot.")
        return list(observations.items())

    def latest(kind: str) -> Any:
        rows = snapshots(kind)
        return rows[0][1] if rows else {}

    history = snapshots("leaderboard", history_limit)
    rfps, listings = latest("rfps"), latest("p2p_listings")
    if isinstance(rfps, list):
        rfps = {"rfps": rfps}
    if current_tick is None:
        ticks = list(source_ticks.values())
        if hello_tick is not None:
            ticks.append(hello_tick)
        for table in ("telemetry_pulses", "state_snapshots", "market_snapshots", "dms", "comms", "p2p_contracts"):
            if table in tables:
                column = "updated_tick" if table == "p2p_contracts" else "tick"
                value = _integer(conn.execute(f"SELECT MAX({column}) FROM {table}").fetchone()[0])
                if value is not None:
                    ticks.append(value)
        current_tick = max(ticks, default=None)
    now = current_tick or 0
    utilities, services = _offers(rfps, listings, company_id, now)
    consortiums = [
        c for c in _records(rfps, "consortiums")
        if _available(c, now, {"open", "active", "forming", "recruiting", "proposed", "pending"})
    ]
    open_rfps = _records(rfps.get("rfps", rfps.get("open_rfps")))

    alerts = []
    for table, source in (("dms", "dm"), ("comms", "comms")):
        if table not in tables:
            continue
        sql = f"SELECT id, tick, sender_id, topic, body FROM {table} WHERE sender_id IS NOT ? AND (tick<=? OR tick IS NULL)"
        params: list[Any] = [company_id, now]
        if table == "dms" and company_id:
            sql += " AND (recipient_id IS NULL OR recipient_id=?)"
            params.append(company_id)
        rows = conn.execute(sql + " ORDER BY tick DESC, id LIMIT ?", (*params, alert_limit))
        for row in rows:
            alerts.append(_alert(dict(zip(("id", "tick", "sender_id", "topic", "body"), row)), source))
    if alert_limit and not any(a["source"] == "comms" for a in alerts):
        public = latest("comms")
        for message in _records(public, "comms" if isinstance(public, dict) and "comms" in public else "messages"):
            if message.get("sender_id") != company_id and (_integer(message.get("tick")) or 0) <= now:
                alerts.append(_alert(message, "comms"))
    alerts.sort(key=lambda a: (-(a["tick"] or 0), a["source"] != "dm", a["id"]))

    contracts = []
    if "p2p_contracts" in tables:
        rows = conn.execute(
            "SELECT id, status, updated_tick, data FROM p2p_contracts "
            "WHERE updated_tick<=? OR updated_tick IS NULL ORDER BY updated_tick DESC, id", (now,),
        )
        for cid, status, tick, data in rows:
            item = _decode(data, "p2p_contracts", warnings)
            if isinstance(item, dict):
                item.update(id=cid, status=status or item.get("status"), updated_tick=tick)
                contracts.append(_contract(item, company_id, now))
    if not contracts:
        cached = latest("p2p_contracts")
        if isinstance(cached, dict):
            cached = cached.get("contracts", cached.get("p2p_contracts", cached))
        for item in _records(cached):
            if item.get("id") or item.get("contract_id"):
                contracts.append(_contract(item, company_id, now))

    return {
        "tick": current_tick, "company_id": company_id, "dry_run": True, "source_ticks": source_ticks,
        "rivals": _rivals(history, company_id), "cheapest_utilities": utilities, "service_listings": services,
        "claimable_legs": _claims(consortiums, company_id, now),
        "proposals": _proposals(open_rfps, consortiums, services, company_id, now),
        "alerts": alerts[:alert_limit], "contracts": contracts, "warnings": warnings,
    }


def format_intel_text(report: Record) -> str:
    """Compact operator view. The JSON format includes the complete review drafts."""
    lines = [
        f"Rival intelligence | tick {report['tick']} | company {report['company_id'] or 'unknown'}",
        "Dry run only. Consortium actions require human approval. No messages sent.",
    ]
    lines.extend(f"Warning — {warning}" for warning in report["warnings"])
    lines.append(f"Rivals by NEV growth ({len(report['rivals'])})")
    for rival in report["rivals"]:
        rate = rival["nev_per_tick"]
        growth = f"{rate:+,.2f} USD/tick" if rate is not None else "one observation"
        lines.append(f"  #{rival['rank']} {rival['name'] or rival['company_id']}  ${rival['nev']:,.2f}  {growth}")
    lines.append(f"Lowest local tariffs ({len(report['cheapest_utilities'])})")
    for u in report["cheapest_utilities"]:
        lines.append(f"  {u['node_id']}  {u['kind']} {u['commodity'] or ''}  "
                     f"${u['price_usd']:,.6g}/{u['unit']}  {u['company_id']}  {u['asset_id'] or ''}"
                     f"{'  (global low)' if u['global_low'] else ''}")
    lines.append(f"Open legs ({len(report['claimable_legs'])})")
    for leg in report["claimable_legs"]:
        details = f"  {leg['share_bps']} bps" if leg["share_bps"] is not None else ""
        if leg["deadline_tick"] is not None:
            details += f"  due {leg['deadline_tick']}"
        lines.append(f"  {leg['consortium_id']} leg {leg['leg_index']}  {leg['description']}{details}")
    lines.append(f"Deep-space RFPs ({len(report['proposals'])})")
    for p in report["proposals"]:
        partners = ", ".join(p["partner_candidates"]) or "open"
        bid = f"  bid by {p['bid_deadline_tick']}" if p["bid_deadline_tick"] is not None else ""
        lines.append(f"  {p['rfp_id']}  {p['node_id']}  {p['title']}{bid}  Partners — {partners}  {p['recommendation']}")
    lines.append(f"Contracts ({len(report['contracts'])})")
    for c in report["contracts"]:
        lines.append(f"  {c['contract_id']}  {c['direction']}  {c['status']}  {c['recommendation']}")
    lines.append(f"Incoming messages ({len(report['alerts'])})")
    for a in report["alerts"]:
        lines.append(f"  {a['tick']}  {a['source']}  {a['sender_id']}  {a['topic']}  {a['summary']}  {a['recommendation']}")
    return "\n".join(("  " if line.startswith("  ") else "") + _excerpt(line, 500) for line in lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only rival and consortium intelligence from local SQLite.")
    parser.add_argument("--db", type=Path, help="Read-only SQLite path (defaults to SPACERACE_DB)")
    parser.add_argument("--company-id", help="Our company ID, otherwise inferred from SQLite")
    parser.add_argument("--current-tick", type=int, help="Evaluate cached observations up to this tick")
    parser.add_argument("--history-limit", type=int, default=50)
    parser.add_argument("--alert-limit", type=int, default=20)
    parser.add_argument("--dry-run", action="store_true", help="Read-only preview (always enabled)")
    parser.add_argument("--json", action="store_true", help="Include all fields and schema-checked drafts")
    args = parser.parse_args(argv)
    path = (args.db or Path(os.environ.get("SPACERACE_DB") or ROOT / "data/groundseg.sqlite3")).expanduser().resolve()
    missing_default = args.db is None and not path.exists()
    try:
        uri = ":memory:" if missing_default else f"{path.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            report = build_intel_report(
                conn, company_id=args.company_id, current_tick=args.current_tick,
                history_limit=args.history_limit, alert_limit=args.alert_limit,
            )
        if missing_default:
            report["warnings"] = [f"No local database at {path}. Use --db to select a cached SQLite file."]
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(f"Could not read {path} — {exc}")
    print(json.dumps(report, indent=2, allow_nan=False) if args.json else format_intel_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
