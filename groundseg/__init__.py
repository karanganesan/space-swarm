"""Albion Ground Segment for Space Race v18.4.

Subsystems:
  groundseg.client   - typed REST transport (auth, gzip, safe-retry policy, idempotency)
  groundseg.db       - SQLite persistence keyed by (stream_epoch, seq)
  groundseg.ingest   - WebSocket stream ingestor with epoch/gap/lag recovery
  groundseg.astro    - J2000 Kepler ephemeris, Lambert/porkchop, launch azimuth
  groundseg.twin     - local 0.5 s RK4 flight twin + Python-subset VM sandbox
  groundseg.fsw      - versioned onboard flight software pipeline
  groundseg.daemon   - deterministic fast-loop control daemon
"""

__version__ = "0.1.0"
