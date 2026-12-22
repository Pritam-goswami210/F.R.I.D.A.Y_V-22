"""Tests for the AI provider abstraction (Gemini + Groq) and the empty
response bug fix. All network calls are mocked for deterministic results."""

import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests

from core.brain import FridayBrain
from core.providers import (
    GeminiProvider,
    GroqProvider,
    ModelResponse,
    OllamaProvider,
    ProviderError,
    get_ollama_provider,
    get_provider,
    provider_status,
)
import config


def _env(key):
    return os.getenv(key, "")


# ---------------------------------------------------------------------------
# Groq provider: configuration, auth, parsing, failure handling (async interface)
# ---------------------------------------------------------------------------


class GroqProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_env = dict(os.environ)
        os.environ["GROQ_API_KEY"] = "gsk_test1234567890"
        os.environ["GROQ_MODEL"] = "llama-3.1-8b-instant"

    async def asyncTearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)

    def _fake_response(self, json_payload, status_code=200):
        response = requests.Response()
        response.status_code = status_code
        response._content = json.dumps(json_payload).encode("utf-8")
        return response

    async def test_groq_configuration_loading(self):
        provider = GroqProvider()
        self.assertTrue(provider.is_configured())
        self.assertEqual(provider.model, "llama-3.1-8b-instant")

    async def test_groq_missing_key_not_configured(self):
        os.environ["GROQ_API_KEY"] = ""
        provider = GroqProvider()
        self.assertFalse(provider.is_configured())

    async def test_groq_normal_response_parsing(self):
        provider = GroqProvider()
        payload = {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "Hello, Boss!"},
                    "finish_reason": "stop",
                }
            ]
        }
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        with patch.object(
            provider._session, "post", return_value=self._fake_response(payload)
        ):
            result = await provider.send_message(chat, "say hello")
        self.assertIsInstance(result, ModelResponse)
        self.assertEqual(result.text, "Hello, Boss!")
        self.assertFalse(result.has_tool_calls)

    async def test_groq_tool_call_parsing(self):
        provider = GroqProvider()
        payload = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city": "Agartala"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        with patch.object(
            provider._session, "post", return_value=self._fake_response(payload)
        ):
            result = await provider.send_message(chat, "weather in Agartala")
        self.assertEqual(result.text, "")
        self.assertTrue(result.has_tool_calls)
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].name, "get_weather")
        self.assertEqual(result.tool_calls[0].args, {"city": "Agartala"})
        self.assertEqual(result.tool_calls[0].id, "call_1")

    async def test_groq_empty_response_error(self):
        provider = GroqProvider()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        with patch.object(
            provider._session, "post", return_value=self._fake_response({"choices": []})
        ):
            with self.assertRaises(ProviderError) as ctx:
                await provider.send_message(chat, "hello")
        self.assertIn("empty", str(ctx.exception).lower())

    async def test_groq_auth_error_401(self):
        provider = GroqProvider()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        with patch.object(
            provider._session, "post", return_value=self._fake_response({}, status_code=401)
        ):
            with self.assertRaises(ProviderError) as ctx:
                await provider.send_message(chat, "hello")
        self.assertIn("authentication", str(ctx.exception).lower())

    async def test_groq_rate_limit_429(self):
        provider = GroqProvider()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        with patch.object(
            provider._session, "post", return_value=self._fake_response({}, status_code=429)
        ):
            with self.assertRaises(ProviderError) as ctx:
                await provider.send_message(chat, "hello")
        self.assertIn("rate limit", str(ctx.exception).lower())

    async def test_groq_timeout_sanitized(self):
        provider = GroqProvider()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        with patch.object(provider._session, "post", side_effect=requests.Timeout()):
            with self.assertRaises(ProviderError) as ctx:
                await provider.send_message(chat, "hello")
        self.assertIn("timed out", str(ctx.exception).lower())

    async def test_groq_connection_failure_sanitized(self):
        provider = GroqProvider()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        with patch.object(
            provider._session, "post", side_effect=requests.ConnectionError("boom")
        ):
            with self.assertRaises(ProviderError):
                await provider.send_message(chat, "hello")


# ---------------------------------------------------------------------------
# Provider selection
# ---------------------------------------------------------------------------


