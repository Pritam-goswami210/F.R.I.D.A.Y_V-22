"""F.R.I.D.A.Y. AI provider abstraction.

Supports multiple AI backends (Gemini and Groq) behind a common interface so
Friday can route chat requests through whichever provider the user selects.
Each provider owns its own SDK/HTTP client, authentication, timeouts, and
response normalization.

Every provider returns a normalized :class:`ModelResponse` and exposes an
opaque chat-session object plus an async :meth:`send_message`, so the rest of
Friday (confirmation gates, tool loop, weather rendering) works identically no
matter which backend generated the response.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

import config
from core import telemetry


@dataclass
class ToolCall:
    """A single tool/function call requested by the model."""

    name: str
    args: dict[str, Any]
    id: str = ""


@dataclass
class ModelResponse:
    """Normalized response from any AI provider."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: Optional[str] = None
    raw: Any = None
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def function_calls(self) -> list[ToolCall]:
        """Gemini-style alias used by FridayBrain's tool loop."""
        return self.tool_calls

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    @property
    def has_text(self) -> bool:
        return bool(self.text and self.text.strip())


class ProviderError(RuntimeError):
    """A safe, user-facing provider error (no secrets leaked)."""


# ---------------------------------------------------------------------------
# Tool declaration normalization (provider boundary)
# ---------------------------------------------------------------------------


def _clean_json_schema(value: Any, key: str | None = None) -> Any:
    """Return a plain JSON-schema dict with lowercase type names.

    Gemini returns ``types.Schema`` objects (and dumps them with
    ``types.Type.OBJECT`` enum values). OpenAI-compatible APIs expect plain
    JSON schema such as ``{"type": "object", ...}``.
    """
    if isinstance(value, list):
        return [_clean_json_schema(item, key) for item in value]
    if isinstance(value, dict):
        return {
            item_key: _clean_json_schema(item, item_key)
            for item_key, item in value.items()
        }
    enum_value = getattr(value, "value", value)
    if key == "type" and isinstance(enum_value, str):
        return enum_value.lower()
    return enum_value


def _schema_dict(schema: Any) -> dict[str, Any]:
    """Convert a Gemini ``types.Schema`` or dict into a plain JSON schema."""
    if schema is None:
        return {"type": "object", "properties": {}}
    if isinstance(schema, dict):
        return _clean_json_schema(schema)
    dump = getattr(schema, "model_dump", None)
    if callable(dump):
        return _clean_json_schema(dump(exclude_none=True))
    return {"type": "object", "properties": {}}


def tool_specs(tools: list[Any]) -> list[dict[str, Any]]:
    """Normalize any supported declaration form into provider-neutral specs.

    Accepts Gemini ``types.Tool`` objects, their dumped dict form, OpenAI-style
    ``{"type": "function", "function": {...}}`` dicts, and bare
    ``{"name", "description", "parameters"}`` dicts. Returns
    ``[{"name", "description", "parameters"}]`` so each provider can build its
    own native request payload without seeing another provider's objects.
    """
    specs: list[dict[str, Any]] = []

    def add(name: Any, description: Any, parameters: Any) -> None:
        if not name:
            return
        specs.append(
            {
                "name": str(name),
                "description": str(description or ""),
                "parameters": _schema_dict(parameters),
            }
        )

    for tool in tools or []:
        if isinstance(tool, dict):
            if "function_declarations" in tool:
                declarations = tool.get("function_declarations") or []
            elif "function" in tool:
                fn = tool.get("function") or {}
                add(fn.get("name"), fn.get("description"), fn.get("parameters"))
                continue
            else:
                add(tool.get("name"), tool.get("description"), tool.get("parameters"))
                continue
        else:
            declarations = getattr(tool, "function_declarations", None) or []
        for declaration in declarations:
            if isinstance(declaration, dict):
                add(
                    declaration.get("name"),
                    declaration.get("description"),
                    declaration.get("parameters"),
                )
            else:
                add(
                    getattr(declaration, "name", None),
                    getattr(declaration, "description", None),
                    getattr(declaration, "parameters", None),
                )
    return specs


