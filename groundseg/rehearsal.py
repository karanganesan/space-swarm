"""$0 end-to-end launch rehearsal.

`SimServer` stands in for the Space Race company plane: it accepts the daemon's action batches
(same validation and idempotency semantics), executes them at the next tick boundary, and writes the
resulting `action_receipt`, `telemetry_pulse` and `flight_playback` packets into a GroundDB exactly
as the stream ingestor would. Launches are flown in the local RK4 twin with whatever flight software
the daemon uploaded and bound. Nothing touches the real server.

Use a throwaway database: `gs rehearse` creates one in a temp directory.
"""
from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, field
from typing import Any

from . import actions as A
from .client import ApiError
from .db import GroundDB
from .twin.flight import FlightConfig, FlightTwin
from .twin.physics import Dispersion
from .twin.vehicle import VehicleModel
from .twin.vm import VmCompileError, VmProgram

TANKS = ("lox", "lh2", "rp1", "lch4", "xenon")


@dataclass
class SimServer:
    db: GroundDB
    snapshot: dict
    catalog: dict
    weather_script: list[str] = field(default_factory=lambda: ["scrub", "scrub", "caution", "clear"])
    wind_shear_ms: float = 19.4
    epoch: int = 1
    log: list[tuple[int, str]] = field(default_factory=list)

    def __post_init__(self):
        s = copy.deepcopy(self.snapshot)
        self.tick = int(s.get("tick", 0))
        self.cash = float(s.get("cash", 0.0))
        self.home = s.get("home_spaceport_id")
        self.assemblies: dict[str, dict] = s.get("assemblies") or {}
        self.blueprints: dict[str, dict] = s.get("blueprints") or {}
        self.inventory: dict[str, dict[str, float]] = {}
        self.programs: dict[str, dict] = {}
        self.queue: list[dict] = []
        self.keys: set[str] = set()
        self.seq = int(self.db.cursor()[1])
        self.ports = {p["id"]: p for p in self.catalog["earth_spaceports"]}
        self.nodes = {n["id"]: n for n in self.catalog["nodes"]}
        self.spent = 0.0

    # ---------------------------------------------------------------- client surface used by the daemon
    def post_actions(self, actions: list[dict], idempotency_key: str | None) -> dict:
        if idempotency_key and idempotency_key in self.keys:
            return {"ok": True, "company_id": "co-sim", "queued": 0, "deduplicated": True}
        errs = A.validate_batch(actions)
        if errs:
            raise ApiError(400, {"error": "bad_request", "details": errs}, "POST", "/v1/company/actions")
        if idempotency_key:
            self.keys.add(idempotency_key)
        self.queue.extend(copy.deepcopy(actions))
        self.log.append((self.tick, f"queued {len(actions)} action(s): " + ", ".join(a["kind"] for a in actions)))
        return {"ok": True, "company_id": "co-sim", "queued": len(actions), "deduplicated": False}

    # ---------------------------------------------------------------- world clock
    def weather(self) -> dict:
        clr = self.weather_script[min(self.tick, len(self.weather_script) - 1)] if self.weather_script else "clear"
        return {"spaceport_id": self.home, "clearance": clr, "wind_shear_ms": self.wind_shear_ms,
                "cloud_cover": 0.2, "lightning_risk": 0.05, "next_clear_eta_ticks": 0 if clr == "clear" else 1}

    def advance(self) -> None:
        """Tick boundary: execute queued actions, then emit receipts + a telemetry pulse."""
        self.tick += 1
        pkts = []
        batch, self.queue = self.queue, []
        for a in batch:
            ok, summary, created, extra = self._execute(a)
            pkts.append(self._pkt("action_receipt", {"company_id": "co-sim", "ok": ok, "summary": summary,
                                                     "created_id": created, "tick": self.tick}))
            self.log.append((self.tick, ("OK   " if ok else "FAIL ") + summary))
            pkts += extra
        pkts.append(self._pkt("telemetry_pulse", self._pulse()))
        self.db.ingest_packets(self.epoch, pkts, "sim")

    def _pkt(self, kind: str, data: dict) -> dict:
        self.seq += 1
        return {"seq": self.seq, "tick": self.tick, "kind": kind, "data": data}

    def _pulse(self) -> dict:
        return {"tick": self.tick, "cash": self.cash, "credit_debt": 0.0, "home_spaceport_id": self.home,
                "home_weather": self.weather(), "in_transit_count": 0, "command_queue_len": 0,
                "assemblies": [{"assembly_id": aid, "label": a.get("label"), "node_id": a.get("node_id"),
                                "in_transit": bool(a.get("in_transit")), "link_tier": "high_gain_pass",
                                "health": a.get("health", 1.0),
                                "fuel_t": round(sum(float(a.get(f"fuel_{k}_t") or 0) for k in TANKS), 4)}
                               for aid, a in self.assemblies.items()]}

    # ---------------------------------------------------------------- action semantics
    def _execute(self, a: dict) -> tuple[bool, str, str | None, list]:
        k = a["kind"]
        try:
            if k == "spot_trade":
                return self._spot(a)
            if k == "refuel_assembly":
                return self._refuel(a)
            if k == "upload_flight_software":
                try:
                    VmProgram(a["source"], "step")
                except VmCompileError as e:
                    return False, f"compile_error in {a['name']}: {e}", None, []
                pid = f"gnc-{len(self.programs) + 1}"
                self.programs[pid] = {"name": a["name"], "phase": a["phase"], "source": a["source"]}
                return True, f"Compiled {a['name']} ({a['phase']}) -> {pid}", pid, []
            if k == "bind_flight_software":
                pid = self._resolve_program(a["program_id"])
                asm = self.assemblies.get(a["assembly_id"])
                if pid is None or asm is None:
                    return False, f"bind failed for {a['assembly_id']}: unknown program/assembly", None, []
                asm.setdefault("flight_programs", {})[a["phase"]] = pid
                return True, f"Bound {pid} to {a['assembly_id']} for {a['phase']}", None, []
            if k == "launch_transit":
                return self._launch(a)
        except Exception as e:  # noqa: BLE001 - surface as a failed receipt, like the server
            return False, f"{k} error: {e}", None, []
        return False, f"{k} is not simulated in rehearsal", None, []

    def _resolve_program(self, pid: str) -> str | None:
        if pid in self.programs:
            return pid
        for k, p in self.programs.items():
            if p["name"] == pid:
                return k
        return None

    def _spot(self, a: dict) -> tuple[bool, str, None, list]:
        node = self.home if a["node_id"] == "earth" else a["node_id"]
        mid = float(self.catalog["spot_prices_by_hub"].get(node, {}).get(a["commodity"], 0.0))
        q = float(a["delta_tonnes"])
        cost = q * mid * 1.07 * math.exp(0.00026 * q)
        if q > 0 and cost > self.cash:
            return False, f"Insufficient cash for {q} t {a['commodity']}", None, []
        self.cash -= cost
        self.spent += cost
        inv = self.inventory.setdefault(node, {})
        inv[a["commodity"]] = inv.get(a["commodity"], 0.0) + q
        return True, f"Bought {q:.2f} t {a['commodity']} at {node} for ${cost:,.0f}", None, []

    def _refuel(self, a: dict) -> tuple[bool, str, None, list]:
        asm = self.assemblies[a["assembly_id"]]
        inv = self.inventory.setdefault(asm["node_id"], {})
        moved = []
        for c in TANKS:
            t = float(a.get(f"{c}_tonnes") or 0.0)
            if t <= 0:
                continue
            if inv.get(c, 0.0) + 1e-6 < t:
                return False, f"Refuel failed for {a['assembly_id']}: only {inv.get(c, 0):.2f} t {c} at node", None, []
            inv[c] -= t
            asm[f"fuel_{c}_t"] = float(asm.get(f"fuel_{c}_t") or 0.0) + t
            moved.append(f"{t:.2f} t {c}")
        return True, f"Refuelled {a['assembly_id']}: " + ", ".join(moved), None, []

    def _launch(self, a: dict) -> tuple[bool, str, str | None, list]:
        aid = a["assembly_id"]
        asm = self.assemblies[aid]
        port = self.ports.get(asm["node_id"])
        if port is None:
            return False, f"{aid} is not at an Earth spaceport", None, []
        az = a.get("launch_azimuth_deg")
        if az is None or not port["min_azimuth_deg"] <= az <= port["max_azimuth_deg"]:
            return False, f"launch_azimuth_deg {az} outside [{port['min_azimuth_deg']}, {port['max_azimuth_deg']}]", None, []
        wx = self.weather()
        if wx["clearance"] == "scrub" and not a.get("weather_override"):
            return False, f"Launch of {aid} held on pad: weather scrub", None, []
        progs = asm.get("flight_programs") or {}
        if "ascent" not in progs:
            return False, f"Launch of {aid} aborted: no ascent flight software bound", None, []
        veh = VehicleModel.from_blueprint(self.blueprints[asm["blueprint_id"]])
        need = veh.propellant_order(1.0)
        frac = min(float(asm.get(f"fuel_{c}_t") or 0.0) / t for c, t in need.items() if t > 0)
        dest = self.nodes[a["destination_node"]]["orbital_elements"]
        cfg = FlightConfig(lat_deg=port["lat_deg"], elevation_m=port["elevation_m"], azimuth_deg=az,
                           live_wind_shear_ms=wx["wind_shear_ms"] * (1.65 if wx["clearance"] == "scrub" else 1.0),
                           target_alt_m=(float(dest["a"]) - 6371.0) * 1000.0, fuel_fraction=min(1.0, frac),
                           dispersion=Dispersion(1.004, 0.997, 0.3))
        asc = VmProgram(self.programs[progs["ascent"]]["source"])
        boo = VmProgram(self.programs[progs["booster_landing"]]["source"]) if "booster_landing" in progs else None
        res = FlightTwin(veh, cfg).run_ascent(asc, boo)
        for c in TANKS:
            asm[f"fuel_{c}_t"] = 0.0
        tr = f"tr-sim-{self.tick}"
        flight = {"id": f"flt-sim-{self.tick}", "tick": self.tick, "assembly_id": aid, "phase": "ascent",
                  "outcome": "success" if res.ok else res.outcome, "diagnostic": res.reason,
                  "from_node": asm["node_id"], "to_node": a["destination_node"], "flight_time_s": res.t,
                  "peak_q_pa": res.peak_q_pa, "peak_g_load": res.peak_g, "achieved_apoapsis_m": res.apoapsis_m,
                  "achieved_periapsis_m": res.periapsis_m, "propellant_remaining_t": res.propellant_remaining_t,
                  "booster_recovered": bool(res.booster and res.booster.ok),
                  "booster_touchdown_ms": res.booster.touchdown_ms if res.booster else None,
                  "events": res.events + ([f"BOOSTER {res.booster.reason}"] if res.booster else [])}
        if res.ok:
            asm["node_id"] = a["destination_node"]
        else:
            asm["health"] = 0.0
        extra = [self._pkt("flight_playback", flight)]
        summary = (f"Launched {aid} -> {a['destination_node']} (azimuth {az:.2f} deg, transit {tr}): "
                   f"{flight['outcome']} - {res.reason}")
        return True, summary, tr, extra


