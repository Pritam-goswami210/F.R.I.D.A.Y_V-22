"""Topic-driven photograph retrieval for Friday's briefing gallery.

Recreates ITACHI's mechanism (Topic.Look -> Topic.Pictures -> Knowledge.Keep)
inside Friday's own architecture, with no model calls:

1. Wikipedia search + parsed article HTML for the topic.
2. The article's own Commons figures, captions taken from the page.
3. One batched Wikimedia Commons ``imageinfo`` call per candidate group for
   the licence (only reuse-compatible licences pass) and a 960 px thumburl.
4. Openverse (``source=wikimedia``) for more photographs when the article's
   own are not enough, filtered to titles carrying every topic word.
5. Thumbnails downloaded once into ``static/img/briefing/fetch/`` and reused
   from disk; a failed stage never fails the briefing, it just yields fewer
   pictures.

Every string returned here is external text; callers must still sanitise it
at the payload trust boundary (``core.briefing``).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MAX_IMAGES = 4
_TIMEOUT = 8.0
_UA = "FridayBriefing/1.0 (local assistant; deterministic image research)"
_MAX_BYTES = 8_000_000
_MEMO_LIMIT = 20
_OFFLINE_SECONDS = 60.0

_CACHE_DIR = Path(__file__).resolve().parent.parent / "static" / "img" / "briefing" / "fetch"

_SMALL = {"the", "a", "an", "of", "and", "in", "on", "for", "nvidia", "amd",
          "intel", "apple", "samsung", "about"}
_IMAGE_EXT = re.compile(r"\.(jpe?g|png|webp)$", re.I)
_LICENSE_OK = re.compile(r"public domain|^pd|cc0|cc by|no restrictions", re.I)

_lock = threading.Lock()
_memo: dict[str, list[dict[str, str]]] = {}
_offline_until = 0.0
_openverse_until = 0.0


# ---- transport ------------------------------------------------------------

def _request(url: str, timeout: float = _TIMEOUT) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(_MAX_BYTES)


def _json(url: str) -> dict[str, Any]:
    return json.loads(_request(url).decode("utf-8", "replace"))


def _enc(text: str) -> str:
    return urllib.parse.quote(text)


def _pieces(text: str) -> list[str]:
    # Letters and digits as separate words, like ITACHI's Pieces(): an
    # underscore-joined file name must still yield its "5080".
    return re.findall(r"\d+|[^\W\d_]+", (text or "").lower())


def _strip(markup: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html.unescape(markup or ""))).strip()


def _named(name: str) -> str:
    """ITACHI's Named(): the file name as a human caption."""
    stem = re.sub(r"\.\w{3,4}$", "", name)
    stem = re.sub(r"[-\u2013\u2014 ]*\d\d[.:]\d\d[.:]\d\d(?:[.:]\d+)?$", "", stem)
    return re.sub(r"[_\s]+", " ", stem).strip()


def _nice(text: str) -> str:
    t = re.sub(r"\b(rtx|gtx|rx|gpu|cpu|usb|ssd|ai)\b",
               lambda m: m.group(0).upper(), text, flags=re.I)
    return t[:1].upper() + t[1:] if t else text


def _missing(topic: str, title: str) -> list[str]:
    """The topic's words the article title lacks (ITACHI's Missing())."""
    have = _pieces(title)
    return [w for w in _pieces(topic)
            if w not in _SMALL and not any(
                x == w or (len(x) > 3 and len(w) > 3 and (x.startswith(w) or w.startswith(x)))
                for x in have)]


# ---- stage 1: the article -------------------------------------------------

def _look(topic: str) -> tuple[str, str, str | None] | None:
    """(resolved title, article html, table key) for the topic, or None."""
    root = "https://en.wikipedia.org/w/api.php?format=json&formatversion=2"
    hits = _json(f"{root}&action=query&list=search&srsearch={_enc(topic)}&srlimit=4")
    found = (hits.get("query") or {}).get("search") or []
    if not found:
        # A compact topic ("rtx5080") finds nothing; the same words spaced
        # out do, so retry the way a reader would type it.
        spaced = " ".join(_pieces(topic))
        if spaced != topic:
            hits = _json(f"{root}&action=query&list=search&srsearch={_enc(spaced)}&srlimit=4")
            found = (hits.get("query") or {}).get("search") or []
    if not found:
        return None
    want = [w for w in _pieces(topic) if w not in _SMALL]
    title = next(
        (h.get("title") for h in found
         if all(any(x == w or (len(x) > 3 and len(w) > 3 and (x.startswith(w) or w.startswith(x)))
                    for x in _pieces(h.get("title") or "")) for w in want)),
        found[0].get("title"))
    if not title:
        return None
    parsed = _json(f"{root}&action=parse&page={_enc(title)}&prop=text&redirects=1"
                   f"&disableeditsection=1&disabletoc=1")
    page = parsed.get("parse") or {}
    resolved = page.get("title") or title
    text = page.get("text") or ""
    missing = _missing(topic, resolved)
    key = " ".join(missing) if any(ch.isdigit() for m in missing for ch in m) else None
    return resolved, text, key


