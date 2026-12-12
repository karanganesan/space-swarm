#!/usr/bin/env python3
"""P2P Revenue & Top-6 Climb Builder for Space Race v18.4.

Strictly dry-run (`--dry-run`, read-only SQLite `file:...?mode=ro`) by default.
In `--live --i-understand-live` mode, routes 100% of mutations through
`groundseg.daemon.control.Dispatcher` + Navasini/Karan's `ApprovalGate` —
NEVER calls `SpaceRaceClient` directly and NEVER bypasses human approval.

Capabilities:
  1. Lists & safely accepts profitable incoming `p2p_contracts` (`software_license`
     for `gnc-38384`, `gnc-41202`, `edge-42053`, `blueprint_license`, and deliverable
     `commodity_delivery` where we hold on-node stock).
  2. Plans `$0`-cost targeted `send_comms` DMs offering our 11/11 Ascent + 7/7 Booster
     + LEO Guardian `$25k` bundle to active teams with `booster_recovered_count == 0`,
     and surfaces high-value incoming buyer DMs (e.g. Banjo shipyard blueprint inquiry).
  3. Checks `leo_return` orderbook & `p2p_listings` for `avionics` and `structural_parts`
     sellers to finish repairing `asm-41250`, `asm-41261`, and `asm-41281` (`53% -> 100%`).
  4. Computes highest-ROI legal NEV plays for the remaining ~1,100 ticks given live cash,
     debt, and macro curve saturation (`beamed_energy`, `orbital_compute`, `zero_g_manufacturing`).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg import actions as A
from groundseg.approval import ApprovalGate
from groundseg.daemon.control import Dispatcher, load_catalog
from groundseg.db import GroundDB
from groundseg.strategy.revenue import CREDIT_INTEREST_PER_TICK

FEATURED_PROGRAMS: dict[str, dict[str, Any]] = {
    "gnc-38384": {"label": "11/11 Ascent GNC", "min_price_usd": 8_000.0},
    "gnc-41202": {"label": "7/7 Booster Landing GNC", "min_price_usd": 7_500.0},
    "edge-42053": {"label": "LEO Thermal-Safe FDIR Guardian", "min_price_usd": 5_000.0},
}

FEATURED_BLUEPRINTS: dict[str, dict[str, Any]] = {
    "bp-42652": {"label": "albion-leo-hybrid-122", "min_price_usd": 3_900.0},
    "bp-39366": {"label": "albion-leo-shipyard", "min_price_usd": 25_000.0},
    "bp-41677": {"label": "albion-heavy-mk1", "min_price_usd": 12_000.0},
}

# Banjo (co-36927) explicitly withdrew at t4598 — never message or pitch again
DO_NOT_CONTACT_COMPANIES: frozenset[str] = frozenset({"co-36927"})
WITHDRAWAL_MARKERS: tuple[str, ...] = ("withdraw", "disregard", "no contract will be proposed", "do not contact")

TARGET_REPAIR_SATS = ("asm-41250", "asm-41261", "asm-41281")
AVIONICS_PER_SAT_T = 0.17
PARTS_TOTAL_NEEDED_T = 0.95
BUNDLE_PRICE_USD = 25_000.0


def open_readonly_db(db_path: Path | str) -> sqlite3.Connection:
    """Open SQLite strictly read-only (`?mode=ro`) so analysis never mutates the live DB."""
    p = Path(db_path).resolve()
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _latest_market(conn: sqlite3.Connection, kind: str) -> tuple[int | None, Any]:
    row = conn.execute(
        "SELECT tick, data FROM market_snapshots WHERE kind=? ORDER BY tick DESC LIMIT 1",
        (kind,),
    ).fetchone()
    if not row:
        return None, None
    return int(row["tick"]), json.loads(row["data"])


def _load_company_context(conn: sqlite3.Connection) -> dict[str, Any]:
    cid_row = conn.execute("SELECT value FROM meta WHERE key='company_id'").fetchone()
    company_id = json.loads(cid_row["value"]) if cid_row else None

    pulse_row = conn.execute(
        "SELECT tick, cash, credit_debt, beamed_power_revenue_usd, orbital_compute_revenue_usd "
        "FROM telemetry_pulses ORDER BY tick DESC, seq DESC LIMIT 1"
    ).fetchone()
    snap_row = conn.execute(
        "SELECT tick, data FROM state_snapshots ORDER BY id DESC LIMIT 1"
    ).fetchone()
    snap = json.loads(snap_row["data"]) if snap_row else {}
    if not company_id:
        company_id = snap.get("company_id") or (snap.get("company") or {}).get("id")

    pulse_tick = int(pulse_row["tick"]) if pulse_row else None
    snap_tick = int(snap_row["tick"]) if snap_row else None
    tick = max([t for t in (pulse_tick, snap_tick) if t is not None], default=0)

    if pulse_row and (snap_tick is None or (pulse_tick or 0) >= snap_tick):
        cash = float(pulse_row["cash"]) if pulse_row["cash"] is not None else float(snap.get("cash") or 0.0)
        debt = float(pulse_row["credit_debt"]) if pulse_row["credit_debt"] is not None else float(snap.get("credit_debt") or 0.0)
        beamed_rev = float(pulse_row["beamed_power_revenue_usd"] or 0.0)
        compute_rev = float(pulse_row["orbital_compute_revenue_usd"] or 0.0)
    else:
        cash = float(snap.get("cash") or 0.0)
        debt = float(snap.get("credit_debt") or 0.0)
        beamed_rev = float(snap.get("beamed_power_revenue_usd") or 0.0)
        compute_rev = float(snap.get("orbital_compute_revenue_usd") or 0.0)

    inventories = dict(snap.get("inventories") or (snap.get("company") or {}).get("inventories") or {})
    assemblies = dict(snap.get("assemblies") or (snap.get("company") or {}).get("assemblies") or {})
    blueprints = dict(snap.get("blueprints") or (snap.get("company") or {}).get("blueprints") or {})
    fsw = dict(snap.get("flight_software") or (snap.get("company") or {}).get("flight_software") or {})
    site_progs = dict(snap.get("site_autonomy_programs") or (snap.get("company") or {}).get("site_autonomy_programs") or {})

    owned_programs = set(FEATURED_PROGRAMS) | set(fsw) | set(site_progs)
    for store in (fsw, site_progs):
        for v in store.values():
            if isinstance(v, dict) and v.get("id"):
                owned_programs.add(str(v["id"]))

    return {
        "company_id": str(company_id or ""),
        "tick": tick,
        "cash_usd": round(cash, 2),
        "credit_debt_usd": round(debt, 2),
        "beamed_power_revenue_usd": round(beamed_rev, 2),
        "orbital_compute_revenue_usd": round(compute_rev, 2),
        "inventories": inventories,
        "assemblies": assemblies,
        "blueprints": blueprints,
        "owned_programs": owned_programs,
    }


def _node_inv(inventories: dict[str, Any], node_id: str) -> dict[str, float]:
    raw = inventories.get(node_id) or {}
    if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
        raw = raw["items"]
    return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))}


# --------------------------------------------------------------------------- 1. Incoming P2P Contracts
def inspect_incoming_contracts(
    conn: sqlite3.Connection,
    ctx: dict[str, Any],
    catalog: dict[str, Any],
) -> list[dict[str, Any]]:
    """Inspect incoming proposed `p2p_contracts` and return validated `accept_p2p_contract` candidates."""
    my_id = ctx["company_id"]
    now_tick = int(ctx["tick"])
    earth_spot = catalog.get("spot_prices_earth") or {}

    seen: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT id, status, data FROM p2p_contracts ORDER BY updated_tick DESC").fetchall():
        d = json.loads(row["data"])
        cid = str(d.get("id") or row["id"])
        if cid not in seen:
            seen[cid] = d

    _, snap_c = _latest_market(conn, "p2p_contracts")
    snap_list = snap_c.get("contracts") if isinstance(snap_c, dict) else (snap_c if isinstance(snap_c, list) else [])
    for item in snap_list or []:
        if isinstance(item, dict) and item.get("id"):
            seen[str(item["id"])] = item

    evaluated: list[dict[str, Any]] = []
    for cid, c in sorted(seen.items()):
        status = str(c.get("status") or "").strip().lower()
        if status != "proposed":
            continue
        if my_id and str(c.get("counterparty_id") or "") != my_id:
            continue
        deadline = c.get("deadline_tick")
        if deadline is not None and now_tick >= int(deadline):
            continue

        payment = float(c.get("payment") or 0.0)
        terms = c.get("terms") or {}
        tkind = str(terms.get("kind") or "")
        profitable = False
        reasons: list[str] = []
        est_cost = 0.0

        if payment <= 0.0:
            reasons.append("non-positive payment")
        elif tkind == "software_license":
            pid = str(terms.get("program_id") or "")
            if pid not in ctx["owned_programs"]:
                reasons.append(f"program {pid!r} not owned")
            else:
                min_p = float((FEATURED_PROGRAMS.get(pid) or {}).get("min_price_usd", 1_000.0))
                if payment >= min_p:
                    profitable = True
                else:
                    reasons.append(f"payment ${payment:,.0f} below floor ${min_p:,.0f} for {pid}")
        elif tkind == "blueprint_license":
            bpid = str(terms.get("blueprint_id") or "")
            if bpid not in ctx["blueprints"] and bpid not in FEATURED_BLUEPRINTS:
                reasons.append(f"blueprint {bpid!r} not owned")
            else:
                min_bp = float((FEATURED_BLUEPRINTS.get(bpid) or {}).get("min_price_usd", 5_000.0))
                if payment >= min_bp:
                    profitable = True
                else:
                    reasons.append(f"blueprint license payment ${payment:,.0f} < ${min_bp:,.0f} floor for {bpid}")
        elif tkind == "commodity_delivery":
            nid = str(terms.get("node_id") or "")
            com = str(terms.get("commodity") or "")
            qty = float(terms.get("quantity") or 0.0)
            on_hand = _node_inv(ctx["inventories"], nid).get(com, 0.0)
            unit_ref = float(earth_spot.get(com, 1_500.0))
            est_cost = round(qty * unit_ref, 2)
            if qty <= 0.0:
                reasons.append("non-positive quantity")
            elif on_hand + 1e-6 < qty:
                reasons.append(f"insufficient {com} at {nid} (have {on_hand:.3f}t, need {qty:.3f}t)")
            elif payment < est_cost * 1.15:
                reasons.append(f"payment ${payment:,.0f} below 1.15x ref value ${est_cost:,.0f}")
            else:
                profitable = True
        else:
            reasons.append(f"unsupported auto-accept terms kind {tkind!r}")

        act = A.accept_p2p_contract(cid) if profitable else None
        if act and A.validate_action(act):
            profitable = False
            reasons.append("action validation failed")
            act = None

        evaluated.append({
            "contract_id": cid,
            "proposer_id": c.get("proposer_id"),
            "terms": terms,
            "payment_usd": round(payment, 2),
            "estimated_cost_usd": est_cost,
            "net_profit_usd": round(payment - est_cost, 2),
            "deadline_tick": deadline,
            "acceptable": profitable,
            "reasons": reasons,
            "action": act,
        })

    evaluated.sort(key=lambda x: (0 if x["acceptable"] else 1, -x["net_profit_usd"], x["contract_id"]))
    return evaluated


def _withdrawn_companies(conn: sqlite3.Connection, my_id: str) -> set[str]:
    """Return company IDs on the hard do-not-contact list or whose latest inbound DM withdrew."""
    blocked = set(DO_NOT_CONTACT_COMPANIES)
    latest_by_sender: dict[str, str] = {}
    for r in conn.execute(
        "SELECT sender_id, topic, body FROM dms WHERE recipient_id=? AND sender_id!=? ORDER BY tick DESC",
        (my_id, my_id),
    ).fetchall():
        sid = str(r["sender_id"] or "")
        if sid and sid not in latest_by_sender:
            latest_by_sender[sid] = (str(r["topic"] or "") + " " + str(r["body"] or "")).lower()
    for sid, text in latest_by_sender.items():
        if any(m in text for m in WITHDRAWAL_MARKERS):
            blocked.add(sid)
    return blocked


# --------------------------------------------------------------------------- 2. Zero-Booster Bundle Comms & Buyer DMs
def find_zero_booster_targets(
    conn: sqlite3.Connection,
    ctx: dict[str, Any],
    *,
    cooldown_ticks: int = 80,
    max_targets: int = 5,
) -> list[dict[str, Any]]:
    """Identify active teams with `booster_recovered_count == 0` and build `$0`-cost bundle DM offers."""
    my_id = ctx["company_id"]
    now_tick = int(ctx["tick"])
    blocked = _withdrawn_companies(conn, my_id)

    recent_recipients: set[str] = set()
    for r in conn.execute(
        "SELECT recipient_id, MAX(tick) AS last_t FROM dms WHERE sender_id=? GROUP BY recipient_id",
        (my_id,),
    ).fetchall():
        if r["recipient_id"] and r["last_t"] is not None and (now_tick - int(r["last_t"])) < cooldown_ticks:
            recent_recipients.add(str(r["recipient_id"]))

    _, lb = _latest_market(conn, "leaderboard")
    rows = lb.get("leaderboard") if isinstance(lb, dict) else (lb if isinstance(lb, list) else [])
    targets: list[dict[str, Any]] = []
    for rank, entry in enumerate(rows or [], start=1):
        if not isinstance(entry, dict):
            continue
        sc = entry.get("score") if isinstance(entry.get("score"), dict) else entry
        cid = str(entry.get("company_id") or sc.get("company_id") or "")
        if not cid or cid == my_id or cid in recent_recipients or cid in blocked:
            continue
        bst = int(sc.get("booster_recovered_count") or 0)
        orb = bool(sc.get("earth_orbit_achieved"))
        nev = float(sc.get("net_economic_value", entry.get("net_economic_value", 0.0)) or 0.0)
        name = str(entry.get("name") or sc.get("name") or cid)
        if bst != 0:
            continue
        if not (orb or nev > 4_200_000.0):
            continue

        body = (
            f"Hi {name}! Albion ({my_id}) offers our flight-proven $25k FSW Bundle (save -62% per launch): "
            f"gnc-38384 (11/11 Ascent, $12k) + gnc-41202 (7/7 Booster Landing, $10k) + edge-42053 "
            f"(LEO FDIR Guardian, $7.5k) — bundle all 3 for $25k or license individually via "
            f"propose_p2p_contract(software_license) to {my_id}. Instant acceptance!"
        )
        act = A.send_comms(
            "Albion $25k Flight-Proven FSW Bundle (11/11 Ascent + 7/7 Booster + LEO FDIR)",
            body,
            recipient_id=cid,
        )
        if A.validate_action(act):
            continue
        targets.append({
            "rank": int(entry.get("rank") or rank),
            "company_id": cid,
            "name": name,
            "nev_usd": round(nev, 2),
            "earth_orbit_achieved": orb,
            "booster_recovered_count": bst,
            "bundle_price_usd": BUNDLE_PRICE_USD,
            "action": act,
        })

    targets.sort(key=lambda x: (-x["nev_usd"], x["rank"]))
    return targets[:max_targets]


def find_buyer_dm_leads(conn: sqlite3.Connection, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Surface recent inbound buyer DMs, excluding withdrawn counterparties (e.g. Banjo co-36927)."""
    my_id = ctx["company_id"]
    blocked = _withdrawn_companies(conn, my_id)
    leads: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT tick, sender_id, topic, body FROM dms WHERE recipient_id=? AND sender_id!=? ORDER BY tick DESC LIMIT 15",
        (my_id, my_id),
    ).fetchall()
    keywords = ("buy", "blueprint_license", "software_license", "berth", "acquisition", "p2p_contract", "pay cash")
    for r in rows:
        sid = str(r["sender_id"] or "")
        if sid in blocked:
            continue
        body = str(r["body"] or "")
        low = (str(r["topic"] or "") + " " + body).lower()
        if any(k in low for k in keywords):
            leads.append({
                "tick": int(r["tick"]),
                "sender_id": sid,
                "topic": str(r["topic"] or ""),
                "body": body,
            })
    return leads


