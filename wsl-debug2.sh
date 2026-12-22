#!/usr/bin/env bash
set -u
cd "$HOME/friday-build" || exit 1
source .venv-linux/bin/activate

# console=True build from the FIXED sources
sed 's/console=False/console=True/' friday-linux.spec > friday-debug.spec
pyinstaller friday-debug.spec --noconfirm --distpath dist/linux-debug --workpath build/pyinstaller-debug >pyi-debug.log 2>&1
echo "PYI_EXIT=$?"

cd dist/linux-debug/friday || exit 1

echo "=== SELFTEST (console build) ==="
FRIDAY_SELFTEST=1 timeout 60 ./friday 2>&1 | tail -25
echo "SELFTEST_EXIT=$?"

echo "=== HEADLESS probe ==="
FRIDAY_HEADLESS_PORT=5017 timeout 40 ./friday >"$HOME/friday-build/headless.log" 2>&1 &
APP=$!
for i in $(seq 1 8); do
    sleep 4
    response=$(curl -s -m 3 http://127.0.0.1:5017/api/health)
    if [[ -n "$response" ]]; then
        echo "HEALTH: $response"
        break
    fi
done
kill "$APP" 2>/dev/null
echo "=== headless.log ==="
tail -15 "$HOME/friday-build/headless.log"
exit 0