def _files(page_html: str, key: str | None) -> list[tuple[str, str]]:
    """The article's own Commons photographs with the article's captions."""
    out: list[tuple[str, str]] = []
    for m in re.finditer(r"<figure\b.*?</figure>|<td[^>]*infobox-image.*?</td>",
                         page_html, re.S | re.I):
        blob = m.group(0)
        img = re.search(r'<img[^>]*src="(?:https?:)?//[^"]*/commons/(?:thumb/)?\w/\w\w/([^/"?]+)',
                        blob, re.I)
        if not img:
            continue
        name = urllib.parse.unquote(img.group(1))
        width = re.search(r'data-file-width="(\d+)"', blob)
        if not _IMAGE_EXT.search(name):
            continue
        if width and int(width.group(1)) < 500:
            continue
        if any(name == seen for seen, _ in out):
            continue
        cap = re.search(r"<figcaption[^>]*>(.*?)</figcaption>|infobox-caption[^>]*>(.*?)</div>",
                        blob, re.S | re.I)
        caption = _strip((cap.group(1) or "") + (cap.group(2) or "")) if cap else ""
        out.append((name, caption or _named(name)))
    if key:
        first = _pieces(key)
        out = [(f, c) for f, c in out
               if first and any(p in _pieces(f + " " + c) for p in first)]
    return out[:5]


# ---- stage 2: Commons metadata + thumbnail cache --------------------------

def _commons_info(names: list[str]) -> dict[str, dict[str, Any]]:
    if not names:
        return {}
    titles = "|".join("File:" + n for n in names)
    q = _json("https://commons.wikimedia.org/w/api.php?action=query&titles=" + _enc(titles)
              + "&prop=imageinfo&iiprop=url|size|extmetadata&iiurlwidth=960&format=json")
    info: dict[str, dict[str, Any]] = {}
    for page in ((q.get("query") or {}).get("pages") or {}).values():
        imageinfo = page.get("imageinfo")
        title = page.get("title") or ""
        if imageinfo and title.startswith("File:"):
            info[title[5:].replace("_", " ")] = imageinfo[0]
    return info


def _meta(info: dict[str, Any], field: str) -> str:
    value = ((info.get("extmetadata") or {}).get(field) or {}).get("value")
    return _strip(value) if isinstance(value, str) else ""


