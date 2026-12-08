"""
Safely fine-tune the promoted first-level BERT checkpoint for three additional
epochs (displayed as epochs 3, 4, and 5).

This is NOT an exact optimizer-state resume: the original run did not save
optimizer/scheduler state. It starts from the saved best model weights with a
fresh AdamW optimizer. It never changes the active model or its backup.
"""

import json
import random
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from tqdm.auto import tqdm
from torch.utils.data import DataLoader, TensorDataset
from transformers import AutoTokenizer, AutoModelForSequenceClassification
from sklearn.model_selection import train_test_split
from sklearn.metrics import accuracy_score, classification_report, f1_score


BASE_DIR = Path(__file__).resolve().parent.parent
DATASET_PATH = BASE_DIR / "data" / "first_level_dataset_expanded.csv"
ACTIVE_MODEL_PATH = Path(__file__).resolve().parent / "first_level_bert_model"
CANDIDATE_PATH = (
    Path(__file__).resolve().parent
    / "first_level_bert_model_epochs3_5_candidate"
)

MAX_LENGTH = 128
BATCH_SIZE = 8
ADDITIONAL_EPOCHS = (3, 4, 5)
LEARNING_RATE = 2e-5
SEED = 42

random.seed(SEED)
np.random.seed(SEED)
torch.manual_seed(SEED)
if torch.cuda.is_available():
    torch.cuda.manual_seed_all(SEED)

device = torch.device("cuda" if torch.cuda.is_available() else "cpu")


