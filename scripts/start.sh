#!/bin/bash
cd "$(dirname "$0")/.." || exit 1
export FAB_DATA="${FAB_DATA:-$PWD/data}"; mkdir -p "$FAB_DATA"
P="$FAB_DATA/run.pid"
if [ -f "$P" ] && kill -0 "$(cat "$P")" 2>/dev/null; then echo "already running"; exit 0; fi
setsid nohup scripts/run.sh >/dev/null 2>&1 &
echo $! > "$P"
echo "started (supervisor pid $!); log: $FAB_DATA/bridge.log"
