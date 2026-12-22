"""F.R.I.D.A.Y. PROJECTS - durable project storage and recovery.

Owns everything under ``workspace/projects/`` plus the standalone session
snapshot (``workspace/standalone.json``) and the active-context record
(``workspace/session.json``).

Design rules:
- Project directories are created in a staging folder and renamed into place,
  so an incomplete project is never listed.
- Multi-file updates use a transaction journal (``.txn/<txn_id>/``) with
  per-transaction backups and temp files, so a crash cannot leave a half
  written project. Recovery is idempotent.
- Destructive UI actions use short lived, single use confirmation records
  created and validated on the server.
- ``session.json`` is the only authority for the active context and for an
  interrupted context switch.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from config import WORKSPACE_DIR

SCHEMA_VERSION = 1
WORKSPACE_FORMAT = "friday-project-workspace-1"

MAX_NAME = 120
MAX_BRIEF = 8000
MAX_TEXT = 200_000
MAX_UPLOAD = 20 * 1024 * 1024
# Executable/script types are rejected as project uploads.
_BLOCKED_UPLOAD_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".com", ".msi", ".dll", ".scr", ".ps1", ".vbs",
    ".vbe", ".js", ".jse", ".wsf", ".wsh", ".lnk", ".reg", ".jar", ".pif", ".cpl",
})
MAX_TASKS = 500
MAX_IDEAS = 500
MAX_PARTS = 500
MAX_FILES = 1000
MAX_ACTIVITY = 5000
MAX_REVISIONS = 20

ENTITY_FILES = ("parts.json", "tasks.json", "ideas.json", "files.json")
DATA_FILES = ("layout.json", "visualizer.json", "workspace.json")
ALL_FILES = ("project.json", "brief.md", "plan.md", *ENTITY_FILES, *DATA_FILES)

DEFAULT_LAYOUT: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "active_tab": "overview",
    "panels": {},
    "dock_width": {"left": 300, "right": 360},
}

DEFAULT_VISUALIZER: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "mode": "empty",
    "active_part_id": None,
    "document_path": "",
    "free_camera": None,
    "exploded": False,
    "isolated_part_id": None,
    "hidden_part_ids": [],
}

DEFAULT_WORKSPACE: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "format": WORKSPACE_FORMAT,
    "objects": [],
    "selected": None,
    "layers": {},
    "camera": {"view": "isometric", "focus": None, "zoom": 1.0},
    "time": {"playing": True, "speed": 1.0, "elapsed": 0.0, "reversed": False},
    "mode": "standard",
    "split_view": False,
}

DEFAULT_SESSION: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "mode": "standalone",
    "active_project_id": None,
    "pending_transition": None,
    "updated_at": "",
}

CONFIRM_TTL_SECONDS = 300


class ProjectError(ValueError):
    """Safe, user-facing project error."""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _slug_safe(text: str, limit: int = 80) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", text or "").strip(" ._-")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:limit] or "untitled"


def _is_safe_name(name: str) -> bool:
    if not name or len(name) > 200:
        return False
    if ".." in name or "/" in name or "\\" in name:
        return False
    reserved = {
        "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    stem = name.split(".")[0].upper()
    return stem not in reserved and not name.endswith((" ", "."))


def _atomic_write_bytes(path: Path, data: bytes, *, backup: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex[:8] + ".tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        if backup and path.is_file():
            bak = path.with_name(path.name + ".bak")
            try:
                shutil.copyfile(path, bak)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _atomic_write_json(path: Path, payload: Any, *, backup: bool = False) -> None:
    _atomic_write_bytes(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        backup=backup,
    )


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        bak = path.with_name(path.name + ".bak")
        if bak.is_file():
            try:
                return json.loads(bak.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
        return None


def _text_default() -> str:
    return ""


class ProjectStore:
    """File backed project store with transaction recovery."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        workspace_dir: Path | None = None,
        cad_root: Path | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        base = Path(workspace_dir) if workspace_dir else Path(WORKSPACE_DIR)
        self.workspace_dir = base
        self.root = Path(root) if root else base / "projects"
        self.staging_dir = self.root / ".staging"
        self.trash_dir = self.root / ".trash"
        self.index_path = self.root / "index.json"
        self.cad_root = Path(cad_root) if cad_root else base / "cad"
        self.standalone_path = base / "standalone.json"
        self.session_path = base / "session.json"
        self._clock = clock or _now
        self._lock = threading.RLock()
        self._locks: dict[str, threading.RLock] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._client_secret = secrets.token_urlsafe(32)
        self._recovery_issues: list[dict[str, Any]] = []
        self._extra_roots = [self.cad_root]

    # ------------------------------------------------------------------
    # Path helpers
    # ------------------------------------------------------------------

    def client_secret(self) -> str:
        return self._client_secret

    def _project_lock(self, project_id: str) -> threading.RLock:
        with self._lock:
            return self._locks.setdefault(project_id, threading.RLock())

    def _validate_id(self, project_id: Any) -> str:
        value = str(project_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise ProjectError("Unknown project id.")
        return value

    def _project_dir(self, project_id: str) -> Path:
        value = self._validate_id(project_id)
        path = (self.root / value).resolve()
        try:
            path.relative_to(self.root.resolve())
        except ValueError as error:
            raise ProjectError("Project path is outside the projects folder.") from error
        return path

    def _ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def _confine(self, path: Path, allowed_roots: list[Path] | None = None) -> Path:
        resolved = path.resolve()
        roots = [r.resolve() for r in (allowed_roots or [self.root, *self._extra_roots])]
        for root in roots:
            try:
                resolved.relative_to(root)
                return resolved
            except ValueError:
                continue
        raise ProjectError("Path is outside the allowed folders.")

    def _file(self, project_id: str, name: str) -> Path:
        if not _is_safe_name(name):
            raise ProjectError("Invalid file name.")
        directory = self._project_dir(project_id)
        path = (directory / name).resolve()
        try:
            path.relative_to(directory.resolve())
        except ValueError as error:
            raise ProjectError("File path is outside the project.") from error
        return path

    def _normalize_name(self, name: Any) -> str:
        value = str(name or "").strip()
        if not value:
            raise ProjectError("A project name is required.")
        return value[:MAX_NAME]

    # ------------------------------------------------------------------
    # Atomic read/write helpers
    # ------------------------------------------------------------------

    def _write_json(self, project_id: str, name: str, payload: Any) -> None:
        _atomic_write_json(self._file(project_id, name), payload, backup=True)

    def _read_project_json(self, project_id: str, name: str, default: Any) -> Any:
        data = _read_json(self._file(project_id, name))
        return default if data is None else data

    # ------------------------------------------------------------------
    # Transaction journal
    # ------------------------------------------------------------------

    def _recover_dir(self, project_dir: Path) -> list[dict[str, Any]]:
        """Recover any pending transactions in one project directory.

        Idempotent: running it twice produces the same result.
        """
        txn_root = project_dir / ".txn"
        issues: list[dict[str, Any]] = []
        if not txn_root.is_dir():
            return issues
        for entry in sorted(txn_root.iterdir()):
            if not entry.is_dir() or entry.name.startswith(("failed-", "corrupt-")):
                continue
            manifest_path = entry / "manifest.json"
            if not manifest_path.is_file():
                # No manifest means no target file was replaced by this
                # transaction. Only temp/backup files exist; remove them.
                shutil.rmtree(entry, ignore_errors=True)
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                entries = manifest.get("entries") if isinstance(manifest, dict) else None
                if not isinstance(entries, list) or not entries:
                    raise ValueError("manifest has no entries")
            except Exception:
                failed = txn_root / f"corrupt-{entry.name}"
                try:
                    entry.rename(failed)
                except OSError:
                    pass
                issues.append({"txn": entry.name, "issue": "corrupt manifest", "action": "quarantined"})
                continue
            issue = self._recover_entry(project_dir, entry, manifest, entries)
            if issue:
                issues.append(issue)
            else:
                shutil.rmtree(entry, ignore_errors=True)
        return issues

    def _recover_entry(
        self, project_dir: Path, entry: Path, manifest: dict[str, Any], entries: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        def resolve_target(item: dict[str, Any]) -> Path | None:
            try:
                if item.get("scope") == "cad":
                    return self._confine(Path(item["target"]), [self.cad_root])
                return self._confine(project_dir / item["target"], [project_dir])
            except Exception:
                return None

        resolved: list[tuple[dict[str, Any], Path | None]] = [(item, resolve_target(item)) for item in entries]
        if any(path is None for _item, path in resolved):
            _quarantine(entry)
            return {"txn": entry.name, "issue": "unresolved target path", "action": "quarantined"}

        # Roll forward when every target matches the committed content.
        all_new = True
        for item, target in resolved:
            if not target.is_file():
                all_new = False
                break
            try:
                if _sha256(target.read_bytes()) != item.get("new_sha256"):
                    all_new = False
                    break
            except OSError:
                all_new = False
                break
        if all_new:
            try:
                (entry / "manifest.json").unlink(missing_ok=True)
            except OSError:
                _quarantine(entry)
                return {"txn": entry.name, "issue": "could not remove commit marker", "action": "needs_review"}
            return None

        # Otherwise roll back every target to its pre-transaction state.
        for item, target in resolved:
            assert target is not None
            existed = bool(item.get("existed_before"))
            if existed:
                backup_rel = item.get("backup")
                if not backup_rel:
                    _quarantine(entry)
                    return {"txn": entry.name, "issue": "missing backup path", "action": "needs_review"}
                backup = entry / backup_rel
                if not backup.is_file():
                    _quarantine(entry)
                    return {"txn": entry.name, "issue": "missing backup file", "action": "needs_review"}
                try:
                    data = backup.read_bytes()
                except OSError:
                    _quarantine(entry)
                    return {"txn": entry.name, "issue": "unreadable backup file", "action": "needs_review"}
                if item.get("backup_sha256") and _sha256(data) != item["backup_sha256"]:
                    _quarantine(entry)
                    return {"txn": entry.name, "issue": "corrupt backup file", "action": "needs_review"}
                try:
                    _atomic_write_bytes(target, data)
                except OSError:
                    # Transient failure (e.g. process crash mid-rollback). Keep
                    # the journal so the next recovery run can retry safely.
                    return {"txn": entry.name, "issue": "rollback write failed", "action": "retry_pending"}
            else:
                # New file: delete only if it matches the committed content.
                if target.is_file():
                    try:
                        if _sha256(target.read_bytes()) == item.get("new_sha256"):
                            target.unlink()
                    except OSError:
                        return {"txn": entry.name, "issue": "rollback delete failed", "action": "retry_pending"}
        try:
            (entry / "manifest.json").unlink(missing_ok=True)
        except OSError:
            _quarantine(entry)
            return {"txn": entry.name, "issue": "could not remove manifest", "action": "needs_review"}
        return None

    def run_transaction(self, project_id: str, writes: dict[str, Any], *, cad_writes: dict[Path, bytes] | None = None) -> None:
        """Atomically write several files for a project.

        ``writes`` maps a project file name to text (str) or bytes.
        ``cad_writes`` maps absolute CAD store paths to bytes.
        """
        with self._project_lock(project_id):
            project_dir = self._project_dir(project_id)
            if not project_dir.is_dir():
                raise ProjectError("Project was not found.")
            txn_root = project_dir / ".txn"
            if txn_root.is_dir() and any(txn_root.iterdir()):
                issues = self._recover_dir(project_dir)
                if issues or (txn_root.is_dir() and any(txn_root.iterdir())):
                    raise ProjectError("A previous project update needs review before saving.")
            txn_root.mkdir(parents=True, exist_ok=True)
            txn_id = uuid.uuid4().hex
            txn_dir = txn_root / txn_id
            (txn_dir / "temp").mkdir(parents=True)
            (txn_dir / "backup").mkdir(parents=True)
            now = self._clock()
            entries: list[dict[str, Any]] = []
            targets: list[tuple[Path, Path, Path | None]] = []
            try:
                items: list[tuple[Path, bytes, str]] = []
                for name, content in writes.items():
                    if name not in ALL_FILES:
                        raise ProjectError("Unsupported project file.")
                    data = content if isinstance(content, bytes) else str(content).encode("utf-8")
                    items.append((self._file(project_id, name), data, "project"))
                for path, data in (cad_writes or {}).items():
                    resolved = self._confine(Path(path), [self.cad_root])
                    items.append((resolved, data, "cad"))
                for index, (target, data, scope) in enumerate(items):
                    existed = target.is_file()
                    tmp = txn_dir / "temp" / f"{index:02d}__{target.name}"
                    tmp.write_bytes(data)
                    backup_path = None
                    backup_sha = None
                    if existed:
                        backup_path = txn_dir / "backup" / f"{index:02d}__{target.name}"
                        shutil.copyfile(target, backup_path)
                        backup_sha = _sha256(backup_path.read_bytes())
                    entry = {
                        "target": target.name if scope == "project" else str(target),
                        "scope": scope,
                        "temp": str(tmp.relative_to(txn_dir)).replace("\\", "/"),
                        "new_sha256": _sha256(data),
                        "existed_before": existed,
                        "backup": str(backup_path.relative_to(txn_dir)).replace("\\", "/") if backup_path else None,
                        "backup_sha256": backup_sha,
                    }
                    entries.append(entry)
                    targets.append((target, tmp, backup_path))
                manifest = {
                    "schema": 1,
                    "txn_id": txn_id,
                    "created_at": now,
                    "entries": entries,
                }
                _atomic_write_json(txn_dir / "manifest.json", manifest)
                for target, tmp, _backup in targets:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(tmp, target)
                # Verify every target.
                for entry, (target, _tmp, _backup) in zip(entries, targets):
                    if not target.is_file() or _sha256(target.read_bytes()) != entry["new_sha256"]:
                        raise OSError("written file failed verification")
                (txn_dir / "manifest.json").unlink(missing_ok=True)
            except Exception as error:
                issue = self._recover_entry(project_dir, txn_dir, {"entries": entries}, entries) if entries else None
                if not entries:
                    shutil.rmtree(txn_dir, ignore_errors=True)
                if isinstance(error, ProjectError):
                    raise
                raise ProjectError(f"Could not save project changes: {error}") from error
            finally:
                # Cleanup committed dirs; failed dirs are kept for review.
                if (txn_dir / "manifest.json").exists() is False and txn_dir.exists():
                    shutil.rmtree(txn_dir, ignore_errors=True)

    def recover_all(self) -> list[dict[str, Any]]:
        """Run startup recovery for all projects and return issues."""
        self._ensure_root()
        issues: list[dict[str, Any]] = []
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir() or directory.name.startswith("."):
                continue
            try:
                found = self._recover_dir(directory)
                if found:
                    issues.extend(found)
                    for item in found:
                        self.activity(directory.name, "recovery", f"Recovery: {item.get('issue')} ({item.get('action')})")
            except OSError:
                continue
        # Remove stale staging folders (never visible to the user).
        if self.staging_dir.is_dir():
            shutil.rmtree(self.staging_dir, ignore_errors=True)
        self._recovery_issues = issues
        return issues

    def recovery_issues(self) -> list[dict[str, Any]]:
        return list(self._recovery_issues)

    # ------------------------------------------------------------------
    # Session and standalone state
    # ------------------------------------------------------------------

    def read_session(self) -> dict[str, Any]:
        data = _read_json(self.session_path)
        if not isinstance(data, dict):
            return dict(DEFAULT_SESSION)
        session = dict(DEFAULT_SESSION)
        session.update({k: data.get(k, session[k]) for k in session if k in data})
        if session["mode"] not in ("standalone", "project"):
            session["mode"] = "standalone"
            session["active_project_id"] = None
        return session

    def write_session(
        self,
        mode: str,
        active_project_id: str | None,
        pending_transition: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if mode not in ("standalone", "project"):
                raise ProjectError("Invalid session mode.")
            session = {
                "schema_version": SCHEMA_VERSION,
                "mode": mode,
                "active_project_id": active_project_id if mode == "project" else None,
                "pending_transition": pending_transition,
                "updated_at": self._clock(),
            }
            _atomic_write_json(self.session_path, session, backup=True)
            return session

    def active_project_id(self) -> str | None:
        session = self.read_session()
        if session.get("mode") == "project" and session.get("active_project_id"):
            pid = str(session["active_project_id"])
            try:
                if self._project_dir(pid).is_dir():
                    return pid
            except ProjectError:
                return None
        return None

    def read_standalone(self) -> dict[str, Any] | None:
        data = _read_json(self.standalone_path)
        return data if isinstance(data, dict) else None

    def write_standalone(self, scene: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "format": WORKSPACE_FORMAT,
            "saved_at": self._clock(),
            "scene": scene,
        }
        _atomic_write_json(self.standalone_path, payload, backup=True)
        return payload

    # ------------------------------------------------------------------
    # Project CRUD
    # ------------------------------------------------------------------

    def _empty_project_files(self, project_id: str, name: str, brief: str) -> dict[str, Any]:
        now = self._clock()
        return {
            "project.json": {
                "schema_version": SCHEMA_VERSION,
                "id": project_id,
                "name": name,
                "brief": brief[:MAX_BRIEF],
                "status": "active",
                "state": "ready",
                "created_at": now,
                "updated_at": now,
                "revision": 1,
                "cad_refs": [],
            },
            "brief.md": f"# {name}\n\n{brief.strip()}\n" if brief.strip() else f"# {name}\n\n",
            "plan.md": f"# {name} — Plan\n\n",
            "parts.json": {"schema_version": SCHEMA_VERSION, "parts": []},
            "tasks.json": {"schema_version": SCHEMA_VERSION, "tasks": []},
            "ideas.json": {"schema_version": SCHEMA_VERSION, "ideas": []},
            "files.json": {"schema_version": SCHEMA_VERSION, "files": []},
            "layout.json": dict(DEFAULT_LAYOUT),
            "visualizer.json": dict(DEFAULT_VISUALIZER),
            "workspace.json": dict(DEFAULT_WORKSPACE),
        }

    def create_project(self, name: str | None = None, brief: str = "", *, project_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._ensure_root()
            clean_name = (str(name or "").strip() or "Untitled Project")[:MAX_NAME]
            pid = project_id or uuid.uuid4().hex
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", pid):
                raise ProjectError("Invalid project id.")
            final_dir = self._project_dir(pid)
            if final_dir.exists():
                raise ProjectError("A project with that id already exists.")
            staging = self.staging_dir / f"{pid}__{uuid.uuid4().hex[:8]}"
            staging.mkdir(parents=True, exist_ok=False)
            try:
                files = self._empty_project_files(pid, clean_name, brief)
                # project.json is written last inside staging.
                order = [item for item in files if item != "project.json"] + ["project.json"]
                for fname in order:
                    content = files[fname]
                    data = (
                        content.encode("utf-8")
                        if isinstance(content, str)
                        else json.dumps(content, ensure_ascii=False, indent=2).encode("utf-8")
                    )
                    (staging / fname).write_bytes(data)
                (staging / "activity.jsonl").write_text(
                    json.dumps({"at": self._clock(), "kind": "created", "message": "Project created"}) + "\n",
                    encoding="utf-8",
                )
                self.staging_dir.mkdir(parents=True, exist_ok=True)
                os.rename(staging, final_dir)
            except Exception as error:
                shutil.rmtree(staging, ignore_errors=True)
                if isinstance(error, ProjectError):
                    raise
                raise ProjectError(f"Could not create project: {error}") from error
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            self._rebuild_index()
        return self.get_project(pid)

    def list_projects(self) -> list[dict[str, Any]]:
        self._ensure_root()
        projects: list[dict[str, Any]] = []
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir() or directory.name.startswith("."):
                continue
            meta = _read_json(directory / "project.json")
            if not isinstance(meta, dict) or meta.get("state") != "ready":
                continue
            projects.append(
                {
                    "id": directory.name,
                    "name": meta.get("name", "Untitled Project"),
                    "status": meta.get("status", "active"),
                    "updated_at": meta.get("updated_at", ""),
                    "created_at": meta.get("created_at", ""),
                    "brief": str(meta.get("brief", ""))[:240],
                    "revision": meta.get("revision", 1),
                }
            )
        projects.sort(key=lambda item: str(item.get("updated_at", "")), reverse=True)
        return projects

    def _rebuild_index(self) -> None:
        projects = []
        for item in self.list_projects():
            projects.append({k: item[k] for k in ("id", "name", "status", "updated_at", "created_at")})
        payload = {"schema_version": SCHEMA_VERSION, "projects": projects}
        try:
            _atomic_write_json(self.index_path, payload)
        except OSError:
            pass

    def get_active_project(self) -> dict[str, Any] | None:
        pid = self.active_project_id()
        return self.get_project(pid) if pid else None

    def get_project(self, project_id: str) -> dict[str, Any]:
        pid = self._validate_id(project_id)
        directory = self._project_dir(pid)
        if not directory.is_dir():
            raise ProjectError("Project was not found.")
        meta = _read_json(directory / "project.json")
        if not isinstance(meta, dict) or meta.get("state") != "ready":
            raise ProjectError("Project data is incomplete or unreadable.")
        snapshot = {
            "id": pid,
            "name": meta.get("name", "Untitled Project"),
            "brief": meta.get("brief", ""),
            "status": meta.get("status", "active"),
            "created_at": meta.get("created_at", ""),
            "updated_at": meta.get("updated_at", ""),
            "revision": meta.get("revision", 1),
            "cad_refs": meta.get("cad_refs", []),
            "brief_md": self._read_text(pid, "brief.md"),
            "plan_md": self._read_text(pid, "plan.md"),
            "parts": self._read_project_json(pid, "parts.json", {"parts": []}).get("parts", []),
            "tasks": self._read_project_json(pid, "tasks.json", {"tasks": []}).get("tasks", []),
            "ideas": self._read_project_json(pid, "ideas.json", {"ideas": []}).get("ideas", []),
            "files": self._read_project_json(pid, "files.json", {"files": []}).get("files", []),
            "layout": self._read_project_json(pid, "layout.json", dict(DEFAULT_LAYOUT)),
            "visualizer": self._read_project_json(pid, "visualizer.json", dict(DEFAULT_VISUALIZER)),
            "workspace": self._read_project_json(pid, "workspace.json", dict(DEFAULT_WORKSPACE)),
            "activity": self.activity_entries(pid, limit=100),
        }
        return snapshot

    def _read_text(self, project_id: str, name: str) -> str:
        path = self._file(project_id, name)
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def _touch(self, project_id: str, summary: str = "") -> None:
        meta = self._read_project_json(project_id, "project.json", {})
        if not isinstance(meta, dict):
            meta = {}
        meta["updated_at"] = self._clock()
        meta["revision"] = int(meta.get("revision", 1)) + 1
        self._write_json(project_id, "project.json", meta)
        # Keep index current lazily; the list endpoint reads directories.

    def update_project(self, project_id: str, *, name: str | None = None, status: str | None = None, brief: str | None = None) -> dict[str, Any]:
        pid = self._validate_id(project_id)
        with self._project_lock(pid):
            meta = self._read_project_json(pid, "project.json", None)
            if not isinstance(meta, dict):
                raise ProjectError("Project was not found.")
            if name is not None:
                meta["name"] = self._normalize_name(name)
            if brief is not None:
                meta["brief"] = str(brief)[:MAX_BRIEF]
            if status is not None:
                if status not in ("active", "archived", "completed"):
                    raise ProjectError("Invalid project status.")
                meta["status"] = status
            meta["updated_at"] = self._clock()
            meta["revision"] = int(meta.get("revision", 1)) + 1
            self._write_json(pid, "project.json", meta)
            self.activity(pid, "updated", "Project details updated")
        return self.get_project(pid)

    def read_file(self, project_id: str, name: str) -> str:
        if name not in ("brief.md", "plan.md"):
            raise ProjectError("Unsupported document.")
        return self._read_text(project_id, name)

    def write_file(self, project_id: str, name: str, content: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        if name not in ("brief.md", "plan.md"):
            raise ProjectError("Unsupported document.")
        pid = self._validate_id(project_id)
        text = str(content or "")
        if len(text) > MAX_TEXT:
            raise ProjectError("Document is too large.")
        with self._project_lock(pid):
            meta = self._read_project_json(pid, "project.json", None)
            if not isinstance(meta, dict):
                raise ProjectError("Project was not found.")
            current_rev = int(meta.get("revision", 1))
            if expected_revision is not None and int(expected_revision) != current_rev:
                raise ProjectError("This document changed since it was read. Reload and try again.")
            # Keep a revision snapshot before replacing the document.
            old = self._read_text(pid, name)
            if old:
                rev_dir = self._project_dir(pid) / "revisions"
                rev_dir.mkdir(exist_ok=True)
                snapshot = rev_dir / f"{name}.{current_rev:04d}.md"
                try:
                    snapshot.write_text(old, encoding="utf-8")
                    snapshots = sorted(rev_dir.glob(f"{name}.*.md"))
                    for extra in snapshots[:-MAX_REVISIONS]:
                        extra.unlink(missing_ok=True)
                except OSError:
                    pass
            meta["updated_at"] = self._clock()
            meta["revision"] = current_rev + 1
            writes = {name: text, "project.json": json.dumps(meta, ensure_ascii=False, indent=2)}
            self.run_transaction(pid, writes)
            self.activity(pid, "document", f"Updated {name}")
        return {"name": name, "content": text, "revision": meta["revision"]}

    # ------------------------------------------------------------------
    # Structured entities
    # ------------------------------------------------------------------

    def get_entities(self, project_id: str, name: str) -> list[dict[str, Any]]:
        if name not in ("parts.json", "tasks.json", "ideas.json", "files.json"):
            raise ProjectError("Unsupported entity file.")
        data = self._read_project_json(project_id, name, {})
        key = name.split(".")[0]
        items = data.get(key) if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    def set_entities(self, project_id: str, name: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if name not in ("parts.json", "tasks.json", "ideas.json", "files.json"):
            raise ProjectError("Unsupported entity file.")
        if not isinstance(items, list):
            raise ProjectError("Entity list must be a list.")
        key = name.split(".")[0]
        limits = {"parts": MAX_PARTS, "tasks": MAX_TASKS, "ideas": MAX_IDEAS, "files": MAX_FILES}
        if len(items) > limits[key]:
            raise ProjectError(f"Too many {key}; the limit is {limits[key]}.")
        pid = self._validate_id(project_id)
        with self._project_lock(pid):
            meta = self._read_project_json(pid, "project.json", None)
            if not isinstance(meta, dict):
                raise ProjectError("Project was not found.")
            meta["updated_at"] = self._clock()
            meta["revision"] = int(meta.get("revision", 1)) + 1
            payload = {"schema_version": SCHEMA_VERSION, key: items}
            self.run_transaction(
                pid,
                {name: json.dumps(payload, ensure_ascii=False, indent=2), "project.json": json.dumps(meta, ensure_ascii=False, indent=2)},
            )
        return items

    def add_entity(self, project_id: str, name: str, item: dict[str, Any]) -> dict[str, Any]:
        with self._project_lock(self._validate_id(project_id)):
            items = self.get_entities(project_id, name)
            entry = dict(item)
            entry.setdefault("id", uuid.uuid4().hex[:12])
            entry["created_at"] = entry.get("created_at") or self._clock()
            entry["updated_at"] = self._clock()
            items.append(entry)
            self.set_entities(project_id, name, items)
            return entry

    def update_entity(self, project_id: str, name: str, entity_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._project_lock(self._validate_id(project_id)):
            items = self.get_entities(project_id, name)
            for index, item in enumerate(items):
                if item.get("id") == entity_id:
                    updated = dict(item)
                    for key, value in (patch or {}).items():
                        if key in ("id", "created_at"):
                            continue
                        updated[key] = value
                    updated["updated_at"] = self._clock()
                    items[index] = updated
                    self.set_entities(project_id, name, items)
                    return updated
            raise ProjectError("Item was not found.")

    def delete_entity(self, project_id: str, name: str, entity_id: str) -> None:
        with self._project_lock(self._validate_id(project_id)):
            items = self.get_entities(project_id, name)
            remaining = [item for item in items if item.get("id") != entity_id]
            if len(remaining) == len(items):
                raise ProjectError("Item was not found.")
            self.set_entities(project_id, name, remaining)

    # ------------------------------------------------------------------
    # Layout / visualizer / workspace
    # ------------------------------------------------------------------

    def get_layout(self, project_id: str) -> dict[str, Any]:
        return self._read_project_json(project_id, "layout.json", dict(DEFAULT_LAYOUT))

    def set_layout(self, project_id: str, layout: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(layout, dict):
            raise ProjectError("Layout must be an object.")
        pid = self._validate_id(project_id)
        data = copy.deepcopy(layout)
        data["schema_version"] = SCHEMA_VERSION
        with self._project_lock(pid):
            self._write_json(pid, "layout.json", data)
        return data

    def get_visualizer(self, project_id: str) -> dict[str, Any]:
        return self._read_project_json(project_id, "visualizer.json", dict(DEFAULT_VISUALIZER))

    def set_visualizer(self, project_id: str, visualizer: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(visualizer, dict):
            raise ProjectError("Visualizer state must be an object.")
        pid = self._validate_id(project_id)
        data = copy.deepcopy(visualizer)
        data["schema_version"] = SCHEMA_VERSION
        with self._project_lock(pid):
            self._write_json(pid, "visualizer.json", data)
        return data

    def get_workspace(self, project_id: str) -> dict[str, Any]:
        data = self._read_project_json(project_id, "workspace.json", dict(DEFAULT_WORKSPACE))
        return data if isinstance(data, dict) else dict(DEFAULT_WORKSPACE)

    def set_workspace(self, project_id: str, workspace: dict[str, Any], *, visualizer: dict[str, Any] | None = None) -> None:
        if not isinstance(workspace, dict):
            raise ProjectError("Workspace state must be an object.")
        pid = self._validate_id(project_id)
        data = copy.deepcopy(workspace)
        data["schema_version"] = SCHEMA_VERSION
        data["format"] = WORKSPACE_FORMAT
        writes: dict[str, Any] = {"workspace.json": json.dumps(data, ensure_ascii=False, indent=2)}
        if visualizer is not None:
            vis = copy.deepcopy(visualizer)
            vis["schema_version"] = SCHEMA_VERSION
            writes["visualizer.json"] = json.dumps(vis, ensure_ascii=False, indent=2)
        with self._project_lock(pid):
            meta = self._read_project_json(pid, "project.json", None)
            if not isinstance(meta, dict):
                raise ProjectError("Project was not found.")
            meta["updated_at"] = self._clock()
            meta["revision"] = int(meta.get("revision", 1)) + 1
            writes["project.json"] = json.dumps(meta, ensure_ascii=False, indent=2)
            self.run_transaction(pid, writes)

    # ------------------------------------------------------------------
    # CAD references
    # ------------------------------------------------------------------

    def get_cad_refs(self, project_id: str) -> list[dict[str, Any]]:
        meta = self._read_project_json(project_id, "project.json", {})
        refs = meta.get("cad_refs") if isinstance(meta, dict) else None
        return refs if isinstance(refs, list) else []

    def update_cad_refs(self, project_id: str, refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pid = self._validate_id(project_id)
        with self._project_lock(pid):
            meta = self._read_project_json(pid, "project.json", None)
            if not isinstance(meta, dict):
                raise ProjectError("Project was not found.")
            meta["cad_refs"] = refs
            meta["updated_at"] = self._clock()
            meta["revision"] = int(meta.get("revision", 1)) + 1
            self._write_json(pid, "project.json", meta)
        return refs

    # ------------------------------------------------------------------
    # Activity
    # ------------------------------------------------------------------

    def activity(self, project_id: str, kind: str, message: str) -> None:
        pid = self._validate_id(project_id)
        try:
            path = self._file(pid, "activity.jsonl")
        except ProjectError:
            return
        entry = {"at": self._clock(), "kind": str(kind)[:40], "message": str(message)[:300]}
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._trim_activity(path)
        except OSError:
            pass

    @staticmethod
    def _trim_activity(path: Path) -> None:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) > MAX_ACTIVITY:
                path.write_text("\n".join(lines[-MAX_ACTIVITY:]) + "\n", encoding="utf-8")
        except OSError:
            pass

    def activity_entries(self, project_id: str, limit: int = 50) -> list[dict[str, Any]]:
        try:
            path = self._file(project_id, "activity.jsonl")
            if not path.is_file():
                return []
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            entries = []
            for line in lines[-limit:]:
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        entries.append(item)
                except json.JSONDecodeError:
                    continue
            return entries
        except (OSError, ProjectError):
            return []

    # ------------------------------------------------------------------
    # Project files (uploaded/referenced)
    # ------------------------------------------------------------------

    def store_project_file(self, project_id: str, filename: str, data: bytes, content_type: str = "") -> dict[str, Any]:
        if len(data) > MAX_UPLOAD:
            raise ProjectError("File is too large (20 MB limit).")
        raw_name = Path(str(filename or "")).name.strip()
        if not raw_name:
            raise ProjectError("Choose a file to upload.")
        suffix = Path(raw_name).suffix.lower()
        if suffix in _BLOCKED_UPLOAD_EXTENSIONS:
            raise ProjectError(f"This file type is not supported for project upload ({suffix}).")
        clean = _slug_safe(raw_name[:120])
        pid = self._validate_id(project_id)
        with self._project_lock(pid):
            directory = self._project_dir(pid) / "files"
            directory.mkdir(exist_ok=True)
            fid = uuid.uuid4().hex[:12]
            target = directory / f"{fid}__{clean}"
            target.write_bytes(data)
            entry = {
                "id": fid,
                "name": clean,
                "path": f"files/{target.name}",
                "size": len(data),
                "sha256": _sha256(data),
                "content_type": content_type or "application/octet-stream",
                "created_at": self._clock(),
            }
            items = self.get_entities(pid, "files.json")
            items.append(entry)
            self.set_entities(pid, "files.json", items)
            self.activity(pid, "file", f"Added file {clean}")
        return entry

    def get_project_file(self, project_id: str, file_id: str) -> tuple[Path, dict[str, Any]]:
        items = self.get_entities(project_id, "files.json")
        entry = next((item for item in items if item.get("id") == file_id), None)
        if not entry:
            raise ProjectError("File was not found.")
        base = (self._project_dir(project_id) / "files").resolve()
        path = (self._project_dir(project_id) / str(entry.get("path", ""))).resolve()
        try:
            path.relative_to(base)
        except ValueError as error:
            raise ProjectError("File path is outside the project.") from error
        if not path.is_file():
            raise ProjectError("File is missing from disk.")
        return path, entry

    # ------------------------------------------------------------------
    # Trash and deletion
    # ------------------------------------------------------------------

    def delete_project(self, project_id: str) -> dict[str, Any]:
        pid = self._validate_id(project_id)
        with self._project_lock(pid):
            directory = self._project_dir(pid)
            if not directory.is_dir():
                raise ProjectError("Project was not found.")
            self.trash_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d%H%M%S")
            target = self.trash_dir / f"{pid}__{stamp}"
            counter = 1
            while target.exists():
                target = self.trash_dir / f"{pid}__{stamp}_{counter}"
                counter += 1
            os.rename(directory, target)
            session = self.read_session()
            if session.get("active_project_id") == pid:
                self.write_session("standalone", None, None)
            self._rebuild_index()
            return {"trash_name": target.name, "project_id": pid}

    def list_trash(self) -> list[dict[str, Any]]:
        if not self.trash_dir.is_dir():
            return []
        entries = []
        for directory in sorted(self.trash_dir.iterdir()):
            if not directory.is_dir():
                continue
            meta = _read_json(directory / "project.json")
            if not isinstance(meta, dict):
                continue
            entries.append(
                {
                    "trash_name": directory.name,
                    "project_id": str(meta.get("id", "")),
                    "name": str(meta.get("name", "Untitled Project")),
                    "deleted_at": directory.name.split("__")[-1],
                }
            )
        return entries

    def restore_project(self, trash_name: str) -> dict[str, Any]:
        if not trash_name or "/" in trash_name or "\\" in trash_name or ".." in trash_name:
            raise ProjectError("Invalid trash entry.")
        source = (self.trash_dir / trash_name).resolve()
        try:
            source.relative_to(self.trash_dir.resolve())
        except ValueError as error:
            raise ProjectError("Invalid trash entry.") from error
        if not source.is_dir():
            raise ProjectError("Trash entry was not found.")
        meta = _read_json(source / "project.json")
        if not isinstance(meta, dict) or not meta.get("id"):
            raise ProjectError("Trash entry is incomplete.")
        pid = self._validate_id(meta["id"])
        target = self._project_dir(pid)
        if target.exists():
            raise ProjectError("A project with that id already exists.")
        os.rename(source, target)
        self._rebuild_index()
        self.activity(pid, "restored", "Project restored from trash")
        return self.get_project(pid)

    def purge_project(self, project_id: str) -> list[str]:
        """Permanently remove a project and return removed CAD ids.

        Only CAD models owned by this project and not referenced by another
        project are removed.
        """
        pid = self._validate_id(project_id)
        with self._project_lock(pid):
            directory = self._project_dir(pid)
            if not directory.is_dir():
                raise ProjectError("Project was not found.")
            meta = _read_json(directory / "project.json") or {}
            refs = meta.get("cad_refs") if isinstance(meta.get("cad_refs"), list) else []
            removed: list[str] = []
            for ref in refs:
                cad_id = str((ref or {}).get("cad_id") or "")
                if not cad_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cad_id):
                    continue
                model_path = self.cad_root / "models" / f"{cad_id}.json"
                model = _read_json(model_path)
                if not isinstance(model, dict):
                    continue
                if model.get("project_id") != pid:
                    continue
                if self._cad_id_referenced_elsewhere(cad_id, pid):
                    continue
                try:
                    model_path.unlink(missing_ok=True)
                except OSError:
                    continue
                rev_dir = self.cad_root / "revisions" / cad_id
                if rev_dir.is_dir():
                    shutil.rmtree(rev_dir, ignore_errors=True)
                removed.append(cad_id)
            shutil.rmtree(directory, ignore_errors=True)
            self._rebuild_index()
            return removed

    def _cad_id_referenced_elsewhere(self, cad_id: str, exclude_project_id: str) -> bool:
        if not self.root.is_dir():
            return False
        for directory in self.root.iterdir():
            if not directory.is_dir() or directory.name.startswith(".") or directory.name == exclude_project_id:
                continue
            meta = _read_json(directory / "project.json")
            if not isinstance(meta, dict):
                continue
            for ref in meta.get("cad_refs") or []:
                if isinstance(ref, dict) and ref.get("cad_id") == cad_id:
                    return True
            workspace = _read_json(directory / "workspace.json")
            if isinstance(workspace, dict):
                for obj in workspace.get("objects") or []:
                    if isinstance(obj, dict) and obj.get("cad_id") == cad_id:
                        return True
        standalone = self.read_standalone()
        if isinstance(standalone, dict):
            for obj in (standalone.get("scene") or {}).get("objects") or []:
                if isinstance(obj, dict) and obj.get("cad_id") == cad_id:
                    return True
        return False

    def purge_trash_entry(self, trash_name: str) -> list[str]:
        if not trash_name or "/" in trash_name or "\\" in trash_name or ".." in trash_name:
            raise ProjectError("Invalid trash entry.")
        source = (self.trash_dir / trash_name).resolve()
        try:
            source.relative_to(self.trash_dir.resolve())
        except ValueError as error:
            raise ProjectError("Invalid trash entry.") from error
        if not source.is_dir():
            raise ProjectError("Trash entry was not found.")
        meta = _read_json(source / "project.json") or {}
        pid = str(meta.get("id") or "")
        # Temporarily move into projects/ so purge_project can verify refs.
        target = self._project_dir(pid) if pid else None
        if target and not target.exists():
            os.rename(source, target)
            return self.purge_project(pid)
        # Fallback for entries whose project id is already present.
        refs = meta.get("cad_refs") if isinstance(meta.get("cad_refs"), list) else []
        removed = []
        for ref in refs:
            cad_id = str((ref or {}).get("cad_id") or "")
            model_path = self.cad_root / "models" / f"{cad_id}.json"
            model = _read_json(model_path)
            if isinstance(model, dict) and model.get("project_id") == pid and not self._cad_id_referenced_elsewhere(cad_id, pid):
                model_path.unlink(missing_ok=True)
                shutil.rmtree(self.cad_root / "revisions" / cad_id, ignore_errors=True)
                removed.append(cad_id)
        shutil.rmtree(source, ignore_errors=True)
        return removed

    # ------------------------------------------------------------------
    # Confirmation records
    # ------------------------------------------------------------------

    def prepare_confirmation(self, action: str, target_id: str, target_name: str, fingerprint: str) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            # Drop expired records opportunistically.
            for key in [k for k, v in self._pending.items() if v["expires_at"] < now or v["used"]]:
                self._pending.pop(key, None)
            confirmation_id = secrets.token_urlsafe(32)
            record = {
                "confirmation_id": confirmation_id,
                "action": action,
                "target_id": target_id,
                "target_name": target_name,
                "fingerprint": fingerprint,
                "created_at": now,
                "expires_at": now + CONFIRM_TTL_SECONDS,
                "used": False,
            }
            self._pending[confirmation_id] = record
            return {
                "confirmation_id": confirmation_id,
                "action": action,
                "target_id": target_id,
                "target_name": target_name,
                "expires_at": record["expires_at"],
            }

    def peek_confirmation(self, confirmation_id: str, action: str) -> dict[str, Any]:
        with self._lock:
            record = self._pending.get(str(confirmation_id or ""))
            if not record:
                raise ProjectError("This confirmation is no longer valid.")
            if record["used"]:
                raise ProjectError("This confirmation was already used.")
            if record["expires_at"] < time.time():
                self._pending.pop(confirmation_id, None)
                raise ProjectError("This confirmation has expired. Ask again.")
            if record["action"] != action:
                raise ProjectError("This confirmation does not match the requested action.")
            return dict(record)

    def consume_confirmation(
        self,
        confirmation_id: str,
        *,
        action: str,
        target_id: str,
        fingerprint: str,
    ) -> dict[str, Any]:
        with self._lock:
            record = self._pending.get(str(confirmation_id or ""))
            if not record:
                raise ProjectError("This confirmation is no longer valid.")
            if record["used"]:
                raise ProjectError("This confirmation was already used.")
            if record["expires_at"] < time.time():
                self._pending.pop(confirmation_id, None)
                raise ProjectError("This confirmation has expired. Ask again.")
            if record["action"] != action or record["target_id"] != target_id:
                raise ProjectError("This confirmation does not match the requested action.")
            if record["fingerprint"] != fingerprint:
                raise ProjectError("The project changed after confirmation was requested. Ask again.")
            record["used"] = True
            return record

    def invalidate_confirmations(self, target_id: str) -> None:
        with self._lock:
            for key in [k for k, v in self._pending.items() if v["target_id"] == target_id]:
                self._pending.pop(key, None)

    @staticmethod
    def fingerprint(payload: Any) -> str:
        return _sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8"))

    def project_fingerprint(self, project_id: str) -> str:
        meta = self._read_project_json(project_id, "project.json", {})
        return self.fingerprint(
            {
                "id": project_id,
                "revision": meta.get("revision", 1),
                "updated_at": meta.get("updated_at", ""),
                "name": meta.get("name", ""),
            }
        )


def _quarantine(entry: Path) -> None:
    txn_root = entry.parent
    failed = txn_root / f"failed-{entry.name}"
    if failed.exists():
        shutil.rmtree(failed, ignore_errors=True)
    try:
        entry.rename(failed)
    except OSError:
        pass