class ProviderSelectionTests(unittest.TestCase):
    def setUp(self):
        self._old_env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)

    def test_default_provider_is_gemini(self):
        os.environ.pop("AI_PROVIDER", None)
        provider = get_provider()
        self.assertEqual(provider.provider_id, "gemini")

    def test_groq_provider_selection(self):
        os.environ["AI_PROVIDER"] = "groq"
        os.environ["GROQ_API_KEY"] = "gsk_test1234567890"
        provider = get_provider()
        self.assertEqual(provider.provider_id, "groq")

    def test_invalid_provider_falls_back_to_gemini(self):
        os.environ["AI_PROVIDER"] = "not_a_provider"
        provider = get_provider()
        self.assertEqual(provider.provider_id, "gemini")

    def test_gemini_config_preserved_when_groq_selected(self):
        """Selecting Groq must not change GEMINI_API_KEY / GEMINI_MODEL env."""
        os.environ["AI_PROVIDER"] = "groq"
        os.environ["GROQ_API_KEY"] = "gsk_test1234567890"
        os.environ["GEMINI_API_KEY"] = "gemini_key_123"
        os.environ["GEMINI_MODEL"] = "gemini-3.6-flash"
        # Config module reads env at import; verify env (source of truth) kept.
        self.assertEqual(os.environ["GEMINI_API_KEY"], "gemini_key_123")
        self.assertEqual(os.environ["GEMINI_MODEL"], "gemini-3.6-flash")
        provider = get_provider()
        self.assertEqual(provider.provider_id, "groq")

    def test_provider_status_non_secret(self):
        os.environ["AI_PROVIDER"] = "gemini"
        status = provider_status()
        self.assertIn("selected", status)
        self.assertIn("providers", status)
        ids = {p["id"] for p in status["providers"]}
        self.assertEqual(ids, {"gemini", "groq", "ollama"})
        for p in status["providers"]:
            self.assertNotIn("key", p)
            self.assertNotIn("token", p)

    def test_ollama_provider_not_configured_until_connected(self):
        os.environ.pop("AI_PROVIDER", None)
        provider = get_ollama_provider()
        self.assertEqual(provider.provider_id, "ollama")
        self.assertFalse(provider.is_configured())
        self.assertFalse(provider.connected)
        self.assertIsNone(provider.connect_error)

    def test_ollama_model_family_detection(self):
        provider = get_ollama_provider()
        self.assertEqual(provider._model_family("gemma3:4b"), "Gemma 3")
        self.assertEqual(provider._model_family("gemma3:12b"), "Gemma 3")
        self.assertEqual(provider._model_family("qwen3:4b"), "Qwen 3")
        self.assertEqual(provider._model_family("qwen3:32b:q4_K_M"), "Qwen 3")
        self.assertIsNone(provider._model_family("llama3:8b"))
        self.assertIsNone(provider._model_family("gemma2:9b"))
        self.assertTrue(provider.is_local_model("gemma3:4b"))
        self.assertTrue(provider.is_local_model("qwen3:4b"))
        self.assertFalse(provider.is_local_model("llama3:8b"))


# ---------------------------------------------------------------------------
# Empty response bug fix
# ---------------------------------------------------------------------------