def _gemini_tools(tools: list[Any]) -> list[Any]:
    """Pass SDK tool objects through; convert neutral dict specs for Gemini."""
    from google.genai import types as genai_types

    converted: list[Any] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            converted.append(tool)  # already a native types.Tool
            continue
        specs = tool_specs([tool])
        declarations = [
            genai_types.FunctionDeclaration(
                name=spec["name"],
                description=spec["description"],
                parameters=genai_types.Schema(
                    type=spec["parameters"].get("type", "object"),
                    properties=spec["parameters"].get("properties", {}),
                    required=spec["parameters"].get("required", []),
                ),
            )
            for spec in specs
        ]
        if declarations:
            converted.append(genai_types.Tool(function_declarations=declarations))
    return converted


class AIProvider(ABC):
    """Common interface for Friday's AI backends."""

    provider_id: str = "base"
    provider_name: str = "AI Provider"

    def __init__(self, *, model: str, timeout_seconds: int = 120) -> None:
        self.model = model
        self.timeout_seconds = timeout_seconds
        self._lock = threading.RLock()
        self._last_error: Optional[str] = None

    @abstractmethod
    def is_configured(self) -> bool:
        """True when the provider's credentials are present."""

    @abstractmethod
    def create_chat(
        self,
        *,
        system_instruction: str,
        tools: list[dict[str, Any]],
        history: list[dict[str, Any]],
    ) -> Any:
        """Create an opaque chat session object for this provider."""

    @abstractmethod
    async def send_message(
        self,
        chat: Any,
        message: Any,
    ) -> ModelResponse:
        """Send one message on an existing chat session (async)."""

    def status(self) -> dict[str, Any]:
        return {
            "id": self.provider_id,
            "name": self.provider_name,
            "model": self.model,
            "configured": self.is_configured(),
            "last_error": self.last_error(),
        }

    # ------------------------------------------------------------------ errors

    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    def _record_error(self, error: Optional[str]) -> None:
        with self._lock:
            self._last_error = error


# ---------------------------------------------------------------------------
# Gemini provider (existing implementation preserved)
# ---------------------------------------------------------------------------


