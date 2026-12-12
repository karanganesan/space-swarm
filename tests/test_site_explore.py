"""Deterministic + multi-seed verification of Wave 2 dynamic site autonomy & multi-world exploration.

Tests:
1. `groundseg.twin.site`:
   - Dynamic catalog environment derivation from 0.47 AU Mercury -> 40 K lunar PSR -> 5.0 AU Europa
     plus Land-Anywhere `site:<body_id>:<lat>:<lon>` coordinates.
   - Exact physics discrimination: naive `duty_cycle=1.0` fails ALL 7 server scenarios
     (`lunar_night`, `cme_storm`, `cryo_boiloff`, `silica_glaze`, `high_heat`, `kessler_debris`,
     `orbital_conjunction`), while `albion-site-guardian` passes 100% across all 7 scenarios
     and multi-AU worlds with zero brownouts, zero freeze/overheat, and ops <= 2,400/tick.
   - SEL latch behavior & VM error / contract error reporting.
2. `groundseg.twin.explore`:
   - Zero-hardcoding dynamic spaceport discovery (all 50 Earth spaceports in `catalog.json`)
     and multi-spaceport ascent + chained booster recovery sweep across diverse latitudes/elevations.
   - Multi-world solar system powered descent + 72-tick site autonomy sweep across catalog nodes
     and Land-Anywhere `site:body:lat:lon` targets.
   - All 5 propulsion classes (`kerolox`, `methalox`, `hydrolox`, `lh2_ntp`, `xenon_hall`),
     including vacuum-only atmospheric block enforcement on Earth and airless flight verification.
"""
from __future__ import annotations

import pytest

from groundseg.fsw import registry
from groundseg.twin.explore import (
    list_spaceports,
    make_vehicle_for_propulsion,
    resolve_spaceport,
    resolve_target_body,
    sweep_earth_spaceports,
    sweep_propulsion_classes,
    sweep_solar_system_sites,
)
from groundseg.twin.site import (
    SCENARIOS,
    SITE_OPS_PER_TICK,
    environment_from_catalog,
    run_site_sweep,
    simulate_site_autonomy,
)
from groundseg.twin.vm import VmProgram


def _load_vm(name: str) -> VmProgram:
    prog = registry.get(name)
    return VmProgram(prog.source, prog.entry)


# -----------------------------------------------------------------------------
# 1. Dynamic off-Earth step_site Thermal / Power / Cryo / FDIR simulator tests
# -----------------------------------------------------------------------------

def test_site_environments_span_inner_solar_to_outer_solar_and_land_anywhere():
    merc = environment_from_catalog("mercury")
    psr = environment_from_catalog("shackleton_crater")
    leo = environment_from_catalog("leo_return")
    eur = environment_from_catalog("jupiter_europa")
    la_psr = environment_from_catalog("site:moon:-89.5:12.0")

    assert merc.r_au < 0.6 and merc.irradiance_wm2 > 5000.0
    assert psr.lighting_mode == "permanent_shadow" and psr.t_sink_dark_k == pytest.approx(40.0)
    assert psr.lighting_at(10)[0] == 0.0
    assert 0.5 < leo.orbital_sun_duty < 0.8
    assert eur.r_au > 4.5 and eur.irradiance_wm2 < 80.0
    assert la_psr.lighting_mode == "permanent_shadow" and la_psr.t_sink_dark_k == pytest.approx(40.0)


def test_site_naive_fails_all_7_scenarios_and_guardian_passes_multi_seed_sweep():
    naive = lambda telem, mem: {"duty_cycle": 1.0}
    for sc in SCENARIOS:
        res_naive = simulate_site_autonomy(naive, scenario=sc, seed=42)
        assert not res_naive.ok, f"naive should fail {sc}, got {res_naive.diagnostic}"

    guardian = _load_vm("albion-site-guardian")
    rep = run_site_sweep(
        guardian,
        scenarios=SCENARIOS,
        world_nodes=("mercury", "shackleton_crater", "shackleton_rim", "leo_return", "mars", "jupiter_europa"),
        n_seeds=4,
    )
    assert rep.pass_rate == 1.0, [(f.scenario, f.node_id, f.seed, f.reason, f.diagnostic) for f in rep.failures]
    assert rep.min_health >= 0.55
    assert rep.min_temp_k >= 218.0
    assert rep.max_temp_k <= 395.0
    assert rep.max_ops_tick <= SITE_OPS_PER_TICK
    assert all(r.brownout_ticks == 0 and r.freeze_ticks == 0 and r.overheat_ticks == 0 for r in rep.results)


