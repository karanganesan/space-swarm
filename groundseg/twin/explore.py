"""Zero-hardcoding parameterized multi-world exploration sweep harness.

Sweeps flight & site autonomy programs dynamically across:
- Any or all 50 Earth spaceports from `spacerace-docs/catalog.json` (real lat, elevation, azimuth corridor)
- Any solar-system catalog node or Land-Anywhere `site:<body_id>:<lat>:<lon>` coordinate
- Any propulsion class (`kerolox`, `methalox`, `hydrolox`, `lh2_ntp`, `xenon_hall`)
- Randomized atmospheric, thrust, wind, terrain slope, boulder hazard, and thermal/FDIR dispersions.

Never hardcodes `earth_jiuquan` or `bp_starter_lifter_mk1`.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..astro.constants import BODIES
from .physics import Dispersion, VACUUM_ONLY, stage_dry_floor
from .sim import (
    FlightResult,
    _MICRO_BODIES,
    run_monte_carlo,
    simulate_ascent,
    simulate_powered_descent,
)
from .site import (
    SiteSimResult,
    environment_from_catalog,
    simulate_site_autonomy,
)
from .vehicle import StageModel, VehicleModel

_DEFAULT_CATALOG_PATH = Path(__file__).resolve().parents[2] / "spacerace-docs" / "catalog.json"
_CATALOG_CACHE: dict[str, Any] | None = None


def load_catalog(catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    global _CATALOG_CACHE
    if catalog is not None:
        return catalog
    if _CATALOG_CACHE is None:
        _CATALOG_CACHE = json.loads(_DEFAULT_CATALOG_PATH.read_text(encoding="utf-8"))
    return _CATALOG_CACHE


def list_spaceports(catalog: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return all Earth spaceports dynamically from catalog."""
    return list(load_catalog(catalog).get("earth_spaceports", []))


