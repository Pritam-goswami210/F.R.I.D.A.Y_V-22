"""Flask API routes for neural network inference endpoints.

Provides the endpoint contract described in the implementation guide:
- GET /api/neural/status
- POST /api/neural/predict
- GET /api/neural/metrics
- POST /api/neural/benchmark
"""

import logging
import time
import json
from pathlib import Path
from typing import Any, Dict, Optional

from flask import jsonify, request

from core.neural import get_router, NeuralRouter, PredictionResult

logger = logging.getLogger("friday.neural_api")


# ──────────────────────────────────────────────────────────────────────
# Global router instance (lazy-loaded)
# ──────────────────────────────────────────────────────────────────────

_router: Optional[NeuralRouter] = None


def _get_router() -> NeuralRouter:
    """Lazily create and return the global neural router instance."""
    global _router
    if _router is None:
        _router = get_router()
    return _router


# ──────────────────────────────────────────────────────────────────────
# Register all neural endpoints on a Flask app
# ──────────────────────────────────────────────────────────────────────


def register_neural_routes(app) -> None:
    """Register all neural endpoints on the given Flask Flask app."""

    @app.get("/api/neural/status")
    def neural_status():
        """Report genuine information about the neural subsystem.

        Returns checkpoint availability, model version, supported intents,
        and inference device.
        """
        router = _get_router()

        # Check if checkpoint exists
        ckpt_path = Path("models/intent_router.pt")
        checkpoint_available = ckpt_path.is_file()

        # Read metadata if available
        metadata_path = Path("models/intent_router_metadata.json")
        metadata = None
        if metadata_path.is_file():
            try:
                import json as _json
                metadata = _json.loads(metadata_path.read_text(encoding="utf-8"))
            except Exception:
                metadata = None

        # Determine device
        device = "cpu"
        if router.model_loaded and router.model is not None:
            try:
                device = str(router.model.device)
            except Exception:
                pass

        return jsonify(
            {
                "status": "ok" if router.model_loaded else "unavailable",
                "checkpoint_available": checkpoint_available,
                "model_version": router.model_version if router.model_loaded else "unknown",
                "supported_intents": (
                    list(router.idx_to_label.values())
                    if router.model_loaded
                    else []
                ),
                "inference_device": device,
                "model_loaded": router.model_loaded,
                "num_classes": len(router.idx_to_label) if router.model_loaded else 0,
                "confidence_thresholds": {
                    "high": router.confidence_high,
                    "medium": router.confidence_medium,
                },
            }
        )

    @app.post("/api/neural/predict")
    def neural_predict():
        """Call the actual loaded, trained model and return prediction.

        Expects JSON body: {"text": "user utterance"} or {"vector": [...]}.
        Returns predicted intent, confidence, margin, and model version.
        """
        router = _get_router()

        if not router.model_loaded:
            return jsonify(
                {
                    "status": "error",
                    "message": "Neural model not loaded. Train and save a checkpoint first.",
                }
            ), 503

        try:
            payload = request.get_json(silent=True) or {}
            text = (payload.get("text") or "").strip()

            if not text:
                return jsonify(
                    {"status": "error", "message": "No text provided for prediction."}
                ), 400

            # Perform prediction
            result: PredictionResult = router.predict(text)

            return jsonify(
                {
                    "status": "success",
                    "intent": result.intent,
                    "confidence": result.confidence,
                    "margin": result.margin,
                    "model_version": result.model_version,
                    "model_loaded": result.model_loaded,
                    "activation_vector": (
                        result.activation_vector.tolist()
                        if result.activation_vector is not None
                        else None
                    ),
                }
            )

        except Exception as e:
            logger.exception("Neural predict endpoint failed")
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.get("/api/neural/metrics")
    def neural_metrics():
        """Read genuine saved training/evaluation results.

        Returns training history, validation metrics, and test set performance.
        """
        metadata_path = Path("models/intent_router_metadata.json")
        if not metadata_path.is_file():
            return jsonify(
                {
                    "status": "no_data",
                    "message": "No training metadata found. Train a model first.",
                }
            )

        try:
            import json as _json
            metadata = _json.loads(metadata_path.read_text(encoding="utf-8"))
            return jsonify({"status": "ok", "metadata": metadata})
        except Exception as e:
            logger.exception("Failed to read neural metrics")
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.post("/api/neural/benchmark")
    def neural_benchmark():
        """Measure real inference using a defined sample count, warm-up period, and timing procedure.

        Expects JSON body: {"num_samples": int, "warmup": int, "return_activations": bool}.
        Returns p50, p90, p99 latency and throughput statistics.
        """
        router = _get_router()

        if not router.model_loaded:
            return jsonify(
                {"status": "error", "message": "Neural model not loaded."}, 503
            )

        try:
            payload = request.get_json(silent=True) or {}
            num_samples = int(payload.get("num_samples", 100))
            warmup = int(payload.get("warmup", 10))

            import numpy as np
            import torch
            from torch import inference_mode

            # Create synthetic test inputs (fixed feature vectors)
            test_vectors = np.random.randn(num_samples, 128).astype(np.float32)

            # Warmup passes
            with inference_mode():
                for _ in range(max(warmup, 1)):
                    if len(test_vectors) > 0:
                        _ = router.model.forward(test_vectors[:1])

            # Benchmark actual inference
            latencies_ms: list[float] = []

            with inference_mode():
                for i in range(num_samples):
                    t0 = time.perf_counter()
                    _ = router.model.forward(test_vectors[i : i + 1])
                    t1 = time.perf_counter()
                    latencies_ms.append((t1 - t0) * 1000.0)

            import numpy as onp

            lat_arr = np.array(latencies_ms, dtype=np.float64)

            metrics = {
                "p50_ms": float(onp.percentile(lat_arr, 50)),
                "p90_ms": float(onp.percentile(lat_arr, 90)),
                "p99_ms": float(onp.percentile(lat_arr, 99)),
                "mean_ms": float(onp.mean(lat_arr)),
                "std_ms": float(onp.std(lat_arr)),
                "min_ms": float(onp.min(lat_arr)),
                "max_ms": float(onp.max(lat_arr)),
                "throughput_samples_per_sec": (
                    float(num_samples / sum(latencies_ms) * 1000.0) if latencies_ms else 0.0
                ),
                "num_samples": num_samples,
                "warmup": warmup,
                "device": str(router.model.device) if router.model is not None else "unknown",
            }

            return jsonify({"status": "ok", "metrics": metrics})

        except Exception as e:
            logger.exception("Neural benchmark endpoint failed")
            return jsonify({"status": "error", "message": str(e)}), 500