def main():
    print("Device:", device)
    print("Starting from the currently promoted Epoch 1 model:")
    print(ACTIVE_MODEL_PATH)

    if not DATASET_PATH.exists():
        raise FileNotFoundError(f"Expanded dataset not found: {DATASET_PATH}")
    if not (ACTIVE_MODEL_PATH / "model.safetensors").exists():
        raise FileNotFoundError(f"Active model checkpoint not found: {ACTIVE_MODEL_PATH}")
    if CANDIDATE_PATH.exists():
        raise FileExistsError(
            f"Candidate folder already exists: {CANDIDATE_PATH}\n"
            "It has been left untouched. Rename or move it before another run."
        )

    print("\nLoading and validating the same expanded dataset...")
    df = pd.read_csv(DATASET_PATH)
    df = df.dropna(subset=["text", "intent"]).copy()
    df["text"] = df["text"].astype(str).str.strip()
    df["intent"] = df["intent"].astype(str).str.strip().str.upper()
    df = df[df["text"] != ""]

    df["_normalized_text"] = (
        df["text"].str.casefold().str.replace(r"\s+", " ", regex=True)
    )
    conflicts = df.groupby("_normalized_text")["intent"].nunique()
    if (conflicts > 1).any():
        raise ValueError("Conflicting labels found in the expanded dataset.")

    df = (
        df.drop_duplicates(subset=["_normalized_text"])
        .drop(columns=["_normalized_text"])
        .reset_index(drop=True)
    )

    labels = sorted(df["intent"].unique())
    expected_labels = {
        "BUSINESS_ENQUIRY",
        "CUSTOMER_SUPPORT",
        "GENERAL_QUERY",
    }
    if set(labels) != expected_labels:
        raise ValueError(f"Expected {expected_labels}, found {set(labels)}")

    label_to_id = {label: i for i, label in enumerate(labels)}
    df["label"] = df["intent"].map(label_to_id)

    with open(ACTIVE_MODEL_PATH / "labels.json", encoding="utf-8") as f:
        active_label_map = json.load(f)
    if active_label_map != label_to_id:
        raise ValueError(
            "Active model label mapping does not match dataset mapping. "
            f"Model={active_label_map}; dataset={label_to_id}"
        )

    # Reproduce the exact original stratified 70/15/15 split.
    train_texts, remaining_texts, train_labels, remaining_labels = (
        train_test_split(
            df["text"].tolist(),
            df["label"].tolist(),
            test_size=0.30,
            random_state=SEED,
            stratify=df["label"],
        )
    )
    val_texts, test_texts, val_labels, test_labels = train_test_split(
        remaining_texts,
        remaining_labels,
        test_size=0.50,
        random_state=SEED,
        stratify=remaining_labels,
    )

    print(
        f"Train: {len(train_texts):,} | "
        f"Validation: {len(val_texts):,} | "
        f"Test: {len(test_texts):,}"
    )

    print("\nLoading tokenizer and model from active checkpoint...")
    tokenizer = AutoTokenizer.from_pretrained(str(ACTIVE_MODEL_PATH))
    model = AutoModelForSequenceClassification.from_pretrained(
        str(ACTIVE_MODEL_PATH)
    )
    model.to(device)

    def encode(texts, targets):
        encoded = tokenizer(
            texts,
            padding="max_length",
            truncation=True,
            max_length=MAX_LENGTH,
            return_tensors="pt",
        )
        return TensorDataset(
            encoded["input_ids"],
            encoded["attention_mask"],
            torch.tensor(targets, dtype=torch.long),
        )

    train_loader = DataLoader(
        encode(train_texts, train_labels),
        batch_size=BATCH_SIZE,
        shuffle=True,
    )
    val_loader = DataLoader(
        encode(val_texts, val_labels),
        batch_size=BATCH_SIZE,
        shuffle=False,
    )
    test_loader = DataLoader(
        encode(test_texts, test_labels),
        batch_size=BATCH_SIZE,
        shuffle=False,
    )

    # Fresh optimizer: the interrupted run did not save optimizer state.
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=LEARNING_RATE,
        weight_decay=0.01,
    )

    best_val_f1 = -1.0
    CANDIDATE_PATH.mkdir(parents=True, exist_ok=False)

    for epoch_number in ADDITIONAL_EPOCHS:
        model.train()
        total_loss = 0.0

        progress = tqdm(
            train_loader,
            desc=f"Additional fine-tuning epoch {epoch_number}/5",
            unit="batch",
            dynamic_ncols=True,
            smoothing=0.1,
        )

        for batch in progress:
            input_ids = batch[0].to(device)
            attention_mask = batch[1].to(device)
            labels_batch = batch[2].to(device)

            optimizer.zero_grad()
            outputs = model(
                input_ids=input_ids,
                attention_mask=attention_mask,
                labels=labels_batch,
            )
            loss = outputs.loss
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            optimizer.step()

            total_loss += loss.item()
            progress.set_postfix(loss=f"{loss.item():.4f}")

        average_loss = total_loss / max(1, len(train_loader))

        model.eval()
        val_predictions = []
        val_actual = []

        with torch.no_grad():
            for batch in tqdm(
                val_loader,
                desc=f"Epoch {epoch_number}/5 - validation",
                unit="batch",
                dynamic_ncols=True,
                smoothing=0.1,
                leave=False,
            ):
                input_ids = batch[0].to(device)
                attention_mask = batch[1].to(device)
                labels_batch = batch[2].to(device)
                outputs = model(
                    input_ids=input_ids,
                    attention_mask=attention_mask,
                )
                val_predictions.extend(
                    torch.argmax(outputs.logits, dim=1).cpu().tolist()
                )
                val_actual.extend(labels_batch.cpu().tolist())

        val_accuracy = accuracy_score(val_actual, val_predictions)
        val_f1 = f1_score(
            val_actual,
            val_predictions,
            average="macro",
            zero_division=0,
        )

        print(
            f"\nEpoch {epoch_number}/5 | "
            f"Loss: {average_loss:.4f} | "
            f"Validation Accuracy: {val_accuracy * 100:.2f}% | "
            f"Validation Macro F1: {val_f1:.4f}"
        )

        if val_f1 > best_val_f1:
            best_val_f1 = val_f1
            model.save_pretrained(str(CANDIDATE_PATH))
            tokenizer.save_pretrained(str(CANDIDATE_PATH))
            with open(CANDIDATE_PATH / "labels.json", "w", encoding="utf-8") as f:
                json.dump(label_to_id, f, indent=4)
            print("Best additional-training checkpoint saved.")
        else:
            print("No validation macro-F1 improvement; keeping previous best.")

    print("\nLoading best additional-training checkpoint for held-out testing...")
    best_model = AutoModelForSequenceClassification.from_pretrained(
        str(CANDIDATE_PATH)
    )
    best_model.to(device)
    best_model.eval()

    predictions = []
    actual = []
    with torch.no_grad():
        for batch in tqdm(
            test_loader,
            desc="Held-out test evaluation",
            unit="batch",
            dynamic_ncols=True,
        ):
            input_ids = batch[0].to(device)
            attention_mask = batch[1].to(device)
            outputs = best_model(
                input_ids=input_ids,
                attention_mask=attention_mask,
            )
            predictions.extend(
                torch.argmax(outputs.logits, dim=1).cpu().tolist()
            )
            actual.extend(batch[2].tolist())

    test_accuracy = accuracy_score(actual, predictions)
    test_macro_f1 = f1_score(
        actual,
        predictions,
        average="macro",
        zero_division=0,
    )

    print("\n========== EPOCHS 3-5 CANDIDATE TEST RESULTS ==========")
    print(f"Test Accuracy: {test_accuracy * 100:.2f}%")
    print(f"Test Macro F1: {test_macro_f1:.4f}")
    print("\nPer-class report:")
    print(
        classification_report(
            actual,
            predictions,
            labels=list(range(len(labels))),
            target_names=labels,
            zero_division=0,
        )
    )

    print("\nFine-tuning and evaluation completed.")
    print("New candidate saved at:", CANDIDATE_PATH)
    print("Active production model was NOT changed:", ACTIVE_MODEL_PATH)
    print("Previous model backup was NOT changed.")
    print("Compare this result with the current baseline: 99.76% accuracy, 0.9834 macro F1.")
    print("Do not promote automatically; compare results before deciding.")


if __name__ == "__main__":
    main()