def resolve_spaceport(spaceport_id: str, catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    for sp in list_spaceports(catalog):
        if sp.get("id") == spaceport_id:
            return dict(sp)
    raise KeyError(f"unknown earth spaceport_id: {spaceport_id!r}")


def legal_azimuth_for_spaceport(sp: dict[str, Any], preferred_deg: float = 90.0) -> float:
    lo = float(sp.get("min_azimuth_deg", 0.0))
    hi = float(sp.get("max_azimuth_deg", 180.0))
    return min(hi, max(lo, preferred_deg))


def _site_terrain_from_coords(body_id: str, lat_deg: float, lon_deg: float) -> tuple[float, float]:
    """Deterministically derive realistic (terrain_slope_deg, boulder_hazard) for Land-Anywhere coords."""
    h = hashlib.sha256(f"{body_id}:{lat_deg:.3f}:{lon_deg:.3f}".encode()).digest()
    u1 = h[0] / 255.0
    u2 = h[1] / 255.0
    polar_bonus = 8.0 if abs(lat_deg) >= 80.0 else 0.0
    slope = min(31.0, 6.0 + 18.0 * u1 + polar_bonus)
    boulder = min(0.45, 0.05 + 0.30 * u2 + (0.05 if polar_bonus > 0.0 else 0.0))
    return round(slope, 2), round(boulder, 3)


def resolve_target_body(target_id: str, catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve ANY catalog node OR Land-Anywhere `site:<body_id>:<lat>:<lon>` target."""
    cat = load_catalog(catalog)
    nodes = {n["id"]: n for n in cat.get("nodes", [])}

    lat_deg: float | None = None
    lon_deg: float | None = None
    if target_id.startswith("site:"):
        parts = target_id.split(":")
        if len(parts) != 4:
            raise ValueError(f"invalid land-anywhere syntax: {target_id!r}")
        body_id = parts[1]
        lat_deg = float(parts[2])
        lon_deg = float(parts[3])
        node = nodes.get(body_id) or next((n for n in nodes.values() if n.get("body_id") == body_id), None)
        if node is None:
            raise KeyError(f"unknown body_id {body_id!r} in {target_id!r}")
        slope, boulder = _site_terrain_from_coords(body_id, lat_deg, lon_deg)
    else:
        if target_id not in nodes:
            raise KeyError(f"unknown catalog target_id: {target_id!r}")
        node = nodes[target_id]
        body_id = str(node.get("body_id") or target_id)
        slope, boulder = _site_terrain_from_coords(body_id, 15.0, float(len(target_id) * 17 % 360))

    # Map body_id to simulator-compatible body key
    sim_body = body_id
    if sim_body not in BODIES and sim_body not in _MICRO_BODIES:
        if float(node.get("gravity_ms2") or 0.0) < 0.05:
            sim_body = "nea_apophis"
        else:
            sim_body = "moon"

    return {
        "target_id": target_id,
        "body_id": body_id,
        "sim_body_id": sim_body,
        "kind": str(node.get("kind") or "surface"),
        "g0": float(node.get("gravity_ms2") or 0.0),
        "R_m": float(node.get("radius_km") or 1000.0) * 1000.0,
        "has_atmosphere": bool(node.get("has_atmosphere", False)),
        "ambient_temp_k": float(node.get("ambient_temp_k") or 200.0),
        "solar_flux": float(node.get("solar_flux") or 1.0),
        "terrain_slope_deg": slope,
        "boulder_hazard": boulder,
        "lat_deg": lat_deg,
        "lon_deg": lon_deg,
    }


def make_vehicle_for_propulsion(
    propellant: str,
    *,
    role: str = "lander",
    g0_ms2: float = 1.625,
    reusable: bool = False,
    vacuum_built: bool = False,
) -> VehicleModel:
    """Dynamically synthesize a physics-compliant VehicleModel for ANY propulsion class."""
    if role == "launcher":
        if propellant in VACUUM_ONLY:
            # Vacuum-only orbital vehicle for airless body ascent (e.g., Moon/Ceres NTP or asteroid SEP)
            if propellant == "lh2_ntp":
                prop_t, eng, thrust_kn, eps = 16.0, 1, 220.0, 65.0
            else:
                prop_t, eng, thrust_kn, eps = 1.2, 2, 1.5, 40.0
            dry = stage_dry_floor(prop_t, propellant, eng, thrust_kn, eps, reusable, vacuum_built=True)
            return VehicleModel(
                name=f"Dynamic-{propellant}-Ascent",
                stages=[StageModel("S1", propellant, prop_t, eng, thrust_kn, eps, reusable, dry)],
                other_dry_t=1.2,
                cargo_capacity_t=2.0,
            )

        # 2-stage Earth orbital launcher sized for kerolox, methalox, or hydrolox
        if propellant == "kerolox":
            s1_prop, s1_eng, s1_f, s1_eps = 480.0, 9, 980.0, 16.0
            s2_prop, s2_eng, s2_f, s2_eps = 135.0, 2, 620.0, 65.0
        elif propellant == "hydrolox":
            s1_prop, s1_eng, s1_f, s1_eps = 340.0, 7, 1050.0, 18.0
            s2_prop, s2_eng, s2_f, s2_eps = 95.0, 2, 580.0, 78.0
        else:  # methalox
            s1_prop, s1_eng, s1_f, s1_eps = 420.0, 9, 910.0, 16.0
            s2_prop, s2_eng, s2_f, s2_eps = 115.0, 2, 600.0, 72.0

        d1 = stage_dry_floor(s1_prop, propellant, s1_eng, s1_f, s1_eps, reusable, vacuum_built)
        d2 = stage_dry_floor(s2_prop, propellant, s2_eng, s2_f, s2_eps, False, vacuum_built)
        return VehicleModel(
            name=f"Dynamic-{propellant}-Launcher",
            stages=[
                StageModel("S1", propellant, s1_prop, s1_eng, s1_f, s1_eps, reusable, d1),
                StageModel("S2", propellant, s2_prop, s2_eng, s2_f, s2_eps, False, d2),
            ],
            fairing={"diameter_m": 4.8, "length_m": 12.5, "mass_t": 1.6, "max_q_pa": 54_000.0},
            other_dry_t=3.5,
            cargo_capacity_t=12.0,
        )

    # role == "lander" sized dynamically for target surface gravity g0_ms2
    if propellant == "xenon_hall" or g0_ms2 < 0.05:
        prop_t, eng, thrust_kn, eps = 1.2, 2, 2.5 if propellant != "xenon_hall" else 1.2, 45.0
        dry = stage_dry_floor(prop_t, propellant, eng, thrust_kn, eps, False, vacuum_built=True)
        return VehicleModel(
            name=f"Dynamic-{propellant}-MicroLander",
            stages=[StageModel("Micro-S1", propellant, prop_t, eng, thrust_kn, eps, False, dry)],
            other_dry_t=0.8,
            cargo_capacity_t=1.0,
        )

    if propellant == "lh2_ntp":
        prop_t = 14.0 if g0_ms2 > 1.0 else 6.0
        eng, thrust_kn, eps = 1, max(90.0, 45.0 * g0_ms2), 65.0
        dry = stage_dry_floor(prop_t, propellant, eng, thrust_kn, eps, False, vacuum_built=True)
        return VehicleModel(
            name=f"Dynamic-{propellant}-Lander",
            stages=[StageModel("NTP-Descent", propellant, prop_t, eng, thrust_kn, eps, False, dry)],
            other_dry_t=1.5,
            cargo_capacity_t=4.0,
        )

    # Chemical lander scaled to local gravity (Ceres 0.28 -> Moon 1.62 -> Mercury/Mars 3.72)
    prop_t = max(4.0, min(28.0, 9.0 * g0_ms2))
    eng = 2 if g0_ms2 < 2.5 else 3
    # Target wet TWR ~ 3.0..4.0 on target body
    approx_wet_t = prop_t * 1.35 + 4.5
    thrust_kn = max(18.0, (3.2 * approx_wet_t * g0_ms2) / eng)
    eps = 55.0
    dry = stage_dry_floor(prop_t, propellant, eng, thrust_kn, eps, reusable, vacuum_built)
    return VehicleModel(
        name=f"Dynamic-{propellant}-Lander",
        stages=[StageModel("Descent-S1", propellant, prop_t, eng, thrust_kn, eps, reusable, dry)],
        other_dry_t=2.2,
        cargo_capacity_t=4.0,
    )


# -----------------------------------------------------------------------------
# 1. Multi-Spaceport Earth Launch Sweep (any or all 50 catalog spaceports)
# -----------------------------------------------------------------------------

@dataclass
class SpaceportSweepEntry:
    spaceport_id: str
    lat_deg: float
    elevation_m: float
    azimuth_deg: float
    n_seeds: int
    n_passed: int
    pass_rate: float
    worst_peak_q_pa: float
    worst_peak_g: float
    failures: list[FlightResult] = field(default_factory=list)


@dataclass
class SpaceportSweepReport:
    n_spaceports: int
    n_runs: int
    n_passed: int
    pass_rate: float
    entries: list[SpaceportSweepEntry] = field(default_factory=list)

    def summary(self) -> str:
        return f"{self.n_passed}/{self.n_runs} runs ({self.pass_rate * 100:.1f}%) across {self.n_spaceports} spaceports"


def sweep_earth_spaceports(
    program: Any,
    *,
    vehicle: VehicleModel | None = None,
    booster_program: Any = None,
    spaceport_ids: list[str] | tuple[str, ...] | None = None,
    catalog: dict[str, Any] | None = None,
    n_seeds: int = 3,
    wind_range: tuple[float, float] = (0.0, 45.0),
    payload_mass_t: float = 0.0,
    target_alt_m: float = 400_000.0,
    base_seed: int = 3000,
) -> SpaceportSweepReport:
    """Sweep ascent (+ optional booster recovery) across ANY subset or all 50 Earth spaceports."""
    cat = load_catalog(catalog)
    if spaceport_ids is None:
        ports = list_spaceports(cat)
    else:
        ports = [resolve_spaceport(sid, cat) for sid in spaceport_ids]

    veh = vehicle or make_vehicle_for_propulsion("methalox", role="launcher", reusable=booster_program is not None)
    entries: list[SpaceportSweepEntry] = []
    tot_runs = 0
    tot_pass = 0

    for idx, sp in enumerate(ports):
        sid = str(sp["id"])
        lat = float(sp["lat_deg"])
        elev = float(sp.get("elevation_m") or 0.0)
        az = legal_azimuth_for_spaceport(sp, 90.0)
        rep = run_monte_carlo(
            lambda d, w, *, _lat=lat, _elev=elev, _az=az: simulate_ascent(
                veh,
                program,
                body_id="earth",
                elevation_m=_elev,
                lat_deg=_lat,
                azimuth_deg=_az,
                target_alt_m=target_alt_m,
                payload_mass_t=payload_mass_t,
                live_wind_shear_ms=w,
                disp=d,
                booster_program=booster_program,
            ),
            n_seeds=n_seeds,
            wind_range=wind_range,
            base_seed=base_seed + idx * 100,
        )
        entries.append(
            SpaceportSweepEntry(
                spaceport_id=sid,
                lat_deg=lat,
                elevation_m=elev,
                azimuth_deg=az,
                n_seeds=rep.n_seeds,
                n_passed=rep.n_passed,
                pass_rate=rep.pass_rate,
                worst_peak_q_pa=rep.worst_peak_q_pa,
                worst_peak_g=rep.worst_peak_g,
                failures=rep.failures,
            )
        )
        tot_runs += rep.n_seeds
        tot_pass += rep.n_passed

    return SpaceportSweepReport(
        n_spaceports=len(entries),
        n_runs=tot_runs,
        n_passed=tot_pass,
        pass_rate=(tot_pass / tot_runs) if tot_runs else 1.0,
        entries=entries,
    )


# -----------------------------------------------------------------------------
# 2. Multi-World Solar System Exploration & Land-Anywhere Sweep
# -----------------------------------------------------------------------------

@dataclass
class WorldExplorationEntry:
    target_id: str
    body_id: str
    g0: float
    descent_passed: int
    descent_runs: int
    worst_td_ms: float | None
    site_ok: bool | None = None
    site_result: SiteSimResult | None = None
    failures: list[FlightResult] = field(default_factory=list)


@dataclass
class WorldExplorationReport:
    n_targets: int
    n_descent_runs: int
    n_descent_passed: int
    descent_pass_rate: float
    n_site_runs: int
    n_site_passed: int
    entries: list[WorldExplorationEntry] = field(default_factory=list)

    @property
    def all_ok(self) -> bool:
        return self.n_descent_passed == self.n_descent_runs and self.n_site_passed == self.n_site_runs

    def summary(self) -> str:
        return (
            f"descent={self.n_descent_passed}/{self.n_descent_runs} ({self.descent_pass_rate * 100:.1f}%), "
            f"site={self.n_site_passed}/{self.n_site_runs} across {self.n_targets} worlds"
        )


def sweep_solar_system_sites(
    lander_program: Any,
    site_program: Any = None,
    *,
    targets: list[str] | tuple[str, ...] | None = None,
    catalog: dict[str, Any] | None = None,
    n_seeds: int = 3,
    base_seed: int = 4000,
) -> WorldExplorationReport:
    """Sweep powered descent (+ optional 72-tick site autonomy) across arbitrary worlds & Land-Anywhere sites."""
    cat = load_catalog(catalog)
    if targets is None:
        targets = (
            "shackleton_rim",
            "mars",
            "mercury",
            "belt_ceres",
            "jupiter_europa",
            "nea_apophis",
            "site:moon:-89.2:45.0",
            "site:mars:18.4:77.5",
            "site:mercury:12.0:-30.0",
        )

    entries: list[WorldExplorationEntry] = []
    d_runs = 0
    d_pass = 0
    s_runs = 0
    s_pass = 0

    for idx, tid in enumerate(targets):
        info = resolve_target_body(tid, cat)
        veh = make_vehicle_for_propulsion("methalox", role="lander", g0_ms2=info["g0"])
        rng = random.Random(base_seed + idx * 53)

        def _sim_one(disp: Dispersion, *, _info=info, _veh=veh, _rng=rng) -> FlightResult:
            slope = max(0.0, min(31.0, _info["terrain_slope_deg"] + _rng.uniform(-2.0, 2.0)))
            boulder = max(0.0, min(0.45, _info["boulder_hazard"] + _rng.uniform(-0.05, 0.05)))
            return simulate_powered_descent(
                _veh,
                lander_program,
                body_id=_info["sim_body_id"],
                terrain_slope_deg=slope,
                boulder_hazard=boulder,
                disp=disp,
            )

        rep = run_monte_carlo(_sim_one, n_seeds=n_seeds, base_seed=base_seed + idx * 100)
        d_runs += rep.n_seeds
        d_pass += rep.n_passed

        site_res: SiteSimResult | None = None
        site_ok: bool | None = None
        if site_program is not None:
            env = environment_from_catalog(tid, cat)
            sc = "high_heat" if env.r_au < 0.70 else "cme_storm"
            site_res = simulate_site_autonomy(site_program, scenario=sc, env=env, ticks=72, seed=base_seed + idx)
            site_ok = site_res.ok
            s_runs += 1
            if site_ok:
                s_pass += 1

        entries.append(
            WorldExplorationEntry(
                target_id=tid,
                body_id=info["body_id"],
                g0=info["g0"],
                descent_passed=rep.n_passed,
                descent_runs=rep.n_seeds,
                worst_td_ms=rep.worst_touchdown_speed_ms,
                site_ok=site_ok,
                site_result=site_res,
                failures=rep.failures,
            )
        )

    return WorldExplorationReport(
        n_targets=len(entries),
        n_descent_runs=d_runs,
        n_descent_passed=d_pass,
        descent_pass_rate=(d_pass / d_runs) if d_runs else 1.0,
        n_site_runs=s_runs,
        n_site_passed=s_pass,
        entries=entries,
    )


# -----------------------------------------------------------------------------
# 3. Multi-Propulsion Sweep (chemical + vacuum-only lh2_ntp & xenon_hall)
# -----------------------------------------------------------------------------

@dataclass
class PropulsionSweepReport:
    results_by_propellant: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def all_ok(self) -> bool:
        return all(bool(v.get("ok")) for v in self.results_by_propellant.values())


def sweep_propulsion_classes(
    ascent_program: Any,
    lander_program: Any,
    *,
    propellants: tuple[str, ...] = ("kerolox", "methalox", "hydrolox", "lh2_ntp", "xenon_hall"),
    catalog: dict[str, Any] | None = None,
    n_seeds: int = 3,
) -> PropulsionSweepReport:
    """Verify chemical launchers/landers plus vacuum-only `lh2_ntp` and `xenon_hall` blueprints."""
    cat = load_catalog(catalog)
    ports = list_spaceports(cat)
    # Dynamically select an equatorial spaceport from catalog (never hardcoded by id)
    eq_port = min(ports, key=lambda p: abs(float(p.get("lat_deg") or 90.0)))
    eq_lat = float(eq_port["lat_deg"])
    eq_elev = float(eq_port.get("elevation_m") or 0.0)
    eq_az = legal_azimuth_for_spaceport(eq_port, 90.0)

    out: dict[str, dict[str, Any]] = {}
    for prop in propellants:
        if prop in VACUUM_ONLY:
            # 1) Confirm vacuum-only propulsion is blocked at Earth sea-level atmosphere
            pad_veh = make_vehicle_for_propulsion(prop, role="launcher", vacuum_built=True)
            atm_check = simulate_ascent(
                pad_veh,
                ascent_program,
                body_id="earth",
                elevation_m=eq_elev,
                lat_deg=eq_lat,
                azimuth_deg=eq_az,
                max_t_s=15.0,
            )
            blocked_ok = (not atm_check.ok) and atm_check.reason == "rud_engine_atmospheric_block"
            # 2) Confirm vacuum-only propulsion flies cleanly on airless targets
            if prop == "lh2_ntp":
                vac_veh = make_vehicle_for_propulsion(prop, role="lander", g0_ms2=1.625, vacuum_built=True)
                rep = run_monte_carlo(
                    lambda d, *, _v=vac_veh: simulate_powered_descent(_v, lander_program, body_id="moon", disp=d),
                    n_seeds=n_seeds,
                )
            else:  # xenon_hall microgravity
                vac_veh = make_vehicle_for_propulsion(prop, role="lander", g0_ms2=0.0001, vacuum_built=True)
                rep = run_monte_carlo(
                    lambda d, *, _v=vac_veh: simulate_powered_descent(_v, lander_program, body_id="nea_apophis", disp=d),
                    n_seeds=n_seeds,
                )
            out[prop] = {
                "ok": blocked_ok and rep.pass_rate == 1.0,
                "atmospheric_block_enforced": blocked_ok,
                "airless_pass_rate": rep.pass_rate,
                "summary": rep.summary(),
            }
        else:
            launcher = make_vehicle_for_propulsion(prop, role="launcher", reusable=False)
            rep_asc = run_monte_carlo(
                lambda d, w, *, _v=launcher: simulate_ascent(
                    _v,
                    ascent_program,
                    body_id="earth",
                    elevation_m=eq_elev,
                    lat_deg=eq_lat,
                    azimuth_deg=eq_az,
                    live_wind_shear_ms=w,
                    disp=d,
                ),
                n_seeds=n_seeds,
                wind_range=(0.0, 35.0),
            )
            lander = make_vehicle_for_propulsion(prop, role="lander", g0_ms2=1.625)
            rep_land = run_monte_carlo(
                lambda d, *, _v=lander: simulate_powered_descent(_v, lander_program, body_id="moon", disp=d),
                n_seeds=n_seeds,
            )
            out[prop] = {
                "ok": rep_asc.pass_rate == 1.0 and rep_land.pass_rate == 1.0,
                "spaceport_id": eq_port["id"],
                "ascent_pass_rate": rep_asc.pass_rate,
                "lander_pass_rate": rep_land.pass_rate,
                "ascent_summary": rep_asc.summary(),
                "lander_summary": rep_land.summary(),
            }
    return PropulsionSweepReport(results_by_propellant=out)
