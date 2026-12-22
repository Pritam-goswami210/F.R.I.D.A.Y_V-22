#!/usr/bin/env python3
"""
F.R.I.D.A.Y. Neural Intent Classifier - Training Script

Trains a PyTorch feed-forward neural network to classify user intents
from text utterances. Designed for CPU-only execution on Windows 11.

Usage:
    python train.py                   # Train with default settings
    python train.py --epochs 50       # Custom number of epochs
    python train.py --data data/intents.jsonl  # Custom dataset path

The script will:
1. Load and validate the JSONL dataset
2. Create train/val/test splits (70/15/15)
3. Train the neural network with AdamW optimizer
4. Track validation loss for early stopping
5. Save the best model checkpoint
6. Evaluate on held-out test set
7. Print comprehensive metrics

Dependencies:
    - torch (CPU-only, Python 3.12 compatible)
    - numpy
    - scikit-learn (for train/val/test split)
"""

import json
import os
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple, Optional

import numpy as np
from sklearn.model_selection import train_test_split

import torch
import torch.nn as nn
import torch.optim as optim

# ──────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────

DEFAULT_DATA_PATH = Path("data/intents.jsonl")
DEFAULT_MODEL_DIR = Path("models")
DEFAULT_CHECKPOINT_PATH = DEFAULT_MODEL_DIR / "intent_router.pt"
DEFAULT_METRICS_PATH = DEFAULT_MODEL_DIR / "intent_router_metrics.json"
DEFAULT_METADATA_PATH = DEFAULT_MODEL_DIR / "intent_router_metadata.json"

# Training hyperparameters
BATCH_SIZE = 16  # Small batch for CPU compatibility
LEARNING_RATE = 0.001
MAX_EPOCHS = 100
PATIENCE_EPOCHS = 10  # Early stopping patience
VAL_SPLIT = 0.15
TEST_SPLIT = 0.15

# Model architecture
INPUT_DIM = 128  # Feature vector dimension
HIDDEN_DIMS = [128, 64]  # Compact for CPU; small enough to avoid memorizing 100-example dataset
OUTPUT_DIM = None  # Will be set from dataset
ACTIVATION = "silu"
NORMALIZATION = "layer_norm"
DROPOUT_RATE = 0.1
USE_RESIDUAL = True

# Random seeds for reproducibility
RANDOM_SEED = 42
random.seed(RANDOM_SEED)
np.random.seed(RANDOM_SEED)


# ──────────────────────────────────────────────────────────────────────
# Dataset loading and processing
# ──────────────────────────────────────────────────────────────────────

class IntentExample:
    """Represents a single training example with intent and utterance."""

    def __init__(self, intent: str, utterance: str, synthetic: bool = False):
        self.intent = intent
        self.utterance = utterance
        self.synthetic = synthetic

    def __repr__(self) -> str:
        return f"IntentExample(intent={self.intent!r}, synthetic={self.synthetic})"


def load_dataset(path: Path) -> List[IntentExample]:
    """Load labeled examples from a JSONL dataset file.

    Each line should have: {"intent": "...", "utterance": "...", "synthetic": bool, "category": "..."}
    """
    examples = []
    if not path.is_file():
        print(f"WARNING Dataset file not found: {path}", file=sys.stderr)
        return examples

    with open(path, "r", encoding="utf-8") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                intent = data.get("intent", "").strip()
                utterance = data.get("utterance", "").strip()
                synthetic = data.get("synthetic", False)

                if not intent or not utterance:
                    print(f"WARNING Skipping line {line_num}: missing intent or utterance", file=sys.stderr)
                    continue

                examples.append(IntentExample(intent=intent, utterance=utterance, synthetic=synthetic))
            except json.JSONDecodeError as e:
                print(f"WARNING Skipping line {line_num}: JSON decode error: {e}", file=sys.stderr)
                continue

    print(f"Loaded {len(examples)} examples from {path}")
    return examples


