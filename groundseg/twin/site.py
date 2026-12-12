"""Zero-hardcoding dynamic 72-tick off-Earth `step_site` Thermal / Power / Cryo / FDIR simulator.

Matches /docs/physics §5 and /docs/flight-vm §3 & §4.2:
- Stefan-Boltzmann T^4 thermal bus (8 substeps/tick, louver, MLI conductive leak,
  <218 K freeze damage, <238 K cold-electrolyte battery derating, 345..410 K thermal throttle,
  >395 K runaway damage -28%/tick, <=5% health wreck).
- Second-Law Carnot ZBO cryogenics (LOX 90.2 K, LH2 20.3 K, LCH4 111.6 K, 285 kPa relief vent,
  1.15 * cryocooler_kw bus radiator rejection).
- Coolant loop A/B pinholes & failover, EDAC SEU/SEL latching, dust/glaze/fouling wear,
  conjunction/debris evasion, and all 7 server autonomy scenarios across ANY catalog world.
"""
from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..fsw import registry
from ..fsw.contract import check_command
from .vm import SITE_MEM_BYTES, SITE_OPS_PER_TICK, VmCompileError, VmProgram, VmRuntimeError

TICK_HOURS = 8.64
TICK_SECONDS = TICK_HOURS * 3600.0  # 31,104 s
THERMAL_SUBSTEPS = 8
SUBSTEP_SECONDS = TICK_SECONDS / THERMAL_SUBSTEPS  # 3,888 s

# Cryogenic constants from /docs/physics §5: [LOX, LH2, LCH4]
CRYO_T_BOIL_K = {"lox": 90.2, "lh2": 20.3, "lch4": 111.6}
CRYO_H_FG_KWH_T = {"lox": 59.2, "lh2": 123.9, "lch4": 141.7}
CRYO_RELIEF_KPA = 285.0

SCENARIOS = (
    "lunar_night",
    "cme_storm",
    "cryo_boiloff",
    "silica_glaze",
    "high_heat",
    "kessler_debris",
    "orbital_conjunction",
)

_DEFAULT_CATALOG_PATH = Path(__file__).resolve().parents[2] / "spacerace-docs" / "catalog.json"
_CATALOG_CACHE: dict[str, Any] | None = None
_SITE_VM_CACHE: dict[tuple[str, str], VmProgram] = {}


