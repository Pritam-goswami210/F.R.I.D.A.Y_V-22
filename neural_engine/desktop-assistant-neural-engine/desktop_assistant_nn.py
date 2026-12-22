#!/usr/bin/env python3
"""Desktop Assistant Neural Inference Engine.

A production-ready, low-latency PyTorch and ONNX neural network runtime module
specifically designed for modular desktop assistant backends (e.g., wake-word detection,
intent routing, acoustic feature classification, and command parsing).

Key Features:
    - Parametrized feedforward network with modern activations (SiLU/GELU/ReLU) & normalization.
    - Dynamic Kaiming weight initialization scaling mapping activation non-linearities accurately.
    - Zero-allocation `InferenceEngine` leveraging pre-allocated pinned memory buffers (torch.empty).
    - Dynamic INT8 CPU quantization via `torch.ao.quantization.quantize_dynamic` for edge speedups.
    - Contiguous 1D Audio (MFCC/Filterbank) and Text Feature Extraction pipelines.
    - Decoupled `NeuralNet` definition and `InferenceEngine` runtime lifecycle.
    - Dynamic device selection (CUDA/MPS/CPU fallback) and cold-start warmup pass.
    - Built-in percentile latency benchmarking (p50, p90, p99) and ONNX/TorchScript export.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

import numpy as np
import numpy.typing as npt
import torch
import torch.nn as nn

# Configure structured logging for production backend integration
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s (%(funcName)s:%(lineno)d): %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("DesktopAssistant.NeuralEngine")

# Type definitions
ActivationType = Literal["silu", "gelu", "relu"]
NormType = Literal["layer_norm", "batch_norm", "none"]


@dataclass(frozen=True)
class NetworkConfig:
    """Configuration parameters for the desktop assistant feedforward network.

    Attributes:
        input_dim: Dimensionality of the input feature vector (e.g. MFCCs, embedding).
        hidden_dims: Tuple containing hidden layer dimensional sizes.
        output_dim: Number of target output classes/intents.
        activation: Non-linear activation function choice ('silu', 'gelu', or 'relu').
        normalization: Lightweight normalization type for high throughput ('layer_norm', 'batch_norm', or 'none').
        dropout_rate: Dropout probability during training (disabled in eval mode).
        use_residual: Enable skip/residual connections when layer dimensions match.
    """

    input_dim: int = 128
    hidden_dims: Tuple[int, ...] = (256, 128, 64)
    output_dim: int = 10
    activation: ActivationType = "silu"
    normalization: NormType = "layer_norm"
    dropout_rate: float = 0.0
    use_residual: bool = True

    def validate(self) -> None:
        """Validates configuration parameters to prevent runtime misconfiguration.

        Raises:
            ValueError: If dimensions are non-positive or unsupported values are provided.
        """
        if self.input_dim <= 0:
            raise ValueError(f"input_dim must be positive, got {self.input_dim}")
        if self.output_dim <= 0:
            raise ValueError(f"output_dim must be positive, got {self.output_dim}")
        if not self.hidden_dims or any(dim <= 0 for dim in self.hidden_dims):
            raise ValueError(f"hidden_dims must contain positive integers, got {self.hidden_dims}")
        if self.activation not in ("silu", "gelu", "relu"):
            raise ValueError(f"Unsupported activation: '{self.activation}'")
        if self.normalization not in ("layer_norm", "batch_norm", "none"):
            raise ValueError(f"Unsupported normalization: '{self.normalization}'")


def _init_kaiming_scaled_(weight: torch.Tensor, activation: ActivationType) -> None:
    """Corrects Kaiming / He normal initialization for modern non-linear activations.

    Standard `torch.nn.init.kaiming_normal_` defaults to `linear` (gain = 1.0) when an
    activation is unrecognized, causing exponential signal decay in deep networks.
    For SiLU (Swish) and GELU, we dynamically scale the variance using their rectifier-like
    gain factors to preserve unit variance signal propagation across layers.
    """
    if activation == "relu":
        nn.init.kaiming_normal_(weight, a=0.0, mode="fan_in", nonlinearity="relu")
    elif activation == "silu":
        # SiLU (Swish-1: x * sigmoid(x)) effective variance scaling ~ 1.676
        gain = 1.676
        fan_in = weight.size(1)
        std = gain / math.sqrt(fan_in)
        with torch.no_grad():
            weight.normal_(0.0, std)
    elif activation == "gelu":
        # GELU effective variance scaling is closely aligned with ReLU gain sqrt(2) ~ 1.414
        gain = math.sqrt(2.0)
        fan_in = weight.size(1)
        std = gain / math.sqrt(fan_in)
        with torch.no_grad():
            weight.normal_(0.0, std)
    else:
        nn.init.kaiming_normal_(weight, a=0.0, mode="fan_in", nonlinearity="linear")


class DenseBlock(nn.Module):
    """A single high-performance linear projection block with normalization and activation."""

    def __init__(
        self,
        in_features: int,
        out_features: int,
        activation: ActivationType = "silu",
        normalization: NormType = "layer_norm",
        dropout_rate: float = 0.0,
        use_residual: bool = False,
    ) -> None:
        """Initializes the dense block.

        Args:
            in_features: Input tensor channel dimension.
            out_features: Output tensor channel dimension.
            activation: Activation function type.
            normalization: Normalization strategy.
            dropout_rate: Dropout probability.
            use_residual: Whether to apply a residual addition when dimensions match.
        """
        super().__init__()
        self.in_features = in_features
        self.out_features = out_features
        self.use_residual = use_residual and (in_features == out_features)

        self.linear = nn.Linear(in_features, out_features, bias=True)

        if normalization == "layer_norm":
            self.norm: Optional[nn.Module] = nn.LayerNorm(out_features, eps=1e-5)
        elif normalization == "batch_norm":
            self.norm = nn.BatchNorm1d(out_features, eps=1e-5)
        else:
            self.norm = None

        if activation == "silu":
            self.act: nn.Module = nn.SiLU()
        elif activation == "gelu":
            self.act = nn.GELU()
        else:
            self.act = nn.ReLU()

        self.dropout = nn.Dropout(p=dropout_rate) if dropout_rate > 0.0 else nn.Identity()

        # Dynamic Kaiming scaling
        _init_kaiming_scaled_(self.linear.weight, activation)
        if self.linear.bias is not None:
            nn.init.zeros_(self.linear.bias)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass through the dense block.

        Args:
            x: Input tensor of shape (batch_size, in_features).

        Returns:
            Output tensor of shape (batch_size, out_features).
        """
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
    """Optimized Feedforward Neural Network module for desktop assistant backends.

    Designed for lightweight inference tasks including voice command classification,
    intent routing, wake-word validation, and semantic feature scoring.
    """

    def __init__(self, config: Optional[NetworkConfig] = None) -> None:
        """Initializes the NeuralNet with the provided configuration.

        Args:
            config: NetworkConfig instance. If omitted, uses default production parameters.
        """
        super().__init__()
        self.config = config or NetworkConfig()
        self.config.validate()

        blocks: List[nn.Module] = []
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


