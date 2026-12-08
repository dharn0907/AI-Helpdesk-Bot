"""Download and normalize public support datasets for the existing BERT models.

Outputs:
- data/intent_dataset_expanded.csv: complaint/ticket subtype training data
- data/first_level_dataset_expanded.csv: broad conversation routing data

No model is replaced by this script. Review the reports before promoting datasets.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

import pandas as pd
from datasets import load_dataset

BASE = Path(__file__).resolve().parent.parent
DATA = BASE / "data"
TICKET_OUT = DATA / "intent_dataset_expanded.csv"
FIRST_OUT = DATA / "first_level_dataset_expanded.csv"

TICKET_LABELS = {
    "login_issue", "account_issue", "cancellation_request", "delivery_issue",
    "exchange_request", "general_enquiry", "order_status_enquiry",
    "payment_issue", "product_issue", "refund_request", "return_request",
    "warranty_request",
}

def norm(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").casefold()).strip()

def first_level(text: str, intent: str) -> str:
    value = intent.casefold()
    if value in {"general_enquiry", "out_of_scope", "oos", "greeting", "general_query"}:
        return "GENERAL_QUERY"
    if value in {"product_information", "availability", "availability_in_store",
                 "availability_online", "sales_period", "store_location",
                 "store_opening_hours", "shipping_costs"}:
        return "BUSINESS_ENQUIRY"
    if value in {"add_product", "remove_product", "pay", "payment_issue",
                 "damaged_delivery", "delivery_issue", "delivery_time",
                 "missing_item", "track_delivery", "wrong_item", "cancel_order",
                 "change_order", "track_order", "request_invoice", "recover_password",
                 "change_account", "close_account", "open_account", "order_history",
                 "technical_issue", "use_app", "exchange_product",
                 "exchange_product_in_store", "product_issue", "refund_policy",
                 "refund_status", "request_refund", "return_policy", "return_product",
                 "return_product_in_store", "return_product_online", "human_agent",
                 "customer_service"}:
        return "CUSTOMER_SUPPORT"
    return "CUSTOMER_SUPPORT"

def ticket_label(source_intent: str, category: str = "", text: str = "") -> str | None:
    label = norm(source_intent).replace(" ", "_").replace("-", "_")
    category = norm(category).upper()
    direct = {
        "login_issue": "login_issue", "recover_password": "login_issue", "login": "login_issue",
        "change_account": "account_issue", "close_account": "account_issue",
        "open_account": "account_issue", "order_history": "order_status_enquiry",
        "track_order": "order_status_enquiry", "request_invoice": "order_status_enquiry",
        "track_delivery": "delivery_issue", "delivery_issue": "delivery_issue",
        "delivery_time": "delivery_issue", "shipping_costs": "delivery_issue",
        "missing_item": "delivery_issue", "damaged_delivery": "product_issue",
        "wrong_item": "product_issue", "technical_issue": "product_issue",
        "use_app": "product_issue", "product_issue": "product_issue",
        "payment_issue": "payment_issue", "pay": "payment_issue",
        "request_refund": "refund_request", "refund_status": "refund_request",
        "refund_policy": "refund_request", "return_policy": "return_request",
        "return_product": "return_request", "return_product_in_store": "return_request",
        "return_product_online": "return_request", "exchange_product": "exchange_request",
        "exchange_product_in_store": "exchange_request", "cancel_order": "cancellation_request",
        "change_order": "cancellation_request", "cancellation": "cancellation_request",
        "billing": "payment_issue", "billing_inquiry": "payment_issue", "check_payment_methods": "payment_issue", "payment_inquiry": "payment_issue", "api": "product_issue", "technical": "product_issue", "technical_issue": "product_issue", "product_inquiry": "product_issue", "account": "account_issue", "account_access": "account_issue", "create_account": "account_issue", "delete_account": "account_issue", "edit_account": "account_issue", "switch_account": "account_issue", "newsletter_subscription": "account_issue", "delivery": "delivery_issue", "delivery_options": "delivery_issue", "change_shipping_address": "delivery_issue", "set_up_shipping_address": "delivery_issue", "order_status": "order_status_enquiry", "place_order": "order_status_enquiry", "check_invoice": "order_status_enquiry", "get_invoice": "order_status_enquiry", "refund": "refund_request", "check_refund_policy": "refund_request", "track_refund": "refund_request", "get_refund": "refund_request", "refund_inquiry": "refund_request", "return": "return_request",
        "upgrade": "general_enquiry", "complaint": "general_enquiry", "review": "general_enquiry", "submit_feedback": "general_enquiry", "submit_product_feedback": "general_enquiry", "submit_product_idea": "general_enquiry", "contact_human_agent": "general_enquiry", "contact_customer_service": "general_enquiry",
        "out_of_scope": "general_enquiry", "oos": "general_enquiry",
    }
    if label in direct:
        return direct[label]
    if label in TICKET_LABELS:
        return label
    if category in {"DELIVERY", "SHIPPING"}:
        return "delivery_issue"
    if category in {"PAYMENT", "BILLING"}:
        return "payment_issue"
    if category in {"RETURNS"}:
        return "return_request"
    if category in {"PRODUCT"}:
        return "product_issue"
    return None

def rows_from_hf(dataset_id: str, text_keys: tuple[str, ...], label_keys: tuple[str, ...]):
    ds = load_dataset(dataset_id)
    rows = []
    for split in ds.values():
        for item in split:
            text = next((item.get(k) for k in text_keys if item.get(k)), None)
            label = next((item.get(k) for k in label_keys if item.get(k) is not None), None)
            if text is None or label is None:
                continue
            if isinstance(label, dict):
                label = label.get("name", label.get("label", label))
            if isinstance(label, int):
                feature = split.features.get(next(k for k in label_keys if item.get(k) is not None))
                names = getattr(feature, "names", None)
                label = names[label] if names and label < len(names) else str(label)
            rows.append({"text": str(text), "source_intent": str(label), "source": dataset_id})
    return rows

def load_kaggle_rows() -> list[dict]:
    """Optional Kaggle source; uses local CSV or kagglehub credentials if configured."""
    csv_path = os.getenv("KAGGLE_SUPPORT_TICKETS_CSV")
    if csv_path and Path(csv_path).exists():
        frame = pd.read_csv(csv_path)
    else:
        try:
            import kagglehub
            folder = Path(kagglehub.dataset_download("suraj520/customer-support-ticket-dataset"))
            candidates = list(folder.rglob("*.csv"))
            if not candidates:
                print("Kaggle dataset downloaded but no CSV was found; skipping.")
                return []
            frame = pd.concat([pd.read_csv(p) for p in candidates], ignore_index=True)
        except Exception as exc:
            print(f"Kaggle dataset skipped (Kaggle credentials/network required): {exc}")
            return []
    text_col = next((c for c in frame.columns if c.casefold() in {
        "ticket description", "description", "ticket", "text", "customer message"
    }), None)
    label_col = next((c for c in frame.columns if c.casefold() in {
        "ticket type", "ticket_type", "category", "type", "issue type"
    }), None)
    if not text_col or not label_col:
        print("Kaggle dataset skipped: could not identify description and category columns.")
        print("Available columns:", list(frame.columns))
        return []
    return [
        {"text": str(row[text_col]), "source_intent": str(row[label_col]),
         "source": "kaggle/suraj520/customer-support-ticket-dataset"}
        for _, row in frame.dropna(subset=[text_col, label_col]).iterrows()
    ]

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--include-kaggle", action="store_true")
    args = parser.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)

    # Bitext provides 44.9k labelled customer utterances (instruction + intent + category).
    bitext = rows_from_hf(
        "bitext/Bitext-retail-ecommerce-llm-chatbot-training-dataset",
        ("instruction", "text", "input"), ("intent", "label")
    )
    # Bitext customer-service dataset linked from the supplied Bitext collection page.
    service = rows_from_hf(
        "bitext/Bitext-customer-support-llm-chatbot-training-dataset",
        ("instruction", "text", "input"), ("intent", "label")
    )
    # SaaS / IT support dataset provides text + label and has six documented classes.
    saas = rows_from_hf(
        "cngchis/Support-Ticket-Router-12K-Cleaned",
        ("text", "input", "instruction"), ("label", "intent", "output")
    )

    raw_ticket = bitext + service + saas
    if args.include_kaggle:
        raw_ticket.extend(load_kaggle_rows())

    ticket_rows = []
    first_rows = []
    for row in raw_ticket:
        text = str(row["text"]).strip()
        source_intent = str(row["source_intent"]).strip()
        if len(text) < 3 or len(text) > 1500:
            continue
        label = ticket_label(source_intent, text=text)
        if label:
            ticket_rows.append({
                "text": text, "intent": label, "source": row["source"],
                "source_intent": source_intent
            })
        broad = first_level(text, source_intent)
        first_rows.append({
            "text": text, "intent": broad, "scenario": source_intent,
            "source": row["source"]
        })

    # CLINC OOS examples are explicitly used only as broad GENERAL_QUERY /
    # non-support examples; do not mislabel them as complaint subtypes.
    # CLINC requires an explicit config; "plus" includes its full intent set and OOS examples.
    clinc = load_dataset("clinc/clinc_oos", "plus")
    for split_name, split in clinc.items():
        for item in split:
            intent = item.get("intent")
            text = item.get("text")
            if text is None or intent is None:
                continue
            feature = split.features.get("intent")
            names = getattr(feature, "names", None)
            if isinstance(intent, int) and names:
                intent = names[intent]
            if str(intent).casefold() in {"oos", "out_of_scope"}:
                first_rows.append({
                    "text": str(text), "intent": "GENERAL_QUERY",
                    "scenario": "clinc_out_of_scope", "source": "clinc/clinc_oos"
                })

    existing_ticket = pd.read_csv(DATA / "intent_dataset.csv")
    existing_ticket = existing_ticket[["text", "intent"]].copy()
    existing_ticket["source"] = "existing_project_dataset"
    existing_ticket["source_intent"] = existing_ticket["intent"]

    combined_ticket = pd.concat(
        [existing_ticket, pd.DataFrame(ticket_rows)], ignore_index=True
    )
    combined_ticket["text"] = combined_ticket["text"].astype(str).str.strip()
    combined_ticket["intent"] = combined_ticket["intent"].astype(str).str.strip().str.lower()
    combined_ticket["_norm"] = combined_ticket["text"].map(norm)
    conflicts = combined_ticket.groupby("_norm")["intent"].nunique()
    bad = set(conflicts[conflicts > 1].index)
    if bad:
        print(f"Removing {len(bad)} exact-text examples with conflicting labels.")
        combined_ticket = combined_ticket[~combined_ticket["_norm"].isin(bad)]
    combined_ticket = combined_ticket.drop_duplicates("_norm").drop(columns="_norm")
    combined_ticket = combined_ticket[combined_ticket["intent"].isin(TICKET_LABELS)]

    existing_first = pd.read_csv(DATA / "first_level_dataset.csv")
    if "scenario" not in existing_first:
        existing_first["scenario"] = "existing"
    existing_first["source"] = "existing_project_dataset"
    combined_first = pd.concat(
        [existing_first[["text", "intent", "scenario", "source"]],
         pd.DataFrame(first_rows)], ignore_index=True
    )
    combined_first["text"] = combined_first["text"].astype(str).str.strip()
    combined_first["intent"] = combined_first["intent"].astype(str).str.strip().str.upper()
    combined_first["_norm"] = combined_first["text"].map(norm)
    conflicts = combined_first.groupby("_norm")["intent"].nunique()
    bad = set(conflicts[conflicts > 1].index)
    if bad:
        print(f"Removing {len(bad)} broad-intent conflicts.")
        combined_first = combined_first[~combined_first["_norm"].isin(bad)]
    combined_first = combined_first.drop_duplicates("_norm").drop(columns="_norm")
    combined_first = combined_first[
        combined_first["intent"].isin({"BUSINESS_ENQUIRY", "CUSTOMER_SUPPORT", "GENERAL_QUERY"})
    ]

    ticket_backup = DATA / "intent_dataset_before_domain_expansion.csv"
    first_backup = DATA / "first_level_dataset_before_domain_expansion.csv"
    if not ticket_backup.exists():
        existing_ticket.to_csv(ticket_backup, index=False)
    if not first_backup.exists():
        existing_first.to_csv(first_backup, index=False)

    combined_ticket.to_csv(TICKET_OUT, index=False)
    combined_first.to_csv(FIRST_OUT, index=False)

    print("\n=== DOMAIN DATASET PREPARATION REPORT ===")
    print("Ticket examples:", len(combined_ticket))
    print(combined_ticket.groupby(["source", "intent"]).size().to_string())
    print("\nFirst-level examples:", len(combined_first))
    print(combined_first.groupby(["source", "intent"]).size().to_string())
    print("\nPrepared candidate datasets only. Original datasets and active BERT models were not overwritten.")
    print("Ticket candidate:", TICKET_OUT)
    print("First-level candidate:", FIRST_OUT)
    print("\nReview label distribution and sample rows before training/promoting.")

if __name__ == "__main__":
    main()
