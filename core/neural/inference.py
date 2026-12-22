#!/usr/bin/env python3
"""
F.R.I.D.A.Y. Neural Network Inference Module

Loads trained checkpoints and makes intent predictions from text utterances.
Designed for CPU-only execution and integration with the Flask backend.

Key functions:
- load_checkpoint: Load a .pt checkpoint file
- predict_intent: Predict intent from text with confidence scores
- get_model_info: Get model metadata and status
- is_model_loaded: Check if a model is currently loaded
"""

import json
import logging
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import torch

from core.neural.model import TinyFeedForwardNN, NetworkConfig
from core.neural.features import extract_text_vector

logger = logging.getLogger("friday.neural_inference")


# ──────────────────────────────────────────────────────────────────────
# Global model state
# ──────────────────────────────────────────────────────────────────────

_loaded_model: Optional[TinyFeedForwardNN] = None
_loaded_config: Optional[NetworkConfig] = None
_loaded_checkpoint: Optional[Dict] = None
_label_to_idx: Dict[str, int] = {}
_idx_to_label: Dict[int, str] = {}
_model_version: str = "unknown"
_is_loaded: bool = False
_device: str = "cpu"
_checkpoint_path: str = ""
# Feature dimension used by the model; mirrors NetworkConfig.input_dim.
INPUT_DIM: int = 128


# ──────────────────────────────────────────────────────────────────────
# Checkpoint loading
# ──────────────────────────────────────────────────────────────────────

def load_checkpoint(filepath: str = "models/intent_router.pt") -> Optional[Dict]:
    """Load a model checkpoint from a .pt file.
    
    Args:
        filepath: Path to the checkpoint file (relative to project root or absolute)
    
    Returns:
        Checkpoint payload dictionary, or None if loading failed
    """
    global _loaded_model, _loaded_config, _loaded_checkpoint
    global _label_to_idx, _idx_to_label, _model_version, _is_loaded, _device
    global _checkpoint_path, INPUT_DIM
    
    ckpt_path = Path(filepath)
    if not ckpt_path.is_file():
        logger.warning(f"Checkpoint not found: {ckpt_path}")
        return None
    
    try:
        _loaded_checkpoint = torch.load(ckpt_path, map_location=_device)
        logger.info(f"Loaded checkpoint from: {ckpt_path.resolve()}")
        _checkpoint_path = str(ckpt_path)
        
        # Extract config
        ckpt_config = _loaded_checkpoint.get("config", {})
        # Version lives at the checkpoint top level in train.py checkpoints.
        _model_version = str(
            _loaded_checkpoint.get("version")
            or (ckpt_config.get("version") if isinstance(ckpt_config, dict) else None)
            or "unknown"
        )
        
        # Extract class mappings: train.py uses class_to_idx/idx_to_class,
        # the desktop_assistant_nn.py lineage uses label_to_idx/idx_to_label.
        _label_to_idx = (
            _loaded_checkpoint.get("class_to_idx")
            or _loaded_checkpoint.get("label_to_idx")
            or {}
        )
        _idx_to_label_raw = (
            _loaded_checkpoint.get("idx_to_class")
            or _loaded_checkpoint.get("idx_to_label")
            or {}
        )
        # idx keys may be strings after JSON round-trips; normalise to int.
        _idx_to_label = {int(k): v for k, v in _idx_to_label_raw.items()}
        
        # Build output dim from class count
        n_classes = len(_label_to_idx) or len(_idx_to_label) or int(
            ckpt_config.get("output_dim", 10)
        )
        
        # Initialize config
        _loaded_config = NetworkConfig(
            input_dim=ckpt_config.get("input_dim", 128),
            hidden_dims=tuple(ckpt_config.get("hidden_dims", [256, 128, 64])),
            output_dim=n_classes,
            activation=ckpt_config.get("activation", "silu"),
            normalization=ckpt_config.get("normalization", "layer_norm"),
            dropout_rate=ckpt_config.get("dropout_rate", 0.1),
            use_residual=ckpt_config.get("use_residual", True),
        )
        INPUT_DIM = _loaded_config.input_dim
        
        # Instantiate model and load weights
        _loaded_model = TinyFeedForwardNN(
            input_dim=_loaded_config.input_dim,
            hidden_dims=_loaded_config.hidden_dims,
            output_dim=_loaded_config.output_dim,
            activation=_loaded_config.activation,
            normalization=_loaded_config.normalization,
            dropout_rate=_loaded_config.dropout_rate,
            use_residual=_loaded_config.use_residual,
        )
        
        state = (
            _loaded_checkpoint.get("model_state_dict")
            or _loaded_checkpoint.get("state_dict")
        )
        if state is None:
            raise KeyError("Checkpoint has no 'model_state_dict' or 'state_dict' entry")
        _loaded_model.load_state_dict(state)
        _loaded_model.eval()
        _loaded_model.to(_device)
        _is_loaded = True
        
        logger.info(
            f"Model loaded: {_model_version}, "
            f"{_loaded_config.output_dim} classes, "
            f"on {_device}"
        )
        
        return _loaded_checkpoint
        
    except Exception as e:
        logger.exception(f"Failed to load checkpoint: {e}")
        _is_loaded = False
        return None


