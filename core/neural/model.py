"""PyTorch NeuralNet model and inference engine for F.R.I.D.A.Y. intent classification.

Defines the NeuralNet architecture ( reuse from desktop_assistant_nn.py ),
feature extraction helpers, and checkpoint I/O.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import torch
import torch.nn as nn

from core.neural.config import NetworkConfig

logger = logging.getLogger("friday.neural_model")

# ──────────────────────────────────────────────────────────────────────
# Re-used NeuralNet architecture (from neural-network/desktop_assistant_nn.py)
# ──────────────────────────────────────────────────────────────────────

class DenseBlock(nn.Module):
    """A single high-performance linear projection block with normalization and activation."""

    def __init__(
        self,
        in_features: int,
        out_features: int,
        activation: str = "silu",
        normalization: str = "layer_norm",
        dropout_rate: float = 0.1,
        use_residual: bool = False,
    ) -> None:
        super().__init__()
        self.in_features = in_features
        self.out_features = out_features
        self.use_residual = use_residual and (in_features == out_features)

        self.linear = nn.Linear(in_features, out_features, bias=True)

        if normalization == "layer_norm":
            self.norm = nn.LayerNorm(out_features, eps=1e-5)
        elif normalization == "batch_norm":
            self.norm = nn.BatchNorm1d(out_features, eps=1e-5)
        else:
            self.norm = None

        if activation == "silu":
            self.act = nn.SiLU()
        elif activation == "gelu":
            self.act = nn.GELU()
        else:
            self.act = nn.ReLU()

        self.dropout = nn.Dropout(p=dropout_rate) if dropout_rate > 0.0 else nn.Identity()

        # Kaiming He initialization scaled for the activation
        import math
        fan_in = self.linear.weight.size(1)
        if activation == "relu":
            std = math.sqrt(2.0 / fan_in)
            with torch.no_grad():
                self.linear.weight.normal_(0.0, std)
        elif activation == "silu":
            gain = 1.676
            std = gain / math.sqrt(fan_in)
            with torch.no_grad():
                self.linear.weight.normal_(0.0, std)
        elif activation == "gelu":
            gain = math.sqrt(2.0)
            std = gain / math.sqrt(fan_in)
            with torch.no_grad():
                self.linear.weight.normal_(0.0, std)
        else:
            nn.init.xavier_uniform_(self.linear.weight)

        if self.linear.bias is not None:
            nn.init.zeros_(self.linear.bias)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        residual = x if self.use_residual else None
        out = self.linear(x)
        if self.norm is not None:
            out = self.norm(out)
        out = self.act(out)
        out = self.dropout(out)
        if residual is not None:
            out = out + residual
        return out


class NeuralNet(nn.Module):
    """Optimized Feedforward Neural Network module for desktop assistant backends."""

    def __init__(self, config: Optional[NetworkConfig] = None) -> None:
        super().__init__()
        self.config = config or NetworkConfig()
        self.config.validate()

        blocks: list[nn.Module] = []
        prev_dim = self.config.input_dim

        for hidden_dim in self.config.hidden_dims:
            blocks.append(
                DenseBlock(
                    in_features=prev_dim,
                    out_features=hidden_dim,
                    activation=self.config.activation,
                    normalization=self.config.normalization,
                    dropout_rate=self.config.dropout_rate,
                    use_residual=self.config.use_residual,
                )
            )
            prev_dim = hidden_dim

        self.backbone = nn.Sequential(*blocks)
        self.head = nn.Linear(prev_dim, self.config.output_dim, bias=True)

        # Output head initialization
        nn.init.xavier_uniform_(self.head.weight)
        if self.head.bias is not None:
            nn.init.zeros_(self.head.bias)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Executes forward pass returning unnormalized logits.

        Args:
            x: Input tensor of shape (batch_size, input_dim).

        Returns:
            Logits tensor of shape (batch_size, output_dim).
        """
        features = self.backbone(x)
        logits = self.head(features)
        return logits

    @torch.jit.export
    def predict_probabilities(self, x: torch.Tensor) -> torch.Tensor:
        """Executes forward pass and returns normalized softmax probabilities.

        Args:
            x: Input tensor of shape (batch_size, input_dim).

        Returns:
            Probability tensor of shape (batch_size, output_dim).
        """
        logits = self.forward(x)
        return torch.softmax(logits, dim=-1)


