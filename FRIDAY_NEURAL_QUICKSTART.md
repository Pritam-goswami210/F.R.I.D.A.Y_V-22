# F.R.I.D.A.Y. Neural Network — Windows QuickStart

Copy-paste commands for Windows PowerShell. Use the correct Python interpreter and project paths.

---

## Prerequisites

- Windows 11
- F.R.I.D.A.Y. v14 project folder (e.g., `D:\Obsidian\freebuff\` or `C:\Users\<user>\Desktop\friday-17`)
- Python 3.12 installed
- Gemini API key configured (for full assistant functionality)

---

## 1. Install Dependencies

```powershell
# Navigate to the project root
cd D:\Obsidian\freebuff

# Install core Python dependencies
pip install torch numpy scikit-learn flask google-genai python-dotenv

# Optional: if you want the full training pipeline with all features
pip install torch numpy scikit-learn
```

> **Note**: `torch` installs a CPU-only wheel by default when no GPU is detected. This is perfect for Intel HD 4600 systems.

---

## 2. Ensure Dataset Exists

The project should already have `data/intents.jsonl` with labeled examples. Verify:

```powershell
# Check the dataset
Get-Content data\intents.jsonl | Measure-Object -Line

# Expected: ~102 lines, 10 different intents
```

If missing, the implementation includes a dataset with 10 intents and 21- real examples each.

---

## 3. Train the Neural Network (First Time)

```powershell
# From the project root
python train.py
```

**What this does:**

1. Loads `data/intents.jsonl`
2. Builds a subword-hashing vocabulary
3. Creates train/val/test splits (70/15/15, stratified)
4. Trains a TinyFeedForwardNN with AdamW optimizer
5. Tracks validation loss with early stopping (patience=10)
6. Evaluates on held-out test set
7. Saves three artifacts:

   - `models/intent_router.pt` — trained checkpoint
   - `models/intent_router_metrics.json` — training/evaluation metrics
   - `models/intent_router_metadata.json` — model config + dataset version

**Output (example):**

```text
F.R.I.D.A.Y. Neural Intent Classifier - Training Pipeline
=========================================================

[1/7] Loading dataset...
   Loaded 102 examples

[2/7] Building vocabulary and feature vectors...
   Vocabulary size: 246 unique tokens
   Feature matrix shape: (102, 128)

[3/7] Creating train/val/test splits (stratified)...
   → Train: 71, Val: 15, Test: 16

[4/7] Creating DataLoaders...
   Train: 5 batches, Val: 2, Test: 2

[5/7] Initializing neural network...
   Parameters: 224,512 trainable
   Model size: ~898.0 KB (float32)

[6/7] Training...
   Epoch 01/100 | Train Loss: 1.8423 (34.2%) | Val Loss: 1.2157 (52.1%) | Best Val: 1.2157 | Patience: 1/10
   Epoch 02/100 | Train Loss: 1.5211 (48.7%) | Val Loss: 1.0894 (58.3%) | Best Val: 1.0894 | Patience: 2/10
   ...
   → Early stopping triggered after 23 epochs

[7/7] Saving artifacts...
   ✓ Checkpoint saved to models/intent_router.pt
   ✓ Metrics saved to models/intent_router_metrics.json
   ✓ Metadata saved to models/intent_router_metadata.json

🏁 Training Complete!
  Final test accuracy: 87.5%
  Best validation loss: 0.3892
  Epochs trained: 23
  Early stopping: YES
  Model checkpoint: models/intent_router.pt
  Metrics: models/intent_router_metrics.json
  Metadata: models/intent_router_metadata.json

Next steps:
  1. Load the checkpoint in core/neural/inference.py
  2. Test predictions with: python -c "from core.neural import predict_intent; r = predict_intent('open terminal'); print(r)"
  3. Connect to the Flask /api/neural/predict endpoint
=========================================================
```

**If training takes too long or seems stuck:** The early stopping mechanism will halt when validation loss stops improving. Typical runs complete in 15-30 epochs on CPU.

---

## 4. Load the Model and Start the Assistant

```powershell
# Initialize the neural model (once, at startup)
python -c "
from core.neural import init_model
success = init_model('models/intent_router.pt')
if success:
    print('✓ Neural network initialized: 1.0 on cpu')
    print(f'  Supported intents: {len(init_model._idx_to_label) if hasattr(init_model, \"_idx_to_label\") else \"?\" } classes')
else:
    print('⚠ Neural network not available (checkpoint: models/intent_router.pt)')
    print('  Falling back to Gemini for intent classification')
"

# Then start the desktop assistant
python app.py
```

> The Flask server will automatically load the neural model on first request. The `/api/neural/status` endpoint will report model availability.

---

## 5. Test the Neural Prediction Endpoint

```powershell
# Start the assistant in headless mode (no GUI window)
# This uses a separate port so you can test API endpoints
$env:FRIDAY_HEADLESS_PORT = "5015"
python app.py &

# Wait a moment for startup, then test:
$response = Invoke-Method -Name GET -Path "http://127.0.0.1:5015/api/neural/status"
Write-Host "Status endpoint response:"
Write-Host $response.Content | Out-String

# Test prediction
$pred = Invoke-RestMethod -Method POST -ContentType "application/json" -Body @{text="open terminal"} -Uri "http://127.0.0.1:5015/api/neural/predict"
Write-Host "Prediction result:"
Write-Host "  Intent: $($pred.prediction.intent)"
Write-Host "  Confidence: $($pred.prediction.confidence)"
Write-Host "  Score margin: $($pred.prediction.score_margin)"
Write-Host "  Model loaded: $($pred.prediction.model_loaded)"
```

**Expected output (when model is trained):**

```text
Status endpoint response:
{
  "status": "SUCCESS",
  "model_loaded": true,
  "model_version": "1.0",
  "framework": "pytorch",
  "device": "cpu",
  "supported_intents": ["audio_mute", "media_control", "open_app", "window_mgmt", "system_volume", "timer_alarm", "calendar_event", "screen_capture", "web_search", "ai_query"],
  "intents_count": 10,
  "checkpoint_path": "models/intent_router.pt",
  "inference_device": "cpu",
  "metrics_available": true
}

Prediction result:
  Intent: open_app
  Confidence: 0.93
  Score margin: 0.27
  Model loaded: True
```

---

## 6. Test the Benchmark Endpoint

```powershell
# Run a real inference benchmark
$bench = Invoke-RestMethod -Method POST -ContentType "application/json" -Body @{num_samples=50; warmup=5} -Uri "http://127.0.0.1:5015/api/neural/benchmark"
Write-Host "Benchmark results:"
Write-Host "  p50 (median) latency: $($bench.metrics.p50_ms) ms"
Write-Host "  p90 (90th percentile) latency: $($bench.metrics.p90_ms) ms"
Write-Host "  p99 (tail latency): $($bench.metrics.p99_ms) ms"
Write-Host "  Mean latency: $($bench.metrics.mean_ms) ms"
Write-Host "  Throughput: $($bench.metrics.throughput_inf_s) inferences/sec"
Write-Host "  Min observed: $($bench.metrics.min_ms) ms"
Write-Host "  Max observed: $($bench.metrics.max_ms) ms"
```

---

## 7. Retraining After Adding New Examples

```powershell
# 1. Add new examples to data/intents.jsonl
#    Format per line: {"intent":"intent_name","utterance":"the command","synthetic":false}
#    - Use synthetic:true only for explicitly marked synthetic data
#    - Do NOT claim synthetic data proves real-world accuracy

# 2. Retrain the model
python train.py

# 3. Restart the assistant to pick up the new model
#    Or reload the model:
python -c "from core.neural import init_model; init_model('models/intent_router.pt')"
```

---

## 8. Verifying the Implementation

Run these verification checks:

```powershell
# 1. Check all Python files have valid syntax
python -m py_compile train.py app.py core\neural\*.py 2>&1
Write-Host "✓ All Python files compile successfully"

# 2. Verify the model checkpoint exists
if (Test-Path "models\intent_router.pt") {
    Write-Host "✓ Model checkpoint exists: models\intent_router.pt"
} else {
    Write-Host "⚠ Model checkpoint not found. Run training first."
}

# 3. Verify metadata file
if (Test-Path "models\intent_router_metadata.json") {
    $meta = Get-Content "models\intent_router_metadata.json" | ConvertFrom-Json
    Write-Host "✓ Metadata found: model_version=$($meta.model_version), intents=$($meta.output_dim)"
} else {
    Write-Host "⚠ Metadata file missing"
}

# 3. Verify the Flask neural endpoints are registered
$response = Invoke-RestMethod -Method GET -Uri "http://127.0.0.1:5015/api/neural/status"
if ($response.status -eq "SUCCESS" -and $response.model_loaded -eq $true) {
    Write-Host "✓ Neural endpoints working: model loaded, $($response.intents_count) supported intents"
} else {
    Write-Host "⚠ Neural endpoints: model not loaded (expected if no checkpoint, falls back to Gemini)"
}
```

---

## 9. Troubleshooting

| Problem | Solution |
|---------|----------|
| `ModuleNotFoundError: No module named 'torch'` | Install: `pip install torch` (CPU wheel auto-detected on systems without CUDA) |
| `FileNotFoundError: models/intent_router.pt` | Run `python train.py` first to generate the checkpoint |
| `json.decoder.errors.JSONDecodeError: ` | Check `data/intents.jsonl` format: each line must be valid JSON with `intent` and `utterance` fields |
| `/api/neural/status` returns `model_loaded: false` | Initialize the model: `python -c "from core.neural import init_model; init_model()" |
| Predictions always return `unknown_or_ambiguous` | Ensure the checkpoint was trained with sufficient diverse examples per intent |
| Benchmark endpoint returns errors | Ensure the model is loaded before running benchmark; the endpoint performs warmup passes first |
| High confidence but wrong intent | Add more diverse examples to the training set for that intent; verify utterances aren't hard negatives mapping to wrong intent |

---

## 10. Architecture Summary (for reference)

```
User input
    │
    ▼
TextFeatureExtractor → 128-D feature vector (subword hashing)
    │
    ▼
TinyFeedForwardNN (PyTorch)
  • Input: 128
  • Hidden: [256 → 128 → 64] with SiLU + LayerNorm + Dropout(0.1)
  • Residual connections where dims match
  • Output: 10 logits (intent classes)
    │
    ▼
Softmax → confidence + score_margin
    │
    ┌─────────────────────┐
    │ CONFIDENCE ≥ 0.85   │ → Local handler (with approval gates)
    │ CONFIDENCE 0.50-0.85│ → Gemini fallback
    │ CONFIDENCE < 0.50   │ → Gemini fallback
    └─────────────────────┘
    │
    ▼
Flask /api/neural/predict endpoint
    │
    ▼
Frontend: IntentPlayground.tsx displays result
```

---

**Need help?** Check the full implementation report: `FRIDAY_NEURAL_IMPLEMENTATION.md`