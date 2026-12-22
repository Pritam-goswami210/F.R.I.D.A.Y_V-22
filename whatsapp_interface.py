"""Official WhatsApp Business Cloud API adapter for F.R.I.D.A.Y.

This module is setup-only until the user supplies legitimate Meta Cloud API
configuration.  It never automates a personal WhatsApp session, never logs a
token, and fails closed when webhook signatures or sender authorization are
missing.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
from collections import deque
from typing import Any, Callable

import requests

from config import DATA_DIR
from core.channels import PersistentEventDeduper
logger = logging.getLogger("friday.whatsapp")


def allowed_phone_numbers(value: str | None = None) -> frozenset[str]:
    raw = os.getenv("WHATSAPP_ALLOWED_PHONE_NUMBERS", "") if value is None else value
    return frozenset(item.strip().lstrip("+") for item in raw.split(",") if item.strip().replace("+", "").isdigit())


def verify_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
    """Verify Meta's ``X-Hub-Signature-256`` header in constant time."""
    secret = str(app_secret or "").encode("utf-8")
    supplied = str(header or "")
    if not secret or not supplied.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


class WhatsAppApiError(RuntimeError):
    pass


class WhatsAppApi:
    def __init__(self, phone_number_id: str | None = None, access_token: str | None = None, *, api_version: str | None = None, session: requests.Session | None = None) -> None:
        self.phone_number_id = (phone_number_id if phone_number_id is not None else os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")).strip()
        self._access_token = (access_token if access_token is not None else os.getenv("WHATSAPP_ACCESS_TOKEN", "")).strip()
        self.api_version = (api_version or os.getenv("WHATSAPP_API_VERSION", "v23.0")).strip()
        self._session = session or requests.Session()

    @property
    def configured(self) -> bool:
        return bool(self.phone_number_id and self._access_token)

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: tuple[int, int] = (5, 20)) -> dict[str, Any]:
        if not self.configured:
            raise WhatsAppApiError("WhatsApp Cloud API is not configured.")
        url = f"https://graph.facebook.com/{self.api_version}/{path.lstrip('/')}"
        try:
            response = self._session.request(method, url, json=payload, headers={"Authorization": f"Bearer {self._access_token}"}, timeout=timeout)
            data = response.json()
        except requests.Timeout as error:
            raise WhatsAppApiError("WhatsApp Cloud API timed out.") from error
        except (requests.RequestException, ValueError, OSError) as error:
            raise WhatsAppApiError("WhatsApp Cloud API could not be reached.") from error
        if response.status_code >= 400 or not isinstance(data, dict):
            raise WhatsAppApiError(f"WhatsApp Cloud API rejected the request (HTTP {response.status_code}).")
        return data

    def test_connection(self) -> dict[str, Any]:
        data = self._request("GET", self.phone_number_id, timeout=(5, 12))
        return {"status": "SUCCESS", "message": "WhatsApp Cloud API responded.", "phone_number_id": data.get("id"), "display_phone_number": data.get("display_phone_number")}

    def send_text(self, recipient: str, text: str) -> dict[str, Any]:
        phone = str(recipient or "").strip().lstrip("+")
        if not phone or not phone.isdigit():
            raise WhatsAppApiError("WhatsApp recipient is invalid.")
        body = str(text or "").strip() or "No response was produced."
        return self._request("POST", f"{self.phone_number_id}/messages", {"messaging_product": "whatsapp", "to": phone, "type": "text", "text": {"preview_url": False, "body": body[:4096]}})


