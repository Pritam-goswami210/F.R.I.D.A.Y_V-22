"""Central, local API registry and health manager for F.R.I.D.A.Y.

Only non-secret operational metadata is stored in SQLite.  Credentials remain
in the existing git-ignored .env store and are read only at the moment an
adapter needs them.  This module deliberately has no provider-wide fan-out:
callers ask for one capability and receive an ordered, eligible shortlist.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

import requests

import config


HEALTH_STATES = frozenset({
    "UNCONFIGURED", "HEALTHY", "DEGRADED", "RATE_LIMITED",
    "QUOTA_EXHAUSTED", "INVALID", "EXPIRED", "COOLDOWN",
    "REAUTHENTICATION_REQUIRED", "UNKNOWN_ERROR", "UNKNOWN",
})
AUTH_TYPES = frozenset({"NONE", "API_KEY", "OAUTH"})
BAD_STATES = frozenset({
    "DEGRADED", "RATE_LIMITED", "QUOTA_EXHAUSTED", "INVALID", "EXPIRED",
    "COOLDOWN", "REAUTHENTICATION_REQUIRED", "UNKNOWN_ERROR",
})
_CATALOG_PATH = Path(__file__).with_name("api_catalog.json")
_SECRET_PATTERN = re.compile(
    r"(?i)\b(api[_ -]?key|token|authorization|bearer|password|secret)\b\s*[:=]\s*(?:bearer\s+)?([^\s,;]+)"
)


@dataclass(frozen=True)
class ProviderDefinition:
    id: str
    name: str
    category: str
    capabilities: tuple[str, ...]
    docs_url: str
    auth: str
    env_key: str | None = None
    implemented: bool = False
    priority: int = 100
    free_tier: str = ""
    rate_limit_note: str = ""
    renewal_note: str = ""


@dataclass(frozen=True)
class FailureInfo:
    state: str
    detail: str
    retry_after_seconds: float | None = None


class ApiHubError(ValueError):
    """A safe, user-facing registry error."""


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_catalog(path: Path = _CATALOG_PATH) -> tuple[ProviderDefinition, ...]:
    """Read and validate the non-secret provider catalog bundled with the app."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw["entries"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise RuntimeError("API Hub catalog could not be loaded.") from error
    providers: list[ProviderDefinition] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise RuntimeError("API Hub catalog contains an invalid entry.")
        provider_id = str(entry.get("id") or "").strip().lower()
        auth = str(entry.get("auth") or "").strip().upper()
        docs_url = str(entry.get("docs_url") or "").strip()
        capabilities = tuple(str(item).strip() for item in entry.get("capabilities", []) if str(item).strip())
        if (not re.fullmatch(r"[a-z0-9_]+", provider_id) or provider_id in seen or
                auth not in AUTH_TYPES or not docs_url.startswith("https://") or not capabilities):
            raise RuntimeError("API Hub catalog failed validation.")
        seen.add(provider_id)
        providers.append(ProviderDefinition(
            id=provider_id,
            name=str(entry.get("name") or provider_id),
            category=str(entry.get("category") or "Other"),
            capabilities=capabilities,
            docs_url=docs_url,
            auth=auth,
            env_key=(str(entry.get("env_key") or "").strip() or None),
            implemented=bool(entry.get("implemented", False)),
            priority=max(1, min(1000, int(entry.get("priority", 100)))),
            free_tier=str(entry.get("free_tier") or ""),
            rate_limit_note=str(entry.get("rate_limit_note") or ""),
            renewal_note=str(entry.get("renewal_note") or ""),
        ))
    return tuple(providers)


def redact_sensitive_text(value: Any) -> str:
    """Return safe diagnostics without credentials, bearer headers, or tokens."""
    text = str(value or "")
    text = _SECRET_PATTERN.sub(lambda match: f"{match.group(1)}=[redacted]", text)
    # A configured secret can appear in a low-level provider exception.  Never
    # emit it even when it lacks an obvious `key=` label.
    for env_name in ("GEMINI_API_KEY", "BRAVE_SEARCH_API_KEY", "TAVILY_API_KEY", "DEEPGRAM_API_KEY", "TELEGRAM_BOT_TOKEN"):
        secret = os.getenv(env_name, "").strip()
        if secret:
            text = text.replace(secret, "[redacted]")
    return " ".join(text.split())[:360]


