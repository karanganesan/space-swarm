# Space Race flight lab

Fly the Starter Lifter Mk-I from Jiuquan, inspect every half-second of flight, check the insertion criteria and coast the resulting orbit in 3D. All commands here run locally. The first uv sync installs Python 3.15.3 and the locked dependencies, including this checkout's groundseg package. No account or token is required.

See the [first live ascent comparison](parity.md) for the measured differences, assumptions and instructions for replaying an existing capture.

## Run the reference flight

From the repository root, run

```sh
cd sim
uv sync --locked
uv run sim fly --az 55.265911839361596 --payload 13.5 --tick 817 --out runs/jiuquan.json --view
```

The JSON holds the full trace and the adjacent HTML is a standalone replay. Select a chart, drag the time slider or jump to peak pressure, stage separation, fairing release or cutoff. Omit `--view` for headless use. Runs stay under the ignored `runs/` directory by default.

This reference case uses **full tanks**, a 220 km parking target, 13.5 t payload and the highest recorded shear in the sample, 32.7974109581826 m/s. Tick 817 selects that weather record only. A separate observation at tick 828 showed the actual starter had **zero fuel**. Weather clearance and inventory are outside the dynamics.

| Local event | Seconds | Altitude |
|---|---:|---:|
| Peak dynamic pressure of 22.742 kPa | 78.0 | 10.991 km |
| S1 separation with 5.679 t left | 176.5 | 87.812 km |
| Fairing release | 199.5 | 115.057 km |
| Explicit engine cutoff | 553.5 | 220.000 km |

The predicted orbit is **219.973 × 220.027 km**, with 14.059 t left in the upper stage. This is one local prediction. No matching server flight was available. Inclination alone cannot establish a rendezvous. The default [parking script](scripts/parking.py) is experimental and leaves much less booster fuel than Albion. It has no recovery qualification and never replaces a bound program.

## Compare and stress test

```sh
uv run sim fly albion-ascent --out runs/team.json
uv run sim fly scripts/parking.py --out runs/baseline.json
uv run sim compare runs/baseline.json runs/team.json
uv run sim crosscheck --az 55.265911839361596 --payload 13.5 --tick 817
uv run sim sweep --az 55.265911839361596 --payload 13.5 --tick 817 --seeds 100 --corners --weather
uv run sim coast runs/jiuquan.json --seconds 86400 --j2
uv run sim shell leo_return 1083
uv run sim audit
uv run pytest -q
uv run pytest ../tests -q
shasum -a 256 -c reference/SHA256SUMS
```

- `fly` defaults to due east, zero wind, no seed, 0 t payload, full fuel, 220000 m target and a 1200 s limit. Use `--wind` in m/s or `--tick` from 800 to 828, `--fuel` in [0,1], `--target` in metres and `--seed` for local draws. A failed flight still saves evidence and exits 1. Invalid inputs exit 2.
- `parking` uses the local file. `albion-ascent` uses the registry's upload-ready bytes. A path runs the supplied source. Only run trusted programs. The VM uses Python execution with grammar checks and estimated budgets. It provides no security isolation.
- `crosscheck` uses identical script bytes and draws with two different integration policies. `sweep` retains the sampled multipliers and every result, including failures. Use `--jobs 1` to run serially. Add `--target 400000` to repeat the higher orbit campaign.
- `compare` also accepts a saved Earth ascent playback or its data object. It reports signed local minus reference differences, missing summary fields and exact-time matches. Compare the inputs manually for external records. A different program or weather makes this a scenario comparison.
- `stand` prints a request without transmitting it. The server has no documented target override. The simulator never submits, uploads, buys, refuels or launches.
- `coast` uses analytic two-body motion by default. The separate J2 option estimates sensitivity to Earth's oblateness. `shell` follows the game's catalog conventions.

See the [model and remaining work](plan.md), [specification](specs.md), [source and precision checks](verification.md) and [orbital validation](orbits.md). The source evidence includes the [blueprint](reference/starter.json), [pad](reference/jiuquan.json), [recorded weather](reference/observations.json) and [decimal calculations](reference/checks.json).