def _load_catalog(catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    global _CATALOG_CACHE
    if catalog is not None:
        return catalog
    if _CATALOG_CACHE is None:
        _CATALOG_CACHE = json.loads(_DEFAULT_CATALOG_PATH.read_text(encoding="utf-8"))
    return _CATALOG_CACHE


def _clone_site_vm(base: VmProgram) -> VmProgram:
    vm = object.__new__(VmProgram)
    vm.source = base.source
    vm.entry = base.entry
    vm.lint_report = base.lint_report
    vm.ops_budget = base.ops_budget
    vm.mem_budget = base.mem_budget
    vm.fn = base.fn
    vm.max_ops_seen = 0
    vm.total_ops = 0
    return vm


def _resolve_site_program(program: Any) -> tuple[Callable[[dict, dict], dict], VmProgram | None]:
    if isinstance(program, VmProgram):
        vm = _clone_site_vm(program)
        return vm, vm
    if hasattr(program, "source") and hasattr(program, "entry"):
        key = (program.source, program.entry)
        base = _SITE_VM_CACHE.get(key)
        if base is None:
            base = VmProgram(program.source, program.entry, SITE_OPS_PER_TICK, SITE_MEM_BYTES)
            _SITE_VM_CACHE[key] = base
        vm = _clone_site_vm(base)
        return vm, vm
    if isinstance(program, str):
        if "def step_site(" in program:
            key = (program, "step_site")
            base = _SITE_VM_CACHE.get(key)
            if base is None:
                base = VmProgram(program, "step_site", SITE_OPS_PER_TICK, SITE_MEM_BYTES)
                _SITE_VM_CACHE[key] = base
            vm = _clone_site_vm(base)
            return vm, vm
        fsw = registry.get(program)
        return _resolve_site_program(fsw)
    if callable(program):
        return program, None
    raise TypeError(f"unsupported site program type: {type(program).__name__}")


@dataclass(frozen=True)
class SiteEnvironment:
    node_id: str
    body_id: str
    kind: str                  # surface | orbital | asteroid
    r_au: float
    irradiance_wm2: float
    base_solar_flux: float
    lighting_mode: str         # continuous_orbital | high_illumination | permanent_shadow | standard_lunar
    t_env_sun_k: float
    t_env_dark_k: float
    t_sink_sun_k: float
    t_sink_dark_k: float
    orbital_sun_duty: float = 0.70
    cycle_sun_ticks: int = 38
    cycle_dark_ticks: int = 38
    cycle_phase_offset: int = 0
    gravity_ms2: float = 0.0

    def lighting_at(self, tick: int) -> tuple[float, int, float, float]:
        """Return (solar_flux, ticks_to_lighting_change, t_env_k, t_sink_k) at `tick`."""
        mode = self.lighting_mode
        if mode == "permanent_shadow":
            return 0.0, 999, self.t_env_dark_k, self.t_sink_dark_k
        if mode == "continuous_orbital":
            # Orbital nodes average sunlit duty-cycle continuously over 8.64 h ticks (/docs/physics §5)
            duty = min(1.0, max(0.0, self.orbital_sun_duty))
            flux = self.base_solar_flux * duty
            t_env = self.t_env_dark_k + duty * (self.t_env_sun_k - self.t_env_dark_k)
            t_sink = self.t_sink_dark_k + duty * (self.t_sink_sun_k - self.t_sink_dark_k)
            return flux, 99, t_env, t_sink
        # Diurnal cycles (standard_lunar or high_illumination)
        period = max(2, self.cycle_sun_ticks + self.cycle_dark_ticks)
        pos = (tick + self.cycle_phase_offset) % period
        if pos < self.cycle_sun_ticks:
            return self.base_solar_flux, self.cycle_sun_ticks - pos, self.t_env_sun_k, self.t_sink_sun_k
        return 0.0, period - pos, self.t_env_dark_k, self.t_sink_dark_k


@dataclass
class SiteAssemblySpec:
    solar_cap_kw: float = 160.0
    nuclear_kw: float = 0.0
    base_draw_kw: float = 12.0
    full_duty_draw_kw: float = 65.0
    heat_gen_base_kw: float = 10.0
    heat_gen_duty_kw: float = 48.0
    rad_cap_kw: float = 120.0
    battery_cap_kwh: float = 420.0
    battery_init_pct: float = 0.85
    mass_proxy_t: float = 22.0
    fuel_lox_t: float = 0.0
    fuel_lh2_t: float = 0.0
    fuel_lch4_t: float = 0.0
    inv_structural_parts_t: float = 4.0


@dataclass
class SiteSimResult:
    ok: bool
    scenario: str
    node_id: str
    reason: str
    ticks_completed: int
    final_health: float
    min_health: float
    min_bus_temp_k: float
    max_bus_temp_k: float
    min_battery_pct: float
    brownout_ticks: int
    freeze_ticks: int
    overheat_ticks: int
    relief_vents: int
    avg_duty_cycle: float
    max_ops_tick: int
    total_ops: int
    seed: int = 42
    diagnostic: str = ""


def _parse_land_anywhere(node_id: str) -> tuple[str, float, float] | None:
    if not node_id.startswith("site:"):
        return None
    parts = node_id.split(":")
    if len(parts) != 4:
        return None
    try:
        return parts[1], float(parts[2]), float(parts[3])
    except ValueError:
        return None


def _derive_sink_temps(r_au: float, lighting_mode: str, kind: str, node_id: str, amb_k: float) -> tuple[float, float, float, float]:
    """Derive (t_env_sun, t_env_dark, t_sink_sun, t_sink_dark) per /docs/physics §5."""
    if lighting_mode == "permanent_shadow":
        return 40.0, 40.0, 40.0, 40.0
    if r_au < 0.60:  # Mercury inner solar extreme heat
        return max(360.0, amb_k + 30.0), 150.0, 315.0, 140.0
    if r_au < 0.85:  # Venus
        return max(310.0, amb_k), 260.0, 275.0, 230.0
    if r_au >= 4.0:  # Jovian / Trojans (95..112 K)
        return max(95.0, amb_k), max(85.0, amb_k - 15.0), 108.0, 95.0
    if r_au >= 2.0:  # Main Belt (112..135 K)
        return max(120.0, amb_k), max(100.0, amb_k - 20.0), 130.0, 112.0
    if "leo" in node_id:
        return 265.0, 195.0, 255.0, 195.0
    if kind == "orbital":  # MEO / GEO / Halo / LLO / LMO (165..212 K)
        t_s = min(212.0, max(165.0, amb_k))
        return t_s + 15.0, max(120.0, t_s - 40.0), t_s, max(145.0, t_s - 35.0)
    # Surface Moon / Mars / NEA
    if r_au > 1.2:  # Mars
        return max(230.0, amb_k + 15.0), max(160.0, amb_k - 45.0), 210.0, 165.0
    # Lunar / 1 AU surface
    return max(260.0, amb_k + 40.0), 100.0, 235.0, 95.0


def _orbital_duty(node_id: str, body_id: str) -> float:
    nid = node_id.lower()
    if "leo" in nid:
        return 0.66
    if "meo" in nid:
        return 0.86
    if "sso" in nid:
        return 0.94
    if "geo" in nid:
        return 0.98
    if "llo" in nid or body_id == "moon":
        return 0.62
    if "mars" in nid or body_id == "mars":
        return 0.66
    return 0.96


def environment_from_catalog(
    node_id: str,
    catalog: dict[str, Any] | None = None,
    *,
    r_au: float | None = None,
    lighting_mode: str | None = None,
    t_sink_k: float | None = None,
    t_env_k: float | None = None,
    eclipse_duty: float | None = None,
    cycle_phase_offset: int = 0,
) -> SiteEnvironment:
    """Resolve ANY catalog node or Land-Anywhere `site:<body_id>:<lat>:<lon>` dynamically."""
    cat = _load_catalog(catalog)
    nodes = {n["id"]: n for n in cat.get("nodes", [])}

    la = _parse_land_anywhere(node_id)
    if la is not None:
        body_id, lat_deg, _lon_deg = la
        base = nodes.get(body_id) or next((n for n in nodes.values() if n.get("body_id") == body_id), None)
        if base is None:
            raise KeyError(f"unknown body_id in land-anywhere node: {node_id!r}")
        node = dict(base)
        node["id"] = node_id
        node["kind"] = "surface"
        if body_id == "moon":
            if abs(lat_deg) >= 88.5:
                node["lighting_mode"] = "permanent_shadow"
                node["ambient_temp_k"] = 40.0
            elif abs(lat_deg) >= 83.0:
                node["lighting_mode"] = "high_illumination"
            else:
                node["lighting_mode"] = "standard_lunar"
    else:
        if node_id not in nodes:
            raise KeyError(f"unknown catalog node_id: {node_id!r}")
        node = nodes[node_id]

    sv = node.get("state_vector") or {}
    if r_au is not None:
        helio_r = max(0.25, float(r_au))
    elif sv.get("helio_r_au"):
        helio_r = max(0.25, float(sv["helio_r_au"]))
    else:
        sf = float(node.get("solar_flux") or 1.0)
        helio_r = 1.0 / math.sqrt(max(0.01, sf)) if sf > 0.0 else 1.0

    irradiance = 1361.0 / (helio_r * helio_r)
    base_flux = irradiance / 1361.0
    lmode = lighting_mode or str(node.get("lighting_mode") or "continuous_orbital")
    amb_k = float(node.get("ambient_temp_k") or 200.0)
    kind = str(node.get("kind") or "orbital")
    body_id = str(node.get("body_id") or node_id)

    t_es, t_ed, t_ss, t_sd = _derive_sink_temps(helio_r, lmode, kind, node_id, amb_k)
    if t_env_k is not None:
        t_es = t_ed = float(t_env_k)
    if t_sink_k is not None:
        t_ss = t_sd = float(t_sink_k)

    duty = float(eclipse_duty) if eclipse_duty is not None else _orbital_duty(node_id, body_id)
    if lmode == "high_illumination":
        c_sun, c_dark = 64, 8
    else:
        c_sun, c_dark = 38, 38

    return SiteEnvironment(
        node_id=node_id,
        body_id=body_id,
        kind=kind,
        r_au=helio_r,
        irradiance_wm2=irradiance,
        base_solar_flux=base_flux,
        lighting_mode=lmode,
        t_env_sun_k=t_es,
        t_env_dark_k=t_ed,
        t_sink_sun_k=t_ss,
        t_sink_dark_k=t_sd,
        orbital_sun_duty=duty,
        cycle_sun_ticks=c_sun,
        cycle_dark_ticks=c_dark,
        cycle_phase_offset=cycle_phase_offset,
        gravity_ms2=float(node.get("gravity_ms2") or 0.0),
    )


def default_assembly_for_env(env: SiteEnvironment, scenario: str = "lunar_night") -> SiteAssemblySpec:
    """Size a catalog-realistic off-Earth industrial assembly for ANY solar-system environment.

    Uses real catalog.json module specs: solar_array (120 kW), battery_bank (850 kWh),
    radiator (180 kW), extractor (28 kWe / 22 kWt), nuclear_core (320 kWe / 680 kWt).
    """
    needs_nuclear = env.lighting_mode == "permanent_shadow" or env.r_au > 2.5
    if needs_nuclear:
        # 1x nuclear_core (320 kWe, 680 kWt) + 4x radiator (720 kW) + 1x battery_bank (850 kWh)
        spec = SiteAssemblySpec(
            solar_cap_kw=0.0,
            nuclear_kw=320.0,
            base_draw_kw=6.0,
            full_duty_draw_kw=40.0,
            heat_gen_base_kw=120.0,
            heat_gen_duty_kw=60.0,
            rad_cap_kw=360.0,
            battery_cap_kwh=850.0,
            mass_proxy_t=26.0,
        )
    elif env.r_au < 0.70:  # Mercury extreme heat (0.39..0.47 AU)
        spec = SiteAssemblySpec(
            solar_cap_kw=120.0,   # 1x ROSA generates >500 kW at Mercury
            nuclear_kw=0.0,
            base_draw_kw=5.5,
            full_duty_draw_kw=32.0,
            heat_gen_base_kw=12.0,
            heat_gen_duty_kw=36.0,
            rad_cap_kw=360.0,     # 2x radiator
            battery_cap_kwh=850.0,
            mass_proxy_t=24.0,
        )
    else:
        flux_scale = max(0.35, min(2.0, env.base_solar_flux * (env.orbital_sun_duty if env.lighting_mode == "continuous_orbital" else 1.0)))
        n_solar = max(1, math.ceil(1.0 / flux_scale))
        spec = SiteAssemblySpec(
            solar_cap_kw=120.0 * n_solar,
            nuclear_kw=0.0,
            base_draw_kw=4.5,
            full_duty_draw_kw=28.0,
            heat_gen_base_kw=8.0,
            heat_gen_duty_kw=26.0,
            rad_cap_kw=180.0,
            battery_cap_kwh=1700.0 if env.lighting_mode == "standard_lunar" else 850.0,
            mass_proxy_t=22.0,
        )

    if scenario == "cryo_boiloff":
        spec.fuel_lox_t = 12.0
        spec.fuel_lh2_t = 6.0
        spec.fuel_lch4_t = 8.0
        spec.rad_cap_kw = max(spec.rad_cap_kw, 360.0)
        spec.solar_cap_kw = max(spec.solar_cap_kw, 240.0) if not needs_nuclear else spec.solar_cap_kw
    elif scenario == "lunar_night":
        # 2x battery_bank (1700 kWh): naive duty=1.0 browns out (~6100 kWh), site_guardian survives (~1100 kWh)
        spec.battery_cap_kwh = max(spec.battery_cap_kwh, 1700.0)
        spec.battery_init_pct = 0.85
    elif scenario == "high_heat":
        # Hot loop-A pinhole test: naive dual/loop_a hits runaway (>395 K), failover to loop_b + duty throttle survives
        spec.heat_gen_base_kw = 28.0
        spec.heat_gen_duty_kw = 85.0
        spec.rad_cap_kw = 180.0
    return spec


def _normalize_loop(val: Any) -> int:
    if isinstance(val, int) and not isinstance(val, bool) and val in (0, 1, 2, 3):
        return val
    mapping = {"stowed": 0, "loop_a": 1, "loop_b": 2, "dual": 3}
    return mapping.get(str(val), 1)


def simulate_site_autonomy(
    program: Any,
    *,
    scenario: str = "lunar_night",
    env: SiteEnvironment | None = None,
    node_id: str | None = None,
    catalog: dict[str, Any] | None = None,
    spec: SiteAssemblySpec | None = None,
    ticks: int = 72,
    seed: int = 42,
) -> SiteSimResult:
    """Run a 72-tick dynamic off-Earth `step_site(telem, mem)` simulation."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario!r}; expected one of {SCENARIOS}")

    rng = random.Random(seed)

    if env is None:
        default_node = {
            "lunar_night": "shackleton_rim",
            "cme_storm": "leo_return",
            "cryo_boiloff": "llo_depot",
            "silica_glaze": "shackleton_rim",
            "high_heat": "mercury",
            "kessler_debris": "leo_return",
            "orbital_conjunction": "leo_return",
        }[scenario]
        nid = node_id or default_node
        if scenario == "lunar_night" and node_id is None:
            # Force standard lunar diurnal night transition starting at tick 6
            env = environment_from_catalog(nid, catalog, lighting_mode="standard_lunar", cycle_phase_offset=32)
            env = SiteEnvironment(
                **{**env.__dict__, "cycle_sun_ticks": 38, "cycle_dark_ticks": 22, "cycle_phase_offset": 32}
            )
        else:
            env = environment_from_catalog(nid, catalog)

    asm = spec or default_assembly_for_env(env, scenario=scenario)
    fn, vm = _resolve_site_program(program)
    mem: dict[str, Any] = {}

    # Dynamic state variables
    bus_temp_k = 293.0 + rng.uniform(-5.0, 5.0)
    battery_kwh = asm.battery_cap_kwh * asm.battery_init_pct
    health = 1.0
    tps_integrity = 1.0
    loop_a_kpa = 250.0
    loop_b_kpa = 250.0
    inv_parts = asm.inv_structural_parts_t

    fuels = {"lox": asm.fuel_lox_t, "lh2": asm.fuel_lh2_t, "lch4": asm.fuel_lch4_t}
    ullage = {"lox": 140.0, "lh2": 140.0, "lch4": 140.0}
    if scenario == "cryo_boiloff":
        ullage = {"lox": 205.0, "lh2": 225.0, "lch4": 195.0}

    drill_rpm = 80.0 if scenario == "silica_glaze" else 0.0
    drill_bit_temp_k = 293.0
    auger_glaze_mm = 0.2 if scenario == "silica_glaze" else 0.0
    stack_fouling = 0.0
    solar_dust_coat = 0.05 if env.kind == "surface" else 0.0
    edac_seu_count = 0
    sel_latched = False
    has_active_fault = False
    anomaly_code: str | None = None
    fault_stress = 0.0

    # Latched actuators (held at full draw on SEL latch or VM runtime error per /docs/flight-vm §1)
    latched_cmd: dict[str, Any] = {
        "duty_cycle": 1.0,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": 1,
        "bakeout_kw": 0.0,
        "eds_dust_sweep_kw": 0.0,
        "repair_kw": 0.0,
    }

    last_power_ratio = 1.0
    last_thermal_ratio = 1.0
    heat_gen_kw = asm.heat_gen_base_kw
    heat_reject_kw = asm.heat_gen_base_kw

    # Metrics
    min_health = health
    min_temp = bus_temp_k
    max_temp = bus_temp_k
    min_batt_pct = battery_kwh / max(1.0, asm.battery_cap_kwh)
    brownout_ticks = 0
    freeze_ticks = 0
    overheat_ticks = 0
    relief_vents = 0
    duty_sum = 0.0

    # Scenario event schedule (seeded randomness)
    cme_hit_tick = rng.randint(14, 24)
    pinhole_tick = rng.randint(10, 20)
    pinhole_loop = "a" if rng.random() < 0.7 else "b"
    conj_ticks = {rng.randint(8, 22), rng.randint(28, 46), rng.randint(50, 66)}

    for tick in range(ticks):
        sun_flux, t_light, t_env, t_sink = env.lighting_at(tick)
        # Apply small seeded irradiance/thermal noise
        sun_flux_noisy = max(0.0, sun_flux * (1.0 + rng.uniform(-0.02, 0.02)))

        # Inject scenario hazards
        flare_active = False
        cme_eta = 99
        in_conjunction = False
        collision_risk_pct = 0.1

        if scenario == "cme_storm":
            eta = cme_hit_tick - tick
            if 0 <= eta <= 5:
                cme_eta = eta
            if cme_hit_tick <= tick < cme_hit_tick + 6:
                flare_active = True
                cme_eta = 0
                edac_seu_count += rng.randint(1, 3)
                if tick == cme_hit_tick + 1:
                    sel_latched = True
                    has_active_fault = True
                    anomaly_code = "sel_latch"
                sun_flux_noisy *= 0.85
        elif scenario == "high_heat":
            # Extra solar thermal load + coolant loop pinhole leak
            t_env = max(t_env, 330.0)
            t_sink = max(t_sink, 285.0)
            if tick >= pinhole_tick:
                if pinhole_loop == "a":
                    loop_a_kpa = max(40.0, loop_a_kpa - 45.0)
                else:
                    loop_b_kpa = max(40.0, loop_b_kpa - 45.0)
                has_active_fault = True
                anomaly_code = f"coolant_pinhole_{pinhole_loop}"
        elif scenario == "silica_glaze":
            if drill_rpm > 10.0:
                auger_glaze_mm += rng.uniform(0.18, 0.30)
                drill_bit_temp_k += rng.uniform(45.0, 95.0)
            stack_fouling = min(1.0, stack_fouling + rng.uniform(0.05, 0.09))
            solar_dust_coat = min(0.85, solar_dust_coat + rng.uniform(0.03, 0.06))
        elif scenario == "kessler_debris":
            if tick % 9 in (3, 4):
                collision_risk_pct = rng.uniform(4.5, 11.0)
            if tick in (18, 44):
                health = max(0.0, health - 0.18)  # micrometeoroid strike needing auto_repair
        elif scenario == "orbital_conjunction":
            if tick in conj_ticks:
                in_conjunction = True
                collision_risk_pct = rng.uniform(3.5, 9.0)
        elif scenario == "cryo_boiloff":
            # Elevated ambient heat soak on cryo tanks
            t_env = max(t_env, 250.0)

        solar_gen_kw = asm.solar_cap_kw * sun_flux_noisy * max(0.15, 1.0 - 0.55 * solar_dust_coat)
        batt_pct = battery_kwh / max(1.0, asm.battery_cap_kwh)

        telem = {
            "tick": tick,
            "node_id": env.node_id,
            "in_transit": False,
            "solar_flux": sun_flux_noisy,
            "ticks_to_lighting_change": t_light,
            "env_temp_k": t_env,
            "ambient_temp_k": t_env,
            "bus_temp_k": bus_temp_k,
            "solar_gen_kw": solar_gen_kw,
            "nuclear_gen_kw": asm.nuclear_kw,
            "base_draw_kw": asm.base_draw_kw,
            "recipe_energy_mult": 1.0,
            "full_duty_draw_kw": asm.full_duty_draw_kw,
            "heat_gen_kw": heat_gen_kw,
            "heat_reject_kw": heat_reject_kw,
            "battery_kwh": battery_kwh,
            "battery_cap_kwh": asm.battery_cap_kwh,
            "battery_pct": batt_pct,
            "last_power_ratio": last_power_ratio,
            "last_thermal_ratio": last_thermal_ratio,
            "loop_a_kpa": loop_a_kpa,
            "loop_b_kpa": loop_b_kpa,
            "coolant_loop_cmd": latched_cmd["coolant_loop"],
            "heater_kw_cmd": latched_cmd["heater_kw"],
            "cryocooler_kw_cmd": latched_cmd["cryocooler_kw"],
            "lox_ullage_kpa": ullage["lox"],
            "lh2_ullage_kpa": ullage["lh2"],
            "lch4_ullage_kpa": ullage["lch4"],
            "fuel_lox_t": fuels["lox"],
            "fuel_lh2_t": fuels["lh2"],
            "fuel_lch4_t": fuels["lch4"],
            "drill_rpm": drill_rpm,
            "drill_bit_temp_k": drill_bit_temp_k,
            "auger_glaze_mm": auger_glaze_mm,
            "auger_motor_amps": 15.0 + 30.0 * auger_glaze_mm,
            "stack_fouling": stack_fouling,
            "stack_temp_k": bus_temp_k + 40.0 * stack_fouling,
            "cell_voltage_v": 28.0 - 3.0 * stack_fouling,
            "solar_dust_coat": solar_dust_coat,
            "gimbal_az_deg": (tick * 15.0) % 360.0,
            "edac_seu_count": edac_seu_count,
            "sel_latched": sel_latched,
            "health": health,
            "tps_integrity": tps_integrity,
            "repair_parts_needed_t": max(0.0, (1.0 - health) * 2.0),
            "flare_active": flare_active,
            "cme_eta_ticks": cme_eta,
            "in_conjunction": in_conjunction,
            "has_active_fault": has_active_fault,
            "anomaly_code": anomaly_code,
            "fault_stress": fault_stress,
            "recipe_streak": tick,
            "orbital_debris_t": 2.5 if scenario == "kessler_debris" else 0.0,
            "collision_risk_pct": collision_risk_pct,
            "public_beacon": False,
            "storage_used_t": inv_parts + sum(fuels.values()),
            "storage_cap_t": 100.0,
            "inv_structural_parts": inv_parts,
        }

        try:
            cmd = fn(telem, mem)
        except (VmRuntimeError, VmCompileError, Exception) as exc:
            max_ops = vm.max_ops_seen if vm else 0
            tot_ops = vm.total_ops if vm else 0
            return SiteSimResult(
                False, scenario, env.node_id, "vm_error", tick, health, min_health, min_temp, max_temp,
                min_batt_pct, brownout_ticks, freeze_ticks, overheat_ticks, relief_vents,
                duty_sum / max(1, tick), max_ops, tot_ops, seed=seed, diagnostic=f"tick={tick} vm_error: {exc}",
            )

        errs = check_command("site", cmd)
        if errs:
            max_ops = vm.max_ops_seen if vm else 0
            tot_ops = vm.total_ops if vm else 0
            return SiteSimResult(
                False, scenario, env.node_id, "contract_error", tick, health, min_health, min_temp, max_temp,
                min_batt_pct, brownout_ticks, freeze_ticks, overheat_ticks, relief_vents,
                duty_sum / max(1, tick), max_ops, tot_ops, seed=seed, diagnostic=f"tick={tick} contract: {errs}",
            )

        # SEL latch handling: actuators remain latched until avionics_power_cycle clears it (/docs/flight-vm §1)
        if sel_latched:
            if cmd.get("avionics_power_cycle") is True:
                sel_latched = False
                has_active_fault = False
                anomaly_code = None
            else:
                # Latched at previous/full power draw!
                cmd = dict(latched_cmd)
                cmd["duty_cycle"] = 1.0
                fault_stress += 0.15

        # Update latched actuator state from accepted command
        duty = float(cmd.get("duty_cycle", latched_cmd["duty_cycle"]))
        if cmd.get("enabled") is False:
            duty = 0.0
        heater_kw = float(cmd.get("heater_kw", 0.0))
        cryo_kw = float(cmd.get("cryocooler_kw", 0.0))
        loop = _normalize_loop(cmd.get("coolant_loop", latched_cmd["coolant_loop"]))
        bakeout_kw = float(cmd.get("bakeout_kw", 0.0))
        sweep_kw = float(cmd.get("eds_dust_sweep_kw", 0.0))
        repair_kw = float(cmd.get("repair_kw", 0.0)) if cmd.get("auto_repair") else 0.0
        latched_cmd = {
            "duty_cycle": duty,
            "heater_kw": heater_kw,
            "cryocooler_kw": cryo_kw,
            "coolant_loop": loop,
            "bakeout_kw": bakeout_kw,
            "eds_dust_sweep_kw": sweep_kw,
            "repair_kw": repair_kw,
        }

        # Radiation / EDAC FDIR
        if cmd.get("edac_scrub") is True:
            edac_seu_count = 0
        elif edac_seu_count > 2:
            health = max(0.0, health - 0.03 * (edac_seu_count - 2))
            fault_stress += 0.05

        # Conjunction / debris evasion
        if (collision_risk_pct > 2.5 or in_conjunction) and cmd.get("evade_conjunction") is not True:
            health = max(0.0, health - 0.35)
            fault_stress += 0.25

        # Industry wear actuators
        if "drill_rpm" in cmd:
            drill_rpm = float(cmd["drill_rpm"])
        if bakeout_kw > 0.0:
            auger_glaze_mm = max(0.0, auger_glaze_mm - 0.025 * bakeout_kw)
        if drill_rpm <= 5.0:
            drill_bit_temp_k = max(t_env, drill_bit_temp_k - 180.0)
        elif auger_glaze_mm > 1.2 or drill_bit_temp_k > 1050.0:
            health = max(0.0, health - 0.06)
        if cmd.get("purge_valve_open") is True:
            stack_fouling = max(0.0, stack_fouling - 0.45)
        if sweep_kw > 0.0 or cmd.get("gimbal_dither") is True:
            solar_dust_coat = max(0.0, solar_dust_coat - 0.012 * sweep_kw - (0.04 if cmd.get("gimbal_dither") else 0.0))

        # Power balance + cold-electrolyte battery derating (<238 K)
        d_cold = max(0.0, 238.0 - bus_temp_k)
        batt_derate = 1.0 / (1.0 + 0.22 * d_cold + 0.045 * d_cold * d_cold)
        total_gen_kw = solar_gen_kw + asm.nuclear_kw
        total_load_kw = asm.base_draw_kw + duty * asm.full_duty_draw_kw + heater_kw + cryo_kw + bakeout_kw + sweep_kw + repair_kw
        net_kw = total_gen_kw - total_load_kw

        if net_kw >= 0.0:
            battery_kwh = min(asm.battery_cap_kwh, battery_kwh + net_kw * TICK_HOURS * 0.92)
            last_power_ratio = 1.0
        else:
            need_kwh = -net_kw * TICK_HOURS
            avail_kwh = battery_kwh * batt_derate
            if avail_kwh >= need_kwh:
                battery_kwh = max(0.0, battery_kwh - need_kwh / max(0.05, batt_derate))
                last_power_ratio = 1.0
            else:
                # Partial brownout
                supplied_kw = total_gen_kw + avail_kwh / TICK_HOURS
                last_power_ratio = min(1.0, max(0.0, supplied_kw / max(1e-6, total_load_kw)))
                battery_kwh = 0.0
                brownout_ticks += 1

        # Effective powered actuators after power ratio
        duty_eff = duty * last_power_ratio
        heater_eff = heater_kw * last_power_ratio
        cryo_eff = cryo_kw * last_power_ratio
        bakeout_eff = bakeout_kw * last_power_ratio
        repair_eff = repair_kw * last_power_ratio
        duty_sum += duty_eff

        # Auto-repair
        if cmd.get("auto_repair") is True and repair_eff > 0.5 and inv_parts > 0.0 and health < 1.0:
            gain = min(1.0 - health, 0.03 * repair_eff, inv_parts * 0.5)
            health = min(1.0, health + gain)
            inv_parts = max(0.0, inv_parts - gain * 0.5)

        # Coolant loop effectiveness (pinhole-aware)
        if loop == 0:
            loop_eff = 0.12
        elif loop == 1:
            loop_eff = 0.78 * (loop_a_kpa / 250.0)
        elif loop == 2:
            loop_eff = 0.78 * (loop_b_kpa / 250.0)
        else:
            loop_eff = 1.0 * (0.5 * loop_a_kpa / 250.0 + 0.5 * loop_b_kpa / 250.0)

        # External solar absorption (strong in high_heat / Mercury inner solar)
        ext_solar_kw = 18.0 * sun_flux_noisy if env.r_au < 0.75 else (10.0 * sun_flux_noisy if scenario == "high_heat" else 2.5 * sun_flux_noisy)

        # Stefan-Boltzmann T^4 thermal bus (8 substeps/tick, /docs/physics §5)
        # Specific heat c_p ~ 0.9 kJ/(kg*K) = 900 kJ/(t*K) for aluminum/spacecraft structure
        heat_gen_kw = (
            asm.heat_gen_base_kw
            + duty_eff * asm.heat_gen_duty_kw
            + heater_eff
            + 1.15 * cryo_eff
            + 0.6 * bakeout_eff
            + ext_solar_kw
        )
        thermal_cap_kj_k = max(4_500.0, 900.0 * asm.mass_proxy_t)
        q_rej_acc = 0.0

        def _q_reject(temp_k: float) -> float:
            louver = min(1.0, max(0.045, (temp_k - 268.0) / 18.0))
            q_r = asm.rad_cap_kw * loop_eff * louver * ((temp_k ** 4) - (t_sink ** 4)) / 9.190e9
            q_m = (0.011 + 0.00075 * asm.mass_proxy_t) * (temp_k - t_env)
            return q_r + q_m

        for _ in range(THERMAL_SUBSTEPS):
            q1 = _q_reject(bus_temp_k)
            t_mid = max(25.0, min(650.0, bus_temp_k + 0.5 * ((heat_gen_kw - q1) * SUBSTEP_SECONDS) / thermal_cap_kj_k))
            q2 = _q_reject(t_mid)
            q_rej_acc += q2
            bus_temp_k = max(25.0, min(650.0, bus_temp_k + ((heat_gen_kw - q2) * SUBSTEP_SECONDS) / thermal_cap_kj_k))
        heat_reject_kw = q_rej_acc / THERMAL_SUBSTEPS

        # Thermal operating limits (/docs/physics §5)
        if bus_temp_k < 218.0:
            freeze_ticks += 1
            health = max(0.0, health - 0.08)
        if bus_temp_k > 345.0:
            last_thermal_ratio = min(1.0, max(0.0, (410.0 - bus_temp_k) / 65.0))
        else:
            last_thermal_ratio = 1.0
        if bus_temp_k > 395.0:
            overheat_ticks += 1
            health = max(0.0, health - 0.28)

        # Second-Law Carnot ZBO Cryogenics (/docs/physics §5)
        vent_cmd = cmd.get("vent") if isinstance(cmd.get("vent"), dict) else {}
        active_tanks = [c for c in ("lox", "lh2", "lch4") if fuels[c] > 0.001]
        if active_tanks:
            # Allocate cryocooler power proportional to excess pressure above 180 kPa
            weights = {c: max(1.0, ullage[c] - 180.0) for c in active_tanks}
            w_sum = sum(weights.values())
            for c in active_tanks:
                t_boil = CRYO_T_BOIL_K[c]
                cop = min(1.20, max(0.005, 0.28 * t_boil / max(15.0, bus_temp_k - t_boil)))
                # Passive thermal leak into cryo tank (kW); cryocooler (COP ~ 0.021 for LH2) arrests nominal leak
                leak_mult = 0.009 if scenario == "cryo_boiloff" else 0.003
                q_leak_kw = leak_mult * max(10.0, t_env - t_boil) * (1.0 + 0.03 * fuels[c])
                q_cool_kw = (cryo_eff * (weights[c] / w_sum)) * cop
                net_leak_kw = q_leak_kw - q_cool_kw
                # Ullage pressure response (kPa/tick)
                ullage[c] = max(110.0, ullage[c] + net_leak_kw * 6.5)

                # Explicit commanded vent
                v_req = float(vent_cmd.get(c, 0.0))
                if v_req > 0.0:
                    v_actual = min(fuels[c], v_req)
                    fuels[c] = max(0.0, fuels[c] - v_actual)
                    ullage[c] = max(130.0, ullage[c] - v_actual * 450.0)

                # Automatic 285 kPa relief valve (/docs/physics §5)
                if ullage[c] > CRYO_RELIEF_KPA:
                    relief_vents += 1
                    excess_kpa = ullage[c] - CRYO_RELIEF_KPA
                    boil_kwh = excess_kpa * 0.45
                    dm_t = min(fuels[c], boil_kwh / CRYO_H_FG_KWH_T[c])
                    fuels[c] = max(0.0, fuels[c] - dm_t)
                    ullage[c] = CRYO_RELIEF_KPA - 10.0
                    if excess_kpa > 45.0:
                        health = max(0.0, health - 0.04)

        min_health = min(min_health, health)
        min_temp = min(min_temp, bus_temp_k)
        max_temp = max(max_temp, bus_temp_k)
        min_batt_pct = min(min_batt_pct, battery_kwh / max(1.0, asm.battery_cap_kwh))

        if health <= 0.05:
            max_ops = vm.max_ops_seen if vm else 0
            tot_ops = vm.total_ops if vm else 0
            return SiteSimResult(
                False, scenario, env.node_id, "wreck", tick + 1, health, min_health, min_temp, max_temp,
                min_batt_pct, brownout_ticks, freeze_ticks, overheat_ticks, relief_vents,
                duty_sum / (tick + 1), max_ops, tot_ops, seed=seed,
                diagnostic=f"tick={tick} assembly wrecked (health={health:.2f}, T={bus_temp_k:.1f}K, batt={min_batt_pct:.2f})",
            )

    max_ops = vm.max_ops_seen if vm else 0
    tot_ops = vm.total_ops if vm else 0
    ok = (
        health >= 0.55
        and freeze_ticks == 0
        and overheat_ticks == 0
        and brownout_ticks == 0
        and relief_vents <= 10
        and max_ops <= SITE_OPS_PER_TICK
    )
    reason = "ok"
    if not ok:
        parts = []
        if health < 0.55:
            parts.append(f"low_health({health:.2f})")
        if freeze_ticks > 0:
            parts.append(f"freeze({freeze_ticks}t,minT={min_temp:.1f}K)")
        if overheat_ticks > 0:
            parts.append(f"overheat({overheat_ticks}t,maxT={max_temp:.1f}K)")
        if brownout_ticks > 0:
            parts.append(f"brownout({brownout_ticks}t)")
        if relief_vents > 10:
            parts.append(f"cryo_vents({relief_vents})")
        if max_ops > SITE_OPS_PER_TICK:
            parts.append(f"ops({max_ops}>{SITE_OPS_PER_TICK})")
        reason = "+".join(parts)

    return SiteSimResult(
        ok, scenario, env.node_id, reason, ticks, health, min_health, min_temp, max_temp,
        min_batt_pct, brownout_ticks, freeze_ticks, overheat_ticks, relief_vents,
        duty_sum / max(1, ticks), max_ops, tot_ops, seed=seed,
        diagnostic=(
            f"{scenario}@{env.node_id} h={health:.2f} T=[{min_temp:.0f}..{max_temp:.0f}]K "
            f"minBatt={min_batt_pct * 100:.0f}% brown={brownout_ticks} vents={relief_vents} ops={max_ops}"
        ),
    )


@dataclass
class SiteSweepReport:
    n_runs: int
    n_passed: int
    pass_rate: float
    min_health: float
    min_temp_k: float
    max_temp_k: float
    max_ops_tick: int
    failures: list[SiteSimResult] = field(default_factory=list)
    results: list[SiteSimResult] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{self.n_passed}/{self.n_runs} ({self.pass_rate * 100:.1f}%) | "
            f"minHealth={self.min_health:.2f}, T=[{self.min_temp_k:.0f}..{self.max_temp_k:.0f}] K, "
            f"maxOps={self.max_ops_tick}"
        )


def run_site_sweep(
    program: Any,
    *,
    scenarios: tuple[str, ...] = SCENARIOS,
    world_nodes: tuple[str, ...] = ("mercury", "shackleton_crater", "shackleton_rim", "leo_return", "mars", "jupiter_europa"),
    n_seeds: int = 5,
    ticks: int = 72,
    catalog: dict[str, Any] | None = None,
    base_seed: int = 42,
) -> SiteSweepReport:
    """Run multi-seed sweeps across all 7 server scenarios AND diverse solar-system worlds."""
    cat = _load_catalog(catalog)
    results: list[SiteSimResult] = []
    failures: list[SiteSimResult] = []

    # 1. All 7 official scenarios across n_seeds
    for sc in scenarios:
        for i in range(n_seeds):
            res = simulate_site_autonomy(program, scenario=sc, ticks=ticks, seed=base_seed + i, catalog=cat)
            results.append(res)
            if not res.ok:
                failures.append(res)

    # 2. Multi-AU world environments (0.4 AU Mercury -> 40 K Lunar PSR -> 5.0 AU Europa)
    for nid in world_nodes:
        env = environment_from_catalog(nid, cat)
        sc = "high_heat" if env.r_au < 0.7 else ("cryo_boiloff" if nid == "leo_return" else "cme_storm")
        for i in range(max(1, n_seeds // 2)):
            res = simulate_site_autonomy(program, scenario=sc, env=env, ticks=ticks, seed=base_seed + 100 + i, catalog=cat)
            results.append(res)
            if not res.ok:
                failures.append(res)

    n_runs = len(results)
    n_passed = n_runs - len(failures)
    return SiteSweepReport(
        n_runs=n_runs,
        n_passed=n_passed,
        pass_rate=(n_passed / n_runs) if n_runs else 1.0,
        min_health=min((r.min_health for r in results), default=1.0),
        min_temp_k=min((r.min_bus_temp_k for r in results), default=293.0),
        max_temp_k=max((r.max_bus_temp_k for r in results), default=293.0),
        max_ops_tick=max((r.max_ops_tick for r in results), default=0),
        failures=failures,
        results=results,
    )
