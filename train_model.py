#!/usr/bin/env python3
"""Train the PyTorch NeuralNet model on intent classification dataset and save checkpoint."""

import json
import random
import torch
import torch.nn as nn
import torch.optim as optim
from torch.utils.data import DataLoader, Dataset
from pathlib import Path
from collections import Counter

# ──────────────────────────────────────────────────────────────────────
# Simple text feature extractor (matching TextFeatureExtractor logic)
# ──────────────────────────────────────────────────────────────────────

class SimpleTextFeatureExtractor:
    """Maps text utterances to dense float32 vectors - simplified version."""

    def __init__(self, target_dim: int = 128):
        self.target_dim = target_dim

    def extract(self, text: str) -> list:
        """Map text to a fixed-dimension vector using character n-gram hashing."""
        clean_text = text.strip().lower()
        if not clean_text:
            return [0.0] * self.target_dim

        vector = [0.0] * self.target_dim
        words = clean_text.split()

        # Word-level hashing with positional encoding
        for pos, word in enumerate(words):
            word_hash = 0
            for char in word:
                word_hash = (word_hash * 31 + ord(char)) & 0xFFFFFFFF
            idx1 = word_hash % self.target_dim
            idx2 = (word_hash >> 16) % self.target_dim
            weight = 1.0 / (pos + 1) ** 0.5
            vector[idx1] += weight
            vector[idx2] += weight * 0.5

        # Character 3-gram hashing for subword robustness
        padded = f"_{clean_text}_"
        for i in range(len(padded) - 2):
            trigram = padded[i : i + 3]
            tri_hash = 0
            for c in trigram:
                tri_hash = (tri_hash * 37 + ord(c)) & 0xFFFFFFFF
            idx = tri_hash % self.target_dim
            vector[idx] += 0.35

        # Non-linear compression and L2 normalization
        import numpy as np
        v = np.tanh(np.array(vector, dtype=np.float32))
        norm = float(np.linalg.norm(v))
        if norm > 1e-6:
            v = v / norm
        return v.tolist()

# ──────────────────────────────────────────────────────────────────────
# Dataset class
# ──────────────────────────────────────────────────────────────────────

class IntentDataset(Dataset):
    """Dataset for intent classification."""

    def __init__(self, examples, word_to_idx, max_len=32):
        self.examples = examples
        self.word_to_idx = word_to_idx
        self.max_len = max_len

    def __len__(self):
        return len(self.examples)

    def __getitem__(self, idx):
        ex = self.examples[idx]
        text = ex["utterance"]
        label = ex["intent"]

        # Simple text featurization
        vec = SimpleTextFeatureExtractor(target_dim=128).extract(text)

        # Convert label to index
        # Build label mapping on the fly
        return torch.tensor(vec, dtype=torch.float32), label

def collate_fn(batch):
    vectors, labels = zip(*batch)
    # vectors is list of 128-dim lists, labels is list of strings
    vectors = torch.stack(vectors)  # (batch, 128)
    return vectors, list(labels)

# ──────────────────────────────────────────────────────────────────────
# Main training function
# ──────────────────────────────────────────────────────────────────────

