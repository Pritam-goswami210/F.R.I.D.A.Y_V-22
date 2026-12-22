"""Network configuration for the F.R.I.D.A.Y. neural router.

This module is the canonical home of ``NetworkConfig``. It has NO imports
from ``core.neural.model`` — that import used to create a circular
dependency (model.py imported NetworkConfig from here while this module
imported DenseBlock/NeuralNet from model.py), which broke every import of
the ``core.neural`` package at runtime.

It maps between the TypeScript NetworkConfigState (camelCase) and the
Python NetworkConfig dataclass (snake_case), matching the original
neural-network/desktop_assistant_nn.py definitions.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple


# ──────────────────────────────────────────────────────────────────────
# Canonical NetworkConfig dataclass
# ──────────────────────────────────────────────────────────────────────

@dataclass
class NetworkConfig:
    """Architecture configuration for the intent-classifier network.

    Mirrors the TypeScript ``NetworkConfigState`` and the dataclass from
    neural-network/desktop_assistant_nn.py so trained checkpoints and the
    dashboard agree on the architecture.
    """

    input_dim: int = 128
    hidden_dims: Tuple[int, ...] = (256, 128, 64)
    output_dim: int = 10
    activation: str = "silu"
    normalization: str = "layer_norm"
    dropout_rate: float = 0.1
    use_residual: bool = True

    def __post_init__(self) -> None:
        # Accept lists from JSON/checkpoints and normalize to tuple.
        if isinstance(self.hidden_dims, list):
            self.hidden_dims = tuple(self.hidden_dims)

    def validate(self) -> None:
        """Raise ValueError when the configuration is not trainable."""
        if self.input_dim <= 0:
            raise ValueError(f"input_dim must be positive, got {self.input_dim}")
        if not self.hidden_dims:
            raise ValueError("hidden_dims must not be empty")
        if any(int(d) <= 0 for d in self.hidden_dims):
            raise ValueError(f"hidden_dims must be positive, got {self.hidden_dims}")
        if self.output_dim <= 0:
            raise ValueError(f"output_dim must be positive, got {self.output_dim}")
        if self.activation not in ("silu", "relu", "gelu"):
            raise ValueError(f"unsupported activation: {self.activation}")
        if self.normalization not in ("layer_norm", "batch_norm", "none"):
            raise ValueError(f"unsupported normalization: {self.normalization}")
        if not (0.0 <= self.dropout_rate < 1.0):
            raise ValueError(f"dropout_rate must be in [0, 1), got {self.dropout_rate}")

    def to_dict(self) -> dict:
        """Return a JSON-serializable dict of the configuration."""
        data = asdict(self)
        data["hidden_dims"] = list(self.hidden_dims)
        return data


# ──────────────────────────────────────────────────────────────────────
# Python -> TypeScript bridges (mirroring types.ts)
# ──────────────────────────────────────────────────────────────────────

def to_python_config(state: Dict) -> dict:
    """Convert a TypeScript NetworkConfigState dict to Python snake_case keys."""
    return {
        "input_dim": state.get("inputDim", 128),
        "hidden_dims": state.get("hiddenDims", [256, 128, 64]),
        "output_dim": state.get("outputDim", 10),
        "activation": state.get("activation", "silu"),
        "normalization": state.get("normalization", "layer_norm"),
        "dropout_rate": state.get("dropoutRate", 0.0),
        "use_residual": state.get("useResidual", True),
    }


def to_network_config_state(py_config: dict) -> Dict:
    """Convert a Python snake_case config dict to TypeScript camelCase keys."""
    return {
        "inputDim": py_config.get("input_dim", 128),
        "hiddenDims": py_config.get("hidden_dims", [256, 128, 64]),
        "outputDim": py_config.get("output_dim", 10),
        "activation": py_config.get("activation", "silu"),
        "normalization": py_config.get("normalization", "layer_norm"),
        "dropoutRate": py_config.get("dropout_rate", 0.0),
        "useResidual": py_config.get("use_residual", True),
    }


# ──────────────────────────────────────────────────────────────────────
# Default configuration
# ──────────────────────────────────────────────────────────────────────

DEFAULT_NETWORK_CONFIG: NetworkConfig = NetworkConfig()


# ──────────────────────────────────────────────────────────────────────
# Config persistence
# ──────────────────────────────────────────────────────────────────────

def save_config(config: NetworkConfig, filepath: Path) -> Path:
    """Save a NetworkConfig to JSON for reproducibility."""
    filepath = Path(filepath)
    filepath.parent.mkdir(parents=True, exist_ok=True)
    filepath.write_text(json.dumps(config.to_dict(), indent=2), encoding="utf-8")
    return filepath


def load_config(filepath: Path) -> NetworkConfig:
    """Load a NetworkConfig from JSON (falling back to defaults per field)."""
    data: dict = {}
    path = Path(filepath)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    return NetworkConfig(
        input_dim=data.get("input_dim", 128),
        hidden_dims=tuple(data.get("hidden_dims", [256, 128, 64])),
        output_dim=data.get("output_dim", 10),
        activation=data.get("activation", "silu"),
        normalization=data.get("normalization", "layer_norm"),
        dropout_rate=data.get("dropout_rate", 0.1),
        use_residual=data.get("use_residual", True),
    )


# ──────────────────────────────────────────────────────────────────────
# Model status helpers used by the /api/neural/status endpoint
# ──────────────────────────────────────────────────────────────────────

def get_model_config() -> dict:
    """Return the architecture config for the trained checkpoint (or defaults).

    Reads ``models/intent_router.pt`` metadata when present so the dashboard
    reports the real architecture rather than hard-coded values.
    """
    default_config = {
        "input_dim": 128,
        "hidden_dims": [256, 128, 64],
        "output_dim": 10,
        "activation": "silu",
        "normalization": "layer_norm",
        "dropout_rate": 0.1,
        "use_residual": True,
        "framework": "pytorch",
        "device": "cpu",
        "checkpoint_loaded": False,
        "model_version": "unknown",
    }

    checkpoint_path = Path(os.getenv("PROJECT_ROOT", ".")) / "models" / "intent_router.pt"
    if checkpoint_path.is_file():
        try:
            import torch

            ckpt = torch.load(checkpoint_path, map_location="cpu")
            ckpt_config = ckpt.get("config", {})
            if isinstance(ckpt_config, dict) and ckpt_config:
                merged = {**default_config, **ckpt_config}
                return {
                    "input_dim": merged.get("input_dim", 128),
                    "hidden_dims": merged.get("hidden_dims", [256, 128, 64]),
                    "output_dim": merged.get("output_dim", 10),
                    "activation": merged.get("activation", "silu"),
                    "normalization": merged.get("normalization", "layer_norm"),
                    "dropout_rate": merged.get("dropout_rate", 0.1),
                    "use_residual": merged.get("use_residual", True),
                    "framework": "pytorch",
                    "device": "cpu",
                    "checkpoint_loaded": True,
                    "model_version": ckpt.get("version", "unknown"),
                }
        except Exception:
            pass

    return default_config


def auto_config() -> NetworkConfig:
    """Build a NetworkConfig from environment / project files, else defaults."""
    env_path = Path(os.getenv("PROJECT_ROOT", ".")) / ".env"
    overrides: Dict[str, str] = {}
    if env_path.is_file():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("NEURAL_") and "=" in line:
                    key, _, value = line.partition("=")
                    overrides[key.strip()] = value.strip()
        except Exception:
            pass

    def _int(name: str, default: int) -> int:
        try:
            return int(overrides.get(name, default))
        except (TypeError, ValueError):
            return default

    def _float(name: str, default: float) -> float:
        try:
            return float(overrides.get(name, default))
        except (TypeError, ValueError):
            return default

    return NetworkConfig(
        input_dim=_int("NEURAL_INPUT_DIM", 128),
        output_dim=_int("NEURAL_OUTPUT_DIM", 10),
        dropout_rate=_float("NEURAL_DROPOUT_RATE", 0.1),
    )


__all__ = [
    "NetworkConfig",
    "DEFAULT_NETWORK_CONFIG",
    "to_python_config",
    "to_network_config_state",
    "save_config",
    "load_config",
    "get_model_config",
    "auto_config",
]
