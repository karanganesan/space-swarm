"""Constants from /docs/physics §1 and the planetary table in §4."""
from __future__ import annotations

import math

AU_KM = 149_597_870.7
LIGHT_SPEED_KMS = 299_792.458
G0 = 9.80665
SIM_HOURS_PER_TICK = 8.64
SEC_PER_TICK = SIM_HOURS_PER_TICK * 3600.0  # 31,104 s

MU_KM3S2 = {
    "sun": 1.32712440018e11,
    "earth": 398_600.4418,
    "moon": 4_904.8695,
    "mars": 42_828.37,
    "jupiter": 126_686_534.0,
}

EARTH_ROT_DEG_PER_TICK = 360.0 / 23.93447 * SIM_HOURS_PER_TICK  # 129.6
EARTH_ROT_VEL_EQ_MS = 465.1

# Planetary constants table (/docs/physics §4).  rot_vel for earth is 465.1*cos(lat).
BODIES = {
    #             g0       R_km     rot_vel  temp0  rho0    H_scale atm_top_km kSG       park_km min_peri_km v_circ
    "earth":    (9.80665, 6371.0,  None,    288.0, 1.225,  8400.0, 110.0,     1.7415e-4, 220.0, 145.0, 7772.5),
    "moon":     (1.625,   1737.4,  4.62,    210.0, 0.0,    0.0,    0.0,       0.0,       100.0, 45.0,  1634.0),
    "mars":     (3.721,   3389.5,  241.2,   215.0, 0.020,  11100.0, 115.0,    1.90e-4,   250.0, 150.0, 3430.0),
    "venus":    (8.870,   6051.8,  1.81,    310.0, 1.100,  14500.0, 180.0,    1.90e-4,   300.0, 215.0, 7152.0),
    "mercury":  (3.700,   2439.7,  3.03,    340.0, 0.0,    0.0,    0.0,       0.0,       150.0, 67.5,  2917.0),
    "belt_ceres": (0.284, 469.7,   92.6,    130.0, 0.0,    0.0,    0.0,       0.0,       50.0,  22.5,  347.0),
    "belt_psyche": (0.124, 111.0,  46.2,    130.0, 0.0,    0.0,    0.0,       0.0,       25.0,  11.25, 106.0),
    "jupiter_io": (1.796, 1821.6,  75.3,    110.0, 0.0,    0.0,    0.0,       0.0,       100.0, 45.0,  1761.0),
    "jupiter_europa": (1.315, 1560.8, 32.0, 102.0, 0.0,    0.0,    0.0,       0.0,       100.0, 45.0,  1389.0),
    "jupiter_ganymede": (1.428, 2634.1, 26.8, 110.0, 0.0,  0.0,    0.0,       0.0,       120.0, 54.0,  1895.0),
    "jupiter_callisto": (1.235, 2410.3, 10.5, 108.0, 0.0,  0.0,    0.0,       0.0,       120.0, 54.0,  1684.0),
}


def body(body_id: str) -> dict:
    g0, r_km, rot, t0, rho0, hs, atm_top, ksg, park, peri, vc = BODIES[body_id]
    r_m = r_km * 1000.0
    return {
        "id": body_id, "g0": g0, "R_m": r_m, "rot_vel_ms": rot, "temp0_k": t0, "rho0": rho0,
        "H_scale_m": hs, "atm_top_m": atm_top * 1000.0, "k_sg": ksg, "parking_alt_m": park * 1000.0,
        "min_safe_peri_m": peri * 1000.0, "v_circ_ms": vc,
        "mu_m3s2": MU_KM3S2[body_id] * 1e9 if body_id in MU_KM3S2 else g0 * r_m * r_m,
        "p0_pa": 101325.0 if body_id == "earth" else (610.0 if body_id == "mars" else (9.2e6 if body_id == "venus" else 0.0)),
        "gamma_R": 401.8 if body_id == "earth" else 250.0,
    }


def earth_rot_vel_ms(lat_deg: float) -> float:
    return EARTH_ROT_VEL_EQ_MS * math.cos(math.radians(lat_deg))