class GeminiProvider(AIProvider):
    """Google Gemini backend using the existing ``google-genai`` SDK."""

    provider_id = "gemini"
    provider_name = "Google Gemini"

    def __init__(self, *, model: str | None = None, timeout_seconds: int = 120) -> None:
        super().__init__(model=model or config.MODEL_NAME, timeout_seconds=timeout_seconds)
        self._client: Any = None
        self._client_lock = threading.Lock()

    def _client_instance(self) -> Any:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    from config import build_genai_client, get_api_key

                    self._client = build_genai_client(get_api_key())
        return self._client

    def is_configured(self) -> bool:
        from config import has_api_key

        return has_api_key()

    def create_chat(
        self,
        *,
        system_instruction: str,
        tools: list[dict[str, Any]],
        history: list[dict[str, Any]],
    ) -> Any:
        from google.genai import types as genai_types

        if not self.is_configured():
            raise ProviderError(
                "Gemini API key is not configured. Open /setup to add your key."
            )
        client = self._client_instance()
        return client.aio.chats.create(
            model=self.model,
            config=genai_types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=_gemini_tools(tools),
            ),
            history=history,
        )

    async def send_message(
        self,
        chat: Any,
        message: Any,
    ) -> ModelResponse:
        last_error: Optional[Exception] = None
        for attempt in range(3):
            started = time.perf_counter()
            try:
                response = await chat.send_message(self._to_gemini_part(message))
                normalized = self._normalize(response)
                telemetry.record_call(
                    provider=self.provider_id,
                    model=self.model,
                    success=True,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    retry=attempt,
                    http_status=200,
                    usage=normalized.usage,
                    estimated_completion_tokens=telemetry.estimate_tokens(normalized.text),
                )
                return normalized
            except Exception as error:
                last_error = error
                msg = str(error)
                lowered = msg.lower()
                status = None
                if "429" in msg or "resource_exhausted" in lowered or "quota" in lowered:
                    status = 429
                elif "503" in msg or "unavailable" in lowered:
                    status = 503
                telemetry.record_call(
                    provider=self.provider_id,
                    model=self.model,
                    success=False,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    retry=attempt,
                    http_status=status,
                    error_type=type(error).__name__,
                )
                if attempt == 2 or ("503" not in msg and "UNAVAILABLE" not in msg):
                    break
                await asyncio.sleep(2 ** attempt)
        self._record_error(str(last_error))
        raise ProviderError(f"Gemini request failed: {last_error}") from last_error

    @staticmethod
    def _to_gemini_part(message: Any) -> Any:
        from google.genai import types as genai_types

        if isinstance(message, str):
            return genai_types.Part.from_text(text=message)
        if isinstance(message, dict) and message.get("kind") == "function_response":
            return genai_types.Part.from_function_response(
                name=message.get("name", ""),
                response={"result": message.get("response", {})},
            )
        # Fallback: pass through (caller already supplied a native Part).
        return message

    @staticmethod
    def _normalize(response: Any) -> ModelResponse:
        text = getattr(response, "text", None) or ""
        tool_calls: list[ToolCall] = []
        # Google GenAI SDK nests function calls in
        # candidates[].content.parts[].function_call.
        candidates = getattr(response, "candidates", None) or []
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            if content is None:
                continue
            parts = getattr(content, "parts", None) or []
            for part in parts:
                fc = getattr(part, "function_call", None)
                if fc is None:
                    continue
                tool_calls.append(
                    ToolCall(
                        name=getattr(fc, "name", ""),
                        args=dict(getattr(fc, "args", {}) or {}),
                        id=getattr(fc, "id", ""),
                    )
                )
        # Also accept top-level function_calls for compatibility with
        # mocks or alternate response shapes.
        if not tool_calls:
            for call in getattr(response, "function_calls", []) or []:
                tool_calls.append(
                    ToolCall(
                        name=getattr(call, "name", ""),
                        args=dict(getattr(call, "args", {}) or {}),
                        id=getattr(call, "id", ""),
                    )
                )
        finish_reason = None
        if candidates:
            finish_reason = getattr(candidates[0], "finish_reason", None)
        # Normalize enum values (e.g. FinishReason.tool_calls) to their string
        # value so downstream code sees plain strings like "tool_calls".
        if finish_reason is not None and hasattr(finish_reason, "value"):
            finish_reason = finish_reason.value
        usage: dict[str, Any] = {}
        meta = getattr(response, "usage_metadata", None)
        if isinstance(meta, dict):
            usage = telemetry.normalize_usage(
                prompt_tokens=meta.get("prompt_token_count"),
                completion_tokens=meta.get("candidates_token_count"),
                total_tokens=meta.get("total_token_count"),
                cached_tokens=meta.get("cached_content_token_count"),
            )
        elif meta is not None:
            usage = telemetry.normalize_usage(
                prompt_tokens=getattr(meta, "prompt_token_count", None),
                completion_tokens=getattr(meta, "candidates_token_count", None),
                total_tokens=getattr(meta, "total_token_count", None),
                cached_tokens=getattr(meta, "cached_content_token_count", None),
            )
        return ModelResponse(
            text=text,
            tool_calls=tool_calls,
            finish_reason=str(finish_reason) if finish_reason is not None else None,
            raw=response,
            usage=usage,
        )


# ---------------------------------------------------------------------------
# Groq provider (OpenAI-compatible HTTP API, no extra SDK required)
# ---------------------------------------------------------------------------


