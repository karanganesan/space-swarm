"""Zero-hardcoding dynamic solar-system & rival-ecosystem opportunity engine.

Discovers and plans deep-space industrial expansion and P2P ecosystem plays purely from
`/v1/catalog` and local SQLite (`GroundDB`) — zero hardcoded home spaceports (works from
ANY of the 50 Earth spaceports), zero Earth-only assumptions, and zero fixed rival rosters:

  * Ground Network Optimizer: dynamically selects opposite-longitude ground dishes
    (`build_earth_pad(..., with_ground_dish=True)`) for 24/7 continuous `high_gain_pass`
    coverage and low-latitude equatorial pads for GEO/interplanetary launches.
  * Cislunar Mass Driver & Orbital Vacuum Shipyard: identifies high-illumination lunar
    sites (`shackleton_rim`, `malapert_ridge`, geoscan sites) for zero-fuel `25 t/shot`
    ballistic export and vacuum staging nodes (`eml4_shipyard`, `lunar_gateway`, `llo_depot`)
    for `use_local_fabrication=True` (`$0` cash overhead, `0.82x` vacuum dry mass).
  * Mars Sabatier ISRU & Asteroid PGM/Thorium Extraction: discovers Mars CO2 sites and
    metallic/volatile asteroids (`belt_psyche`, `belt_ceres`, NEAs) with exact synodic
    phasing windows from `groundseg.astro.bodies.synodic_window_ticks`.
  * Live Rival, Utility & Consortium Discovery: reads `market_snapshots` (`leaderboard`,
    `listings`, `consortiums`, `orderbook`, `rfps`), `p2p_contracts`, and `comms` to
    surface claimable consortium legs and rival utilities.

CRITICAL SAFETY INVARIANT:
  NEVER imports or calls `SpaceRaceClient` directly and NEVER bypasses `Dispatcher` or
  `ApprovalGate`. Every live mutation routes through `Dispatcher.submit(..., estimated_usd=...)`
  so Navasini or Karan's human approval gatekeeper intercepts all launches and cash spend.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from .. import actions as A
from ..astro.bodies import SolarSystemCatalog, synodic_window_ticks
from ..db import GroundDB
from .control import (
    MAX_ATTEMPTS,
    RECEIPT_TIMEOUT_TICKS,
    Dispatcher,
    _brief,
    count_surface_launches,
    deferred_execute_tick,
    match_receipts,
)
from .missions import rank_geoscan_sites
from .world import WorldView, build_world

log = logging.getLogger("groundseg.explorer")

EARTH_PAD_WITH_DISH_COST_USD = 900_000.0
EARTH_PAD_ONLY_COST_USD = 650_000.0
VACUUM_DRY_MASS_FACTOR = 0.82


@dataclass
class SolarExplorerConfig:
    """Configuration for `SolarExplorerMission`."""

    cash_floor_usd: float = 1_000_000.0
    enable_secondary_dish: bool = True
    enable_vacuum_shipyard: bool = True
    enable_lunar_mass_driver: bool = True
    enable_mars_isru: bool = True
    enable_asteroid_mining: bool = True
    enable_consortium_claims: bool = True
    max_consortium_claims_per_tick: int = 1
    build_packed_kits: bool = True
    allow_unqualified: bool = False


# --------------------------------------------------------------------------- dynamic catalog & DB helpers
def _is_earth_node(node_id: str | None) -> bool:
    return bool(node_id and (node_id == "earth" or node_id.startswith("earth_")))


def _detect_home_spaceport(w: WorldView, sCAT: SolarSystemCatalog) -> str:
    if w.home_spaceport_id and w.home_spaceport_id in {sp.id for sp in sCAT.all_spaceports()}:
        return w.home_spaceport_id
    for sp_id in sorted(w.earth_pads or {}):
        if sp_id in {sp.id for sp in sCAT.all_spaceports()}:
            return sp_id
    for asm in w.assemblies.values():
        if asm.node_id and asm.node_id.startswith("earth_"):
            return asm.node_id
    sps = sCAT.all_spaceports()
    if sps:
        return sps[0].id
    raise ValueError("catalog contains no earth_spaceports")


def _earth_orbit_achieved(db: GroundDB, w: WorldView) -> bool:
    if bool((w.score or {}).get("earth_orbit_achieved")):
        return True
    for asm in w.assemblies.values():
        if asm.node_id and not _is_earth_node(asm.node_id):
            return True
    row = db.conn.execute("SELECT 1 FROM flights WHERE phase='ascent' AND outcome='success' LIMIT 1").fetchone()
    return row is not None


def _module_import_costs(catalog: dict[str, Any]) -> dict[str, float]:
    return {
        str(m["kind"]): float(m.get("import_cost", 0.0))
        for m in (catalog.get("modules") or [])
        if isinstance(m, dict) and m.get("kind")
    }


def _blueprint_cost(catalog: dict[str, Any], frame: str, modules: list[str], mfg_mult: float) -> float:
    costs = _module_import_costs(catalog)
    base = costs.get(frame, 34_000.0) + sum(costs.get(m, 15_000.0) for m in modules)
    return round(base * float(mfg_mult), 2)


def explorer_blueprints(catalog: dict[str, Any], *, mfg_mult: float = 1.0) -> dict[str, dict[str, Any]]:
    """Catalog-validated deep-space expansion blueprints (shipyard, mass driver, Mars ISRU, asteroid rig)."""
    specs = {
        "albion_vacuum_shipyard": {
            "name": "albion_vacuum_shipyard",
            "frame": "frame_shipyard",
            "modules": ["shipyard_core", "solar_array", "solar_array", "radiator", "battery_bank"],
            "role": "orbital_vacuum_shipyard",
            "vacuum_only": True,
            "notes": "Zero-G vacuum orbital shipyard (use_local_fabrication=True -> $0 cash, 0.82x dry mass).",
        },
        "albion_lunar_mass_driver": {
            "name": "albion_lunar_mass_driver",
            "frame": "frame_static",
            "modules": ["mass_driver", "extractor", "solar_array", "solar_array", "battery_bank", "radiator"],
            "role": "lunar_mass_driver",
            "vacuum_only": False,
            "notes": "Zero-propellant lunar ballistic mass driver (up to 25 t/shot).",
        },
        "albion_mars_sabatier_rig": {
            "name": "albion_mars_sabatier_rig",
            "frame": "frame_static",
            "modules": ["processor", "extractor", "solar_array", "solar_array", "battery_bank", "radiator"],
            "role": "mars_sabatier_isru",
            "vacuum_only": False,
            "notes": "Martian CO2 Sabatier methalox + water-ice ISRU refinery.",
        },
        "albion_asteroid_pgm_rig": {
            "name": "albion_asteroid_pgm_rig",
            "frame": "frame_orbital",
            "modules": ["extractor", "processor", "sensor_suite", "solar_array", "solar_array", "battery_bank", "radiator"],
            "role": "asteroid_pgm_thorium",
            "vacuum_only": False,
            "notes": "NEA / Main-Belt metallic asteroid PGM & thorium extraction rig.",
        },
    }
    out: dict[str, dict[str, Any]] = {}
    for key, s in specs.items():
        act = A.register_blueprint(s["name"], s["frame"], s["modules"])
        errs = A.validate_action(act)
        if errs:
            raise ValueError(f"invalid explorer blueprint {key}: {'; '.join(errs)}")
        out[key] = {
            **s,
            "action": act,
            "build_cost_usd": _blueprint_cost(catalog, s["frame"], s["modules"], mfg_mult),
        }
    return out


def _latest_snapshot(db: GroundDB, kind: str) -> Any:
    return db.latest_market_snapshot(kind)


def _discover_rivals_and_ecosystem(db: GroundDB, w: WorldView) -> dict[str, Any]:
    """Dynamically discover rivals, public utility listings, and claimable consortium legs from SQLite."""
    my_id = str(w.company_id or db.get_meta("company_id") or "")
    rivals: dict[str, dict[str, Any]] = {}

    lb = _latest_snapshot(db, "leaderboard")
    lb_entries = lb.get("leaderboard") if isinstance(lb, dict) else (lb if isinstance(lb, list) else [])
    for idx, entry in enumerate(lb_entries or [], start=1):
        if not isinstance(entry, dict):
            continue
        sc = entry.get("score") if isinstance(entry.get("score"), dict) else entry
        cid = str(entry.get("company_id") or sc.get("company_id") or "")
        if not cid or cid == my_id:
            continue
        nev = sc.get("net_economic_value", sc.get("nev", entry.get("net_economic_value")))
        rivals[cid] = {
            "company_id": cid,
            "name": str(entry.get("name") or sc.get("name") or cid),
            "rank": int(entry.get("rank") or idx),
            "nev": float(nev) if nev is not None else None,
            "source": "leaderboard",
        }

    # Public P2P service listings
    listings_snap = _latest_snapshot(db, "listings")
    raw_listings = (
        listings_snap.get("listings")
        if isinstance(listings_snap, dict)
        else (listings_snap if isinstance(listings_snap, list) else [])
    )
    public_listings: list[dict[str, Any]] = []
    for item in raw_listings or []:
        if not isinstance(item, dict):
            continue
        owner = str(item.get("company_id") or item.get("provider_id") or "")
        if owner and owner == my_id:
            continue
        if owner and owner not in rivals:
            rivals[owner] = {"company_id": owner, "name": owner, "rank": None, "nev": None, "source": "listings"}
        public_listings.append({
            "listing_id": item.get("id") or item.get("listing_id"),
            "company_id": owner or None,
            "service_kind": item.get("service_kind"),
            "node_id": item.get("node_id"),
            "unit_price": item.get("unit_price"),
            "capacity": item.get("capacity"),
            "description": item.get("description") or "",
        })

    # Open consortiums & claimable legs
    cons_snap = _latest_snapshot(db, "consortiums")
    raw_cons = (
        cons_snap.get("consortiums")
        if isinstance(cons_snap, dict)
        else (cons_snap if isinstance(cons_snap, list) else [])
    )
    claimable_legs: list[dict[str, Any]] = []
    for c in raw_cons or []:
        if not isinstance(c, dict):
            continue
        status = str(c.get("status") or "open").strip().lower()
        if status in ("completed", "cancelled", "expired", "settled", "failed"):
            continue
        cid = str(c.get("id") or c.get("consortium_id") or "")
        sponsor = str(c.get("sponsor_id") or c.get("proposer_id") or "")
        if sponsor and sponsor != my_id and sponsor not in rivals:
            rivals[sponsor] = {"company_id": sponsor, "name": sponsor, "rank": None, "nev": None, "source": "consortiums"}
        if not cid:
            continue
        for leg_idx, leg in enumerate(c.get("legs") or []):
            if not isinstance(leg, dict):
                continue
            assigned = leg.get("assigned_company_id") or leg.get("claimed_by")
            if assigned and str(assigned) != my_id:
                continue
            if leg.get("claimed") is True or leg.get("completed") is True:
                continue
            # Claim open legs (or legs explicitly assigned to us) on rival/public consortiums
            if sponsor == my_id and assigned != my_id:
                continue
            act = A.claim_consortium_leg(cid, leg_idx)
            if A.validate_action(act):
                continue
            claimable_legs.append({
                "consortium_id": cid,
                "title": str(c.get("title") or cid),
                "sponsor_id": sponsor or None,
                "leg_index": leg_idx,
                "kind": leg.get("kind"),
                "node_id": leg.get("node_id"),
                "share_bps": int(leg.get("share_bps") or 0),
                "sponsor_bounty": float(c.get("sponsor_bounty") or 0.0),
                "action": act,
            })

    claimable_legs.sort(key=lambda x: (-x["share_bps"], -x["sponsor_bounty"], x["consortium_id"]))

    # Also check recent public comms for active counterparties
    comm_rows = db.conn.execute("SELECT DISTINCT sender_id FROM comms WHERE sender_id IS NOT NULL LIMIT 50").fetchall()
    for r in comm_rows:
        sid = str(r[0])
        if sid and sid != my_id and sid not in rivals:
            rivals[sid] = {"company_id": sid, "name": sid, "rank": None, "nev": None, "source": "comms"}

    rivals_list = sorted(
        rivals.values(),
        key=lambda x: (x["rank"] if x["rank"] is not None else 10**9, -(x["nev"] or 0.0), x["company_id"]),
    )
    return {
        "rivals_count": len(rivals_list),
        "rivals": rivals_list,
        "public_listings": public_listings,
        "claimable_consortium_legs": claimable_legs,
    }


# --------------------------------------------------------------------------- Read-only Opportunity Discovery
def discover_opportunities(
    db: GroundDB,
    catalog: dict[str, Any],
    *,
    max_per_category: int = 5,
) -> dict[str, Any]:
    """Pure read-only ($0 DSN) discovery across all 50 spaceports, 96+ nodes, geoscans, assays, and rivals."""
    sCat = SolarSystemCatalog(catalog)
    w = build_world(db)
    home_sp_id = _detect_home_spaceport(w, sCat)
    home_sp = sCat.get_spaceport(home_sp_id)
    owned_pads = sorted(set(w.earth_pads or {}) | {home_sp_id})
    orbit_achieved = _earth_orbit_achieved(db, w)
    bps = explorer_blueprints(catalog, mfg_mult=home_sp.manufacturing_cost_mult)

    # 1. Dynamic Ground Network (all 50 spaceports — opposite-longitude dishes & equatorial launch pads)
    opp_dishes = sCat.find_opposite_longitude_spaceports(owned_pads, limit=max_per_category)
    eq_pads = sCat.find_equatorial_spaceports(max_abs_lat_deg=15.0, limit=max_per_category)
    need_equatorial = abs(home_sp.lat_deg) > 15.0

    # Pick a dynamic Earth departure orbital node from catalog (never hardcode if catalog changes)
    earth_orb_nodes = [n for n in sCat.nodes_for_body("earth") if n.kind == "orbital"]
    leo_anchor = "leo_return" if any(n.id == "leo_return" for n in earth_orb_nodes) else (
        earth_orb_nodes[0].id if earth_orb_nodes else "earth"
    )

    # 2. Lunar Mass Driver sites (airless low-g Moon sites + geoscan cells)
    lunar_sites: list[dict[str, Any]] = []
    lunar_geoscans = rank_geoscan_sites(db, "moon", {"water_ice": 1.0, "rare_earths": 1.2, "metals": 0.6}, limit=3)
    for g in lunar_geoscans:
        site_id = f"site:moon:{g['lat_deg']}:{g['lon_deg']}"
        lunar_sites.append({
            "node_id": site_id,
            "source": "geoscan",
            "score": g["score"],
            "sun_mask": g["horizon_sun_mask"],
            "slope_deg": g["terrain_slope_deg"],
            "synodic_window_ticks": synodic_window_ticks(catalog, leo_anchor, site_id),
        })
    for n in sCat.nodes_for_body("moon"):
        if n.kind == "surface" and n.lighting_mode != "permanent_shadow":
            lunar_sites.append({
                "node_id": n.id,
                "name": n.name,
                "source": "catalog",
                "lighting_mode": n.lighting_mode,
                "solar_flux": round(n.solar_flux, 3),
                "gravity_ms2": n.gravity_ms2,
                "synodic_window_ticks": synodic_window_ticks(catalog, leo_anchor, n.id),
            })
    lunar_sites.sort(
        key=lambda x: (
            0 if x["source"] == "geoscan" else (1 if x.get("lighting_mode") == "high_illumination" else 2),
            -float(x.get("score") or x.get("solar_flux") or 0.0),
            x["node_id"],
        )
    )

    # 3. Orbital Vacuum Shipyard nodes (high sunlight / cislunar staging / existing market hubs)
    shipyard_nodes: list[dict[str, Any]] = []
    for n in sCat.all_nodes():
        if n.kind != "orbital":
            continue
        if any(tok in n.id for tok in ("shipyard", "gateway", "llo_depot", "leo_return", "eml4", "eml2")):
            shipyard_nodes.append({
                "node_id": n.id,
                "name": n.name,
                "body_id": n.body_id,
                "solar_flux": round(n.solar_flux, 3),
                "is_market_hub": n.is_market_hub,
                "vacuum_dry_mass_factor": VACUUM_DRY_MASS_FACTOR,
                "local_fab_cash_fee_usd": 0.0,
                "synodic_window_ticks": synodic_window_ticks(catalog, leo_anchor, n.id),
            })
    shipyard_nodes.sort(
        key=lambda x: (
            0 if "shipyard" in x["node_id"] else (1 if "gateway" in x["node_id"] or "llo" in x["node_id"] else 2),
            -x["solar_flux"],
            x["node_id"],
        )
    )

    # 4. Mars Sabatier ISRU sites (CO2 atmosphere)
    mars_sites: list[dict[str, Any]] = []
    mars_scans = rank_geoscan_sites(db, "mars", {"water_ice": 1.5, "rare_earths": 0.8}, require_co2=True, limit=3)
    for g in mars_scans:
        site_id = f"site:mars:{g['lat_deg']}:{g['lon_deg']}"
        mars_sites.append({
            "node_id": site_id,
            "source": "geoscan",
            "co2_atm_available": True,
            "score": g["score"],
            "synodic_window_ticks": synodic_window_ticks(catalog, leo_anchor, site_id),
        })
    for n in sCat.nodes_for_body("mars"):
        if n.kind == "surface" and n.has_atmosphere:
            mars_sites.append({
                "node_id": n.id,
                "name": n.name,
                "source": "catalog",
                "co2_atm_available": True,
                "gravity_ms2": n.gravity_ms2,
                "synodic_window_ticks": synodic_window_ticks(catalog, leo_anchor, n.id),
            })

    # 5. Asteroids & NEAs (PGMs, rare earths, thorium, volatiles — discovered dynamically from catalog + assays)
    assay_rows = db.conn.execute("SELECT node_id, revealed_deposits FROM assays ORDER BY tick DESC").fetchall()
    assays_by_node: dict[str, dict[str, Any]] = {}
    for r in assay_rows:
        if r[0] and r[0] not in assays_by_node:
            assays_by_node[str(r[0])] = json.loads(r[1]) if r[1] else {}

    asteroid_targets: list[dict[str, Any]] = []
    for n in sCat.all_nodes():
        if n.kind != "asteroid":
            continue
        # Exclude major planetary moons unless we want all airless targets; focus NEAs & Main-Belt asteroids
        if n.body_id.startswith("jupiter_"):
            continue
        deposits = assays_by_node.get(n.id) or (w.intel.get(n.id) or {}).get("revealed_deposits") or {}
        has_pgm_hint = "psyche" in n.id or "1986da" in n.id or "pgms" in deposits or "thorium_isotopes" in deposits
        syn_t = synodic_window_ticks(catalog, leo_anchor, n.id)
        asteroid_targets.append({
            "node_id": n.id,
            "name": n.name,
            "body_id": n.body_id,
            "helio_r_au": round(n.helio_r_au, 3),
            "gravity_ms2": n.gravity_ms2,
            "is_microgravity": n.gravity_ms2 < 0.05,
            "high_value_metal_hint": has_pgm_hint,
            "revealed_deposits": deposits,
            "synodic_window_ticks": syn_t,
        })
    asteroid_targets.sort(
        key=lambda x: (
            0 if x["high_value_metal_hint"] else 1,
            x["helio_r_au"],
            x["synodic_window_ticks"],
            x["node_id"],
        )
    )

    # 6. Live Rival & Consortium Ecosystem
    ecosystem = _discover_rivals_and_ecosystem(db, w)

    # 7. Prioritized validated action recommendations
    rec_actions: list[dict[str, Any]] = []
    for leg in ecosystem["claimable_consortium_legs"][:2]:
        rec_actions.append({
            "category": "consortium_claim",
            "intent": f"claim consortium {leg['consortium_id']} leg {leg['leg_index']} ({leg['share_bps']} bps)",
            "estimated_usd": 0.0,
            "action": leg["action"],
        })
    if len(owned_pads) < 2 and opp_dishes:
        best_opp = opp_dishes[0]
        rec_actions.append({
            "category": "secondary_ground_dish",
            "intent": (
                f"build opposite-longitude pad + 150 Mbps dish at {best_opp['spaceport_id']} "
                f"({best_opp['min_lon_separation_deg']:.1f} deg separation for 24/7 high_gain_pass)"
            ),
            "estimated_usd": EARTH_PAD_WITH_DISH_COST_USD,
            "action": A.build_earth_pad(best_opp["spaceport_id"], with_ground_dish=True),
        })
    if need_equatorial and eq_pads and eq_pads[0].id not in owned_pads:
        rec_actions.append({
            "category": "equatorial_launch_pad",
            "intent": f"build equatorial launch pad at {eq_pads[0].id} (lat {eq_pads[0].lat_deg:+.2f} deg)",
            "estimated_usd": EARTH_PAD_ONLY_COST_USD,
            "action": A.build_earth_pad(eq_pads[0].id, with_ground_dish=False),
        })
    for key in ("albion_vacuum_shipyard", "albion_lunar_mass_driver", "albion_mars_sabatier_rig", "albion_asteroid_pgm_rig"):
        bp = bps[key]
        rec_actions.append({
            "category": bp["role"],
            "intent": f"register deep-space blueprint {bp['name']} (est build ${bp['build_cost_usd']:,.0f})",
            "estimated_usd": 0.0,
            "action": bp["action"],
        })

    return {
        "tick": w.tick,
        "company_id": w.company_id or db.get_meta("company_id"),
        "earth_orbit_achieved": orbit_achieved,
        "home_spaceport": home_sp.as_dict(),
        "owned_pads": owned_pads,
        "total_catalog_spaceports": len(sCat.all_spaceports()),
        "total_catalog_nodes": len(sCat.all_nodes()),
        "ground_network": {
            "home_needs_equatorial_partner": need_equatorial,
            "opposite_longitude_dishes": [
                {
                    "spaceport_id": d["spaceport_id"],
                    "name": d["spaceport"].name,
                    "lat_deg": d["spaceport"].lat_deg,
                    "lon_deg": d["spaceport"].lon_deg,
                    "min_lon_separation_deg": d["min_lon_separation_deg"],
                    "manufacturing_cost_mult": d["manufacturing_cost_mult"],
                }
                for d in opp_dishes
            ],
            "equatorial_pads": [sp.as_dict() for sp in eq_pads],
        },
        "deep_space_opportunities": {
            "lunar_mass_driver": lunar_sites[:max_per_category],
            "orbital_vacuum_shipyard": shipyard_nodes[:max_per_category],
            "mars_sabatier_isru": mars_sites[:max_per_category],
            "asteroid_pgm_thorium": asteroid_targets[:max_per_category],
        },
        "rival_ecosystem": ecosystem,
        "recommended_actions": rec_actions,
    }


# --------------------------------------------------------------------------- SolarExplorerMission
class SolarExplorerMission:
    """Autonomous deep-space expansion & consortium/ground-network mission routed strictly via Dispatcher."""

    name = "solar_explorer"

    def __init__(self, cfg: SolarExplorerConfig, db: GroundDB, dispatcher: Dispatcher, catalog: dict[str, Any]):
        self.cfg = cfg
        self.db = db
        self.dx = dispatcher
        self.catalog = catalog
        self.key = f"mission:{self.name}" + ("" if dispatcher.live else ":dryrun")
        self.state: dict[str, Any] = db.get_meta(self.key) or {
            "step": "watching",
            "attempt": 0,
            "claimed_consortium_legs": [],
            "built_pads": [],
            "registered_blueprints": {},
            "built_kits": [],
            "history": [],
        }

    def save(self) -> None:
        self.db.set_meta(self.key, self.state)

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

    def _operational_off_earth_shipyard_node(self, w: WorldView) -> str | None:
        for asm in w.assemblies.values():
            if asm.in_transit or not asm.node_id or _is_earth_node(asm.node_id):
                continue
            bp = w.blueprints.get(asm.blueprint_id) if asm.blueprint_id else None
            mods = set((bp or {}).get("modules") or [])
            if (
                "shipyard_core" in mods
                or (bp or {}).get("frame") == "frame_shipyard"
                or float((bp or {}).get("shipyard_capacity_t") or 0.0) > 0.0
            ):
                inv = w.node_inventory(asm.node_id)
                if inv.get("structural_parts", 0.0) >= 5.0 and inv.get("avionics", 0.0) >= 1.0:
                    return str(asm.node_id)
        return None

    def plan(self, w: WorldView) -> tuple[str, Any]:
        """('act', (intent, batch, estimated_usd, meta)) | ('wait', reason)."""
        sCat = SolarSystemCatalog(self.catalog)
        home_sp_id = _detect_home_spaceport(w, sCat)
        home_sp = sCat.get_spaceport(home_sp_id)
        orbit_ready = _earth_orbit_achieved(self.db, w)
        cash = float(w.cash or 0.0)

        # 1. Dynamic rival consortium leg claims (zero-hardcoding P2P ecosystem)
        if self.cfg.enable_consortium_claims and self.cfg.max_consortium_claims_per_tick > 0:
            eco = _discover_rivals_and_ecosystem(self.db, w)
            claimed_set = set(self.state.get("claimed_consortium_legs") or [])
            for leg in eco["claimable_consortium_legs"]:
                lkey = f"{leg['consortium_id']}:{leg['leg_index']}"
                if lkey in claimed_set:
                    continue
                meta = {"tag": f"claim:{lkey}", "kind": "claim_consortium_leg", "leg_key": lkey}
                return "act", (
                    f"claim consortium {leg['consortium_id']} leg {leg['leg_index']} ({leg['share_bps']} bps)",
                    [leg["action"]],
                    0.0,
                    meta,
                )

        if not orbit_ready:
            return "wait", "waiting for earth_orbit_achieved before deep-space capital deployment"

        # 2. Secondary opposite-longitude Earth pad + 150 Mbps dish for 24/7 high_gain_pass coverage
        owned_pads = set(w.earth_pads or {}) | set(self.state.get("built_pads") or []) | {home_sp_id}
        if self.cfg.enable_secondary_dish and len(owned_pads) < 2:
            opp = sCat.find_opposite_longitude_spaceports(sorted(owned_pads), limit=1)
            if opp and cash - EARTH_PAD_WITH_DISH_COST_USD >= self.cfg.cash_floor_usd:
                best_sp = opp[0]["spaceport_id"]
                sep_deg = opp[0]["min_lon_separation_deg"]
                act = A.build_earth_pad(best_sp, with_ground_dish=True)
                meta = {"tag": f"dish_pad:{best_sp}", "kind": "build_earth_pad", "spaceport_id": best_sp}
                return "act", (
                    f"build opposite-longitude pad+dish at {best_sp} ({sep_deg:.1f} deg sep, $900k)",
                    [act],
                    EARTH_PAD_WITH_DISH_COST_USD,
                    meta,
                )

        # 3. Deep-space blueprints & builds (Vacuum Shipyard, Lunar Mass Driver, Mars Sabatier, Asteroid PGM)
        bps = explorer_blueprints(self.catalog, mfg_mult=home_sp.manufacturing_cost_mult)
        plan_order: list[tuple[bool, str]] = [
            (self.cfg.enable_vacuum_shipyard, "albion_vacuum_shipyard"),
            (self.cfg.enable_lunar_mass_driver, "albion_lunar_mass_driver"),
            (self.cfg.enable_mars_isru, "albion_mars_sabatier_rig"),
            (self.cfg.enable_asteroid_mining, "albion_asteroid_pgm_rig"),
        ]
        built_kit_names = {str(x.get("blueprint_name")) for x in (self.state.get("built_kits") or [])}
        off_earth_shipyard = self._operational_off_earth_shipyard_node(w)

        for enabled, bp_key in plan_order:
            if not enabled:
                continue
            bp = bps[bp_key]
            bp_name = bp["name"]
            bp_id = self._find_blueprint_id(w, bp_name)
            if not bp_id:
                meta = {"tag": f"reg_bp:{bp_name}", "kind": "register_blueprint", "blueprint_name": bp_name}
                return "act", (f"register deep-space blueprint {bp_name}", [bp["action"]], 0.0, meta)

            if bp_name in built_kit_names:
                continue

            # Vacuum-only blueprints MUST be fabricated off-Earth (`use_local_fabrication=True`, $0 cash, 0.82x dry mass)
            if bp["vacuum_only"]:
                if not off_earth_shipyard:
                    continue
                label = f"{bp_name}-1"
                act = A.build_assembly(
                    bp_id,
                    off_earth_shipyard,
                    use_local_fabrication=True,
                    label=label,
                    packed=False,
                )
                meta = {
                    "tag": f"fab_local:{label}",
                    "kind": "build_kit",
                    "blueprint_name": bp_name,
                    "node_id": off_earth_shipyard,
                    "label": label,
                }
                return "act", (
                    f"fabricate {label} in vacuum at {off_earth_shipyard} ($0 cash, 0.82x dry mass)",
                    [act],
                    0.0,
                    meta,
                )

            # Non-vacuum deep-space rigs: prefer off-Earth local fabrication if available, else cash build at home pad
            if off_earth_shipyard:
                label = f"{bp_name}-kit-1"
                act = A.build_assembly(
                    bp_id,
                    off_earth_shipyard,
                    use_local_fabrication=True,
                    label=label,
                    packed=self.cfg.build_packed_kits,
                )
                meta = {
                    "tag": f"fab_local:{label}",
                    "kind": "build_kit",
                    "blueprint_name": bp_name,
                    "node_id": off_earth_shipyard,
                    "label": label,
                }
                return "act", (f"locally fabricate {label} at {off_earth_shipyard} ($0 cash)", [act], 0.0, meta)

            est_cost = float(bp["build_cost_usd"])
            if cash - est_cost >= self.cfg.cash_floor_usd:
                label = f"{bp_name}-kit-1"
                act = A.build_assembly(
                    bp_id,
                    home_sp_id,
                    label=label,
                    packed=self.cfg.build_packed_kits,
                )
                meta = {
                    "tag": f"build_kit:{label}",
                    "kind": "build_kit",
                    "blueprint_name": bp_name,
                    "node_id": home_sp_id,
                    "label": label,
                }
                return "act", (
                    f"build {label} at {home_sp_id} (mfg {home_sp.manufacturing_cost_mult:.2f}x, est ${est_cost:,.0f})",
                    [act],
                    est_cost,
                    meta,
                )

        return "wait", "nominal (solar explorer targets satisfied or awaiting cash above floor)"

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

    def _apply_confirmed(self, meta: dict[str, Any], hits: list[dict], w: WorldView) -> None:
        st = self.state
        kind = str(meta.get("kind") or "")
        cid = hits[0].get("created_id") if hits else None
        if kind == "claim_consortium_leg" and meta.get("leg_key"):
            arr = list(st.get("claimed_consortium_legs") or [])
            if meta["leg_key"] not in arr:
                arr.append(meta["leg_key"])
            st["claimed_consortium_legs"] = arr
        elif kind == "build_earth_pad" and meta.get("spaceport_id"):
            arr = list(st.get("built_pads") or [])
            if meta["spaceport_id"] not in arr:
                arr.append(meta["spaceport_id"])
            st["built_pads"] = arr
        elif kind == "register_blueprint" and meta.get("blueprint_name"):
            st.setdefault("registered_blueprints", {})[meta["blueprint_name"]] = cid or meta["blueprint_name"]
        elif kind == "build_kit":
            st.setdefault("built_kits", []).append({
                "blueprint_name": meta.get("blueprint_name"),
                "label": meta.get("label"),
                "node_id": meta.get("node_id"),
                "created_id": cid,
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
                    st["halted"] = f"solar_explorer failed {MAX_ATTEMPTS}x: {note}"
                self.save()
                return f"receipt failure: {note}"
            self._apply_confirmed(pend.get("meta") or {}, final_hits, w)
            st["pending"] = None
            st["attempt"] = 0
            st["step"] = "watching"
            st.pop("awaiting_approval", None)
            st.setdefault("history", []).append({"tick": w.tick, "confirmed": pend["intent"], "at": time.time()})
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
                st["halted"] = f"solar_explorer: no action_receipt after resend timeout ({pend['intent']})"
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
                st["last_wait"] = payload
                self.save()
            return payload

        intent, batch, est_usd, meta = payload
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
            # Safe pause: zero retry consumption, no halt, deterministic key preserved for Navasini/Karan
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
            st["halted"] = f"solar_explorer: request rejected {MAX_ATTEMPTS}x ({intent})"
        self.save()
        return f"{intent}: {status}"
