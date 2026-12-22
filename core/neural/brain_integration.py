"""Neural intent integration with FridayBrain.

Connects the NeuralRouter to the running assistant flow so that the brain
genuinely calls the local neural inference path on each prompt, while the
original Gemini pipeline — including every confirmation gate and tool-approval
check — is completely preserved.

Design (safety-first):
- ``think()`` is wrapped with an async pre-step that runs the neural router
  and records its prediction as *advisory metadata* on the response.
- The neural model never executes a tool, never bypasses a confirmation gate,
  and never replaces the Gemini path. If the router is unavailable, errors, or
  is unconfident, the original ``think()`` runs untouched (graceful fallback).
- All existing approval gates in ``core/brain.py`` (``_RISKY_TOOLS``,
  ``requires_confirmation``) remain the authority for any side effect.
"""

import logging
from typing import Any, Dict, Optional

logger = logging.getLogger("friday.neural_brain_integration")

# ──────────────────────────────────────────────────────────────────────
# Global neural integration state
# ──────────────────────────────────────────────────────────────────────

_neural_router: Optional[Any] = None
_neural_enabled: bool = False


def init_neural_integration() -> None:
    """Initialize the global neural router.

    Sets up the router singleton and reports (without raising) whether the
    trained checkpoint is available. Safe to call at app startup; a missing
    checkpoint or import failure simply disables neural routing.
    """
    global _neural_router, _neural_enabled

    try:
        from core.neural.router import get_router

        _neural_router = get_router()
        _neural_enabled = bool(getattr(_neural_router, "model_loaded", False))
        logger.info(
            "Neural integration %s (model %s)",
            "enabled" if _neural_enabled else "disabled",
            getattr(_neural_router, "model_version", "unknown") if _neural_enabled else "not loaded",
        )
    except Exception:
        logger.exception("Failed to initialize neural integration; falling back to Gemini-only")
        _neural_enabled = False


def is_neural_enabled() -> bool:
    """Whether the neural router is loaded and ready."""
    return _neural_enabled and _neural_router is not None


def get_neural_router() -> Optional[Any]:
    """Return the global neural router, or None if not initialized."""
    return _neural_router


# ──────────────────────────────────────────────────────────────────────
# Advisory neural prediction (never executes anything)
# ──────────────────────────────────────────────────────────────────────

def _neural_advisory(prompt: str) -> Optional[Dict[str, Any]]:
    """Run the neural router and return advisory metadata (or None).

    Returns a dict with the predicted intent, confidence, margin, and routing
    target. This is purely informational — it does not decide tool execution.
    Any error results in None so the caller falls back to the normal path.
    """
    if not is_neural_enabled():
        return None

    try:
        target, result = _neural_router.route(prompt)
        return {
            "intent": getattr(result, "intent", "unknown_or_ambiguous"),
            "confidence": round(float(getattr(result, "confidence", 0.0)), 4),
            "margin": round(float(getattr(result, "margin", 0.0)), 4),
            "routed_to": target,  # "local" or "gemini" per thresholds
            "model_loaded": bool(getattr(result, "model_loaded", False)),
            "model_version": getattr(result, "model_version", "unknown"),
        }
    except Exception:
        logger.exception("Neural advisory prediction failed; continuing without it")
        return None


# ──────────────────────────────────────────────────────────────────────
# Brain patching (async-safe wrapper preserving all gates)
# ──────────────────────────────────────────────────────────────────────

def patch_brain_think() -> None:
    """Wrap ``FridayBrain.think`` with neural advisory pre-routing.

    The wrapper:
      1. Runs the neural router (advisory only) and captures its prediction.
      2. AWAITS the ORIGINAL ``think()`` — every confirmation gate, tool
         approval check, and the full Gemini fallback path are preserved.
      3. Attaches the neural prediction under the ``neural`` response key for
         transparency (dashboard/tests can surface it truthfully).

    If the neural model is unavailable or the prediction fails, the original
    ``think()`` still runs — behavior is identical to the un-patched brain.
    """
    global _neural_enabled

    if not _neural_enabled:
        return

    # Import lazily to avoid a circular import at package load time.
    from core.brain import FridayBrain

    # Backup the original coroutine function exactly once.
    original_think = getattr(FridayBrain, "_neural_original_think", None)
    if original_think is None:
        original_think = FridayBrain.think
        FridayBrain._neural_original_think = original_think

    async def _neural_think(self, prompt: str):
        advisory = _neural_advisory(prompt)
        response = await original_think(self, prompt)
        if advisory is not None and isinstance(response, dict):
            response["neural"] = advisory
        return response

    FridayBrain.think = _neural_think  # type: ignore[method-assign]
    logger.info("Patched FridayBrain.think with neural advisory pre-routing")


def restore_brain_think() -> None:
    """Restore the original ``FridayBrain.think`` (removes the neural wrapper)."""
    from core.brain import FridayBrain

    original_think = getattr(FridayBrain, "_neural_original_think", None)
    if original_think is not None:
        FridayBrain.think = original_think
        del FridayBrain._neural_original_think
        logger.info("Restored original FridayBrain.think")
    else:
        logger.warning("No original think backup found; nothing to restore")


__all__ = [
    "init_neural_integration",
    "is_neural_enabled",
    "get_neural_router",
    "patch_brain_think",
    "restore_brain_think",
]