class GroqProvider(AIProvider):
    """Groq backend using its OpenAI-compatible HTTP API."""

    provider_id = "groq"
    provider_name = "Groq"

    # Client-side validation hint (not exhaustive). Groq's model list lives on
    # its documentation site; this guards against obvious typos.
    SUPPORTED_MODELS = (
        "llama-3.1-8b-instant",
        "llama-3.1-70b-versatile",
        "llama-3.2-1b-preview",
        "llama-3.2-3b-preview",
        "llama-3.2-11b-text-preview",
        "llama-3.2-90b-text-preview",
        "mixtral-8x7b-32768",
        "gemma2-9b-it",
        "gemma-7b-it",
    )

    BASE_URL = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(
        self,
        *,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: int = 60,
    ) -> None:
        super().__init__(
            model=model or os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"),
            timeout_seconds=timeout_seconds,
        )
        self._api_key = api_key or os.getenv("GROQ_API_KEY", "")
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            }
        )

    def is_configured(self) -> bool:
        return bool(self._api_key and self._api_key.strip())

    def create_chat(
        self,
        *,
        system_instruction: str,
        tools: list[dict[str, Any]],
        history: list[dict[str, Any]],
    ) -> Any:
        """Groq is stateless over HTTP; return a small session dict."""
        if not self.is_configured():
            raise ProviderError(
                "Groq API key is not configured. Set GROQ_API_KEY in .env."
            )
        return {
            "system_instruction": system_instruction,
            "tools": tools,
            "history": list(history),
        }

    async def send_message(
        self,
        chat: Any,
        message: Any,
    ) -> ModelResponse:
        if not self.is_configured():
            raise ProviderError(
                "Groq API key is not configured. Set GROQ_API_KEY in .env."
            )

        system_instruction = chat.get("system_instruction", "")
        history = list(chat.get("history", []))
        tools = list(chat.get("tools", []))

        messages: list[dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        for item in history:
            # History items may be plain dicts (Groq-native) or Gemini SDK
            # types.Content objects (produced by memory.history_contents()).
            # Normalize both to a common shape before building messages.
            if isinstance(item, dict):
                role = item.get("role")
                parts = item.get("parts") or []
            else:
                role = getattr(item, "role", None)
                parts = getattr(item, "parts", []) or []
            # Gemini uses "model" for assistant turns; OpenAI-compatible APIs
            # only accept user/assistant/system/tool roles.
            role = "assistant" if role == "model" else (role or "user")
            content = ""
            for part in parts:
                part_text = getattr(part, "text", None)
                if part_text:
                    content += part_text
                elif isinstance(part, dict) and part.get("text"):
                    content += part["text"]
            if role and content:
                messages.append({"role": role, "content": content})
        # ``message`` is a Gemini-style Part list, a plain prompt, or a tool
        # result envelope from FridayBrain's tool loop.
        if isinstance(message, dict) and message.get("kind") == "function_response":
            tool_name = message.get("name", "")
            result_payload = message.get("response", {})
            user_text = (
                f"Tool result for {tool_name}: "
                f"{json.dumps(result_payload, default=str)}"
            )
        else:
            user_text = self._coerce_message_text(message)
        messages.append({"role": "user", "content": user_text})

        # shortcut: Groq gets tool results as labelled user text, not native
        # role="tool" messages, because the session is stateless per request.
        # Upgrade by tracking tool_call ids across calls when Groq multi-tool
        # rounds need strict OpenAI tool-role linkage.
        tool_specs_list = [
            {
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": spec["parameters"],
                },
            }
            for spec in tool_specs(tools)
        ]

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.7,
            "stream": False,
        }
        if tool_specs_list:
            payload["tools"] = tool_specs_list
            payload["tool_choice"] = "auto"

        started = time.perf_counter()
        estimated_prompt = telemetry.estimate_tokens(json.dumps(payload, default=str))
        try:
            response = self._session.post(
                self.BASE_URL, json=payload, timeout=self.timeout_seconds
            )
        except requests.Timeout as error:
            self._record_error("Groq request timed out.")
            telemetry.record_call(
                provider=self.provider_id,
                model=self.model,
                success=False,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error_type=type(error).__name__,
                estimated_prompt_tokens=estimated_prompt,
            )
            raise ProviderError("Groq request timed out.") from error
        except requests.RequestException as error:
            self._record_error("Groq service could not be reached.")
            telemetry.record_call(
                provider=self.provider_id,
                model=self.model,
                success=False,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error_type=type(error).__name__,
                estimated_prompt_tokens=estimated_prompt,
            )
            raise ProviderError("Groq service could not be reached.") from error

        def record_failure(status_code: Optional[int], error: Exception | None = None) -> None:
            telemetry.record_call(
                provider=self.provider_id,
                model=self.model,
                success=False,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                http_status=status_code,
                error_type=type(error).__name__ if error is not None else None,
                estimated_prompt_tokens=estimated_prompt,
            )

        if response.status_code == 401:
            self._record_error("Groq rejected the API key (401).")
            record_failure(401)
            raise ProviderError("Groq authentication failed. Check GROQ_API_KEY.")
        if response.status_code == 429:
            self._record_error("Groq rate limit reached.")
            record_failure(429)
            raise ProviderError("Groq rate limit reached. Try again shortly.")
        if response.status_code >= 400:
            self._record_error(f"Groq returned HTTP {response.status_code}.")
            record_failure(response.status_code)
            raise ProviderError(f"Groq request failed (HTTP {response.status_code}).")

        try:
            data = response.json()
        except ValueError as error:
            self._record_error("Groq returned invalid JSON.")
            record_failure(response.status_code, error)
            raise ProviderError("Groq returned invalid JSON.") from error

        choice = (data.get("choices") or [None])[0]
        if choice is None:
            self._record_error("Groq returned no choices.")
            record_failure(response.status_code)
            raise ProviderError("Groq returned an empty response.")

        message_obj = choice.get("message") or {}
        content = message_obj.get("content") or ""
        tool_calls: list[ToolCall] = []
        for call in message_obj.get("tool_calls") or []:
            fn = call.get("function") or {}
            raw_args = fn.get("arguments")
            args: dict[str, Any] = {}
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) or {}
                except ValueError:
                    args = {}
            elif isinstance(raw_args, dict):
                args = raw_args
            tool_calls.append(
                ToolCall(
                    name=fn.get("name", ""),
                    args=args,
                    id=call.get("id", ""),
                )
            )

        raw_usage = data.get("usage") or {}
        details = raw_usage.get("prompt_tokens_details") or {}
        usage = telemetry.normalize_usage(
            prompt_tokens=raw_usage.get("prompt_tokens"),
            completion_tokens=raw_usage.get("completion_tokens"),
            total_tokens=raw_usage.get("total_tokens"),
            cached_tokens=details.get("cached_tokens") if isinstance(details, dict) else None,
        )
        telemetry.record_call(
            provider=self.provider_id,
            model=self.model,
            success=True,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            http_status=response.status_code,
            usage=usage,
            estimated_prompt_tokens=estimated_prompt,
            estimated_completion_tokens=telemetry.estimate_tokens(content),
        )
        return ModelResponse(
            text=content or "",
            tool_calls=tool_calls,
            finish_reason=choice.get("finish_reason"),
            raw=data,
            usage=usage,
        )

    @staticmethod
    def _coerce_message_text(message: Any) -> str:
        """Best-effort text extraction from a Gemini-style message/part list."""
        if message is None:
            return ""
        if isinstance(message, str):
            return message
        if isinstance(message, list):
            parts = []
            for part in message:
                text = getattr(part, "text", None)
                if text:
                    parts.append(text)
                elif isinstance(part, dict) and part.get("text"):
                    parts.append(part["text"])
            return "\n".join(parts)
        if hasattr(message, "text") and isinstance(message.text, str):
            return message.text
        return str(message)


