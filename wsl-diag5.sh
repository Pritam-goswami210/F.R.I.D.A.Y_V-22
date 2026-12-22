#!/usr/bin/env bash
# Extract execve + final writes from the strace log. Runs INSIDE WSL.
set -u
BASE="$HOME/friday-build"
ST="$BASE/st.log"

echo "=== execve calls (successful) ==="
grep -E "execve" "$ST" | grep -v "ENOENT" | head -10

echo "=== last stderr/stdout writes ==="
grep -E "write(1|2)," "$ST" | tail -8

echo "=== PIDs present ==="
awk '{print $1}' "$ST" | sort -u | head -10

echo "=== what 524 did (first execve + first 20 lines) ==="
grep -n "^524 " "$ST" | head -25

echo "=== what 525 did (first 20 lines) ==="
grep -n "^525 " "$ST" | head -25
exit 0
