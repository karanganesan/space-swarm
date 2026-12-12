"""`gs` - Albion Ground Segment command line.

  gs status                      $0 handshake + local DB / mission summary
  gs ingest                      run the persistent stream ingestor (foreground)
  gs daemon [--live]             run the control daemon (dry-run unless --live)
  gs plan                        preview every remaining first-orbit step against the DB world view
  gs azimuth --target leo_return [--spaceport earth_jiuquan]
  gs transfer --from leo_return --to mars [--window 2200] [--now N]
  gs fsw lint|list|show NAME
  gs resync --yes                one compact cold-recovery snapshot (DSN-metered: 2 free / 16 ticks)
  gs ephem-check                 ephemeris residuals vs catalog state vectors
  gs catalog-refresh             re-download /v1/catalog into spacerace-docs/
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys

from .config import ROOT, load_config


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)


def _deps(need_client: bool = True):
    from .client import SpaceRaceClient
    from .db import GroundDB
    cfg = load_config()
    db = GroundDB(cfg.db_path)
    return cfg, db, (SpaceRaceClient(cfg) if need_client else None)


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
    return FirstOrbitMission(cfg, db, Dispatcher(db, client, live), load_catalog())


def cmd_daemon(a) -> int:
    from .daemon.control import Daemon
    _, db, client = _deps()
    if a.live and not a.i_understand_live:
        print("--live posts real actions that spend in-game cash. Re-run with --live --i-understand-live.",
              file=sys.stderr)
        return 2
    m = _mission(a, db, client, a.live)
    Daemon(db, client, live=a.live, missions=[m], period_s=a.period).run(iterations=a.iterations)
    return 0


def cmd_plan(a) -> int:
    from .daemon.world import build_world
    _, db, _ = _deps(need_client=False)
    m = _mission(a, db, None, live=False)
    w = build_world(db)
    print(json.dumps({"tick": w.tick, "mission_step": m.state.get("step"), "preview": m.preview(w)}, indent=2,
                     default=str))
    return 0


def cmd_azimuth(a) -> int:
    from .astro.azimuth import solve_azimuth
    from .daemon.control import load_catalog
    cat = load_catalog()
    ports = {p["id"]: p for p in cat["earth_spaceports"]}
    nodes = {n["id"]: n for n in cat["nodes"]}
    sp = a.spaceport
    if not sp:
        from .db import GroundDB
        sp = GroundDB(load_config().db_path).get_meta("home_spaceport_id") or "earth_jiuquan"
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
    s = tp.plan(a.from_node, a.to_node, a.now, window_ticks=a.window, depart_step=step)
    if s is None:
        print("no feasible transfer in the searched window", file=sys.stderr)
        return 1
    d = s.as_dict()
    d["launch_transit"] = {"kind": "launch_transit", "destination_node": a.to_node,
                           "tof_hours": round(s.tof_hours, 3), "transfer_mode": "lambert",
                           "note": f"send at tick {s.depart_tick - 1} (executes at boundary {s.depart_tick})"}
    print(json.dumps(d, indent=2))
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
    if a.action == "show":
        print(registry.get(a.name).source)
        return 0
    return 2


def cmd_resync(a) -> int:
    cfg, db, client = _deps()
    if not a.yes:
        print("cold-recovery snapshots are DSN-metered (2 compact free per 16 ticks); pass --yes", file=sys.stderr)
        return 2
    snap = client.telemetry_snapshot(compact=True, i_accept_dsn_metering=True)
    snap.pop("team", None)
    db.save_state_snapshot(int(snap.get("tick", 0)), True, snap)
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
        sp.add_argument("--destination", default="leo_return")
        sp.add_argument("--allow-unqualified", action="store_true", help="bind flight software not yet qualified")
        sp.add_argument("--allow-caution", action="store_true", help="launch in 'caution' weather")
        sp.add_argument("--expend-booster", action="store_true", help="skip booster recovery software")
        sp.add_argument("--cash-floor", type=float, default=750_000.0)

    s = sub.add_parser("daemon")
    mission_args(s)
    s.add_argument("--live", action="store_true")
    s.add_argument("--i-understand-live", action="store_true")
    s.add_argument("--iterations", type=int, default=None)
    s.add_argument("--period", type=float, default=1.0)
    s.set_defaults(fn=cmd_daemon)
    s = sub.add_parser("plan")
    mission_args(s)
    s.set_defaults(fn=cmd_plan)

    s = sub.add_parser("azimuth")
    s.add_argument("--target", required=True)
    s.add_argument("--spaceport")
    s.set_defaults(fn=cmd_azimuth)
    s = sub.add_parser("transfer")
    s.add_argument("--from", dest="from_node", required=True)
    s.add_argument("--to", dest="to_node", required=True)
    s.add_argument("--now", type=int, default=0)
    s.add_argument("--window", type=int, default=0)
    s.set_defaults(fn=cmd_transfer)
    s = sub.add_parser("fsw")
    s.add_argument("action", choices=["lint", "list", "show"])
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_fsw)
    s = sub.add_parser("resync")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_resync)
    sub.add_parser("ephem-check").set_defaults(fn=cmd_ephem)
    sub.add_parser("catalog-refresh").set_defaults(fn=cmd_catalog)

    a = p.parse_args(argv)
    _setup_logging(a.verbose)
    return int(a.fn(a) or 0)


if __name__ == "__main__":
    sys.exit(main())
