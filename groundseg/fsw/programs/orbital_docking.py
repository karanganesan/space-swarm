"""Albion rendezvous & docking GNC (FlightPhase: orbital_docking) - onboard VM program.

Clohessy-Wiltshire Hill frame, target at the origin:
  x'' = 3 n^2 x + 2 n y' + a_x      y'' = -2 n x' + a_y      |a| <= max_rcs_accel_ms2
Hard capture within 900 s: range <= 2.2 m, speed <= 0.45 m/s, V-bar cone atan2(|x|, -y) <= 18 deg.

Hardened with SpaceX Crew Dragon (iss-sim) staged V-bar docking upgrades:
1. All-green |vx| < 0.35 m/s gate before entering approach from hold, plus close-range
   back-off abort at ANY range when cone > 16 deg (retreating cleanly to y = -6.0 m).
2. Staged Keep-Out Sphere waypoints (-30 m hold -> -8 m final alignment gate requiring
   |x| < 0.8 m and |vx| < 0.15 m/s -> < 0.20 m/s soft-capture creep).
3. Velocity-saturated CW-cancelling PD with RCS micro-burst / coast deadband to save rcs_fuel_t.
"""
import math

HOLD_Y = -30.0
ALIGN_Y = -8.0
RETREAT_Y = -6.0
OFFSET_X = 25.0
WP_TOL = 3.0
V_TRANSIT = 2.4
V_LOW_FUEL = 1.2
V_MAX = 1.8
V_SOFT = 0.20
V_FINAL = 0.18
K_APP = 0.04
KP = 0.02
KD = 0.35
CONE_OK = 12.0
CONE_ABORT = 16.0
VX_GATE_HOLD = 0.35
X_GATE_ALIGN = 0.8
VX_GATE_ALIGN = 0.15
DEADBAND_POS = 0.25
DEADBAND_VEL = 0.025


def num(telem, key, default):
    v = telem.get(key, default)
    if v == None:
        return default
    return v


def track(x, y, vx, vy, xr, yr, vxr, vyr, n, amax, v_lim, allow_deadband):
    ex = xr - x
    ey = yr - y
    vx_des = vxr + (KP / KD) * ex
    x_sat = 0
    if vx_des > v_lim:
        ax = KD * (v_lim - vx)
        x_sat = 1
    elif vx_des < -v_lim:
        ax = KD * (-v_lim - vx)
        x_sat = -1
    else:
        ax = KP * ex + KD * (vxr - vx)

    vy_des = vyr + (KP / KD) * ey
    y_sat = 0
    if vy_des > v_lim:
        ay = KD * (v_lim - vy)
        y_sat = 1
    elif vy_des < -v_lim:
        ay = KD * (-v_lim - vy)
        y_sat = -1
    else:
        ay = KP * ey + KD * (vyr - vy)

    ax = ax - 3.0 * n * n * x - 2.0 * n * vy
    ay = ay + 2.0 * n * vx
    if amax <= 0.0:
        return [0.0, 0.0]

    # RCS micro-burst / coast deadband: suppress tiny chatter bursts when already on target/cruise
    if allow_deadband:
        if x_sat != 0 and abs(vx - x_sat * v_lim) < DEADBAND_VEL and abs(ax) < 0.02 * amax:
            ax = 0.0
        elif x_sat == 0 and abs(ex) < DEADBAND_POS and abs(vxr - vx) < DEADBAND_VEL and abs(ax) < 0.02 * amax:
            ax = 0.0
        if y_sat != 0 and abs(vy - y_sat * v_lim) < DEADBAND_VEL and abs(ay) < 0.02 * amax:
            ay = 0.0
        elif y_sat == 0 and abs(ey) < DEADBAND_POS and abs(vyr - vy) < DEADBAND_VEL and abs(ay) < 0.02 * amax:
            ay = 0.0

    return [clamp(ax / amax, -1.0, 1.0), clamp(ay / amax, -1.0, 1.0)]


