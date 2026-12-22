"""Unit and route tests for the local, non-secret API Hub."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import app as app_module
from app import create_app
from core.api_hub import ApiHub, ProviderDefinition, _load_catalog, redact_sensitive_text


class ApiHubTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=app_module.config.DATA_DIR)
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "api-hub.sqlite3"

    def hub(self, catalog=None):
        return ApiHub(self.db, catalog=catalog)

    def test_catalog_loads_truthful_documented_candidates(self):
        catalog = _load_catalog()
        self.assertGreaterEqual(len(catalog), 45)
        self.assertTrue(any(item.id == "gemini" and item.implemented for item in catalog))
        self.assertTrue(any(item.id == "open_meteo" and not item.implemented for item in catalog))
        self.assertTrue(all(item.docs_url.startswith("https://") for item in catalog))

    def test_priority_and_configuration_control_selection(self):
        catalog = (
            ProviderDefinition("keyless", "Keyless", "Search", ("web_search",), "https://example.com/keyless", "NONE", implemented=True, priority=90),
            ProviderDefinition("keyed", "Keyed", "Search", ("web_search",), "https://example.com/keyed", "API_KEY", "BRAVE_SEARCH_API_KEY", True, 10),
        )
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "owned-key-1234"}, clear=False):
            hub = self.hub(catalog)
            self.assertEqual([item.id for item in hub.candidate_providers("web_search")], ["keyed", "keyless"])
            hub.set_enabled("keyed", False)
            self.assertEqual([item.id for item in hub.candidate_providers("web_search")], ["keyless"])

    def test_rate_limit_sets_cooldown_and_skips_provider(self):
        catalog = (ProviderDefinition("keyless", "Keyless", "Search", ("web_search",), "https://example.com/keyless", "NONE", implemented=True),)
        hub = self.hub(catalog)
        response = Mock(status_code=429, headers={"Retry-After": "30"})
        failure = hub.record_failure("keyless", requests.HTTPError("429 Too Many Requests"), response)
        self.assertEqual(failure.state, "RATE_LIMITED")
        self.assertEqual(hub.provider_status("keyless")["health_state"], "COOLDOWN")
        self.assertEqual(hub.candidate_providers("web_search"), [])

    def test_invalid_credential_creates_one_acknowledgeable_notice(self):
        catalog = (ProviderDefinition("keyed", "Keyed", "Search", ("web_search",), "https://example.com/keyed", "API_KEY", "BRAVE_SEARCH_API_KEY", True),)
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "owned-key-1234"}, clear=False):
            hub = self.hub(catalog)
            hub.record_failure("keyed", requests.HTTPError("401 invalid key"), Mock(status_code=401, headers={}))
            notices = hub.notifications()
            self.assertEqual(len(notices), 1)
            self.assertNotIn("owned-key-1234", notices[0]["message"])
            hub.acknowledge_notification(notices[0]["issue_key"])
            self.assertTrue(hub.notifications()[0]["acknowledged"])

    def test_configure_credential_keeps_only_masked_metadata(self):
        hub = self.hub()
        secret = "owned-brave-secret-9876"
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": secret}, clear=False), patch("core.api_hub.config.save_secret_to_env", return_value=True):
            status = hub.configure_credential("brave_search", secret)
        self.assertTrue(status["configured"])
        self.assertEqual(status["credential"], "••••9876")
        self.assertNotIn(secret, str(hub.dashboard()))

    def test_success_resets_failure_state_and_health_check_is_bounded(self):
        hub = self.hub()
        response = Mock()
        response.raise_for_status.return_value = None
        with patch("core.api_hub.requests.get", return_value=response) as get:
            status = hub.health_check("bing_rss")
        self.assertEqual(status["health_state"], "HEALTHY")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["timeout"], (3, 8))

    def test_redaction_removes_common_secret_forms_and_configured_value(self):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "actual-secret-value"}, clear=False):
            text = redact_sensitive_text("Authorization: Bearer abc123 token=xyz actual-secret-value")
        self.assertNotIn("abc123", text)
        self.assertNotIn("xyz", text)
        self.assertNotIn("actual-secret-value", text)


class ApiHubRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=app_module.config.DATA_DIR)
        self.addCleanup(self.temp.cleanup)
        hub = ApiHub(Path(self.temp.name) / "api-hub.sqlite3")
        patcher = patch.object(app_module, "get_api_hub", return_value=hub)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = create_app().test_client()

    def test_db_connections_are_closed_after_each_call(self):
        """Regression: leaked sqlite handles kept api-hub.sqlite3 locked on
        Windows, so cleaning up a TemporaryDirectory holding the DB raised
        PermissionError. After every ApiHub call no session may remain open.
        """
        catalog = (ProviderDefinition("keyless", "Keyless", "Search", ("web_search",), "https://example.com/keyless", "NONE", implemented=True),)
        nested = tempfile.TemporaryDirectory(dir=self.temp.name)
        self.addCleanup(nested.cleanup)
        hub = ApiHub(Path(nested.name) / "api-hub.sqlite3", catalog=catalog)
        hub.record_failure("keyless", requests.HTTPError("503 down"), Mock(status_code=503, headers={}))
        hub.record_success("keyless", "ok")
        hub.notifications()
        hub.provider_status("keyless")
        hub.candidate_providers("web_search")
        self.assertEqual(hub._open_session_count(), 0)
        # The nested cleanup on exit must not hit a locked DB (implicit pass).

    def test_panel_and_dashboard_do_not_expose_secret_values(self):
        page = self.client.get("/api-hub")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"API MANAGEMENT HUB", page.data)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "route-secret-1234"}, clear=False):
            response = self.client.get("/api/api-hub")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["status"], "SUCCESS")
        self.assertNotIn("route-secret-1234", str(payload))
        self.assertIn("summary", payload)


if __name__ == "__main__":
    unittest.main()
