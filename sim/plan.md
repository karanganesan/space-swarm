# Flight model and validation plan

## Current implementation

The local ascent engine follows Space Race 18.4 §4. Each 0.5 s sample starts with the pre-command state. The program receives only the ascent sensors. The trace also records diagnostic apsides, eccentricity from two formulas, drag area and a mass ledger. The next interval uses the new pitch and any releases immediately. A depleted stage coasts for the unused part of the interval. A legal explicit zero throttle inside the bound orbit envelope ends a successful flight.

The [reference integrator](src/simtwin/model.py) freezes attached mass, atmospheric properties, wind, thrust and CdA per powered interval. It recomputes gravity, curvature and the drag vector at each RK4 substep. The [team integrator](../groundseg/twin/flight.py) reevaluates environment and mass inside RK4 and models pad hold-down. In the reference engine a trajectory going below the surface ends in impact. Both use shared physics primitives, so their comparison cannot catch every common error.

For the loaded tick-817 example, the reference model cuts off at 553.5 s and the team model at 553.0 s. The reference periapsis is 15.24 m lower and peak Q is 47.09 Pa higher. The branch fixes a separate bug in the team integrator that retained 1.6153846153846154 t after a fairing-only release. A regression checks both the first release and a repeated command. No flight software or qualification flags were changed.

## Local campaign

Each row uses the direct ascending azimuth from the README, 13.5 t cargo, full tanks, 100 Python seeds starting at zero, 16 boundary cases at tick-817 shear and 29 unseeded recorded weather inputs. The 16 cases cross both extremes of density and thrust with ±1 wind dispersion and both sides of the −0.15 sign threshold. Some ticks repeat a wind value. These are engineering cases, not independent samples of a server probability distribution.

| Script | Target | Passed | Highest Q | Highest load | Least S2 fuel |
|---|---:|---:|---:|---:|---:|
| parking, bcf0863f7c24 | 220 km | 145/145 | 26.629 kPa | 4.6554 g | 13.847 t |
| parking, bcf0863f7c24 | 400 km | 145/145 | 26.629 kPa | 4.6554 g | 7.477 t |
| albion-ascent, 9ed0a1672260 | 220 km | 145/145 | 33.532 kPa | 3.7388 g | 6.286 t |

The last row uses the updated team script from 4b2f4ea. The older 837ef524 version exceeded 54 kPa at 160.5 s in the unloaded due-east case. The new version passes that same case. These comparisons cover ascent only. The existing groundseg tests exercise booster recovery separately.

## What remains before server qualification

1. Match a complete flight playback or stand response to script hash, vehicle, payload, pad, azimuth and weather. Save private responses outside version control. Compare event order, sample times and raw errors before changing coefficients.
2. Resolve held versus continuously updated mass and atmosphere, release timing, load sampling, pad hold-down, wind sign, pitch timing and effective target. Test an independent holdout after fitting. The server random generator and VM operation accounting are unknown.
3. Check the recovery reserve and fly the actual paired booster program locally. Use the existing groundseg rehearsal for mission logistics. Check actual inventory, weather, plane, phasing, target and downstream constraints separately.
4. Keep real-world benchmarks separate. A flight-grade ascent would require measured thrust curves, winds aloft, aerodynamic coefficients, vehicle attitude, flexibility, relevant Earth orientation data, uncertainty bounds and independent validation. The game supplies a 2D point-mass model.
