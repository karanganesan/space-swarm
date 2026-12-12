# Heavy flight and revenue checks

These commands do not submit actions. Run them at the repository root.

```sh
uv run --project sim --locked python scripts/heavy_solar_blitz.py --route sso_vandenberg --waves 1 --preflight
uv run --project sim --locked python scripts/heavy_solar_blitz.py --with-compute --waves 1 --preflight
uv run --project sim --locked python scripts/heavy_flight_check.py --seeds 60 --jobs 4
uv run --project sim --locked python -m scripts.leo_products --seeds 20 --jobs 4
```

* Without `--preflight` the planner reads the checked-in catalog. The preflight section uses the current catalog, macro curves, cash, recent incidents and local receipt history. Inspect `preflight.stops` and `preflight.quote`. An empty list of economic stops is only one part of readiness. Human authorization remains mandatory.
* Solar payloads weigh 23.4 t on either polar route and 31.2 t on the Jiuquan route. The separate compute option uses three 10.95 t kits from Jiuquan, totaling 32.85 t. Its threshold is solar saturation at least 3.5 or a solar clearing price below $145/MWh. It never automatically switches product or launch site.
* The budget assumes a new Heavy, current regional manufacturing prices and the integral of buy-side AMM impact over each full fuel order. It includes the 2 t purchase buffer above the 870 t tank load. It excludes subsequent launch, service, financing and repair charges. The reserve is checked independently. A market move between preview and order can still change the fill.
* Compute break-even is an optimistic gross-receipts calculation. It assumes 4.5 PFLOP-ticks per fully powered, cool cluster with at least 5,400 kbps of downlink per satellite and no future price change. Actual service falls with link loss, heat and degradation.
* The flight comparison runs two offline models. The site comparison tests the selected guardian on catalog-derived hardware under four hazards for 72 ticks each. Supply a locally saved catalog via `--catalog PATH` to reproduce a specific environment. These models do not certify server behavior.
* A recent Kessler loss, missing or maximum catalog risk, stale quotes, a previous attempt on a wave, or a reserve breach can all stop a wave. If an epoch changes or a partial execution occurs, reconcile each receipt before doing anything else. Existing satellites and their control policies are outside a new wave.
