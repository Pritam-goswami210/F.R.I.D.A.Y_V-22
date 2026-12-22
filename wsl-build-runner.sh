#!/usr/bin/env bash
# Runner executed INSIDE WSL: copies sources to ext4, builds the AppImage,
# copies it back to /mnt/c. Idempotent — safe to re-run after a partial build.
set -uo pipefail

SRC="/mnt/c/Users/lovel/Desktop/project_v1/codebase/~FRIDAY/v3"
WORK="$HOME/friday-build"
LOG="$WORK/build.log"
mkdir -p "$WORK"

{
echo "=== copy sources $(date +%T) ==="
cd "$SRC" || exit 1
for item in app.py config.py friday-linux.spec build_linux.sh requirements.txt icon.ico templates static core system vision memory computer; do
    cp -r "$item" "$WORK/" || echo "copy failed: $item"
done
cd "$WORK" || exit 1

echo "=== system deps check $(date +%T) ==="
if ! python3 -c 'import gi; gi.require_version("WebKit2", "4.1")' 2>/dev/null; then
    echo "WebKit2 typelib missing — cannot continue (apt install ran earlier?)"
    exit 1
fi

echo "=== venv + pip $(date +%T) ==="
if [[ ! -d .venv-linux ]]; then
    python3 -m venv --system-site-packages .venv-linux
fi
source .venv-linux/bin/activate
pip install --upgrade pip wheel
pip install -r requirements.txt pyinstaller
echo "=== pip done $(date +%T) ==="

echo "=== pyinstaller $(date +%T) ==="
pyinstaller friday-linux.spec --noconfirm --distpath dist/linux-build --workpath build/pyinstaller-linux
echo "=== pyinstaller done $(date +%T) ==="

echo "=== appdir + appimage $(date +%T) ==="
./build_linux.sh
echo "=== build.sh done $(date +%T) ==="

cp -f dist/*.AppImage "$SRC/dist/" || echo "copy back failed"
echo "=== ALL DONE $(date +%T) ==="
ls -lh "$SRC/dist/"*.AppImage
} >> "$LOG" 2>&1
exit $?