def step(telem, mem):
    x = num(telem, "rel_x_m", 0.0)
    y = num(telem, "rel_y_m", 0.0)
    vx = num(telem, "rel_vx_ms", 0.0)
    vy = num(telem, "rel_vy_ms", 0.0)
    n = num(telem, "mean_motion_rad_s", 0.0011)
    amax = num(telem, "max_rcs_accel_ms2", 0.45)
    rcs = num(telem, "rcs_fuel_t", 1.0)
    if rcs <= 0.0:
        return {"thrust_x": 0.0, "thrust_y": 0.0}
    if mem.get("mode") == None:
        mem["side"] = 1.0
        if x < 0.0:
            mem["side"] = -1.0
        mem["mode"] = "hold"
        mem["aligned"] = 0
        if y > HOLD_Y * 0.5:
            mem["mode"] = "outside"
    side = mem.get("side", 1.0)
    v_lim = V_LOW_FUEL if rcs < 0.04 else V_TRANSIT
    xr = 0.0
    yr = HOLD_Y
    vyr = 0.0
    allow_db = True

    if mem["mode"] == "outside":
        xr = OFFSET_X * side
        if abs(x) < OFFSET_X - WP_TOL and y > -10.0:
            yr = y
        else:
            yr = HOLD_Y
            if y <= HOLD_Y + WP_TOL:
                mem["mode"] = "hold"
                mem["aligned"] = 0

    if mem["mode"] == "retreat":
        xr = 0.0
        yr = RETREAT_Y
        vyr = 0.0
        cone = degrees(atan2(abs(x), max(0.001, -y)))
        if y >= 0.0:
            mem["mode"] = "outside"
            xr = OFFSET_X * side
            yr = y
        elif y <= RETREAT_Y + 1.0 and abs(x) < X_GATE_ALIGN and abs(vx) < VX_GATE_ALIGN and cone < CONE_OK:
            mem["mode"] = "approach"
            mem["aligned"] = 1

    if mem["mode"] == "hold":
        xr = 0.0
        yr = HOLD_Y
        cone = degrees(atan2(abs(x), max(0.001, -y)))
        if y > -5.0 and abs(x) < OFFSET_X - WP_TOL:
            mem["mode"] = "outside"
            xr = OFFSET_X * side
            yr = y
        elif y < 0.0 and abs(y - HOLD_Y) < WP_TOL and abs(x) < WP_TOL and cone < CONE_OK and abs(vx) < VX_GATE_HOLD:
            mem["mode"] = "approach"
            mem["aligned"] = 0
        elif y < HOLD_Y and cone < CONE_OK and abs(vx) < VX_GATE_HOLD:
            mem["mode"] = "approach"
            mem["aligned"] = 0

    if mem["mode"] == "approach":
        cone = degrees(atan2(abs(x), max(0.001, -y)))
        if y >= 0.0:
            mem["mode"] = "outside"
            mem["aligned"] = 0
            xr = OFFSET_X * side
            yr = y
            vyr = 0.0
        elif cone > CONE_ABORT:
            # Close-range back-off abort at ANY range (including |y| <= 3.5 m)
            mem["aligned"] = 0
            if abs(y) > 10.0:
                mem["mode"] = "hold"
                xr = 0.0
                yr = HOLD_Y
                vyr = 0.0
            else:
                mem["mode"] = "retreat"
                xr = 0.0
                yr = RETREAT_Y
                vyr = 0.0
        elif y >= ALIGN_Y - 1.5 and y <= ALIGN_Y + 1.5 and mem.get("aligned", 0) == 0:
            # Staged Keep-Out Sphere -8 m final alignment gate
            if abs(x) < X_GATE_ALIGN and abs(vx) < VX_GATE_ALIGN and cone < 8.0 and abs(vy) <= 0.45:
                mem["aligned"] = 1
                xr = 0.0
                vyr = clamp(K_APP * abs(y), V_FINAL, V_SOFT)
                yr = min(0.0, y + vyr * 2.0)
            else:
                xr = 0.0
                yr = ALIGN_Y
                vyr = 0.0
                allow_db = False
        else:
            xr = 0.0
            if y > ALIGN_Y:
                vyr = clamp(K_APP * abs(y), V_FINAL, V_SOFT)
            else:
                v_app_max = min(V_MAX, v_lim)
                vyr = clamp(K_APP * abs(y), V_FINAL, v_app_max)
            yr = y + vyr * 2.0
            if yr > 0.0:
                yr = 0.0

    out = track(x, y, vx, vy, xr, yr, 0.0, vyr, n, amax, v_lim, allow_db)
    return {"thrust_x": out[0], "thrust_y": out[1]}
