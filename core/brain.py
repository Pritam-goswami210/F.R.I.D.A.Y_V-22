"""Gemini-backed conversational assistant with a confirmation gate."""

import asyncio
import json
import re
import threading
import time
from typing import Any

from config import (
    AI_PROVIDER,
    MODEL_NAME,
    SCREEN_OBSERVER_INTERVAL_SECONDS,
    build_genai_client,
    get_api_key,
)
import config
from core import telemetry
from core.api_hub import get_api_hub, redact_sensitive_text
from core.providers import AIProvider, GeminiProvider, ProviderError, get_provider
from core.tools import available_tools, tool_declarations
from core import visual_intent
from memory import LayeredMemory, MemoryStore
from vision import ScreenObserver


def _project_context() -> str:
    """Short active-project context for the system instruction (empty if none)."""
    try:
        from core.project_tools import active_project_context

        return active_project_context()
    except Exception:
        return ""


class _Turn:
    """State for one assistant request.

    Keeping the chat session, prompt, and step log on a per-request object
    (instead of on the brain) means a completed turn can never leak its
    context into the next one, and state cannot be clobbered by a
    concurrently arriving request.
    """

    __slots__ = (
        "prompt", "chat", "steps", "tool_results", "weather_context",
        "weather_error", "weather_options", "static_response", "_final_response",
        "visual_decision",
    )

    def __init__(self, prompt: str) -> None:
        self.prompt = prompt
        self.chat: Any | None = None
        self.steps: list[str] = []
        self.tool_results: dict[str, Any] = {}
        # Real weather data fetched before the model call, plus the note that
        # tells the model to summarize it. Empty for non-weather prompts.
        self.weather_context = ""
        # Deterministic weather outcomes that must not depend on the model.
        self.weather_error: str = ""
        self.weather_options: list[dict[str, Any]] = []
        self.static_response: Any = None
        # The latest model response once the tool loop completes.  Needed
        # because _drive_tool_loop mutates its local response reference while
        # executing tools; _finish_turn must finish against the *final*
        # response, not the original (possibly tool-call-only) one.
        self._final_response: Any = None


_WEATHER_TERMS = r"(?:weather|forecast|temperature|raining|rain|snowing|snow|humidity|windy|sunny|cloudy)"
_WEATHER_INTENT = re.compile(rf"\b{_WEATHER_TERMS}\b", re.I)
# Idiomatic phrases like "we will weather the storm" use "weather" as a verb.
_WEATHER_IDIOM = re.compile(r"\bweather\s+(?:the|this|that|these|those)\b", re.I)
_WEATHER_CITY_PATTERNS = (
    # Possessive: "Tokyo's weather", "what is Agartalas weather".
    re.compile(rf"([A-Za-z][A-Za-z .,'\-]{{0,60}}?)'?s\s+{_WEATHER_TERMS}\b", re.I),
    # "weather ... in/at/for/of/near <city>": covers "weather in Tokyo",
    # "weather conditions in Tokyo", "forecast for Tokyo", "Is it raining in
    # Tokyo?", "What's the temperature in Agartala?", and similar phrasings.
    re.compile(
        rf"\b{_WEATHER_TERMS}\b[^.!?]{{0,50}}?\b(?:in|at|for|of|near)\s+([A-Za-z][A-Za-z .,'\-]{{0,60}})",
        re.I,
    ),
    # City before the weather term: "Tokyo weather", "What is Tokyo weather?",
    # "Tokyo forecast today?".
    re.compile(
        rf"([A-Za-z][A-Za-z .,'\-]{{0,60}}?)\s+{_WEATHER_TERMS}\b"
        r"(?:\s+(?:today|tonight|tomorrow|now|please|currently|right\s+now|this\s+\w+))?\s*[?.!]*\s*$",
        re.I,
    ),
)
_WEATHER_FILLER = re.compile(
    r"\b(?:today|tonight|tomorrow|now|currently|right\s+now|this\s+\w+|please)\b",
    re.I,
)
_WEATHER_PREFIX = re.compile(
    r"^(?:what(?:'s|\s+is)?|how(?:'s|\s+is)?|tell\s+me(?:\s+the)?|give\s+me(?:\s+the)?|"
    r"show\s+me(?:\s+the)?|can\s+you\s+(?:check|tell\s+me)?|check|is\s+it|is|the)\s+",
    re.I,
)
# Question/filler words that can never be a city name.
_WEATHER_STOPWORDS = frozenset(
    {
        "the", "a", "an", "what", "whats", "how", "hows", "is", "are", "was",
        "were", "current", "currently", "today", "todays", "conditions",
        "condition", "like", "tell", "me", "give", "show", "please", "weather",
        "forecast", "temperature", "raining", "rain", "snowing", "snow",
        "humidity", "windy", "sunny", "cloudy", "there", "here", "over", "it",
        "its", "my", "your", "local", "right", "now", "what's", "how's",
        "this", "that", "check", "can", "you",
    }
)


def weather_city(prompt: str) -> str | None:
    """Return the city named in a weather question, or None.

    This is a narrow, deterministic detector for natural weather phrasings
    such as "weather in Agartala", "what is Agartala's weather", "what is the
    weather of Tokyo", "Is it raining in Tokyo?", or "What's the temperature
    in Agartala?". It never invents a city: when no clear name follows the
    question, the model and its get_weather tool keep the normal path.
    """
    text = (prompt or "").strip()
    if not _WEATHER_INTENT.search(text):
        return None
    if _WEATHER_IDIOM.search(text):
        return None
    for pattern in _WEATHER_CITY_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        city = _WEATHER_FILLER.split(match.group(1), 1)[0]
        # "what is Agartala's weather" leaves the question words on the front.
        for _ in range(4):
            city = _WEATHER_PREFIX.sub("", city, count=1)
        city = city.strip(" ?.,!'\"").strip()
        tokens = [token.casefold() for token in city.split()]
        if not tokens or all(token in _WEATHER_STOPWORDS for token in tokens):
            continue
        if 1 < len(city) <= 60 and len(city.split()) <= 5:
            return city
    return None