class TinyFeedForwardNN(nn.Module):
    """Compact feed-forward classifier trained by ``train.py``.

    This class MUST stay architecture-identical to ``TinyFeedForwardNN`` in
    the root ``train.py`` script (Linear -> SiLU -> LayerNorm -> Dropout per
    hidden dim, then a linear head) so that checkpoints saved by the training
    pipeline load here without weight-key mismatches.
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dims: list[int] | tuple[int, ...],
        output_dim: int,
        activation: str = "silu",
        normalization: str = "layer_norm",
        dropout_rate: float = 0.1,
        use_residual: bool = True,
    ) -> None:
        super().__init__()
        self.input_dim = int(input_dim)
        self.output_dim = int(output_dim)

        blocks: list[nn.Module] = []
        prev_dim = self.input_dim

        for hidden_dim in hidden_dims:
            blocks.append(nn.Linear(prev_dim, int(hidden_dim)))
            prev_dim = int(hidden_dim)

            if activation == "silu":
                blocks.append(nn.SiLU())
            elif activation == "relu":
                blocks.append(nn.ReLU())
            elif activation == "gelu":
                blocks.append(nn.GELU())

            if normalization == "layer_norm":
                blocks.append(nn.LayerNorm(int(hidden_dim), eps=1e-5))
            elif normalization == "batch_norm":
                blocks.append(nn.BatchNorm1d(int(hidden_dim), eps=1e-5))

            if dropout_rate > 0:
                blocks.append(nn.Dropout(dropout_rate))

        self.backbone = nn.Sequential(*blocks)
        self.head = nn.Linear(prev_dim, self.output_dim)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass returning logits of shape (batch, output_dim)."""
        return self.head(self.backbone(x))

    def predict_probabilities(self, x: torch.Tensor) -> torch.Tensor:
        """Return softmax probabilities for the input batch."""
        return torch.softmax(self.forward(x), dim=-1)


# ──────────────────────────────────────────────────────────────────────
# Checkpoint I/O
# ──────────────────────────────────────────────────────────────────────

def save_checkpoint(
    model: nn.Module,
    config: NetworkConfig,
    label_to_idx: Dict[str, int],
    idx_to_label: Dict[int, str],
    filepath: Path,
) -> Path:
    """Save model weights and training metadata to a .pt checkpoint.

    Args:
        model: The NeuralNet instance.
        config: The training configuration.
        label_to_idx: Mapping from intent label to index.
        idx_to_label: Mapping from index to intent label.
        filepath: Destination path (will create parent dirs).

    Returns:
        The path to the saved checkpoint.
    """
    filepath.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "config": config,
        "state_dict": model.state_dict(),
        "label_to_idx": label_to_idx,
        "idx_to_label": idx_to_label,
        "version": "1.0",
        "input_dim": config.input_dim,
        "hidden_dims": list(config.hidden_dims),
        "output_dim": config.output_dim,
        "activation": config.activation,
        "normalization": config.normalization,
        "dropout_rate": config.dropout_rate,
        "use_residual": config.use_residual,
    }

    torch.save(payload, filepath)
    logger.info("Saved model checkpoint to: %s", filepath.resolve())
    return filepath


