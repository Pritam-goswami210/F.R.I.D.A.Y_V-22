#!/usr/bin/env bash
# Run the frozen debug build with unbuffered output to find the silent exit point.
set -u
BASE="$HOME/friday-build"
cd "$BASE/dist/linux-debug/friday" || { echo NO_DEBUG_BUILD; exit 0; }

rm -f "$BASE/unbuf.log"
PYTHONUNBUFFERED=1 PYTHONFAULTHANDLER=1 FRIDAY_SELFTEST=1 timeout 90 ./friday >"$BASE/unbuf.log" 2>&1
echo "EXIT=$?"
echo "=== full output ==="
cat "$BASE/unbuf.log"
exit 0