def extract_features(utterance: str, vocab: Dict[str, int], dim: int = INPUT_DIM) -> np.ndarray:
    """Extract a feature vector from an utterance using subword hashing.

    This mirrors the extract_text_vector function in core/neural/features.py
    but is simplified for the training pipeline.
    """
    clean = utterance.strip().lower()
    if not clean:
        return np.zeros(dim, dtype=np.float32)

    vector = np.zeros(dim, dtype=np.float32)
    words = clean.split()

    # Word-level hashing
    for pos, word in enumerate(words):
        word_hash = 0
        for char in word:
            word_hash = (word_hash * 31 + ord(char)) & 0xFFFFFFFF
        idx1 = word_hash % dim
        idx2 = (word_hash >> 16) % dim
        weight = 1.0 / np.sqrt(pos + 1)
        vector[idx1] += weight
        vector[idx2] += weight * 0.5

    # Character 3-gram hashing
    padded = f"_{clean}_"
    for i in range(len(padded) - 2):
        trigram = padded[i:i+3]
        tri_hash = 0
        for c in trigram:
            tri_hash = (tri_hash * 37 + ord(c)) & 0xFFFFFFFF
        idx = tri_hash % dim
        vector[idx] += 0.35

    # Tanh compression and L2 normalization
    vector = np.tanh(vector)
    norm = np.linalg.norm(vector)
    if norm > 1e-6:
        vector = vector / norm

    return vector


def build_vocab(examples: List[IntentExample]) -> Dict[str, int]:
    """Build a vocabulary from the training examples.

    Creates a mapping from words/tokens to indices for hashing.
    """
    # Collect all unique words from utterances
    all_words = set()
    for ex in examples:
        for word in ex.utterance.strip().lower().split():
            all_words.add(word)

    # Also add some common prefixes/suffixes
    all_words.update(["_", "-", "n't", "'s", "'re", "'ve", "'d", "'ll", "'m"])

    vocab = {word: i for i, word in enumerate(sorted(all_words))}
    return vocab


def create_feature_vectors(examples: List[IntentExample], vocab: Dict[str, int],
                           dim: int = INPUT_DIM) -> Tuple[np.ndarray, List[str]]:
    """Create feature vectors and labels for all examples.

    Returns:
        X: numpy array of shape (n_examples, dim) with feature vectors
        y: list of intent strings (one per example)
    """
    X = []
    y = []

    for ex in examples:
        vec = extract_features(ex.utterance, vocab, dim)
        X.append(vec)
        y.append(ex.intent)

    X = np.array(X, dtype=np.float32)
    return X, y


def stratified_split(examples: List[IntentExample],
                    test_size: float = TEST_SPLIT,
                    val_size: float = VAL_SPLIT,
                    seed: int = RANDOM_SEED) -> Tuple[List[IntentExample], List[IntentExample], List[IntentExample]]:
    """Split examples into train/validation/test sets with stratification.

    Returns train, val, test lists preserving the class distribution.
    """
    # Get intent labels for stratification
    intent_labels = [ex.intent for ex in examples]

    # First split: test vs train+val
    X_train_val, X_test, y_train_val, y_test = train_test_split(
        [ex.utterance for ex in examples],
        intent_labels,
        test_size=test_size,
        random_state=seed,
        stratify=intent_labels
    )

    # Get the corresponding example objects
    test_by_utterance = {ex.utterance: ex for ex in examples}
    test_examples = [test_by_utterance[u] for u in X_test if u in test_by_utterance]

    # Remaining examples for train+val
    train_val_utters = set(X_train_val)
    train_val_examples_remaining = [ex for ex in examples if ex.utterance in train_val_utters]

    # Second split: val out from train+val
    val_count = max(1, int(len(train_val_examples_remaining) * val_size / (1 - test_size)))

    train_utters = [ex.utterance for ex in train_val_examples_remaining]
    # train_test_split returns (train, held_out). The held-out portion is the
    # validation set (val_count samples); the train portion is the remainder.
    train_utters_split, val_utters = train_test_split(
        train_utters,
        test_size=val_count / len(train_utters) if train_utters else 0,
        random_state=seed,
    )

    # Build the splits (train = large portion, val = small held-out portion)
    train_examples = [ex for ex in train_val_examples_remaining if ex.utterance in set(train_utters_split)]
    val_examples = [ex for ex in train_val_examples_remaining if ex.utterance in set(val_utters)]

    # Ensure we have the right number of test examples
    # If we got fewer than expected, add more from the original dataset
    while len(test_examples) < max(1, int(len(examples) * test_size)):
        # Find examples not already in test
        remaining = [ex for ex in examples if ex not in test_examples and ex not in train_examples and ex not in val_examples]
        if not remaining:
            break
        test_examples.append(remaining[0])

    while len(train_examples) + len(val_examples) < len(examples) - len(test_examples):
        remaining = [ex for ex in examples if ex not in test_examples and ex not in train_examples and ex not in val_examples]
        if not remaining:
            break
        # Prioritize train over val
        if len(train_examples) <= len(val_examples) + 1:
            train_examples.append(remaining[0])
        else:
            val_examples.append(remaining[0])

    print(f"  -> Train: {len(train_examples)}, Val: {len(val_examples)}, Test: {len(test_examples)}")

    return train_examples, val_examples, test_examples


