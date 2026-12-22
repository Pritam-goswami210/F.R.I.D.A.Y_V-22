"""Small, defensive web-search and public-page reading services.

This module deliberately uses a static HTTP reader, not a browser automation
engine.  It never executes page scripts and validates every redirect target.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import xml.etree.ElementTree as ET
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from core.api_hub import get_api_hub


MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 12_000
USER_AGENT = "FRIDAY-Assistant/14.0 (+public-page-reader)"


class WebError(RuntimeError):
    """A safe, user-facing web integration error."""


def _host_is_public(host: str) -> bool:
    host = (host or "").strip().rstrip(".")
    if not host or host.lower() == "localhost":
        return False
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except OSError as error:
        raise WebError("The website host could not be resolved.") from error
    for value in addresses:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return False
        if not address.is_global:
            return False
    return bool(addresses)


def validate_public_url(url: str) -> str:
    candidate = (url or "").strip()
    if not candidate:
        raise WebError("A public http(s) URL is required.")
    if "://" not in candidate:
        candidate = "https://" + candidate
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise WebError("Only public http(s) URLs without embedded credentials are allowed.")
    if not _host_is_public(parsed.hostname):
        raise WebError("Private, local, and link-local network targets are blocked.")
    return parsed.geturl()


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "template", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self.parts: list[str] = []
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
        if tag in self._SKIP:
            self._skip_depth += 1
        if tag == "a":
            href = dict(attrs).get("href")
            if href and len(self.links) < 30:
                self.links.append({"url": href, "text": ""})

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        if tag in {"p", "div", "br", "li", "article", "section", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        text = " ".join(unescape(data).split())
        if not text or self._skip_depth:
            return
        if self._in_title:
            self.title += " " + text
        self.parts.append(text)
        if self.links and not self.links[-1]["text"]:
            self.links[-1]["text"] = text[:160]


def _get_checked(url: str) -> requests.Response:
    current = validate_public_url(url)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    for _ in range(6):
        try:
            response = session.get(current, timeout=(4, 12), stream=True, allow_redirects=False)
        except requests.Timeout as error:
            raise WebError("The website timed out.") from error
        except requests.RequestException as error:
            raise WebError("The website could not be reached.") from error
        if response.is_redirect:
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise WebError("The website returned an invalid redirect.")
            current = validate_public_url(urljoin(current, location))
            continue
        try:
            response.raise_for_status()
        except requests.RequestException as error:
            response.close()
            raise WebError("The website returned an unavailable response.") from error
        return response
    raise WebError("The website redirected too many times.")


def open_url(url: str) -> dict[str, Any]:
    """Read a public HTML page without running scripts or downloading files."""
    response = _get_checked(url)
    try:
        content_type = response.headers.get("Content-Type", "").lower()
        if "html" not in content_type and "text/" not in content_type:
            raise WebError("Only HTML or text webpages can be read.")
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_content(16_384):
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise WebError("The webpage is too large to read safely.")
            chunks.append(chunk)
        encoding = response.encoding or "utf-8"
        html = b"".join(chunks).decode(encoding, errors="replace")
    finally:
        response.close()
    parser = _TextExtractor()
    parser.feed(html)
    text = " ".join(" ".join(parser.parts).split())[:MAX_TEXT_CHARS]
    if not text:
        raise WebError("The webpage did not contain readable public text.")
    final_url = response.url
    links = [
        {"text": item["text"], "url": urljoin(final_url, item["url"])}
        for item in parser.links
        if item["url"].startswith(("http://", "https://", "/"))
    ]
    return {"status": "SUCCESS", "url": final_url, "title": " ".join(parser.title.split())[:300], "text": text, "links": links}


def _strip_rss_markup(text: str) -> str:
    """Remove embedded HTML tags and collapse whitespace in RSS snippets."""
    return " ".join(re.sub(r"<[^>]+>", " ", text or "").split())


# A search-engine homepage or results page is never a citable source. Bing's
# RSS feed sometimes returns these instead of real matches (e.g. generic
# "latest news" links), which would be presented to the user as findings.
_SEARCH_ENGINE_HOSTS = frozenset({
    "google.com", "www.google.com", "bing.com", "www.bing.com", "in.bing.com",
    "duckduckgo.com", "www.duckduckgo.com", "search.yahoo.com", "yahoo.com",
    "www.yahoo.com", "ecosia.org", "www.ecosia.org", "startpage.com",
    "www.startpage.com", "yandex.com", "www.yandex.com", "ask.com", "www.ask.com",
})


def _is_search_engine_url(url: str) -> bool:
    """True when the URL points at a search engine itself, not a real source."""
    host = (urlparse(url).hostname or "").lower()
    return host in _SEARCH_ENGINE_HOSTS


def _bing_rss_results(text: str, limit: int) -> list[dict[str, Any]]:
    """Parse Bing's `format=rss` search output into normalized results."""
    root = ET.fromstring(text)
    results: list[dict[str, Any]] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        if _is_search_engine_url(url):
            continue
        snippet = _strip_rss_markup(item.findtext("description") or "")
        pub = (item.findtext("pubDate") or "").strip() or None
        results.append(
            {
                "title": title,
                "url": url,
                "source": urlparse(url).netloc,
                "snippet": snippet,
                "published_date": pub,
                "relevance": None,
            }
        )
        if len(results) >= limit:
            break
    return results