def main():
    # Load dataset splits
    train_examples = []
    val_examples = []
    test_examples = []

    for split_name in ['train', 'val', 'test']:
        with open(f'data/{split_name}.jsonl') as f:
            examples = [json.loads(line) for line in f]
        if split_name == 'train':
            train_examples = examples
        elif split_name == 'val':
            val_examples = examples
        else:
            test_examples = examples

    print(f"Train: {len(train_examples)}, Val: {len(val_examples)}, Test: {len(test_examples)}")

    # Build label mapping from training data
    all_labels = sorted(set(ex["intent"] for ex in train_examples))
    label_to_idx = {label: i for i, label in enumerate(all_labels)}
    idx_to_label = {i: label for label, i in label_to_idx.items()}
    num_classes = len(all_labels)

    print(f"Classes: {num_classes} -> {all_labels}")

    # Create datasets
    train_dataset = IntentDataset(train_examples, label_to_idx)
    val_dataset = IntentDataset(val_examples, label_to_idx)
    test_dataset = IntentDataset(test_examples, label_to_idx)

    # DataLoaders
    train_loader = DataLoader(train_dataset, batch_size=8, shuffle=True, collate_fn=collate_fn)
    val_loader = DataLoader(val_dataset, batch_size=8, shuffle=False, collate_fn=collate_fn)
    test_loader = DataLoader(test_dataset, batch_size=8, shuffle=False, collate_fn=collate_fn)

    # ────────────────────────────────────────────────────────────────
    # Model: reuse the NeuralNet architecture from desktop_assistant_nn.py
    # ────────────────────────────────────────────────────────────────

    from neural_network.desktop_assistant_nn import NetworkConfig, NeuralNet

    config = NetworkConfig(
        input_dim=128,
        hidden_dims=(256, 128, 64),
        output_dim=num_classes,
        activation="silu",
        normalization="layer_norm",
        dropout_rate=0.1,
        use_residual=True,
    )

    model = NeuralNet(config)
    print(f"Model created: {model}")

    # ────────────────────────────────────────────────────────────────
    # Training setup
    # ────────────────────────────────────────────────────────────────
    device = torch.device("cpu")
    model.to(device)

    criterion = nn.CrossEntropyLoss()
    optimizer = optim.AdamW(model.parameters(), lr=0.001, weight_decay=1e-4)

    # ────────────────────────────────────────────────────────────────
    # Training loop
    # ────────────────────────────────────────────────────────────────
    n_epochs = 20
    best_val_acc = 0.0

    for epoch in range(1, n_epochs + 1):
        # Training
        model.train()
        train_loss = 0.0
        train_correct = 0
        train_total = 0

        for vectors, labels in train_loader:
            # Convert string labels to indices
            label_indices = [label_to_idx[l] for l in labels]
            label_tensor = torch.tensor(label_indices, dtype=torch.long).to(device)

            optimizer.zero_grad()
            outputs = model(vectors.to(device))
            loss = criterion(outputs, label_tensor)
            loss.backward()
            optimizer.step()

            train_loss += loss.item()
            _, predicted = torch.max(outputs.data, 1)
            train_total += label_tensor.size(0)
            train_correct += (predicted == label_tensor).sum().item()

        train_acc = 100.0 * train_correct / train_total
        train_loss_avg = train_loss / len(train_loader)

        # Validation
        model.eval()
        val_loss = 0.0
        val_correct = 0
        val_total = 0

        with torch.no_grad():
            for vectors, labels in val_loader:
                label_indices = [label_to_idx[l] for l in labels]
                label_tensor = torch.tensor(label_indices, dtype=torch.long).to(device)

                outputs = model(vectors.to(device))
                loss = criterion(outputs, label_tensor)
                val_loss += loss.item()
                _, predicted = torch.max(outputs.data, 1)
                val_total += label_tensor.size(0)
                val_correct += (predicted == label_tensor).sum().item()

        val_acc = 100.0 * val_correct / val_total
        val_loss_avg = val_loss / len(val_loader)

        print(
            f"Epoch {epoch:02d} | "
            f"Train loss {train_loss_avg:.4f} acc {train_acc:.2f}% | "
            f"Val loss {val_loss_avg:.4f} acc {val_acc:.2f}%"
        )

        # Save best model
        if val_acc > best_val_acc:
            best_val_acc = val_acc
            # Save checkpoint
            checkpoint_path = Path("models/intent_router.pt")
            checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

            torch.save(
                {
                    "state_dict": model.state_dict(),
                    "config": config,
                    "label_to_idx": label_to_idx,
                    "idx_to_label": idx_to_label,
                    "val_accuracy": val_acc,
                    "epoch": epoch,
                },
                checkpoint_path,
            )
            print(f"  → Saved best checkpoint to {checkpoint_path} (val acc {val_acc:.2f}%)")

    # ────────────────────────────────────────────────────────────────
    # Final evaluation on test set
    # ────────────────────────────────────────────────────────────────
    print("\n=== Final test evaluation ===")
    model.eval()
    test_correct = 0
    test_total = 0
    all_preds = []
    all_targets = []

    with torch.no_grad():
        for vectors, labels in test_loader:
            label_indices = [label_to_idx[l] for l in labels]
            label_tensor = torch.tensor(label_indices, dtype=torch.long).to(device)

            outputs = model(vectors.to(device))
            _, predicted = torch.max(outputs.data, 1)
            test_total += label_tensor.size(0)
            test_correct += (predicted == label_tensor).sum().item()

            all_preds.extend(predicted.cpu().numpy().tolist())
            all_targets.extend(label_tensor.cpu().numpy().tolist())

    test_acc = 100.0 * test_correct / test_total

    # Per-class precision/recall/F1
    from sklearn.metrics import classification_report
    print(classification_report(
        [idx_to_label[t] for t in all_targets],
        [idx_to_label[p] for p in all_preds],
        target_names=all_labels,
    ))

    print(f"\nTest accuracy: {test_acc:.2f}%")

    # ────────────────────────────────────────────────────────────────
    # Save metadata
    # ────────────────────────────────────────────────────────────────
    metadata = {
        "architecture": "NeuralNet",
        "input_dim": 128,
        "hidden_dims": [256, 128, 64],
        "output_dim": num_classes,
        "num_classes": num_classes,
        "classes": all_labels,
        "activation": "silu",
        "normalization": "layer_norm",
        "dropout_rate": 0.1,
        "use_residual": True,
        "label_to_idx": label_to_idx,
        "idx_to_label": idx_to_label,
        "dataset_version": "1.0",
        "train_examples": len(train_examples),
        "val_examples": len(val_examples),
        "test_examples": len(test_examples),
        "epochs_trained": n_epochs,
        "final_test_accuracy": float(test_acc),
        "best_val_accuracy": float(best_val_acc),
        "framework": "pytorch",
        "pytorch_version": torch.__version__,
        "optimizer": "AdamW",
        "loss": "CrossEntropyLoss",
        "random_seed": 42,
    }

    metadata_path = Path("models/intent_router_metadata.json")
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(json.dumps(metadata, indent=2))
    print(f"\nMetadata saved to {metadata_path}")

    # ────────────────────────────────────────────────────────────────
    # Save training examples hash for reproducibility
    # ────────────────────────────────────────────────────────────────
    import hashlib
    all_train_texts = "".join(ex["utterance"] for ex in train_examples)
    train_hash = hashlib.sha256(all_train_texts.encode()).hexdigest()[:12]
    print(f"Training dataset hash: {train_hash}")

    print("\n✅ Training complete!")


if __name__ == "__main__":
    main()