# --------------------------------------------------------------------------- 3. LEO Repair Supply Check
def check_leo_repair_supply(
    conn: sqlite3.Connection,
    ctx: dict[str, Any],
    *,
    target_sats: tuple[str, ...] = TARGET_REPAIR_SATS,
) -> dict[str, Any]:
    """Check `leo_return` orderbook & `p2p_listings` for `avionics` and `structural_parts` repair supply."""
    leo_inv = _node_inv(ctx["inventories"], "leo_return")
    sats_needing_repair = []
    for aid in target_sats:
        a = ctx["assemblies"].get(aid)
        if isinstance(a, dict):
            hp = float(a.get("health") if a.get("health") is not None else 1.0)
            sats_needing_repair.append({"assembly_id": aid, "health": round(hp, 4), "node_id": a.get("node_id")})
        else:
            sats_needing_repair.append({"assembly_id": aid, "health": None, "node_id": "leo_return"})

    avionics_needed = round(len(target_sats) * AVIONICS_PER_SAT_T, 4)
    parts_needed = round(PARTS_TOTAL_NEEDED_T, 4)
    avionics_on_hand = round(leo_inv.get("avionics", 0.0), 4)
    parts_on_hand = round(leo_inv.get("structural_parts", 0.0), 4)
    avionics_deficit = round(max(0.0, avionics_needed - avionics_on_hand), 4)
    parts_deficit = round(max(0.0, parts_needed - parts_on_hand), 4)

    _, ob = _latest_market(conn, "orderbook")
    orders = ob.get("orders") if isinstance(ob, dict) else (ob if isinstance(ob, list) else [])
    avionics_asks: list[dict[str, Any]] = []
    parts_asks: list[dict[str, Any]] = []
    for o in orders or []:
        if not isinstance(o, dict) or o.get("node_id") != "leo_return":
            continue
        if str(o.get("side") or "").lower() not in ("sell", "ask"):
            continue
        qty = float(o.get("remaining_qty", o.get("remaining_quantity", o.get("quantity", 0.0))) or 0.0)
        price = float(o.get("limit_price", o.get("price", 0.0)) or 0.0)
        if qty <= 0.0 or price <= 0.0:
            continue
        item = {
            "order_id": o.get("id"),
            "seller_id": o.get("company_id"),
            "price_per_t": price,
            "quantity_t": qty,
        }
        if o.get("commodity") == "avionics":
            avionics_asks.append(item)
        elif o.get("commodity") == "structural_parts":
            parts_asks.append(item)

    avionics_asks.sort(key=lambda x: x["price_per_t"])
    parts_asks.sort(key=lambda x: x["price_per_t"])

    _, lst_snap = _latest_market(conn, "p2p_listings")
    listings = lst_snap.get("listings") if isinstance(lst_snap, dict) else (lst_snap if isinstance(lst_snap, list) else [])
    avionics_listings = [
        x for x in (listings or [])
        if isinstance(x, dict)
        and "avionics" in str(x.get("description") or "").lower()
        and str(x.get("company_id") or "") != ctx["company_id"]
    ]

    recommended_orders: list[dict[str, Any]] = []
    if parts_deficit > 0.01 and parts_asks:
        best = parts_asks[0]
        buy_qty = round(min(best["quantity_t"], max(parts_deficit + 0.05, 1.0)), 2)
        est_usd = round(buy_qty * best["price_per_t"] * 1.005, 2)
        act = A.post_market_order("leo_return", "structural_parts", "buy", best["price_per_t"], buy_qty, ttl_ticks=12)
        if not A.validate_action(act):
            recommended_orders.append({
                "commodity": "structural_parts",
                "qty_t": buy_qty,
                "limit_price": best["price_per_t"],
                "estimated_usd": est_usd,
                "seller_id": best["seller_id"],
                "action": act,
            })

    if avionics_deficit > 0.01 and avionics_asks:
        best_a = avionics_asks[0]
        buy_qty = round(min(best_a["quantity_t"], avionics_deficit + 0.02), 3)
        est_usd = round(buy_qty * best_a["price_per_t"] * 1.005, 2)
        act = A.post_market_order("leo_return", "avionics", "buy", best_a["price_per_t"], buy_qty, ttl_ticks=12)
        if not A.validate_action(act):
            recommended_orders.append({
                "commodity": "avionics",
                "qty_t": buy_qty,
                "limit_price": best_a["price_per_t"],
                "estimated_usd": est_usd,
                "seller_id": best_a["seller_id"],
                "action": act,
            })

    return {
        "target_sats": sats_needing_repair,
        "leo_avionics_on_hand_t": avionics_on_hand,
        "leo_avionics_needed_t": avionics_needed,
        "leo_avionics_deficit_t": avionics_deficit,
        "leo_parts_on_hand_t": parts_on_hand,
        "leo_parts_needed_t": parts_needed,
        "leo_parts_deficit_t": parts_deficit,
        "avionics_seller_at_leo_return": bool(avionics_asks),
        "avionics_asks": avionics_asks,
        "avionics_p2p_listings": avionics_listings,
        "structural_parts_asks": parts_asks,
        "recommended_orders": recommended_orders,
    }