# ──────────────────────────────────────────────────────────────────────
# Neural Network Architecture
# ──────────────────────────────────────────────────────────────────────

class TinyFeedForwardNN(nn.Module):
    """Minimal feed-forward network for intent classification.

    Designed for CPU efficiency with small footprint.
    """

    def __init__(self, input_dim: int, hidden_dims: List[int], output_dim: int,
                 activation: str = "silu", normalization: str = "layer_norm",
                 dropout_rate: float = 0.1, use_residual: bool = True):
        super().__init__()

        self.input_dim = input_dim
        self.output_dim = output_dim

        # Build backbone blocks
        blocks = []
        prev_dim = input_dim

        for i, hidden_dim in enumerate(hidden_dims):
            block = nn.Linear(prev_dim, hidden_dim)

            # Initialize weights
            nn.init.xavier_uniform_(block.weight)
            if block.bias is not None:
                nn.init.zeros_(block.bias)

            blocks.append(block)
            prev_dim = hidden_dim

            # Add activation
            if activation == "silu":
                blocks.append(nn.SiLU())
            elif activation == "relu":
                blocks.append(nn.ReLU())
            elif activation == "gelu":
                blocks.append(nn.GELU())

            # Add normalization
            if normalization == "layer_norm":
                blocks.append(nn.LayerNorm(hidden_dim, eps=1e-5))
            elif normalization == "batch_norm":
                blocks.append(nn.BatchNorm1d(hidden_dim, eps=1e-5))

            # Add dropout
            if dropout_rate > 0:
                blocks.append(nn.Dropout(dropout_rate))

        # Stack all blocks
        self.backbone = nn.Sequential(*blocks)

        # Output head
        self.head = nn.Linear(prev_dim, output_dim)
        nn.init.xavier_uniform_(self.head.weight)
        if self.head.bias is not None:
            nn.init.zeros_(self.head.bias)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass returning logits."""
        features = self.backbone(x)
        logits = self.head(features)
        return logits

    def predict_probabilities(self, x: torch.Tensor) -> torch.Tensor:
        """Return softmax probabilities."""
        logits = self.forward(x)
        return torch.softmax(logits, dim=-1)


# ──────────────────────────────────────────────────────────────────────
# Training pipeline
# ──────────────────────────────────────────────────────────────────────

def train_model(model: nn.Module, train_loader, val_loader, test_examples,
                epochs: int = MAX_EPOCHS, lr: float = LEARNING_RATE,
                patience: int = PATIENCE_EPOCHS,
                device: torch.device = torch.device("cpu"),
                label_to_idx: Dict[str, int] | None = None) -> Dict[str, any]:
    """Train the neural network model.

    Args:
        model: The neural network to train
        train_loader: DataLoader for training data
        val_loader: DataLoader for validation data
        test_examples: Held-out test examples
        epochs: Maximum number of epochs
        lr: Learning rate
        patience: Early stopping patience
        device: Compute device
        label_to_idx: Full intent->index mapping used for training. When
            provided, test evaluation uses this same mapping so reported
            accuracy is honest (otherwise a test subset with missing intents
            would silently remap labels and produce meaningless metrics).

    Returns:
        Dictionary with training history and final metrics
    """
    model.to(device)

    # Loss and optimizer
    criterion = nn.CrossEntropyLoss()
    optimizer = optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)

    # Training history
    history = {
        "train_loss": [],
        "val_loss": [],
        "train_acc": [],
        "val_acc": [],
        "lr": [],
        "best_val_loss": float("inf"),
        "epochs_no_improve": 0,
        "early_stopped": False,
    }

    # Use the training label mapping when supplied so test indices align with
    # the classes the model was actually trained on.
    if label_to_idx:
        class_to_idx = dict(label_to_idx)
        class_names = sorted(class_to_idx)
    else:
        class_names = sorted(set(ex.intent for ex in test_examples))
        class_to_idx = {name: i for i, name in enumerate(class_names)}
    n_classes = len(class_names)
    idx_to_class = {i: name for name, i in class_to_idx.items()}

    # Convert test examples to tensors
    X_test, y_test = create_feature_vectors(test_examples, {}, INPUT_DIM)
    y_test_idx = [class_to_idx.get(label, 0) for label in y_test]  # default to 0 if unknown

    # Training loop
    print(f"\nStarting training Starting training on {device}...")
    print(f"   Model: TinyFeedForwardNN({INPUT_DIM} -> {HIDDEN_DIMS} -> {OUTPUT_DIM})")
    print(f"   Epochs: max {epochs}, patience: {patience}")
    print(f"   Classes: {n_classes} ({', '.join(class_names)})")
    print("-" * 60)

    for epoch in range(1, epochs + 1):
        model.train()
        epoch_train_loss = 0.0
        epoch_train_correct = 0
        epoch_train_total = 0

        # Training phase
        for batch_X, batch_y in train_loader:
            batch_X = batch_X.to(device)
            batch_y = batch_y.to(device)

            optimizer.zero_grad()
            logits = model(batch_X)
            loss = criterion(logits, batch_y)
            loss.backward()
            optimizer.step()

            epoch_train_loss += loss.item()

            # Accuracy
            with torch.no_grad():
                probs = model.predict_probabilities(batch_X)
                predictions = torch.argmax(probs, dim=1)
                epoch_train_total += batch_y.size(0)
                epoch_train_correct += (predictions == batch_y).sum().item()

        avg_train_loss = epoch_train_loss / max(1, len(train_loader))
        avg_train_acc = epoch_train_correct / max(1, epoch_train_total) * 100

        # Validation phase
        model.eval()
        epoch_val_loss = 0.0
        epoch_val_correct = 0
        epoch_val_total = 0

        with torch.no_grad():
            for batch_X, batch_y in val_loader:
                batch_X = batch_X.to(device)
                batch_y = batch_y.to(device)

                logits = model(batch_X)
                loss = criterion(logits, batch_y)
                epoch_val_loss += loss.item()

                probs = model.predict_probabilities(batch_X)
                predictions = torch.argmax(probs, dim=1)
                epoch_val_total += batch_y.size(0)
                epoch_val_correct += (predictions == batch_y).sum().item()

        avg_val_loss = epoch_val_loss / max(1, len(val_loader))
        avg_val_acc = epoch_val_correct / max(1, epoch_val_total) * 100

        # Update history
        history["train_loss"].append(avg_train_loss)
        history["val_loss"].append(avg_val_loss)
        history["train_acc"].append(avg_train_acc)
        history["val_acc"].append(avg_val_acc)
        history["lr"].append(lr)

        # Early stopping check
        if avg_val_loss < history["best_val_loss"]:
            history["best_val_loss"] = avg_val_loss
            history["epochs_no_improve"] = 0
            # Save best model
            try:
                DEFAULT_MODEL_DIR.mkdir(parents=True, exist_ok=True)
                torch.save({
                    "epoch": epoch,
                    "model_state_dict": model.state_dict(),
                    "optimizer_state_dict": optimizer.state_dict(),
                    "config": {
                        "input_dim": INPUT_DIM,
                        "hidden_dims": HIDDEN_DIMS,
                        "output_dim": model.output_dim,
                        "activation": ACTIVATION,
                        "normalization": NORMALIZATION,
                        "dropout_rate": DROPOUT_RATE,
                        "use_residual": USE_RESIDUAL,
                    },
                    "class_to_idx": class_to_idx,
                    "idx_to_class": idx_to_class,
                }, DEFAULT_CHECKPOINT_PATH)
            except Exception as e:
                print(f"  WARNING Could not save checkpoint: {e}", file=sys.stderr)
        else:
            history["epochs_no_improve"] += 1

        # Print epoch summary
        print(
            f"Epoch {epoch:3d}/{epochs} | "
            f"Train Loss: {avg_train_loss:.4f} ({avg_train_acc:.1f}%) | "
            f"Val Loss: {avg_val_loss:.4f} ({avg_val_acc:.1f}%) | "
            f"Best Val: {history['best_val_loss']:.4f} | "
            f"Patience: {history['epochs_no_improve']}/{patience}"
        )

        # Early stopping
        if history["epochs_no_improve"] >= patience:
            print(f"\n  -> Early stopping triggered after {epoch} epochs")
            history["early_stopped"] = True
            break

    # Final evaluation on test set
    print("\n" + "=" * 60)
    print("Final evaluation on held-out test set")
    print("=" * 60)

    model.eval()
    with torch.no_grad():
        X_test_tensor = torch.tensor(X_test, dtype=torch.float32).to(device)
        y_test_tensor = torch.tensor(y_test_idx, dtype=torch.long).to(device)

        logits = model(X_test_tensor)
        loss = criterion(logits, y_test_tensor)
        probs = model.predict_probabilities(X_test_tensor)
        predictions = torch.argmax(probs, dim=1).cpu().numpy()

        test_loss = loss.item()
        test_acc = np.mean(predictions == np.array(y_test_idx)) * 100

        print(f"Test Loss: {test_loss:.4f}")
        print(f"Test Accuracy: {test_acc:.1f}%")
        print(f"Test Set Size: {len(test_examples)} examples")

        # Per-class classification report
        print("\nPer-class recall (correct / actual):")
        for class_name in class_names:
            true_idx = class_to_idx.get(class_name)
            if true_idx is None:
                continue
            true_for_class = sum(1 for t in y_test_idx if t == true_idx)
            correct_for_class = sum(
                1 for p, t in zip(predictions, y_test_idx)
                if t == true_idx and p == true_idx
            )
            if true_for_class > 0:
                recall = correct_for_class / true_for_class * 100
                print(f"  {class_name:20s}: {correct_for_class}/{true_for_class} ({recall:.1f}%)")

    # Return training history and metrics
    metrics = {
        "train_loss": history["train_loss"],
        "val_loss": history["val_loss"],
        "train_acc": history["train_acc"],
        "val_acc": history["val_acc"],
        "test_loss": test_loss,
        "test_acc": float(test_acc),
        "test_examples": len(test_examples),
        "best_val_loss": history["best_val_loss"],
        "early_stopped": history["early_stopped"],
        "epochs_trained": len(history["train_loss"]),
        "model_config": {
            "input_dim": INPUT_DIM,
            "hidden_dims": HIDDEN_DIMS,
            "output_dim": model.output_dim,
            "activation": ACTIVATION,
            "normalization": NORMALIZATION,
            "dropout_rate": DROPOUT_RATE,
        },
        "dataset_version": datetime.now().strftime("%Y%m%d"),
    }

    return metrics


# ──────────────────────────────────────────────────────────────────────
# DataLoader creation
# ──────────────────────────────────────────────────────────────────────

def create_dataloaders(X_train: np.ndarray, y_train: List[int],
                       X_val: np.ndarray | None = None, y_val: List[int] | None = None,
                       batch_size: int = BATCH_SIZE) -> Tuple[torch.utils.data.DataLoader, ...]:
    """Create PyTorch DataLoaders from pre-split train (and optional val) arrays.

    This does NOT re-split internally: the caller provides the stratified
    train and validation sets so the validation set is genuinely held out
    (the previous implementation re-split only the train array, leaking
    training data into validation and defeating early stopping).

    Args:
        X_train: Training feature array of shape (n_train, input_dim)
        y_train: Training label index list
        X_val: Optional validation feature array
        y_val: Optional validation label index list
        batch_size: Batch size for training

    Returns:
        Tuple of (train_loader, val_loader). val_loader is empty if no val data.
    """
    train_dataset = torch.utils.data.TensorDataset(
        torch.tensor(X_train, dtype=torch.float32),
        torch.tensor(y_train, dtype=torch.long),
    )

    kwargs = {"num_workers": 0, "pin_memory": False}  # CPU: no pin_memory

    train_loader = torch.utils.data.DataLoader(
        train_dataset, batch_size=batch_size, shuffle=True, **kwargs
    )

    if X_val is not None and y_val is not None and len(X_val) > 0:
        val_dataset = torch.utils.data.TensorDataset(
            torch.tensor(X_val, dtype=torch.float32),
            torch.tensor(y_val, dtype=torch.long),
        )
    else:
        val_dataset = torch.utils.data.TensorDataset(
            torch.zeros((0, X_train.shape[1]), dtype=torch.float32),
            torch.zeros((0,), dtype=torch.long),
        )

    val_loader = torch.utils.data.DataLoader(
        val_dataset, batch_size=batch_size, shuffle=False, **kwargs
    )

    return train_loader, val_loader


# ──────────────────────────────────────────────────────────────────────
# Main training function
# ──────────────────────────────────────────────────────────────────────

def main():
    """Main entry point for the training pipeline."""
    print("=" * 70)
    print("F.R.I.D.A.Y. Neural Intent Classifier - Training Pipeline")
    print("=" * 70)

    # Parse simple CLI args
    epochs = MAX_EPOCHS
    data_path = DEFAULT_DATA_PATH
    for i, arg in enumerate(sys.argv[1:]):
        if arg.startswith("--epochs="):
            try:
                epochs = int(arg.split("=", 1)[1])
            except ValueError:
                pass
        elif arg.startswith("--data="):
            data_path = Path(arg.split("=", 1)[1])
        elif arg.startswith("--"):
            print(f"Unknown argument: {arg}", file=sys.stderr)

    # Ensure output directories exist
    DEFAULT_MODEL_DIR.mkdir(parents=True, exist_ok=True)

    # Step 1: Load dataset
    print("\n[1/7] Loading dataset...")
    examples = load_dataset(data_path)
    if len(examples) == 0:
        print("❌ No examples loaded. Exiting.", file=sys.stderr)
        print(f"   Expected format: JSONL with 'intent' and 'utterance' fields per line")
        print(f"   Looking at: {data_path}")
        sys.exit(1)

    print(f"   Loaded {len(examples)} examples")

    # Step 2: Build vocabulary and create feature vectors
    print("\n[2/7] Building vocabulary and feature vectors...")
    vocab = build_vocab(examples)
    print(f"   Vocabulary size: {len(vocab)} unique tokens")

    X, y = create_feature_vectors(examples, vocab, INPUT_DIM)
    print(f"   Feature matrix shape: {X.shape} (samples × {INPUT_DIM})")

    # Step 3: Create train/val/test splits
    print("\n[3/7] Creating train/val/test splits (stratified)...")
    train_examples, val_examples, test_examples = stratified_split(examples)

    # Create feature vectors for each split
    X_train, y_train = create_feature_vectors(train_examples, vocab, INPUT_DIM)
    X_val, y_val = create_feature_vectors(val_examples, vocab, INPUT_DIM)
    X_test, y_test = create_feature_vectors(test_examples, vocab, INPUT_DIM)

    # Determine output dimension from data
    global OUTPUT_DIM
    all_intents = set(ex.intent for ex in examples)
    OUTPUT_DIM = max(len(all_intents), 10)  # At least 10 classes
    print(f"   Output classes: {OUTPUT_DIM} intents")

    # Map intent labels to indices
    all_intents_sorted = sorted(all_intents)
    intent_to_idx = {name: i for i, name in enumerate(all_intents_sorted)}
    idx_to_intent = {i: name for name, i in intent_to_idx.items()}

    # Remap y values
    y_train_idx = [intent_to_idx.get(label, 0) for label in y_train]
    y_val_idx = [intent_to_idx.get(label, 0) for label in y_val]
    y_test_idx = [intent_to_idx.get(label, 0) for label in y_test]

    # Step 4: Create DataLoaders
    print("\n[4/7] Creating DataLoaders...")
    train_loader, val_loader = create_dataloaders(
        X_train, y_train_idx, X_val=X_val, y_val=y_val_idx, batch_size=BATCH_SIZE
    )
    print(f"   Train: {len(train_loader.dataset)} samples, "
          f"Val: {len(val_loader.dataset)}")

    # Step 5: Initialize model
    print("\n[5/7] Initializing neural network...")
    model = TinyFeedForwardNN(
        input_dim=INPUT_DIM,
        hidden_dims=HIDDEN_DIMS,
        output_dim=OUTPUT_DIM,
        activation=ACTIVATION,
        normalization=NORMALIZATION,
        dropout_rate=DROPOUT_RATE,
        use_residual=USE_RESIDUAL,
    )

    # Count parameters
    n_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    print(f"   Parameters: {n_params:,} trainable")
    print(f"   Model size: ~{n_params * 4 / 1024:.1f} KB (float32)")

    # Step 6: Train model
    print("\n[6/7] Training...")
    device = torch.device("cpu")
    metrics = train_model(
        model, train_loader, val_loader, test_examples,
        epochs=epochs, device=device, label_to_idx=intent_to_idx
    )

    # Step 7: Save artifacts
    print("\n[7/7] Saving artifacts...")

    # Save checkpoint
    checkpoint_data = {
        "model_state_dict": model.state_dict(),
        "config": {
            "input_dim": INPUT_DIM,
            "hidden_dims": HIDDEN_DIMS,
            "output_dim": OUTPUT_DIM,
            "activation": ACTIVATION,
            "normalization": NORMALIZATION,
            "dropout_rate": DROPOUT_RATE,
            "use_residual": USE_RESIDUAL,
        },
        "class_to_idx": intent_to_idx,
        "idx_to_class": {v: k for k, v in intent_to_idx.items()},
        "version": "1.0",
        "training_date": datetime.now().isoformat(),
    }

    with open(DEFAULT_CHECKPOINT_PATH, "wb") as f:
        torch.save(checkpoint_data, f)
    print(f"   [OK] Checkpoint saved to {DEFAULT_CHECKPOINT_PATH}")

    # Save metrics
    with open(DEFAULT_METRICS_PATH, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=2)
    print(f"   [OK] Metrics saved to {DEFAULT_METRICS_PATH}")

    # Save metadata
    metadata = {
        "model_version": "1.0",
        "framework": "pytorch",
        "input_dim": INPUT_DIM,
        "hidden_dims": HIDDEN_DIMS,
        "output_dim": OUTPUT_DIM,
        "activation": ACTIVATION,
        "normalization": NORMALIZATION,
        "dropout_rate": DROPOUT_RATE,
        "use_residual": USE_RESIDUAL,
        "dataset_version": metrics["dataset_version"],
        "dataset_size": len(examples),
        "train_examples": len(train_examples),
        "val_examples": len(val_examples),
        "test_examples": len(test_examples),
        "test_accuracy": metrics["test_acc"],
        "best_val_loss": metrics["best_val_loss"],
        "early_stopped": metrics["early_stopped"],
        "epochs_trained": metrics["epochs_trained"],
        "rng_seed": RANDOM_SEED,
    }

    with open(DEFAULT_METADATA_PATH, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)
    print(f"   [OK] Metadata saved to {DEFAULT_METADATA_PATH}")

    # Print summary
    print("\n" + "=" * 70)
    print("Training Complete Training Complete!")
    print("=" * 70)
    print(f"  Final test accuracy: {metrics['test_acc']:.1f}%")
    print(f"  Best validation loss: {metrics['best_val_loss']:.4f}")
    print(f"  Epochs trained: {metrics['epochs_trained']}")
    print(f"  Early stopping: {'YES' if metrics['early_stopped'] else 'NO'}")
    print(f"  Model checkpoint: {DEFAULT_CHECKPOINT_PATH}")
    print(f"  Metrics: {DEFAULT_METRICS_PATH}")
    print(f"  Metadata: {DEFAULT_METADATA_PATH}")
    print("\nNext steps:")
    print("  1. Load the checkpoint in core/neural/inference.py")
    print("  2. Test predictions with: python -c \"from core.neural import predict_intent; r = predict_intent('open terminal'); print(r)\"")
    print("  3. Connect to the Flask /api/neural/predict endpoint")
    print("=" * 70)


if __name__ == "__main__":
    main()