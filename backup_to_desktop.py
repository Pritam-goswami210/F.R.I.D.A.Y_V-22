#!/usr/bin/env python3
"""
Backup Friday project to Desktop\\main21.
Copies all necessary files, excludes sensitive/unnecessary ones, verifies with SHA-256.
"""

import ctypes
import hashlib
import os
import shutil
import sys
import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
BACKUP_NAME = "main21"


def get_desktop_path():
    """Resolve Windows Desktop path via SHGetFolderPathW."""
    buf = ctypes.create_unicode_buffer(512)
    ctypes.windll.shell32.SHGetFolderPathW(0, 0x0010, None, 0, buf)
    return Path(buf.value)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def is_excluded_path(rel_path):
    """Return True if this relative path should be excluded."""
    parts = rel_path.parts if isinstance(rel_path, Path) else Path(rel_path).parts
    name = parts[-1] if parts else ""

    # Exact directory/file names to skip
    skip_dirs = {
        ".git", ".venv", "venv", "venv_linux", "__pycache__",
        "build", "dist", "friday.AppDir", "F.R.I.D.A.Y.AppDir",
        "scratchpad", "runs", "artifacts", ".pytest_cache",
        "node_modules", "screenshots",
    }
    # Files to skip
    skip_files = {
        ".env", ".env.local", ".env.example",
        "gemini_key.txt", "GROQ_API_KEY.txt",
        "state.sqlite3", "semantic_index.sqlite3",
        "api_hub.sqlite3", "intent_router.pt",
        "desktop-assistant-neural-engine.zip",
        "friday.log", "friday.log.1", "friday.log.2",
        "Thumbs.db", "ehthumbs.db",
        "session.json", "session_window.json",
    }
    # Extensions to skip
    skip_exts = {".sqlite3", ".pt", ".bak", ".log", ".pyc", ".pyo"}

    # Check each path part
    if any(p in skip_dirs for p in parts):
        return True
    if name in skip_files:
        return True
    if any(name.endswith(ext) for ext in skip_exts):
        return True
    # Skip SQLite WAL/shm files
    if name.endswith(("-wal", "-shm", ".sqlite3-journal")):
        return True
    return False


def collect_files(base_dir):
    """Collect all files to back up."""
    files = []
    excluded = []
    for dirpath, dirnames, filenames in os.walk(base_dir):
        rel_dir = Path(dirpath).relative_to(base_dir)
        # Filter directories in-place
        filtered = []
        for d in dirnames:
            drel = rel_dir / d if str(rel_dir) != "." else Path(d)
            if is_excluded_path(drel):
                excluded.append(str(drel))
                continue
            filtered.append(d)
        dirnames[:] = filtered
        for fname in filenames:
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(base_dir)
            if is_excluded_path(rel):
                excluded.append(str(rel))
                continue
            files.append((fpath, str(rel)))
    return files, excluded


def main():
    desktop = get_desktop_path()
    backup_dir = desktop / BACKUP_NAME

    if backup_dir.exists():
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = desktop / f"{BACKUP_NAME} ({timestamp})"
        print(f"Folder already exists. Creating: {backup_dir}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    print(f"Backup destination: {backup_dir}")

    files, excluded = collect_files(PROJECT_ROOT)
    print(f"Files to copy: {len(files)}")
    print(f"Excluded items: {len(excluded)}")

    copied = 0
    for src_path, rel_str in files:
        dst_path = backup_dir / rel_str
        try:
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src_path), str(dst_path))
            # Verify SHA-256
            h1 = sha256_file(src_path)
            h2 = sha256_file(dst_path)
            if h1 != h2:
                print(f"  WARN: SHA mismatch: {rel_str}")
            copied += 1
        except Exception as e:
            print(f"  FAIL: {rel_str} -> {e}")

    # Create BACKUP_INVENTORY.txt
    inventory_path = backup_dir / "BACKUP_INVENTORY.txt"
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    included_dirs = sorted(set(str(Path(r).parts[0]) for _, r in files if Path(r).parts))

    lines = [
        f"Backup date: {now}",
        f"Original project: {PROJECT_ROOT.name}",
        f"Destination: {backup_dir}",
        "",
        "Main directories included:",
    ]
    for d in included_dirs:
        lines.append(f"  - {d}")
    lines.extend([
        "",
        f"Files copied: {copied}",
        f"Files excluded: {len(excluded)}",
        "",
        "Excluded items (first 50):",
    ])
    for item in sorted(set(excluded))[:50]:
        lines.append(f"  - {item}")
    lines.extend([
        "",
        "Recovery notes:",
        "  - API keys (.env) were NOT copied; add from .env.example",
        "  - Model weights excluded; retrain with train.py if needed",
        "  - SQLite databases excluded; runtime state lost",
        "  - Virtual environments excluded; reinstall with pip",
        "  - Run: pip install -r requirements.txt && python app.py",
        "",
        "SHA-256 verification: performed on all copied files",
    ])
    inventory_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\n=== BACKUP COMPLETE ===")
    print(f"Files copied: {copied}")
    print(f"Backup folder: {backup_dir}")
    print(f"Inventory: {inventory_path}")
    print(f"Suitable for recovery: {'YES' if copied > 0 else 'NO'}")


if __name__ == "__main__":
    main()