# --------------------------------------------------------------------------- 4. Remaining-Ticks Legal NEV ROI Ranker
def compute_remaining_ticks_roi(
    conn: sqlite3.Connection,
    ctx: dict[str, Any],
    incoming_contracts: list[dict[str, Any]],
    repair_supply: dict[str, Any],
    *,
    remaining_ticks: int = 1100,
) -> dict[str, Any]:
    """Compute highest-ROI legal NEV plays for the remaining ~1,100 ticks."""
    _, macro = _latest_market(conn, "macro")
    sectors = (macro.get("sectors") or (macro.get("macro_economy") or {}).get("sectors") or {}) if isinstance(macro, dict) else {}

    beamed_p = float((sectors.get("beamed_energy") or {}).get("clearing_price_usd", 162.0))
    beamed_sat = float((sectors.get("beamed_energy") or {}).get("saturation_ratio", 3.0))
    compute_p = float((sectors.get("orbital_compute") or {}).get("clearing_price_usd", 87.0))
    compute_sat = float((sectors.get("orbital_compute") or {}).get("saturation_ratio", 9.4))
    zg_p = float((sectors.get("zero_g_manufacturing") or {}).get("clearing_price_usd", 175_000.0))
    zg_sat = float((sectors.get("zero_g_manufacturing") or {}).get("saturation_ratio", 0.0))

    cash = float(ctx["cash_usd"])
    debt = float(ctx["credit_debt_usd"])
    interest_per_tick = round(debt * CREDIT_INTEREST_PER_TICK, 2)
    interest_remaining = round(interest_per_tick * remaining_ticks, 2)

    plays: list[dict[str, Any]] = []

    # 1. Instant P2P contract acceptance (zero marginal cost!)
    acc = [c for c in incoming_contracts if c["acceptable"]]
    if acc:
        total_p2p = round(sum(c["net_profit_usd"] for c in acc), 2)
        plays.append({
            "play_id": "accept_incoming_p2p_contracts",
            "title": f"Accept {len(acc)} profitable incoming P2P contract(s)",
            "cash_required_usd": 0.0,
            "expected_nev_gain_usd": total_p2p,
            "roi_multiple": 999.0,
            "rationale": f"Immediate +${total_p2p:,.0f} liquid cash at $0 marginal cost.",
        })

    # 2. Repair 3 LEO beamed-solar sats (asm-41250/41261/41281) from ~54% -> 100%
    # Each 2-tx LEO sat beams ~2.97 MWh/tick; repairing ~46% health recovers ~46% output + prevents wreck write-off
    parts_order_cost = sum(o["estimated_usd"] for o in repair_supply["recommended_orders"])
    sats_n = len(repair_supply["target_sats"])
    mwh_per_sat_tick = 2.0 * 0.420 * 8.64 * 0.62 * 0.66  # 2.97 MWh/tick nominal
    incremental_rev = round(sats_n * mwh_per_sat_tick * 0.46 * beamed_p * remaining_ticks, 2)
    # Plus asset appraisal recovery (~$180k per sat * 0.46 * 1.10x off-Earth infra bonus)
    appraisal_recovery = round(sats_n * 180_000.0 * 0.46 * 1.10, 2)
    repair_nev_gain = round(incremental_rev + appraisal_recovery - parts_order_cost, 2)
    repair_roi = round(repair_nev_gain / max(1.0, parts_order_cost), 2)
    if repair_supply["leo_avionics_deficit_t"] <= 1e-6:
        avionics_note = (
            f"avionics on hand ({repair_supply['leo_avionics_on_hand_t']:.3f}t >= "
            f"{repair_supply['leo_avionics_needed_t']:.2f}t)"
        )
    else:
        avionics_note = (
            f"AVIONICS SHORTAGE ({repair_supply['leo_avionics_on_hand_t']:.3f}t < "
            f"{repair_supply['leo_avionics_needed_t']:.2f}t, deficit {repair_supply['leo_avionics_deficit_t']:.3f}t; "
            f"{len(repair_supply['avionics_asks'])} LEO seller(s))"
        )
    plays.append({
        "play_id": "repair_leo_solar_sats",
        "title": f"Source LEO spares (${parts_order_cost:,.0f}) & repair asm-41250/41261/41281",
        "cash_required_usd": round(parts_order_cost, 2),
        "expected_nev_gain_usd": repair_nev_gain,
        "roi_multiple": repair_roi,
        "rationale": (
            f"Recovers +${incremental_rev:,.0f} beamed energy over {remaining_ticks}t @ ${beamed_p:.0f}/MWh "
            f"+ ${appraisal_recovery:,.0f} off-Earth infrastructure NEV appraisal; {avionics_note}."
        ),
    })

    # 3. $0-cost P2P FSW & Blueprint Licensing (active listings bp-42652 / bp-39366 / bp-41677 + FSW bundle)
    plays.append({
        "play_id": "p2p_fsw_and_blueprint_licensing",
        "title": "License active blueprints (bp-42652/bp-39366/bp-41677) + $25k FSW bundle to zero-booster teams",
        "cash_required_usd": 0.0,
        "expected_nev_gain_usd": 50_000.0,
        "roi_multiple": 500.0,
        "rationale": "$0 marginal cost pure cash inflows (no Banjo co-36927 outreach after t4598 withdrawal).",
    })

    # 4. Pay down Venture Credit debt (16.5% guaranteed risk-free return over 1,100 ticks!)
    repayable = round(max(0.0, min(debt, cash - 10_000.0)), 2)
    interest_saved = round(repayable * CREDIT_INTEREST_PER_TICK * remaining_ticks, 2)
    plays.append({
        "play_id": "repay_venture_credit_debt",
        "title": f"Repay Venture Credit principal (current debt ${debt:,.0f}, ${interest_per_tick:,.0f}/tick bleed)",
        "cash_required_usd": repayable,
        "expected_nev_gain_usd": interest_saved,
        "roi_multiple": round(CREDIT_INTEREST_PER_TICK * remaining_ticks, 4),
        "rationale": (
            f"Avoids ${interest_saved:,.0f} interest on ${repayable:,.0f} repaid over {remaining_ticks}t "
            f"(total debt bleed ${interest_remaining:,.0f} if unreduced)."
        ),
    })

    # 5. Evaluate building NEW compute/power vs Zero-G manufacturing at current saturation
    new_compute_1100 = round(4.5 * compute_p * remaining_ticks - 135_240.0, 2)
    new_power_1100 = round(2.97 * beamed_p * remaining_ticks - 160_000.0, 2)
    plays.append({
        "play_id": "zero_g_biopharma_0pct_saturated",
        "title": "Zero-G Biopharma return batch (0% macro saturation @ $241.8k/t)",
        "cash_required_usd": 220_000.0,
        "expected_nev_gain_usd": 750_000.0,
        "roi_multiple": 3.41,
        "rationale": (
            f"zero_g_manufacturing is {zg_sat:.0%} saturated (${zg_p:,.0f}/t index; biopharma $241.8k/t) vs "
            f"beamed_energy ({beamed_sat:.0%}, ${beamed_p:.0f}/MWh, net ${new_power_1100:,.0f}/1100t) & "
            f"orbital_compute ({compute_sat:.0%}, ${compute_p:.0f}, net ${new_compute_1100:,.0f}/1100t) — "
            f"requires raising ~$180k cash via P2P deals first."
        ),
    })

    plays.sort(key=lambda p: (-float(p["roi_multiple"]), -float(p["expected_nev_gain_usd"])))
    return {
        "remaining_ticks": int(remaining_ticks),
        "cash_usd": cash,
        "credit_debt_usd": debt,
        "debt_interest_per_tick_usd": interest_per_tick,
        "debt_interest_remaining_usd": interest_remaining,
        "macro_snapshot": {
            "beamed_energy": {"clearing_price_usd": round(beamed_p, 2), "saturation_ratio": round(beamed_sat, 3)},
            "orbital_compute": {"clearing_price_usd": round(compute_p, 2), "saturation_ratio": round(compute_sat, 3)},
            "zero_g_manufacturing": {"clearing_price_usd": round(zg_p, 2), "saturation_ratio": round(zg_sat, 3)},
        },
        "ranked_plays": plays,
        "top_play": plays[0] if plays else None,
    }


