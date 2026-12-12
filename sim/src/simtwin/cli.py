"""Offline flight lab command line."""

import argparse
import json
import os
import sys
import webbrowser
from datetime import UTC, datetime
from pathlib import Path

from groundseg.fsw import registry
from groundseg.twin.vm import VmCompileError, VmProgram

from .experiments import WEATHER, compare, crosscheck, sweep
from .flight import fly
from .model import BLUEPRINT, ROOT, SITE, Case
from .orbit import SHELLS, audit, coast, shell


def parse():
    parser = argparse.ArgumentParser(
        description="Space Race · offline Earth ascent and orbital mechanics"
    )
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("fly", "sweep", "stand", "crosscheck"):
        p = sub.add_parser(
            mode,
            help={
                "crosscheck": "compare the groundseg integration policy",
                "fly": "fly a trusted local program",
                "sweep": "repeat local flights",
                "stand": "print a stand request offline, never send it",
            }[mode],
        )
        p.add_argument(
            "script", nargs="?", default="parking", help="parking, albion-ascent or a trusted .py file"
        )
        p.add_argument("--az", type=float, default=90.0, help="azimuth in degrees")
        w = p.add_mutually_exclusive_group()
        w.add_argument("--wind", type=float, default=0.0, help="shear input in m/s")
        w.add_argument("--tick", type=int, help="use recorded shear at a tick from 800 to 828")
        p.add_argument("--payload", type=float, default=0.0, help="tonnes")
        p.add_argument("--fuel", type=float, default=1.0, help="tank fraction")
        if mode != "stand":
            p.add_argument("--target", type=float, default=220000.0, help="parking altitude in metres")
            p.add_argument("--duration", type=float, default=1200, help="simulation limit in seconds")
            if mode != "crosscheck":
                p.add_argument("--out", type=Path)
        if mode == "sweep":
            p.add_argument("--seeds", type=int, default=50)
            p.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
            p.add_argument(
                "--corners", action="store_true", help="include dispersion bounds and wind sign change"
            )
            p.add_argument("--weather", action="store_true", help="include all recorded winds")
        else:
            p.add_argument("--seed", type=int)
        if mode == "fly":
            p.add_argument("--view", action="store_true", help="open the standalone HTML replay")
    p = sub.add_parser("view", help="write an offline replay and open in browser")
    p.add_argument("file", type=Path)
    p.add_argument("--no-open", action="store_true")
    p = sub.add_parser("coast", help="propagate a successful flight in 3D")
    p.add_argument("file", type=Path)
    p.add_argument("--seconds", type=float, default=5400)
    p.add_argument("--j2", action="store_true")
    p.add_argument("--out", type=Path)
    p = sub.add_parser("shell", help="catalog state in server axes")
    p.add_argument("node", choices=sorted(SHELLS["orbital_elements"]))
    p.add_argument("tick", type=float)
    p = sub.add_parser("compare", help="diff local trace and playback JSON")
    p.add_argument("file", type=Path)
    p.add_argument("reference", type=Path)
    sub.add_parser("audit", help="catalog and NASA case 02 residuals")
    return parser.parse_args()


def encode(obj):
    return json.dumps(obj, allow_nan=False, indent=2)


def replay(run, path, launch):
    from .viewer import render

    page = path.with_suffix(".html")
    page.write_text(render(run))
    print(f"Replay  {page.resolve()}")
    if launch:
        webbrowser.open(page.resolve().as_uri())


def execute(args):
    mode = args.mode
    if mode == "audit":
        print(encode(audit()))
        return 0
    if mode == "shell":
        print(encode(shell(args.node, args.tick)))
        return 0
    if mode in ("coast", "view", "compare"):
        run = json.loads(args.file.read_text())
        if mode == "compare":
            print(encode(compare(run, json.loads(args.reference.read_text()))))
            return 0
        if mode == "view":
            replay(run, args.file, not args.no_open)
            return 0
        result = coast(run, args.seconds, j2=args.j2)
        print(encode({**result, "trajectory": result["trajectory"][-1:]}))
    else:
        if args.script == "albion-ascent":
            source = registry.get(args.script).source
        else:
            file = ROOT / "scripts/parking.py" if args.script == "parking" else Path(args.script)
            source = file.read_text()
        if args.tick is not None and args.tick not in WEATHER:
            raise ValueError("recorded weather available only at ticks 800–828")
        case = Case(
            az=args.az,
            wind=WEATHER.get(args.tick, args.wind),
            payload=args.payload,
            fuel=args.fuel,
            target=getattr(args, "target", 220000),
            seed=getattr(args, "seed", None),
            duration=getattr(args, "duration", 1200),
        )
        if mode == "crosscheck":
            report = crosscheck(source, case)
            print(encode(report))
            return int(report["frozen"]["outcome"] != report["groundseg"]["outcome"])
        if mode == "stand":
            VmProgram(source)
            request = {
                "blueprint_id": BLUEPRINT["id"],
                "phase": "ascent",
                "spaceport_id": SITE["id"],
                "launch_azimuth_deg": case.az,
                "wind_shear_ms": case.wind,
                "payload_mass_t": case.payload,
                "fuel_fraction": case.fuel,
                "script": source,
            }
            if case.seed is not None:
                request["dispersion_seed"] = case.seed
            print(encode(request))
            return 0
        if mode == "fly":
            result = fly(source, case)
            print(encode({k: v for k, v in result.items() if k != "trajectory"}))
        else:
            result = sweep(source, case, args.seeds, args.jobs, args.corners, args.weather)
            print(encode({k: v for k, v in result.items() if k != "trials"}))

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    dest = args.out or ROOT / "runs" / f"{mode}-{stamp}.json"
    if dest.suffix != ".json":
        raise ValueError("--out requires a .json filename")
    if hasattr(args, "file") and dest.resolve() == args.file.resolve():
        raise ValueError("output would overwrite input")
    dest.parent.mkdir(exist_ok=True, parents=True)
    dest.write_text(json.dumps(result, allow_nan=False, separators=(",", ":")) + "\n")
    print(f"Saved   {dest.resolve()}")
    if mode == "fly":
        replay(result, dest, args.view)
        return 0 if result["summary"]["success"] else 1
    return int(mode == "sweep" and bool(result["failures"]))


def main():
    try:
        return execute(parse())
    except (ValueError, OSError, VmCompileError, KeyError, TypeError, ArithmeticError) as exc:
        print(f"sim: {exc}", file=sys.stderr)
        return 2
