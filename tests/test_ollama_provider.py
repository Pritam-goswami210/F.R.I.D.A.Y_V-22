"""Tests for the Ollama (local model) provider.

All Ollama HTTP calls are mocked so no server, model download, or network
access is required.
"""

import asyncio
import json
import os
import unittest
from unittest.mock import patch

import requests

import config
from core import providers as providers_module

from core.providers import (
    ModelResponse,
    OllamaProvider,
    ProviderError,
    get_ollama_provider,
    provider_status,
)


def _fake_response(json_payload, status_code=200):
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(json_payload).encode("utf-8")
    return response


class OllamaProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_env = dict(os.environ)
        # Each test gets a fresh Ollama provider singleton so config changes
        # (e.g. OLLAMA_MODEL) and connection state never leak between tests.
        providers_module._ollama_provider = None
        self.provider = OllamaProvider(
            model="gemma3:4b",
            base_url="http://localhost:11434",
            timeout_seconds=10,
        )

    async def asyncTearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)

    # ---------------------------------------------------------------- detection

    def test_check_server_reachable(self):
        with patch.object(
            self.provider._session,
            "get",
            return_value=_fake_response({"models": []}),
        ):
            # Should not raise.
            self.provider.check_server()

    def test_check_server_unreachable(self):
        with patch.object(
            self.provider._session,
            "get",
            side_effect=requests.ConnectionError("refused"),
        ):
            with self.assertRaises(ProviderError) as ctx:
                self.provider.check_server()
        self.assertIn("could not be reached", str(ctx.exception).lower())

    def test_check_server_timeout(self):
        with patch.object(
            self.provider._session,
            "get",
            side_effect=requests.Timeout(),
        ):
            with self.assertRaises(ProviderError) as ctx:
                self.provider.check_server()
        self.assertIn("timed out", str(ctx.exception).lower())

    # --------------------------------------------------------------- discovery

    def test_available_models(self):
        with patch.object(
            self.provider._session,
            "get",
            return_value=_fake_response(
                {
                    "models": [
                        {"name": "gemma3:4b"},
                        {"name": "qwen3:4b"},
                        {"name": "llama3:8b"},
                    ]
                }
            ),
        ):
            names = self.provider.available_models()
        self.assertEqual(names, ["gemma3:4b", "qwen3:4b", "llama3:8b"])

    def test_local_models_filters_gemma_and_qwen(self):
        with patch.object(
            self.provider._session,
            "get",
            return_value=_fake_response(
                {
                    "models": [
                        {"name": "gemma3:4b"},
                        {"name": "gemma3:12b"},
                        {"name": "qwen3:4b"},
                        {"name": "qwen3:32b:q4_K_M"},
                        {"name": "llama3:8b"},
                        {"name": "gemma2:9b"},
                    ]
                }
            ),
        ):
            models = self.provider.local_models()
        self.assertEqual(
            models,
            [
                {"name": "gemma3:4b", "family": "Gemma 3"},
                {"name": "gemma3:12b", "family": "Gemma 3"},
                {"name": "qwen3:4b", "family": "Qwen 3"},
                {"name": "qwen3:32b:q4_K_M", "family": "Qwen 3"},
            ],
        )

    def test_model_family_detection(self):
        self.assertEqual(self.provider._model_family("gemma3:4b"), "Gemma 3")
        self.assertEqual(self.provider._model_family("gemma3:12b"), "Gemma 3")
        self.assertEqual(self.provider._model_family("qwen3:4b"), "Qwen 3")
        self.assertEqual(self.provider._model_family("qwen3:32b:q4_K_M"), "Qwen 3")
        self.assertIsNone(self.provider._model_family("llama3:8b"))
        self.assertIsNone(self.provider._model_family("gemma2:9b"))
        self.assertIsNone(self.provider._model_family(""))

    def test_is_local_model(self):
        self.assertTrue(self.provider.is_local_model("gemma3:4b"))
        self.assertTrue(self.provider.is_local_model("qwen3:4b"))
        self.assertFalse(self.provider.is_local_model("llama3:8b"))

    def test_verify_model_missing(self):
        with patch.object(
            self.provider._session,
            "get",
            return_value=_fake_response({"models": [{"name": "gemma3:4b"}]}),
        ):
            with self.assertRaises(ProviderError) as ctx:
                self.provider.verify_model("qwen3:4b")
        self.assertIn("not installed", str(ctx.exception).lower())
        self.assertIn("ollama pull", str(ctx.exception))

    # ---------------------------------------------------------------- connect

    def test_connect_success(self):
        tags = _fake_response({"models": [{"name": "gemma3:4b"}]})
        chat_ok = _fake_response(
            {"message": {"role": "assistant", "content": "Hello, Boss!"}, "done": True}
        )
        with patch.object(
            self.provider._session, "get", return_value=tags
        ), patch.object(
            self.provider._session, "post", return_value=chat_ok
        ):
            self.provider.connect("gemma3:4b")
        self.assertTrue(self.provider.connected)
        self.assertEqual(self.provider.model, "gemma3:4b")
        self.assertIsNone(self.provider.connect_error)
        self.assertTrue(self.provider.is_configured())

    def test_connect_server_down(self):
        with patch.object(
            self.provider._session,
            "get",
            side_effect=requests.ConnectionError("refused"),
        ):
            with self.assertRaises(ProviderError) as ctx:
                self.provider.connect("gemma3:4b")
        self.assertFalse(self.provider.connected)
        self.assertIn("could not be reached", str(ctx.exception).lower())

    def test_connect_model_not_installed(self):
        with patch.object(
            self.provider._session,
            "get",
            return_value=_fake_response({"models": [{"name": "gemma3:4b"}]}),
        ):
            with self.assertRaises(ProviderError) as ctx:
                self.provider.connect("qwen3:4b")
        self.assertFalse(self.provider.connected)
        self.assertIn("not installed", str(ctx.exception).lower())

    def test_connect_empty_response(self):
        tags = _fake_response({"models": [{"name": "gemma3:4b"}]})
        chat_empty = _fake_response(
            {"message": {"role": "assistant", "content": ""}, "done": True}
        )
        with patch.object(
            self.provider._session, "get", return_value=tags
        ), patch.object(
            self.provider._session, "post", return_value=chat_empty
        ):
            with self.assertRaises(ProviderError) as ctx:
                self.provider.connect("gemma3:4b")
        self.assertFalse(self.provider.connected)
        self.assertIn("empty", str(ctx.exception).lower())

    def test_connect_http_error(self):
        tags = _fake_response({"models": [{"name": "gemma3:4b"}]})
        chat_err = _fake_response({}, status_code=500)
        with patch.object(
            self.provider._session, "get", return_value=tags
        ), patch.object(
            self.provider._session, "post", return_value=chat_err
        ):
            with self.assertRaises(ProviderError):
                self.provider.connect("gemma3:4b")
        self.assertFalse(self.provider.connected)

    def test_disconnect(self):
        self.provider._connected = True
        self.provider.model = "gemma3:4b"
        self.provider.disconnect()
        self.assertFalse(self.provider.connected)
        self.assertEqual(self.provider.model, "")
        self.assertFalse(self.provider.is_configured())

    # ---------------------------------------------------------------- chat

    def _chat_session(self):
        return self.provider.create_chat(
            system_instruction="You are Friday.",
            tools=[],
            history=[],
        )

    async def test_send_message_plain_text(self):
        self.provider._connected = True
        self.provider.model = "gemma3:4b"
        chat = self._chat_session()
        with patch.object(
            self.provider._session,
            "post",
            return_value=_fake_response(
                {
                    "message": {"role": "assistant", "content": "Yes, Boss!"},
                    "done": True,
                }
            ),
        ):
            result = await self.provider.send_message(chat, "ping")
        self.assertIsInstance(result, ModelResponse)
        self.assertEqual(result.text, "Yes, Boss!")
        self.assertFalse(result.has_tool_calls)

    async def test_send_message_tool_calls(self):
        self.provider._connected = True
        self.provider.model = "qwen3:4b"
        chat = self._chat_session()
        with patch.object(
            self.provider._session,
            "post",
            return_value=_fake_response(
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city": "Agartala"}',
                                },
                            }
                        ],
                    },
                    "done": True,
                }
            ),
        ):
            result = await self.provider.send_message(chat, "weather in Agartala")
        self.assertTrue(result.has_tool_calls)
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].name, "get_weather")
        self.assertEqual(result.tool_calls[0].args, {"city": "Agartala"})
        self.assertEqual(result.tool_calls[0].id, "call_1")

    async def test_send_message_posts_tools_on_the_wire(self):
        # The request body must carry the tool schemas: without them the model
        # never learns the tools exist and replies with invented text syntax.
        self.provider._connected = True
        self.provider.model = "qwen3:4b"
        chat = self.provider.create_chat(
            system_instruction="You are Friday.",
            tools=[{"name": "get_weather", "description": "Look up weather.",
                    "parameters": {"type": "object", "properties": {}}}],
            history=[],
        )
        with patch.object(
            self.provider._session,
            "post",
            return_value=_fake_response(
                {"message": {"role": "assistant", "content": "ok"}, "done": True}
            ),
        ) as post:
            await self.provider.send_message(chat, "weather")
        body = post.call_args.kwargs["json"]
        self.assertEqual(
            [t["function"]["name"] for t in body.get("tools", [])],
            ["get_weather"],
        )

    async def test_send_message_when_not_connected(self):
        self.provider._connected = True
        self.provider.model = "gemma3:4b"
        chat = self._chat_session()
        self.provider._connected = False
        with self.assertRaises(ProviderError):
            await self.provider.send_message(chat, "ping")

    async def test_send_message_history_normalized(self):
        from google.genai import types

        self.provider._connected = True
        self.provider.model = "gemma3:4b"
        history = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="previous user message")],
            ),
            types.Content(
                role="model",
                parts=[types.Part.from_text(text="previous assistant reply")],
            ),
        ]
        chat = self.provider.create_chat(
            system_instruction="You are Friday.", tools=[], history=history
        )
        captured = {}

        class FakeResponse:
            status_code = 200

            def json(self):
                return {"message": {"role": "assistant", "content": "ok"}, "done": True}

        def post(url, json=None, timeout=None):
            captured.update(json or {})
            return FakeResponse()

        with patch.object(self.provider._session, "post", side_effect=post):
            await self.provider.send_message(chat, "next")
        roles = [m["role"] for m in captured["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertEqual(captured["messages"][2]["content"], "previous assistant reply")

    # -------------------------------------------------------------- integration

    def test_provider_status_includes_ollama(self):
        os.environ["AI_PROVIDER"] = "ollama"
        previous = config.OLLAMA_MODEL
        config.OLLAMA_MODEL = "gemma3:4b"
        try:
            status = provider_status()
        finally:
            config.OLLAMA_MODEL = previous
        self.assertEqual(status["selected"], "ollama")
        ids = {p["id"] for p in status["providers"]}
        self.assertEqual(ids, {"gemini", "groq", "ollama"})
        ollama = [p for p in status["providers"] if p["id"] == "ollama"][0]
        self.assertEqual(ollama["model"], "gemma3:4b")
        self.assertFalse(ollama["configured"])
        self.assertFalse(ollama["connected"])

    def test_get_provider_returns_ollama(self):
        os.environ["AI_PROVIDER"] = "ollama"
        from core.providers import get_provider

        provider = get_provider()
        self.assertIsInstance(provider, OllamaProvider)
        self.assertEqual(provider.provider_id, "ollama")

    def test_get_ollama_provider_independent_of_selection(self):
        os.environ["AI_PROVIDER"] = "groq"
        provider = get_ollama_provider()
        self.assertIsInstance(provider, OllamaProvider)
        self.assertEqual(provider.provider_id, "ollama")


if __name__ == "__main__":
    unittest.main()
