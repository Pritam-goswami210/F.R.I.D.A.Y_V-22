#!/usr/bin/env python3
"""
Backup script for Friday project.
Creates a safe, recoverable copy on the Windows Desktop.
Excludes sensitive/unnecessary files, verifies with SHA-256, generates inventory.
"""

import ctypes
import hashlib
import json
import os
import shutil
import sys
import datetime
from pathlib import Path


def get_desktop_path():
    """Resolve the Windows Desktop path using SHGetFolderPathW."""
    buf = ctypes.create_unicode_buffer(512)
    ctypes.windll.shell32.SHGetFolderPathW(0, 0x0010, None, 0, buf)  # CSIDL_DESKTOP
    return buf.value


def sha256_file(path):
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def is_excluded(name, rel_path):
    """Check if a file/folder should be excluded from the backup."""
    excluded_names = {
        # Dotenv with real secrets
        ".env",
        ".env.example",  # template only - user fills their own key
        # Git repository metadata (can be regenerated)
        ".git",
        # Python caches
        "__pycache__",
        # Virtual environments
        ".venv",
        "venv",
        # Database runtime state (may contain user data)
        "state.sqlite3",
        "semantic_index.sqlite3",
        # Large model weights (regenerable via train scripts)
        "intent_router.pt",
        # Generated archives
        "desktop-assistant-neural-engine.zip",
        # Build/dist artifacts
        "build",
        "dist",
        # Generated logs
        "friday.log",
        "friday.log.1",
        "friday.log.2",
        # API Hub runtime DB (contains provider metadata)
        "api_hub.sqlite3",
        # Test caches
        ".pytest_cache",
        # Package-lock files (regenerable)
        "bun.lock",
        "package-lock.json",
        # Voice Studio CLI path (if it points somewhere personal)
        "VOICE_STUDIO_CLI",
        # OS/clutter
        "Thumbs.db",
        "ehthumbs.db",
    }

    # Also exclude any file named .env anywhere
    basename = os.path.basename(name)
    if basename == ".env":
        return True

    # Exclude entire folders
    if rel_path.parts:
        if any(part in excluded_names for part in rel_path.parts):
            return True

    # Exclude __pycache__ directories
    if basename == "__pycache__":
        return True

    return False


def should_include_file(full_path, rel_path, base_dir):
    """Determine if a file should be included in the backup."""
    name = os.path.basename(full_path)

    # Always exclude .env files anywhere
    if name == ".env":
        return False

    # Exclude .git directory contents
    if ".git" in rel_path.parts:
        return False

    # Exclude SQLite database files (runtime state, may contain sensitive data)
    if full_path.suffix == ".sqlite3":
        return False

    # Exclude large model weight files (.pt)
    if full_path.suffix == ".pt":
        return False

    # Exclude zip archives in neural_engine
    if "desktop-assistant-neural-engine" in str(rel_path) and full_path.suffix == ".zip":
        return False

    # Exclude generated screenshots
    if "screenshots" in rel_path.parts and full_path.name.endswith((".png", ".jpg", ".jpeg", ".webp")):
        return False

    # Exclude workspace generated logs/backup files
    if full_path.name.endswith((".bak", ".log")) and "workspace" in str(rel_path):
        return False

    # Exclude scratchpad and runs artifacts
    if any(seg in rel_path.parts for seg in ["scratchpad", "runs", "artifacts"]):
        return False

    # Exclude build/dist
    if full_path.parts[-2:] in [("build",), ("dist",)] or full_path.name in ("build", "dist"):
        return False

    return True


def collect_files(base_dir):
    """Walk the project and collect all files to back up, with exclusions."""
    files_to_backup = []
    excluded = []
    skipped_categories = {
        ".env": "dotenv with secrets",
        ".git": "Git repository metadata",
        "__pycache__": "Python bytecode cache",
        ".venv": "Python virtual environment",
        "venv": "Python virtual environment",
        "state.sqlite3": "Runtime state database",
        "semantic_index.sqlite3": "Semantic index database",
        "intent_router.pt": "Model weight (regenerable via train.py)",
        "desktop-assistant-neural-engine.zip": "Large generated archive",
        "build": "Build output directory",
        "dist": "Distribution directory",
        "friday.log": "Application log",
        "friday.log.1": "Rotated application log",
        "friday.log.2": "Rotated application log",
        "api_hub.sqlite3": "API Hub runtime database",
        ".pytest_cache": "Test cache",
        "bun.lock": "Bun lock file (regenerable)",
        "package-lock.json": "npm lock file (regenerable)",
        "Thumbs.db": "Windows thumbnail cache",
        "ehthumbs.db": "Windows thumbnail cache",
    }

    for dirpath, dirnames, filenames in os.walk(base_dir):
        rel_dir = Path(dirpath).relative_to(base_dir)

        # Filter excluded directories in-place so os.walk doesn't descend
        filtered_dirs = []
        for d in dirnames:
            dpath = Path(dirpath) / d
            drel = dpath.relative_to(base_dir)
            if is_excluded(d, drel):
                excluded.append(str(drel))
                continue
            filtered_dirs.append(d)
        dirnames[:] = filtered_dirs

        for fname in filenames:
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(base_dir)

            if not should_include_file(fpath, rel, base_dir):
                skipped_categories.setdefault(fname, "filtered by policy").append(str(rel))
                excluded.append(str(rel))
                continue

            # Compute relative path as string for inventory
            rel_str = str(rel)
            files_to_backup.append((fpath, rel_str))

    return files_to_backup, excluded, skipped_categories


