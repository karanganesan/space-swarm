"""Rebuild independent decimal reference values on stdout. Pass digits on argv."""

import json
import re
import sys
from pathlib import Path

from mpmath import mp
from mpmath import mpf as q

mp.dps = int(sys.argv[1])
root = Path(__file__).resolve().parents[1] / "reference"


def get(f):
    return json.loads(Path(f).read_text(), parse_float=q)


bp = get(root / "starter.json")
port = get(root / "jiuquan.json")
sc = get(root.parent.parent / "spacerace-docs/schema.json")["flight_computer_docs"]
obs = get(root / "observations.json")
earth = sc["planetary_physics_1x_real_scale"]["earth"]
s1, s2 = bp["stages"]
fair = bp["fairing"]["mass_t"]
g = earth["g0_ms2"]
R = earth["radius_km"] * 1000
mu = q("398600441800000")
dt = sc["vm_spec"]["flight_timestep_s"]
dry = bp["dry_mass_t"]
gross = dry + bp["propellant_capacity_t"]
prop = sc["propellant_and_nozzle_physics"]


def stage(s):
    N = s["engine_count"]
    X = s["nozzle_expansion_ratio"]
    F = N * s["thrust_per_engine_kn"]
    P = s["propellant_mass_t"]
    chemistry = prop[s["propellant"]]
    floor = (
        P * chemistry["tank_mass_frac"]
        + max(F / 1150, N * q("0.08"))
        + q(".004") * (X - 8)
        + q(".45")
        + (min(q("4.5"), q(".6") + q(".012") * P) if s["reusable"] else 0)
    )
    isp = chemistry["base_vac_isp_s"] * (q(".91") + q(".13") * mp.log(X / 8) / mp.log(15))
    mdot = F / (isp * g)
    return {
        "dry_floor_t": floor,
        "thrust_vac_kn": F,
        "isp_vac_s": isp,
        "flow_t_per_s": mdot,
        "burn_full_s": P / mdot,
        "propellant_t": {
            chemistry["fuel_commodity"]: P * (1 - chemistry["lox_frac"]),
            "lox": P * chemistry["lox_frac"],
        },
    }


x = stage(s1)
y = stage(s2)


def atm(alt):
    h = max(0, alt) + port["elevation_m"]
    H = earth["scale_height_m"] * q("1.04" if h < 12000 else ".90")
    tau = min(q(1), max(q(0), (earth["atm_top_km"] * 1000 - h) / 6000))
    ratio = mp.exp(-h / H) * tau
    a = {
        "alt_m": alt,
        "h_asl_m": h,
        "rho_kg_m3": earth["rho0_kg_m3"] * ratio,
        "p_pa": earth["p0_pa"] * ratio,
    }
    if h < 110000:
        a["T_K"] = earth["temp0_k"] - q("0.0055") * min(12000, h)
        a["sound_ms"] = mp.sqrt(q("401.8") * a["T_K"])
    return a


layers = [atm(q(h)) for h in ["0", "10500", "10999.999", "11000", "103000", "106000", "109000"]]
pad = layers[0]


def eta(f):
    return 1 - pad["p_pa"] * f / 101325 * (q(".045") + q(".0072") * s1["nozzle_expansion_ratio"])


F = x["thrust_vac_kn"] * eta(1)
A = mp.pi * (bp["fairing"]["diameter_m"] / 2) ** 2
fin = bp["fairing"]["length_m"] / bp["fairing"]["diameter_m"]
base = q(".34") / mp.sqrt(fin)


def Cd(mach):
    return (
        base
        + q(".28") * mp.exp(-(((mach - q("1.05")) / q(".32")) ** 2))
        + (q(".13") / mp.sqrt(mach * mach - q(".85")) if mach > q("1.25") else 0)
    )


def ideal(launch, prop, isp):
    return isp * g * mp.log(launch / (launch - prop))


