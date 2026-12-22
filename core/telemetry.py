"""Minimal, privacy-conscious provider call telemetry.

Records one JSON line per external model request to a local JSONL file.
Only metadata is stored: provider, model, origin, purpose, loop iteration,
retry number, HTTP status, duration, token counts (or estimates), and success.
It never stores API keys, credentials, prompts, responses, or message content.
"""

from __future__ import annotations

import contextvars
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import config

_ctx: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "friday_api_call_ctx", default={}
)
_write_lock = threading.Lock()


def new_request_id() -> str:
    """Return a short opaque id used to group calls from one user request."""
    return uuid.uuid4().hex[:12]


def get_context() -> dict[str, Any]:
    return dict(_ctx.get())


@contextmanager
def call_context(
    *,
    origin: str = "unknown",
    purpose: str = "chat",
    request_id: str | None = None,
    iteration: int = 0,
):
    """Bind metadata for provider calls inside this block."""
    previous = _ctx.get()
    token = _ctx.set(
        {
            "request_id": request_id or new_request_id(),
            "origin": origin,
            "purpose": purpose,
            "iteration": int(iteration),
        }
    )
    try:
        yield
    finally:
        _ctx.reset(token)


def set_iteration(iteration: int) -> None:
    """Update the tool-loop iteration for the current request context."""
    current = dict(_ctx.get())
    current["iteration"] = int(iteration)
    _ctx.set(current)


def telemetry_enabled() -> bool:
    return (os.getenv("FRIDAY_API_TELEMETRY", "1") or "1").strip() != "0"


def _telemetry_path() -> Path:
    override = (os.getenv("FRIDAY_API_TELEMETRY_FILE", "") or "").strip()
    if override:
        return Path(override)
    return Path(config.DATA_DIR) / "api_requests.jsonl"


def estimate_tokens(text: Any) -> int | None:
    """Rough token estimate (~4 characters per token) when usage is missing."""
    if text is None:
        return None
    value = str(text)
    if not value:
        return 0
    return max(1, len(value) // 4)


def normalize_usage(
    *,
    prompt_tokens: Any = None,
    completion_tokens: Any = None,
    total_tokens: Any = None,
    cached_tokens: Any = None,
) -> dict[str, int]:
    usage: dict[str, int] = {}
    for key, value in (
        ("prompt_tokens", prompt_tokens),
        ("completion_tokens", completion_tokens),
        ("total_tokens", total_tokens),
        ("cached_tokens", cached_tokens),
    ):
        if value is not None and not isinstance(value, bool):
            try:
                usage[key] = int(value)
            except (TypeError, ValueError):
                pass
    return usage


def record_call(
    *,
    provider: str,
    model: str,
    success: bool,
    duration_ms: float,
    purpose: str | None = None,
    origin: str | None = None,
    iteration: int | None = None,
    retry: int = 0,
    http_status: int | None = None,
    usage: dict[str, Any] | None = None,
    error_type: str | None = None,
    estimated_prompt_tokens: int | None = None,
    estimated_completion_tokens: int | None = None,
) -> None:
    """Append one metadata-only record. Failures never break a request."""
    if not telemetry_enabled():
        return
    ctx = _ctx.get()
    usage = dict(usage or {})
    estimated = not bool(usage)
    record = {
        "request_id": ctx.get("request_id") or "untracked",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        + f".{int((time.time() % 1) * 1000):03d}",
        "provider": str(provider or "unknown"),
        "model": str(model or "unknown"),
        "origin": str(origin if origin is not None else ctx.get("origin", "unknown")),
        "purpose": str(purpose if purpose is not None else ctx.get("purpose", "chat")),
        "tool_loop_iteration": int(iteration if iteration is not None else ctx.get("iteration", 0)),
        "retry_number": int(retry),
        "http_status": http_status,
        "duration_ms": round(max(0.0, float(duration_ms)), 2),
        "prompt_tokens": usage.get("prompt_tokens", estimated_prompt_tokens),
        "completion_tokens": usage.get("completion_tokens", estimated_completion_tokens),
        "total_tokens": usage.get("total_tokens"),
        "cached_tokens": usage.get("cached_tokens"),
        "token_usage_estimated": estimated,
        "success": bool(success),
        "error_type": error_type,
    }
    try:
        path = _telemetry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False)
        with _write_lock:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except OSError:
        # Telemetry must never break a user request.
        return
