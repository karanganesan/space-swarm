# First-orbit comparison

## What the recorded ascent established

At tick 2187 the live Jiuquan flight `flt-38394` reached **219.896 × 251.757 km** and recovered the booster. This was a live flight. The separate paid stand response was unavailable in this checkout. No paid test is needed to reproduce this comparison.

The earlier Groundseg rehearsal used the 407 km destination shell for guidance. The observations fit a **220 km parking target**. The recorded shear was 6.22 m/s. The full launcher mass and initial tangential velocity match zero cargo and a 124.734° heading on the descending branch. The ascent binding name included `80bf729e`. A name alone does not authenticate the uploaded bytes.

| Case | Periapsis (km) | Apoapsis (km) | Peak pressure (kPa) |
|---|---:|---:|---:|
| Groundseg, 407 km, nominal | 187.745 | 198.984 | 27.657 |
| Groundseg, 220 km, nominal | 219.747 | 235.004 | 27.657 |
| Flight lab v1, 220 km, fitted multipliers | 219.885 | 249.272 | 27.790 |
| Flight lab v2, 220 km, fitted multipliers | 219.896 | 251.757 | 27.802 |
| Recorded flight | 219.896 | 251.757 | 27.802 |

We inferred the three dispersion values from the initial Mach number, dynamic pressure and first 15 seconds of full-throttle mass loss. The pressure and nozzle factors cancel in the mass flow equation. The observed sign of the wind is consistent with later samples. The solver keeps thrust and start-of-step mass fixed through each 0.5 s interval, including release steps, while recalculating the air and drag at every RK4 stage. The displayed load adds thrust and drag magnitudes, the forces retain direction in the dynamics, heat is measured even with a fairing, and vacuum Mach uses 300 m/s. The server duration includes the cutoff interval.

On this single retrospective fit, all **35** ascent timestamps aligned. The maximum measured altitude and downrange errors were below 0.001 m and both apsides agreed within 0.001 m. No interpolation was used. Refer to the [regression](tests/test_flight.py) for the specific inputs and tolerances. The server seed, exact program bytes and target were not transmitted. This fit does not validate the booster model, unobserved substeps, different payloads or the stand. The 64 sparse booster samples are available for separate comparison. Keep raw captures local.

## Check a separate flight against both local models

Run these commands from the repository root. Only Karan or Navasini may authorize the **single $2,000 stand run** in step 2. If you already have a response, skip that step. The [offline checker](tools/parity.py) never calls the service or changes qualification. Keep all evidence in the ignored `sim/runs/` directory.

## 1. Save the local predictions

```sh
uv run --project sim --locked gs fsw lint
uv run --project sim --locked python sim/tools/parity.py prepare sim/runs/first-orbit
```

Check both full SHA-256 values and the printed inputs. Keep this checkout unchanged through capture. The tool uses [registry upload bytes](../groundseg/fsw/registry.py), writes the frozen ascent to `local.json` and saves the paired Groundseg ascent and booster to `paired.json`. It requires a new directory to protect previous evidence.

