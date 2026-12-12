#!/usr/bin/env sh
# Control daemon. DRY-RUN unless you pass:  --live --i-understand-live
# Extra flags are forwarded, e.g.:  scripts/run_daemon.sh --live --i-understand-live --allow-unqualified
set -u
cd "$(dirname "$0")/.."
mkdir -p logs data
while true; do
  python3 -m groundseg daemon "$@" >> logs/daemon.log 2>&1
  echo "$(date -u +%FT%TZ) daemon exited ($?), restarting in 2s" >> logs/daemon.log
  sleep 2
done