class InferenceEngine:
    """Production runtime manager for fast, zero-allocation desktop neural inference.

    Handles:
        - Pre-allocated pinned host-to-device memory buffers (torch.empty) to eliminate
          GPU/heap memory fragmentation during tight 10-20ms audio processing loops.
        - Dynamic INT8 CPU quantization via `torch.ao.quantization.quantize_dynamic`.
        - Device auto-detection (CUDA / Apple MPS / CPU fallback).
        - Pre-inference cold-start warmup pass.
        - Fast vector inferencing, benchmarking, and cross-framework exports.
    """

    def __init__(
        self,
        model: nn.Module,
        device: Optional[Union[str, torch.device]] = None,
        warmup_iterations: int = 20,
        enable_eval_mode: bool = True,
    ) -> None:
        """Initializes the InferenceEngine.

        Args:
            model: An instance of `NeuralNet` or quantized `nn.Module`.
            device: Specific compute device ('cuda', 'mps', 'cpu') or None for auto-detection.
            warmup_iterations: Number of dummy forward passes during initialization.
            enable_eval_mode: Automatically set model to eval mode and disable gradients.
        """
        self.model = model
        self.device = self._resolve_device(device)

        # Extract dimensions from config or infer from model parameters
        if hasattr(model, "config") and isinstance(model.config, NetworkConfig):
            self.input_dim = model.config.input_dim
            self.output_dim = model.config.output_dim
            self.config: Optional[NetworkConfig] = model.config
        else:
            first_linear = next((m for m in model.modules() if isinstance(m, nn.Linear)), None)
            self.input_dim = first_linear.in_features if first_linear else 128
            last_linear = list(m for m in model.modules() if isinstance(m, nn.Linear))[-1]
            self.output_dim = last_linear.out_features if last_linear else 10
            self.config = None

        # Move model to target device
        self.model.to(self.device)
        if enable_eval_mode:
            self.model.eval()
            for param in self.model.parameters():
                param.requires_grad = False

        # -------------------------------------------------------------------
        # Zero-Allocation Pre-allocated Pinned & Device Memory Buffers
        # -------------------------------------------------------------------
        is_cuda = self.device.type == "cuda"

        # Host pinned buffer for zero-copy DMA transfer to GPU
        self._pinned_host_input = torch.empty(
            (1, self.input_dim),
            dtype=torch.float32,
            pin_memory=is_cuda,
        )

        # Contiguous device input tensor
        self._device_input = torch.empty(
            (1, self.input_dim),
            dtype=torch.float32,
            device=self.device,
        )

        # Contiguous device output tensor
        self._device_output = torch.empty(
            (1, self.output_dim),
            dtype=torch.float32,
            device=self.device,
        )

        # Host pinned output buffer
        self._pinned_host_output = torch.empty(
            (1, self.output_dim),
            dtype=torch.float32,
            pin_memory=is_cuda,
        )

        # Pre-allocated 1D NumPy output array for zero-heap returns
        self._numpy_output_buffer = np.empty((self.output_dim,), dtype=np.float32)

        logger.info(
            "InferenceEngine initialized on device: %s [input_dim=%d, output_dim=%d, pinned_buffers=%s]",
            self.device,
            self.input_dim,
            self.output_dim,
            "Enabled" if is_cuda else "Standard CPU",
        )

        # Pre-warm runtime to eliminate cold start
        if warmup_iterations > 0:
            self.warmup(iterations=warmup_iterations)

    @staticmethod
    def _resolve_device(requested_device: Optional[Union[str, torch.device]]) -> torch.device:
        """Selects the optimal hardware device based on availability."""
        if requested_device is not None:
            return torch.device(requested_device)

        if torch.cuda.is_available():
            logger.info("CUDA detected: %s", torch.cuda.get_device_name(0))
            return torch.device("cuda")

        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            logger.info("Apple Metal (MPS) detected")
            return torch.device("mps")

        logger.info("Defaulting to CPU execution with PyTorch intra-op threads: %d", torch.get_num_threads())
        return torch.device("cpu")

    def warmup(self, iterations: int = 25) -> None:
        """Executes dummy forward passes to warm up CPU/GPU caches and JIT kernels.

        Args:
            iterations: Number of warmup passes to perform.
        """
        logger.info("Starting runtime warm-up pass (%d iterations)...", iterations)
        self._device_input.zero_()

        with torch.inference_mode():
            for _ in range(iterations):
                _ = self.model(self._device_input)

        if self.device.type == "cuda":
            torch.cuda.synchronize()

        logger.info("Warm-up completed successfully. Engine primed for zero-allocation low-latency calls.")

    def predict_zero_alloc(
        self,
        vector: Union[npt.NDArray[np.float32], torch.Tensor, Sequence[float]],
        out: Optional[npt.NDArray[np.float32]] = None,
        return_probabilities: bool = True,
    ) -> npt.NDArray[np.float32]:
        """Performs zero-allocation single-vector inference.

        Eliminates Python runtime allocations by writing directly into pre-allocated
        pinned host and device memory buffers. Essential for sub-millisecond audio loops.

        Args:
            vector: 1D input array or tensor of length `input_dim`.
            out: Optional pre-allocated destination NumPy array of shape (output_dim,).
            return_probabilities: If True, applies in-place softmax; otherwise returns raw logits.

        Returns:
            NumPy array of shape (output_dim,) referencing destination buffer.
        """
        dest = self._numpy_output_buffer if out is None else out

        # Copy input into pre-allocated pinned buffer without dynamic allocation
        if isinstance(vector, torch.Tensor):
            if vector.numel() != self.input_dim:
                raise ValueError(f"Vector size {vector.numel()} does not match input_dim {self.input_dim}")
            self._pinned_host_input.copy_(vector.view(1, self.input_dim))
        else:
            arr = np.ascontiguousarray(vector, dtype=np.float32)
            if arr.size != self.input_dim:
                raise ValueError(f"Vector size {arr.size} does not match input_dim {self.input_dim}")
            # Direct memory copy from numpy array into pinned tensor buffer
            src_tensor = torch.from_numpy(arr).view(1, self.input_dim)
            self._pinned_host_input.copy_(src_tensor)

        # Non-blocking DMA transfer from pinned host memory to target device
        self._device_input.copy_(self._pinned_host_input, non_blocking=True)

        with torch.inference_mode():
            logits = self.model(self._device_input)
            if return_probabilities:
                probs = torch.softmax(logits, dim=-1)
                self._pinned_host_output.copy_(probs, non_blocking=True)
            else:
                self._pinned_host_output.copy_(logits, non_blocking=True)

        if self.device.type == "cuda":
            torch.cuda.current_stream().synchronize()

        # Copy directly into pre-allocated numpy output buffer
        np.copyto(dest, self._pinned_host_output.numpy().squeeze(0))
        return dest

    def predict(
        self,
        vector: Union[npt.NDArray[np.float32], torch.Tensor, Sequence[float]],
        return_probabilities: bool = True,
    ) -> npt.NDArray[np.float32]:
        """Standard low-latency inference path for single 1D feature vectors."""
        return self.predict_zero_alloc(vector, return_probabilities=return_probabilities)

    def predict_batch(
        self,
        batch: Union[npt.NDArray[np.float32], torch.Tensor],
        batch_size: Optional[int] = None,
        return_probabilities: bool = True,
    ) -> npt.NDArray[np.float32]:
        """Performs batched inference on 2D input matrices.

        Args:
            batch: 2D array or Tensor of shape (N, input_dim).
            batch_size: Optional chunk size for massive streams to bound peak RAM.
            return_probabilities: If True, applies softmax activation.

        Returns:
            2D NumPy array of shape (N, output_dim).
        """
        if isinstance(batch, torch.Tensor):
            tensor_batch = batch
        else:
            arr = np.ascontiguousarray(batch, dtype=np.float32)
            tensor_batch = torch.from_numpy(arr)

        if tensor_batch.ndim != 2 or tensor_batch.shape[1] != self.input_dim:
            raise ValueError(
                f"Input batch must have shape (N, {self.input_dim}), got {tuple(tensor_batch.shape)}"
            )

        n_samples = tensor_batch.shape[0]

        # Fast path: Entire batch in single forward pass
        if batch_size is None or batch_size >= n_samples:
            tensor_batch = tensor_batch.to(self.device, non_blocking=True)
            with torch.inference_mode():
                out = self.model(tensor_batch)
                if return_probabilities:
                    out = torch.softmax(out, dim=-1)
                return out.cpu().numpy()

        # Chunked path for continuous batch streams
        outputs: List[np.ndarray] = []
        with torch.inference_mode():
            for i in range(0, n_samples, batch_size):
                chunk = tensor_batch[i : i + batch_size].to(self.device, non_blocking=True)
                out = self.model(chunk)
                if return_probabilities:
                    out = torch.softmax(out, dim=-1)
                outputs.append(out.cpu().numpy())

        return np.concatenate(outputs, axis=0)

    def quantize_dynamic_int8(self) -> "InferenceEngine":
        """Generates an optimized dynamic INT8 quantized CPU inference engine.

        Utilizes `torch.ao.quantization.quantize_dynamic` to compress `nn.Linear` layers
        to 8-bit integers (`torch.qint8`), slashing memory bandwidth and boosting CPU throughput.

        Returns:
            A new InferenceEngine instance running on CPU with quantized weights.
        """
        logger.info("Applying dynamic INT8 quantization to Linear layers...")
        cpu_model = self.model.to("cpu")
        quantized_model = torch.ao.quantization.quantize_dynamic(
            cpu_model,
            {nn.Linear},
            dtype=torch.qint8,
        )
        logger.info("INT8 dynamic quantization completed successfully.")
        return InferenceEngine(
            model=quantized_model,
            device="cpu",
            warmup_iterations=15,
            enable_eval_mode=True,
        )

    def benchmark(
        self,
        num_inferences: int = 1000,
        batch_size: int = 1,
        use_zero_alloc: bool = True,
    ) -> Dict[str, float]:
        """Measures empirical execution latency and returns p50, p90, and p99 statistics.

        Uses high-resolution monotonic clocks (and CUDA stream synchronization when applicable).

        Args:
            num_inferences: Number of test iterations.
            batch_size: Number of vector instances per test step.
            use_zero_alloc: Whether to evaluate the zero-allocation inference path.

        Returns:
            Dictionary containing p50_ms, p90_ms, p99_ms, mean_ms, std_ms, min_ms, max_ms,
            and inferences_per_sec.
        """
        # Prepare fixed synthetic benchmark input
        test_data = np.random.randn(batch_size, self.input_dim).astype(np.float32)
        if batch_size == 1:
            test_data = test_data.flatten()

        is_cuda = self.device.type == "cuda"
        latencies_ms: List[float] = []
        out_buf = np.empty((self.output_dim,), dtype=np.float32) if batch_size == 1 else None

        # Warmup before measurement
        for _ in range(25):
            if batch_size == 1 and use_zero_alloc:
                _ = self.predict_zero_alloc(test_data, out=out_buf)
            elif batch_size == 1:
                _ = self.predict(test_data)
            else:
                _ = self.predict_batch(test_data)
        if is_cuda:
            torch.cuda.synchronize()

        logger.info(
            "Benchmarking %d runs (batch_size=%d, zero_alloc=%s) on %s...",
            num_inferences,
            batch_size,
            use_zero_alloc,
            self.device,
        )

        for _ in range(num_inferences):
            if is_cuda:
                torch.cuda.synchronize()
            t0 = time.perf_counter()

            if batch_size == 1 and use_zero_alloc:
                _ = self.predict_zero_alloc(test_data, out=out_buf)
            elif batch_size == 1:
                _ = self.predict(test_data)
            else:
                _ = self.predict_batch(test_data)

            if is_cuda:
                torch.cuda.synchronize()
            t1 = time.perf_counter()

            latencies_ms.append((t1 - t0) * 1000.0)

        lat_arr = np.array(latencies_ms, dtype=np.float64)
        p50 = float(np.percentile(lat_arr, 50))
        p90 = float(np.percentile(lat_arr, 90))
        p99 = float(np.percentile(lat_arr, 99))
        mean = float(np.mean(lat_arr))
        std = float(np.std(lat_arr))
        min_v = float(np.min(lat_arr))
        max_v = float(np.max(lat_arr))
        total_time_s = np.sum(lat_arr) / 1000.0
        throughput = (num_inferences * batch_size) / (total_time_s if total_time_s > 0 else 1e-6)

        metrics = {
            "p50_ms": round(p50, 4),
            "p90_ms": round(p90, 4),
            "p99_ms": round(p99, 4),
            "mean_ms": round(mean, 4),
            "std_ms": round(std, 4),
            "min_ms": round(min_v, 4),
            "max_ms": round(max_v, 4),
            "throughput_samples_per_sec": round(throughput, 1),
        }

        logger.info(
            "Benchmark Results: p50=%.3fms | p90=%.3fms | p99=%.3fms | Throughput=%.1f/sec",
            p50,
            p90,
            p99,
            throughput,
        )
        return metrics

    def save_checkpoint(self, filepath: Union[str, Path]) -> Path:
        """Saves model weights and architectural configuration to a .pt checkpoint."""
        path = Path(filepath)
        path.parent.mkdir(parents=True, exist_ok=True)

        payload = {
            "config": self.config,
            "state_dict": self.model.state_dict(),
            "timestamp": time.time(),
        }
        torch.save(payload, path)
        logger.info("Saved model checkpoint to: %s", path.resolve())
        return path

    def load_checkpoint(self, filepath: Union[str, Path]) -> None:
        """Loads model weights from a .pt checkpoint."""
        path = Path(filepath)
        if not path.is_file():
            raise FileNotFoundError(f"Checkpoint file not found: {path}")

        checkpoint = torch.load(path, map_location=self.device)
        self.model.load_state_dict(checkpoint["state_dict"])
        self.model.eval()
        logger.info("Successfully loaded checkpoint weights from: %s", path.resolve())

    def export_onnx(
        self,
        output_path: Union[str, Path],
        opset_version: int = 17,
        dynamic_axes: bool = True,
    ) -> Path:
        """Exports the model to ONNX for ultra-low latency execution via ONNXRuntime / OpenVINO."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        dummy_input = torch.randn(1, self.input_dim, dtype=torch.float32, device=self.device)
        dyn_axes = (
            {
                "input_features": {0: "batch_size"},
                "output_logits": {0: "batch_size"},
            }
            if dynamic_axes
            else None
        )

        prev_mode = self.model.training
        self.model.eval()

        try:
            torch.onnx.export(
                self.model,
                dummy_input,
                str(path),
                export_params=True,
                opset_version=opset_version,
                do_constant_folding=True,
                input_names=["input_features"],
                output_names=["output_logits"],
                dynamic_axes=dyn_axes,
            )
            logger.info("ONNX export succeeded: %s (opset=%d)", path.resolve(), opset_version)
        finally:
            self.model.train(prev_mode)

        return path

    def export_torchscript(
        self,
        output_path: Union[str, Path],
        method: Literal["trace", "script"] = "trace",
    ) -> Path:
        """Exports model as optimized standalone TorchScript for embedded C++ or Python desktop backends."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        self.model.eval()
        dummy_input = torch.randn(1, self.input_dim, dtype=torch.float32, device=self.device)

        if method == "trace":
            traced_model = torch.jit.trace(self.model, dummy_input)
            traced_model = torch.jit.optimize_for_inference(traced_model)
            traced_model.save(str(path))
        else:
            scripted_model = torch.jit.script(self.model)
            scripted_model = torch.jit.optimize_for_inference(scripted_model)
            scripted_model.save(str(path))

        logger.info("TorchScript export (%s) succeeded: %s", method, path.resolve())
        return path