m2 = gross - s1["dry_mass_t"] - s1["propellant_mass_t"]
target = next(
    n["orbital_elements"]
    for n in get(root.parent.parent / "spacerace-docs/catalog.json")["nodes"]
    if n["id"] == "leo_return"
)
lat = mp.radians(port["lat_deg"])
ic = mp.radians(target["inc_deg"])
az = mp.degrees(mp.asin(mp.cos(ic) / mp.cos(lat)))
rot = earth["rot_vel_ms"] * mp.cos(ic)
heavy = bp["cargo_capacity_t"]
cases = []
for label, angle, payload, ad, td in [
    ("baseline", 90, 0, "1", "1"),
    ("direct", az, 0, "1", "1"),
    ("rounded", q("55.266"), 0, "1", "1"),
    ("loaded", az, heavy, "1", "1"),
    ("loaded_low_thrust", az, heavy, "1.015", ".99"),
]:
    C = mp.cos(lat) * mp.sin(mp.radians(angle))
    u = earth["rot_vel_ms"] * C
    t = x["thrust_vac_kn"] * eta(q(ad)) * q(td)
    m = gross + payload
    cases.append(
        {
            "case": label,
            "az_deg": angle,
            "payload_t": payload,
            "atm_disp": q(ad),
            "thrust_disp": q(td),
            "mass_t": m,
            "inclination_deg": mp.degrees(mp.acos(C)),
            "v_rot_ms": u,
            "thrust_kn": t,
            "twr_g0": t / (m * g),
            "radial_accel_ms2": t / m - mu / R**2 + u * u / R,
        }
    )
winds = []
peak = max(row["wind_shear_ms"] for row in obs["weather"])
for alt, shear, w in [
    (0, peak, 0),
    (10500, peak, 0),
    (10500, peak, q("-.15")),
    (10500, peak, q("-.150001")),
    (10500, 0, -1),
    (10500, 0, 1),
    (91500, peak, 0),
]:
    h = q(alt) + port["elevation_m"]
    bell = mp.exp(-(((h - 11500) / 4200) ** 2) / 2)
    wind = (
        (
            (-1 if w < q("-.15") else 1)
            * shear
            * (q(".32") + q(".68") * bell)
            * min(q(1), (110000 - h) / 35000)
            * (1 + q(".10") * w)
        )
        if shear
        else 26 * w * bell
    )
    winds.append({"alt_m": alt, "input_shear_ms": shear, "wind_disp": w, "wind_ms": wind})
