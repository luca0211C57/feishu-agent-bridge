#!/bin/bash
# Offline test suite: no Feishu credentials, no agent CLIs, no API keys, no network.
cd "$(dirname "$0")/.." || exit 1
PY="${PYTHON:-python3}"
set -e
"$PY" -m compileall -q agent_bridge tests
"$PY" tests/selftest.py | tail -n 4
"$PY" tests/test_backends.py | tail -n 3
"$PY" tests/timeout_test.py | tail -n 2
"$PY" -m agent_bridge.dryrun > /dev/null && echo "dry run OK"
echo "ALL TESTS PASSED"
