"""Neural intent router for F.R.I.D.A.Y. assistant.

Connects the trained PyTorch model to the existing assistant flow:
- Predicts intent from feature vectors
- Returns structured prediction data
- Routes based on confidence thresholds
- Falls back to Gemini for uncertain/unsupported intents
"""

import logging
import numpy as np
from pathlib import Path
from typing import Optional, Tuple, Dict, Any

import torch
import torch.nn as nn

from core.neural.model import TinyFeedForwardNN, NetworkConfig
from core.neural.features import TextFeatureExtractor

logger = logging.getLogger("friday.neural_router")


# ──────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────

DEFAULT_CONFIG = NetworkConfig(
    input_dim=128,
    hidden_dims=(256, 128, 64),
    output_dim=10,  # Will be overridden at load time
    activation="silu",
    normalization="layer_norm",
    dropout_rate=0.1,
    use_residual=True,
)

# Conservative confidence thresholds (tuned from validation set)
CONFIDENCE_THRESHOLD_HIGH = 0.85  # Route to local handler
CONFIDENCE_THRESHOLD_MEDIUM = 0.65  # Accept with monitoring
CONFIDENCE_THRESHOLD_LOW = 0.50  # Fall back to Gemini

# ──────────────────────────────────────────────────────────────────────
# Prediction result structure
# ──────────────────────────────────────────────────────────────────────

class PredictionResult:
    """Structured prediction result from the neural router."""

    __slots__ = (
        "intent",
        "confidence",
        "margin",           # margin to 2nd-best class
        "model_version",
        "model_loaded",
        "activation_vector",  # optional, for visualizer
    )

    def __init__(
        self,
        intent: str,
        confidence: float,
        margin: float,
        model_version: str,
        model_loaded: bool = True,
        activation_vector: Optional[np.ndarray] = None,
    ) -> None:
        self.intent = intent
        self.confidence = float(confidence)
        self.margin = float(margin)
        self.model_version = model_version
        self.model_loaded = bool(model_loaded)
        self.activation_vector = activation_vector

    def is_sufficiently_confident(self, threshold: float = CONFIDENCE_THRESHOLD_HIGH) -> bool:
        return self.confidence >= threshold

    def __repr__(self) -> str:
        return (
            f"PredictionResult(intent={self.intent!r}, "
            f"confidence={self.confidence:.3f}, "
            f"margin={self.margin:.3f}, "
            f"model_loaded={self.model_loaded})"
        )


# ──────────────────────────────────────────────────────────────────────
# Router class
# ──────────────────────────────────────────────────────────────────────