The empty Starter Lifter uses full tanks at Jiuquan. The [first-orbit planner](../groundseg/daemon/control.py) selects the descending solution for `leo_return`. [Action serialization](../groundseg/actions.py) rounds it to **124.734°**. Zero shear and no dispersion seed isolate the dynamics. The [stand](../spacerace-docs/flight-vm.md#41-flight-qualification-stand-post-v1companytest-standflight-2000run) has no target override. Both predictions assume **220,000 m** parking altitude. The `leo_return` shell is **407,000 m**. Use a fresh directory and `prepare ... --target 407000` for that local sensitivity check or for a matching playback. Other overrides are `--az`, `--payload`, `--wind`, `--fuel` and `--seed`. Seeded server draws remain unknown.

## 2. Human operator only · one paid run

Review [approval policy](../APPROVAL_POLICY.md) and `uv run --project sim --locked gs approvals` first. A covering grant can be consumed immediately without a new prompt. Proceed only with explicit authorization for this exact run. In your own interactive terminal use your identity, replacing `karan` with `navasini` if applicable. The prompt uses stderr. Leave stdin attached to the terminal.

```sh
(
  set -o noclobber
  uv run --project sim --locked gs qualify flight albion-ascent \
    --booster albion-booster --blueprint bp_starter_lifter_mk1 \
    --body earth --spaceport earth_jiuquan --az 124.734 \
    --wind-shear 0 --payload 0 --fuel-fraction 1 --seeds none \
    --accept-fee 2000 --approver karan > sim/runs/first-orbit/stand.json
)
```

Do this **once**. A crash or VM error can cost the full fee. Exit 1 can still leave a valid report. If the result is ambiguous, stop and reconcile billing and the recorded row. Never retry to recover missing data. Omit `--promote`. The [qualifier](../groundseg/fsw/qualify.py) checks ascent success separately from booster recovery. Neither this diagnostic nor a passing local run authorizes a launch.

## 3. Compare offline

```sh
uv run --project sim --locked python sim/tools/parity.py check sim/runs/first-orbit \
  --json sim/runs/first-orbit/stand.json --export sim/runs/first-orbit/reference.json
```

The checker accepts the whole one-run report (`runs[0].response`), a raw response, a [flight_playback frame](../spacerace-docs/protocol.md#56-flight_playback) or its data object. Keep the original. The export is a new normalized file for the stock ascent comparison. Omit `--export` on repeat checks. With at least one common numeric ascent summary field, run

```sh
uv run --project sim --locked sim compare sim/runs/first-orbit/local.json sim/runs/first-orbit/reference.json
```

Read the checker's `inputs` first. A disagreement blocks comparison and export (exit 1). Missing evidence gives `unverified` and diagnostic residuals. The stand report normally omits pad, azimuth, weather, payload, fill, effective target and booster hash. A program name alone cannot verify its bytes. The stock comparator lists absent local metadata under `input_differences`. Exit 0 means a report was produced, even on failed flight or incomplete evidence. Exit 2 means invalid input or an I/O error.

Compare `observed` with `frozen` and `paired`. Inspect outcome, booster recovery and ordered events first, then signed **local minus observed** summaries, the first differing sample, worst signed errors and RMS. The checker aligns exact numeric `t` values independently for ascent and booster. It reports received and usable row counts and missing channels. Fields with at most three decimal places may be rounded. Paired telemetry is rounded to three places locally. Sparse matches cannot resolve hidden substeps. Booster downrange and pad error measure different things. A single run only tests one scenario.

## Recover existing evidence from SQLite

Use the configured `SPACERACE_DB` path if it differs from the default below. `hitl_runs.data` holds the saved stand response. Live flight playbacks arrive separately on a Tier-1 pass and persist in `flights.data`. A stateless stand has no guaranteed stream frame. For a separately authorized live flight, keep one `gs ingest --no-resync --no-markets` running before downlink. The rolling stream retains just 16 ticks and a snapshot cannot recover a lost playback.

```sh
sqlite3 -readonly data/groundseg.sqlite3 "SELECT id,at_wall,program_name,sha256,outcome FROM hitl_runs WHERE stand='flight' ORDER BY id DESC LIMIT 5"
sqlite3 -readonly data/groundseg.sqlite3 "SELECT id,tick,assembly_id,from_node,to_node,outcome FROM flights WHERE phase='ascent' ORDER BY tick DESC LIMIT 5"
```

Replace the `--json FILE` argument above with `--db data/groundseg.sqlite3 --hitl-id 7` or `--db data/groundseg.sqlite3 --flight-id flt-0089`, substituting the exact row ID you verified. The checker opens SQLite read-only. For live playback, match actual weather, fuel, destination and both bound versions before drawing conclusions.

## Loaded flight and the booster contact step

The second ascent (`flt-39847`, t3390) carried 13.05 t by initial mass difference. The same ascending solver with 124.734°, 220 km and 6.22 m/s aligned all 38 samples. Fitting from the first two rows gave multipliers 1.0147713471242847, 1.0076075389512105 and −0.727054455650985. Max observed altitude and downrange residuals were below 1 mm. This remains a fit to early telemetry.

Run the game-specific recovery sweep offline from the repository root.

```sh
uv run --project sim --locked python -m simtwin.recovery --payload 0 5 10.35 12.79 13.05 13.5 --seeds 100 --jobs 4
```

The [recovery model](src/simtwin/recovery.py) uses separate density and thrust factors for the booster, inferred from atmospheric Q, Mach and the first powered sample in a replay. The measured recovery wind term was zero. The synthetic sweep samples independent stage multipliers and six shear settings, using seeds 804–903. It evaluates speed at the end of the 0.5 s game step. A continuous contact-time interpolation in the older simulator hid the failure.

- At t2187 the separation-to-contact replay reproduces 1.362285 m/s and 535.890 km downrange.
- At t3390 the historical program deviates between 291.5 and 296 s of recovery. A continuous run is **not** a faithful reproduction of this failure. Starting from the measured landing state at 296 s or 306 s, the final command is at 0.123 m altitude. Zero thrust over that step reproduces 6.352189 m/s. Holding one engine in the low-speed terminal regime gives 1.193146 m/s in the game model.
- In the paired trials, version `3b039210` recovered 345/600. Candidate `50536ad4` recovered 600/600 downrange, with worst end-step speed below 1.402 m/s. These trials establish neither live qualification nor a guarantee for another launch. The [regression points](tests/test_recovery.py) also check the 3.5 m/s outcome, pressure inputs, depletion and both landing corridors.
