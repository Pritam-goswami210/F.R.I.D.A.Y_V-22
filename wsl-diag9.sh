#!/usr/bin/env bash
# Show the final strace lines of the main app process before it exited 1.
set -u
ST="$HOME/friday-build/st.log"
[ -f "$ST" ] || { echo NO_STRACE_LOG; exit 0; }

echo "=== final 40 lines of pid 521 before exit_group(1) at line 5870 ==="
sed -n '5830,5872p' "$ST"
exit 0
