"""Binary64 checks independent of the flight loop, with decimal reference values."""

import json
import math as m
from decimal import Decimal, localcontext

from groundseg.astro.azimuth import achieved_inclination, rot_assist_ms
from groundseg.twin.physics import (
    Atmosphere,
    Dispersion,
    ascent_cd,
    nozzle_eta,
    stage_dry_floor,
)
from groundseg.twin.vehicle import VehicleModel

from simtwin.model import REF as ref


def test_primitives():
    def read(f):
        return json.loads(f.read_text())

    bp = read(ref / "starter.json")
    port = read(ref / "jiuquan.json")
    c = read(ref / "checks.json")
    v = VehicleModel.from_blueprint(bp)
    x, y = v.stages
    mu = 398600.4418 * 1e9
    R = 6371000.0
    g0 = 9.80665
    assert mu == 398600441800000.0
    errors = []

    def match(name, actual, expected):
        err = abs(actual - expected)
        assert err <= 16 * m.ulp(expected), (name, actual, expected, err)
        errors.append((err / m.ulp(expected), name, actual, expected))

    def group(name, values, target):
        assert set(values) - set(target) == set()
        for k, v in values.items():
            match(name + "." + k, v, target[k])

    m0 = v.gross_mass_t
    m2 = y.dry_t + y.prop_t + v.other_dry_t + v.fairing["mass_t"]
    tare = m2 - v.fairing["mass_t"]
    group(
        "vehicle",
        {
            "residual_dry_t": v.other_dry_t,
            "full_tanks_t": x.prop_t + y.prop_t,
            "full_stack_t": m0,
            "full_upper_stack_t": m2,
            "full_upper_without_fairing_t": tare,
            "full_lox_t": v.propellant_order()["lox"],
            "stage2_vac_twr_g0": y.thrust_vac_kn / (m2 * g0),
        },
        c["vehicle"],
    )
    assert m.isclose(m0, bp["dry_mass_t"] + bp["propellant_capacity_t"])
    for i, s in enumerate(v.stages, 1):
        name = "stage" + str(i)
        checks = c["vehicle"][name]
        floor = stage_dry_floor(
            s.prop_t, s.propellant, s.engines, s.thrust_per_engine_kn, s.eps, s.reusable
        )
        flow = s.thrust_vac_kn / (g0 * s.isp_vac)
        group(
            name,
            {
                "dry_floor_t": floor,
                "thrust_vac_kn": s.thrust_vac_kn,
                "isp_vac_s": s.isp_vac,
                "flow_t_per_s": flow,
                "burn_full_s": s.prop_t / flow,
            },
            checks,
        )
        group(name + ".propellant", s.commodity_split(), checks["propellant_t"])
        assert s.dry_t == floor
        assert s.isp_vac == bp["booster_isp_s" if i == 1 else "isp_s"]
    for name, mass, stage in [("stage1", m0, x), ("stage2_faired", m2, y), ("stage2_unfaired", tare, y)]:
        match(
            name + ".ideal",
            -stage.isp_vac * g0 * m.log1p(-stage.prop_t / mass),
            c["ideal_vacuum_zero_payload_ms"][name],
        )
    atm = Atmosphere("earth", port["elevation_m"])
    for a in c["atmosphere_nominal"]:
        alt = a["alt_m"]
        rho, p, T, snd = atm.props(alt)
        group("atm" + str(alt), {"h_asl_m": atm.h_asl(alt), "rho_kg_m3": rho, "p_pa": p}, a)
        if "sound_ms" in a:
            group("atm" + str(alt), {"T_K": T, "sound_ms": snd}, a)
    for z in c["wind"]:
        w = Atmosphere(
            "earth", port["elevation_m"], Dispersion(wind=z["wind_disp"]), z["input_shear_ms"]
        ).wind(z["alt_m"])
        match("wind" + str(z["alt_m"]), w, z["wind_ms"])
    fr = bp["fairing"]
    fin = fr["length_m"] / fr["diameter_m"]
    A = m.pi * fr["diameter_m"] ** 2 / 4
    group("cd", {"area_m2": A, "fineness": fin, "cd_base": 0.34 / m.sqrt(fin)}, c["faired_drag"])
    for z in c["faired_drag"]["samples"]:
        match("Cd" + str(z["mach"]), ascent_cd(z["mach"], True, fin), z["cd"])
    rho, p, T, snd = atm.props(0)
    eta = nozzle_eta(p, x.eps)
    F = x.thrust_vac_kn * eta
    burn = 0.5 * (F * 1e3) / (g0 * (x.isp_vac * eta)) / 1e3
    group(
        "pad",
        {
            "local_g_ms2": mu / R**2,
            "surface_escape_ms": m.sqrt(2 * mu / R),
            "eta": eta,
            "isp_eff_s": x.isp_vac * eta,
            "single_engine_thrust_kn": x.thrust_per_engine_kn * eta,
            "thrust_kn": F,
            "consumed_per_full_step_t": burn,
        },
        c["pad_nominal"],
    )
    lat = port["lat_deg"]
    s = c["leo_return"]
    aa = m.degrees(m.asin(m.cos(m.radians(s["inc_deg"])) / m.cos(m.radians(lat))))
    for index, a in enumerate(s["direct_az_deg"]):
        match("angle", aa if index == 0 else 180 - aa, a)
        match("rotation", rot_assist_ms(lat, a), s["v_rot_ms"])
    for case in c["t0_vertical_full_throttle_no_wind"]:
        t = x.thrust_vac_kn * 1e3 * nozzle_eta(p * case["atm_disp"], x.eps) * case["thrust_disp"]
        u = rot_assist_ms(lat, case["az_deg"])
        mass = (m0 + case["payload_t"]) * 1e3
        group(
            case["case"],
            {
                "mass_t": mass / 1e3,
                "inclination_deg": achieved_inclination(lat, case["az_deg"]),
                "v_rot_ms": u,
                "thrust_kn": t / 1e3,
                "twr_g0": t / (mass * g0),
                "radial_accel_ms2": t / mass - mu / R**2 + u**2 / R,
            },
            case,
        )
    for circ in c["circular_orbits"]:
        r = R + circ["alt_m"]
        vc = m.sqrt(mu / r)
        group("orbit", {"speed_ms": vc, "period_s": 2 * m.pi * r / vc}, circ)
    assert len(errors) == 121


def test_decimal_recheck():
    with localcontext() as context:
        context.prec = 80
        D = Decimal
        refD = json.loads((ref / "checks.json").read_text(), parse_float=D)
        pd = D(101325) * (-D(1000) / D(8736)).exp()
        et = 1 - pd * D(".1602") / D("101325")
        for a, b in [
            (pd, refD["atmosphere_nominal"][0]["p_pa"]),
            ((D("401.8") * D("282.5")).sqrt(), refD["atmosphere_nominal"][0]["sound_ms"]),
            (D(8010) * et, refD["pad_nominal"]["thrust_kn"]),
        ]:
            assert abs(a / b - 1) < D("1e-30")
        for n, eps, base, F in [("stage1", 16, 378, 8010), ("stage2", 78, 455, 1160)]:
            isp = base * (D(".91") + D(".13") * (D(eps) / 8).ln() / D(15).ln())
            flow = F / (isp * D("9.80665"))
            for k, val in [("isp_vac_s", isp), ("flow_t_per_s", flow)]:
                assert abs(val / refD["vehicle"][n][k] - 1) < D("1e-30")
