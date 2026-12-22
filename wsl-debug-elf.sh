#!/usr/bin/env bash
# Debug: run the raw PyInstaller ELF directly, before any AppImage layer.
cd "$HOME/friday-build/dist/linux-build/friday" || exit 1
echo "=== files ==="
ls | head -5
echo "=== boot raw ELF with headless port ==="
FRIDAY_HEADLESS_PORT=5017 timeout 25 ./friday >"$HOME/friday-build/elf.log" 2>&1 &
APP=$!
for i in $(seq 1 5); do
    sleep 4
    response=$(curl -s -m 3 http://127.0.0.1:5017/api/health)
    if [[ -n "$response" ]]; then
        echo "HEALTH: $response"
        break
    fi
done
kill $APP 2>/dev/null
echo "=== elf.log ==="
cat "$HOME/friday-build/elf.log"
echo "=== friday.log locations ==="
find "$HOME/friday-build" -name "friday.log" -mmin -10 2>/dev/null
find "$HOME/.local/share/FRIDAY" -type f 2>/dev/null | head -5
exit 0
