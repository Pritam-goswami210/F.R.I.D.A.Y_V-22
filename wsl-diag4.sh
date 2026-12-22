#!/usr/bin/env bash
# Strace the frozen debug build to find where it exits 1. Runs INSIDE WSL.
set -u
BASE="$HOME/friday-build"

echo "=== ldd missing libs ==="
cd "$BASE/dist/linux-debug/friday" 2>/dev/null || { echo NO_DEBUG_BUILD; exit 0; }
ldd friday 2>&1 | grep -i "not found" || echo "all libs resolve"

if ! command -v strace >/dev/null 2>&1; then
    echo "installing strace"
    printf '%s\n' "ahil" | sudo -S -p '' apt-get install -y -qq strace >/dev/null 2>&1
fi

echo "=== strace selftest run ==="
rm -f "$BASE/st.log"
PYTHONFAULTHANDLER=1 FRIDAY_SELFTEST=1 strace -f -qq -o "$BASE/st.log" timeout 60 ./friday >/dev/null 2>&1
echo "EXIT=$?"

echo "--- last 30 syscalls ---"
tail -30 "$BASE/st.log"
echo "--- exit_group / signals ---"
grep -nE "exit_group|SIGSEGV|SIGABRT|SIGILL" "$BASE/st.log" | tail -10
exit 0
