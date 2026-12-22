"""Private Telegram adapter for F.R.I.D.A.Y.'s existing conversation brain.

The adapter uses Telegram's documented HTTPS Bot API directly so no second
event loop or heavyweight polling framework is required.  It is intentionally
text-only and never touches desktop voice, microphone, screen, or speaker APIs.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

import requests

from config import DATA_DIR
from core.channels import PersistentEventDeduper
from core.web import WebError, configured_search_provider, open_url, search_web
from memory import MemoryStore

logger = logging.getLogger("friday.telegram")
TELEGRAM_MESSAGE_LIMIT = 4096


def allowed_user_ids(value: str | None = None) -> frozenset[int]:
    """Parse a comma-separated allowlist; invalid entries fail closed."""
    raw = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "") if value is None else value
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) <= 0:
            return frozenset()
        ids.add(int(part))
    return frozenset(ids)


def split_telegram_message(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    text = (text or "").strip() or "No response was produced."
    return [text[index:index + limit] for index in range(0, len(text), limit)]


class TelegramApiError(RuntimeError):
    pass


class TelegramApi:
    """Minimal Bot API client whose exceptions never include its token."""

    def __init__(self, token: str, session: requests.Session | None = None) -> None:
        self._token = (token or "").strip()
        self._session = session or requests.Session()

    @property
    def configured(self) -> bool:
        return bool(self._token)

    def _request(self, method: str, payload: dict[str, Any] | None = None, *, timeout: tuple[int, int] = (4, 35)) -> Any:
        if not self._token:
            raise TelegramApiError("Telegram bot token is not configured.")
        # Do not log this URL: it necessarily embeds the token by Bot API design.
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            response = self._session.post(url, json=payload or {}, timeout=timeout)
            data = response.json()
        except requests.Timeout as error:
            raise TelegramApiError("Telegram request timed out.") from error
        except (requests.RequestException, ValueError, OSError) as error:
            raise TelegramApiError("Telegram API could not be reached.") from error
        if not isinstance(data, dict) or not data.get("ok"):
            code = data.get("error_code") if isinstance(data, dict) else None
            # Telegram descriptions are external data; do not echo them.
            raise TelegramApiError("Telegram rejected the request." if not code else f"Telegram rejected the request (HTTP {code}).")
        return data.get("result")

    def get_me(self) -> dict[str, Any]:
        result = self._request("getMe", timeout=(4, 12))
        return result if isinstance(result, dict) else {}

    def get_updates(self, offset: int | None, timeout_seconds: int) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": max(1, min(50, int(timeout_seconds))), "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        result = self._request("getUpdates", payload, timeout=(4, timeout_seconds + 10))
        return result if isinstance(result, list) else []

    def send_text(self, chat_id: int, text: str) -> None:
        self._request("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}, timeout=(4, 15))


class TelegramService:
    """Routes one Telegram update once, with per-conversation brain sessions."""

    def __init__(self, run_async: Callable[[Any], Any], brain_factory: Callable[[str], Any], *, status_provider: Callable[[], dict[str, str]] | None = None, office_provider: Callable[[], Any] | None = None, deduper: PersistentEventDeduper | None = None, token: str | None = None) -> None:
        self.api = TelegramApi(os.getenv("TELEGRAM_BOT_TOKEN", "") if token is None else token)
        self._run_async = run_async
        self._brain_factory = brain_factory
        self._status_provider = status_provider or (lambda: {})
        self._office_provider = office_provider or (lambda: None)
        self._sessions: dict[str, Any] = {}
        self._active_tasks: dict[str, str] = {}
        self._seen: deque[int] = deque(maxlen=2048)
        self._seen_set: set[int] = set()
        self._last_test: str | None = None
        self._deduper = deduper
        self._lock = threading.RLock()

    def status(self) -> dict[str, str]:
        configured = self.api.configured
        allowed = allowed_user_ids()
        if self._last_test:
            telegram_state = self._last_test
        else:
            telegram_state = "configured_not_tested" if configured else "missing_token"
        state = {"telegram": telegram_state, "telegram_allowlist": "configured" if allowed else "missing_or_invalid", "web_search": configured_search_provider() or "not_configured"}
        state.update(self._status_provider())
        return state

    def test_connection(self) -> dict[str, Any]:
        """Run a real, read-only ``getMe`` probe without exposing the token."""
        if not self.api.configured:
            self._last_test = "NOT_CONFIGURED"
            return {"status": "NOT_CONFIGURED", "message": "Telegram bot token is not configured."}
        try:
            bot = self.api.get_me()
        except TelegramApiError as error:
            self._last_test = "UNAVAILABLE"
            return {"status": "ERROR", "message": str(error)}
        self._last_test = "CONNECTED"
        return {"status": "SUCCESS", "message": "Telegram Bot API responded.", "bot": {"id": bot.get("id"), "username": bot.get("username")}}

    @staticmethod
    def _message(update: dict[str, Any]) -> dict[str, Any] | None:
        message = update.get("message")
        return message if isinstance(message, dict) and isinstance(message.get("text"), str) else None

    def _authorized(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in allowed_user_ids()

    def _format_search(self, result: dict[str, Any]) -> str:
        if result.get("status") != "SUCCESS":
            return str(result.get("message") or "Search is unavailable.")
        rows = [f"Search results for: {result['query']} ({result['provider']})"]
        for item in result.get("results", [])[:5]:
            rows.append(f"\n• {item.get('title') or item.get('url')}\n{item.get('source') or ''}\n{item.get('snippet') or ''}\n{item.get('url')}")
        return "\n".join(rows) if len(rows) > 1 else "No results were returned."

    def _format_open(self, url: str) -> str:
        try:
            page = open_url(url)
        except WebError as error:
            return str(error)
        title = page.get("title") or "Untitled page"
        return f"{title}\n{page['url']}\n\n{page['text'][:3500]}"

    def process_update(self, update: dict[str, Any]) -> tuple[int, list[str]] | None:
        """Return destination and responses, without sending them (testable)."""
        message = self._message(update)
        if message is None:
            return None
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id, user_id = chat.get("id"), sender.get("id")
        text = message.get("text", "").strip()
        if not isinstance(chat_id, int) or not isinstance(user_id, int) or not text:
            return None
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        authorized = self._authorized(user_id)
        if command == "/id":
            return chat_id, [f"Your Telegram user ID is {user_id}. Add it to TELEGRAM_ALLOWED_USER_IDS to enable private assistant access."]
        if command in {"/start", "/help"}:
            access = "Private assistant access is enabled." if authorized else "Private assistant access is locked. Ask the owner to add your numeric ID to TELEGRAM_ALLOWED_USER_IDS."
            return chat_id, ["F.R.I.D.A.Y. commands: /id, /status, /help. Authorized users can also use /search <query>, /open <https://url>, /reset, or send a message.\n\n" + access]
        if command == "/status":
            state = self.status()
            lines = ["F.R.I.D.A.Y. status:"] + [f"- {key}: {value}" for key, value in sorted(state.items())]
            return chat_id, ["\n".join(lines)]
        if chat.get("type") in {"group", "supergroup", "channel"} and os.getenv("TELEGRAM_ALLOW_GROUPS", "0") != "1":
            return chat_id, ["Group access is disabled. Use a private chat with this bot."]
        if not authorized:
            return chat_id, ["This bot is private. Send /id, then have the owner add that ID to TELEGRAM_ALLOWED_USER_IDS."]
        if command == "/reset":
            session = self._sessions.pop(str(chat_id), None)
            if session is not None:
                session.reset_conversation()
            return chat_id, ["This Telegram conversation session has been reset. Persistent memory was not deleted."]
        if command == "/search":
            return chat_id, [self._format_search(search_web(argument))]
        if command == "/open":
            return chat_id, [self._format_open(argument)]
        if text.startswith("/"):
            return chat_id, ["Unknown command. Use /help for supported commands."]
        with self._lock:
            session = self._sessions.get(str(chat_id))
            if session is None:
                session = self._brain_factory(str(chat_id))
                self._sessions[str(chat_id)] = session
        task_id = None
        try:
            office = self._office_provider()
            if office is not None:
                task = office.begin_external_task(
                    text,
                    source="telegram",
                    metadata={"conversation_id": f"telegram:{chat_id}", "sender_id": str(user_id), "message_id": update.get("update_id"), "channel": "telegram"},
                )
                task_id = task.get("id")
                if task_id:
                    self._active_tasks[str(chat_id)] = str(task_id)
        except Exception:
            logger.exception("could not mirror Telegram request into Office")
        result = self._run_async(session.think(text))
        if task_id:
            try:
                office = self._office_provider()
                if office is not None:
                    status = result.get("status") if isinstance(result, dict) else "ERROR"
                    if status == "SUCCESS":
                        office.update_external_task(task_id, "COMPLETED", response=result.get("response") or "", message="Telegram response delivered through CORE.")
                    elif status == "WAITING_FOR_USER_APPROVAL":
                        office.update_external_task(task_id, "BLOCKED", message="Telegram request requires desktop confirmation.")
                    elif status == "CANCELLED":
                        office.update_external_task(task_id, "CANCELLED", message=result.get("message") or "Telegram request cancelled.")
                    else:
                        office.update_external_task(task_id, "FAILED", message=result.get("message") or "Telegram request failed.")
            except Exception:
                logger.exception("could not update Telegram Office task %s", task_id)
            finally:
                self._active_tasks.pop(str(chat_id), None)
        if result.get("status") == "WAITING_FOR_USER_APPROVAL":
            return chat_id, ["For safety, requests that could affect your computer must be approved from the desktop interface."]
        return chat_id, [str(result.get("response") or result.get("message") or "Assistant request failed.")]

    def handle_update(self, update: dict[str, Any]) -> bool:
        update_id = update.get("update_id")
        with self._lock:
            if isinstance(update_id, int):
                if self._deduper is not None and not self._deduper.mark_first(f"telegram:{update_id}"):
                    return False
                if update_id in self._seen_set:
                    return False
                if len(self._seen) == self._seen.maxlen:
                    self._seen_set.discard(self._seen[0])
                self._seen.append(update_id)
                self._seen_set.add(update_id)
        routed = self.process_update(update)
        if routed is None:
            return False
        chat_id, messages = routed
        for message in messages:
            for chunk in split_telegram_message(message):
                self.api.send_text(chat_id, chunk)
        return True


class TelegramPollingReceiver:
    """Start/stop long polling without altering any existing webhook."""

    def __init__(self, service: TelegramService, *, poll_timeout: int = 25, offset_path=None) -> None:
        self.service, self.poll_timeout = service, poll_timeout
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._offset_path = offset_path
        self._offset: int | None = None
        if self._offset_path is not None:
            try:
                self._offset = int(Path(self._offset_path).read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                self._offset = None

    def start(self) -> bool:
        # A token alone is enough to start the setup-only surface (/id, /help,
        # /status).  Normal messages still fail closed in TelegramService when
        # the owner allowlist is absent, which makes first-time setup possible
        # without making the assistant public.
        if not self.service.api.configured:
            logger.warning("Telegram receiver not started: token is missing")
            return False
        if not allowed_user_ids():
            logger.warning("Telegram receiver started in setup-only mode: allowlist is missing or invalid")
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="friday-telegram", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.poll_timeout + 12)

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                for update in self.service.api.get_updates(self._offset, self.poll_timeout):
                    if isinstance(update.get("update_id"), int):
                        self._offset = update["update_id"] + 1
                        if self._offset_path is not None:
                            try:
                                path = Path(self._offset_path)
                                path.parent.mkdir(parents=True, exist_ok=True)
                                path.write_text(str(self._offset), encoding="utf-8")
                            except OSError:
                                logger.warning("could not persist Telegram polling offset")
                    self.service.handle_update(update)
                backoff = 1.0
            except TelegramApiError as error:
                logger.warning("Telegram polling error: %s", error)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30)