def load_checkpoint_from_path(path: str) -> Optional[Dict]:
    """Load checkpoint from an explicit path, updating the global state.
    
    Args:
        path: Explicit path to checkpoint file
    
    Returns:
        Checkpoint payload or None on failure
    """
    result = load_checkpoint(path)
    if result is not None:
        # Persist the loaded path
        global _loaded_checkpoint
    return result


# ──────────────────────────────────────────────────────────────────────
# Model status and info
# ──────────────────────────────────────────────────────────────────────

def is_model_loaded() -> bool:
    """Check if a model is currently loaded and ready for inference."""
    return _is_loaded and _loaded_model is not None


def get_model_info(checkpoint=None, config_data=None) -> Dict[str, any]:
    """Get metadata about the currently loaded model.

    Accepts optional (checkpoint, config_data) arguments for compatibility
    with the /api/neural/status endpoint call signature; both are optional
    and the live in-memory state is the source of truth.

    Returns dictionary with:
    - loaded / model_loaded: Whether a model is loaded
    - version / model_version: Version string from the checkpoint
    - device / inference_device: Compute device
    - intents / supported_intents: List of supported intent class names
    - intents_count: Number of intent classes
    - checkpoint_path: Path the checkpoint was loaded from
    - last_training: Training date from the checkpoint (if available)
    - metrics_available: Whether saved metrics exist on disk
    - input_dim, hidden_dims, activation: Architecture details
    """
    metrics_available = Path("models/intent_router_metrics.json").is_file()

    if not _is_loaded or _loaded_model is None:
        return {
            "loaded": False,
            "model_loaded": False,
            "version": "unknown",
            "model_version": "unknown",
            "framework": "pytorch",
            "device": "cpu",
            "inference_device": "cpu",
            "intents": [],
            "supported_intents": [],
            "intents_count": 0,
            "checkpoint_path": "",
            "last_training": "unknown",
            "metrics_available": metrics_available,
            "input_dim": 128,
        }

    intent_labels = list(_idx_to_label.values()) if _idx_to_label else []
    last_training = "unknown"
    if isinstance(_loaded_checkpoint, dict):
        last_training = str(
            _loaded_checkpoint.get("training_date")
            or _loaded_checkpoint.get("last_training")
            or "unknown"
        )

    info = {
        "loaded": True,
        "model_loaded": True,
        "version": _model_version,
        "model_version": _model_version,
        "framework": "pytorch",
        "device": str(_device),
        "inference_device": str(_device),
        "intents": intent_labels,
        "supported_intents": intent_labels,
        "intents_count": len(intent_labels),
        "checkpoint_path": _checkpoint_path,
        "last_training": last_training,
        "metrics_available": metrics_available,
        "input_dim": _loaded_config.input_dim if _loaded_config else 128,
        "hidden_dims": list(_loaded_config.hidden_dims) if _loaded_config else [256, 128, 64],
        "activation": _loaded_config.activation if _loaded_config else "silu",
    }
    return info


# ──────────────────────────────────────────────────────────────────────
# Intent prediction
# ──────────────────────────────────────────────────────────────────────