def _keep(name: str, info: dict[str, Any]) -> dict[str, str] | None:
    """Licence check + download the 960 px thumb once; ITACHI's Knowledge.Keep()."""
    licence = _meta(info, "LicenseShortName")
    if not licence or not _LICENSE_OK.search(licence):
        return None
    if (info.get("width") or 0) < 500:
        return None
    url = info.get("thumburl") or info.get("url")
    if not isinstance(url, str) or not url:
        return None
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:24]
    # Fixed .jpg name like ITACHI: browsers sniff content, not extension.
    path = _CACHE_DIR / (digest + ".jpg")
    if not path.is_file():
        data = _request(url)
        if len(data) < 1_000:
            return None
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    artist = _meta(info, "Artist").replace("\n", " ")
    # Commons sometimes lists the same name twice back to back ("A A").
    if len(artist) % 2 == 0 and artist[:len(artist) // 2] == artist[len(artist) // 2:]:
        artist = artist[:len(artist) // 2]
    if len(artist) > 44:
        artist = artist[:44].rstrip() + "\u2026"
    credit = f"Photo: {artist or 'unknown author'}, {licence}, Wikimedia Commons"
    return {"src": f"fetch/{path.name}", "credit": credit}


def _keep_all(candidates: list[tuple[str, str]]) -> list[dict[str, str]]:
    """Commons metadata for the group, then keep the ones whose licence allows it."""
    if not candidates:
        return []
    try:
        info = _commons_info([n for n, _ in candidates])
    except Exception:
        return []
    kept: list[dict[str, str]] = []
    for name, caption in candidates:
        if len(kept) >= MAX_IMAGES:
            break
        one = info.get(name.replace("_", " ").strip())
        if not one:
            continue
        try:
            result = _keep(name, one)
        except Exception:
            continue  # one bad picture never fails the gallery (ITACHI Try())
        if result:
            kept.append({"src": result["src"],
                         "caption": caption[:70],
                         "credit": result["credit"][:90]})
    return kept


# ---- stage 3: Openverse fallback ------------------------------------------

def _openverse(query: str, want: list[str]) -> list[tuple[str, str]]:
    r = _json("https://api.openverse.org/v1/images/?q=" + _enc(query)
              + "&license_type=commercial&source=wikimedia&page_size=20")
    by_creator: dict[str, int] = {}
    more: list[tuple[str, str]] = []
    for item in r.get("results") or []:
        url = item.get("url") or ""
        title = item.get("title") or ""
        if not url.startswith("https://upload.wikimedia.org/"):
            continue
        pieces = _pieces(title)
        if not all(w in pieces for w in want):
            continue
        if (item.get("width") or 0) < 500 or not _IMAGE_EXT.search(url):
            continue
        creator = item.get("creator") or ""
        if by_creator.get(creator, 0) >= 2:  # no repeated copies of one shoot
            continue
        by_creator[creator] = by_creator.get(creator, 0) + 1
        name = urllib.parse.unquote(url.split("/")[-1])
        if any(name == seen for seen, _ in more):
            continue
        more.append((name, _named(title)))
        if len(more) >= 5:
            break
    return more


def _commons_search(query: str, want: list[str]) -> list[tuple[str, str]]:
    """Last resort, same Wikimedia source as the article: Commons file search."""
    url = ("https://commons.wikimedia.org/w/api.php?action=query&list=search&srsearch="
           + _enc(query + " filetype:bitmap") + "&srnamespace=6&srlimit=14&format=json")
    out: list[tuple[str, str]] = []
    for _ in range(2):  # Wikimedia occasionally answers with an empty batch
        q = _json(url)
        out = []
        for hit in ((q.get("query") or {}).get("search") or []):
            title = hit.get("title") or ""
            if not title.startswith("File:"):
                continue
            name = title[5:]
            if not _IMAGE_EXT.search(name):
                continue
            if want and not all(w in _pieces(name) for w in want):
                continue
            out.append((name, _named(name)))
        if out:
            break
    return out


# ---- public API -----------------------------------------------------------

def _prune(candidates: list[tuple[str, str]],
           names: set[str], captions: set[str]) -> list[tuple[str, str]]:
    """ITACHI's dedupe: one photo per file, one per caption (no near-copies)."""
    out = []
    for name, caption in candidates:
        plain = name.replace("_", " ").lower()
        line = caption[:70]
        if plain in names or line in captions:
            continue
        names.add(plain)
        captions.add(line)
        out.append((name, caption))
    return out


def fetch(topic: str, limit: int = MAX_IMAGES) -> list[dict[str, str]]:
    """Up to ``limit`` real photographs of ``topic``: [{src, caption, credit}].

    ``src`` is relative to ``static/img/briefing/``. Offline or a failed
    lookup returns fewer pictures (possibly none); it never raises to the
    caller of the briefing pipeline.
    """
    topic = (topic or "").strip()
    if len(topic) < 4 or not _pieces(topic):
        return []
    memo_key = topic.lower()
    global _offline_until
    with _lock:
        if memo_key in _memo:
            return list(_memo[memo_key])
        if time.monotonic() < _offline_until:
            return []

    got: list[dict[str, str]] = []
    global _openverse_until
    try:
        looked = _look(topic)
    except Exception:
        # The article is the foundation; without it (network down) stop here
        # and back off so a dead network does not stall every request.
        with _lock:
            _offline_until = time.monotonic() + _OFFLINE_SECONDS
        return []
    if looked:
        title, page, key = looked
        names: set[str] = set()
        captions: set[str] = set()
        try:
            got = _keep_all(_prune(_files(page, key), names, captions))
        except Exception:
            got = []
        if len(got) < limit:
            query = _nice(topic) if key else title
            loose_words = [w for w in _pieces(topic) if w not in _SMALL]
            loose = " ".join(loose_words)
            # A brand-first topic ("nvidia rtx 5080") matches few titles, so
            # try the full wording first and then drop the leading brand word
            # to reach member-level photographs (ITACHI's missing-key idea).
            wants = [loose_words] if len(loose_words) < 2 else [loose_words, loose_words[1:]]
            queries = [query] if loose.lower() == query.lower() else [query, loose]
            for want in wants:
                if len(got) >= limit:
                    break
                for attempt in queries:
                    if len(got) >= limit:
                        break
                    if time.monotonic() < _openverse_until:
                        break  # Openverse cooling down: go straight to Commons
                    try:
                        found = _openverse(attempt, want)
                    except Exception:
                        # Openverse is flaky: cool it down and fall back to
                        # the Commons file search instead of stalling here.
                        with _lock:
                            _openverse_until = time.monotonic() + _OFFLINE_SECONDS
                        break
                    got.extend(_keep_all(_prune(found, names, captions))[: (limit - len(got)) + 1])
            for want in wants:
                if len(got) >= limit:
                    break
                try:
                    found = _commons_search(loose or query, want)
                    got.extend(_keep_all(_prune(found, names, captions))[: (limit - len(got)) + 1])
                except Exception:
                    pass
            got = got[:limit]
    if got:
        with _lock:
            _memo[memo_key] = list(got)
            while len(_memo) > _MEMO_LIMIT:
                _memo.pop(next(iter(_memo)))
    return got
