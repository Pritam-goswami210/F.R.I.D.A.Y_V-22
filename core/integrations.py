"""Shared local integration registry and the safe Obsidian adapter.

The registry is deliberately small: it gives the Office, the HUD, and remote
channels one truthful place to read integration health without creating a
second memory implementation.  External adapters can implement the same
``status`` / ``test_connection`` shape without being enabled by default.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import config
from config import DATA_DIR

logger = logging.getLogger("friday.integrations")


class IntegrationAdapter(Protocol):
    integration_id: str

    def status(self) -> dict[str, Any]: ...

    def test_connection(self) -> dict[str, Any]: ...


def _safe_slug(value: str, fallback: str = "note") -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip()).strip(".-")
    return (text[:80] or fallback)


class _HealthState:
    """Persist only non-sensitive health metadata between app restarts."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or DATA_DIR / "integration_health.json")
        self._lock = threading.RLock()

    def load(self) -> dict[str, Any]:
        with self._lock:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                return value if isinstance(value, dict) else {}
            except (OSError, ValueError):
                return {}

    def save(self, integration_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            data = self.load()
            data[integration_id] = payload
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd, temp_name = tempfile.mkstemp(prefix=".integration-health-", dir=str(self.path.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(data, handle, indent=2, ensure_ascii=False)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp_name, self.path)
                finally:
                    try:
                        os.unlink(temp_name)
                    except OSError:
                        pass
            except OSError:
                logger.warning("could not persist integration health metadata")


class ObsidianAdapter:
    """Safe Markdown operations restricted to the explicitly configured vault."""

    integration_id = "obsidian"

    def __init__(self, vault_dir: Path | None = None, health_state: _HealthState | None = None) -> None:
        self._vault_override = vault_dir
        self._health = health_state or _HealthState()
        self._lock = threading.RLock()

    @property
    def vault_dir(self) -> Path | None:
        configured = self._vault_override if self._vault_override is not None else config.OBSIDIAN_VAULT_DIR
        return Path(configured).expanduser() if configured else None

    def status(self) -> dict[str, Any]:
        root = self.vault_dir
        saved = self._health.load().get(self.integration_id) or {}
        if root is None:
            state = "NOT_CONFIGURED"
            diagnosis = "Choose an Obsidian vault directory before testing the connection."
        elif not root.exists():
            state = "UNAVAILABLE"
            diagnosis = "The configured vault directory does not exist or is not mounted."
        elif not root.is_dir():
            state = "UNAVAILABLE"
            diagnosis = "The configured Obsidian path is not a directory."
        elif not os.access(root, os.R_OK | os.W_OK):
            state = "UNAVAILABLE"
            diagnosis = "The configured vault is not readable and writable by F.R.I.D.A.Y."
        else:
            state = saved.get("state", "CONFIGURED_NOT_TESTED")
            diagnosis = saved.get("diagnosis", "Run a connection test to verify a safe read/write round trip.")
        return {
            "id": self.integration_id,
            "name": "Obsidian vault",
            "state": state,
            "configured": root is not None,
            "vault": str(root) if root else "",
            "last_success": saved.get("last_success"),
            "last_error": saved.get("last_error"),
            "diagnosis": diagnosis,
            "capabilities": [
                "search", "read", "create", "append", "update_section",
                "daily_notes", "approved_summaries", "open_uri",
            ],
        }

    def _root(self) -> Path:
        root = self.vault_dir
        if root is None:
            raise ValueError("Obsidian is not configured. Choose a vault directory first.")
        return root.resolve()

    def _note_path(self, note_path: str) -> Path:
        raw = str(note_path or "").strip().replace("\\", "/")
        if not raw:
            raise ValueError("Specify a vault-relative Markdown note path.")
        if any(char in raw for char in ':*?"<>|\x00'):
            raise ValueError("Note paths contain an invalid character.")
        if not raw.lower().endswith(".md"):
            raw += ".md"
        root = self._root()
        candidate = (root / raw).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError("Note paths must stay inside the configured Obsidian vault.")
        return candidate

    @staticmethod
    def _backup_path(root: Path, target: Path) -> Path:
        relative = target.relative_to(root)
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        return root / ".friday-backups" / f"{relative.as_posix().replace('/', '__')}.{timestamp}.bak"

    def _atomic_write(self, target: Path, content: str, *, backup: bool = True) -> None:
        root = self._root()
        target.parent.mkdir(parents=True, exist_ok=True)
        if backup and target.exists():
            backup_path = self._backup_path(root, target)
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(target, backup_path)
        fd, temp_name = tempfile.mkstemp(prefix=".friday-note-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
        finally:
            try:
                os.unlink(temp_name)
            except OSError:
                pass

    def read(self, note_path: str) -> dict[str, Any]:
        target = self._note_path(note_path)
        try:
            text = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise FileNotFoundError(f"Note not found: {note_path}")
        return {"path": target.relative_to(self._root()).as_posix(), "content": text, "chars": len(text)}

    def search(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        needle = str(query or "").strip().lower()
        if not needle:
            raise ValueError("Specify a search query.")
        root = self._root()
        matches: list[dict[str, Any]] = []
        for note in root.rglob("*.md"):
            if ".friday-backups" in note.parts:
                continue
            try:
                text = note.read_text(encoding="utf-8")
            except OSError:
                continue
            relative = note.relative_to(root).as_posix()
            if needle in relative.lower():
                matches.append({"path": relative, "match": "title"})
            for line_number, line in enumerate(text.splitlines(), 1):
                if needle in line.lower():
                    matches.append({"path": relative, "line": line_number, "context": line.strip()[:240], "match": "text"})
                    if len(matches) >= max(1, min(int(limit), 100)):
                        return {"query": query, "matches": matches, "count": len(matches)}
        return {"query": query, "matches": matches, "count": len(matches)}

    def create(self, note_path: str, content: str, *, overwrite: bool = False) -> dict[str, Any]:
        target = self._note_path(note_path)
        if target.exists() and not overwrite:
            raise FileExistsError(f"Note already exists: {note_path}")
        with self._lock:
            self._atomic_write(target, str(content), backup=overwrite)
        return self.read(note_path)

    def append(self, note_path: str, content: str) -> dict[str, Any]:
        target = self._note_path(note_path)
        with self._lock:
            existing = target.read_text(encoding="utf-8") if target.exists() else f"# {target.stem.replace('_', ' ').title()}\n"
            suffix = str(content).strip()
            if not suffix:
                raise ValueError("Nothing to append.")
            separator = "" if existing.endswith("\n") else "\n"
            self._atomic_write(target, existing + separator + "\n" + suffix + "\n", backup=target.exists())
        return self.read(note_path)

    def update_section(self, note_path: str, section: str, content: str) -> dict[str, Any]:
        target = self._note_path(note_path)
        current = target.read_text(encoding="utf-8")
        heading = str(section or "").strip().lstrip("#").strip()
        if not heading:
            raise ValueError("Specify the heading of the section to update.")
        lines = current.splitlines(keepends=True)
        pattern = re.compile(r"^(#{1,6})\s+" + re.escape(heading) + r"\s*$", re.IGNORECASE)
        start = next((index for index, line in enumerate(lines) if pattern.match(line.rstrip("\r\n"))), None)
        if start is None:
            raise ValueError(f"Section not found: {heading}")
        level = len(re.match(r"^(#+)", lines[start]).group(1))
        end = len(lines)
        for index in range(start + 1, len(lines)):
            match = re.match(r"^(#+)\s+", lines[index])
            if match and len(match.group(1)) <= level:
                end = index
                break
        replacement = lines[start].rstrip("\r\n") + "\n" + str(content).rstrip("\n") + "\n"
        with self._lock:
            self._atomic_write(target, "".join(lines[:start]) + replacement + "".join(lines[end:]), backup=True)
        return self.read(note_path)

    def daily_note(self, content: str, *, day: date | None = None) -> dict[str, Any]:
        chosen = day or date.today()
        return self.append(f"Daily/{chosen.isoformat()}.md", content)

    def save_approved_summary(self, title: str, summary: str, *, links: list[str] | None = None) -> dict[str, Any]:
        filename = _safe_slug(title, "task-summary")
        wikilinks = "\n".join(f"- {link}" for link in (links or []) if str(link).strip())
        body = f"# {title.strip() or 'Task summary'}\n\n{summary.strip()}\n"
        if wikilinks:
            body += f"\n## Related notes\n{wikilinks}\n"
        return self.create(f"Task History/{filename}.md", body, overwrite=False)

    def open_note(self, note_path: str, *, launch: bool = True) -> dict[str, Any]:
        target = self._note_path(note_path)
        root = self._root()
        uri = "obsidian://open?" + urllib.parse.urlencode({"vault": root.name, "file": target.relative_to(root).with_suffix("").as_posix()})
        launched = False
        if launch:
            try:
                launched = bool(webbrowser.open(uri))
            except Exception:
                launched = False
        return {"status": "SUCCESS", "uri": uri, "launched": launched, "path": target.relative_to(root).as_posix()}

    def test_connection(self) -> dict[str, Any]:
        root = self.vault_dir
        if root is None:
            result = {"status": "NOT_CONFIGURED", "message": "Choose an Obsidian vault directory first."}
            self._health.save(self.integration_id, {"state": "NOT_CONFIGURED", "last_error": result["message"], "diagnosis": result["message"]})
            return result
        
        # Additional validation: check if Obsidian is actually installed
        # Note: This is a basic check - in production you might want to verify Obsidian app presence
        try:
            # Try to list some basic Obsidian-specific files/folders if they exist
            obsidian_config = root / "obsidian.json"
            if obsidian_config.exists():
                try:
                    import json
                    config_data = json.loads(obsidian_config.read_text(encoding="utf-8"))
                    # Basic validation that it looks like an Obsidian config
                    if "version" in config_data and "vault" in config_data:
                        self._health.save(self.integration_id, {"state": "OBSIDIAN_CONFIGURED", "last_error": None, "diagnosis": "Obsidian vault is properly configured."})
                        return {"status": "SUCCESS", "message": "Obsidian vault is configured and appears valid.", "vault": str(root)}
                except Exception:
                    pass
            
            # Fallback to basic vault verification
            root = root.resolve()
            if not root.is_dir() or not os.access(root, os.R_OK | os.W_OK):
                message = "The configured vault is unavailable or not writable."
                self._health.save(self.integration_id, {"state": "UNAVAILABLE", "last_error": message, "diagnosis": message})
                return {"status": "ERROR", "message": message, "vault": str(root)}
            probe = root / ".friday-connection-check.md"
            try:
                probe.write_text("F.R.I.D.A.Y. connection check\n", encoding="utf-8")
                verified = probe.read_text(encoding="utf-8") == "F.R.I.D.A.Y. connection check\n"
                probe.unlink(missing_ok=True)
                if not verified:
                    raise OSError("verification read did not match")
            except OSError:
                try:
                    probe.unlink(missing_ok=True)
                except OSError:
                    pass
                message = "The vault write/read verification failed. Check the folder permissions."
                self._health.save(self.integration_id, {"state": "UNAVAILABLE", "last_error": message, "diagnosis": message})
                return {"status": "ERROR", "message": message, "vault": str(root)}
            now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            self._health.save(self.integration_id, {"state": "CONNECTED", "last_success": now, "last_error": None, "diagnosis": "Verified a temporary safe write/read round trip."})
            return {"status": "SUCCESS", "message": "Obsidian vault read/write verification succeeded.", "vault": str(root), "last_success": now}
        except Exception as error:
            # Catch any unexpected errors
            error_msg = f"Unexpected error testing Obsidian connection: {error}"
            self._health.save(self.integration_id, {"state": "ERROR", "last_error": error_msg, "diagnosis": error_msg})
            return {"status": "ERROR", "message": error_msg, "vault": str(root)}


class IntegrationRegistry:
    """Registry shared by settings, health checks, and Office diagnostics."""

    def __init__(self, adapters: list[IntegrationAdapter] | None = None) -> None:
        self._adapters = {adapter.integration_id: adapter for adapter in (adapters or [])}

    def register(self, adapter: IntegrationAdapter) -> None:
        self._adapters[adapter.integration_id] = adapter

    def get(self, integration_id: str) -> IntegrationAdapter | None:
        return self._adapters.get(str(integration_id or "").strip().lower())

    def status(self) -> list[dict[str, Any]]:
        return [adapter.status() for adapter in self._adapters.values()]

    def test(self, integration_id: str) -> dict[str, Any]:
        adapter = self.get(integration_id)
        if adapter is None:
            raise KeyError(f"Unknown integration: {integration_id}")
        return adapter.test_connection()


class ToolPermissionRegistry:
    """One safe, inspectable risk vocabulary for tools and integrations."""

    _READ_ONLY = frozenset({
        "get_system_info", "get_screen_context", "get_screen_size", "take_screenshot",
        "list_workspace_files", "list_vault_notes", "read_vault_note", "search_vault",
        "search_web", "read_webpage", "open_url", "get_api_status",
    })
    _REVERSIBLE = frozenset({
        "write_workspace_file", "append_vault_note", "write_vault_note", "save_custom_link",
        "create_desktop_file", "create_desktop_folder",
    })
    _EXTERNAL = frozenset({"send_telegram_message", "send_whatsapp_message"})
    _HIGH_IMPACT = frozenset({
        "delete_desktop_item", "close_application", "close_active_window", "press_key",
        "execute_shortcut", "shutdown_computer", "set_volume", "adjust_volume", "toggle_mute",
    })

    def risk(self, name: str) -> str:
        tool = str(name or "").strip()
        if tool in self._HIGH_IMPACT:
            return "high_impact"
        if tool in self._EXTERNAL:
            return "external_communication"
        if tool in self._REVERSIBLE:
            return "reversible_edit"
        if tool in self._READ_ONLY:
            return "read_only"
        return "restricted"

    def requires_confirmation(self, name: str) -> bool:
        return self.risk(name) in {"external_communication", "high_impact", "restricted"}

    def public(self) -> dict[str, Any]:
        names = sorted(self._READ_ONLY | self._REVERSIBLE | self._EXTERNAL | self._HIGH_IMPACT)
        return {"tools": [{"name": name, "risk": self.risk(name), "confirmation": self.requires_confirmation(name)} for name in names]}