class WhatsAppService:
    """Validate webhook events and route authorized text through FridayBrain."""

    def __init__(self, run_async: Callable[[Any], Any], brain_factory: Callable[[str], Any], *, office_provider: Callable[[], Any] | None = None, api: WhatsAppApi | None = None, deduper: PersistentEventDeduper | None = None) -> None:
        self.api = api or WhatsAppApi()
        self._run_async = run_async
        self._brain_factory = brain_factory
        self._office_provider = office_provider or (lambda: None)
        self._sessions: dict[str, Any] = {}
        self._seen: deque[str] = deque(maxlen=4096)
        self._seen_set: set[str] = set()
        self._deduper = deduper
        self._lock = threading.RLock()
        self._last_test: str | None = None

    @property
    def app_secret(self) -> str:
        return os.getenv("WHATSAPP_APP_SECRET", "").strip()

    @property
    def verify_token(self) -> str:
        return os.getenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "").strip()

    def status(self) -> dict[str, Any]:
        if self._last_test:
            state = self._last_test
        elif not self.api.phone_number_id or not self.api._access_token:
            state = "NOT_CONFIGURED"
        elif not self.app_secret or not self.verify_token:
            state = "PARTIALLY_CONFIGURED"
        else:
            state = "CONFIGURED_NOT_TESTED"
        return {
            "id": "whatsapp",
            "name": "WhatsApp Business Cloud API",
            "state": state,
            "configured": self.api.configured,
            "phone_number_id": self.api.phone_number_id,
            "webhook_verification": bool(self.verify_token),
            "signature_verification": bool(self.app_secret),
            "allowlist": "configured" if allowed_phone_numbers() else "missing_or_empty",
            "last_error": None if self._last_test == "CONNECTED" else ("Run a connection test after configuring the official Cloud API." if not self._last_test else "The last connection test failed."),
            "capabilities": ["webhook_verify", "receive_text", "send_text"],
            "limitations": ["Requires a public HTTPS webhook and Meta business approval.", "Text-only until media support is explicitly configured."],
        }

    def test_connection(self) -> dict[str, Any]:
        try:
            result = self.api.test_connection()
        except WhatsAppApiError as error:
            self._last_test = "UNAVAILABLE"
            return {"status": "ERROR", "message": str(error)}
        self._last_test = "CONNECTED"
        return result

    def verify_challenge(self, mode: str, token: str, challenge: str) -> tuple[str, int]:
        if mode != "subscribe" or not self.verify_token or not hmac.compare_digest(token or "", self.verify_token):
            return "Webhook verification failed.", 403
        return str(challenge or ""), 200

    @staticmethod
    def _messages(payload: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        if not isinstance(payload, dict) or payload.get("object") not in {"whatsapp_business_account", None}:
            return []
        result: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for entry in payload.get("entry") or []:
            for change in (entry or {}).get("changes") or []:
                value = (change or {}).get("value") or {}
                if (change or {}).get("field") not in {None, "messages"}:
                    continue
                for message in value.get("messages") or []:
                    if isinstance(message, dict):
                        result.append((message, value))
        return result

    def _dedupe(self, message_id: str) -> bool:
        with self._lock:
            if self._deduper is not None and not self._deduper.mark_first(f"whatsapp:{message_id}"):
                return False
            if message_id in self._seen_set:
                return False
            if len(self._seen) == self._seen.maxlen:
                self._seen_set.discard(self._seen[0])
            self._seen.append(message_id)
            self._seen_set.add(message_id)
            return True

    def handle_webhook(self, payload: dict[str, Any], raw_body: bytes, signature: str | None) -> dict[str, Any]:
        if not verify_signature(raw_body, signature, self.app_secret):
            return {"status": "ERROR", "message": "Invalid webhook signature."}
        messages = self._messages(payload)
        processed = 0
        ignored = 0
        for message, value in messages:
            message_id = str(message.get("id") or "").strip()
            sender = str(message.get("from") or "").strip().lstrip("+")
            if not message_id or not sender or not sender.isdigit() or not self._dedupe(message_id):
                ignored += 1
                continue
            if sender not in allowed_phone_numbers():
                ignored += 1
                logger.warning("Rejected WhatsApp message from an unauthorized sender")
                continue
            if message.get("type") != "text" or not isinstance((message.get("text") or {}).get("body"), str):
                ignored += 1
                continue
            prompt = message["text"]["body"].strip()
            if not prompt:
                ignored += 1
                continue
            conversation_id = f"whatsapp:{sender}"
            with self._lock:
                session = self._sessions.get(conversation_id)
                if session is None:
                    session = self._brain_factory(conversation_id)
                    self._sessions[conversation_id] = session
            task_id = None
            office = None
            try:
                office = self._office_provider()
                if office is not None:
                    task = office.begin_external_task(prompt, source="whatsapp", metadata={"conversation_id": conversation_id, "sender": sender, "message_id": message_id, "channel": "whatsapp"})
                    task_id = task.get("id")
                result = self._run_async(session.think(prompt))
                if not isinstance(result, dict):
                    result = {"status": "ERROR", "message": "Assistant returned an invalid result."}
                if office is not None and task_id:
                    status = result.get("status")
                    if status == "SUCCESS":
                        office.update_external_task(task_id, "COMPLETED", response=result.get("response") or "", message="WhatsApp response returned through CORE.")
                    elif status == "WAITING_FOR_USER_APPROVAL":
                        office.update_external_task(task_id, "BLOCKED", message="WhatsApp request requires confirmation from the desktop interface.")
                    else:
                        office.update_external_task(task_id, "FAILED", message=result.get("message") or "WhatsApp request failed.")
                reply = result.get("response") or result.get("message") or "Assistant request failed."
                self.api.send_text(sender, str(reply))
                processed += 1
            except Exception:
                if office is not None and task_id:
                    try:
                        office.update_external_task(task_id, "FAILED", message="WhatsApp request failed before delivery.")
                    except Exception:
                        logger.exception("could not mark WhatsApp task failed")
                logger.exception("WhatsApp message processing failed")
                ignored += 1
        return {"status": "SUCCESS", "processed": processed, "ignored": ignored}
