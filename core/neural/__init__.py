"""F.R.I.D.A.Y. Neural Network package.

Provides the trained intent classifier, feature extractors, and router
integrated with the existing assistant brain and tool system.

Key components:
- NeuralNet: PyTorch feedforward model ( reused from desktop_assistant_nn.py )
- TextFeatureExtractor / AudioFeatureConverter: Text/audio → 128-D vector
- NeuralRouter: Prediction + routing with Gemini fallback
- save_checkpoint / load_checkpoint: Checkpoint I/O
- extract_text_vector / extract_audio_vector: Feature extraction helpers
"""

from core.neural.model import NeuralNet, DenseBlock, NetworkConfig, save_checkpoint, load_checkpoint  # noqa: F401
from core.neural.config import to_python_config, to_network_config_state, DEFAULT_NETWORK_CONFIG, auto_config  # noqa: F401
from core.neural.router import NeuralRouter, PredictionResult, get_router, predict_intent, route_input  # noqa: F401
from core.neural.features import extract_text_vector, extract_audio_vector  # noqa: F401

# Package-level convenience re-exports
__all__ = [
    "NeuralNet",
    "DenseBlock",
    "NetworkConfig",
    "save_checkpoint",
    "load_checkpoint",
    "NeuralRouter",
    "PredictionResult",
    "get_router",
    "predict_intent",
    "route_input",
    "extract_text_vector",
    "extract_audio_vector",
    "to_python_config",
    "to_network_config_state",
    "DEFAULT_NETWORK_CONFIG",
    "auto_config",
]