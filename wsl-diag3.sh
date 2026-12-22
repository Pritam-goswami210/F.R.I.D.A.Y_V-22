#!/usr/bin/env bash
# Deep diagnostics for the frozen Linux build. Runs INSIDE WSL.
set -u
BASE="$HOME/friday-build"

echo "=== toolchain ==="
which upx || echo "no upx"
"$BASE/.venv-linux/bin/pip" list 2>/dev/null | grep -iE "pyinstaller|webview|flask|google-genai|pydantic "

echo "=== frozen selftest with faulthandler ==="
cd "$BASE/dist/linux-debug/friday" 2>/dev/null || { echo "NO_DEBUG_BUILD"; exit 0; }
PYTHONFAULTHANDLER=1 FRIDAY_SELFTEST=1 timeout 60 ./friday > "$BASE/fh.log" 2>&1
echo "EXIT=$?"
tail -40 "$BASE/fh.log"

echo "=== kernel faults (last 5) ==="
printf '%s\n' "ahil" | sudo -S -p '' dmesg 2>/dev/null | grep -iE "friday|segfault" | tail -5

echo "=== staged import test in the frozen tree ==="
cd "$BASE/dist/linux-build/friday" 2>/dev/null || { echo "NO_BUILD"; exit 0; }
# Reproduce the frozen import environment with the venv python and _internal
# on sys.path — this shows the first import that actually fails, with a trace.
PYTHONPATH="$PWD/_internal" "$BASE/.venv-linux/bin/python" - <<'PY' 2>&1 | tail -25
import os, sys, traceback
os.environ.setdefault("FRIDAY_PORTABLE", "1")
sys.path.insert(0, os.environ["PYTHONPATH"])
sys.path.insert(0, os.getcwd())
for mod in ("config", "core.tools", "system.telemetry", "core.brain", "webview", "app"):
    try:
        __import__(mod)
        print("OK  ", mod)
    except SystemExit as exc:
        print("SYSEXIT", mod, exc)
        traceback.print_exc()
        break
    except BaseException:
        print("FAIL", mod)
        traceback.print_exc()
        break
PY
echo "=== DONE ==="
exit 0
