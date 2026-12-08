"""Evaluate the complaint-intent model on held-out cross-category cases.

Run after train_intent_classifier.py. These cases are deliberately kept out of
intent_dataset.csv so they measure generalization rather than memorization.
"""
from pathlib import Path

import pandas as pd
import torch
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix
from transformers import AutoModelForSequenceClassification, AutoTokenizer

BASE_DIR = Path(__file__).resolve().parent.parent
MODEL_DIR = BASE_DIR / "ai_models" / "bert_intent_model"
CASES_PATH = BASE_DIR / "data" / "intent_classifier_regression_cases.csv"
MAX_LENGTH = 128
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")


def main():
    if not (MODEL_DIR / "config.json").exists():
        raise FileNotFoundError(
            f"Trained complaint model not found at {MODEL_DIR}. "
            "Run train_intent_classifier.py first."
        )

    cases = pd.read_csv(CASES_PATH).dropna(subset=["text", "intent"])
    tokenizer = AutoTokenizer.from_pretrained(MODEL_DIR)
    model = AutoModelForSequenceClassification.from_pretrained(MODEL_DIR)
    model.to(DEVICE)
    model.eval()

    encoded = tokenizer(
        cases["text"].astype(str).tolist(),
        return_tensors="pt",
        padding=True,
        truncation=True,
        max_length=MAX_LENGTH,
    )
    encoded = {key: value.to(DEVICE) for key, value in encoded.items()}

    with torch.inference_mode():
        logits = model(**encoded).logits
        probabilities = torch.softmax(logits, dim=-1)
        predicted_ids = torch.argmax(probabilities, dim=-1).cpu().tolist()

    id_to_label = {int(key): value for key, value in model.config.id2label.items()}
    predictions = [id_to_label[index] for index in predicted_ids]
    actual = cases["intent"].astype(str).tolist()

    print("\nHELD-OUT COMPLAINT INTENT REGRESSION")
    print("=" * 64)
    print(f"Device: {DEVICE}")
    print(f"Cases: {len(cases)}")
    print(f"Accuracy: {accuracy_score(actual, predictions):.2%}")
    print("\nClassification report:")
    print(classification_report(actual, predictions, zero_division=0))
    labels = sorted(set(actual) | set(predictions))
    print("Confusion matrix labels:", labels)
    print(confusion_matrix(actual, predictions, labels=labels))

    print("\nIndividual results:")
    for text, expected, predicted, confidence in zip(
        cases["text"].tolist(),
        actual,
        predictions,
        probabilities.max(dim=-1).values.cpu().tolist(),
    ):
        status = "PASS" if expected == predicted else "FAIL"
        print(
            f"[{status}] expected={expected} predicted={predicted} "
            f"confidence={confidence:.3f}\n  {text}"
        )


if __name__ == "__main__":
    main()
