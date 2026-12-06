#!/bin/bash
export FAB_DATA="${FAB_DATA:-$(cd "$(dirname "$0")/.." && pwd)/data}"
P="$FAB_DATA/run.pid"
[ -f "$P" ] && kill -- -"$(cat "$P")" 2>/dev/null
rm -f "$P"; echo stopped
