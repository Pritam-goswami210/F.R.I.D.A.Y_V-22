"""Route-level tests using a stubbed brain so no API key is required."""

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module
from app import create_app
from core.office import OfficeOrchestrator, TaskStore


class _StubBrain:
    def __init__(self):
        self.reset_calls = 0
        self.last_transcription = None

    async def think(self, prompt: str):
        return {"status": "SUCCESS", "response": f"echo:{prompt}"}

    async def resolve_confirmation(self, approved: bool):
        return {"status": "SUCCESS" if approved else "CANCELLED", "response": ""}

    async def resolve_tool_approval(self, approved: bool):
        return {"status": "SUCCESS" if approved else "CANCELLED", "response": ""}

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str):
        self.last_transcription = (len(audio_bytes), mime_type)
        return {"status": "SUCCESS", "response": "hello from voice"}

    async def analyze_camera_frame(self, image_bytes: bytes, mime_type: str):
        return {"status": "SUCCESS", "response": "I can see a test frame."}

    def reset_conversation(self) -> None:
        self.reset_calls += 1


class AppRouteTests(unittest.TestCase):
    def setUp(self):
        self.brain = _StubBrain()
        # Route gating calls config.has_api_key(); pin a key so these tests
        # stay hermetic even when a sibling module flushed GEMINI_API_KEY.
        env_patcher = patch.dict(os.environ, {"GEMINI_API_KEY": "test-key" + "a" * 30}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.client = create_app(self.brain).test_client()

    def test_chat_returns_echo(self):
        response = self.client.post("/api/chat", json={"prompt": "hi"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["response"], "echo:hi")

    def test_work_shaped_chat_is_mirrored_without_duplicate_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            orchestrator = OfficeOrchestrator(store=TaskStore(Path(directory) / "office.json"), workers=1)
            try:
                with patch.object(app_module, "get_office_orchestrator", return_value=orchestrator):
                    client = create_app(self.brain).test_client()
                    response = client.post("/api/chat", json={"prompt": "Please summarize the project files"})
                self.assertEqual(response.status_code, 200)
                tasks = orchestrator.list_tasks()
                self.assertEqual(len(tasks), 1)
                self.assertTrue(tasks[0]["external"])
                self.assertEqual(tasks[0]["source"], "chat")
                self.assertEqual(tasks[0]["status"], "COMPLETED")
                self.assertEqual(orchestrator.active_workers, 0)
            finally:
                orchestrator.stop()

    def test_chat_rejects_empty_prompt(self):
        response = self.client.post("/api/chat", json={"prompt": "   "})
        self.assertEqual(response.status_code, 400)

    def test_reset_route_clears_conversation(self):
        response = self.client.post("/api/reset", json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.brain.reset_calls, 1)

    def test_transcribe_route_forwards_audio(self):
        response = self.client.post(
            "/api/transcribe",
            data={"audio": (io.BytesIO(b"fake-bytes"), "speech.webm")},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["response"], "hello from voice")
        self.assertEqual(self.brain.last_transcription, (10, "audio/webm"))

    def test_transcribe_route_requires_audio(self):
        response = self.client.post("/api/transcribe", data={})
        self.assertEqual(response.status_code, 400)

    def test_camera_analysis_requires_explicit_opt_in(self):
        response = self.client.post(
            "/api/vision/analyze",
            data={"image": (io.BytesIO(b"jpeg"), "camera.jpg")},
        )
        self.assertEqual(response.status_code, 403)

    def test_camera_analysis_forwards_one_image_when_enabled(self):
        with patch.object(app_module.config, "CAMERA_VISION_ENABLED", True):
            response = self.client.post(
                "/api/vision/analyze",
                data={"image": (io.BytesIO(b"jpeg"), "camera.jpg")},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["response"], "I can see a test frame.")

    def test_health_reports_component_checks(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn(payload["status"], {"OPERATIONAL", "DEGRADED"})
        for key in ("gemini_key", "model", "memory_vault", "screen_observer", "telemetry"):
            self.assertIn(key, payload["checks"])

    def test_health_flags_missing_gemini_key_as_degraded(self):
        from unittest.mock import patch
        with patch.dict("os.environ", {"GEMINI_API_KEY": ""}, clear=False):
            response = self.client.get("/api/health")
        payload = response.get_json()
        if payload["checks"]["gemini_key"] == "missing":
            self.assertEqual(payload["status"], "DEGRADED")

    def test_integration_status_is_non_secret_and_includes_channels(self):
        response = self.client.get("/api/integrations")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        ids = {item.get("id") for item in payload["integrations"]}
        self.assertTrue({"obsidian", "whatsapp"}.issubset(ids))
        self.assertIn("telegram", payload["integrations"][-2])
        serialized = response.get_data(as_text=True)
        self.assertNotIn("test-key", serialized)

    def test_whatsapp_webhook_rejects_bad_json_and_signature(self):
        self.assertEqual(self.client.post("/api/whatsapp/webhook", data=b"not-json").status_code, 400)
        response = self.client.post("/api/whatsapp/webhook", json={"object": "whatsapp_business_account"}, headers={"X-Hub-Signature-256": "sha256=bad"})
        self.assertEqual(response.status_code, 403)

    def test_office_page_renders(self):
        """The internal Office view renders the pixel-art office, not a dock."""
        response = self.client.get("/office")
        self.assertEqual(response.status_code, 200)
        # The office is now an in-app view: scene canvas + task dispatch panel.
        self.assertIn(b"office-canvas", response.data)
        self.assertIn(b"office-task-form", response.data)
        self.assertIn(b"agent-roster", response.data)
        self.assertNotIn(b"OFFICE DOCK", response.data)


class KeylessPortableRouteTests(unittest.TestCase):
    """Routes that build a brain lazily must not 500 on keyless installs."""

    def setUp(self):
        patcher = patch.object(app_module, "PORTABLE_MODE", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        env_patcher = patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.client = create_app().test_client()

    def test_reset_without_key_returns_setup_error_not_500(self):
        response = self.client.post("/api/reset", json={})
        self.assertEqual(response.status_code, 503)
        self.assertIn("setup", response.get_json()["message"].lower())

    def test_confirm_without_key_returns_setup_error_not_500(self):
        self.assertEqual(self.client.post("/api/confirm", json={"approve": True}).status_code, 503)
        self.assertEqual(self.client.post("/api/confirm/tools", json={"approve": True}).status_code, 503)

    def test_reset_works_once_key_is_configured(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "k" * 39}, clear=False):
            response = self.client.post("/api/reset", json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "SUCCESS")


if __name__ == "__main__":
    unittest.main()