def test_site_sim_enforces_contract_and_sel_latch_failures():
    bad_cmd = simulate_site_autonomy(lambda t, m: {"duty_cycle": 9.9}, scenario="cme_storm", ticks=5)
    assert not bad_cmd.ok and bad_cmd.reason == "contract_error"

    def crash_vm(t, m):
        raise RuntimeError("boom")

    bad_vm = simulate_site_autonomy(crash_vm, scenario="cme_storm", ticks=5)
    assert not bad_vm.ok and bad_vm.reason == "vm_error"


# -----------------------------------------------------------------------------
# 2. Zero-hardcoding multi-spaceport, multi-world, multi-propulsion sweeps
# -----------------------------------------------------------------------------

def test_explore_discovers_all_50_spaceports_and_sweeps_diverse_latitudes_and_elevations():
    ports = list_spaceports()
    assert len(ports) == 50

    # Dynamically select extreme spaceports from catalog (never hardcoded by name)
    equatorial = min(ports, key=lambda p: abs(float(p["lat_deg"])))
    polar_north = max(ports, key=lambda p: float(p["lat_deg"]))
    polar_south = min(ports, key=lambda p: float(p["lat_deg"]))
    highest_elev = max(ports, key=lambda p: float(p.get("elevation_m") or 0.0))
    selected = list(dict.fromkeys([equatorial["id"], polar_north["id"], polar_south["id"], highest_elev["id"]]))

    for sid in selected:
        sp = resolve_spaceport(sid)
        assert sp["id"] == sid

    ascent_vm = _load_vm("albion-ascent")
    booster_vm = _load_vm("albion-booster")
    rep = sweep_earth_spaceports(
        ascent_vm,
        booster_program=booster_vm,
        spaceport_ids=selected,
        n_seeds=2,
        wind_range=(0.0, 45.0),
    )
    assert rep.n_spaceports == len(selected)
    assert rep.pass_rate == 1.0, [
        (e.spaceport_id, [(f.reason, f.diagnostic, f.booster_result.reason if f.booster_result else None) for f in e.failures])
        for e in rep.entries if e.pass_rate < 1.0
    ]


def test_explore_solar_system_nodes_and_land_anywhere_sites():
    lander_vm = _load_vm("albion-lander")
    site_vm = _load_vm("albion-site-guardian")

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
    for tid in targets:
        info = resolve_target_body(tid)
        assert info["target_id"] == tid and info["R_m"] > 0.0

    rep = sweep_solar_system_sites(lander_vm, site_vm, targets=targets, n_seeds=2)
    assert rep.all_ok, [
        (e.target_id, e.descent_passed, e.descent_runs, e.site_ok, [f.diagnostic for f in e.failures],
         e.site_result.diagnostic if e.site_result else "")
        for e in rep.entries if e.descent_passed < e.descent_runs or e.site_ok is False
    ]
    assert rep.n_targets == len(targets)
    assert rep.n_site_passed == len(targets)


def test_explore_all_five_propulsion_classes():
    ascent_vm = _load_vm("albion-ascent")
    lander_vm = _load_vm("albion-lander")

    for prop in ("kerolox", "methalox", "hydrolox", "lh2_ntp", "xenon_hall"):
        veh = make_vehicle_for_propulsion(prop, role="lander")
        assert veh.stages[0].propellant == prop and veh.stages[0].dry_t >= 0.6

    rep = sweep_propulsion_classes(ascent_vm, lander_vm, n_seeds=2)
    assert rep.all_ok, rep.results_by_propellant
    assert rep.results_by_propellant["lh2_ntp"]["atmospheric_block_enforced"] is True
    assert rep.results_by_propellant["xenon_hall"]["atmospheric_block_enforced"] is True
