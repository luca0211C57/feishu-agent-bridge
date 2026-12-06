#!/bin/bash
# Supervisor loop: restarts the bridge if it exits. Normally started through scripts/start.sh.
cd "$(dirname "$0")/.." || exit 1
umask 077
export FAB_DATA="${FAB_DATA:-$PWD/data}" PYTHONUNBUFFERED=1
PY="${PYTHON:-python3}"
mkdir -p "$FAB_DATA"
while true; do
  "$PY" -m agent_bridge >> "$FAB_DATA/bridge.log" 2>&1
  echo "$(date '+%F %T') bridge exited ($?), restarting in 3s" >> "$FAB_DATA/bridge.log"
  sleep 3
done
