import socket
import unittest
from unittest.mock import Mock, patch

from core.web import WebError, configured_search_provider, search_web, validate_public_url


class WebSafetyTests(unittest.TestCase):
    def test_rejects_unsupported_protocol(self):
        with self.assertRaises(WebError):
            validate_public_url("file:///secret.txt")

    def test_rejects_localhost(self):
        with self.assertRaises(WebError):
            validate_public_url("http://localhost:8000")

    @patch("core.web.socket.getaddrinfo")
    def test_rejects_private_resolved_address(self, lookup):
        lookup.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        with self.assertRaises(WebError):
            validate_public_url("https://example.invalid")

    @patch("core.web.socket.getaddrinfo")
    def test_allows_public_address(self, lookup):
        lookup.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]
        self.assertEqual(validate_public_url("example.com"), "https://example.com")

    def test_auto_falls_back_to_keyless_bing(self):
        with patch.dict("os.environ", {"WEB_SEARCH_PROVIDER": "auto", "BRAVE_SEARCH_API_KEY": "", "TAVILY_API_KEY": ""}, clear=False):
            self.assertEqual(configured_search_provider(), "bing")

    def test_requested_provider_without_key_is_not_configured(self):
        with patch.dict("os.environ", {"WEB_SEARCH_PROVIDER": "brave", "BRAVE_SEARCH_API_KEY": "", "TAVILY_API_KEY": ""}, clear=False):
            self.assertIsNone(configured_search_provider())

    @patch("core.web.requests.get")
    def test_brave_result_is_normalized(self, get):
        response = Mock()
        response.json.return_value = {"web": {"results": [{"title": "Official", "url": "https://example.com/docs", "description": "Docs", "page_age": "2026-10-16"}]}}
        get.return_value = response
        with patch.dict("os.environ", {"WEB_SEARCH_PROVIDER": "brave", "BRAVE_SEARCH_API_KEY": "key", "TAVILY_API_KEY": ""}, clear=False):
            result = search_web("friday")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["results"][0]["source"], "example.com")
        self.assertEqual(result["results"][0]["url"], "https://example.com/docs")

    @patch("core.web.requests.get", side_effect=__import__("requests").Timeout())
    def test_bing_timeout_is_sanitized(self, _get):
        with patch.dict("os.environ", {"WEB_SEARCH_PROVIDER": "auto", "BRAVE_SEARCH_API_KEY": "", "TAVILY_API_KEY": ""}, clear=False):
            self.assertEqual(search_web("friday")["message"], "The search provider timed out.")

    @patch("core.web.requests.get")
    def test_bing_rss_results_are_normalized(self, get):
        rss = (
            "<?xml version=\"1.0\"?><rss><channel>"
            "<item><title>Official Docs</title><link>https://example.com/docs</link>"
            "<description>An &lt;b&gt;example&lt;/b&gt; snippet page.</description></item>"
            "<item><title>Second</title><link>https://other.example.org/page</link>"
            "<description>Another result</description></item>"
            "</channel></rss>"
        )
        response = Mock()
        response.text = rss
        get.return_value = response
        with patch.dict("os.environ", {"WEB_SEARCH_PROVIDER": "auto", "BRAVE_SEARCH_API_KEY": "", "TAVILY_API_KEY": ""}, clear=False):
            result = search_web("friday", count=5)
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["provider"], "bing")
        first = result["results"][0]
        self.assertEqual(first["url"], "https://example.com/docs")
        self.assertEqual(first["source"], "example.com")
        self.assertEqual(first["title"], "Official Docs")
        self.assertNotIn("<b>", first["snippet"])
        self.assertIn("example snippet", first["snippet"])
        second = result["results"][1]
        self.assertEqual(second["url"], "https://other.example.org/page")
        self.assertEqual(second["source"], "other.example.org")
        get.assert_called_once()
        # No credential material is sent with the keyless request.
        self.assertNotIn("api_key", str(get.call_args))

    @patch("core.web.requests.get")
    def test_bing_malformed_rss_is_sanitized(self, get):
        response = Mock()
        response.text = "<rss><item><link>not-a-url</link></item></rss>"
        get.return_value = response
        with patch.dict("os.environ", {"WEB_SEARCH_PROVIDER": "auto", "BRAVE_SEARCH_API_KEY": "", "TAVILY_API_KEY": ""}, clear=False):
            result = search_web("friday")
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["results"], [])


if __name__ == "__main__":
    unittest.main()