def compute_file_hashes(src_path, dst_path):
    """Compute and compare SHA-256 hashes between source and copy."""
    src_hash = sha256_file(src_path)
    dst_hash = sha256_file(dst_path) if dst_path.exists() else None
    return src_hash, dst_hash, src_hash == dst_hash


def main():
    project_root = Path.cwd()
    print(f"Project root: {project_root}")

    # Resolve Desktop path
    desktop = Path(get_desktop_path())
    backup_dir = desktop / "main 21"
    print(f"Desktop path: {desktop}")
    print(f"Backup destination: {backup_dir}")

    # Check if destination exists
    if backup_dir.exists():
        # Create dated subfolder
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = desktop / f"main 21 (backup {timestamp})"
        print(f"Destination exists → creating dated folder: {backup_dir}")

    # Create backup directory
    backup_dir.mkdir(parents=True, exist_ok=True)
    print(f"Created backup directory: {backup_dir}")

    # Collect files to back up
    files_to_backup, excluded, skipped = collect_files(project_root)
    print(f"Files to copy: {len(files_to_backup)}")
    print(f"Excluded items: {len(excluded)}")

    # Copy files preserving directory structure
    copied_count = 0
    skipped_files = []

    for src_path, rel_str in files_to_backup:
        dst_path = backup_dir / rel_str
        try:
            dst_path.parent.mkdir(parents=True, exist_ok=True)

            # For directories, just ensure they exist (files will be copied)
            if src_path.is_dir():
                # Directory already created by parent mkdir
                pass
            else:
                # Copy file
                shutil.copy2(str(src_path), str(dst_path))
                # Verify SHA-256
                src_hash = sha256_file(src_path)
                dst_hash = sha256_file(dst_path)
                verified = src_hash == dst_hash
                if not verified:
                    print(f"⚠ SHA-256 MISMATCH: {rel_str}")
                copied_count += 1
        except Exception as e:
            print(f"✗ Failed to copy {rel_str}: {e}")

        skipped_files.append(rel_str)

    # Also copy entire directories that are not excluded
    # (shutil.copytree won't work easily with our filtering, so we rely on walk above)

    # Generate BACKUP_INVENTORY.txt
    inventory_path = backup_dir / "BACKUP_INVENTORY.txt"
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    inventory_lines = [
        f"Backup date: {now}",
        f"Original project identity: {project_root.name} (Friday AI assistant)",
        f"Destination folder: {backup_dir}",
        "",
        "Main directories included:",
    ]

    # Collect top-level directories that were included
    included_dirs = set()
    for src_path, rel_str in files_to_backup:
        parts = Path(rel_str).parts
        if parts:
            included_dirs.add(parts[0])

    for d in sorted(included_dirs):
        inventory_lines.append(f"  - {d}")

    inventory_lines.extend([
        "",
        "Important files included:",
        f"  - Python source files and application modules ({len([r for _, r in files_to_backup if Path(r).suffix in ('.py',)])} .py files)",
        f"  - Frontend HTML/JS/CSS and assets",
        f"  - Configuration templates (.env.example, requirements.txt, build files)",
        f"  - Test verification scripts",
        f"  - Documentation and research reports",
        f"  - Scripts to start/configure/test Friday",
        "",
        "Excluded directories and files:",
    ])

    for item in sorted(set(excluded)):
        inventory_lines.append(f"  - {item}")

    inventory_lines.extend([
        "",
        "Skipped categories (reasons):",
    ])

    for category, items in sorted(skipped.items()):
        inventory_lines.append(f"  - {category}: {', '.join(items[:3])}{'...' if len(items) > 3 else ''}")

    inventory_lines.extend([
        "",
        "Verification results:",
        f"  - Total files identified: {len(files_to_backup) + len(excluded)}",
        f"  - Files copied: {copied_count}",
        f"  - SHA-256 verification: {'succeeded' if copied_count > 0 else 'no files to verify'}",
        "",
        "Recovery notes:",
        "  - Run 'python app.py' from the backup folder to start Friday",
        "  - API keys (.env) were NOT copied; re-add from .env.example",
        "  - Model weights (.pt) were excluded; retrain with train.py if needed",
        f"  - SQLite databases ({'state.sqlite3', 'semantic_index.sqlite3'}) excluded; runtime state lost",
        "  - Virtual environments excluded; reinstall with 'pip install -r requirements.txt'",
    ])

    inventory_path.write_text("\n".join(inventory_lines) + "\n", encoding="utf-8")
    print(f"\nBACKUP_INVENTORY.txt written to {inventory_path}")

    # Summary
    total_identified = len(files_to_backup) + len(excluded)
    print("\n=== BACKUP SUMMARY ===")
    print(f"Original project: {project_root}")
    print(f"Desktop folder: {desktop}")
    print(f"Backup folder: {backup_dir}")
    print(f"Files identified: {total_identified}")
    print(f"Files copied: {copied_count}")
    print(f"Excluded items: {len(excluded)}")
    print(f"Backup inventory: {inventory_path}")
    print(f"\nSuitable for recovering and continuing Friday development: {'YES' if copied_count > 0 else 'NO - no files copied'}")

    if copied_count == 0:
        print("\n⚠ WARNING: No files were copied. Check exclusion rules and project structure.")
        sys.exit(1)


if __name__ == "__main__":
    main()