#!/bin/bash
# Restart only the bridge process (the supervisor respawns it in 3 s) so config.json / apps.json / agents are re-read.
export FAB_DATA="${FAB_DATA:-$(cd "$(dirname "$0")/.." && pwd)/data}"
P="$FAB_DATA/run.pid"
if [ -f "$P" ] && kill -0 "$(cat "$P")" 2>/dev/null; then
  pkill -P "$(cat "$P")" -f "agent_bridge" && echo "reloading (back in ~3 s)" || echo "bridge process not found"
else echo "not running; use scripts/start.sh"; fi