# ---------------------------------------------------------------------------
# Ollama provider (local models via the Ollama HTTP API)
# ---------------------------------------------------------------------------


class OllamaProvider(AIProvider):
    """Ollama backend for locally hosted models such as Gemma 3 and Qwen 3.

    Talks to the Ollama HTTP API (default ``http://localhost:11434``):
    ``GET /api/tags`` for discovery and ``POST /api/chat`` for inference.
    No credentials are required; the server must be running and the selected
    model must be installed before a connection is considered verified.
    """

    provider_id = "ollama"
    provider_name = "Ollama (Local Models)"

    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        timeout_seconds: int | None = None,
    ) -> None:
        super().__init__(
            model=model or config.OLLAMA_MODEL,
            timeout_seconds=timeout_seconds if timeout_seconds is not None else config.OLLAMA_TIMEOUT_SECONDS,
        )
        self.base_url = (base_url or config.OLLAMA_BASE_URL).rstrip("/")
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})
        # Verified connection state: only True after a successful connect or
        # revalidation. Never True for an unverified selection.
        self._connected = False
        self._connect_error: Optional[str] = None

    # ------------------------------------------------------------------ status

    def is_configured(self) -> bool:
        """True when a model is selected and its connection has been verified."""
        return bool(self.model) and self._connected

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def connect_error(self) -> Optional[str]:
        return self._connect_error

    def status(self) -> dict[str, Any]:
        status = super().status()
        status.update(
            {
                "base_url": self.base_url,
                "connected": self._connected,
                "connect_error": self._connect_error,
            }
        )
        return status

    # ------------------------------------------------------------------ discovery

    def available_models(self) -> list[str]:
        """Return every model name installed on the Ollama server."""
        response = self._get("/api/tags", timeout=min(10, self.timeout_seconds))
        data = response.json()
        models = data.get("models") or []
        names: list[str] = []
        for entry in models:
            if isinstance(entry, dict):
                name = entry.get("name")
            else:
                name = getattr(entry, "name", None)
            if name:
                names.append(str(name))
        return names

    def local_models(self) -> list[dict[str, str]]:
        """Return installed Gemma 3 / Qwen 3 models with their family label."""
        found: list[dict[str, str]] = []
        for name in self.available_models():
            family = self._model_family(name)
            if family:
                found.append({"name": name, "family": family})
        return found

    @staticmethod
    def _model_family(name: str) -> str | None:
        """Return the human family label for a Gemma 3 / Qwen 3 model tag."""
        base = (name or "").split(":", 1)[0].strip().lower()
        if base == "gemma3":
            return "Gemma 3"
        if base == "qwen3":
            return "Qwen 3"
        return None

    def is_local_model(self, name: str) -> bool:
        return self._model_family(name) is not None

    # ------------------------------------------------------------------ connection

    def check_server(self) -> None:
        """Raise ProviderError if the Ollama server is not reachable."""
        try:
            self._get("/api/tags", timeout=min(5, self.timeout_seconds))
        except ProviderError:
            raise
        except Exception as error:  # network failure
            raise ProviderError(
                f"Ollama server is not reachable at {self.base_url}. "
                "Start Ollama and try again."
            ) from error

    def verify_model(self, model: str) -> None:
        """Raise ProviderError if ``model`` is not installed on the server."""
        installed = self.available_models()
        if model not in installed:
            hint = ""
            if installed:
                hint = f" Installed models: {', '.join(installed)}."
            raise ProviderError(
                f"Model '{model}' is not installed on Ollama.{hint} "
                f"Install it with: ollama pull {model}"
            )

    def connect(self, model: str) -> None:
        """Verify the server, the model, and a lightweight generation.

        Only marks the connection verified when a real response comes back.
        """
        model = (model or "").strip()
        if not model:
            raise ProviderError("No model selected.")
        self.check_server()
        self.verify_model(model)
        self._test_generation(model)
        self._connected = True
        self._connect_error = None
        self.model = model

    def disconnect(self) -> None:
        self._connected = False
        self._connect_error = None
        self.model = ""

    def _test_generation(self, model: str) -> None:
        """Send a lightweight chat request and require a non-empty answer."""
        try:
            response = self._post_chat(
                model,
                [{"role": "user", "content": "Hello."}],
                timeout=self.timeout_seconds,
            )
        except ProviderError:
            raise
        except Exception as error:
            raise ProviderError("The model failed to generate a response.") from error
        content = (response.get("message") or {}).get("content") or ""
        if not content.strip():
            raise ProviderError("The model returned an empty response.")

    # ------------------------------------------------------------------ chat API

    def _get(self, path: str, *, timeout: int) -> requests.Response:
        try:
            return self._session.get(
                f"{self.base_url}{path}", timeout=timeout
            )
        except requests.Timeout as error:
            raise ProviderError(f"Ollama request timed out after {timeout} seconds.") from error
        except requests.RequestException as error:
            raise ProviderError(f"Ollama service could not be reached ({self.base_url}).") from error

    def _post_chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        timeout: int,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
        try:
            response = self._session.post(
                f"{self.base_url}/api/chat", json=payload, timeout=timeout
            )
        except requests.Timeout as error:
            self._record_error("Ollama request timed out.")
            chars = sum(len(str(m.get("content") or "")) for m in messages)
            raise ProviderError(
                f"Ollama request timed out after {timeout} seconds "
                f"({len(messages)} messages, {chars} chars)."
            ) from error
        except requests.RequestException as error:
            self._record_error("Ollama service could not be reached.")
            raise ProviderError("Ollama service could not be reached.") from error

        if response.status_code == 404:
            self._record_error(f"Ollama model '{model}' not found (404).")
            raise ProviderError(f"Ollama model '{model}' is not available.")
        if response.status_code >= 400:
            self._record_error(f"Ollama returned HTTP {response.status_code}.")
            raise ProviderError(f"Ollama request failed (HTTP {response.status_code}).")
        try:
            return response.json()
        except ValueError as error:
            self._record_error("Ollama returned invalid JSON.")
            raise ProviderError("Ollama returned invalid JSON.") from error

    def create_chat(
        self,
        *,
        system_instruction: str,
        tools: list[dict[str, Any]],
        history: list[dict[str, Any]],
    ) -> Any:
        if not self.is_configured():
            raise ProviderError(
                "Ollama is not connected. Select and connect a local model first."
            )
        return {
            "system_instruction": system_instruction,
            "tools": tools,
            "history": list(history),
            "model": self.model,
        }

    async def send_message(
        self,
        chat: Any,
        message: Any,
    ) -> ModelResponse:
        if not self.is_configured():
            raise ProviderError(
                "Ollama is not connected. Select and connect a local model first."
            )

        system_instruction = chat.get("system_instruction", "")
        history = list(chat.get("history", []))
        tools = list(chat.get("tools", []))
        model = chat.get("model") or self.model

        messages: list[dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        for item in history:
            if isinstance(item, dict):
                role = item.get("role")
                parts = item.get("parts") or []
            else:
                role = getattr(item, "role", None)
                parts = getattr(item, "parts", []) or []
            role = "assistant" if role == "model" else (role or "user")
            content = ""
            for part in parts:
                part_text = getattr(part, "text", None)
                if part_text:
                    content += part_text
                elif isinstance(part, dict) and part.get("text"):
                    content += part["text"]
            if role and content:
                messages.append({"role": role, "content": content})

        if isinstance(message, dict) and message.get("kind") == "function_response":
            tool_name = message.get("name", "")
            result_payload = message.get("response", {})
            user_text = (
                f"Tool result for {tool_name}: "
                f"{json.dumps(result_payload, default=str)}"
            )
        else:
            user_text = self._coerce_message_text(message)
        messages.append({"role": "user", "content": user_text})

        tool_specs_list = [
            {
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": spec["parameters"],
                },
            }
            for spec in tool_specs(tools)
        ]
        if tool_specs_list:
            payload_tools = tool_specs_list
        else:
            payload_tools = None

        started = time.perf_counter()
        try:
            data = self._post_chat(model, messages, tools=payload_tools,
                                   timeout=self.timeout_seconds)
        except ProviderError:
            raise

        message_obj = data.get("message") or {}
        content = message_obj.get("content") or ""
        tool_calls: list[ToolCall] = []
        for call in message_obj.get("tool_calls") or []:
            fn = call.get("function") or {}
            raw_args = fn.get("arguments")
            args: dict[str, Any] = {}
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) or {}
                except ValueError:
                    args = {}
            elif isinstance(raw_args, dict):
                args = raw_args
            tool_calls.append(
                ToolCall(
                    name=fn.get("name", ""),
                    args=args,
                    id=call.get("id", ""),
                )
            )

        duration_ms = (time.perf_counter() - started) * 1000.0
        telemetry.record_call(
            provider=self.provider_id,
            model=self.model,
            success=True,
            duration_ms=duration_ms,
            http_status=200,
            estimated_completion_tokens=telemetry.estimate_tokens(content),
        )
        return ModelResponse(
            text=content or "",
            tool_calls=tool_calls,
            finish_reason=data.get("done_reason"),
            raw=data,
            usage={},
        )

    @staticmethod
    def _coerce_message_text(message: Any) -> str:
        if message is None:
            return ""
        if isinstance(message, str):
            return message
        if isinstance(message, list):
            parts = []
            for part in message:
                text = getattr(part, "text", None)
                if text:
                    parts.append(text)
                elif isinstance(part, dict) and part.get("text"):
                    parts.append(part["text"])
            return "\n".join(parts)
        if hasattr(message, "text") and isinstance(message.text, str):
            return message.text
        return str(message)


