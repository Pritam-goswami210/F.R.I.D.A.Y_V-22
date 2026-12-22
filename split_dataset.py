#!/usr/bin/env python3
"""Split intents.jsonl into train/val/test with 70/15/15 stratified split."""

import json
import random
from sklearn.model_selection import train_test_split

# Load all examples
with open('data/intents.jsonl', 'r') as f:
    all_examples = [json.loads(line) for line in f]

# Group by intent
by_intent = {}
for ex in all_examples:
    intent = ex['intent']
    if intent not in by_intent:
        by_intent[intent] = []
    by_intent[intent].append(ex)

print(f"Total examples: {len(all_examples)}")
print(f"Intents: {sorted(by_intent.keys())}")
for k, v in sorted(by_intent.items()):
    print(f"  {k}: {len(v)} examples")

# Create stratified splits (70/15/15)
random.seed(42)

train_examples = []
val_examples = []
test_examples = []

for intent, examples in by_intent.items():
    # First split: 80% train+val, 20% test
    trainval, test = train_test_split(examples, test_size=0.2, random_state=42)
    # Second split: 75% train, 25% val from trainval -> 70% total train, 15% total val
    train, val = train_test_split(trainval, test_size=0.25, random_state=42)
    
    train_examples.extend(train)
    val_examples.extend(val)
    test_examples.extend(test)

# Shuffle each split
random.shuffle(train_examples)
random.shuffle(val_examples)
random.shuffle(test_examples)

print(f"\nTrain: {len(train_examples)} examples")
print(f"Val: {len(val_examples)} examples")
print(f"Test: {len(test_examples)} examples")

# Write splits
with open('data/train.jsonl', 'w') as f:
    for ex in train_examples:
        f.write(json.dumps(ex) + '\n')

with open('data/val.jsonl', 'w') as f:
    for ex in val_examples:
        f.write(json.dumps(ex) + '\n')

with open('data/test.jsonl', 'w') as f:
    for ex in test_examples:
        f.write(json.dumps(ex) + '\n')

# Verify no duplicates across splits
all_train_ids = set((e['intent'], e['utterance']) for e in train_examples)
all_val_ids = set((e['intent'], e['utterance']) for e in val_examples)
all_test_ids = set((e['intent'], e['utterance']) for e in test_examples)

print(f"\nTrain/Val overlap: {len(all_train_ids & all_val_ids)}")
print(f"Train/Test overlap: {len(all_train_ids & all_test_ids)}")
print(f"Val/Test overlap: {len(all_val_ids & all_test_ids)}")

# Verify class distribution
from collections import Counter
train_labels = Counter(e['intent'] for e in train_examples)
val_labels = Counter(e['intent'] for e in val_examples)
test_labels = Counter(e['intent'] for e in test_examples)

print(f"\nTrain label distribution: {dict(sorted(train_labels.items()))}")
print(f"Val label distribution: {dict(sorted(val_labels.items()))}")
print(f"Test label distribution: {dict(sorted(test_labels.items()))}")