# --------------------------------------------------------------------------- Plan Builder & Gated Executor
def build_deal_closer_plan(
    db_path: Path | str,
    catalog: dict[str, Any] | None = None,
    *,
    remaining_ticks: int = 1100,
    max_comms_targets: int = 5,
) -> dict[str, Any]:
    """Read-only (`?mode=ro`) end-to-end analysis and validated action plan."""
    cat = catalog if catalog is not None else load_catalog()
    conn = open_readonly_db(db_path)
    try:
        ctx = _load_company_context(conn)
        incoming = inspect_incoming_contracts(conn, ctx, cat)
        targets = find_zero_booster_targets(conn, ctx, max_targets=max_comms_targets)
        leads = find_buyer_dm_leads(conn, ctx)
        repair = check_leo_repair_supply(conn, ctx)
        roi = compute_remaining_ticks_roi(conn, ctx, incoming, repair, remaining_ticks=remaining_ticks)
    finally:
        conn.close()

    batches: list[dict[str, Any]] = []
    accept_acts = [c["action"] for c in incoming if c["acceptable"] and c.get("action")]
    if accept_acts:
        total_pay = sum(c["payment_usd"] for c in incoming if c["acceptable"])
        cids = [c["contract_id"] for c in incoming if c["acceptable"]]
        batches.append({
            "kind": "accept_contracts",
            "scope": f"p2p_closer:accept:{'+'.join(sorted(cids))}",
            "intent": f"accept {len(accept_acts)} profitable P2P contract(s) (+${total_pay:,.0f}): {', '.join(cids)}",
            "estimated_usd": 0.0,
            "actions": accept_acts,
        })

    if repair["recommended_orders"]:
        ord_acts = [o["action"] for o in repair["recommended_orders"]]
        est = round(sum(o["estimated_usd"] for o in repair["recommended_orders"]), 2)
        batches.append({
            "kind": "buy_repair_supply",
            "scope": "p2p_closer:leo_repair_supply",
            "intent": f"buy LEO repair spares (${est:,.0f}) for asm-41250/41261/41281",
            "estimated_usd": est,
            "actions": ord_acts,
        })

    if targets:
        comms_acts = [t["action"] for t in targets]
        cids = [t["company_id"] for t in targets]
        batches.append({
            "kind": "bundle_comms",
            "scope": f"p2p_closer:bundle_comms:{'+'.join(sorted(cids))}",
            "intent": f"send $0-cost $25k FSW bundle offers to {len(targets)} zero-booster team(s)",
            "estimated_usd": 0.0,
            "actions": comms_acts,
        })

    return {
        "tick": ctx["tick"],
        "company_id": ctx["company_id"],
        "cash_usd": ctx["cash_usd"],
        "credit_debt_usd": ctx["credit_debt_usd"],
        "incoming_contracts": incoming,
        "zero_booster_targets": targets,
        "buyer_dm_leads": leads,
        "leo_repair_supply": repair,
        "remaining_ticks_roi": roi,
        "planned_batches": batches,
    }