data = {
    "description": "Mathematical checks for Space Race 18.4.0, derived from decimal inputs. Up to 32 significant digits. No server flight data.",
    "inputs": {
        "blueprint_id": bp["id"],
        "spaceport_id": port["id"],
        "g0_ms2": g,
        "radius_m": R,
        "mu_m3_s2": mu,
        "step_s": dt,
    },
    "vehicle": {
        "residual_dry_t": dry - s1["dry_mass_t"] - s2["dry_mass_t"] - fair,
        "full_tanks_t": bp["propellant_capacity_t"],
        "full_stack_t": gross,
        "full_upper_stack_t": m2,
        "full_upper_without_fairing_t": m2 - fair,
        "full_lox_t": x["propellant_t"]["lox"] + y["propellant_t"]["lox"],
        "stage1": x,
        "stage2": y,
        "stage2_vac_twr_g0": y["thrust_vac_kn"] / (m2 * g),
    },
    "ideal_vacuum_zero_payload_ms": {
        "stage1": ideal(gross, s1["propellant_mass_t"], x["isp_vac_s"]),
        "stage2_faired": ideal(m2, s2["propellant_mass_t"], y["isp_vac_s"]),
        "stage2_unfaired": ideal(m2 - fair, s2["propellant_mass_t"], y["isp_vac_s"]),
    },
    "atmosphere_nominal": layers,
    "wind": winds,
    "faired_drag": {
        "area_m2": A,
        "fineness": fin,
        "cd_base": base,
        "samples": [
            {"mach": m, "cd": Cd(m)} for m in map(q, ["0", "1.05", "1.25", "1.250001", "4"])
        ],
    },
    "pad_nominal": {
        "local_g_ms2": mu / R**2,
        "surface_escape_ms": mp.sqrt(2 * mu / R),
        "eta": eta(1),
        "isp_eff_s": x["isp_vac_s"] * eta(1),
        "single_engine_thrust_kn": F / s1["engine_count"],
        "thrust_kn": F,
        "consumed_per_full_step_t": x["flow_t_per_s"] * dt,
    },
    "leo_return": {
        "inc_deg": target["inc_deg"],
        "a_km": target["a"],
        "direct_az_deg": [az, 180 - az],
        "v_rot_ms": rot,
    },
    "t0_vertical_full_throttle_no_wind": cases,
    "circular_orbits": [
        {
            "alt_m": h,
            "speed_ms": mp.sqrt(mu / (R + h)),
            "period_s": 2 * mp.pi * mp.sqrt((R + h) ** 3 / mu),
        }
        for h in [145000, 220000, 400000, 407000]
    ],
}
# One conditional calculation only. Use the published four slopes with fixed density, mass, area, Cd and thrust.
# Work in pad-local altitude and surface arc, so near-zero values do not require subtracting the Earth radius.
u = cases[0]["v_rot_ms"]
zero = mp.matrix([0, 0, 0, 0])


def slope(v, refresh=False):
    alt, _down, vr, vt_minus_u = v
    r = R + alt
    vt = u + vt_minus_u
    va = vt_minus_u - u * alt / R
    mag = mp.sqrt(vr**2 + va**2)
    layer = atm(alt) if refresh else pad
    mach = mag / layer["sound_ms"] if refresh else q(0)
    beta = layer["rho_kg_m3"] * A * Cd(mach) * mag / (2 * gross * 1000) if mag > q("1e-6") else q(0)
    return mp.matrix(
        [
            vr,
            va * R / r,
            F / gross - beta * vr - mu / r**2 + vt**2 / r,
            -beta * va - vr * vt / r,
        ]
    )


k1 = slope(zero)
k2 = slope(dt * k1 / 2)
k3 = slope(dt * k2 / 2)
k4 = slope(dt * k3)
v = dt * (k1 + 2 * k2 + 2 * k3 + k4) / 6
data["conditional_first_step"] = {
    "case": "baseline",
    "model": "Cookbook RK4 with initial mass, CdA, density and thrust held. Full burn debited at end. See verification.md.",
    "t_s": dt,
    "alt_m": v[0],
    "downrange_m": v[1],
    "v_radial_ms": v[2],
    "v_tangential_ms": u + v[3],
    "stage_fuel_t": s1["propellant_mass_t"] - x["flow_t_per_s"] * dt,
    "mass_t": gross - x["flow_t_per_s"] * dt,
}


k1 = slope(zero, True)
k2 = slope(dt * k1 / 2, True)
k3 = slope(dt * k2 / 2, True)
k4 = slope(dt * k3, True)
v = dt * (k1 + 2 * k2 + 2 * k3 + k4) / 6
data["playback_first_step"] = {
    **data["conditional_first_step"],
    "model": "RK4 with density, sound speed and drag refreshed at every stage. Initial mass and thrust held.",
    "alt_m": v[0],
    "downrange_m": v[1],
    "v_radial_ms": v[2],
    "v_tangential_ms": u + v[3],
}


def encode(v):
    if isinstance(v, mp.mpf):
        return "NUM(" + mp.nstr(v, 32) + ")"
    raise TypeError(type(v))


txt = re.sub(r'"NUM\(([-+e0-9.]+)\)"', r"\1", json.dumps(data, default=encode, indent=2)) + "\n"
json.loads(txt)
print(txt, end="")