def predict_intent(text: str, return_activation: bool = False) -> Dict[str, any]:
    """Predict intent from a text utterance using the loaded neural network.
    
    Args:
        text: The user's utterance/text command
        return_activation: If True, include the feature vector activation
    
    Returns:
        Dictionary with prediction results:
        - intent: Predicted intent class name
        - confidence: Softmax probability for the predicted class (0-1)
        - score_margin: Margin between top and second-best class
        - model_version: Version string
        - model_loaded: Whether a model is currently loaded
        - device: Compute device used
        - Optional: activation_vector: feature vector (if return_activation=True)
    """
    if not _is_loaded or _loaded_model is None:
        return {
            "intent": "unknown_or_ambiguous",
            "confidence": 0.0,
            "score_margin": 0.0,
            "model_version": _model_version,
            "model_loaded": False,
            "device": "cpu",
        }
    
    try:
        # Extract feature vector from text
        vector = extract_text_vector(text, target_dim=INPUT_DIM)
        vector_t = torch.tensor(vector, dtype=torch.float32).unsqueeze(0)  # (1, 128)
        
        # Forward pass
        with torch.no_grad():
            logits = _loaded_model.forward(vector_t.to(_device))  # (1, output_dim)
        
        # Softmax probabilities
        probs = torch.softmax(logits, dim=-1).squeeze(0)  # (output_dim,)
        
        # Top-k results
        top_idx = int(torch.argmax(probs).item())
        top_prob = float(probs[top_idx].item())
        
        # Get second-best probability
        # Remove the top index and find the new max
        masked_probs = probs.clone()
        masked_probs[top_idx] = -1  # Suppress top prediction
        second_idx = int(torch.argmax(masked_probs).item())
        second_prob = float(masked_probs[second_idx].item())
        
        # Margin = prob_diff between best and second-best
        margin = top_prob - second_prob
        
        # Map index to label
        predicted_label = _idx_to_label.get(top_idx, "unknown_or_ambiguous")
        
        # Build result
        result = {
            "intent": predicted_label,
            "confidence": round(top_prob, 6),
            "score_margin": round(margin, 6),
            "model_version": _model_version,
            "model_loaded": True,
            "device": str(_device),
        }
        
        # Optionally include activation vector
        if return_activation:
            result["activation_vector"] = vector
        
        return result
        
    except Exception as e:
        logger.exception("Prediction failed")
        return {
            "intent": "unknown_or_ambiguous",
            "confidence": 0.0,
            "score_margin": 0.0,
            "model_version": _model_version,
            "model_loaded": _is_loaded,
            "device": str(_device),
            "error": str(e),
        }


# ──────────────────────────────────────────────────────────────────────
# Batch prediction
# ──────────────────────────────────────────────────────────────────────

def predict_batch(texts: list[str]) -> list[Dict[str, any]]:
    """Predict intents for a batch of text inputs.
    
    Args:
        texts: List of utterance strings
    
    Returns:
        List of prediction result dictionaries
    """
    if not _is_loaded or _loaded_model is None:
        return [
            {
                "intent": "unknown_or_ambiguous",
                "confidence": 0.0,
                "score_margin": 0.0,
                "model_version": _model_version,
                "model_loaded": False,
                "device": "cpu",
            }
            for _ in texts
        ]
    
    results = []
    _loaded_model.eval()
    
    with torch.no_grad():
        # Process all texts
        vectors = []
        for text in texts:
            vector = extract_text_vector(text, target_dim=INPUT_DIM)
            vectors.append(vector)
        
        if vectors:
            vector_t = torch.tensor(vectors, dtype=torch.float32)  # (n, 128)
            logits = _loaded_model.forward(vector_t.to(_device))
            probs = torch.softmax(logits, dim=-1)
            
            # Get top predictions for each
            for i in range(len(texts)):
                prob_i = probs[i]
                top_idx = int(torch.argmax(prob_i).item())
                top_prob = float(prob_i[top_idx].item())
                
                # Margin
                masked = prob_i.clone()
                masked[top_idx] = -1
                second_prob = float(torch.max(masked).item())
                margin = top_prob - second_prob
                
                predicted_label = _idx_to_label.get(top_idx, "unknown_or_ambiguous")
                
                results.append({
                    "intent": predicted_label,
                    "confidence": round(top_prob, 6),
                    "score_margin": round(margin, 6),
                    "model_version": _model_version,
                    "model_loaded": True,
                    "device": str(_device),
                })
    
    return results


# ──────────────────────────────────────────────────────────────────────
# Module initialization
# ──────────────────────────────────────────────────────────────────────

def init_model(checkpoint_path: str = "models/intent_router.pt") -> bool:
    """Initialize the global model by loading the checkpoint.
    
    Should be called once at application startup.
    
    Args:
        checkpoint_path: Path to the .pt checkpoint file
    
    Returns:
        True if model was successfully loaded, False otherwise
    """
    global _is_loaded, _device
    
    _device = torch.device("cpu")
    
    result = load_checkpoint(checkpoint_path)
    if result is not None and _is_loaded:
        print(f"[OK] Neural network initialized: {_model_version} on {_device}")
        print(f"  Supported intents: {len(_idx_to_label)} classes")
        return True
    else:
        print(f"[WARN] Neural network not available (checkpoint: {checkpoint_path})")
        print("  Falling back to Gemini for intent classification")
        return False


# ──────────────────────────────────────────────────────────────────────
# Module-level exports
# ──────────────────────────────────────────────────────────────────────

__all__ = [
    "load_checkpoint",
    "load_checkpoint_from_path",
    "is_model_loaded",
    "get_model_info",
    "predict_intent",
    "predict_batch",
    "init_model",
    "INPUT_DIM",
]

# Default: try to initialize on import (but don't fail if checkpoint missing)
_init_result = init_model()
if not _init_result:
    logger.info("Neural model not available at startup - will be loaded on demand or fallback to Gemini")