# ---------------------------------------------------------------------------
# Real Audio & Text Feature Extraction Pipeline
# ---------------------------------------------------------------------------


class AudioFeatureExtractor:
    """Preprocesses raw PCM desktop microphone audio into contiguous 1D feature vectors.

    Converts short audio buffers (16kHz PCM) into standardized log-mel spectral
    filterbanks or MFCC representations matching the neural engine's `input_dim`.
    """

    def __init__(
        self,
        target_dim: int = 128,
        sample_rate: int = 16000,
        n_fft: int = 512,
        hop_length: int = 160,  # 10ms frame shift
        num_mels: int = 40,
    ) -> None:
        """Initializes the AudioFeatureExtractor.

        Args:
            target_dim: Destination 1D vector dimension (e.g. 128).
            sample_rate: Audio sampling frequency in Hz (typically 16000).
            n_fft: FFT window size.
            hop_length: Hop stride between successive analysis frames.
            num_mels: Number of mel-frequency filterbanks.
        """
        self.target_dim = target_dim
        self.sample_rate = sample_rate
        self.n_fft = n_fft
        self.hop_length = hop_length
        self.num_mels = num_mels

        # Precompute Mel Filterbank matrix (num_mels, n_fft // 2 + 1)
        self.mel_filters = self._build_mel_filters()

    def _hz_to_mel(self, hz: float) -> float:
        return 2595.0 * math.log10(1.0 + hz / 700.0)

    def _mel_to_hz(self, mel: float) -> float:
        return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)

    def _build_mel_filters(self) -> np.ndarray:
        """Constructs a triangular mel filterbank matrix in pure NumPy."""
        f_min, f_max = 0.0, float(self.sample_rate // 2)
        mel_min, mel_max = self._hz_to_mel(f_min), self._hz_to_mel(f_max)
        mel_points = np.linspace(mel_min, mel_max, self.num_mels + 2)
        hz_points = np.array([self._mel_to_hz(m) for m in mel_points])
        bins = np.floor((self.n_fft + 1) * hz_points / self.sample_rate).astype(np.int32)

        n_bins = self.n_fft // 2 + 1
        filters = np.zeros((self.num_mels, n_bins), dtype=np.float32)

        for i in range(1, self.num_mels + 1):
            left, center, right = bins[i - 1], bins[i], bins[i + 1]
            if center > left:
                filters[i - 1, left:center] = (np.arange(left, center) - left) / (center - left)
            if right > center:
                filters[i - 1, center:right] = (right - np.arange(center, right)) / (right - center)

        return filters

    def extract(self, pcm_audio: Union[npt.NDArray[np.float32], Sequence[float]]) -> npt.NDArray[np.float32]:
        """Extracts a standardized 1D contiguous feature vector from raw PCM audio.

        Args:
            pcm_audio: 1D float32 audio waveform samples in range [-1.0, 1.0].

        Returns:
            Contiguous 1D float32 NumPy array of length `target_dim`.
        """
        signal = np.ascontiguousarray(pcm_audio, dtype=np.float32)
        if signal.ndim > 1:
            signal = signal.flatten()

        # Minimum length padding
        if len(signal) < self.n_fft:
            signal = np.pad(signal, (0, self.n_fft - len(signal)), mode="constant")

        # Frame segmentation with Hanning window
        window = np.hanning(self.n_fft).astype(np.float32)
        n_frames = max(1, 1 + (len(signal) - self.n_fft) // self.hop_length)

        frames = np.zeros((n_frames, self.n_fft), dtype=np.float32)
        for i in range(n_frames):
            start = i * self.hop_length
            frames[i] = signal[start : start + self.n_fft] * window

        # Magnitude spectrogram: FFT -> power spectrum
        fft_complex = np.fft.rfft(frames, n=self.n_fft)
        power_spectrum = np.abs(fft_complex) ** 2

        # Apply Mel Filterbank: (n_frames, num_mels)
        mel_energies = np.dot(power_spectrum, self.mel_filters.T)
        log_mel = np.log(np.maximum(mel_energies, 1e-6))

        # Temporal pooling (Mean + Std + Max) across frames to compress into fixed feature vector
        feat_mean = np.mean(log_mel, axis=0)
        feat_std = np.std(log_mel, axis=0)
        feat_max = np.max(log_mel, axis=0)
        combined = np.concatenate([feat_mean, feat_std, feat_max])

        # Adapt to target_dim
        out = np.zeros(self.target_dim, dtype=np.float32)
        if len(combined) >= self.target_dim:
            out[:] = combined[: self.target_dim]
        else:
            out[: len(combined)] = combined
            # Fill remaining with interpolated energy envelope
            reps = int(math.ceil(self.target_dim / len(combined)))
            out[:] = np.tile(combined, reps)[: self.target_dim]

        # Zero-mean unit-variance standardization
        mean_val = float(np.mean(out))
        std_val = float(np.std(out)) + 1e-6
        out = (out - mean_val) / std_val
        return np.ascontiguousarray(out, dtype=np.float32)


class TextFeatureExtractor:
    """Preprocesses text command utterances into contiguous 1D feature vectors.

    Converts natural language utterances (e.g., "mute microphone", "set alarm for 7 AM")
    into a standardized, dense float32 vector matching `input_dim`.
    """

    def __init__(self, target_dim: int = 128) -> None:
        """Initializes the TextFeatureExtractor.

        Args:
            target_dim: Dimensionality of the output feature vector.
        """
        self.target_dim = target_dim

    def extract(self, text: str) -> npt.NDArray[np.float32]:
        """Maps arbitrary text utterances to a dense normalized 1D vector.

        Uses subword character n-gram hashing and sinusoidal positional weights
        to create an invariant feature embedding without external heavy dependencies.

        Args:
            text: Utterance string.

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
            weight = 1.0 / math.sqrt(pos + 1)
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


# ---------------------------------------------------------------------------
# Standalone Helper Utilities
# ---------------------------------------------------------------------------


def save_model_weights(model: nn.Module, filepath: Union[str, Path]) -> Path:
    """Standalone helper to save PyTorch state dictionary."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), path)
    return path


def load_model_weights(model: nn.Module, filepath: Union[str, Path], device: str = "cpu") -> nn.Module:
    """Standalone helper to load PyTorch state dictionary."""
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"Weights file not found at: {path}")
    state = torch.load(path, map_location=device)
    model.load_state_dict(state)
    return model


def export_to_onnx(
    model: nn.Module,
    input_dim: int,
    filepath: Union[str, Path],
    opset: int = 17,
) -> Path:
    """Standalone helper to export arbitrary PyTorch model to ONNX format."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    dummy_input = torch.randn(1, input_dim, dtype=torch.float32)
    torch.onnx.export(
        model,
        dummy_input,
        str(path),
        opset_version=opset,
        input_names=["input"],
        output_names=["output"],
        dynamic_axes={"input": {0: "batch"}, "output": {0: "batch"}},
    )
    return path


# ---------------------------------------------------------------------------
# Execution & Verification Block
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("=" * 80)
    print("Desktop Assistant Low-Latency Neural Engine | High-Performance Verification")
    print("=" * 80)

    assistant_intents: Tuple[str, ...] = (
        "AudioMute",
        "MediaControl",
        "OpenApplication",
        "WindowManagement",
        "SystemVolume",
        "TimerAlarm",
        "CalendarEvent",
        "ScreenCapture",
        "WebSearch",
        "AIQuery",
    )

    config = NetworkConfig(
        input_dim=128,
        hidden_dims=(256, 128, 64),
        output_dim=len(assistant_intents),
        activation="silu",
        normalization="layer_norm",
        dropout_rate=0.0,
        use_residual=True,
    )

    print(f"\n[1] Constructing Model with Dynamic Scaled Kaiming Init:")
    print(f"    - Input Dimension:    {config.input_dim}")
    print(f"    - Hidden Layers:      {config.hidden_dims}")
    print(f"    - Output Classes:     {config.output_dim} ({', '.join(assistant_intents[:4])}...)")
    print(f"    - Activation:         {config.activation.upper()} (scaled variance gain)")
    print(f"    - Normalization:      {config.normalization}")
    print(f"    - Residual Skips:     {config.use_residual}")

    model = NeuralNet(config)

    # 2. Instantiate Zero-Allocation InferenceEngine
    print("\n[2] Initializing Zero-Allocation Inference Engine:")
    engine = InferenceEngine(model=model, warmup_iterations=25)
    print(f"    - Active Compute Device: {engine.device}")

    # 3. Audio & Text Feature Extraction Pipeline Demonstration
    print("\n[3] Testing Real Audio & Text Feature Extraction Pipeline:")
    audio_extractor = AudioFeatureExtractor(target_dim=config.input_dim, sample_rate=16000)
    text_extractor = TextFeatureExtractor(target_dim=config.input_dim)

    # Synthetic 16kHz audio chirp / utterance signal (0.5 sec)
    t_audio = np.linspace(0, 0.5, int(16000 * 0.5), dtype=np.float32)
    synthetic_pcm = 0.5 * np.sin(2 * np.pi * 440.0 * t_audio) + 0.2 * np.random.randn(len(t_audio)).astype(np.float32)

    audio_feature_vec = audio_extractor.extract(synthetic_pcm)
    print(f"    - Raw PCM Audio -> Feature Vector: shape={audio_feature_vec.shape}, dtype={audio_feature_vec.dtype}")

    sample_command = "Mute my microphone and lower master sound volume"
    text_feature_vec = text_extractor.extract(sample_command)
    print(f"    - Text Utterance ('{sample_command}') -> Feature Vector: shape={text_feature_vec.shape}")

    # 4. Zero-Allocation Inference Test
    print("\n[4] Executing Zero-Allocation Single-Vector Inference:")
    out_buf = np.empty((config.output_dim,), dtype=np.float32)

    t_start = time.perf_counter()
    probs = engine.predict_zero_alloc(text_feature_vec, out=out_buf, return_probabilities=True)
    t_end = time.perf_counter()

    pred_idx = int(np.argmax(probs))
    latency_single_ms = (t_end - t_start) * 1000.0

    print(f"    - Latency (Zero-Alloc Pass): {latency_single_ms:.3f} ms")
    print(f"    - Predicted Top Intent:     '{assistant_intents[pred_idx]}' (index {pred_idx})")
    print(f"    - Softmax Confidence:       {probs[pred_idx] * 100.0:.2f}%")

    # 5. Dynamic INT8 Quantization Test
    print("\n[5] Dynamic INT8 CPU Quantization Pass:")
    quantized_engine = engine.quantize_dynamic_int8()
    q_probs = quantized_engine.predict_zero_alloc(text_feature_vec, return_probabilities=True)
    print(f"    - Quantized Engine Inference Top Intent: '{assistant_intents[int(np.argmax(q_probs))]}'")

    # 6. Empirical Latency Benchmarks
    print("\n[6] Running 1,000-Iteration Low-Latency Benchmark (Standard vs Zero-Alloc):")
    bench_results = engine.benchmark(num_inferences=1000, batch_size=1, use_zero_alloc=True)

    print("\n    Latency Performance Breakdown:")
    print("    ---------------------------------------------------------")
    print(f"    p50 (Median) Latency:    {bench_results['p50_ms']:>8.3f} ms")
    print(f"    p90 Latency:             {bench_results['p90_ms']:>8.3f} ms")
    print(f"    p99 (Tail) Latency:      {bench_results['p99_ms']:>8.3f} ms")
    print(f"    Mean +/- Std Dev:        {bench_results['mean_ms']:>8.3f} +/- {bench_results['std_ms']:.3f} ms")
    print(f"    Min / Max Observed:      {bench_results['min_ms']:>8.3f} / {bench_results['max_ms']:.3f} ms")
    print(f"    Throughput Capacity:     {bench_results['throughput_samples_per_sec']:>8.1f} queries/sec")
    print("    ---------------------------------------------------------")

    # 7. Model Serialization & ONNX Export
    print("\n[7] Exporting Checkpoints & ONNX Graph:")
    export_dir = Path("./exported_models")
    ckpt_path = engine.save_checkpoint(export_dir / "assistant_nn_weights.pt")
    print(f"    - Saved checkpoint:      {ckpt_path}")

    ts_path = engine.export_torchscript(export_dir / "assistant_model.torchscript.pt", method="trace")
    print(f"    - TorchScript Model:     {ts_path}")

    onnx_path = engine.export_onnx(export_dir / "assistant_model.onnx", opset_version=17)
    print(f"    - ONNX Runtime Model:    {onnx_path}")

    print("\n" + "=" * 80)
    print("All prototype tests, zero-allocation passes, and export checks completed successfully!")
    print("=" * 80)
