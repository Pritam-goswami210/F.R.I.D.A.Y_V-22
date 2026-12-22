"""Tests for the pluggable TTS providers (core/tts.py)."""
from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, r"C:\Users\Pritam\Desktop\main-18")

import config  # noqa: E402
from core.tts import TTSProviderError, VoiceStudioTTS, get_tts_provider  # noqa: E402


class TestGetTtsProvider(unittest.TestCase):
    def test_returns_none_when_voicestudio_disabled(self):
        with patch.object(config, "voicestudio_tts_enabled", return_value=False):
            self.assertIsNone(get_tts_provider())


class TestVoiceStudioTTS(unittest.TestCase):
    def test_bad_cli_raises(self):
        provider = VoiceStudioTTS.__new__(VoiceStudioTTS)
        provider.cli = r"C:\nonexistent\voicestudio.exe"
        provider.voice = "ab3ca0a7"
        provider.timeout = 10
        with self.assertRaises(TTSProviderError):
            import asyncio

            asyncio.run(provider.synthesize("hello"))

    def test_synthesize_invokes_cli_and_reads_wav(self):
        provider = VoiceStudioTTS.__new__(VoiceStudioTTS)
        provider.cli = r"C:\Users\Pritam\AppData\Local\Programs\VoiceStudio\resources\cli\voicestudio.exe"
        provider.voice = "ab3ca0a7"
        provider.timeout = 120

        class FakeProc:
            returncode = 0
            stderr = b""

        fake_wav = b"RIFF....WAVEfmt ......data...."
        with patch.object(config, "voicestudio_tts_enabled", return_value=True), patch(
            "subprocess.run", return_value=FakeProc()
        ) as m_run, patch("pathlib.Path.read_bytes", return_value=fake_wav):
            import asyncio

            data, mime = asyncio.run(provider.synthesize("hello world"))
        self.assertEqual(data, fake_wav)
        self.assertEqual(mime, "audio/wav")
        self.assertIn("speak", m_run.call_args[0][0])
        self.assertIn("--voice", m_run.call_args[0][0])
        self.assertIn("ab3ca0a7", m_run.call_args[0][0])


class _FailingProvider:
    async def synthesize(self, text: str):
        raise TTSProviderError("simulated Voice Studio failure")


class TestSpeakRouteFailure(unittest.TestCase):
    """Voice Studio TTS failure must degrade to a 503, never crash /api/speak."""

    def test_speak_returns_503_when_voice_studio_fails(self):
        import app as app_module

        flask_app = app_module.create_app()
        client = flask_app.test_client()
        with patch.object(app_module.config, "tts_provider", return_value="voicestudio"), \
             patch.object(app_module.config, "voicestudio_tts_enabled", return_value=True), \
             patch.object(app_module, "get_tts_provider", return_value=_FailingProvider()):
            r = client.post("/api/speak", json={"text": "hello"})
        self.assertEqual(r.status_code, 503)
        payload = r.get_json()
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("text response only", payload["message"])


if __name__ == "__main__":
    unittest.main()
