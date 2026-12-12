"""`gs` - Albion Ground Segment command line.

  gs status                      $0 handshake + local DB / mission summary
  gs ingest                      run the persistent stream ingestor (foreground)
  gs daemon [--live] [--profile first-orbit|nev-blitz|cargo-shuttle]
                                 run the control daemon (dry-run unless --live)
  gs plan [--profile first-orbit|nev-blitz|cargo-shuttle]
                                 preview mission plan from the DB world view
  gs approvals [--all]           inspect pending Navasini/Karan approval requests & active grants
  gs approve [REQ_ID] --by navasini|karan
                                 interactive TTY-only human approval (agents blocked)
  gs revoke GRANT_ID             immediately revoke an active approval grant
  gs azimuth --target leo_return [--spaceport earth_jiuquan]
  gs transfer --from leo_return --to mars [--window 2200] [--now N] [--mode lambert]
  gs comms --node llo_depot [--tick N] [--dish-lon 100.3] [--horizon 64]
  gs fsw lint|list|show|contracts [NAME]
  gs qualify flight|autonomy ... run metered HITL test stands ($2,000 / $750)
  gs dashboard [--json]          local $0 operational dashboard from SQLite
  gs markets [--node N]          macro demand curves + P2P orderbook summary from SQLite
  gs rfps                        open sealed-bid RFPs from SQLite
  gs nev                         NEV & revenue trend report from SQLite
  gs playbook [--json]           offline $0 winning NEV playbook & 4-curve allocator from SQLite
  gs mcp                         run the local $0 stdio JSON-RPC 2.0 MCP server
  gs qualify twin [--runs 25]   $0 Monte Carlo qualification of ascent + booster in the local twin
  gs fly [--wind 19.4] [--payload 0]   one $0 launch in the local flight simulator
  gs rehearse [--weather scrub,clear]  $0 end-to-end first-orbit rehearsal (pretend server)
  gs resync --yes                one compact cold-recovery snapshot (DSN-metered: 2 free / 16 ticks)
  gs ephem-check                 ephemeris residuals vs catalog state vectors
  gs catalog-refresh             re-download /v1/catalog into spacerace-docs/
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import signal
import sys
from pathlib import Path

from .config import ROOT, _load_dotenv, load_config


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)


def _local_db_path() -> Path:
    dot = _load_dotenv(ROOT / ".env")
    p = os.environ.get("SPACERACE_DB") or dot.get("SPACERACE_DB") or str(ROOT / "data" / "groundseg.sqlite3")
    return Path(p)


def _local_db():
    from .db import GroundDB
    return GroundDB(_local_db_path())


def _deps(need_client: bool = True):
    from .client import SpaceRaceClient
    from .db import GroundDB
    if not need_client:
        return None, _local_db(), None
    cfg = load_config()
    db = GroundDB(cfg.db_path)
    return cfg, db, SpaceRaceClient(cfg)


def cmd_status(a) -> int:
    from .daemon.world import build_world
    cfg, db, client = _deps()
    who = client.whoami()
    health = client.health()
    w = build_world(db)
    out = {
        "config": cfg.redacted(),
        "server": {k: health.get(k) for k in ("tick", "paused", "tick_ms", "companies", "world_id")},
        "company": {k: who.get(k) for k in ("company_id", "name", "cash_usd", "net_economic_value",
                                             "home_spaceport_id", "stream_latest_seq", "connected")},
        "db": {"cursor": db.cursor(), "packets": db.counts(), "ingest_age_s": w.ingest_age_s,
               "snapshot_tick": w.snapshot_tick, "pulse_tick": w.pulse_tick},
        "weather": w.weather,
        "assemblies": {k: {"node": v.node_id, "in_transit": v.in_transit, "fuel_t": v.fuel_total_t,
                           "tier": v.link_tier} for k, v in w.assemblies.items()},
        "missions": {k: db.get_meta(k) for k in ("mission:first_orbit", "mission:first_orbit:dryrun")},
        "daemon_heartbeat": db.get_meta("daemon_heartbeat"),
    }
    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_ingest(a) -> int:
    from .ingest import StreamIngestor
    cfg, db, client = _deps()
    ing = StreamIngestor(cfg, db, client, auto_resync=not a.no_resync,
                         record_markets_every_s=0 if a.no_markets else a.markets_every)

    async def main():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, ing.stop)
            except NotImplementedError:
                pass
        await ing.run_forever()

    asyncio.run(main())
    logging.getLogger("groundseg").info("ingestor stopped: %s", ing.stats)
    return 0


def _mission(a, db, client, live: bool):
    from .daemon.control import Dispatcher, FirstOrbitConfig, FirstOrbitMission, load_catalog
    cfg = FirstOrbitConfig(destination=a.destination, allow_unqualified=a.allow_unqualified,
                           allow_caution_weather=a.allow_caution, recover_booster=not a.expend_booster,
                           cash_floor_usd=a.cash_floor)
    dx = Dispatcher(db, client, live)
    return FirstOrbitMission(cfg, db, dx, load_catalog()), dx


def _cargo(a, db, client, live):
    from .daemon.biopharma import BiopharmaShuttle, campaign
    from .daemon.control import Dispatcher, load_catalog

    catalog = load_catalog()
    return BiopharmaShuttle(campaign(catalog, cash_floor=a.cash_floor), db, Dispatcher(db, client, live), catalog)


def _safe_grant_dict(grant) -> dict:
    d = grant.as_dict()
    sig = d.pop("signature", None)
    d["signed"] = bool(sig)
    return d


def cmd_daemon(a) -> int:
    from .daemon.control import Daemon, Dispatcher, FaultResponder, FirstOrbitConfig, load_catalog
    from .daemon.missions import FleetScheduler
    _, db, client = _deps()
    if a.live and not a.i_understand_live:
        print("--live posts real actions that spend in-game cash. Re-run with --live --i-understand-live.",
              file=sys.stderr)
        return 2
    profile = getattr(a, "profile", "first-orbit")
    if profile == "cargo-shuttle":
        # Exclusive use of the lifter and capsule. Do not run a competing first
        # orbit, fleet build or zero-G return mission against the same hardware.
        cargo = _cargo(a, db, client, a.live)
        missions = [FleetScheduler(cargo.dx, [(10, cargo)])]
    elif profile == "nev-blitz":
        from .daemon.nev_blitz import NevBlitzConfig, build_nev_blitz_scheduler
        cat = load_catalog()
        dx = Dispatcher(db, client, a.live)
        fo_cfg = FirstOrbitConfig(
            destination=a.destination,
            allow_unqualified=a.allow_unqualified,
            allow_caution_weather=a.allow_caution,
            recover_booster=not a.expend_booster,
            cash_floor_usd=a.cash_floor,
        )
        blitz_cfg = NevBlitzConfig(
            cash_floor_usd=a.cash_floor,
            allow_unqualified=a.allow_unqualified,
        )
        missions = [build_nev_blitz_scheduler(db, dx, cat, first_orbit_cfg=fo_cfg, blitz_cfg=blitz_cfg)]
    else:
        m, dx = _mission(a, db, client, a.live)
        missions = [m]
        if getattr(a, "fault_responder", False):
            fr = FaultResponder(db, dx, allow_unqualified_autonomy=a.allow_unqualified)
            missions = [FleetScheduler(dx, [(10, m)], fault_responder=fr)]
    Daemon(db, client, live=a.live, missions=missions, period_s=a.period).run(iterations=a.iterations)
    return 0


def cmd_plan(a) -> int:
    from .daemon.world import build_world
    _, db, _ = _deps(need_client=False)
    profile = getattr(a, "profile", "first-orbit")
    if profile == "cargo-shuttle":
        try:
            print(json.dumps(_cargo(a, db, None, False).progress(build_world(db)), indent=2, allow_nan=False))
        finally:
            db.close()
        return 0
    if profile == "nev-blitz":
        from .daemon.control import load_catalog
        from .daemon.nev_blitz import NevBlitzConfig, plan_nev_blitz
        blitz_cfg = NevBlitzConfig(
            cash_floor_usd=a.cash_floor,
            allow_unqualified=a.allow_unqualified,
        )
        out = plan_nev_blitz(db, load_catalog(), blitz_cfg=blitz_cfg)
        print(json.dumps(out, indent=2, default=str))
        return 0
    m, _ = _mission(a, db, None, live=False)
    w = build_world(db)
    print(json.dumps({"tick": w.tick, "mission_step": m.state.get("step"), "preview": m.preview(w)}, indent=2,
                     default=str))
    return 0


def cmd_approvals(a) -> int:
    from .approval import ApprovalGate, authorized_approvers
    db = _local_db()
    try:
        gate = ApprovalGate(db)
        reqs = gate.list_requests(status=None if a.all else "pending")
        grants = [_safe_grant_dict(g) for g in gate.list_grants(active_only=not a.all)]
    finally:
        db.close()
    out = {
        "authorized_approvers": sorted(n for n in authorized_approvers() if n != "karen"),
        "pending_requests": reqs,
        "active_grants": grants,
    }
    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_approve(a) -> int:
    from .approval import ApprovalGate, prompt_human_approval
    db = _local_db()
    try:
        gate = ApprovalGate(db)
        req_id = a.request_id
        scopes: tuple[str, ...]
        max_usd = float(a.max_usd) if a.max_usd is not None else 0.0
        reason = a.reason or ""
        if req_id:
            req = gate.get_request(req_id)
            if req is None:
                print(f"approval request {req_id!r} not found", file=sys.stderr)
                return 2
            req_scopes = tuple(json.loads(req["scopes"]))
            if a.scope:
                scopes = tuple(sorted(set(s.strip().lower() for s in a.scope.split(",") if s.strip()) | set(req_scopes)))
            else:
                scopes = req_scopes
            max_usd = max(max_usd, float(req["estimated_usd"] or 0.0))
            if not reason:
                reason = req.get("intent") or req.get("summary") or ""
        else:
            raw_scope = a.scope or "launch,spend"
            scopes = tuple(sorted({s.strip().lower() for s in raw_scope.split(",") if s.strip()}))
        try:
            grant = prompt_human_approval(
                gate,
                approver=a.by,
                scopes=scopes,
                max_usd=max_usd,
                ttl_seconds=float(a.ttl_minutes) * 60.0,
                reason=reason,
                request_id=req_id,
            )
        except (PermissionError, ValueError, KeyError) as exc:
            print(f"APPROVAL DENIED: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(_safe_grant_dict(grant), indent=2, default=str))
        return 0
    finally:
        db.close()


def cmd_revoke(a) -> int:
    from .approval import ApprovalGate
    db = _local_db()
    try:
        gate = ApprovalGate(db)
        revoked = gate.revoke_grant(a.grant_id)
    finally:
        db.close()
    print(json.dumps({"grant_id": a.grant_id, "revoked": revoked}, indent=2))
    return 0 if revoked else 1


def cmd_azimuth(a) -> int:
    from .astro.azimuth import solve_azimuth
    from .daemon.control import load_catalog
    cat = load_catalog()
    ports = {p["id"]: p for p in cat["earth_spaceports"]}
    nodes = {n["id"]: n for n in cat["nodes"]}
    sp = a.spaceport
    if not sp:
        db = _local_db()
        try:
            sp = db.get_meta("home_spaceport_id") or "earth_jiuquan"
        finally:
            db.close()
    port, el = ports[sp], nodes[a.target]["orbital_elements"]
    sol = solve_azimuth(port["lat_deg"], float(el["inc_deg"]), port["min_azimuth_deg"], port["max_azimuth_deg"],
                        float(el["a"]))
    print(json.dumps({"spaceport": sp, "target": a.target, **sol.as_dict()}, indent=2))
    return 0


def cmd_transfer(a) -> int:
    from .astro.transfer import TransferPlanner
    from .daemon.control import load_catalog
    tp = TransferPlanner(load_catalog())
    step = max(1, a.window // 80) if a.window else 1
    s = tp.plan(a.from_node, a.to_node, a.now, window_ticks=a.window, depart_step=step,
                transfer_mode=a.mode, max_dv_ms=a.max_dv)
    if s is None:
        print("no feasible transfer in the searched window", file=sys.stderr)
        return 1
    d = s.as_dict()
    d["launch_transit"] = {"kind": "launch_transit", "destination_node": a.to_node,
                           "tof_hours": round(s.tof_hours, 3), "transfer_mode": a.mode,
                           "note": f"send at tick {s.depart_tick - 1} (executes at boundary {s.depart_tick})"}
    print(json.dumps(d, indent=2))
    return 0


def cmd_comms(a) -> int:
    from .astro.comms import CommsPredictor
    from .daemon.control import load_catalog
    cat = load_catalog()
    ports = {p["id"]: p for p in cat["earth_spaceports"]}
    dish_lons = list(a.dish_lon or [])
    tick = a.tick
    if not dish_lons or tick is None:
        db = _local_db()
        try:
            if tick is None:
                pulse = db.latest_pulse() or {}
                tick = int(pulse.get("tick") or 0)
            if not dish_lons:
                sp = db.get_meta("home_spaceport_id") or "earth_jiuquan"
                if sp in ports:
                    dish_lons = [float(ports[sp]["lon_deg"])]
                else:
                    dish_lons = [100.298]
        finally:
            db.close()
    pred = CommsPredictor(cat)
    now_link = pred.predict_link(a.node, tick, dish_lons, dish_mbps=a.dish_mbps,
                                 has_lunar_relay=a.lunar_relay, has_noncollinear_relay=a.deep_relay)
    nxt = pred.next_high_gain_pass(a.node, tick, dish_lons, horizon_ticks=a.horizon, dish_mbps=a.dish_mbps,
                                   has_lunar_relay=a.lunar_relay, has_noncollinear_relay=a.deep_relay)
    print(json.dumps({"current": now_link.as_dict(), "next_high_gain_pass": nxt.as_dict()}, indent=2))
    return 0


def cmd_fsw(a) -> int:
    from .fsw import registry
    progs = registry.load_manifest()
    if a.action == "list":
        for p in progs:
            print(f"{p.version_name:32s} {p.phase or p.kind:18s} qualified={p.qualified} {p.notes}")
        return 0
    if a.action == "lint":
        bad = 0
        for p in progs:
            r = p.lint()
            bad += not r.ok
            print(f"{p.version_name}: {'OK' if r.ok else 'FAIL'} {r.size_bytes} B", *r.errors, *r.warnings, sep="\n  ")
        return 1 if bad else 0
    if a.action == "contracts":
        bad_map = registry.check_all_contracts()
        if not bad_map:
            print(f"OK: all {len(progs)} programs pass lint and empty-telemetry command contracts")
            return 0
        for name, errs in bad_map.items():
            print(f"FAIL {name}: " + "; ".join(errs), file=sys.stderr)
        return 1
    if a.action == "show":
        print(registry.get(a.name).source)
        return 0
    return 2


def cmd_qualify(a) -> int:
    from .approval import ApprovalGate, HumanApprovalRequired, prompt_human_approval
    from .fsw import qualify as Q
    _, db, client = _deps(need_client=True)
    gate = ApprovalGate(db)
    if a.stand == "flight":
        seeds: tuple[int | None, ...] = (None,)
        if a.seeds:
            seeds = tuple(None if s.strip().lower() in ("none", "nominal", "") else int(s.strip())
                          for s in a.seeds.split(","))
        worst_usd = Q.estimate_qualification_cost("flight", len(seeds))
        grant = gate.find_valid_grant(("hitl",), estimated_usd=worst_usd)
        if grant is None and getattr(a, "approver", None):
            try:
                grant = prompt_human_approval(
                    gate,
                    approver=a.approver,
                    scopes=("hitl",),
                    max_usd=worst_usd,
                    ttl_seconds=float(getattr(a, "ttl_minutes", 30.0)) * 60.0,
                    reason=f"CLI qualify flight {a.name} ({len(seeds)} run(s))",
                )
            except (PermissionError, ValueError) as exc:
                print(f"APPROVAL DENIED: {exc}", file=sys.stderr)
                return 2
        try:
            rep = Q.qualify_flight(
                db, client, a.name, a.blueprint,
                body_node_id=a.body, spaceport_id=a.spaceport, wind_shear_ms=a.wind_shear,
                launch_azimuth_deg=a.az, payload_mass_t=a.payload,
                booster_program_name=a.booster, entry_speed_ms=a.entry_speed,
                entry_fpa_deg=a.entry_fpa, fuel_fraction=a.fuel_fraction,
                seeds=seeds, accept_fee_usd=a.accept_fee, promote_on_pass=a.promote,
                approval=grant, approval_gate=gate,
            )
        except HumanApprovalRequired as exc:
            print(f"APPROVAL REQUIRED (request_id={exc.request_id}): {exc}", file=sys.stderr)
            return 2
        except PermissionError as exc:
            print(f"PERMISSION DENIED: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(rep, indent=2, default=str))
        return 0 if rep.get("passed") else 1
    if a.stand == "autonomy":
        scenarios = tuple(s.strip() for s in a.scenarios.split(",") if s.strip()) if a.scenarios else Q.AUTONOMY_SCENARIOS
        worst_usd = Q.estimate_qualification_cost("autonomy", len(scenarios))
        grant = gate.find_valid_grant(("hitl",), estimated_usd=worst_usd)
        if grant is None and getattr(a, "approver", None):
            try:
                grant = prompt_human_approval(
                    gate,
                    approver=a.approver,
                    scopes=("hitl",),
                    max_usd=worst_usd,
                    ttl_seconds=float(getattr(a, "ttl_minutes", 30.0)) * 60.0,
                    reason=f"CLI qualify autonomy {a.name} ({len(scenarios)} scenario(s))",
                )
            except (PermissionError, ValueError) as exc:
                print(f"APPROVAL DENIED: {exc}", file=sys.stderr)
                return 2
        try:
            rep = Q.qualify_autonomy(
                db, client, a.name,
                scenarios=scenarios, ticks=a.ticks, seed=a.seed,
                accept_fee_usd=a.accept_fee, promote_on_pass=a.promote,
                approval=grant, approval_gate=gate,
            )
        except HumanApprovalRequired as exc:
            print(f"APPROVAL REQUIRED (request_id={exc.request_id}): {exc}", file=sys.stderr)
            return 2
        except PermissionError as exc:
            print(f"PERMISSION DENIED: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(rep, indent=2, default=str))
        return 0 if rep.get("passed") else 1
    return 2


def cmd_dashboard(a) -> int:
    from .daemon.control import load_catalog
    from .strategy.dashboard import build_dashboard, format_dashboard_text
    db = _local_db()
    try:
        rep = build_dashboard(db, load_catalog())
    finally:
        db.close()
    if a.json:
        print(json.dumps(rep, indent=2, default=str))
    else:
        print(format_dashboard_text(rep))
    return 0


def cmd_markets(a) -> int:
    from .strategy.markets import analyze_macro_curves, orderbook_summary
    db = _local_db()
    try:
        out = {
            "macro": analyze_macro_curves(db),
            "orderbook": orderbook_summary(db, node_id=a.node, commodity=a.commodity),
        }
    finally:
        db.close()
    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_rfps(a) -> int:
    from .strategy.rfps import list_open_rfps
    db = _local_db()
    try:
        out = list_open_rfps(db, current_tick=a.tick)
    finally:
        db.close()
    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_nev(a) -> int:
    from .strategy.revenue import nev_report
    db = _local_db()
    try:
        out = nev_report(db)
    finally:
        db.close()
    print(json.dumps(out, indent=2, default=str))
    return 0


def _format_playbook_text(rep: dict) -> str:
    lines = [
        f"=== ALBION WINNING NEV PLAYBOOK (tick={rep.get('tick')}, port={rep.get('home_spaceport_id')}) ===",
        (
            f"Cash: ${float(rep.get('available_cash_usd') or 0.0):,.0f} | "
            f"Credit headroom: ${float(rep.get('credit_headroom_usd') or 0.0):,.0f} | "
            f"Orbit: {bool(rep.get('earth_orbit_achieved'))} | "
            f"Recovered boosters: {int(rep.get('recovered_boosters') or 0)}"
        ),
    ]
    ranked = rep.get("ranked_plays") or []
    lines.append(f"\nRanked Plays ({len(ranked)}):")
    for idx, p in enumerate(ranked, 1):
        if isinstance(p, dict):
            name = p.get("name") or p.get("title") or p.get("play_id") or p.get("kind") or f"play-{idx}"
            curve = p.get("curve") or p.get("category") or ""
            score = p.get("score")
            cost = p.get("est_cost_usd") if p.get("est_cost_usd") is not None else p.get("capex_usd")
            payback = p.get("payback_ticks")
            parts = [f"  {idx}. {name}"]
            if curve:
                parts.append(f"[{curve}]")
            if score is not None:
                parts.append(f"score={float(score):.2f}")
            if cost is not None:
                parts.append(f"cost=${float(cost):,.0f}")
            if payback is not None:
                parts.append(f"payback={float(payback):.1f}t")
            lines.append(" ".join(parts))
            reason = p.get("reason") or p.get("summary")
            if reason:
                lines.append(f"     {reason}")
        else:
            lines.append(f"  {idx}. {p}")
    alerts = rep.get("diversification_alerts") or []
    if alerts:
        lines.append("\nDiversification Alerts:")
        for al in alerts:
            lines.append(f"  - {al}")
    reminder = rep.get("approval_reminder")
    if reminder:
        lines.append(f"\nApproval Gate: {reminder}")
    return "\n".join(lines)


def cmd_playbook(a) -> int:
    from .daemon.control import load_catalog
    from .strategy.playbook import recommend_next_plays
    db = _local_db()
    try:
        rep = recommend_next_plays(db, load_catalog())
    finally:
        db.close()
    if a.json:
        print(json.dumps(rep, indent=2, default=str))
    else:
        print(_format_playbook_text(rep))
    return 0


def cmd_mcp(a) -> int:
    from .daemon.control import load_catalog
    from .mcp_server import serve_stdio
    db = _local_db()
    try:
        serve_stdio(db, load_catalog())
    finally:
        db.close()
    return 0


def cmd_fly(a) -> int:
    from .twin.tune import fly, home_config, program_sources, starter_vehicle
    asc, boo = program_sources()
    r = fly(starter_vehicle(), home_config(live_wind_shear_ms=a.wind, payload_t=a.payload), asc,
            None if a.no_booster else boo)
    out = r.summary()
    out["events"] = r.events + ([f"BOOSTER: {e}" for e in r.booster.events] if r.booster else [])
    print(json.dumps(out, indent=2))
    return 0 if r.ok else 1


def cmd_qualify_twin(a) -> int:
    from .twin.tune import qualify_launch_stack
    rec = qualify_launch_stack(runs_per_scenario=a.runs, write=not a.dry)
    for name, r in rec["scenarios"].items():
        print(f"{name:20s} orbit {r['orbit_success']}/{r['runs']}  booster {r['booster_landed']}/"
              f"{r['booster_attempts']}  peak q {r['peak_q_max']:.0f} Pa  peak g {r['peak_g_max']:.2f}  "
              f"S2 margin {r['s2_prop_left_t_min']} t  {r['failures'] + r['booster_failures'] or ''}")
    print("PASSED - programs marked qualified (sha-locked)" if rec["passed"] and not a.dry
          else "PASSED (dry, nothing written)" if rec["passed"] else "FAILED - not qualified")
    return 0 if rec["passed"] else 1


def cmd_rehearse(a) -> int:
    import tempfile
    from pathlib import Path
    from .daemon.control import load_catalog
    from .db import GroundDB
    from .rehearsal import rehearse_first_orbit
    snap = json.loads((ROOT / "tests" / "fixture_telemetry_t0.json").read_text())
    path = Path(a.db) if a.db else Path(tempfile.mkdtemp(prefix="gs-rehearsal-")) / "rehearsal.sqlite3"
    r = rehearse_first_orbit(GroundDB(path), snap, load_catalog(), allow_unqualified=a.allow_unqualified,
                             weather_script=a.weather.split(",") if a.weather else None)
    for t, m in r["server_log"]:
        print(f"tick {t:>3}  server  {m}")
    for t, m in r["daemon_timeline"]:
        print(f"tick {t:>3}  daemon  {m}")
    print(f"\nresult: {r['final_step']}  halted={r['halted']}  pretend spend ${r['sim_cash_spent_usd']:,.0f}  "
          f"(rehearsal DB: {path})")
    return 0 if r["final_step"] == "done" else 1


def _call_telemetry_snapshot(client, *, compact: bool, approval):
    try:
        sig = inspect.signature(client.telemetry_snapshot)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs = {"compact": compact, "i_accept_dsn_metering": True}
        if has_var_kw or "approval" in params:
            kwargs["approval"] = approval
        if has_var_kw or "require_approval" in params:
            kwargs["require_approval"] = True
        return client.telemetry_snapshot(**kwargs)
    except (TypeError, ValueError):
        return client.telemetry_snapshot(compact=compact, i_accept_dsn_metering=True)


def cmd_resync(a) -> int:
    from .approval import ApprovalGate, HumanApprovalRequired, prompt_human_approval
    cfg, db, client = _deps()
    if not a.yes:
        print("cold-recovery snapshots are DSN-metered (2 compact free per 16 ticks); pass --yes", file=sys.stderr)
        return 2
    compact = not getattr(a, "full", False)
    gate = ApprovalGate(db)
    grant = gate.find_valid_grant(("resync",))
    if grant is None and getattr(a, "approver", None):
        try:
            grant = prompt_human_approval(
                gate,
                approver=a.approver,
                scopes=("resync",),
                max_usd=25000.0 if not compact else 0.0,
                ttl_seconds=1800.0,
                reason=f"CLI cold-recovery resync ({'compact' if compact else 'full'})",
            )
        except (PermissionError, ValueError) as exc:
            print(f"APPROVAL DENIED: {exc}", file=sys.stderr)
            return 2
    if grant is None:
        req_id = gate.record_request(
            scopes=("resync",),
            intent=f"cold-recovery resync ({'compact' if compact else 'full'})",
            summary=f"DSN-metered telemetry snapshot (compact={compact})",
            estimated_usd=0.0 if compact else 25000.0,
        )
        print(
            f"APPROVAL REQUIRED (request_id={req_id}): Human approval from Navasini or Karan is required "
            f"for cold-recovery resyncs. Run: gs approve {req_id} --by navasini|karan",
            file=sys.stderr,
        )
        return 2
    try:
        snap = _call_telemetry_snapshot(client, compact=compact, approval=grant)
    except HumanApprovalRequired as exc:
        print(f"APPROVAL REQUIRED: {exc}", file=sys.stderr)
        return 2
    snap.pop("team", None)
    if isinstance(snap.get("company"), dict):
        snap["company"].pop("team_hash", None)
    db.save_state_snapshot(int(snap.get("tick", 0)), compact, snap)
    fee = float(snap.get("dsn_downlink_fee_charged") or 0.0)
    if fee > 0.0:
        gate.consume(grant, fee)
    print(json.dumps({"tick": snap.get("tick"), "dsn_fee": snap.get("dsn_downlink_fee_charged"),
                      "assemblies": list((snap.get("assemblies") or {}).keys())}, indent=2))
    return 0


def cmd_ephem(a) -> int:
    from .astro.kepler import validate_against_catalog
    from .daemon.control import load_catalog
    for nid, err, frac in validate_against_catalog(load_catalog()):
        print(f"{nid:26s} {err:14.1f} km  ({frac:.2e} of earth distance)")
    return 0


def cmd_catalog(a) -> int:
    _, _, client = _deps()
    cat = client.catalog()
    (ROOT / "spacerace-docs" / "catalog.json").write_text(json.dumps(cat))
    print(f"catalog saved (tick {cat.get('tick')}, {len(cat.get('nodes', []))} nodes)")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="gs", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(fn=cmd_status)
    s = sub.add_parser("ingest")
    s.add_argument("--no-resync", action="store_true", help="never pull cold-recovery snapshots automatically")
    s.add_argument("--no-markets", action="store_true")
    s.add_argument("--markets-every", type=float, default=10.0)
    s.set_defaults(fn=cmd_ingest)

    def mission_args(sp):
        sp.add_argument("--profile", choices=["first-orbit", "nev-blitz", "cargo-shuttle"], default="first-orbit",
                        help="automation profile (default: first-orbit)")
        sp.add_argument("--destination", default="leo_return")
        sp.add_argument("--allow-unqualified", action="store_true", help="bind flight software not yet qualified")
        sp.add_argument("--allow-caution", action="store_true", help="launch in 'caution' weather")
        sp.add_argument("--expend-booster", action="store_true", help="skip booster recovery software")
        sp.add_argument("--cash-floor", type=float, default=750_000.0)

    s = sub.add_parser("daemon")
    mission_args(s)
    s.add_argument("--live", action="store_true")
    s.add_argument("--i-understand-live", action="store_true")
    s.add_argument("--fault-responder", action="store_true", help="enable FleetScheduler + automated FaultResponder")
    s.add_argument("--iterations", type=int, default=None)
    s.add_argument("--period", type=float, default=1.0)
    s.set_defaults(fn=cmd_daemon)
    s = sub.add_parser("plan")
    mission_args(s)
    s.set_defaults(fn=cmd_plan)

    s = sub.add_parser("approvals")
    s.add_argument("--all", action="store_true", help="include resolved requests and expired/revoked grants")
    s.set_defaults(fn=cmd_approvals)
    s = sub.add_parser("approve")
    s.add_argument("request_id", nargs="?", default=None, help="specific pending request ID (e.g. req-a1b2c3d4)")
    s.add_argument("--by", required=True, help="authorized human approver: navasini or karan")
    s.add_argument("--scope", default=None, help="comma-separated scopes: launch,spend,hitl,resync,all")
    s.add_argument("--max-usd", type=float, default=None, help="maximum USD budget for this grant")
    s.add_argument("--ttl-minutes", type=float, default=30.0, help="grant expiration in minutes (default: 30)")
    s.add_argument("--reason", default="", help="operator justification recorded in audit log")
    s.set_defaults(fn=cmd_approve)
    s = sub.add_parser("revoke")
    s.add_argument("grant_id", help="grant ID to revoke (e.g. apr-...)")
    s.set_defaults(fn=cmd_revoke)

    s = sub.add_parser("azimuth")
    s.add_argument("--target", required=True)
    s.add_argument("--spaceport")
    s.set_defaults(fn=cmd_azimuth)
    s = sub.add_parser("transfer")
    s.add_argument("--from", dest="from_node", required=True)
    s.add_argument("--to", dest="to_node", required=True)
    s.add_argument("--now", type=int, default=0)
    s.add_argument("--window", type=int, default=0)
    s.add_argument("--mode", choices=["lambert", "hohmann", "fast_burn", "low_energy"], default="lambert")
    s.add_argument("--max-dv", type=float, default=None)
    s.set_defaults(fn=cmd_transfer)
    s = sub.add_parser("comms")
    s.add_argument("--node", required=True)
    s.add_argument("--tick", type=int, default=None)
    s.add_argument("--dish-lon", type=float, action="append")
    s.add_argument("--dish-mbps", type=float, default=150.0)
    s.add_argument("--horizon", type=int, default=64)
    s.add_argument("--lunar-relay", action="store_true")
    s.add_argument("--deep-relay", action="store_true")
    s.set_defaults(fn=cmd_comms)

    s = sub.add_parser("fsw")
    s.add_argument("action", choices=["lint", "list", "show", "contracts"])
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_fsw)

    s = sub.add_parser("qualify")
    qsub = s.add_subparsers(dest="stand", required=True)
    qf = qsub.add_parser("flight")
    qf.add_argument("name")
    qf.add_argument("--blueprint", required=True)
    qf.add_argument("--body", default="earth")
    qf.add_argument("--spaceport", default=None)
    qf.add_argument("--wind-shear", type=float, default=None)
    qf.add_argument("--az", type=float, default=None)
    qf.add_argument("--payload", type=float, default=0.0)
    qf.add_argument("--booster", default=None)
    qf.add_argument("--entry-speed", type=float, default=None)
    qf.add_argument("--entry-fpa", type=float, default=None)
    qf.add_argument("--fuel-fraction", type=float, default=None)
    qf.add_argument("--seeds", default=None, help="comma-separated dispersion seeds, e.g. 'none,1,2'")
    qf.add_argument("--accept-fee", type=float, default=0.0, help="explicit USD fee budget ($2,000/run)")
    qf.add_argument("--promote", action="store_true", help="set qualified=true in manifest.json on full pass")
    qf.add_argument("--approver", default=None, help="inline interactive TTY human approver: navasini|karan")
    qf.add_argument("--ttl-minutes", type=float, default=30.0, help="inline approval TTL in minutes (default: 30)")
    qf.set_defaults(fn=cmd_qualify)
    qa = qsub.add_parser("autonomy")
    qa.add_argument("name")
    qa.add_argument("--scenarios", default=None, help="comma-separated scenarios (default: all 7)")
    qa.add_argument("--ticks", type=int, default=72)
    qa.add_argument("--seed", type=int, default=42)
    qa.add_argument("--accept-fee", type=float, default=0.0, help="explicit USD fee budget ($750/scenario)")
    qa.add_argument("--promote", action="store_true", help="set qualified=true in manifest.json on full pass")
    qa.add_argument("--approver", default=None, help="inline interactive TTY human approver: navasini|karan")
    qa.add_argument("--ttl-minutes", type=float, default=30.0, help="inline approval TTL in minutes (default: 30)")
    qa.set_defaults(fn=cmd_qualify)
    qt = qsub.add_parser("twin", help="$0 Monte Carlo qualification in the local flight simulator")
    qt.add_argument("--runs", type=int, default=25)
    qt.add_argument("--dry", action="store_true", help="report only; do not mark programs qualified")
    qt.set_defaults(fn=cmd_qualify_twin)

    s = sub.add_parser("dashboard")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_dashboard)
    s = sub.add_parser("markets")
    s.add_argument("--node", default=None)
    s.add_argument("--commodity", default=None)
    s.set_defaults(fn=cmd_markets)
    s = sub.add_parser("rfps")
    s.add_argument("--tick", type=int, default=None)
    s.set_defaults(fn=cmd_rfps)
    sub.add_parser("nev").set_defaults(fn=cmd_nev)
    s = sub.add_parser("playbook")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_playbook)
    sub.add_parser("mcp").set_defaults(fn=cmd_mcp)

    s = sub.add_parser("fly")
    s.add_argument("--wind", type=float, default=19.4)
    s.add_argument("--payload", type=float, default=0.0)
    s.add_argument("--no-booster", action="store_true")
    s.set_defaults(fn=cmd_fly)
    s = sub.add_parser("rehearse")
    s.add_argument("--db", help="rehearsal database path (default: new temp dir)")
    s.add_argument("--weather", help="comma list of clearance per tick, e.g. scrub,scrub,caution,clear")
    s.add_argument("--allow-unqualified", action="store_true")
    s.set_defaults(fn=cmd_rehearse)
    s = sub.add_parser("resync")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--full", action="store_true", help="request full (non-compact) snapshot")
    s.add_argument("--approver", default=None, help="inline interactive TTY human approver: navasini|karan")
    s.set_defaults(fn=cmd_resync)
    sub.add_parser("ephem-check").set_defaults(fn=cmd_ephem)
    sub.add_parser("catalog-refresh").set_defaults(fn=cmd_catalog)

    a = p.parse_args(argv)
    if getattr(a, "profile", None) == "cargo-shuttle":
        if (a.allow_unqualified or a.allow_caution or a.expend_booster or a.destination != "leo_return"
                or getattr(a, "fault_responder", False)):
            p.error("cargo-shuttle requires qualified software, clear weather, booster recovery, "
                    "leo_return and exclusive control of the route")
    _setup_logging(a.verbose)
    return int(a.fn(a) or 0)


if __name__ == "__main__":
    sys.exit(main())
