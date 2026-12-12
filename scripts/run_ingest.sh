#!/usr/bin/env sh
# Persistent stream ingestor. Restart forever: the ingestor itself reconnects, this guards crashes.
set -u
cd "$(dirname "$0")/.."
mkdir -p logs data
while true; do
  python3 -m groundseg ingest --markets-every 10 >> logs/ingest.log 2>&1
  echo "$(date -u +%FT%TZ) ingestor exited ($?), restarting in 2s" >> logs/ingest.log
  sleep 2
done
