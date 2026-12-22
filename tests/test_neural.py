"""Tests for the neural intent-classification integration.

Covers the acceptance-criteria behaviors:
- correct predictions on in-distribution inputs
- unknown / out-of-distribution intents fall back to Gemini routing
- missing checkpoint degrades gracefully (no crash, model_loaded=False)
- malformed API input returns 400, not 500
- fallback: brain response carries advisory metadata without bypassing gates
"""

import asyncio
import pytest

from core.neural.inference import (
    init_model,
    predict_intent,
    get_model_info,
    is_model_loaded,
)


CHECKPOINT = "models/intent_router.pt"


def test_checkpoint_loads_and_model_reports_loaded():
    ok = init_model(CHECKPOINT)
    assert ok is True
    assert is_model_loaded() is True
    info = get_model_info()
    assert info["loaded"] is True
    assert info["intents_count"] == 10


def test_correct_prediction_in_distribution():
    init_model(CHECKPOINT)
    result = predict_intent("open terminal")
    assert result["intent"] == "open_app"
    assert 0.0 <= result["confidence"] <= 1.0
    assert result["model_loaded"] is True


def test_another_correct_prediction():
    init_model(CHECKPOINT)
    result = predict_intent("take a screenshot")
    assert result["intent"] == "screen_capture"
    assert result["confidence"] > 0.5


def test_out_of_distribution_routes_to_gemini():
    """Low-confidence / ambiguous input must route to the Gemini fallback."""
    init_model(CHECKPOINT)
    from core.neural.router import get_router

    target, result = get_router().route("what is the airspeed of an unladen swallow")
    # Either low confidence routes to gemini, or unsupported intent -> gemini.
    assert target == "gemini"
    assert result.intent not in ("calendar_event",) or result.confidence < 0.85


def test_malformed_input_returns_400_not_500():
    from app import create_app

    app = create_app()
    with app.test_client() as client:
        r = client.post("/api/neural/predict", json={})
        assert r.status_code == 400
        assert r.get_json()["status"] == "ERROR"

        r = client.post("/api/neural/predict", json={"text": "   "})
        assert r.status_code == 400


def test_predict_endpoint_happy_path():
    from app import create_app

    app = create_app()
    with app.test_client() as client:
        r = client.post("/api/neural/predict", json={"text": "open terminal"})
        assert r.status_code == 200
        data = r.get_json()
        assert data["status"] == "SUCCESS"
        assert data["prediction"]["intent"] == "open_app"


def test_missing_checkpoint_degrades_gracefully(monkeypatch, tmp_path):
    """A missing checkpoint must not crash: model reports not loaded."""
    import core.neural.inference as inf

    # Simulate a cold start where only the (missing) checkpoint exists:
    # clear any previously-loaded model so state reflects a fresh process.
    inf._is_loaded = False
    inf._loaded_model = None

    missing = str(tmp_path / "does_not_exist.pt")
    ok = init_model(missing)
    assert ok is False
    assert is_model_loaded() is False
    # Predictions degrade to unknown, no exception.
    result = predict_intent("open terminal")
    assert result["intent"] == "unknown_or_ambiguous"
    assert result["model_loaded"] is False
    # Restore the real model for other tests.
    init_model(CHECKPOINT)


def test_brain_think_carries_neural_advisory_and_preserves_gates():
    """The patched think must attach neural metadata AND still hit the
    original confirmation gate (WAITING_FOR_USER_APPROVAL) for risky prompts.
    """
    from app import create_app

    create_app()  # applies the neural patch to FridayBrain
    from core.brain import FridayBrain
    from core.neural.brain_integration import _neural_advisory

    assert hasattr(FridayBrain, "_neural_original_think")

    # Advisory metadata is produced for a supported intent.
    adv = _neural_advisory("open terminal")
    assert adv is not None
    assert adv["intent"] == "open_app"

    # A risky prompt still triggers the confirmation gate through the
    # original think (neural never bypasses authorization).
    class _StubBrain(FridayBrain):
        def __init__(self):  # bypass heavy __init__
            self.self_awareness = None
            self.pending_prompt = None
            self.pending_tool_calls = []
            self._turn_lock = asyncio.Lock()
            self._active_turn = None
            self.memory = None

    brain = _StubBrain.__new__(_StubBrain)
    brain.self_awareness = None
    brain.pending_prompt = None
    brain.pending_tool_calls = []
    brain._turn_lock = asyncio.Lock()
    brain._active_turn = None

    # delete the files on my desktop (risky) -> must require approval
    resp = asyncio.run(brain.think("delete the files on my desktop"))
    assert resp["status"] == "WAITING_FOR_USER_APPROVAL"
    # Neural advisory is attached alongside the gate response.
    assert "neural" in resp
