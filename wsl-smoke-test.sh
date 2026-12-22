#!/usr/bin/env bash
# Headless smoke test for the built AppImage (runs inside WSL).
cd "$HOME/friday-build/squashfs-root" || exit 1
rm -f "$HOME/friday-build/smoke.log"
( FRIDAY_HEADLESS_PORT=5017 timeout 70 ./AppRun >"$HOME/friday-build/smoke.log" 2>&1 & )
ok=0
for i in $(seq 1 15); do
    sleep 4
    response=$(curl -s -m 3 http://127.0.0.1:5017/api/health)
    if [[ -n "$response" ]]; then
        echo "HEALTH: $response"
        code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:5017/)
        echo "INDEX: $code"
        ok=1
        break
    fi
done
if [[ $ok -eq 0 ]]; then
    echo "NO RESPONSE — app log tail:"
    tail -15 "$HOME/friday-build/smoke.log"
fi
pkill -f "FRIDAY_HEADLESS_PORT" 2>/dev/null
pkill -f squashfs-root/AppRun 2>/dev/null
exit 0
