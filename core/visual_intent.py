"""Lightweight, deterministic visual-presentation decision for Friday.

No model calls and no extra network requests: the decision is made from the
prompt text plus the recent conversation context.  It returns one of four
outcomes plus a presentation hint, and a boolean helper mirrors the older
``detect_informational_visual`` name used by callers and tests.
"""

from __future__ import annotations

import re
from typing import Any

TEXT_ONLY = "TEXT_ONLY"
AUTO_BRIEFING = "AUTO_BRIEFING"
CONTEXTUAL_FOLLOWUP = "CONTEXTUAL_FOLLOWUP"
EXPLICIT_VISUAL = "EXPLICIT_VISUAL"

OUTCOMES = (TEXT_ONLY, AUTO_BRIEFING, CONTEXTUAL_FOLLOWUP, EXPLICIT_VISUAL)

# Explicit visual request markers: the user asked for a panel/pictures/diagram.
_EXPLICIT_MARKERS = (
    "visually", "show me", "show images", "show pictures", "show photos",
    "create a briefing", "open a panel", "information panel", "diagram",
    "illustrate", "with images", "with pictures", "with photos",
    "timeline", "lay out", "visual explanation", "visual presentation",
    "graphical", "chart", "map of", "draw", "picture of",
)

# Conversational / acknowledgement markers.
_CONVERSATIONAL = (
    "thank you", "thanks", "ok", "okay", "hi", "hello", "hey", "how are you",
    "good morning", "good evening", "good night", "bye", "goodbye", "sure",
    "yes", "no", "cool", "great", "nice", "awesome", "got it", "understood",
    "sounds good", "makes sense",
)

# Code-generation markers.
_CODE_MARKERS = (
    "write a", "write code", "create a script", "implement", "generate code",
    "python script", "javascript", "typescript", "function that", "program that",
    "code for", "snippet", "boilerplate", "refactor",
)

# Math markers (without an explicit visual request).
_MATH_MARKERS = (
    "solve", "calculate", "compute", "integrate", "derivative", "equation",
    "simplify", "factor", "differentiate", "sum of", "product of",
)

# Simple factoid markers where a panel adds no value.
_FACTOID_MARKERS = (
    "capital of", "population of", "how many", "what year", "when was",
    "who is the president", "how tall", "how far", "how old", "what time",
    "weather in", "temperature in",
)

# Informational question markers.
_INFO_MARKERS = (
    "what is", "what are", "what was", "what were", "explain", "how does",
    "how do", "how is", "how are", "how did", "tell me about", "describe",
    "history of", "compare", "difference between", "overview", "introduce",
    "define", "summarize", "summary of", "tell me how", "what happened",
    "who was", "who were", "where is", "where are", "when did",
)

# Contextual follow-up markers.
_FOLLOWUP_MARKERS = (
    "that", "this", "it", "the last", "further", "more", "elaborate",
    "continue", "again", "what about", "tell me more", "explain that",
    "explain this", "go on", "and then", "also",
)

# Topic-ish hint keywords.
_HISTORY_WORDS = ("history", "timeline", "missions", "apollo", "war", "century", "evolution", "origins")
_COMPARE_WORDS = ("compare", "versus", "vs ", "difference", "between")
_SCIENCE_WORDS = ("black hole", "photosynthesis", "atom", "quantum", "gravity", "relativity", "cell", "dna", "neutron", "star", "planet", "galaxy", "evolution", "ecosystem", "climate", "energy", "force", "molecule")
_GEO_WORDS = ("country", "city", "capital", "continent", "ocean", "mountain", "river", "desert", "region", "place", "geography", "map")
_MATH_WORDS = ("integral", "integration", "derivative", "calculus", "algebra", "geometry", "equation", "function", "recursion", "algorithm")


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split()).strip()


def _lower(text: Any) -> str:
    return _norm(text).lower()


def _has_any(text: str, markers: tuple[str, ...]) -> bool:
    return any(m in text for m in markers)


def _word_count(text: str) -> int:
    return len(text.split())


def _is_conversational(prompt_l: str) -> bool:
    tokens = set(re.findall(r"[a-z]+", prompt_l))
    for marker in _CONVERSATIONAL:
        if " " in marker:
            if marker in prompt_l and _word_count(prompt_l) <= 6:
                return True
        else:
            if marker in tokens and _word_count(prompt_l) <= 6:
                return True
    # Very short with no question markers.
    if _word_count(prompt_l) <= 2 and "?" not in prompt_l:
        if not any(m in prompt_l for m in _INFO_MARKERS):
            return True
    return False


def _is_code_request(prompt_l: str) -> bool:
    if not _has_any(prompt_l, _CODE_MARKERS):
        return False
    # Explicit visual overrides code (rare).
    return True


def _is_math_request(prompt_l: str) -> bool:
    if _has_any(prompt_l, _MATH_MARKERS):
        return True
    # Equation-like: contains digits and operators.
    if re.search(r"\d\s*[+\-*/=^]\s*\d", prompt_l):
        return True
    if re.search(r"\b\d+\s*x\b", prompt_l):
        return True
    return False