def load_checkpoint(
    model: nn.Module,
    filepath: Path,
    device: str = "cpu",
) -> Dict[str, any]:
    """Load model weights from a .pt checkpoint.

    Args:
        model: NeuralNet instance to receive the weights.
        filepath: Path to the checkpoint file.
        device: Device to map tensors to.

    Returns:
        Checkpoint payload dictionary.
    """
    ckpt = Path(filepath)
    if not ckpt.is_file():
        raise FileNotFoundError(f"Checkpoint file not found: {ckpt}")

    payload = torch.load(ckpt, map_location=device)
    # train.py saves "model_state_dict"; the desktop_assistant_nn.py lineage
    # saves "state_dict". Accept both so either checkpoint loads.
    state = payload.get("model_state_dict") or payload.get("state_dict")
    if state is None:
        raise KeyError("Checkpoint has no 'model_state_dict' or 'state_dict' entry")
    model.load_state_dict(state)
    model.eval()
    model.to(device)

    logger.info("Loaded checkpoint weights from: %s", ckpt.resolve())
    return payload


# ──────────────────────────────────────────────────────────────────────
# Feature extraction wrappers
# ──────────────────────────────────────────────────────────────────────

def extract_text_vector(text: str, target_dim: int = 128) -> np.ndarray:
    """Extract a text feature vector using subword hashing.

    This is a simplified version of the TextFeatureExtractor from
    neural-network/desktop_assistant_nn.py, adapted for PyTorch usage.
    """
    clean_text = text.strip().lower()
    if not clean_text:
        return np.zeros(target_dim, dtype=np.float32)

    vector = np.zeros(target_dim, dtype=np.float32)

    # Word-level hashing with positional encoding
    words = clean_text.split()
    for pos, word in enumerate(words):
        word_hash = 0
        for char in word:
            word_hash = (word_hash * 31 + ord(char)) & 0xFFFFFFFF
        idx1 = word_hash % target_dim
        idx2 = (word_hash >> 16) % target_dim
        weight = 1.0 / np.sqrt(pos + 1)
        vector[idx1] += weight
        vector[idx2] += weight * 0.5

    # Character 3-gram hashing for subword robustness
    padded = f"_{clean_text}_"
    for i in range(len(padded) - 2):
        trigram = padded[i : i + 3]
        tri_hash = 0
        for c in trigram:
            tri_hash = (tri_hash * 37 + ord(c)) & 0xFFFFFFFF
        idx = tri_hash % target_dim
        vector[idx] += 0.35

    # Tanh compression and L2 normalization
    vector = np.tanh(vector)
    norm = float(np.linalg.norm(vector))
    if norm > 1e-6:
        vector = vector / norm

    return vector


def extract_audio_vector(pcm_features: np.ndarray, target_dim: int = 128) -> np.ndarray:
    """Extract a simplified audio feature vector.

    In a full implementation this would use the AudioFeatureExtractor
    from neural-network/desktop_assistant_nn.py. Here we provide a
    minimal projection for the pipeline.
    """
    # If already the right dimension, just normalize
    if pcm_features.shape[0] == target_dim:
        vector = pcm_features.astype(np.float32)
    else:
        # Simple resize via interpolation/averaging
        from scipy import signal  # type: ignore
        # Just pad/truncate
        if len(pcm_features) < target_dim:
            vec = np.zeros(target_dim, dtype=np.float32)
            vec[: len(pcm_features)] = pcm_features
        else:
            vec = pcm_features[:target_dim].astype(np.float32)
        # L2 normalize
        norm = np.linalg.norm(vec)
        if norm > 0:
            vector = (vec / norm).astype(np.float32)
        else:
            vector = vec

    # Ensure target_dim
    if vector.shape[0] < target_dim:
        vector = np.pad(vector, (0, target_dim - vector.shape[0]))
    elif vector.shape[0] > target_dim:
        vector = vector[:target_dim]

    return vector.astype(np.float32)


# ──────────────────────────────────────────────────────────────────────
# Module initialization
# ──────────────────────────────────────────────────────────────────────

__all__ = [
    "NeuralNet",
    "TinyFeedForwardNN",
    "DenseBlock",
    "NetworkConfig",
    "save_checkpoint",
    "load_checkpoint",
    "extract_text_vector",
    "extract_audio_vector",
]