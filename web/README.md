# Space Swarm ground dashboard

Run from the repository root using the locked environment.

```sh
uv run --project sim --locked python -m web
```

Open [the dashboard](http://127.0.0.1:8765/) in a local browser. The existing ingestor supplies the SQLite data. The viewer never starts a second ingestor or contacts Space Race. If another machine runs ingest, open the viewer there or pass a consistent SQLite backup with `--db PATH`. The default is `SPACERACE_DB` or `data/groundseg.sqlite3`. Use `--catalog PATH` to choose the catalog for market analysis. Stop with Control-C.

For a presentation without company data, run the following command and open [the labeled demo](http://127.0.0.1:8766/). It uses temporary, deterministic data held in memory.

```sh
uv run --project sim --locked python -m web --demo --port 8766
```

## Reading the numbers

* **Overview** compares net economic value with up to two selected rivals. Use the company-only view to see small movements. Each point is a cached leaderboard observation. Missing observations are gaps. The four demand gauges use reported supply divided by capacity where available.
* **Cash and debt** show changes per elapsed tick within the last 24 ticks of the current stream epoch. The solar and compute lines use changes in cumulative revenue. Cash less debt includes trading, credit and escrow movements. Use the leaderboard for the official NEV.
* **Fleet & surface** shows the latest pulse, faults, passes and thermal classifications. Select a body and mineral to explore the newest recorded grade per coordinate. The color range is relative to the visible readings. At most 2,500 cells are returned.
* **Markets** separates completed inbound P2P payments from proposals, ads and order books. A receipt shows a tick only when the local event log contains a matching settlement. Resting orders show the quantity left at the last book update and disappear at expiry. Only actual fill packets supply the latest 20 trades, deduplicated by trade ID. Gross amounts exclude fees and purchases carry a minus sign. Check each source tick before relying on an opportunity.
* **Intel** includes local message excerpts. Keep the live viewer private. Use the demo when sharing a screen.
* **Queue** lets Karan or Navasini copy an exact command after checking that the request is still pending. Review the actions in the terminal. Only an authorized operator can approve there. The browser has no execution or approval endpoint.

The viewer binds only to loopback. The active tab checks the local database about every 3.5 seconds, pausing temporarily during interaction. Use Pause to hold the current display. A feed with no packet for 15 seconds is marked stale. Each refresh opens a new, read-only SQLite transaction so committed changes in the write-ahead log are visible. No database or schema is created if the input path is missing.