def _is_factoid(prompt_l: str) -> bool:
    return _has_any(prompt_l, _FACTOID_MARKERS)


def _is_informational(prompt_l: str) -> bool:
    if _has_any(prompt_l, _INFO_MARKERS):
        return True
    if "?" in prompt_l and _word_count(prompt_l) >= 3:
        # A question with a topic noun is likely informational.
        return True
    return False


def _presentation_hint(prompt_l: str, outcome: str) -> str:
    if outcome == TEXT_ONLY:
        return "text_only"
    if outcome == EXPLICIT_VISUAL:
        # Still classify by content.
        pass
    if _has_any(prompt_l, _COMPARE_WORDS):
        return "comparison"
    if _has_any(prompt_l, _HISTORY_WORDS):
        return "historical_timeline"
    if _has_any(prompt_l, _MATH_WORDS):
        return "mathematical_explanation"
    if _has_any(prompt_l, _GEO_WORDS):
        return "geographic_information"
    if _has_any(prompt_l, _SCIENCE_WORDS):
        return "scientific_explanation"
    if "how does" in prompt_l or "how do" in prompt_l or "how is" in prompt_l:
        return "scientific_explanation"
    if "what is" in prompt_l or "what are" in prompt_l or "define" in prompt_l:
        return "conceptual_diagram"
    return "information_cards"


def classify_visual_intent(
    prompt: Any,
    history: Any = None,
    active_briefing: Any = None,
    previous_prompt: Any = None,
) -> dict[str, Any]:
    """Classify a prompt into one of four visual-presentation outcomes.

    Returns a dict with keys ``outcome``, ``hint`` (presentation hint) and
    ``confidence`` (0.0-1.0). No model calls are made.
    """
    prompt_s = _norm(prompt)
    prompt_l = prompt_s.lower()
    history = history or []
    has_history = bool(history) or bool(previous_prompt)
    has_active_briefing = bool(active_briefing)

    # Empty prompt.
    if not prompt_s:
        return {"outcome": TEXT_ONLY, "hint": "text_only", "confidence": 1.0}

    # Explicit visual request takes top priority.
    if _has_any(prompt_l, _EXPLICIT_MARKERS):
        return {
            "outcome": EXPLICIT_VISUAL,
            "hint": _presentation_hint(prompt_l, EXPLICIT_VISUAL),
            "confidence": 0.95,
        }

    # Conversational acknowledgements stay text-only.
    if _is_conversational(prompt_l):
        return {"outcome": TEXT_ONLY, "hint": "text_only", "confidence": 0.9}

    # Code generation stays code-first.
    if _is_code_request(prompt_l):
        return {"outcome": TEXT_ONLY, "hint": "text_only", "confidence": 0.9}

    # Math without explicit visual stays direct.
    if _is_math_request(prompt_l) and not _has_any(prompt_l, ("graph", "plot", "visual")):
        return {"outcome": TEXT_ONLY, "hint": "text_only", "confidence": 0.85}

    # Simple factoids where a panel adds no value.
    if _is_factoid(prompt_l):
        return {"outcome": TEXT_ONLY, "hint": "text_only", "confidence": 0.8}

    # Strongly referential follow-up phrases -> contextual regardless of history.
    _strong_followup = (
        "explain that", "explain this", "that last", "this point", "last point",
        "tell me more", "elaborate", "go on", "continue", "further", "what about",
    )
    if _has_any(prompt_l, _strong_followup):
        return {
            "outcome": CONTEXTUAL_FOLLOWUP,
            "hint": _presentation_hint(prompt_l, CONTEXTUAL_FOLLOWUP),
            "confidence": 0.8 if (has_history or has_active_briefing) else 0.6,
        }

    # Contextual follow-up: depends on previous discussion/briefing.
    followup_signal = _has_any(prompt_l, _FOLLOWUP_MARKERS)
    if followup_signal and (has_history or has_active_briefing):
        if _word_count(prompt_l) <= 12 or has_active_briefing:
            return {
                "outcome": CONTEXTUAL_FOLLOWUP,
                "hint": _presentation_hint(prompt_l, CONTEXTUAL_FOLLOWUP),
                "confidence": 0.75,
            }

    # Informational question.
    if _is_informational(prompt_l):
        return {
            "outcome": AUTO_BRIEFING,
            "hint": _presentation_hint(prompt_l, AUTO_BRIEFING),
            "confidence": 0.8,
        }

    # Default: keep it simple.
    return {"outcome": TEXT_ONLY, "hint": "text_only", "confidence": 0.5}


def detect_informational_visual(
    prompt: Any,
    history: Any = None,
    active_briefing: Any = None,
    previous_prompt: Any = None,
) -> bool:
    """Boolean helper: True when a briefing should be activated."""
    result = classify_visual_intent(prompt, history, active_briefing, previous_prompt)
    return result["outcome"] in (AUTO_BRIEFING, EXPLICIT_VISUAL)


# Aliases that tests or callers may use.
def decide_presentation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return classify_visual_intent(*args, **kwargs)


def visual_decision(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return classify_visual_intent(*args, **kwargs)
