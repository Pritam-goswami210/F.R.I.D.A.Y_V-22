"""Guard tests for API request/token usage.

These tests use mocked providers only. No live Gemini or Groq request is made.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import telemetry
from core.brain import FridayBrain
from core.providers import GeminiProvider, GroqProvider, ProviderError, provider_status


class StubMemory:
    def context(self, query=""):
        return ""

    def append_lesson(self, lesson):
        pass

    def log_activity(self, event):
        pass

    def record_turn(self, *a, **k):
        pass

    def clear_working(self):
        pass

    def memory_summary(self):
        return "stub"


class StubObserver:
    enabled = False

    def latest_image(self):
        return None

    def status(self):
        return {"running": False, "enabled": False}


class _Response:
    def __init__(self, text="", calls=()):
        self.text = text
        self.tool_calls = list(calls)
        self.function_calls = self.tool_calls


class _Call:
    def __init__(self, name, args=None):
        self.name = name
        self.args = args or {}


class CountingProvider:
    provider_id = "gemini"
    provider_name = "Counting"

    def __init__(self, responses):
        self._responses = list(responses)
        self.send_calls = 0

    def create_chat(self, *, system_instruction, tools, history):
        return {"history": history}

    async def send_message(self, chat, message):
        self.send_calls += 1
        if self._responses:
            return self._responses.pop(0)
        return _Response(text="final")


def make_brain(provider, max_steps=24):
    brain = FridayBrain(
        client=object(),
        memory=StubMemory(),
        observer=StubObserver(),
        provider=provider,
        max_steps=max_steps,
    )
    brain.self_awareness.describe = lambda: "stub"
    return brain


class BrainApiUsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_submission_makes_one_model_request(self):
        provider = CountingProvider([_Response(text="hello")])
        brain = make_brain(provider)
        result = await brain.think("hello there")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(provider.send_calls, 1)

    async def test_tool_round_adds_one_bounded_request(self):
        provider = CountingProvider(
            [
                _Response(text="", calls=[_Call("get_system_info")]),
                _Response(text="done"),
            ]
        )
        brain = make_brain(provider)
        result = await brain.think("what system is this")
        self.assertEqual(result["status"], "SUCCESS")
        # One initial request plus one follow-up with the tool result.
        self.assertEqual(provider.send_calls, 2)

    async def test_tool_loop_is_bounded(self):
        class AlwaysTool(CountingProvider):
            def create_chat(self, *, system_instruction, tools, history):
                return {}

            async def send_message(self, chat, message):
                self.send_calls += 1
                return _Response(text="", calls=[_Call("get_system_info")])

        provider = AlwaysTool([])
        brain = make_brain(provider, max_steps=3)
        result = await brain.think("loop forever")
        self.assertEqual(result["status"], "ERROR")
        # One initial request plus at most max_steps tool follow-ups.
        self.assertEqual(provider.send_calls, 4)

    async def test_successful_provider_not_called_in_parallel(self):
        first = CountingProvider([_Response(text="answer")])
        brain = make_brain(first)
        await brain.think("simple question")
        self.assertEqual(first.send_calls, 1)
        self.assertEqual(len(first._responses), 0)


class _FakeGeminiChat:
    def __init__(self, error=None):
        self.calls = 0
        self._error = error

    async def send_message(self, message):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return _Response(text="ok")


class ProviderRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_503_retries_are_bounded_to_three(self):
        provider = GeminiProvider(model="gemini-test", timeout_seconds=1)
        chat = _FakeGeminiChat(error=RuntimeError("503 UNAVAILABLE"))
        with patch("core.providers.asyncio.sleep", return_value=None):
            with self.assertRaises(ProviderError):
                await provider.send_message(chat, "hi")
        self.assertEqual(chat.calls, 3)

    async def test_gemini_429_quota_is_not_retried(self):
        provider = GeminiProvider(model="gemini-test", timeout_seconds=1)
        chat = _FakeGeminiChat(error=RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded"))
        with patch("core.providers.asyncio.sleep", return_value=None) as sleep:
            with self.assertRaises(ProviderError):
                await provider.send_message(chat, "hi")
        self.assertEqual(chat.calls, 1)
        sleep.assert_not_called()

    async def test_groq_429_quota_is_not_retried(self):
        provider = GroqProvider(api_key="test-key", model="openai/gpt-oss-20b")
        chat = provider.create_chat(system_instruction="s", tools=[], history=[])
        response = type("R", (), {"status_code": 429, "json": lambda self: {}})()
        with patch.object(provider._session, "post", return_value=response) as post:
            with self.assertRaises(ProviderError):
                await provider.send_message(chat, "hi")
        self.assertEqual(post.call_count, 1)


class ModelCallCountTests(unittest.IsolatedAsyncioTestCase):
    async def test_weather_query_with_primed_data_makes_one_model_call(self):
        payload = {
            "status": "SUCCESS",
            "weather": {
                "visualization": "weather",
                "location": {"name": "Tokyo", "admin1": "Tokyo", "country": "Japan"},
                "current": {"temperature": 20, "condition": "Clear sky"},
                "today": {},
                "unit": "celsius",
            },
        }
        provider = CountingProvider([_Response(text="It is 20C in Tokyo.")])
        brain = make_brain(provider)
        with patch("core.weather.get_weather", return_value=payload):
            result = await brain.think("What is the weather in Tokyo?")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertIn("weather", result)
        self.assertEqual(provider.send_calls, 1)

    async def test_creating_brain_makes_no_model_request(self):
        provider = CountingProvider([])
        make_brain(provider)
        self.assertEqual(provider.send_calls, 0)


class FrontendSubmissionTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parent.parent
        self.app_js = (root / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.visual_js = (root / "static" / "js" / "weather_visual.js").read_text(encoding="utf-8")
        self.html = (root / "templates" / "index.html").read_text(encoding="utf-8")

    def test_single_submission_guard_exists(self):
        self.assertIn("let _sending = false;", self.app_js)
        self.assertIn("if (!msg || _sending) return;", self.app_js)
        self.assertEqual(self.app_js.count('document.getElementById(\'send-btn\').addEventListener(\'click\''), 1)
        self.assertEqual(self.app_js.count("document.getElementById('text-input').addEventListener('keydown'"), 1)

    def test_weather_error_state_is_rendered_explicitly(self):
        self.assertIn("data.weather_error", self.app_js)
        self.assertIn("WeatherSystem.renderError(data.weather_error)", self.app_js)
        self.assertIn("renderError", self.visual_js)
        self.assertIn('id="weather-error"', self.html)


class TelemetryRecordingTests(unittest.IsolatedAsyncioTestCase):
    def test_gemini_usage_metadata_is_normalized(self):
        class Meta:
            prompt_token_count = 120
            candidates_token_count = 30
            total_token_count = 150
            cached_content_token_count = 10

        class Resp:
            text = "hello"
            candidates = []
            usage_metadata = Meta()

        result = GeminiProvider._normalize(Resp())
        self.assertEqual(result.usage["prompt_tokens"], 120)
        self.assertEqual(result.usage["completion_tokens"], 30)
        self.assertEqual(result.usage["total_tokens"], 150)
        self.assertEqual(result.usage["cached_tokens"], 10)

    async def test_groq_call_records_metadata_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "api_requests.jsonl"
            env = {"FRIDAY_API_TELEMETRY_FILE": str(path), "FRIDAY_API_TELEMETRY": "1"}
            secret_key = "gsk_super_secret_key_value"
            prompt_text = "my private conversation text"
            provider = GroqProvider(api_key=secret_key, model="openai/gpt-oss-20b")
            chat = provider.create_chat(system_instruction="sys", tools=[], history=[])
            response = type(
                "R",
                (),
                {
                    "status_code": 200,
                    "json": lambda self: {
                        "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 5,
                            "total_tokens": 15,
                            "prompt_tokens_details": {"cached_tokens": 2},
                        },
                    },
                },
            )()
            with patch.dict(os.environ, env), patch.object(provider._session, "post", return_value=response):
                with telemetry.call_context(origin="desktop", purpose="chat", request_id="req-test", iteration=2):
                    await provider.send_message(chat, prompt_text)
            raw = path.read_text(encoding="utf-8")
            record = json.loads(raw.strip().splitlines()[-1])
            self.assertEqual(record["request_id"], "req-test")
            self.assertEqual(record["provider"], "groq")
            self.assertEqual(record["model"], "openai/gpt-oss-20b")
            self.assertEqual(record["origin"], "desktop")
            self.assertEqual(record["purpose"], "chat")
            self.assertEqual(record["tool_loop_iteration"], 2)
            self.assertEqual(record["http_status"], 200)
            self.assertEqual(record["prompt_tokens"], 10)
            self.assertEqual(record["completion_tokens"], 5)
            self.assertEqual(record["total_tokens"], 15)
            self.assertEqual(record["cached_tokens"], 2)
            self.assertFalse(record["token_usage_estimated"])
            self.assertTrue(record["success"])
            self.assertNotIn(secret_key, raw)
            self.assertNotIn(prompt_text, raw)

    async def test_groq_missing_usage_uses_estimates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "api_requests.jsonl"
            env = {"FRIDAY_API_TELEMETRY_FILE": str(path), "FRIDAY_API_TELEMETRY": "1"}
            provider = GroqProvider(api_key="k", model="openai/gpt-oss-20b")
            chat = provider.create_chat(system_instruction="sys", tools=[], history=[])
            response = type(
                "R",
                (),
                {
                    "status_code": 200,
                    "json": lambda self: {
                        "choices": [{"message": {"content": "a" * 40}, "finish_reason": "stop"}]
                    },
                },
            )()
            with patch.dict(os.environ, env), patch.object(provider._session, "post", return_value=response):
                await provider.send_message(chat, "hello world " * 20)
            record = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertTrue(record["token_usage_estimated"])
            self.assertGreater(record["prompt_tokens"], 0)
            self.assertGreater(record["completion_tokens"], 0)

    async def test_retry_attempts_are_recorded_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "api_requests.jsonl"
            env = {"FRIDAY_API_TELEMETRY_FILE": str(path), "FRIDAY_API_TELEMETRY": "1"}
            provider = GeminiProvider(model="gemini-test", timeout_seconds=1)
            chat = _FakeGeminiChat(error=RuntimeError("503 UNAVAILABLE"))
            with patch.dict(os.environ, env), patch("core.providers.asyncio.sleep", return_value=None):
                with self.assertRaises(ProviderError):
                    await provider.send_message(chat, "hi")
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").strip().splitlines()]
            self.assertEqual(len(records), 3)
            self.assertEqual([r["retry_number"] for r in records], [0, 1, 2])
            self.assertTrue(all(r["success"] is False for r in records))


class ProviderTelemetryTests(unittest.TestCase):
    def test_provider_status_never_exposes_credentials(self):
        sentinel_gemini = "gemini-secret-sentinel-1234"
        sentinel_groq = "groq-secret-sentinel-5678"
        old = {key: os.environ.get(key) for key in ("AI_PROVIDER", "GEMINI_API_KEY", "GROQ_API_KEY")}
        try:
            os.environ["AI_PROVIDER"] = "gemini"
            os.environ["GEMINI_API_KEY"] = sentinel_gemini
            os.environ["GROQ_API_KEY"] = sentinel_groq
            payload = repr(provider_status())
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertNotIn(sentinel_gemini, payload)
        self.assertNotIn(sentinel_groq, payload)


if __name__ == "__main__":
    unittest.main()
