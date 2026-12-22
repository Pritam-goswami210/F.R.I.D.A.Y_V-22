#!/usr/bin/env bash
# Search the existing strace log for error text in write() calls. Runs INSIDE WSL.
set -u
ST="$HOME/friday-build/st.log"
[ -f "$ST" ] || { echo NO_STACE_LOG; exit 0; }

echo "=== all write() calls with content ==="
grep -nE "^5[0-9]+ +write\(" "$ST" | head -20

echo "=== any Traceback / Error text ==="
grep -inE "traceback|error|exception|not found|no module" "$ST" | grep -vE "ENOENT|ESTALE" | head -25
exit 0