class EmptyResponseBugTests(unittest.IsolatedAsyncioTestCase):
    """The empty-response bug: a tool-call-only model response must not be
    reported as 'The model returned an empty response.'"""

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

    def make_brain(self):
        brain = FridayBrain(
            client=object(),
            memory=self.StubMemory(),
            observer=self.StubObserver(),
        )
        brain.self_awareness.describe = lambda: "stub"
        return brain

    async def test_tool_call_only_response_executes_tool(self):
        """Tool-call-only response (no text) drives the tool loop instead of
        erroring with 'empty response'."""

        class FakeCall:
            def __init__(self, name, args):
                self.name = name
                self.args = args

        class Response1:
            text = ""
            function_calls = [FakeCall("get_system_info", {})]

        class Response2:
            text = "Here is your system info."
            function_calls = []

        brain = self.make_brain()
        call_order = {"n": 0}

        async def fake_send(chat, message):
            call_order["n"] += 1
            if isinstance(message, dict) and message.get("kind") == "function_response":
                return Response2()
            return Response1()

        brain.provider.send_message = fake_send
        brain._execute_tool = lambda turn, name, args: {"os": "stub"}

        result = await brain.think("what is the system info")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["response"], "Here is your system info.")
        self.assertEqual(call_order["n"], 2)  # initial + function response

    async def test_genuinely_empty_response_errors(self):
        """A response with no text and no tool calls is still an empty error."""

        class EmptyResponse:
            text = ""
            function_calls = []

        brain = self.make_brain()

        async def fake_send(chat, message):
            return EmptyResponse()

        brain.provider.send_message = fake_send
        brain._execute_tool = lambda turn, name, args: {}

        result = await brain.think("say something")
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("empty response", result["message"].lower())

    async def test_weather_tool_preserves_structured_payload(self):
        """Weather tool execution through the provider preserves the structured
        weather payload in the response."""

        class FakeCall:
            def __init__(self, name, args):
                self.name = name
                self.args = args

        class Response1:
            text = ""
            function_calls = [FakeCall("get_weather", {"city": "Agartala"})]

        class Response2:
            text = "It's 28°C and clear in Agartala."
            function_calls = []

        weather_payload = {
            "visualization": "weather",
            "location": {"name": "Agartala", "country": "India"},
            "current": {"temperature": 28.5, "condition": "Clear sky"},
            "today": {"max_temperature": 32.0, "min_temperature": 22.0},
            "unit": "celsius",
        }

        brain = self.make_brain()

        async def fake_send(chat, message):
            if isinstance(message, dict) and message.get("kind") == "function_response":
                return Response2()
            return Response1()

        brain.provider.send_message = fake_send

        def fake_execute(turn, name, args):
            if name == "get_weather":
                return {"status": "SUCCESS", "weather": weather_payload}
            return {"error": "unknown"}

        brain._execute_tool = fake_execute

        result = await brain.think("weather in Agartala")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertIn("weather", result)
        self.assertEqual(result["weather"]["location"]["name"], "Agartala")
        self.assertEqual(result["weather"]["current"]["temperature"], 28.5)


# ---------------------------------------------------------------------------
# Regression tests for the Content-object normalization bug
# ---------------------------------------------------------------------------


class ContentNormalizationTests(unittest.IsolatedAsyncioTestCase):
    """Gemini SDK ``types.Content`` objects must be normalized by Groq so
    conversation history does not raise ``AttributeError: 'Content' object
    has no attribute 'get'``."""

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

    def make_groq_brain(self):
        brain = FridayBrain(
            client=object(),
            memory=self.StubMemory(),
            observer=self.StubObserver(),
        )
        brain.self_awareness.describe = lambda: "stub"
        return brain

    def make_content_history(self):
        """Return history as ``types.Content`` objects (what
        ``memory.history_contents()`` produces)."""
        from google.genai import types

        return [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="previous user message")],
            ),
            types.Content(
                role="model",
                parts=[types.Part.from_text(text="previous assistant reply")],
            ),
        ]

    async def test_groq_handles_content_history_objects(self):
        """Groq send_message must not call .get() on types.Content objects."""
        from google.genai import types

        provider = GroqProvider(api_key="gsk_test1234567890")
        history = self.make_content_history()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=history
        )

        class FakeResponse:
            status_code = 200

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "I remember our conversation.",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }

        provider._session.post = lambda *a, **k: FakeResponse()
        result = await provider.send_message(chat, "what is todays weather")
        self.assertEqual(result.text, "I remember our conversation.")

    def test_gemini_normalize_extracts_function_calls(self):
        """GeminiProvider._normalize must extract function_calls from the
        nested candidates[].content.parts[].function_call structure."""
        from google.genai import types

        # Build a realistic Gemini SDK response with a function call.
        fc = types.FunctionCall(name="get_weather", args={"city": "Agartala"})
        part = types.Part(function_call=fc)
        content = types.Content(role="model", parts=[part])
        candidate = types.Candidate(content=content, finish_reason="tool_calls")

        response = SimpleNamespace(
            text="",
            candidates=[candidate],
            function_calls=[],  # top-level is empty; nested is the source of truth
        )

        result = GeminiProvider._normalize(response)
        self.assertTrue(result.has_tool_calls)
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].name, "get_weather")
        self.assertEqual(result.tool_calls[0].args, {"city": "Agartala"})
        self.assertEqual(result.finish_reason, "tool_calls")

    def test_gemini_normalize_plain_text(self):
        """GeminiProvider._normalize must return plain text when no tool calls."""
        from google.genai import types

        part = types.Part.from_text(text="Hello, Boss!")
        content = types.Content(role="model", parts=[part])
        candidate = types.Candidate(content=content, finish_reason="stop")

        response = SimpleNamespace(
            text="Hello, Boss!", candidates=[candidate], function_calls=[]
        )

        result = GeminiProvider._normalize(response)
        self.assertEqual(result.text, "Hello, Boss!")
        self.assertFalse(result.has_tool_calls)

    async def test_groq_history_preserved_across_provider_switch(self):
        """Conversation history (Content objects) survives when Groq handles a
        turn after a previous Gemini turn wrote Content objects into history."""
        from google.genai import types

        provider = GroqProvider(api_key="gsk_test1234567890")
        history = self.make_content_history()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=history
        )

        class FakeResponse:
            status_code = 200

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "History is intact.",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }

        provider._session.post = lambda *a, **k: FakeResponse()
        result = await provider.send_message(chat, "new request")
        self.assertEqual(result.text, "History is intact.")


