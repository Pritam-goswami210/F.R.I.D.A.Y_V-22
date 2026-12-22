#!/usr/bin/env bash
set -u
BASE="$HOME/friday-build"
cd "$BASE/dist/linux-build/friday" || exit 1
rm -f friday.log "$BASE/crash.txt"

FRIDAY_HEADLESS_PORT=5017 timeout 30 ./friday >"$BASE/elf2.log" 2>&1 &
APP=$!
wait "$APP"
echo "ELF_EXIT=$?"
sleep 1

echo "=== elf2.log ==="
cat "$BASE/elf2.log"
echo "=== friday.log (next to exe) ==="
cat friday.log 2>/dev/null || echo "MISSING"
echo "=== XDG state dir ==="
ls -la "$HOME/.local/share/FRIDAY" 2>/dev/null && cat "$HOME/.local/share/FRIDAY/friday.log" 2>/dev/null | tail -20
echo "=== crash.txt ==="
cat "$BASE/crash.txt" 2>/dev/null || echo "MISSING"
exit 0