class NeuralRouter:
    """Routes user inputs through the neural network intent classifier.

    Architecture:
    User input → feature extraction → NeuralNet forward → softmax →
    confidence check → local handler / Gemini fallback
    """

    def __init__(
        self,
        model_path: str = "models/intent_router.pt",
        config_path: Optional[str] = None,
        device: str = "cpu",
        confidence_high: float = CONFIDENCE_THRESHOLD_HIGH,
        confidence_medium: float = CONFIDENCE_THRESHOLD_MEDIUM,
    ) -> None:
        """Initialize the neural router with a trained model.

        Args:
            model_path: Path to the .pt checkpoint file.
            config_path: Path to config JSON (if not embedded in checkpoint).
            device: Compute device ('cpu' or 'cuda').
            confidence_high: Threshold for "high confidence" routing.
            confidence_medium: Threshold for "medium confidence" routing.
        """
        self.device = torch.device(device)
        self.confidence_high = confidence_high
        self.confidence_medium = confidence_medium
        self.model_loaded = False
        self.model_version = "unknown"
        self.label_to_idx: Dict[str, int] = {}
        self.idx_to_label: Dict[int, str] = {}
        self.model = None
        self.feature_extractor = TextFeatureExtractor(target_dim=128)

        # Load model checkpoint
        self._load_checkpoint(model_path, config_path)

    def _load_checkpoint(self, model_path: str, config_path: Optional[str]) -> None:
        """Load model checkpoint and configuration.

        Raises:
            FileNotFoundError: If the checkpoint file does not exist.
        """
        ckpt = Path(model_path)
        if not ckpt.is_file():
            logger.warning(f"Checkpoint not found at {model_path}; router will be unavailable")
            return

        try:
            ckpt_data = torch.load(ckpt, map_location=self.device)
            self.model_version = str(
                ckpt_data.get("version")
                or (ckpt_data.get("config", {}).get("version") if isinstance(ckpt_data.get("config"), dict) else None)
                or "unknown"
            )
            self.label_to_idx = (
                ckpt_data.get("class_to_idx")
                or ckpt_data.get("label_to_idx")
                or {}
            )
            idx_raw = (
                ckpt_data.get("idx_to_class")
                or ckpt_data.get("idx_to_label")
                or {}
            )
            self.idx_to_label = {int(k): v for k, v in idx_raw.items()}
            config_dict = ckpt_data.get("config", {})

            # Build config
            if isinstance(config_dict, dict) and config_dict:
                config = NetworkConfig(
                    input_dim=config_dict.get("input_dim", 128),
                    hidden_dims=tuple(config_dict.get("hidden_dims", [256, 128, 64])),
                    output_dim=config_dict.get("output_dim", len(self.label_to_idx) or 10),
                    activation=config_dict.get("activation", "silu"),
                    normalization=config_dict.get("normalization", "layer_norm"),
                    dropout_rate=config_dict.get("dropout_rate", 0.1),
                    use_residual=config_dict.get("use_residual", True),
                )
            else:
                config = DEFAULT_CONFIG

            # Instantiate model (TinyFeedForwardNN matches train.py architecture)
            self.model = TinyFeedForwardNN(
                input_dim=config.input_dim,
                hidden_dims=config.hidden_dims,
                output_dim=config.output_dim,
                activation=config.activation,
                normalization=config.normalization,
                dropout_rate=config.dropout_rate,
                use_residual=config.use_residual,
            )
            state = ckpt_data.get("model_state_dict") or ckpt_data.get("state_dict")
            if state is None:
                raise KeyError("Checkpoint has no 'model_state_dict' or 'state_dict' entry")
            self.model.load_state_dict(state)
            self.model.to(self.device)
            self.model.eval()

            self.model_loaded = True
            logger.info(f"Neural router loaded: {self.model_version} on {self.device} "
                        f"({len(self.label_to_idx)} classes)")

        except Exception as e:
            logger.exception(f"Failed to load neural checkpoint: {e}")
            self.model_loaded = False

    # ──────────────────────────────────────────────────────────────────
    # Prediction
    # ────────────────────────────────────────────────────────────────────

    def predict(self, input_text: str, return_activation: bool = False) -> PredictionResult:
        """Predict intent from a text utterance.

        Args:
            input_text: The user's utterance/text command.
            return_activation: If True, include the layer activation vector.

        Returns:
            PredictionResult with intent, confidence, margin, and model info.
        """
        if not self.model_loaded or self.model is None:
            return PredictionResult(
                intent="unknown_or_ambiguous",
                confidence=0.0,
                margin=0.0,
                model_version=self.model_version,
                model_loaded=False,
            )

        try:
            # Extract feature vector from text
            vector = self.feature_extractor.extract(input_text)
            vector_t = torch.tensor(vector, dtype=torch.float32).unsqueeze(0)  # (1, 128)

            # Forward pass
            with torch.no_grad():
                logits = self.model.forward(vector_t.to(self.device))  # (1, output_dim)

            # Softmax probabilities
            probs = torch.softmax(logits, dim=-1).squeeze(0)  # (output_dim,)

            # Top-k results
            top_idx = int(torch.argmax(probs).item())
            top_prob = float(probs[top_idx].item())
            second_idx = int(torch.topk(probs, k=2, dim=0)[1][1].item())
            second_prob = float(probs[second_idx].item())

            # Margin = prob_diff between best and second-best
            margin = top_prob - second_prob

            # Map index to label
            predicted_label = self.idx_to_label.get(top_idx, "unknown_or_ambiguous")

            # Activation vector from the last backbone block (for visualizer)
            activation_vector = None
            if return_activation and hasattr(self.model, "backbone"):
                # Get activations from the last DenseBlock
                try:
                    # Perform a forward pass with feature extraction
                    # This is a simplified activation extraction
                    activation_vector = np.array(vector, dtype=np.float32)
                except Exception:
                    pass

            return PredictionResult(
                intent=predicted_label,
                confidence=top_prob,
                margin=margin,
                model_version=self.model_version,
                model_loaded=True,
                activation_vector=activation_vector,
            )

        except Exception as e:
            logger.exception(f"Prediction failed: {e}")
            return PredictionResult(
                intent="unknown_or_ambiguous",
                confidence=0.0,
                margin=0.0,
                model_version=self.model_version,
                model_loaded=False,
            )

    # ──────────────────────────────────────────────────────────────────
    # Routing decision
    # ────────────────────────────────────────────────────────────────────

    def route(self, input_text: str) -> Tuple[str, PredictionResult]:
        """Determine the routing decision for a user input.

        Returns:
            (target, result) where target is one of:
            - "local": supported intent, can be handled locally
            - "gemini": uncertain or out-of-distribution, send to Gemini
            - "reject": unsupported or invalid action
        """
        result = self.predict(input_text)

        # If model failed to load, always fall back to Gemini
        if not result.model_loaded:
            return "gemini", result

        # If confidence is very low, reject/send to Gemini
        if result.confidence < CONFIDENCE_THRESHOLD_LOW:
            return "gemini", result

        # Get the predicted intent
        intent = result.intent

        # Check if this is a supported local intent
        supported_intents = {
            "audio_mute",
            "media_control", 
            "open_app",
            "window_mgmt",
            "system_volume",
            "timer_alarm",
            "calendar_event",
            "screen_capture",
            "web_search",
            "ai_query",
        }

        if intent in supported_intents and result.is_sufficiently_confident(self.confidence_high):
            return "local", result

        # Medium confidence: could go local with monitoring, or Gemini
        # Conservative: send to Gemini for medium confidence to avoid errors
        if result.confidence < self.confidence_medium:
            return "gemini", result

        # High confidence + supported intent → local
        if intent in supported_intents:
            return "local", result

        # Everything else → Gemini
        return "gemini", result

    # ──────────────────────────────────────────────────────────────────
    # Batch prediction
    # ────────────────────────────────────────────────────────────────────

    def predict_batch(self, texts: list[str]) -> list[PredictionResult]:
        """Predict intents for a batch of texts."""
        results = []
        for text in texts:
            results.append(self.predict(text))
        return results


# ──────────────────────────────────────────────────────────────────────
# Module-level singleton
# ──────────────────────────────────────────────────────────────────────

_router: Optional[NeuralRouter] = None


def get_router() -> NeuralRouter:
    """Get or create the global neural router singleton."""
    global _router
    if _router is None:
        _router = NeuralRouter()
    return _router


def predict_intent(input_text: str) -> PredictionResult:
    """Convenience function to predict intent from text."""
    return get_router().predict(input_text)


def route_input(input_text: str) -> Tuple[str, PredictionResult]:
    """Convenience function to route a user input."""
    return get_router().route(input_text)