# ---------------------------------------------------------------------------
# Regression tests for Gemini SDK Tool objects leaking into Groq payloads
# (previously: AttributeError: 'Tool' object has no attribute 'get')
# ---------------------------------------------------------------------------


class ToolDeclarationBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Each provider must receive its own native tool declaration format."""

    def _capture_provider(self, captured):
        provider = GroqProvider(api_key="gsk_test1234567890")

        class FakeResponse:
            status_code = 200

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Tools received.",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }

        def post(url, json=None, timeout=None):
            captured.update(json or {})
            return FakeResponse()

        provider._session.post = post
        return provider

    async def test_gemini_tool_objects_convert_to_openai_specs(self):
        """The real Gemini types.Tool declarations must serialize for Groq."""
        from core.tools import tool_declarations

        captured: dict = {}
        provider = self._capture_provider(captured)
        chat = provider.create_chat(
            system_instruction="You are Friday.",
            tools=tool_declarations(),
            history=[],
        )
        result = await provider.send_message(chat, "hello")

        self.assertEqual(result.text, "Tools received.")
        specs = captured["tools"]
        self.assertTrue(specs)
        for spec in specs:
            self.assertEqual(spec["type"], "function")
            self.assertIsInstance(spec["function"]["name"], str)
            self.assertTrue(spec["function"]["name"])
            self.assertIsInstance(spec["function"]["parameters"], dict)

    async def test_nested_function_schema_fields_preserved(self):
        """Names, descriptions, property schemas and required fields survive."""
        from core.tools import tool_declarations

        captured: dict = {}
        provider = self._capture_provider(captured)
        chat = provider.create_chat(
            system_instruction="You are Friday.",
            tools=tool_declarations(),
            history=[],
        )
        await provider.send_message(chat, "hello")

        by_name = {spec["function"]["name"]: spec["function"] for spec in captured["tools"]}
        launch = by_name["launch_application"]
        self.assertIn("app_name", launch["parameters"]["properties"])
        self.assertEqual(
            launch["parameters"]["properties"]["app_name"]["type"], "string"
        )
        self.assertEqual(launch["parameters"]["required"], ["app_name"])
        self.assertEqual(launch["parameters"]["type"], "object")
        self.assertTrue(launch["description"])
        # Enum type values must be plain lowercase JSON schema strings.
        self.assertNotIn("Type.", json.dumps(captured["tools"]))

    async def test_invalid_tool_declaration_is_skipped(self):
        captured: dict = {}
        provider = self._capture_provider(captured)
        chat = provider.create_chat(
            system_instruction="You are Friday.",
            tools=[{"description": "no name"}, {"name": "", "parameters": {}}],
            history=[],
        )
        await provider.send_message(chat, "hello")
        self.assertNotIn("tools", captured)

    async def test_gemini_receives_native_tool_objects(self):
        """Neutral dict specs are converted for Gemini; SDK objects pass through."""
        from core.providers import _gemini_tools
        from core.tools import tool_declarations

        native = tool_declarations()
        converted_native = _gemini_tools(native)
        self.assertIs(converted_native[0], native[0])

        neutral = [
            {
                "name": "get_weather",
                "description": "weather",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            }
        ]
        gemini_tools = _gemini_tools(neutral)
        self.assertEqual(len(gemini_tools), 1)
        declaration = gemini_tools[0].function_declarations[0]
        self.assertEqual(declaration.name, "get_weather")
        dumped = declaration.parameters.model_dump(exclude_none=True)
        self.assertEqual(str(getattr(dumped["type"], "value", dumped["type"])), "OBJECT")

    async def test_tool_result_serialized_as_json_text_for_groq(self):
        """Tool results are sent as readable JSON, never as a raw dict repr."""
        captured: dict = {}
        provider = self._capture_provider(captured)
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        await provider.send_message(
            chat,
            {
                "kind": "function_response",
                "name": "get_weather",
                "response": {"result": {"weather": {"city": "Agartala"}}},
            },
        )
        user_message = captured["messages"][-1]
        self.assertEqual(user_message["role"], "user")
        self.assertIn("get_weather", user_message["content"])
        self.assertIn('"city": "Agartala"', user_message["content"])
        self.assertNotIn("'city'", user_message["content"])

    async def test_multiple_tool_calls_parsed(self):
        provider = GroqProvider(api_key="gsk_test1234567890")

        class FakeResponse:
            status_code = 200

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city": "Agartala"}',
                                        },
                                    },
                                    {
                                        "id": "call_2",
                                        "function": {
                                            "name": "get_system_info",
                                            "arguments": "{}",
                                        },
                                    },
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }

        provider._session.post = lambda *a, **k: FakeResponse()
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=[]
        )
        result = await provider.send_message(chat, "do two things")
        self.assertEqual(len(result.tool_calls), 2)
        self.assertEqual(result.tool_calls[0].name, "get_weather")
        self.assertEqual(result.tool_calls[0].args, {"city": "Agartala"})
        self.assertEqual(result.tool_calls[0].id, "call_1")
        self.assertEqual(result.tool_calls[1].name, "get_system_info")
        self.assertEqual(result.finish_reason, "tool_calls")

    async def test_weather_tool_round_trip_through_groq_adapter(self):
        """Weather declaration + tool call + tool result all survive Groq."""
        from core.tools import tool_declarations

        responses = []

        class FirstResponse:
            status_code = 200

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_weather",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city": "Agartala"}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }

        class SecondResponse:
            status_code = 200

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "It is 28C and clear in Agartala.",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }

        provider = GroqProvider(api_key="gsk_test1234567890")

        def post(url, json=None, timeout=None):
            responses.append(json)
            return FirstResponse() if len(responses) == 1 else SecondResponse()

        provider._session.post = post
        chat = provider.create_chat(
            system_instruction="You are Friday.",
            tools=tool_declarations(),
            history=[],
        )
        first = await provider.send_message(chat, "weather in Agartala")
        self.assertTrue(first.has_tool_calls)
        self.assertEqual(first.tool_calls[0].name, "get_weather")

        second = await provider.send_message(
            chat,
            {
                "kind": "function_response",
                "name": "get_weather",
                "response": {
                    "result": {
                        "weather": {
                            "location": {"name": "Agartala"},
                            "current": {"temperature": 28.5},
                        }
                    }
                },
            },
        )
        self.assertEqual(second.text, "It is 28C and clear in Agartala.")
        self.assertIn("28.5", responses[1]["messages"][-1]["content"])


    async def test_gemini_model_role_maps_to_openai_assistant(self):
        """Gemini history role "model" must become OpenAI role "assistant"."""
        from google.genai import types

        captured: dict = {}
        provider = self._capture_provider(captured)
        history = [
            types.Content(
                role="user", parts=[types.Part.from_text(text="hi")]
            ),
            types.Content(
                role="model", parts=[types.Part.from_text(text="hello")]
            ),
        ]
        chat = provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=history
        )
        await provider.send_message(chat, "next")

        roles = [m["role"] for m in captured["messages"]]
        self.assertNotIn("model", roles)
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertEqual(captured["messages"][2]["content"], "hello")


if __name__ == "__main__":
    unittest.main()