def rehearse_first_orbit(db: GroundDB, snapshot: dict, catalog: dict, *, max_ticks: int = 40,
                         weather_script: list[str] | None = None, allow_unqualified: bool = False) -> dict:
    """Run the real FirstOrbitMission (live mode) against SimServer until done/halted."""
    from .approval import ApprovalGate
    from .daemon.control import Dispatcher, FirstOrbitConfig, FirstOrbitMission
    from .daemon.world import build_world

    snap = copy.deepcopy(snapshot)
    snap.pop("team", None)
    db.save_state_snapshot(int(snap.get("tick", 0)), True, snap)
    db.set_meta("home_spaceport_id", snap.get("home_spaceport_id"))
    if db.cursor()[0] is None:
        db.record_epoch_reset(1, None, 0, snap.get("tick", 0), "rehearsal")
    # Ephemeral local grant strictly inside the throwaway $0 SimServer rehearsal DB.
    gate = ApprovalGate(db)
    gate.issue_grant(
        approver="navasini",
        scopes=("all",),
        max_usd=5_000_000.0,
        reason="offline $0 rehearsal",
    )
    server = SimServer(db, snap, catalog, weather_script or ["scrub", "scrub", "caution", "clear"])
    mission = FirstOrbitMission(FirstOrbitConfig(allow_unqualified=allow_unqualified), db,
                                Dispatcher(db, server, live=True, approval_gate=gate), catalog)
    server.advance()  # first pulse
    timeline: list[tuple[int, str]] = []
    for _ in range(max_ticks):
        before = mission.state["step"]
        out = mission.tick(build_world(db))
        timeline.append((server.tick, f"[{before}] {out}"))
        if mission.state.get("halted") or mission.state["step"] == "done":
            break
        server.advance()
    flight = db.conn.execute("SELECT data FROM flights ORDER BY tick DESC LIMIT 1").fetchone()
    return {
        "final_step": mission.state["step"], "halted": mission.state.get("halted"),
        "ticks": server.tick, "sim_cash_spent_usd": round(server.spent, 2),
        "daemon_timeline": timeline, "server_log": server.log,
        "flight": json.loads(flight[0]) if flight else None,
    }