class ApiHub:
    """Persistent health state and safe provider selection for one app install."""

    def __init__(self, db_path: Path | str | None = None, catalog: Iterable[ProviderDefinition] | None = None) -> None:
        self.catalog = tuple(catalog) if catalog is not None else _load_catalog()
        self.by_id = {provider.id: provider for provider in self.catalog}
        if len(self.by_id) != len(self.catalog):
            raise RuntimeError("API Hub catalog contains duplicate provider IDs.")
        self.db_path = Path(db_path or (config.DATA_DIR / "api_hub.sqlite3"))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._session_lock = threading.Lock()
        self._open_sessions = 0
        self._init_database()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=4)
        connection.row_factory = sqlite3.Row
        return connection

    class _DbSession:
        """Context manager that commits on the happy path and always closes.

        sqlite3.Connection's own __exit__ commits or rolls back but never
        closes, so per-call handles leaked until GC. On Windows an unclosed
        handle keeps the database file locked, which broke TemporaryDirectory
        cleanup in tests and can wedge config reloads. Every ApiHub DB access
        now goes through this session instead of the raw connection.
        """

        def __init__(self, hub: "ApiHub") -> None:
            self._hub = hub
            self._connection: sqlite3.Connection | None = None

        def __enter__(self) -> sqlite3.Connection:
            self._connection = self._hub._connect()
            with self._hub._session_lock:
                self._hub._open_sessions += 1
            return self._connection

        def __exit__(self, exc_type, exc_value, traceback) -> None:
            if self._connection is None:
                return
            try:
                if exc_type is None:
                    self._connection.commit()
                else:
                    self._connection.rollback()
            finally:
                self._connection.close()
                self._connection = None
                with self._hub._session_lock:
                    self._hub._open_sessions -= 1

    def _session(self) -> "ApiHub._DbSession":
        return ApiHub._DbSession(self)

    def _open_session_count(self) -> int:
        """Test hook: how many DB sessions are currently open (must be 0)."""
        with self._session_lock:
            return self._open_sessions

    def _init_database(self) -> None:
        with self._write_lock, self._session() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS provider_state (
                    provider_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL,
                    health_state TEXT NOT NULL DEFAULT 'UNKNOWN',
                    detail TEXT NOT NULL DEFAULT '',
                    last_success TEXT,
                    last_failure TEXT,
                    last_checked TEXT,
                    last_used TEXT,
                    cooldown_until REAL,
                    failure_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS credential_metadata (
                    credential_id TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL,
                    env_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_success TEXT,
                    last_failure TEXT,
                    failure_state TEXT,
                    cooldown_until REAL,
                    UNIQUE(provider_id, env_key)
                );
                CREATE TABLE IF NOT EXISTS api_notifications (
                    issue_key TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL,
                    health_state TEXT NOT NULL,
                    message TEXT NOT NULL,
                    docs_url TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_notified_at TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0
                );
            """)
            for provider in self.catalog:
                initial = "UNCONFIGURED" if provider.auth != "NONE" and not self.is_configured(provider) else "UNKNOWN"
                connection.execute(
                    "INSERT OR IGNORE INTO provider_state (provider_id, priority, health_state) VALUES (?, ?, ?)",
                    (provider.id, provider.priority, initial),
                )

    def provider(self, provider_id: str) -> ProviderDefinition:
        try:
            return self.by_id[str(provider_id).strip().lower()]
        except KeyError as error:
            raise ApiHubError("Unknown API provider.") from error

    @staticmethod
    def _credential_owner(provider: ProviderDefinition) -> bool:
        # Vertex is an alternate surface for Gemini's same key; presenting a
        # second destructive "remove credential" control would be misleading.
        return provider.id != "vertex_ai" and bool(provider.env_key)

    def is_configured(self, provider: ProviderDefinition | str) -> bool:
        item = self.provider(provider) if isinstance(provider, str) else provider
        if item.auth == "NONE":
            return True
        if item.id == "gemini" or item.id == "vertex_ai":
            return config.has_api_key()
        return bool(item.env_key and os.getenv(item.env_key, "").strip())

    def _masked_credential(self, provider: ProviderDefinition) -> str | None:
        if not self.is_configured(provider) or not provider.env_key:
            return None
        secret = os.getenv(provider.env_key, "").strip()
        if not secret and provider.id in {"gemini", "vertex_ai"}:
            return "embedded credential"
        if not secret:
            return None
        return "••••" + secret[-4:]

    def _state_row(self, provider_id: str) -> sqlite3.Row:
        with self._session() as connection:
            row = connection.execute("SELECT * FROM provider_state WHERE provider_id = ?", (provider_id,)).fetchone()
        if row is None:
            raise ApiHubError("Provider state is unavailable.")
        return row

    def provider_status(self, provider_id: str) -> dict[str, Any]:
        provider = self.provider(provider_id)
        row = self._state_row(provider.id)
        configured = self.is_configured(provider)
        state = row["health_state"]
        if provider.auth != "NONE" and not configured:
            state = "UNCONFIGURED"
        cooldown = row["cooldown_until"]
        now = time.time()
        if configured and cooldown and float(cooldown) > now and state not in {"INVALID", "QUOTA_EXHAUSTED"}:
            state = "COOLDOWN"
        return {
            "id": provider.id,
            "name": provider.name,
            "category": provider.category,
            "capabilities": list(provider.capabilities),
            "docs_url": provider.docs_url,
            "auth": provider.auth,
            "implemented": provider.implemented,
            "enabled": bool(row["enabled"]),
            "priority": int(row["priority"]),
            "configured": configured,
            "credential": self._masked_credential(provider),
            "credential_managed_here": self._credential_owner(provider),
            "health_state": state,
            "detail": redact_sensitive_text(row["detail"]),
            "last_success": row["last_success"],
            "last_failure": row["last_failure"],
            "last_checked": row["last_checked"],
            "last_used": row["last_used"],
            "cooldown_until": self._cooldown_iso(cooldown),
            "free_tier": provider.free_tier,
            "rate_limit_note": provider.rate_limit_note,
            "renewal_note": provider.renewal_note,
        }

    @staticmethod
    def _cooldown_iso(value: Any) -> str | None:
        try:
            if value is None or float(value) <= time.time():
                return None
            return datetime.fromtimestamp(float(value), UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError, OSError):
            return None

    def list_providers(self) -> list[dict[str, Any]]:
        return [self.provider_status(provider.id) for provider in sorted(self.catalog, key=lambda item: (item.category, item.name))]

    def dashboard(self) -> dict[str, Any]:
        providers = self.list_providers()
        return {
            "catalog_source": "public-apis discovery plus official provider documentation",
            "summary": {
                "cataloged": len(providers),
                "implemented": sum(1 for item in providers if item["implemented"]),
                "configured": sum(1 for item in providers if item["implemented"] and item["auth"] != "NONE" and item["configured"]),
                "healthy": sum(1 for item in providers if item["health_state"] == "HEALTHY"),
                "needs_setup": sum(1 for item in providers if item["implemented"] and item["auth"] != "NONE" and not item["configured"]),
                "degraded": sum(1 for item in providers if item["health_state"] in BAD_STATES),
            },
            "providers": providers,
            "notifications": self.notifications(),
        }

    def candidate_providers(self, capability: str, *, attempted: Iterable[str] = (), require_implemented: bool = True) -> list[ProviderDefinition]:
        attempted_ids = {str(item) for item in attempted}
        now = time.time()
        candidates: list[tuple[int, ProviderDefinition]] = []
        for provider in self.catalog:
            if capability not in provider.capabilities or provider.id in attempted_ids:
                continue
            if require_implemented and not provider.implemented:
                continue
            status = self.provider_status(provider.id)
            if not status["enabled"] or not status["configured"]:
                continue
            if status["health_state"] in {"INVALID", "EXPIRED", "QUOTA_EXHAUSTED", "REAUTHENTICATION_REQUIRED"}:
                continue
            row = self._state_row(provider.id)
            if row["cooldown_until"] and float(row["cooldown_until"]) > now:
                continue
            candidates.append((status["priority"], provider))
        return [item for _, item in sorted(candidates, key=lambda pair: (pair[0], pair[1].name))]

    def record_success(self, provider_id: str, detail: str = "Request succeeded.") -> None:
        provider = self.provider(provider_id)
        timestamp = _now_iso()
        with self._write_lock, self._session() as connection:
            connection.execute(
                """UPDATE provider_state SET health_state = 'HEALTHY', detail = ?, last_success = ?,
                   last_used = ?, failure_count = 0, cooldown_until = NULL WHERE provider_id = ?""",
                (redact_sensitive_text(detail), timestamp, timestamp, provider.id),
            )
            if provider.env_key:
                connection.execute(
                    """INSERT INTO credential_metadata (credential_id, provider_id, env_key, status, created_at, last_success)
                       VALUES (?, ?, ?, 'HEALTHY', ?, ?)
                       ON CONFLICT(provider_id, env_key) DO UPDATE SET status = 'HEALTHY', last_success = excluded.last_success,
                       last_failure = NULL, failure_state = NULL, cooldown_until = NULL""",
                    (self._credential_id(provider), provider.id, provider.env_key, timestamp, timestamp),
                )

    def record_failure(self, provider_id: str, error: Any, response: Any | None = None) -> FailureInfo:
        provider = self.provider(provider_id)
        failure = self.classify_failure(error, response)
        timestamp = _now_iso()
        old = self._state_row(provider.id)
        failures = int(old["failure_count"] or 0) + 1
        state = failure.state
        cooldown: float | None = None
        if state == "RATE_LIMITED":
            cooldown = time.time() + (failure.retry_after_seconds or min(900, 30 * (2 ** min(failures, 4))))
        elif state == "QUOTA_EXHAUSTED":
            # The reset moment is unknown unless the provider supplied one;
            # pause for an hour instead of hammering the exhausted credential.
            cooldown = time.time() + (failure.retry_after_seconds or 3600)
        elif state == "DEGRADED" and failures >= 3:
            state = "COOLDOWN"
            cooldown = time.time() + min(900, 30 * (2 ** min(failures - 3, 4))) + random.uniform(0, 5)
        with self._write_lock, self._session() as connection:
            connection.execute(
                """UPDATE provider_state SET health_state = ?, detail = ?, last_failure = ?, last_used = ?,
                   failure_count = ?, cooldown_until = ? WHERE provider_id = ?""",
                (state, failure.detail, timestamp, timestamp, failures, cooldown, provider.id),
            )
            if provider.env_key:
                connection.execute(
                    """INSERT INTO credential_metadata (credential_id, provider_id, env_key, status, created_at,
                       last_failure, failure_state, cooldown_until)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(provider_id, env_key) DO UPDATE SET status = excluded.status,
                       last_failure = excluded.last_failure, failure_state = excluded.failure_state,
                       cooldown_until = excluded.cooldown_until""",
                    (self._credential_id(provider), provider.id, provider.env_key, state, timestamp, timestamp, state, cooldown),
                )
        self._notify(provider, state, failure.detail)
        return FailureInfo(state, failure.detail, failure.retry_after_seconds)

    @staticmethod
    def _retry_after(response: Any | None) -> float | None:
        try:
            raw = response.headers.get("Retry-After")
            value = float(raw)
            return max(1, min(value, 86_400))
        except (AttributeError, TypeError, ValueError):
            return None

    @classmethod
    def classify_failure(cls, error: Any, response: Any | None = None) -> FailureInfo:
        status_code = getattr(response, "status_code", None)
        text = redact_sensitive_text(error)
        lowered = text.lower()
        retry_after = cls._retry_after(response)
        if status_code == 429 or any(word in lowered for word in ("rate limit", "too many requests", "resource_exhausted")):
            return FailureInfo("RATE_LIMITED", "Provider rate limit reached.", retry_after)
        if any(word in lowered for word in ("quota exhausted", "quota exceeded", "billing quota", "insufficient quota")):
            return FailureInfo("QUOTA_EXHAUSTED", "Provider quota is exhausted.", retry_after)
        if any(word in lowered for word in ("expired", "token expired")):
            return FailureInfo("EXPIRED", "Provider credential has expired.")
        if status_code in {401, 403}:
            # 403 is provider-specific: only credential wording lets us call
            # it invalid; otherwise it needs a manual review instead of a lie.
            if status_code == 401 or any(word in lowered for word in ("invalid key", "invalid token", "revoked", "unauthenticated", "api_key_invalid")):
                return FailureInfo("INVALID", "Provider rejected the configured credential.")
            return FailureInfo("REAUTHENTICATION_REQUIRED", "Provider denied access; review its authorization settings.")
        if status_code and int(status_code) >= 500:
            return FailureInfo("DEGRADED", "Provider service is temporarily unavailable.")
        if isinstance(error, (requests.Timeout, TimeoutError)) or "timed out" in lowered:
            return FailureInfo("DEGRADED", "Provider request timed out.")
        if isinstance(error, requests.RequestException) or any(word in lowered for word in ("connection", "network", "unavailable")):
            return FailureInfo("DEGRADED", "Provider request failed temporarily.")
        return FailureInfo("UNKNOWN_ERROR", "Provider returned an unclassified error.")

    def _credential_id(self, provider: ProviderDefinition) -> str:
        value = os.getenv(provider.env_key or "", "")
        suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12] if value else "unconfigured"
        return f"{provider.id}:{suffix}"

    def set_enabled(self, provider_id: str, enabled: bool) -> dict[str, Any]:
        provider = self.provider(provider_id)
        with self._write_lock, self._session() as connection:
            connection.execute("UPDATE provider_state SET enabled = ? WHERE provider_id = ?", (int(bool(enabled)), provider.id))
        return self.provider_status(provider.id)

    def set_priority(self, provider_id: str, priority: int) -> dict[str, Any]:
        provider = self.provider(provider_id)
        value = max(1, min(int(priority), 1000))
        with self._write_lock, self._session() as connection:
            connection.execute("UPDATE provider_state SET priority = ? WHERE provider_id = ?", (value, provider.id))
        return self.provider_status(provider.id)

    def configure_credential(self, provider_id: str, secret: str) -> dict[str, Any]:
        provider = self.provider(provider_id)
        if not self._credential_owner(provider):
            raise ApiHubError("This provider does not have a separately managed credential.")
        if not config.save_secret_to_env(provider.env_key or "", secret):
            raise ApiHubError("The credential could not be stored. Check its format and local file permissions.")
        with self._write_lock, self._session() as connection:
            connection.execute(
                "UPDATE provider_state SET health_state = 'UNKNOWN', detail = 'Credential saved; run a health check to verify it.', failure_count = 0, cooldown_until = NULL WHERE provider_id = ?",
                (provider.id,),
            )
        return self.provider_status(provider.id)

    def remove_credential(self, provider_id: str) -> dict[str, Any]:
        provider = self.provider(provider_id)
        if not self._credential_owner(provider) or not config.remove_secret_from_env(provider.env_key or ""):
            raise ApiHubError("The credential could not be removed.")
        with self._write_lock, self._session() as connection:
            connection.execute(
                "UPDATE provider_state SET health_state = 'UNCONFIGURED', detail = 'Credential removed.', failure_count = 0, cooldown_until = NULL WHERE provider_id = ?",
                (provider.id,),
            )
        return self.provider_status(provider.id)

    def health_check(self, provider_id: str) -> dict[str, Any]:
        """Run only bounded, documented, low-impact provider checks."""
        provider = self.provider(provider_id)
        if not provider.implemented:
            raise ApiHubError("This catalog entry is documented but not implemented yet.")
        if not self.is_configured(provider):
            with self._write_lock, self._session() as connection:
                connection.execute("UPDATE provider_state SET health_state = 'UNCONFIGURED', last_checked = ? WHERE provider_id = ?", (_now_iso(), provider.id))
            return self.provider_status(provider.id)
        try:
            if provider.id == "bing_rss":
                response = requests.get("https://www.bing.com/search", params={"q": "F.R.I.D.A.Y.", "format": "rss", "count": 1}, timeout=(3, 8))
                response.raise_for_status()
            elif provider.id == "brave_search":
                response = requests.get("https://api.search.brave.com/res/v1/web/search", params={"q": "F.R.I.D.A.Y.", "count": 1}, headers={"Accept": "application/json", "X-Subscription-Token": os.environ["BRAVE_SEARCH_API_KEY"]}, timeout=(3, 8))
                response.raise_for_status()
            elif provider.id == "gemini":
                response = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params={"key": config.get_api_key()}, timeout=(3, 8))
                response.raise_for_status()
            elif provider.id == "tavily":
                # Tavily has no documented zero-cost status endpoint. Do not
                # spend a search credit just to decorate a dashboard.
                return self._mark_non_probe(provider, "No zero-cost Tavily health endpoint is available; it will be checked on the next real search.")
            else:
                return self._mark_non_probe(provider, "No bounded, zero-cost health probe is available; it will be checked during normal use.")
        except requests.RequestException as error:
            response = getattr(error, "response", None)
            self.record_failure(provider.id, error, response)
        else:
            self.record_success(provider.id, "Health check succeeded.")
        with self._write_lock, self._session() as connection:
            connection.execute("UPDATE provider_state SET last_checked = ? WHERE provider_id = ?", (_now_iso(), provider.id))
        return self.provider_status(provider.id)

    def _mark_non_probe(self, provider: ProviderDefinition, detail: str) -> dict[str, Any]:
        with self._write_lock, self._session() as connection:
            connection.execute("UPDATE provider_state SET last_checked = ?, detail = ? WHERE provider_id = ?", (_now_iso(), detail, provider.id))
        return self.provider_status(provider.id)

    def _notify(self, provider: ProviderDefinition, state: str, detail: str) -> None:
        """Create one durable in-app notice, suppressing repeated identical ones."""
        if state not in BAD_STATES:
            return
        issue_key = f"{provider.id}:{state}"
        now = _now_iso()
        message = (
            f"{provider.name}: {detail} Capability: {', '.join(provider.capabilities)}. "
            f"Automatic recovery will use an eligible configured fallback only. "
            f"Open the provider documentation if action is required."
        )
        with self._write_lock, self._session() as connection:
            row = connection.execute("SELECT acknowledged, last_notified_at FROM api_notifications WHERE issue_key = ?", (issue_key,)).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO api_notifications (issue_key, provider_id, health_state, message, docs_url, created_at, updated_at, last_notified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (issue_key, provider.id, state, message, provider.docs_url, now, now, now),
                )
            else:
                # Keep acknowledged issues quiet until state changes.  A
                # different state receives a different key and is actionable.
                connection.execute(
                    "UPDATE api_notifications SET message = ?, updated_at = ? WHERE issue_key = ?",
                    (message, now, issue_key),
                )

    def notifications(self) -> list[dict[str, Any]]:
        with self._session() as connection:
            rows = connection.execute("SELECT * FROM api_notifications ORDER BY updated_at DESC LIMIT 100").fetchall()
        return [{
            "issue_key": row["issue_key"], "provider_id": row["provider_id"], "health_state": row["health_state"],
            "message": redact_sensitive_text(row["message"]), "docs_url": row["docs_url"], "created_at": row["created_at"],
            "updated_at": row["updated_at"], "acknowledged": bool(row["acknowledged"]),
        } for row in rows]

    def acknowledge_notification(self, issue_key: str) -> None:
        with self._write_lock, self._session() as connection:
            cursor = connection.execute("UPDATE api_notifications SET acknowledged = 1 WHERE issue_key = ?", (str(issue_key),))
        if cursor.rowcount != 1:
            raise ApiHubError("Notification not found.")


_default_hub: ApiHub | None = None
_default_lock = threading.Lock()


def get_api_hub() -> ApiHub:
    """Get the process-wide registry; metadata is shared across Flask threads."""
    global _default_hub
    with _default_lock:
        if _default_hub is None:
            _default_hub = ApiHub()
        return _default_hub
