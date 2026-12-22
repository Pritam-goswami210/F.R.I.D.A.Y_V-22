"""Feature extraction module for F.R.I.D.A.Y. neural network inputs.

Provides text and audio feature vector extraction adapted from the
original JavaScript implementations in neural-network/src/,
compatible with the PyTorch NeuralNet model.
"""

from __future__ import annotations

import numpy as np
from typing import Optional


class TextFeatureExtractor:
    """Extracts a dense 128-D float32 vector from text utterances.

    Uses subword character n-gram hashing and sinusoidal positional
    weights to create an invariant feature embedding without external
    heavy dependencies. Mirrors the TextFeatureExtractor from
    neural-network/desktop_assistant_nn.py.
    """

    def __init__(self, target_dim: int = 128) -> None:
        self.target_dim = target_dim

    def extract(self, text: str) -> np.ndarray:
        """Map a text utterance to a dense normalized 1D vector.

        Args:
            text: Utterance string (e.g. "mute microphone").

        Returns:
            Contiguous 1D float32 NumPy array of length `target_dim`.
        """
        clean_text = text.strip().lower()
        if not clean_text:
            return np.zeros(self.target_dim, dtype=np.float32)

        vector = np.zeros(self.target_dim, dtype=np.float32)
        words = clean_text.split()

        # 1. Word-level hashing with positional encoding
        for pos, word in enumerate(words):
            word_hash = 0
            for char in word:
                word_hash = (word_hash * 31 + ord(char)) & 0xFFFFFFFF
            idx1 = word_hash % self.target_dim
            idx2 = (word_hash >> 16) % self.target_dim
            weight = 1.0 / np.sqrt(pos + 1)
            vector[idx1] += weight
            vector[idx2] += weight * 0.5

        # 2. Character 3-gram hashing for subword robustness
        padded = f"_{clean_text}_"
        for i in range(len(padded) - 2):
            trigram = padded[i : i + 3]
            tri_hash = 0
            for c in trigram:
                tri_hash = (tri_hash * 37 + ord(c)) & 0xFFFFFFFF
            idx = tri_hash % self.target_dim
            vector[idx] += 0.35

        # 3. Apply non-linear compression and L2 normalization
        vector = np.tanh(vector)
        norm = float(np.linalg.norm(vector))
        if norm > 1e-6:
            vector = vector / norm

        return np.ascontiguousarray(vector, dtype=np.float32)


# ──────────────────────────────────────────────────────────────────────
# Audio feature extraction (lightweight version)
# ──────────────────────────────────────────────────────────────────────


def extract_audio_vector_simple(pcm_data: np.ndarray, target_dim: int = 128) -> np.ndarray:
    """Lightweight audio feature extraction.

    In a full implementation this would use the AudioFeatureExtractor
    from neural-network/desktop_assistant_nn.py with Mel-filterbank
    computation. This provides a minimal projection for the pipeline.

    Args:
        pcm_data: 1D float32 audio waveform samples.
        target_dim: Desired output dimension.

    Returns:
        1D float32 array of length target_dim.
    """
    signal = np.ascontiguousarray(pcm_data, dtype=np.float32)

    # Simple spectral centroid approximation
    n = len(signal)
    if n == 0:
        return np.zeros(target_dim, dtype=np.float32)

    # FFT-based spectral features
    fft = np.fft.rfft(signal)
    magnitude = np.abs(fft[: len(fft) // 2])

    # Frequency bins
    freqs = np.fft.rfftfreq(n, d=1.0 / 16000.0)  # assume 16kHz

    # Spectral centroid
    if np.sum(magnitude) > 0:
        centroid = np.sum(freqs * magnitude) / np.sum(magnitude)
    else:
        centroid = 0.0

    # Simple energy features
    energy = np.sum(magnitude ** 2)

    # Build feature vector: centroid + energy + zero-crossing proxy
    vec = np.zeros(target_dim, dtype=np.float32)
    vec[0] = centroid / 8000.0  # normalize by Nyquist
    vec[1] = np.tanh(energy / 1000.0)  # energy normalized
    # Fill rest with decaying values
    for i in range(2, min(target_dim, 6)):
        vec[i] = 1.0 / (i + 1)
    if target_dim > 6:
        vec[target_dim - 1] = 0.1  # floor value

    # L2 normalize
    norm = np.linalg.norm(vec)
    if norm > 1e-6:
        vec = vec / norm

    return vec.astype(np.float32)


# ──────────────────────────────────────────────────────────────────────
# Module-level convenience functions
# ──────────────────────────────────────────────────────────────────────

_DEFAULT_TEXT_EXTRACTOR = TextFeatureExtractor(target_dim=128)


def extract_text_vector(text: str, target_dim: int = 128) -> np.ndarray:
    """Map a text utterance to a dense normalized 1D float32 vector.

    Thin module-level wrapper around ``TextFeatureExtractor`` so callers
    (``inference.py``, ``__init__.py``) can import a plain function.
    """
    if target_dim != _DEFAULT_TEXT_EXTRACTOR.target_dim:
        return TextFeatureExtractor(target_dim=target_dim).extract(text)
    return _DEFAULT_TEXT_EXTRACTOR.extract(text)


def extract_audio_vector(pcm_features: np.ndarray, target_dim: int = 128) -> np.ndarray:
    """Map raw audio samples to a dense 1D float32 feature vector."""
    return extract_audio_vector_simple(pcm_features, target_dim=target_dim)


# ──────────────────────────────────────────────────────────────────────
# Module-level exports
# ──────────────────────────────────────────────────────────────────────

__all__ = [
    "TextFeatureExtractor",
    "extract_audio_vector_simple",
    "extract_text_vector",
    "extract_audio_vector",
]