#!/usr/bin/env bash
# Identify fd 5 in the strace log and inspect context around the "blat" write.
set -u
ST="$HOME/friday-build/st.log"
[ -f "$ST" ] || { echo NO_STRACE_LOG; exit 0; }

echo "=== how fd 5 was created (openat/pipe/dup returning 5) ==="
grep -nE "^521 +(openat|open|pipe2?|dup3?|socket|memfd).* = 5$" "$ST" | head -5

echo "=== context around the blat write (lines 2960-3010) ==="
sed -n '2960,3010p' "$ST"

echo "=== openat calls before the blat write ==="
head -3000 "$ST" | grep -E "^521 +openat" | tail -15
exit 0
