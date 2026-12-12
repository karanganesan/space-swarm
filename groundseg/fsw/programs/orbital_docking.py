"""Albion rendezvous & docking GNC (FlightPhase: orbital_docking) - onboard VM program.

Status: UNQUALIFIED (lint + decision-level tests only; never flown).

Clohessy-Wiltshire Hill frame, target at the origin:
  x'' = 3 n^2 x + 2 n y' + a_x      y'' = -2 n x' + a_y      |a| <= max_rcs_accel_ms2
Hard capture within 900 s: range <= 2.2 m, speed <= 0.45 m/s, V-bar cone atan2(|x|, -y) <= 18 deg
(i.e. arrive from the -Y side).

Guidance: waypoint PD tracking with exact CW dynamics cancellation.
  outside   if not already on the -Y side: hop to (OFFSET_X * side, y), then to (OFFSET_X * side, HOLD_Y)
  hold      move to the V-bar hold point (0, HOLD_Y)
  approach  slide along V-bar towards the origin at v_ref = clamp(K_APP * |y|, V_FINAL, V_MAX),
            x held at 0; arrives at <= V_FINAL inside the 2.2 m capture sphere
Outputs thrust_x / thrust_y normalised to [-1, 1] (* max_rcs_accel_ms2 on the server).
"""
import math

HOLD_Y = -30.0
OFFSET_X = 25.0
WP_TOL = 3.0
V_MAX = 1.2
V_FINAL = 0.2
K_APP = 0.03
KP = 0.02
KD = 0.35
CONE_OK = 12.0


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def track(x, y, vx, vy, xr, yr, vxr, vyr, n, amax):
    ax = KP * (xr - x) + KD * (vxr - vx)
    ay = KP * (yr - y) + KD * (vyr - vy)
    ax = ax - 3.0 * n * n * x - 2.0 * n * vy
    ay = ay + 2.0 * n * vx
    if amax <= 0.0:
        return [0.0, 0.0]
    return [clamp(ax / amax, -1.0, 1.0), clamp(ay / amax, -1.0, 1.0)]


def step(telem, mem):
    x = num(telem, "rel_x_m", 0.0)
    y = num(telem, "rel_y_m", 0.0)
    vx = num(telem, "rel_vx_ms", 0.0)
    vy = num(telem, "rel_vy_ms", 0.0)
    n = num(telem, "mean_motion_rad_s", 0.0011)
    amax = num(telem, "max_rcs_accel_ms2", 0.45)
    if num(telem, "rcs_fuel_t", 1.0) <= 0.0:
        return {"thrust_x": 0.0, "thrust_y": 0.0}
    if mem.get("mode") == None:
        mem["side"] = 1.0
        if x < 0.0:
            mem["side"] = -1.0
        mem["mode"] = "hold"
        if y > HOLD_Y * 0.5:
            mem["mode"] = "outside"
    side = mem["side"]
    xr = 0.0
    yr = HOLD_Y
    vyr = 0.0

    if mem["mode"] == "outside":
        xr = OFFSET_X * side
        yr = y
        if abs(x - xr) < WP_TOL:
            yr = HOLD_Y
            if abs(y - HOLD_Y) < WP_TOL:
                mem["mode"] = "hold"
    elif mem["mode"] == "hold":
        xr = 0.0
        yr = HOLD_Y
        cone = degrees(atan2(abs(x), max(0.001, -y)))
        if y < 0.0 and abs(y - HOLD_Y) < WP_TOL and abs(x) < WP_TOL and cone < CONE_OK:
            mem["mode"] = "approach"
        if y < HOLD_Y and cone < CONE_OK:
            mem["mode"] = "approach"
    if mem["mode"] == "approach":
        xr = 0.0
        vyr = clamp(K_APP * abs(y), V_FINAL, V_MAX)
        yr = y + vyr * 2.0
        if yr > 0.0:
            yr = 0.0
    out = track(x, y, vx, vy, xr, yr, 0.0, vyr, n, amax)
    return {"thrust_x": out[0], "thrust_y": out[1]}
