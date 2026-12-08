
import json
import re
from pathlib import Path

import torch
from transformers import AutoTokenizer, AutoModelForSequenceClassification


BASE_DIR = Path(__file__).resolve().parent.parent
MODEL_PATH = BASE_DIR / "ai_models" / "bert_intent_model"

device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

# Load the trained model
tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH)

model = AutoModelForSequenceClassification.from_pretrained(MODEL_PATH)
model.to(device)
model.eval()

# Load intent labels
with open(MODEL_PATH / "labels.json", "r") as file:
    label_to_id = json.load(file)

id_to_label = {
    int(index): label
    for label, index in label_to_id.items()
}


def _disambiguate_missing_components(message: str, predicted_intent: str) -> str:
    """Separate missing components of a received product from a missing parcel item."""
    normalized = re.sub(r"\s+", " ", message.casefold()).strip()
    component_missing = bool(
        re.search(
            r"\b(?:missing\s+(?:keys?|keycaps?|buttons?|parts?|components?|pieces?)|"
            r"(?:keys?|keycaps?|buttons?|parts?|components?|pieces?)\s+(?:are\s+)?missing)\b",
            normalized,
        )
    )
    whole_item_missing = bool(
        re.search(
            r"\b(?:missing\s+(?:item|product|package|parcel)|"
            r"(?:item|product|package|parcel)\s+(?:is\s+)?missing)\b",
            normalized,
        )
    )
    if predicted_intent == "delivery_issue" and component_missing and not whole_item_missing:
        return "product_issue"
    return predicted_intent


def classify_complaint(message: str):

    if not message or not message.strip():
        raise ValueError("Complaint message cannot be empty.")

    # Convert customer message into BERT tokens
    inputs = tokenizer(
        message,
        return_tensors="pt",
        truncation=True,
        padding=True,
        max_length=128
    )

    inputs = {
        key: value.to(device)
        for key, value in inputs.items()
    }

    # Predict complaint category
    with torch.no_grad():
        outputs = model(**inputs)

        probabilities = torch.softmax(outputs.logits, dim=1)

        confidence, predicted_id = torch.max(
            probabilities, dim=1
        )

    predicted_intent = id_to_label[predicted_id.item()]
    intent_confidence = round(confidence.item(), 4)

    # Keep the original BERT output for diagnostics. Correct only the
    # narrow ambiguity between a missing product component and a missing parcel item.
    model_intent = predicted_intent
    predicted_intent = _disambiguate_missing_components(message, predicted_intent)
    if predicted_intent != model_intent:
        print(
            "INTENT DISAMBIGUATION: BERT delivery_issue -> product_issue "
            "(missing physical product component)"
        )

    return {
        "message": message,
        "intent": predicted_intent,
        "model_intent": model_intent,
        "confidence": intent_confidence
    }
