# Verification record for the Space Race simulator

Reviewed 2026-12-12 for **v18.4.0**, world `cislunar_nea`. The evidence supports implementing and testing an offline model of the game. We have no measured Jiuquan flight trajectory for this program. Local predictions are recorded in [the validation plan](plan.md). Server parity remains unproven.

## 1. Evidence and scope

| Evidence | Cross-check | How to use it |
|---|---|---|
| Live [physics](https://space-race.durableintel.com/docs/physics), [VM](https://space-race.durableintel.com/docs/flight-vm), [actions](https://space-race.durableintel.com/docs/actions), [protocol](https://space-race.durableintel.com/docs/protocol), [schema](https://space-race.durableintel.com/v1/schema), [OpenAPI](https://space-race.durableintel.com/v1/openapi.json) | All six HTTP bodies after decompression matched [the repo copies](../spacerace-docs/) byte for byte. Hosted MCP `read_docs` returned the same four Markdown texts. | Physics §§1–4 define the game model. VM §§1–2 and §4 define script and stand contracts. Protocol §5.6 covers live playback. |
| [Hosted MCP](https://space-race.durableintel.com/mcp) `get_flight_computer_spec` and `tools/list` | Server identified itself as `space-race-mcp` 18.4.0. Flight spec equals [schema.json](../spacerace-docs/schema.json) → `flight_computer_docs`. The qualification tool input schema matches the corresponding `mcp_tools[]` entry. | Use the existing machine-readable source for bodies, propellants, 59 named telemetry fields plus the gravity alias, VM budgets and phase commands. These are corroborating views of one service. |
| [Catalog](https://space-race.durableintel.com/v1/catalog) at tick 753 and MCP `get_catalog` at 828 | All 50 `earth_spaceports` and the six Earth orbital nodes' `orbital_elements` matched [the tick-0 catalog](../spacerace-docs/catalog.json). Positions, market and other changing state are excluded. | [jiuquan.json](reference/jiuquan.json) is the complete static `earth_spaceports[]` entry selected by ID. Its fields also matched the fixture and both authenticated home pad reads. |
| [Team fixture](../tests/fixture_telemetry_t0.json) → `blueprints.bp_starter_lifter_mk1` | [starter.json](reference/starter.json) preserves the complete record. The [organizer quickstart](https://mntnview-hack.durableintel.com/quickstart) independently lists the propellants, capacities, engines, nozzle ratios, fairing dimensions, pressure limit and cargo rating. | Use the fixture's exact dry masses. The free stream confirms the starter's location and fuel. It omits the full blueprint and binding details. No fresh metered snapshot was requested. |
| MCP `get_company_whoami` at 816, 827 and `poll_company_stream` at 816, 828 | The two returned windows were 800–816 and 812–828 inclusive. The five overlapping samples agreed. Both handshake weather records matched the corresponding pulses. | [observations.json](reference/observations.json) keeps 29 unique weather records and six fields from the last starter pulse. Both windows were complete with no `flight_playback`. This says nothing about earlier flights. |
| [Event](https://space-race.durableintel.com/v1/event) and [health](https://space-race.durableintel.com/v1/health) at 769 | 2,500 ms wall time per world tick at that snapshot. The game advances 8.64 simulated hours per tick. | Flight steps use a separate 0.5 s clock. Keep one weather case fixed per stand comparison. |
| [RK4 cookbook](https://mntnview-hack.durableintel.com/cookbooks/local-rk4-hitl-pipeline) and [trajectory cookbook](https://mntnview-hack.durableintel.com/cookbooks/astrodynamics-workbench) | Read the examples alongside the service contracts. The RK4 helper omits wind and pad elevation inputs, holds mass fixed within the call and recomputes drag magnitude and direction. It contains no fuel-update loop. | Use examples as conditional checks. A cookbook choice is insufficient evidence of production step ordering. |

The [SHA-256 manifest](reference/SHA256SUMS) fingerprints the repo inputs and the extracted and calculated files. Its catalog hash is for the local snapshot. Keep new runs linked to a specific input set. Never regenerate expected values from the engine being tested.

## 2. Reconcile the mass and frames before integrating

With fuel scale `f` and payload `P` in tonnes, the attached mass on the pad is `dry_mass_t + 520 f + P`. The published dry total already includes the fairing and both stages. In decimal arithmetic on the supplied fields,

```text
unallocated dry = 47.443297658862875 − 31.62721739130435
                  − 9.988695652173911 − 1.6153846153846154
                = 4.2119999999999986 t
full stack      = 567.443297658862875 t                (P = 0)
upper stack     = 125.816080267558525 t                (S2 full, fairing on)
unfaired upper  = 124.2006956521739096 t               (S2 full)
```

Carrying the residual dry mass and payload through staging is an explicit modeling choice. At separation remove S1 dry mass and only its **remaining** fuel. Track burned mass, separated mass and the jettisoned fairing separately. Without releases of payload or other consumables their sum with the attached mass must equal the initial mass at every step.

- Full tanks contain **414.07 t LOX + 90.20 t LCH4 + 15.73 t LH2 = 520.00 t** by the chemistry ratios. The guide's purchase example totals 522 t. Its rounded refuel request totals 520.10 t. Neither quantity defines simulated tank mass. The server's handling of overfill is unverified.
- Use kg, N, m, s, Pa and radians in the dynamics. At the I/O boundary convert tonnes and kN by 1,000 and angles by π/180. The ratio kN/t equals m/s² numerically. Drag from `Q Cd A` is in **N**. Combining it directly with thrust in kN introduces a factor of 1,000.
- At the pad set `r = R = 6,371,000 m`, `θ = v_r = 0`, `v_t = v_rot`. Jiuquan's 1,000 m elevation affects the atmosphere. At zero shear and no seed, airspeed, drag, Q and the rate of downrange are initially zero even though inertial speed is positive. Use `μ/r²` for acceleration and `g0` for Isp conversion and the quoted TWR.

## 3. First-principles takeoff checks

For the baseline, assume a vertical command, all nine engines active, full tanks, no cargo, due east, no seed, zero input shear and no hold-down force after ignition. These checks use the game equations. [NASA Glenn's drag](https://www1.grc.nasa.gov/beginners-guide-to-aeronautics/drag-equation/), [specific impulse](https://www1.grc.nasa.gov/beginners-guide-to-aeronautics/specific-impulse/) and [ideal rocket equation](https://www1.grc.nasa.gov/beginners-guide-to-aeronautics/ideal-rocket-equation/) provide dimensional cross-checks.

```text
p/p0 = ρ/ρ0 = exp(−1000 / (1.04 × 8400))
η = 1 − (p / 101325) × (0.045 + 0.0072 × 16)
F = 9 × 890 × 1000 × η                         [N]
ṁ_used = F / (Isp_vac × η × g0)                [kg/s]
a_r(0) = F / m − μ / R² + v_rot² / R           [m/s²]
dθ/dt(0) = v_rot / R − v_rot / R = 0           [rad/s]
```

The same pressure factor multiplies thrust and effective Isp, so it cancels from mass flow. Check both calculations. In the ordinary engine path follow the documented expression to preserve rounding. A TWR of 1.23 does not mean a net acceleration of 1.23 g.

| No-wind input | Payload (t) | Thrust / (mass × g0) | Initial radial acceleration (m/s²) |
|---|---:|---:|---:|
| 90° baseline | 0 | 1.233771367029 | 2.298276440774 |
| Direct `leo_return` inclination | 0 | 1.233771367029 | 2.291990525639 |
| Direct, fully loaded | 13.5 | 1.205100903798 | 2.010829327394 |
| Direct, fully loaded, atmosphere ×1.015, thrust ×0.99 | 13.5 | 1.190066890565 | 1.863396021523 |

These rounded values show positive initial acceleration under the stated assumptions. They cannot establish a successful ascent. A sub-unity S2 vacuum TWR also cannot establish failure. Radial velocity, pitch, centrifugal acceleration, remaining mass and the time to insertion all matter.

### One conditional half-step

[checks.json](reference/checks.json) → `conditional_first_step` uses the baseline above. Fix mass, thrust vector, density and `Cd(M=0) × A` at the start, evaluate gravity, curvature, relative speed and drag at each classical RK4 substep, and debit propellant after the step. Use the cookbook zero-drag guard at airspeed ≤ 1e−6 m/s. The guard and update order belong to this test case. The first [live playback](parity.md) supports a different order. The current solver uses `playback_first_step` in the same file, recomputing density, wind, sound speed and drag at the four substeps. The old conditional calculation below remains available to reproduce the earlier solver.

| Quantity at 0.5 s | High-precision calculation, rounded for display | Independent binary64 calculation on this Mac |
|---|---:|---:|
| Altitude (m) | 0.28728447252068256 | 0.28728447295725346 |
| Signed downrange (m) | −0.000005279256334990 | −0.000005279256338400 |
| Radial velocity (m/s) | 1.1491375597783111 | 1.149137559778311 |
| Inertial tangential velocity (m/s) | 351.22834742445019 | 351.2283474244502 |
| S1 fuel (t) | 408.85461384030000 | 408.8546138403 |
| Total attached mass (t) | 566.29791149916288 | 566.2979114991629 |

A local constant-acceleration estimate gives `½ a_r Δt² ≈ 0.2872845551 m`. The tiny negative downrange follows from the increasing radius during a radial climb. Clamping it to zero would hide a frame error. This table predicts **one specific model**, and provides no measured flight data.

## 4. Precision policy

**Archive the inputs, document arithmetic order and test decisions separately from numerical agreement.** Binary64 is the comparison target for the game. Use high precision as an independent calculator. Extra digits describe the math given the supplied inputs and add no physical certainty.

1. Read original decimal tokens with [`parse_float=Decimal`](https://docs.python.org/3.15/library/json.html#json.loads) for inspection. Keep the JSON source. Parse once as binary64 for game evaluation. Write round-trippable numbers and reject NaN and infinity. For a disputed value, capture [`float.hex()`](https://docs.python.org/3.15/tutorial/floatingpoint.html) with the Python build, machine, and expression order. Do all rounding for display after comparisons.
2. Record integer step `n` and compute `t = n × 0.5`. The step is exactly representable. Use separate fields for wall time, world tick, simulated hours and elapsed flight seconds. Explicitly version the units and frame of every exported state.
3. The reference calculation used Python 3.15.3 and mpmath 1.4.1 in an isolated uv process. Evaluating from decimal input at **80 and 140 decimal digits** yielded identical [checks.json](reference/checks.json) output at up to 32 significant digits. A separate standard-library Decimal calculation checked pad pressure, sound speed, thrust and both stages' vacuum Isp and flow to relative error below 1e−30. See [mpmath's precision guidance](https://mpmath.org/doc/current/technical.html).
4. A separate binary64 audit compared **121 scalar values** using the existing physics and vehicle primitives and independent calculations, plus **six fields** for the first step. The first 121 were within five spacings of the nearest binary64 references on this Mac. The largest count came from subtracting dry masses. The source blueprint's stage dry masses and Isp values matched the repo's binary64 formulas exactly here. Keep the source numbers even when evaluating a formula at higher precision changes the last bit.
5. For the half-step check, the high-precision variables were altitude, signed ground arc, radial speed and tangential speed relative to the initial rotation. The binary64 check used the original `(r, θ, v_r, v_t)` equations in SI. At Earth's radius, one spacing is approximately `9.31323e−10 m`. The altitude difference of `4.37e−10 m` is consistent with subtracting two large numbers. A relative tolerance against near-zero altitude or downrange alone would mislead.

**Suggested local acceptance tests** are specific to these isolated cases. Replace them only with measured error budgets or changes in the reference model.

| Test | Initial criterion |
|---|---|
| Source IDs, booleans, integer steps, key presence, branch outcomes, bytes and hashes | Exact |
| Ordinary nonzero algebraic results in this reference set | Compare to the decimal result rounded once to binary64. Budget 16 × `math.ulp(expected)` for the checked evaluation order. A different order requires a new check. |
| First half-step | Absolute differences ≤ 2e−9 m altitude, 1e−12 m downrange, 1e−12 m/s each velocity, 1e−12 t each mass |
| Long integrations | Independent solution, invariant drift, observed order and event times. The scalar budget above does not apply. |
| Server response | Compare like-for-like inputs, units, available precision and sample times. Report raw errors and missing fields. No universal 0.1% acceptance rule. |

### A concrete floating-point trap

Set `r = 6_516_003.0`, `μ = 398600441800000.0`, `v_r = 0`, `v_t = sqrt(μ/r)`, `h = r*v_t` and `E = 0.5*v_t*v_t - μ/r`. A true circular orbit has zero eccentricity. On the reviewed Mac, evaluating the discriminant as `1 + 2*E*h*h/(μ*μ)` gave zero. Grouping the square as `1 + 2*E*(h*h)/(μ*μ)` gave `2.220446049250313e−16`. The latter produced an apparent periapsis about **0.0971 m lower**.

Log the documented expression and independently cross-check it with the polar eccentricity vector and semilatus rectum.

```text
e_check = hypot(v_t h / μ − 1, v_r h / μ)
p = h² / μ
peri_check = p / (1 + e_check) − R
apo_check  = p / (1 − e_check) − R      [bound nondegenerate ellipse only]
```

Keep the published expression in the game path. If a numerical discrepancy could flip the verdict, report the case as sensitive and withhold qualification pending evidence. Test `E ≥ 0`, degenerate radial motion, nearly circular motion and nearly parabolic motion explicitly. See [JPL's orbital-element caveats](https://naif.jpl.nasa.gov/pub/naif/toolkit_docs/C/cspice/oscelt_c.html).

## 5. Verification matrix for implementation

Use [`math.nextafter`](https://docs.python.org/3.15/library/math.html#math.nextafter) immediately below and above each threshold, as well as exact equality. Apply it to the **tested quantity** after conversions. A perturbation of the input altitude can disappear when added to the planetary radius. Never introduce an epsilon into game rules to make a test pass.

| Factor | Cases that distinguish implementation mistakes |
|---|---|
| Inputs and units | Missing or duplicate IDs, nonfinite data, empty tanks, fractional load, 0 and 13.5 t payload, mass ledger, pressure N/m², SI ↔ telemetry round trips, degrees ↔ radians |
| Pad and rotation | Ground at t=0, zero throttle, below lift thrust, full vertical thrust, azimuth 40°, 90°, 175°, both direct solutions and one angle just outside each corridor end |
| Elevation and temperature | At Jiuquan the wind peak is at 10,500 m pad-relative, the scale-height jump at 11,000 m, density taper starts at 103,000 m and vacuum starts at 109,000 m. Preserve the discontinuity. Test below ground, airless bodies and the separate vacuum sound-speed choice. |
| Wind | With no seed and shear zero expect zero wind. With zero input shear and nonzero dispersion the Gaussian term survives. With input shear test the sign change at −0.15 and upper fade. Tick 817 shear gives roughly 11.4751 m/s pad wind and 71.93 Pa pad Q with nominal atmosphere. |
| Aero | Zero airspeed, 15 and 40 m/s strict gates, Mach 1.05 and strictly above 1.25, positive and negative tangential airspeed, drag opposite relative velocity, unfaired geometry and heating |
| Actuation and staging | Check return types and active engine count against the active stage. Reject local invalid commands before force clamping. Include same-step stage and fairing requests, repeated requests, empty stage, last partial burn, and separation at 0.1 t and either side. A dry stage cannot produce impulse by running a full step. |
| Structural limits | Test 54,000 Pa and 14,000 Pa against their own configurations, the 5,000 Pa gate and `0.30 × limit` conjunction, unfaired 280,000 W/m² and 13 g. Equality is allowed for each strict upper failure test. Check simultaneous events. |
| Orbit and SECO | Require a bound state, periapsis ≥ 145,000 m, eccentricity < 0.22, apoapsis < 4 × effective target and an explicit zero-throttle command. A valid coast with a nonzero command fails insertion. Test both a synthetic predicate and physically consistent states. At a 220 km effective target the two apsis bounds already imply `e < 735 / 13767`, so use a separate case to exercise 0.22. |
| Reproducibility | Verify replay from stored dispersions, reuse of serialized script bytes, identical single-worker and multi-worker scenarios, zero shared memory between flights, no missing or duplicate step numbers, exact event order and first divergence |

For the continuous equations, test gravity alone, then drag alone, thrust with prescribed mass, changing mass, and the combined forces. Test the [classical RK4](https://math.libretexts.org/Bookshelves/Differential_Equations/Numerically_Solving_Ordinary_Differential_Equations_%28Brorson%29/04%3A_Predictor-corrector_methods_and_Runge-Kutta/4.06%3A_Runge-Kutta_methods) kernel on a smooth problem with known solution. In the truncation-dominated range, halving the step should reduce fourth-order global error by about 16. A frozen environment, an external mass update or a discontinuity can lower that order. Keep 0.5 s command sampling fixed in comparisons and use smaller integration steps only as an independent diagnostic.

## 6. What would validate the model

Use separate data for fitting and confirmation, following the distinction in [NASA's modeling and simulation guidance](https://standards.nasa.gov/standard/NASA/NASA-STD-7009). A playback example in the protocol is a schema illustration from a different pad. A paid stand's OpenAPI 200 response promises only an object. Preserve what actually arrives before defining a field-by-field comparison.

Match the blueprint, pad, payload, wind, azimuth, source digest, stage configuration, seed policy and scenario. First compare event sequence and outcome. Then compare common fields at common timestamps and report the first mismatch. A sampled or rounded trace cannot establish a hidden substep rule. If only summaries exist, keep alternative models that produce the same result and test the controller under all credible alternatives. A single matching run confirms only that scenario.

To reproduce the mathematical reference from sim, run `uv run --with mpmath==1.4.1 python tools/reference_math.py 80 | cmp - reference/checks.json` and repeat at 140 digits.
