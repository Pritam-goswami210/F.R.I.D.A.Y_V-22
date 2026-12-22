#!/usr/bin/env bash
# Smoke test for the built artifacts. All app output goes to log files so the
# windowed bootloader cannot swallow diagnostics.
set -u
BASE="$HOME/friday-build"
mkdir -p "$BASE"

echo "== artifact sizes =="
ls -l "$BASE/dist/linux-build/friday/friday" 2>/dev/null

echo "== raw ELF, headless port =="
cd "$BASE/dist/linux-build/friday" || exit 1
FRIDAY_HEADLESS_PORT=5017 timeout 40 ./friday >"$BASE/elf-headless.log" 2>&1 &
APP=$!
SERVED=0
for i in $(seq 1 9); do
    sleep 4
    if curl -s -m 3 http://127.0.0.1:5017/api/health | grep -q status; then
        curl -s -m 3 http://127.0.0.1:5017/api/health
        echo ""
        SERVED=1
        break
    fi
    kill -0 "$APP" 2>/dev/null || { echo "APP DIED after ~$((i*4))s"; break; }
done
kill "$APP" 2>/dev/null; wait "$APP" 2>/dev/null
echo "SERVED=$SERVED"
echo "--- elf-headless.log ---"
cat "$BASE/elf-headless.log"
echo "--- ELF exits with code above ---"
exit 0