def configured_search_provider() -> str | None:
    requested = os.getenv("WEB_SEARCH_PROVIDER", "auto").strip().lower() or "auto"
    brave = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
    tavily = os.getenv("TAVILY_API_KEY", "").strip()
    if requested in {"auto", "brave"} and brave:
        return "brave"
    if requested in {"auto", "tavily"} and tavily:
        return "tavily"
    # Keyless default: Bing's documented RSS search output needs no credential.
    if requested == "auto" or requested in {"bing", "duckduckgo", "ddg"}:
        return "bing"
    return None


_SEARCH_PROVIDER_IDS = {"brave": "brave_search", "tavily": "tavily", "bing": "bing_rss"}
_SEARCH_ADAPTER_NAMES = {provider_id: name for name, provider_id in _SEARCH_PROVIDER_IDS.items()}


def _eligible_search_providers() -> list[str]:
    """Return a bounded, ordered provider list without probing every API."""
    requested = os.getenv("WEB_SEARCH_PROVIDER", "auto").strip().lower() or "auto"
    if requested != "auto":
        selected = configured_search_provider()
        return [selected] if selected else []
    hub = get_api_hub()
    return [_SEARCH_ADAPTER_NAMES[provider.id] for provider in hub.candidate_providers("web_search") if provider.id in _SEARCH_ADAPTER_NAMES]


def _search_provider(provider: str, query: str, count: int) -> list[dict[str, Any]]:
    """Run one normalized search request. The caller owns fallback policy."""
    if provider == "brave":
        response = requests.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": count},
            headers={"Accept": "application/json", "X-Subscription-Token": os.environ["BRAVE_SEARCH_API_KEY"]},
            timeout=(4, 15),
        )
        response.raise_for_status()
        raw = response.json().get("web", {}).get("results", [])
        return [{"title": item.get("title", ""), "url": item.get("url", ""), "source": urlparse(item.get("url", "")).netloc, "snippet": item.get("description", ""), "published_date": item.get("page_age") or item.get("age"), "relevance": None} for item in raw]
    if provider == "tavily":
        response = requests.post(
            "https://api.tavily.com/search",
            json={"api_key": os.environ["TAVILY_API_KEY"], "query": query, "max_results": count, "search_depth": "basic"},
            timeout=(4, 15),
        )
        response.raise_for_status()
        raw = response.json().get("results", [])
        return [{"title": item.get("title", ""), "url": item.get("url", ""), "source": urlparse(item.get("url", "")).netloc, "snippet": item.get("content", ""), "published_date": item.get("published_date"), "relevance": item.get("score")} for item in raw]
    response = requests.get(
        "https://www.bing.com/search",
        params={"q": query, "format": "rss", "count": count},
        timeout=(4, 15),
    )
    response.raise_for_status()
    results = _bing_rss_results(response.text, count)
    if not results:
        raise WebError("The search provider returned no usable results.")
    return results


def search_web(query: str, *, count: int = 5) -> dict[str, Any]:
    """Search one eligible provider, with bounded fallback in automatic mode."""
    query = (query or "").strip()
    if not query:
        return {"status": "ERROR", "message": "Specify a search query.", "results": []}
    providers = _eligible_search_providers()
    if not providers:
        return {"status": "NOT_CONFIGURED", "message": "The selected search provider needs BRAVE_SEARCH_API_KEY or TAVILY_API_KEY.", "results": []}
    count = max(1, min(int(count), 10))
    hub = get_api_hub()
    last_error: Exception | None = None
    for provider in providers[:3]:  # no fan-out and no infinite fallback loop
        provider_id = _SEARCH_PROVIDER_IDS[provider]
        try:
            results = _search_provider(provider, query, count)
        except requests.Timeout as error:
            hub.record_failure(provider_id, error)
            last_error = error
        except (requests.RequestException, ValueError, ET.ParseError, WebError) as error:
            hub.record_failure(provider_id, error, getattr(error, "response", None))
            last_error = error
        else:
            hub.record_success(provider_id, "Search request succeeded.")
            return {"status": "SUCCESS", "provider": provider, "query": query, "results": results}
    if isinstance(last_error, requests.Timeout):
        return {"status": "ERROR", "message": "The search provider timed out.", "results": []}
    return {"status": "ERROR", "message": "The search provider request failed.", "results": []}