# ---------------------------------------------------------------------------
# Provider factory / selection
# ---------------------------------------------------------------------------


_VALID_PROVIDERS = frozenset({"gemini", "groq", "ollama"})


def _env_provider() -> str:
    value = (os.getenv("AI_PROVIDER") or "gemini").strip().lower()
    return value if value in _VALID_PROVIDERS else "gemini"


_gemini_provider: Optional[GeminiProvider] = None
_gemini_lock = threading.Lock()
_groq_provider: Optional[GroqProvider] = None
_groq_lock = threading.Lock()
_ollama_provider: Optional[OllamaProvider] = None
_ollama_lock = threading.Lock()


def _env_provider() -> str:
    value = (os.getenv("AI_PROVIDER") or "gemini").strip().lower()
    return value if value in _VALID_PROVIDERS else "gemini"


def get_provider() -> AIProvider:
    """Return the process-wide provider singleton selected by ``AI_PROVIDER``.

    Falls back to a configured provider when the selected one is not usable:
    a disconnected local Ollama model (or a missing API key) never blocks
    the app -- it tries Gemini first, then Groq, and only returns the
    original selection when neither alternative is configured either.
    """
    selected = _env_provider()
    if selected == "groq":
        candidate = _build_groq()
        if candidate.is_configured():
            return candidate
    elif selected == "ollama":
        candidate = _build_ollama()
        if candidate.is_configured():
            return candidate
    else:
        candidate = _build_gemini()
        if candidate.is_configured():
            return candidate

    # Fallback chain: prefer a cloud provider that actually has a key.
    gemini = _build_gemini()
    if gemini.is_configured():
        return gemini
    groq = _build_groq()
    if groq.is_configured():
        return groq
    ollama = _build_ollama()
    if ollama.is_configured():
        return ollama

    # Nothing configured: return the selected provider so the caller gets a
    # clear "not configured" error instead of a silent wrong choice.
    if selected == "groq":
        return _build_groq()
    if selected == "ollama":
        return _build_ollama()
    return _build_gemini()


def _build_gemini() -> GeminiProvider:
    global _gemini_provider
    with _gemini_lock:
        if _gemini_provider is None:
            _gemini_provider = GeminiProvider()
        return _gemini_provider


def _build_groq() -> GroqProvider:
    global _groq_provider
    with _groq_lock:
        if _groq_provider is None:
            _groq_provider = GroqProvider()
        return _groq_provider


def _build_ollama() -> OllamaProvider:
    global _ollama_provider
    with _ollama_lock:
        if _ollama_provider is None:
            _ollama_provider = OllamaProvider()
        return _ollama_provider


def get_ollama_provider() -> OllamaProvider:
    """Return the Ollama provider regardless of the selected provider.

    Used for discovery and connection so a local model can be verified even
    when the active provider is still Gemini or Groq.
    """
    return _build_ollama()


def provider_status() -> dict[str, Any]:
    """Non-secret status for every provider (health checks, UI)."""
    return {
        "selected": _env_provider(),
        "providers": [
            _build_gemini().status(),
            _build_groq().status(),
            _build_ollama().status(),
        ],
    }
