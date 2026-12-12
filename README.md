# space-swarm — Albion Ground Segment (Space Race v18.4)

Work in progress. Team-owned ground segment for the Space Race simulation:

- `groundseg/client.py` — REST transport (auth, gzip, safe-retry policy, idempotency, metering guards)
- `groundseg/db.py` — SQLite store keyed by `(stream_epoch, seq)`
- `groundseg/ingest.py` — WebSocket stream ingestor (ticket, hello/epoch reset, gap + lag backfill, reconnect)
- `groundseg/astro/` — J2000 Kepler ephemeris, Lambert/porkchop `tof_hours` planner, launch azimuth solver
- `groundseg/twin/` — local 0.5 s RK4 flight twin + onboard Python-subset VM sandbox
- `spacerace-docs/` — ICD bundle and catalog snapshot pulled from the server

Setup: `cp .env.example .env` and set `SPACERACE_TOKEN`. Secrets (`.env`, `.mcp.json`) are git-ignored.
