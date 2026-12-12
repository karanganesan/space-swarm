# Check one first-orbit flight against both local models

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
