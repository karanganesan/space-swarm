"""Loopback HTTP interface. Only serve named assets and whitelisted JSON views."""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from groundseg.strategy.intel import redact_display

from .snapshot import readonly, snapshot

ROOT = Path(__file__).resolve().parents[1]
ASSETS = Path(__file__).with_name("assets")
STATIC = {"/": ("index.html","text/html"), "/style.css": ("style.css","text/css"),
          "/app.js": ("app.js","text/javascript"), "/mark.svg": ("mark.svg","image/svg+xml")}
VIEWS = ("/api/snapshot", "/api/markets", "/api/intel")


def report(con, view, *, catalog, demo):
    if view == "/api/snapshot":
        return snapshot(con, demo=demo)
    if view == "/api/markets":
        from groundseg.strategy.market_maker import scan_markets

        market = scan_markets(con, json.loads(catalog.read_bytes()))
        return {k:market.get(k) for k in ("tick","orderbook_tick","listings_tick","spreads",
                    "rail_arbitrage","depot_prices","warnings","earth_spaceports","rail_pairs_scanned",
                    "rail_savings","quantity_t","contracts","listing_count","books","tariffs_tick")}
    if view == "/api/intel":
        from groundseg.strategy.intel import build_intel_report

        info = build_intel_report(con)
        result = {k:info.get(k) for k in ("tick","rivals","cheapest_utilities","alerts",
                                         "contracts","warnings","source_ticks")}
        for key in ("claimable_legs", "proposals"):
            result[key] = [{k:v for k,v in row.items() if k!="action"} for row in info[key]]
        return result
    raise KeyError(view)


class GroundHTTP(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, path, port=0, *, demo=False, catalog=ROOT/"spacerace-docs/catalog.json"):
        self.db_path, self.demo, self.catalog = Path(path), demo, Path(catalog)
        super().__init__(("127.0.0.1", port), Handler)

    def query(self, view):
        if self.demo:
            from .demo import example

            with example() as con:
                return report(con, view, catalog=self.catalog, demo=True)
        if not self.db_path.is_file():
            return {"status": "waiting"}
        with readonly(self.db_path) as con:
            return report(con, view, catalog=self.catalog, demo=False)


class Handler(BaseHTTPRequestHandler):
    server_version = "SpaceSwarm"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Do not echo local company data or browser URLs.
        pass

    def send_body(self, code, mime, body):
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Cross-Origin-Resource-Policy","same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                         "form-action 'none'; style-src 'self' 'unsafe-inline'; connect-src 'self'")
        if len(body)>1600 and "gzip" in self.headers.get("Accept-Encoding",""):
            body = gzip.compress(body, compresslevel=3)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary","Accept-Encoding")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionResetError,BrokenPipeError):
            pass

    def do_GET(self):
        host = self.headers.get("Host","")
        allowed = {f"{name}:{self.server.server_port}" for name in ("127.0.0.1","localhost")}
        if (host not in allowed or self.headers.get("Origin") not in (None, "http://"+host)
                or self.headers.get("Sec-Fetch-Site") == "cross-site" and self.path.startswith("/api/")):
            return self.send_body(403, "text/plain", b"Local access only")
        path = urlsplit(self.path).path
        if path in STATIC:
            name, mime = STATIC[path]
            return self.send_body(200, mime, (ASSETS/name).read_bytes())
        if path not in VIEWS:
            return self.send_body(404,"text/plain",b"Not found")
        try:
            payload = self.server.query(path)
            buf = redact_display(json.dumps(payload,allow_nan=False,separators=(",",":"))).encode()
        except (sqlite3.Error, ValueError, OSError, TypeError, KeyError, ImportError) as exc:
            print(f"Cannot read {path} ({type(exc).__name__})",file=sys.stderr)
            return self.send_body(503, "application/json", b'{"status":"unavailable"}')
        return self.send_body(200,"application/json",buf)


def main():
    parser = argparse.ArgumentParser(description="Read the Space Swarm ground log locally")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--db",type=Path, help="SQLite log path (defaults to SPACERACE_DB or data/groundseg.sqlite3)")
    mode.add_argument("--demo",action="store_true",help="show a labeled, self-contained synthetic example")
    parser.add_argument("--catalog",type=Path,default=ROOT/"spacerace-docs/catalog.json")
    parser.add_argument("--port",type=int,default=8765)
    args=parser.parse_args()
    db = args.db or os.environ.get("SPACERACE_DB") or ROOT/"data/groundseg.sqlite3"
    if not 0<=args.port<=65535:
        parser.error("port must be between 0 and 65535")
    with GroundHTTP(db,args.port,demo=args.demo,catalog=args.catalog) as server:
        print(f"Space Swarm · {'demo' if args.demo else 'read only'} · http://127.0.0.1:{server.server_port}/",flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