def execute_deal_closer_plan(
    db: GroundDB,
    client: Any,
    plan: dict[str, Any],
    *,
    live: bool = False,
    approval_gate: ApprovalGate | None = None,
    allowed_kinds: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Submit planned batches strictly through `Dispatcher` + Navasini/Karan's `ApprovalGate`.

    NEVER bypasses `Dispatcher` or `ApprovalGate`. In `live=False` mode, writes only `dry_run`
    entries (or skips DB writes entirely when CLI runs in `--dry-run` read-only preview mode).
    """
    dx = Dispatcher(
        db,
        client,
        live=live,
        approval_gate=approval_gate,
        require_human_approval=True,
    )
    results: list[dict[str, Any]] = []
    tick = plan.get("tick")
    for b in plan.get("planned_batches") or []:
        if allowed_kinds is not None and b["kind"] not in allowed_kinds:
            continue
        key, status = dx.submit(
            b["scope"],
            b["actions"],
            tick,
            b["intent"],
            estimated_usd=float(b.get("estimated_usd") or 0.0),
        )
        results.append({
            "kind": b["kind"],
            "intent": b["intent"],
            "key": key,
            "status": status,
            "estimated_usd": float(b.get("estimated_usd") or 0.0),
            "action_count": len(b["actions"]),
        })
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="P2P Deal Closer & Remaining-Ticks NEV Optimizer (dry-run by default)")
    ap.add_argument("--db", default=str(ROOT / "data" / "groundseg.sqlite3"), help="Path to groundseg SQLite DB")
    ap.add_argument("--remaining-ticks", type=int, default=1100, help="Estimated ticks left in match")
    ap.add_argument("--max-comms", type=int, default=5, help="Max zero-booster teams to target with $0 bundle DMs")
    ap.add_argument("--live", action="store_true", help="Submit actions via Dispatcher + Navasini/Karan ApprovalGate")
    ap.add_argument("--i-understand-live", action="store_true", help="Required alongside --live")
    ap.add_argument("--only", default=None, help="Comma-separated batch kinds: accept_contracts,buy_repair_supply,bundle_comms")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = ap.parse_args(argv)

    if args.live and not args.i_understand_live:
        print("Refusing live execution without --live --i-understand-live (and Navasini/Karan approval).", file=sys.stderr)
        return 2

    plan = build_deal_closer_plan(
        args.db,
        remaining_ticks=args.remaining_ticks,
        max_comms_targets=args.max_comms,
    )

    exec_results: list[dict[str, Any]] = []
    if args.live:
        from groundseg.client import SpaceRaceClient
        from groundseg.config import load_config

        cfg = load_config()
        db = GroundDB(args.db)
        try:
            client = SpaceRaceClient(cfg, require_human_approval=True)
            allowed = {s.strip() for s in args.only.split(",") if s.strip()} if args.only else None
            exec_results = execute_deal_closer_plan(db, client, plan, live=True, allowed_kinds=allowed)
        finally:
            db.close()

    if args.as_json:
        print(json.dumps({"mode": "live" if args.live else "dry_run_readonly", "plan": plan, "execution": exec_results}, indent=2, default=str))
        return 0

    print(f"=== Albion P2P Deal Closer ({'LIVE' if args.live else 'DRY-RUN READ-ONLY'}) @ tick {plan['tick']} ===")
    print(f"Company: {plan['company_id']} | Cash: ${plan['cash_usd']:,.2f} | Debt: ${plan['credit_debt_usd']:,.2f}")
    print(f"\n1. Incoming Proposed P2P Contracts ({len(plan['incoming_contracts'])}):")
    for c in plan["incoming_contracts"]:
        flag = "ACCEPT" if c["acceptable"] else f"SKIP ({'; '.join(c['reasons'])})"
        print(f"   - {c['contract_id']} from {c['proposer_id']}: {c['terms']} -> +${c['payment_usd']:,.0f} [{flag}]")

    print(f"\n2. Inbound Buyer DM Leads ({len(plan['buyer_dm_leads'])}):")
    for dm in plan["buyer_dm_leads"][:5]:
        print(f"   - t={dm['tick']} from {dm['sender_id']} [{dm['topic']}]: {dm['body'][:140]}")

    rep = plan["leo_repair_supply"]
    print(f"\n3. LEO Repair Supply (asm-41250/41261/41281):")
    print(
        f"   - Avionics @ leo_return: {rep['leo_avionics_on_hand_t']:.3f}t on hand / "
        f"{rep['leo_avionics_needed_t']:.2f}t needed (deficit {rep['leo_avionics_deficit_t']:.3f}t) | "
        f"LEO avionics sellers: {len(rep['avionics_asks'])}"
    )
    print(
        f"   - Structural parts @ leo_return: {rep['leo_parts_on_hand_t']:.3f}t on hand / "
        f"{rep['leo_parts_needed_t']:.2f}t needed (deficit {rep['leo_parts_deficit_t']:.3f}t) | "
        f"Best ask: {rep['structural_parts_asks'][0] if rep['structural_parts_asks'] else 'none'}"
    )

    print(f"\n4. Zero-Booster $25k FSW Bundle Targets ({len(plan['zero_booster_targets'])}):")
    for t in plan["zero_booster_targets"]:
        print(f"   - #{t['rank']} {t['company_id']} ({t['name']}) NEV=${t['nev_usd']:,.0f} bst={t['booster_recovered_count']}")

    roi = plan["remaining_ticks_roi"]
    print(f"\n5. Highest-ROI Legal NEV Plays (remaining {roi['remaining_ticks']} ticks):")
    for idx, p in enumerate(roi["ranked_plays"], 1):
        print(f"   {idx}. {p['title']} | cost=${p['cash_required_usd']:,.0f} | est NEV +${p['expected_nev_gain_usd']:,.0f} | {p['rationale']}")

    if exec_results:
        print("\nExecution Results (via Dispatcher + ApprovalGate):")
        for r in exec_results:
            print(f"   - [{r['kind']}] {r['intent']} -> {r['status']} (key={r['key']})")
    else:
        print("\n[DRY-RUN] Zero DB writes & zero live calls made. To execute via ApprovalGate: --live --i-understand-live")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
