"""Structured visual briefing payloads for Friday's information panel.

A briefing is a small, validated document: a title, optional lead line,
pictures, and tabs of information cards. It is produced by the model through
the ``present_briefing`` tool (or the bundled demo) and rendered by
``static/js/briefing.js``, which drives the independent Friday cursor.

Trust boundary: every string here comes from model output or a request body.
Text is stripped and truncated; image sources must resolve to an existing file
shipped under ``static/`` so the strict ``img-src 'self'`` policy holds.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

MAX_IMAGES = 4
MAX_TABS = 6
MAX_CARDS = 8
MAX_TITLE = 90
MAX_LINE = 200
MAX_LABEL = 60
MAX_TEXT = 600
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}


def _static_root() -> Path:
    return Path(__file__).resolve().parent.parent / "static"


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit].strip()


def resolve_image(src: Any) -> str:
    """Return a servable ``/static/...`` URL for an existing image, else ''."""
    if not isinstance(src, str):
        return ""
    cleaned = src.strip().replace("\\", "/")
    if not cleaned or ".." in cleaned or cleaned.startswith("//"):
        return ""
    root = _static_root().resolve()
    if cleaned.startswith("/static/"):
        candidate = (root / cleaned[len("/static/"):]).resolve()
    elif cleaned.startswith("/"):
        return ""
    else:
        candidate = (root / "img" / "briefing" / cleaned).resolve()
    if root not in candidate.parents or not candidate.is_file():
        return ""
    if candidate.suffix.lower() not in _IMAGE_SUFFIXES:
        return ""
    return "/static/" + candidate.relative_to(root).as_posix()


def normalize_briefing(raw: Any) -> dict[str, Any] | None:
    """Clamp a raw briefing document to the panel's supported shape.

    Returns None when there is nothing displayable, so callers can fall back to
    an ordinary text answer instead of opening an empty panel.
    """
    if not isinstance(raw, dict):
        return None

    images = []
    for item in (raw.get("images") or [])[:MAX_IMAGES]:
        if not isinstance(item, dict):
            continue
        src = resolve_image(item.get("src"))
        if not src:
            continue
        images.append({
            "src": src,
            "caption": _text(item.get("caption"), MAX_LINE),
            "credit": _text(item.get("credit"), MAX_LABEL),
        })

    tabs = []
    for tab in (raw.get("tabs") or [])[:MAX_TABS]:
        if not isinstance(tab, dict):
            continue
        cards = []
        for card in (tab.get("cards") or [])[:MAX_CARDS]:
            if not isinstance(card, dict):
                continue
            label = _text(card.get("label"), MAX_LABEL)
            text = _text(card.get("text"), MAX_TEXT)
            if label or text:
                cards.append({"label": label, "text": text})
        if cards:
            tabs.append({"name": _text(tab.get("name"), MAX_LABEL) or "Info", "cards": cards})

    title = _text(raw.get("title"), MAX_TITLE)
    line = _text(raw.get("line"), MAX_LINE)
    if not title or not tabs:
        return None
    return {
        "visualization": "briefing",
        "title": title,
        "line": line,
        "images": images,
        "tabs": tabs,
    }


def enrich_images(briefing: dict[str, Any], topic: str | None = None) -> dict[str, Any]:
    """Replace placeholder gallery images with real photographs of the topic.

    Uses the deterministic Wikipedia/Wikimedia/Openverse pipeline in
    ``core.topic_images`` (no model calls). Every failure path returns the
    briefing unchanged, so an offline run keeps whatever images it had.
    """
    try:
        from core import topic_images

        fetched = topic_images.fetch(topic or briefing.get("title") or "")
    except Exception:
        return briefing
    images = []
    for item in fetched[:MAX_IMAGES]:
        src = resolve_image(item.get("src"))
        if not src:
            continue
        images.append({
            "src": src,
            "caption": _text(item.get("caption"), 90),
            "credit": _text(item.get("credit"), 120),
        })
    if not images:
        return briefing
    enriched = dict(briefing)
    enriched["images"] = images
    return enriched


def demo_briefing(topic: str = "rtx5080") -> dict[str, Any]:
    """Bundled, offline briefing used to exercise the panel without the model."""
    documents = {
        "rtx5080": {
            "title": "NVIDIA RTX 5080",
            "line": "Blackwell flagship, card by card",
            "images": [{
                "src": "rtx5080.svg",
                "caption": "Triple-fan open-air cooler, dual-slot",
                "credit": "Illustration, not a photograph",
            }],
            "tabs": [
                {"name": "Specs", "cards": [
                    {"label": "Memory", "text": "16 GB GDDR7 on a 256-bit bus with 30 Gbps modules."},
                    {"label": "Compute", "text": "10,752 CUDA cores across 84 streaming multiprocessors."},
                    {"label": "Power", "text": "360 W total board power, one 12V-2x6 connector."},
                ]},
                {"name": "Performance", "cards": [
                    {"label": "Raster", "text": "Roughly 1.3 to 1.5 times the RTX 4080 in 4K rasterisation."},
                    {"label": "Ray tracing", "text": "Fourth-generation RT cores with two opacity micro-maps per cycle."},
                    {"label": "Upscaling", "text": "DLSS 4 multi-frame generation, transformer model for both upscaling and ray reconstruction."},
                ]},
                {"name": "Verdict", "cards": [
                    {"label": "Who it suits", "text": "4K high-refresh gaming and local AI work that needs 16 GB of VRAM."},
                    {"label": "Watch out", "text": "The 5080 sits far below the 5090 in memory bandwidth; plan workloads around 16 GB."},
                ]},
            ],
        },
        "chaplin": {
            "title": "Charlie Chaplin",
            "line": "The tramp who built modern film comedy",
            "images": [{
                "src": "chaplin.svg",
                "caption": "Bowler hat and cane, the Tramp silhouette",
                "credit": "Illustration, not a photograph",
            }],
            "tabs": [
                {"name": "Life", "cards": [
                    {"label": "1889", "text": "Born in Walworth, London, to two music-hall performers."},
                    {"label": "1913", "text": "Signed with Mack Sennett's Keystone Studios in California at 24."},
                    {"label": "1977", "text": "Died in Switzerland on Christmas Day."},
                ]},
                {"name": "Work", "cards": [
                    {"label": "The Tramp", "text": "Bowler hat, tight coat, cane and walk: a character built from his own poverty."},
                    {"label": "The Kid", "text": "1921 feature that moved comedy from slapstick into sentiment."},
                    {"label": "The Great Dictator", "text": "1940 satire; the closing speech is one of the most quoted in cinema."},
                ]},
                {"name": "Legacy", "cards": [
                    {"label": "Craft", "text": "Wrote, directed, produced, scored and edited most of his own films."},
                    {"label": "Cost", "text": "Held out against sound, then composed scores for silent re-releases."},
                ]},
            ],
        },
        "apollo11": {
            "title": "Apollo 11",
            "line": "First crewed landing on the Moon",
            "images": [{
                "src": "apollo11.svg",
                "caption": "Lunar Module Eagle on the Sea of Tranquility",
                "credit": "Illustration, not a photograph",
            }],
            "tabs": [
                {"name": "Mission", "cards": [
                    {"label": "16 July 1969", "text": "Saturn V lifts off from Kennedy Space Center with Armstrong, Aldrin and Collins."},
                    {"label": "20 July 1969", "text": "Eagle lands in the Sea of Tranquility with about 25 seconds of fuel left."},
                    {"label": "24 July 1969", "text": "Splashdown in the Pacific, 1,300 km south-west of Hawaii."},
                ]},
                {"name": "Vehicle", "cards": [
                    {"label": "Saturn V", "text": "110 metres tall, three stages, 2,800 tonnes at liftoff."},
                    {"label": "Eagle", "text": "Two-stage lunar module, 15 tonnes in lunar orbit, four legs."},
                    {"label": "Columbia", "text": "Command module that carried all three crew home."},
                ]},
                {"name": "Legacy", "cards": [
                    {"label": "Audience", "text": "An estimated 650 million people watched the landing live."},
                    {"label": "Samples", "text": "21.5 kg of rock and soil returned for study on Earth."},
                ]},
            ],
        },
    }
    document = documents.get(str(topic or "").strip().lower(), documents["rtx5080"])
    return normalize_briefing(document) or {}