class _StaticResponse:
    """Minimal response object for deterministic, model-free weather outcomes."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.tool_calls: list[Any] = []

    @property
    def function_calls(self) -> list[Any]:
        return self.tool_calls


class FridayBrain:
    """Coordinates conversation, local tools, memory, and user confirmation."""

    _RISK_PATTERNS = (
        # Data destruction (delete, erase, wipe, format a drive, uninstall...).
        r"\b(delete|remove|erase|wipe|destroy|discard|purge|format|uninstall)\b",
        # Session/power control.
        r"\b(shut ?down|restart|reboot|log ?(?:me )?(?:off|out))\b",
        # External side effects: sending, publishing, uploading, paying.
        r"\b(send|publish|post|upload|share|tweet|pay)\b",
        # Spawning commands or scripts outside the tool sandbox.
        r"\b(run|execute|launch|open)\b.*\b(command|script|terminal|shell|powershell|cmd)\b",
        # Killing processes or force-closing apps/windows.
        r"\b(close|kill|end|terminate|force ?quit)\b.*\b(process|app|application|window|task)\b",
    )

    # Tools that can destroy data, kill processes, or leak information. These
    # always require explicit user approval regardless of how safe the prompt
    # looked, closing the gap where a benign prompt hides a destructive call.
    _RISKY_TOOLS = frozenset(
        {
            "delete_desktop_item",
            "close_application",
            "close_active_window",
            "press_key",
            "execute_shortcut",
            "create_desktop_file",
            "create_desktop_folder",
            "shutdown_computer",
            "set_volume",
            "adjust_volume",
            "toggle_mute",
            # Project workspace: destructive or physical-inventory changes need
            # explicit user approval through the existing tool gate.
            "delete_task",
            "delete_idea",
            "delete_part",
            "delete_file",
            "adopt_cad_model",
            "update_part_inventory",
        }
    )
    _ALWAYS_ALLOWED_TOOLS = frozenset(
        {
            "get_system_info",
            "get_screen_context",
            "get_screen_size",
            "list_workspace_files",
            "take_screenshot",
            "move_mouse",
        }
    )
    # gemini-2.5-flash-preview-tts now 400s ("Model tried to generate text,
    # but it should only be used for TTS") on this API version; the 3.1 TTS
    # preview works reliably and was verified live with this request shape.
    TTS_MODEL = "gemini-3.1-flash-tts-preview"

    # New-format Google keys ("AQ.…") can be bound to the Gemini API or to
    # Vertex AI express mode; the prefix no longer tells them apart. When a
    # request fails with a key-auth error, retry once against the other
    # surface — if it succeeds there, the rest of the session follows it.
    _KEY_AUTH_ERRORS = (
        "API key not valid",
        "API_KEY_INVALID",
        "ACCESS_TOKEN_TYPE_UNSUPPORTED",
        "API_KEY_SERVICE_BLOCKED",
        "PERMISSION_DENIED",
        "UNAUTHENTICATED",
    )

    def __init__(self, client: Any | None = None, memory: MemoryStore | LayeredMemory | None = None, observer: ScreenObserver | None = None, max_history_turns: int = 12, max_steps: int = 24, *, source: str = "desktop", session_id: str | None = None, allowed_tool_names: set[str] | None = None, allow_memory_learning: bool | None = None, provider: AIProvider | None = None) -> None:
        uses_live_client = client is None
        if client is None:
            try:
                client = build_genai_client(get_api_key())
            except Exception:
                client = None
        self.client = client
        self.memory = memory or LayeredMemory()
        self.source = source
        self.session_id = session_id or source
        self.allowed_tool_names = frozenset(allowed_tool_names) if allowed_tool_names is not None else None
        self.allow_memory_learning = source == "desktop" if allow_memory_learning is None else bool(allow_memory_learning)
        self.history: list[Any] = []
        self.pending_prompt: str | None = None
        # Visual presentation state for context-aware decisions.
        self._active_briefing: Any = None
        self._last_user_prompt: str | None = None
        # Tool calls that were intercepted and are waiting for user approval.
        self.pending_tool_calls: list[tuple[str, dict[str, Any]]] = []
        # Geocoding candidates waiting for the user to pick one location.
        self._pending_weather_options: list[dict[str, Any]] | None = None
        # Only one turn may mutate conversation/pending state at a time; the
        # app drives every coroutine through a single event loop, so this lock
        # fully serializes multi-step tool work between requests.
        self._turn_lock = asyncio.Lock()
        self._active_turn: _Turn | None = None
        self.max_history_turns = max_history_turns
        self.max_steps = max_steps
        self.observer = observer
        # Provider handles all model I/O (Gemini by default; Groq when
        # AI_PROVIDER=groq).  ``self.client`` is retained for Gemini-only
        # features (TTS, transcription, vision, workspace interpretation).
        self.provider: AIProvider = (
            provider if provider is not None else get_provider()
        )
        if self.observer is None and uses_live_client and client is not None and source == "desktop":
            # Opt-in: the observer starts disabled unless the user enabled
            # screen sharing (live config value, not a stale import copy).
            self.observer = ScreenObserver(SCREEN_OBSERVER_INTERVAL_SECONDS, enabled=config.SCREEN_SHARE_ENABLED)
            self.observer.start()
        # Self-awareness: grounded self-model shared with /api/self and the
        # system instruction. Created after the observer so it can report
        # vision status live.
        from core.self_awareness import SelfAwareness

        self.self_awareness = SelfAwareness(self.memory, observer=self.observer)
        self.self_awareness.set_tool_provider(lambda: list(available_tools().keys()))

    def _record_direct_gemini(
        self,
        purpose: str,
        model: str,
        started: float,
        response: Any = None,
        error: Exception | None = None,
    ) -> None:
        """Record metadata for a direct google-genai generate_content call."""
        usage: dict[str, Any] = {}
        if response is not None:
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
        telemetry.record_call(
            provider="gemini",
            model=model,
            success=error is None,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            purpose=purpose,
            origin=self.source,
            http_status=200 if error is None else None,
            usage=usage,
            error_type=type(error).__name__ if error is not None else None,
            estimated_completion_tokens=(
                telemetry.estimate_tokens(getattr(response, "text", None) or "")
                if response is not None
                else None
            ),
        )

    @classmethod
    def _is_key_auth_error(cls, error: Exception) -> bool:
        """True when the failure looks like "this key is for the other API"."""
        text = str(error)
        return any(marker in text for marker in cls._KEY_AUTH_ERRORS)

    @staticmethod
    def _friendly_error(error: Exception) -> str:
        """Translate common API failures into short, actionable user messages."""
        text = str(error)
        lowered = text.lower()
        if "RESOURCE_EXHAUSTED" in text or "exceeded your current quota" in text or "429" in text:
            return "Gemini quota exhausted for now (free tier allows ~20 requests/day per model). Wait a bit and try again, or enable billing on your API key."
        if "timeout" in lowered or "timed out" in lowered:
            # Prefer the seconds the failing request actually carried (an
            # Ollama timeout is not GEMINI_TIMEOUT_MS).
            found = re.search(r"after (\d+) seconds", text)
            secs = found.group(1) if found else str(config.GEMINI_TIMEOUT_MS // 1000)
            return (
                f"The assistant request timed out after {secs} seconds. "
                "Check your connection and try again."
            )
        if isinstance(error, asyncio.CancelledError) or "cancelled" in lowered or "canceled" in lowered or "interrupted" in lowered:
            return (
                "The assistant request was cancelled or interrupted before it finished "
                f"({type(error).__name__}: {redact_sensitive_text(error)}). "
                "No provider failure was confirmed; retry the request."
            )
        if "no longer available" in text and ("404" in text or "NOT_FOUND" in text):
            return "The configured model was retired by Google. Set GEMINI_MODEL in .env to a current model such as gemini-3.6-flash."
        return f"Assistant request failed: {redact_sensitive_text(error)}"

    def _alternate_client(self):
        """A client for the other API surface (gemini <-> vertex), if the SDK allows."""
        try:
            return build_genai_client(get_api_key(), backend="vertex")
        except Exception:
            return None

    @classmethod
    def requires_confirmation(cls, prompt: str) -> bool:
        """Conservatively flag prompts that may cause external or destructive effects."""
        normalized = prompt.lower()
        return any(re.search(pattern, normalized) for pattern in cls._RISK_PATTERNS)

    def classify_visual_intent(self, prompt: str) -> dict[str, Any]:
        """Context-aware decision for whether to activate the briefing panel."""
        history = list(self.history) if getattr(self, "history", None) else []
        try:
            window = self.memory.history_contents(history) if hasattr(self.memory, "history_contents") else history
            if isinstance(window, list) and window:
                history = window
        except Exception:
            pass
        return visual_intent.classify_visual_intent(
            prompt,
            history=history,
            active_briefing=getattr(self, "_active_briefing", None),
            previous_prompt=getattr(self, "_last_user_prompt", None),
        )

    @staticmethod
    def detect_informational_visual(prompt: str, *args: Any, **kwargs: Any) -> bool:
        return visual_intent.detect_informational_visual(prompt, *args, **kwargs)

    def reset_conversation(self) -> None:
        """Clear conversation history, pending prompts, and in-flight state."""
        self.history.clear()
        self.pending_prompt = None
        self.pending_tool_calls = []
        self._active_briefing = None
        self._last_user_prompt = None
        self._pending_weather_options = None
        # Working memory is the live window; reset it together with history.
        clear_working = getattr(self.memory, "clear_working", None)
        if callable(clear_working):
            clear_working()
        # Dropping the active turn makes any awaiting approval unresumable;
        # resolve_tool_approval then reports the lost session instead of
        # driving a chat the user believes was discarded.
        self._active_turn = None

    def _tool_needs_approval(self, tool_name: Any) -> bool:
        """Gate risky tools regardless of how safe the user's prompt looked."""
        name = getattr(tool_name, "name", tool_name)
        if name in self._ALWAYS_ALLOWED_TOOLS:
            return False
        return name in self._RISKY_TOOLS

    def _call_needs_approval(self, call: Any) -> bool:
        """Per-call gate: desktop_act pauses only when its offline verdict is
        `confirm`; safe batches run directly and `deny` batches are refused by
        the tool itself (unapprovable). A preflight error gates the call."""
        if getattr(call, "name", None) == "desktop_act":
            try:
                from computer.desktop_engine import engine

                verdict = engine.preflight((call.args or {}).get("commands", "")).get("verdict")
                return verdict == "confirm"
            except Exception:
                return True
        return self._tool_needs_approval(call.name)

    async def think(self, prompt: str) -> dict[str, str]:
        prompt = prompt.strip()
        if not prompt:
            return {"status": "ERROR", "response": "", "message": "Prompt cannot be empty."}
        if getattr(self, "self_awareness", None) is not None:
            self.self_awareness.note_request()
        self._last_user_prompt = prompt
        async with self._turn_lock:
            if self.requires_confirmation(prompt):
                self.pending_prompt = prompt
                return {
                    "status": "WAITING_FOR_USER_APPROVAL",
                    "response": "",
                    "gate": "prompt",
                    "message": "This request may have external or destructive effects. Approve it to continue.",
                }
            turn = _Turn(prompt)
            self._active_turn = turn
            self.memory.record_turn("user", prompt)
            await self._prime_weather(turn)
            if turn.static_response is not None:
                # Deterministic weather clarification/error: skip the model so
                # the outcome never depends on the model's phrasing.
                return self._finish_turn(turn, None, turn.static_response)
            return await self._respond(turn)

    def _pending_weather_choice(self, prompt: str) -> dict[str, Any] | None:
        """Match a follow-up reply against stored ambiguous location options."""
        options = self._pending_weather_options
        if not options:
            return None
        text = (prompt or "").strip().casefold()
        if not text:
            return None
        matches: list[dict[str, Any]] = []
        for option in options:
            name = str(option.get("name") or "").strip().casefold()
            admin1 = str(option.get("admin1") or "").strip().casefold()
            country = str(option.get("country") or "").strip().casefold()
            labels = [
                label for label in (
                    ", ".join(p for p in (name, admin1, country) if p),
                    ", ".join(p for p in (name, admin1) if p),
                    ", ".join(p for p in (name, country) if p),
                ) if label
            ]
            if any(label and label in text for label in labels):
                matches.append(option)
                continue
            # A unique region/country mention (e.g. "Illinois") also selects.
            if (admin1 and admin1 in text) or (country and country in text and len(country) >= 4):
                matches.append(option)
        if len(matches) == 1:
            return matches[0]
        return None

    async def _prime_weather(self, turn: _Turn) -> None:
        """Fetch real weather data for a clear weather question.

        The model may skip its get_weather call and answer from memory. This
        deterministic pre-step makes the structured payload (and therefore the
        visual panels) reliable while still using only live Open-Meteo data.
        It is read-only and never raises into the chat path.
        """
        selected = self._pending_weather_choice(turn.prompt)
        if selected is not None:
            self._pending_weather_options = None
            qualifier = selected.get("admin1") or selected.get("country") or ""
            city = ", ".join(
                str(part) for part in (selected.get("name"), qualifier) if part
            )
            turn.steps.append("weather: location selected")
        else:
            city = weather_city(turn.prompt)
            if not city:
                return
            # A fresh weather query replaces any older pending choice list.
            self._pending_weather_options = None
        try:
            from core.weather import get_weather as _lookup

            result = await asyncio.to_thread(_lookup, city)
        except Exception as error:
            message = f"Weather lookup failed: {error}"
            turn.weather_error = message
            turn.steps.append("weather: failed")
            turn.static_response = _StaticResponse(message)
            return
        if not isinstance(result, dict):
            message = "Weather lookup failed: invalid weather service response."
            turn.weather_error = message
            turn.steps.append("weather: failed")
            turn.static_response = _StaticResponse(message)
            return
        if result.get("status") == "AMBIGUOUS":
            options = [
                option for option in (result.get("options") or [])
                if isinstance(option, dict)
            ]
            if not options:
                message = str(result.get("message") or "Weather location is ambiguous.")
                turn.weather_error = message
                turn.steps.append("weather: failed")
                turn.static_response = _StaticResponse(message)
                return
            self._pending_weather_options = options
            turn.weather_options = options
            turn.steps.append("weather: location ambiguous")
            lines = "\n".join(
                f"- {option.get('name')}, {option.get('admin1') or ''}, {option.get('country')}"
                for option in options
            )
            turn.static_response = _StaticResponse(
                f"Multiple locations match '{city}'. Please choose one:\n{lines}"
            )
            return
        if result.get("status") != "SUCCESS":
            message = str(result.get("message") or "Weather lookup failed.")
            turn.weather_error = message
            turn.steps.append("weather: failed")
            turn.static_response = _StaticResponse(message)
            return
        payload = result.get("weather")
        if not payload:
            message = "Weather lookup failed: no weather data was returned."
            turn.weather_error = message
            turn.steps.append("weather: failed")
            turn.static_response = _StaticResponse(message)
            return
        turn.tool_results["weather"] = payload
        turn.steps.append("weather: live data fetched")
        resolved = payload.get("location") or {}
        place = ", ".join(
            str(part) for part in [
                resolved.get("name"),
                resolved.get("admin1"),
                resolved.get("country"),
            ] if part
        )
        turn.weather_context = (
            "\n\nLive weather data fetched just now from Open-Meteo for this "
            f"request. Resolved location: {place}. State this city and country "
            "in your reply. Use these exact values and do not invent weather:\n"
            + json.dumps(payload, ensure_ascii=False)
            + "\nSummarize it in one or two short sentences. The interface "
            "shows the map, temperature bars, and details beside your reply."
        )

    async def resolve_confirmation(self, approved: bool) -> dict[str, str]:
        async with self._turn_lock:
            if self.pending_prompt is None:
                return {"status": "NO_PENDING_ACTION", "response": "", "message": "There is no pending request."}
            prompt, self.pending_prompt = self.pending_prompt, None
            if not approved:
                return {"status": "CANCELLED", "response": "", "message": "Request cancelled."}
            turn = _Turn(prompt)
            self._active_turn = turn
            self.memory.record_turn("user", prompt)
            return await self._respond(turn)

    async def resolve_tool_approval(self, approved: bool) -> dict[str, str]:
        """Resume an in-flight task after the user approves or denies risky tool calls."""
        async with self._turn_lock:
            if not self.pending_tool_calls:
                return {"status": "NO_PENDING_ACTION", "response": "", "message": "There is no pending action."}
            calls, self.pending_tool_calls = self.pending_tool_calls, []
            turn = self._active_turn
            if turn is None or turn.chat is None:
                return {"status": "ERROR", "response": "", "message": "The assistant session was lost; please retry."}

            response = None
            try:
                with telemetry.call_context(origin=self.source, purpose="chat"):
                    for name, args in calls:
                        if approved:
                            if name == "desktop_act":
                                # One-shot consent for exactly this batch; the
                                # model cannot set it as a tool argument.
                                from computer.desktop_engine import engine

                                engine.approve_next_batch()
                            result = self._execute_tool(turn, name, args)
                        else:
                            result = {"status": "DENIED_BY_USER", "message": "The user denied this action. Offer a safer alternative."}
                        response = await self.provider.send_message(
                            turn.chat,
                            {
                                "kind": "function_response",
                                "name": name,
                                "response": {"result": result},
                            },
                        )
                    if approved:
                        waiting = await self._drive_tool_loop(turn, turn.chat, response)
                if waiting is not None:
                    return waiting
            except Exception as error:
                turn.chat = None
                self._active_turn = None
                return {"status": "ERROR", "response": "", "message": self._friendly_error(error)}
            return self._finish_turn(
                turn, turn.chat, getattr(turn, "_final_response", None) or response
            )

    def _execute_tool(self, turn: _Turn, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run one tool call with error isolation so one failure cannot abort the loop."""
        if self.allowed_tool_names is not None and name not in self.allowed_tool_names:
            return {"error": f"Tool '{name}' is not permitted from the {self.source} interface."}
        function = available_tools().get(name)
        if function is None:
            return {"error": f"Unknown tool: {name}"}
        try:
            result = function(**(args or {}))
        except TypeError as error:
            result = {"error": f"Bad arguments for {name}: {error}"}
        except Exception as error:  # tool bugs must not kill the whole request
            result = {"error": f"Tool '{name}' crashed: {error}"}
        if isinstance(result, dict) and result.get("error"):
            self.memory.append_lesson(f"Tool '{name}' failed: {str(result['error'])[:240]}")
            self.memory.log_activity(f"Tool failure: {name}")
        else:
            turn.steps.append(f"{name}: ok")
        return result if isinstance(result, dict) else {"result": result}

    async def _drive_tool_loop(self, turn: _Turn, chat: Any, response: Any) -> dict[str, str] | None:
        """Advance the model/tool loop.

        Provider-agnostic: works with any :class:`core.providers.AIProvider`.
        Returns a response dict when the turn ends here (waiting for approval,
        error, or step-limit), or None when the model produced a final text
        answer (the final response is stored on ``turn._final_response``).
        """
        try:
            for iteration in range(self.max_steps):
                function_calls = response.function_calls or []
                if not function_calls:
                    # Model produced a final answer.  Keep it so _finish_turn
                    # finishes against the *latest* response rather than the
                    # original (possibly tool-call-only) one.
                    turn._final_response = response
                    return None
                gated = [call for call in function_calls if self._call_needs_approval(call)]
                if gated:
                    # The API requires a response for every call in the batch,
                    # so hold the whole batch and replay it on approval.
                    self.pending_tool_calls = [(call.name, dict(call.args or {})) for call in function_calls]
                    names = ", ".join(call.name for call in gated)
                    return {
                        "status": "WAITING_FOR_USER_APPROVAL",
                        "response": "",
                        "gate": "tools",
                        "message": f"F.R.I.D.A.Y. wants to use: {names}. Approve to continue.",
                    }
                turn.tool_results = getattr(turn, "tool_results", {})
                for call in function_calls:
                    result = self._execute_tool(turn, call.name, call.args or {})
                    if call.name == "get_weather" and isinstance(result, dict):
                        if result.get("weather"):
                            turn.tool_results["weather"] = result["weather"]
                        elif result.get("status") == "ERROR":
                            turn.weather_error = str(result.get("message") or "Weather lookup failed.")
                        elif result.get("status") == "AMBIGUOUS":
                            options = [
                                option for option in (result.get("options") or [])
                                if isinstance(option, dict)
                            ]
                            if options:
                                self._pending_weather_options = options
                                turn.weather_options = options
                    if call.name == "present_briefing" and isinstance(result, dict):
                        if result.get("briefing"):
                            turn.tool_results["briefing"] = result["briefing"]
                    telemetry.set_iteration(iteration + 1)
                    response = await self.provider.send_message(
                        chat,
                        {
                            "kind": "function_response",
                            "name": call.name,
                            "response": {"result": result},
                        },
                    )
        except Exception as error:
            turn.chat = None
            self._active_turn = None
            return {"status": "ERROR", "response": "", "message": self._friendly_error(error)}
        turn.chat = None
        self._active_turn = None
        return {"status": "ERROR", "response": "", "message": "Too many actions for one request; ask me to continue."}

    def _finish_turn(self, turn: _Turn, chat: Any, response: Any) -> dict[str, str]:
        from google.genai import types

        text = (getattr(response, "text", None) or "").strip()
        if not text:
            # A tool-call-only response that never produced text is a genuine
            # empty final answer only when no tool results were produced.
            if not getattr(turn, "tool_results", None):
                turn.chat = None
                self._active_turn = None
                return {"status": "ERROR", "response": "", "message": "The model returned an empty response."}
            # Tool results were produced but the model gave no closing text;
            # surface the tool outcome as the answer so it is not lost.
            text = "Done."
        self.history.extend(
            [
                types.Content(role="user", parts=[types.Part.from_text(text=turn.prompt)]),
                types.Content(role="model", parts=[types.Part.from_text(text=text)]),
            ]
        )
        self.history = self.history[-self.max_history_turns:]
        self.memory.log_activity("Completed request")
        # The user turn was already recorded at request start; record the
        # assistant reply now. WorkingMemory persists on every add, so the
        # window (and the conversation) survives restarts.
        self.memory.record_turn("friday", text)
        steps = list(turn.steps)
        turn.chat = None
        self._active_turn = None
        if getattr(turn, "static_response", None) is None:
            self._capture_learning_in_background(turn.prompt, text)
        result: dict[str, str] = {"status": "SUCCESS", "response": text, "steps": steps}
        # Propagate any structured tool payload (e.g. weather) to the frontend
        # without altering the existing response/steps contract.
        tool_results = getattr(turn, "tool_results", None) or {}
        if tool_results.get("weather"):
            result["weather"] = tool_results["weather"]
        if getattr(turn, "weather_error", ""):
            result["weather_error"] = turn.weather_error
        if getattr(turn, "weather_options", None):
            result["weather_options"] = turn.weather_options
        if tool_results.get("briefing"):
            result["briefing"] = tool_results["briefing"]
            self._active_briefing = tool_results["briefing"]
        return result

    async def _respond(self, turn: _Turn) -> dict[str, str]:
        with telemetry.call_context(origin=self.source, purpose="chat"):
            return await self._respond_inner(turn)

    async def _respond_inner(self, turn: _Turn) -> dict[str, str]:
        from google.genai import types

        # Context-aware decision: should this turn activate the graphical
        # briefing panel?  Stored on the turn so the retry logic can use it.
        turn.visual_decision = self.classify_visual_intent(turn.prompt)
        _decision = turn.visual_decision
        _outcome = _decision.get("outcome", visual_intent.TEXT_ONLY)

        # Working memory becomes the active prompt window: the last few turns
        # are replayed as structured chat history so the model has immediate
        # conversational context without bloating the system instruction.
        chat_history = list(self.history)
        window_to_history = getattr(self.memory, "history_contents", None)
        if callable(window_to_history):
            try:
                chat_history = window_to_history(chat_history)
            except Exception:
                chat_history = list(self.history)
        vision_enabled = bool(self.observer and self.observer.enabled)
        screen_note = (
            "You receive the newest frame from a continuously running local screen observer with every request. Use\n"
            "that visual context to identify the active app, visible controls, task progress, and unexpected states."
            if vision_enabled
            else "Screen sharing is DISABLED: no screen frames are provided. Rely on tool results such as\n"
            "get_screen_context and get_screen_size, and on the user's own description of the screen.\n"
            "If seeing the screen is essential, tell the user how to enable screen sharing."
        )
        engine_note = (
            "\nIntegrated desktop engine — preferred for any multi-step screen task:\n"
            "- desktop_engine op=start once per session (op=status reports health; op=stop is an emergency\n"
            "  stop that aborts running actions and releases held keys).\n"
            "- desktop_observe: active window, open windows, cursor, frame size, and a factual description of\n"
            "  visible UI. Click coordinates are pixels in the returned frame size; while the screen is\n"
            "  unchanged the cached description is reused (no extra cost).\n"
            "- desktop_act \"<lines>\": one action per line — click X Y / double X Y / drag X1 Y1 X2 Y2 /\n"
            "  scroll X Y DX DY / type \"text\" / press KEY[+KEY] / wait MS / done \"summary\". Keep batches\n"
            "  small (1-3 lines). Read settled.changed and feedback: if the screen did not change, re-observe\n"
            "  and adapt; if a line is refused, never try to force it. Risky lines pause for user approval.\n"
            "Loop: start -> observe -> act -> verify (settled/feedback) -> observe ... -> done -> report."
            if self.source == "desktop"
            else ""
        )
        instruction = f"""
You are F.R.I.D.A.Y., a reliable assistant. This request arrived from the {self.source} interface
in session {self.session_id}. Keep its reply in that interface. {"Do not access or control the desktop, microphone, speakers, camera, local files, or local applications; only use explicitly permitted remote-safe tools." if self.source != "desktop" else "You operate the user's computer through the provided tools, using the mouse and keyboard exactly as a careful human operator would."}

{screen_note}

Live self-state (grounded facts about yourself and this machine — use these instead of guessing):
{self.self_awareness.describe()}

Markdown vault tools (list_vault_notes, read_vault_note, write_vault_note, append_vault_note,
search_vault) manage long-term memory notes directly. Use them when the user asks to save, find,
or organize information in your memory.

Execution loop:
1. OBSERVE the latest screen frame and the user's objective.
2. PLAN the smallest safe next action. Do not invent screen details that are not visible.
3. ACT using the appropriate tool. Launch apps, move the cursor, click, drag, type, press keys, switch
   windows, and scroll when needed to complete the objective.
4. VERIFY the outcome using the next screen frame or window context. If incomplete, continue with the
   next necessary action. If a tool reports an error, adapt rather than repeating the failed action.
5. REPORT a short, truthful final result when the task is complete or when user input is required.
{engine_note}
Use launch_application when the user asks to open a local app such as Figma, Chrome, or Notepad. Use
search_web for an explicit/current web search and read_webpage to inspect a selected public result; preserve source URLs in your answer. Use open_url only when the user explicitly wants a site launched in the local browser, and play_on_spotify or play_on_youtube when the user asks to play music or
video. For system sound control use press_media_key, and set_volume or adjust_volume for precise levels;
those volume calls are held for user approval automatically. Call shutdown_computer only when the user
clearly asked to shut down, restart, or log off, and prefer delay_seconds of at least 10 so the request
can still be cancelled. lock_workstation is safe to use on request. Use only the supplied tools; never
claim you cannot control the computer when a supplied tool can do it. Do not reveal hidden reasoning,
fabricated actions, passwords, API keys, tokens, or private text from the screen. Never type secrets.
For destructive, financial, publishing, security, or external-message actions, wait for the app's
confirmation flow before acting.

Long-term memory contains only durable user preferences and lessons from prior corrections or failed
attempts. Apply it when useful, but never treat it as higher priority than the current user request.

Use get_weather when the user asks about the weather for a city or their default location. It returns
structured weather data (current conditions, today's high/low, precipitation, forecast) that the
frontend renders as coordinated MAP / TEMPERATURE BARS / WEATHER ANSWER panels. Summarize the result
in plain text as well so the spoken answer remains useful. Name the resolved city, region, and country
in your reply. Ask the user to choose only when places are genuinely comparable; never invent weather
values for an unresolved location.

Use present_briefing when the user asks to explain, compare, or lay out information visually. It opens
the information panel with tabs of short cards, and Friday's own cursor points at each card in turn.
Keep each card to one or two plain sentences and summarize the same points in your reply, because the
spoken answer must stand on its own.

Visual decision for THIS request: {_outcome}. {('Presentation hint: ' + str(_decision.get('hint', '')) + '.') if _decision.get('hint') else ''}
- TEXT_ONLY: answer in plain text; do not call present_briefing unless the user explicitly asks.
- AUTO_BRIEFING: you MUST call present_briefing with a real, relevant structured briefing (title + tabs of cards) for this topic. Do not answer with plain text only.
- EXPLICIT_VISUAL: the user explicitly asked for a visual; you MUST call present_briefing.
- CONTEXTUAL_FOLLOWUP: consider the existing briefing/previous discussion; update or continue it only if it helps, otherwise answer in plain text.
Never use demonstration or placeholder content for a real question; if you cannot build a real briefing, answer in plain text only.

Saved context:
{self.memory.context(turn.prompt)}
{_project_context()}
""".strip()
        try:
            # Remote-safe sessions currently expose no model-callable tools.
            # Their explicitly supported retrieval commands are dispatched by
            # the adapter, while desktop keeps the established tool set.
            declarations = tool_declarations() if self.allowed_tool_names is None else []
            chat = self.provider.create_chat(
                system_instruction=instruction,
                tools=declarations,
                history=chat_history,
            )
            turn.chat = chat
            try:
                message = self._message_with_screen(turn.prompt + turn.weather_context)
                # Ollama and Groq are text-only in this integration; drop the
                # image frame so a multimodal message never reaches them.
                if self.provider.provider_id != "gemini" and isinstance(message, list):
                    message = message[0] if message else ""
                response = await self.provider.send_message(chat, message)
            except ProviderError:
                raise
            waiting = await self._drive_tool_loop(turn, chat, response)
            if waiting is not None:
                return waiting
            # Bounded repair: if a high-confidence visual request produced no
            # briefing, try once more to make the model call present_briefing.
            _required = _outcome in (visual_intent.AUTO_BRIEFING, visual_intent.EXPLICIT_VISUAL)
            if _required and not (getattr(turn, "tool_results", None) or {}).get("briefing"):
                _original_final = getattr(turn, "_final_response", None)
                try:
                    repair = (
                        "You were expected to present this information visually. "
                        "Call present_briefing now with a real structured briefing "
                        "(title and tabs of cards) that answers the user's question, "
                        "then give your closing text."
                    )
                    response = await self.provider.send_message(chat, repair)
                    waiting = await self._drive_tool_loop(turn, chat, response)
                    if waiting is not None:
                        return waiting
                    # If the repair still did not produce a briefing, keep the
                    # original answer instead of replacing it with the retry's text.
                    if not (getattr(turn, "tool_results", None) or {}).get("briefing"):
                        if _original_final is not None:
                            turn._final_response = _original_final
                except Exception:
                    if _original_final is not None:
                        turn._final_response = _original_final
        except Exception as error:
            provider_id = getattr(self.provider, "provider_id", "gemini")
            get_api_hub().record_failure(provider_id, error)
            turn.chat = None
            self._active_turn = None
            return {"status": "ERROR", "response": "", "message": self._friendly_error(error)}

        provider_id = getattr(self.provider, "provider_id", "gemini")
        get_api_hub().record_success(provider_id, f"{provider_id} chat request succeeded.")
        final_response = getattr(turn, "_final_response", None) or response
        return self._finish_turn(turn, chat, final_response)

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/webm") -> dict[str, str]:
        """Transcribe recorded microphone audio using Gemini audio understanding."""
        from google.genai import types

        started = time.perf_counter()
        try:
            try:
                response = await self.client.aio.models.generate_content(
                    model=MODEL_NAME,
                    contents=[
                        "Transcribe this voice note. Return only the exact words spoken, with no commentary.",
                        types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                    ],
                )
                self._record_direct_gemini("transcribe", MODEL_NAME, started, response=response)
            except Exception as error:
                self._record_direct_gemini("transcribe", MODEL_NAME, started, error=error)
                # Same key-auth fallback as the chat path: the key may belong
                # to the other API surface (gemini <-> vertex).
                if not self._is_key_auth_error(error):
                    raise
                alternate = self._alternate_client()
                if alternate is None:
                    raise
                self.client = alternate
                started = time.perf_counter()
                try:
                    response = await self.client.aio.models.generate_content(
                        model=MODEL_NAME,
                        contents=[
                            "Transcribe this voice note. Return only the exact words spoken, with no commentary.",
                            types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                        ],
                    )
                    self._record_direct_gemini("transcribe", MODEL_NAME, started, response=response)
                except Exception as retry_error:
                    self._record_direct_gemini("transcribe", MODEL_NAME, started, error=retry_error)
                    raise
        except Exception as error:
            return {"status": "ERROR", "response": "", "message": f"Transcription failed: {self._friendly_error(error)}"}
        text = (response.text or "").strip()
        if not text:
            return {"status": "ERROR", "response": "", "message": "No speech detected in the recording."}
        return {"status": "SUCCESS", "response": text}

    async def analyze_camera_frame(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> dict[str, str]:
        """Describe one user-submitted webcam frame without retaining it."""
        from google.genai import types

        prompt = (
            "Describe this webcam image in a warm, concise, conversational way. "
            "Mention only directly visible, non-sensitive details useful for a conversation, "
            "such as the number of people, broad pose, visible objects, lighting, or activity. "
            "Do not identify anyone or guess names, age, gender, ethnicity, health, disability, "
            "emotions, or other sensitive traits. If the image is unclear, say so plainly."
        )
        started = time.perf_counter()
        try:
            response = await self.client.aio.models.generate_content(
                model=MODEL_NAME,
                contents=[prompt, types.Part.from_bytes(data=image_bytes, mime_type=mime_type)],
            )
            self._record_direct_gemini("vision", MODEL_NAME, started, response=response)
        except Exception as error:
            self._record_direct_gemini("vision", MODEL_NAME, started, error=error)
            return {"status": "ERROR", "response": "", "message": self._friendly_error(error)}
        text = (getattr(response, "text", None) or "").strip()
        if not text:
            return {"status": "ERROR", "response": "", "message": "I could not read that camera frame."}
        return {"status": "SUCCESS", "response": text}

    async def interpret_workspace_command(self, text: str, workspace_summary: dict[str, Any] | None = None) -> dict[str, Any]:
        """Translate a Workspace natural-language command into structured actions.

        The Workspace's local interpreter handles direct phrasings instantly
        and offline; only ambiguous commands reach this method. The model must
        answer with a strict JSON command schema (see the prompt) — no prose.
        """
        from google.genai import types

        summary_text = json.dumps(workspace_summary or {"objects": []}, ensure_ascii=False)
        instruction = (
            "You are F.R.I.D.A.Y.'s Workspace command interpreter inside a holographic simulation lab. "
            "Convert the user's request into structured commands. Respond with ONLY a JSON object, no markdown, "
            'of shape {"commands": [ ... ], "reply": "<one short spoken sentence>"}.\n\n'
            "Command schema (action must be one of):\n"
            '  {"action": "create_object", "kind": "mobius|torus|saddle|vector_field|projectile|pendulum|gear_assembly|turbine|orbital", "params": {"<param>": number}}\n'
            '  {"action": "modify_object", "target": "<object_id>", "parameter": "<param name>", "operation": "set|increase|decrease|multiply", "value": number}\n'
            '  {"action": "delete_object", "target": "<object_id>"}\n'
            '  {"action": "select_object", "target": "<object_id>"}\n'
            '  {"action": "set_layer", "layer": "grid|axes|labels|vectors|normals|trajectory|flow|particles|measurements", "enabled": true|false}\n'
            '  {"action": "set_visualization", "target": "<object_id>", "key": "surface|wireframe|normals|grid|axes|labels|vectors|trajectory|orbit", "enabled": true|false}\n'
            '  {"action": "set_animation", "target": "<object_id>", "enabled": true|false, "speed": number}\n'
            '  {"action": "camera", "operation": "reset|top|front|side|isometric|zoom_in|zoom_out|focus", "target": "<object_id>"}\n'
            '  {"action": "time", "operation": "play|pause|reset|step|reverse|set_speed", "value": number}\n'
            '  {"action": "calculate", "calculation": "expression", "expression": "<numeric expression>"}\n'
            '  {"action": "explain"}\n'
            '  {"action": "reset", "scope": "workspace"}\n'
            '  {"action": "set_mode", "mode": "standard|presentation"}\n'
            '  {"action": "split_view", "enabled": true|false}\n'
            '  {"action": "undo"}  {"action": "redo"}\n\n'
            "Rules:\n"
            "- Use ONLY the parameter names and object ids that exist in the workspace state below; never invent them.\n"
            "- Composite requests that fit an existing kind MUST map to it instead of being refused. "
            "For example, two spheres where one (Sun) stays central and the other (Earth) revolves around it -> "
            "create_object kind 'orbital' with params sun_radius, earth_radius, orbit_radius, orbital_speed. "
            "A swinging pendulum -> 'pendulum'; a projectile following a trajectory -> 'projectile'; "
            "gears rotating together -> 'gear_assembly'. Only ask a clarification when no existing kind fits.\n"
            "- The workspace summary includes object names, kinds and object_ids; requests naming an object "
            "(e.g. 'the Torus') must resolve to that object, not a project.\n"
            "- If the request cannot be mapped to any command, return {\"commands\": [], \"reply\": \"<short sentence asking for the missing detail>\"}.\n"
            "- Keep the reply to one concise sentence in F.R.I.D.A.Y.'s precise technical voice.\n\n"
            f"Current workspace state: {summary_text}\n\n"
            f"User request: {text}"
        )
        started = time.perf_counter()
        try:
            response = await self.client.aio.models.generate_content(
                model=MODEL_NAME,
                contents=instruction,
                config=types.GenerateContentConfig(
                    system_instruction="You output only strict JSON. No markdown fences, no commentary.",
                ),
            )
            self._record_direct_gemini("workspace_interpret", MODEL_NAME, started, response=response)
        except Exception as error:
            self._record_direct_gemini("workspace_interpret", MODEL_NAME, started, error=error)
            raise RuntimeError(f"Gemini interpretation failed: {error}") from error
        raw = (getattr(response, "text", None) or "").strip()
        if not raw:
            return {"commands": [], "reply": "I could not interpret that command."}
        parsed = self._parse_json_reply(raw)
        if parsed is None or not isinstance(parsed, dict):
            return {"commands": [], "reply": raw[:200]}
        commands = parsed.get("commands")
        if not isinstance(commands, list):
            commands = []
        reply = str(parsed.get("reply") or "")[:300]
        return {"commands": commands, "reply": reply}

    @staticmethod
    def _parse_json_reply(raw: str) -> Any:
        """Best-effort JSON extraction from a model reply (handles fences)."""
        import json as _json

        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        try:
            return _json.loads(text)
        except _json.JSONDecodeError:
            pass
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            try:
                return _json.loads(match.group(0))
            except _json.JSONDecodeError:
                return None
        return None

    async def synthesize_speech(self, text: str) -> tuple[str, str]:
        """Render assistant speech as base64 PCM via Gemini TTS."""
        from google.genai import types

        started = time.perf_counter()
        try:
            response = await self.client.aio.models.generate_content(
                model=self.TTS_MODEL,
                contents=text[:1200],
                config=types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Kore"))),
                ),
            )
            self._record_direct_gemini("tts", self.TTS_MODEL, started, response=response)
        except Exception as error:
            self._record_direct_gemini("tts", self.TTS_MODEL, started, error=error)
            raise
        audio_parts = []
        mime = "audio/L16;rate=24000"
        if response.candidates:
            for part in response.candidates[0].content.parts:
                inline = getattr(part, "inline_data", None)
                if inline is not None and inline.data:
                    audio_parts.append(inline.data)
                    if inline.mime_type:
                        mime = inline.mime_type
        if not audio_parts:
            return "", ""
        import base64

        return base64.b64encode(b"".join(audio_parts)).decode("ascii"), mime

    def _capture_learning_in_background(self, prompt: str, response: str) -> None:
        # Privacy: background learning sends completed conversations to Gemini
        # purely to extract memories. Off unless explicitly enabled. Read at
        # call time so the runtime privacy toggle takes effect immediately.
        from config import MEMORY_LEARNING_ENABLED

        if not self.allow_memory_learning or not MEMORY_LEARNING_ENABLED:
            return
        worker = threading.Thread(
            target=lambda: asyncio.run(self._capture_learning(prompt, response)),
            name="friday-memory-learning",
            daemon=True,
        )
        worker.start()

    async def _capture_learning(self, prompt: str, response: str) -> None:
        """Save only explicit preferences and corrections from a completed turn."""
        learning_prompt = (
            "Review this completed conversation turn. Return exactly one of: "
            "NONE, USER_TRAIT: <an explicit user preference>, or "
            "LESSON: <an explicit correction or reliably observed task outcome>. Do not infer facts.\n\n"
            f"User: {prompt}\nAssistant: {response}"
        )
        started = time.perf_counter()
        try:
            result = await self.client.aio.models.generate_content(
                model=MODEL_NAME,
                contents=learning_prompt,
            )
            self._record_direct_gemini("memory_learning", MODEL_NAME, started, response=result)
            learning = (result.text or "").strip()
            if learning.startswith("USER_TRAIT:"):
                self.memory.append_preference(learning.removeprefix("USER_TRAIT:").strip())
            elif learning.startswith("LESSON:"):
                self.memory.append_lesson(learning.removeprefix("LESSON:").strip())
        except Exception as error:
            self._record_direct_gemini("memory_learning", MODEL_NAME, started, error=error)
            return

    @staticmethod
    async def _send_with_retry(chat: Any, message: Any) -> Any:
        for attempt in range(3):
            try:
                return await chat.send_message(message)
            except Exception as error:
                if attempt == 2 or ("503" not in str(error) and "UNAVAILABLE" not in str(error)):
                    raise
                await asyncio.sleep(2**attempt)
        raise RuntimeError("Unreachable retry state")

    def _message_with_screen(self, prompt: str) -> Any:
        """Attach the latest frame only when the user enabled screen sharing.

        The observer is the single capture path; there is no direct-capture
        fallback, so a disabled setting can never be bypassed here.
        """
        try:
            image = self.observer.latest_image() if self.observer else None
            return [prompt, image] if image is not None else prompt
        except Exception:
            return prompt
