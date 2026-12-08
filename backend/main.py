"""Application entry point for the AI Helpdesk backend."""

import re
import time
import json

from urllib import response
import uuid
import asyncio
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from services.zep_memory_service import save_assistant_turn, start_user_turn
from services.first_level_intent_service import classify_first_level_intent
from fastapi.middleware.cors import CORSMiddleware
from routes.knowledge_base_routes import router as knowledge_base_router
from routes.image import router as image_router
from routes.ticket_routes import router as ticket_router
from services.conversation_logging_service import (
    save_conversation_exchange,
    save_chat_session_exchange,
    get_chat_session_history,
)
from routes.company_routes import router as company_router
from services.ticket_retrieval_service import (
    retrieve_solution,
    retrieve_approved_solution,
)
from services.complaint_service import classify_complaint
from services.duplicate_ticket_service import detect_duplicate_ticket
from services.human_intervention_service import classify_human_intervention
from services.response_service import generate_support_response
from database.database import Base, engine
from database.models import KnowledgeBaseFile, KnowledgeBaseRecord
from services.llm_service import (
    classify_conversation_turn,
    generate_llm_response as _generate_llm_response,
    plan_knowledge_retrieval,
    validate_company_domain,
    conversation_llm,
    extract_response_text,
)
from services.ticket_conversation_service import (
    interpret_ticket_message,
)
from routes.conversation_routes import router as conversation_router
from routes.historical_solution_routes import router as historical_solution_router
from routes.historical_attempt_routes import router as historical_attempt_router
from routes.internal_admin_routes import router as internal_admin_router
from database.database import SessionLocal
from database.models import (
    Ticket,
    Company,
    BotConfiguration,
    Conversation,
    ConversationMessage,
    HistoricalSolutionFeedback,
    HistoricalSolutionAttempt,
    PendingTicketConversation,
    TicketConversationSettings,
    TicketIntakeConfiguration,
)

def _get_active_company_config(company_id=None):
    """Load the correct active company's saved bot instructions."""
    db = SessionLocal()
    try:
        q = db.query(Company).filter(Company.is_active.is_(True))
        if company_id is not None:
            q = q.filter(Company.id == company_id)
        company = q.first()
        if not company:
            return None

        configuration = (
            db.query(BotConfiguration)
            .filter(BotConfiguration.company_id == company.id)
            .first()
        )
        if not configuration:
            return None

        return {
            "company_name": company.name,
            "bot_name": configuration.bot_name or "",
            "what_this_bot_helps_with": configuration.what_this_bot_helps_with or "",
            "about_business": configuration.about_business or "",
            "how_to_respond": configuration.how_to_respond or "",
            "when_to_handoff": configuration.when_to_handoff or "",
            "dos": configuration.dos or "",
            "donts": configuration.donts or "",
            "advanced_instructions": configuration.advanced_instructions or "",
        }
    finally:
        db.close()


def _check_company_domain(issue_text, conversation_history=None, company_id=None):
    config = _get_active_company_config(company_id)
    if not config:
        return {"decision": "UNCERTAIN", "reason": "Company configuration unavailable"}

    return validate_company_domain(
        customer_message=issue_text,
        company_config=config,
        conversation_history=conversation_history,
    )


def _domain_rejection_message(company_id=None):
    """Explain the configured tenant scope without exposing another tenant's settings."""
    config = _get_active_company_config(company_id)
    company_name = (config or {}).get("company_name") or "This company"
    scope = (config or {}).get("what_this_bot_helps_with") or ""
    if scope:
        return (
            f"I'm sorry, but this request is outside {company_name}'s support scope. "
            f"This chatbot is configured to help with: {scope}. "
            "I can't create a support ticket for this request. "
            "Please contact the relevant service provider for assistance."
        )
    return (
        "I'm sorry, but this issue appears to be outside the services "
        "this company's chatbot is configured to support. I can't create "
        "a support ticket for it. Please contact the relevant service "
        "provider for assistance."
    )






def generate_llm_response(
    customer_message: str,
    intent: str = "general_enquiry",
    context: str = "",
    conversation_history: list = None,
    company_id=None,
    knowledge_type: str = None,
) -> str:
    """
    Generate a response using company configuration and relevant
    company Knowledge Base information.
    """
    start_time = time.perf_counter()
    
    
    import json
    import re
    from collections import defaultdict

    db = SessionLocal()
    company_config = None
    knowledge_context = ""

    try:
        q = db.query(Company).filter(Company.is_active.is_(True))
        if company_id is not None:
            q = q.filter(Company.id == company_id)
        company = q.first()

        if company:
            configuration = (
                db.query(BotConfiguration)
                .filter(BotConfiguration.company_id == company.id)
                .first()
            )

            if configuration:
                company_config = {
                    "company_name": company.name,
                    "bot_name": configuration.bot_name,
                    "what_this_bot_helps_with": configuration.what_this_bot_helps_with or "",
                    "about_business": configuration.about_business or "",
                    "how_to_respond": configuration.how_to_respond or "",
                    "when_to_handoff": configuration.when_to_handoff or "",
                    "dos": configuration.dos or "",
                    "donts": configuration.donts or "",
                    "advanced_instructions": configuration.advanced_instructions or "",
                }

            # Retrieval is deliberately isolated by knowledge type.
            # Only active complaint-investigation responses receive ticket KB
            # context; greetings, FAQs, business questions and side questions
            # use general KB context. Legacy files default to general.
            selected_knowledge_type = (
                "ticket" if knowledge_type == "ticket" or intent == "customer_issue"
                else "general"
            )
            records = (
                db.query(KnowledgeBaseRecord)
                .join(
                    KnowledgeBaseFile,
                    KnowledgeBaseFile.id == KnowledgeBaseRecord.file_id,
                )
                .filter(
                    KnowledgeBaseRecord.company_id == company.id,
                    KnowledgeBaseFile.knowledge_type == selected_knowledge_type,
                )
                .all()
            )
            print(
                "KNOWLEDGE BASE ROUTING:",
                selected_knowledge_type,
                "records:", len(records),
                "company:", company.id,
            )

            
            message = customer_message.lower()

            # Identify catalogue records without hardcoding product categories.
            product_catalogue_records = [
                record
                for record in records
                if (
                    (record.record_data or {}).get("Section_Title")
                    == "PRODUCT CATALOGUE AND SUGGESTED PRICE LIST"
                    and (record.record_data or {}).get("Row_Type") == "Field"
                    and (record.record_data or {}).get("Record")
                )
            ]
            if product_catalogue_records and intent == "business_enquiry":
                available_product_groups = sorted({
                    str(record.record_data.get("Group", "")).upper()
                    for record in product_catalogue_records
                    if record.record_data.get("Group")
                })

                # Let Gemini understand the request and plan retrieval.
                try:
                    planner_start = time.perf_counter()

                    retrieval_plan = plan_knowledge_retrieval(
                        customer_message=customer_message,
                        available_product_groups=available_product_groups,
                        conversation_history=conversation_history
                    )
                    print(
                         f"GEMINI PRODUCT PLANNER TIME: "
                         f"{time.perf_counter() - planner_start:.2f}s"
                    )

                except Exception as error:
                    print("PRODUCT RETRIEVAL PLANNER ERROR:", error)
                    retrieval_plan = {
                        "needs_product_catalogue": False,
                        "retrieval_scope": "none",
                        "product_groups": [],
                        "search_query": ""
                    }

                selected_catalogue_records = []
                retrieval_scope = retrieval_plan["retrieval_scope"]

                if retrieval_plan["needs_product_catalogue"]:

                    if retrieval_scope == "all_products":
                        selected_catalogue_records = product_catalogue_records

                    elif retrieval_scope == "groups":
                        requested_groups = set(
                            retrieval_plan["product_groups"]
                        )

                        selected_catalogue_records = [
                            record
                            for record in product_catalogue_records
                            if str(
                                record.record_data.get("Group", "")
                            ).upper() in requested_groups
                        ]

                    elif retrieval_scope == "search":
                        search_words = set(
                            re.findall(
                                r"[a-zA-Z0-9]+",
                                retrieval_plan["search_query"].lower()
                            )
                        )

                        product_scores = defaultdict(int)

                        for record in product_catalogue_records:
                            searchable_text = str(
                                record.search_text or ""
                            ).lower()

                            score = sum(
                                1 for word in search_words
                                if word in searchable_text
                            )

                            if score > 0:
                                data = record.record_data
                                product_key = (
                                    str(data.get("Group", "")).upper(),
                                    str(data.get("Record", ""))
                                )
                                product_scores[product_key] += score

                        top_product_keys = {
                            key
                            for key, score in sorted(
                                product_scores.items(),
                                key=lambda item: item[1],
                                reverse=True
                            )[:10]
                        }

                        selected_catalogue_records = [
                            record
                            for record in product_catalogue_records
                            if (
                                str(
                                    record.record_data.get("Group", "")
                                ).upper(),
                                str(record.record_data.get("Record", ""))
                            ) in top_product_keys
                        ]

                    # Reconstruct complete products from their SKU records.
                    grouped_products = defaultdict(dict)

                    for record in selected_catalogue_records:
                        data = record.record_data or {}

                        sku = str(data.get("Record", ""))
                        group = str(data.get("Group", "")).upper()
                        key = data.get("Key", "")
                        value = data.get("Value", "")

                        if key and value:
                            grouped_products[(group, sku)][key] = value

                    product_entries = []

                    for (group, sku), details in grouped_products.items():
                        details["SKU"] = sku
                        details["Product group"] = group
                        product_entries.append(details)

                    knowledge_context = (
                        "COMPANY PRODUCT CATALOGUE:\n"
                        "The following are complete product records "
                        "retrieved from the active company's catalogue.\n"
                        "Use the actual catalogue data to answer the "
                        "customer's question.\n"
                        "Compare numeric prices yourself when asked "
                        "for the cheapest or most expensive product.\n"
                        "Do not confuse Catalogue price with Starting price.\n"
                        "Do not invent products, prices, stock availability, "
                        "or live checkout prices.\n\n"
                        + (
                            json.dumps(
                                product_entries,
                                ensure_ascii=False,
                                indent=2
                            )
                            if product_entries
                            else "No matching products were found in the catalogue."
                        )
                    )

                    print(
                        "LLM-PLANNED PRODUCT RETRIEVAL:",
                        len(product_entries),
                        "products;",
                        "scope:",
                        retrieval_scope,
                        "groups:",
                        retrieval_plan["product_groups"],
                        "company:",
                        company.id
                    )

            # General knowledge fallback for questions outside the bat catalogue.
            if not knowledge_context and records:
                query_words = set(
                    re.findall(r"[a-zA-Z0-9]+", message)
                )

                stop_words = {
                    "the", "a", "an", "is", "are", "am", "do", "does",
                    "what", "which", "who", "where", "when", "how",
                    "you", "your", "i", "we", "have", "has", "can",
                    "could", "would", "please", "tell", "me", "show",
                    "give", "there", "this", "that", "of", "for",
                    "in", "on", "to", "with", "and", "or", "my"
                }

                query_words -= stop_words
                ranked_records = []

                for record in records:
                    searchable_text = str(record.search_text or "").lower()
                    score = sum(
                        1 for word in query_words
                        if word in searchable_text
                    )

                    if score > 0:
                        ranked_records.append((score, record))

                ranked_records.sort(
                    key=lambda item: item[0],
                    reverse=True
                )

                selected_records = [
                    record for score, record in ranked_records[:25]
                ]

                if selected_records:
                    knowledge_context = (
                        "UPLOADED COMPANY KNOWLEDGE BASE RECORDS:\n"
                        "Use these retrieved records as factual reference. "
                        "Do not invent missing information.\n\n"
                        + "\n".join(
                            json.dumps(
                                record.record_data,
                                ensure_ascii=False,
                                default=str
                            )
                            for record in selected_records
                        )
                    )

                    knowledge_context = knowledge_context[:24000]

                    print(
                        "KNOWLEDGE BASE RETRIEVAL:",
                        len(selected_records),
                        "records for company",
                        company.id
                    )

    finally:
        db.close()


    combined_context = context or ""

    if knowledge_context:
        combined_context += (
            "\n\n" + knowledge_context
            if combined_context else knowledge_context
        )

    generation_start = time.perf_counter()

    response = _generate_llm_response(
        customer_message=customer_message,
        intent=intent,
        context=combined_context,
        conversation_history=conversation_history,
        company_config=company_config,
    )

    print(
        f"GEMINI FINAL RESPONSE TIME: "
        f"{time.perf_counter() - generation_start:.2f}s"
    )

    print(
        f"TOTAL RESPONSE WRAPPER TIME: "
        f"{time.perf_counter() - start_time:.2f}s"
    )

    return response
    



app = FastAPI(title="AI Helpdesk Bot")
async def historical_solution_timeout_checker():
    print("Historical solution timeout checker started.")

    while True:
        db = SessionLocal()

        try:
            pending_attempts = (
                db.query(HistoricalSolutionAttempt, Company)
                .join(
                    Company,
                    HistoricalSolutionAttempt.company_id == Company.id,
                )
                .filter(
                    HistoricalSolutionAttempt.attempt_status == "pending",
                    Company.historical_solution_timeout_enabled.is_(True),
                )
                .all()
            )

            now = datetime.now(timezone.utc)

            for attempt, company in pending_attempts:
                created_at = attempt.created_at

                if created_at is None:
                    continue

                if created_at.tzinfo is None:
                    created_at = created_at.replace(
                        tzinfo=timezone.utc
                    )

                elapsed_hours = (
                    now - created_at
                ).total_seconds() / 3600

                timeout_hours = (
                    company.historical_solution_timeout_hours
                )

                if elapsed_hours >= timeout_hours:
                    attempt.attempt_status = "abandoned"

                    print(
                        f"Attempt {attempt.id} marked abandoned "
                        f"after {elapsed_hours:.2f} hours."
                    )

            db.commit()

        except Exception as e:
            db.rollback()
            print(
                f"Historical timeout checker error: {e}"
            )

        finally:
            db.close()

        await asyncio.sleep(60)


async def ticket_conversation_timeout_checker():
    """Submit incomplete ticket workflows after company-configured inactivity."""
    print("Ticket conversation inactivity checker started.")
    while True:
        db = SessionLocal()
        try:
            active_rows = db.query(PendingTicketConversation).filter(
                PendingTicketConversation.status == "active"
            ).all()
            now = datetime.now(timezone.utc)
            for row in active_rows:
                settings = db.query(TicketConversationSettings).filter(
                    TicketConversationSettings.company_id == row.company_id
                ).first()
                enabled = settings.enabled if settings else True
                timeout_minutes = settings.timeout_minutes if settings else 2
                if not enabled:
                    continue
                last_activity = row.last_activity
                if last_activity is None:
                    continue
                if last_activity.tzinfo is None:
                    last_activity = last_activity.replace(tzinfo=timezone.utc)
                if (now - last_activity).total_seconds() < timeout_minutes * 60:
                    continue

                state = row.state_data if isinstance(row.state_data, dict) else {}
                pending = state.get("pending_ticket") or {}
                email = pending.get("customer_email") or state.get("customer_email")
                if not pending:
                    db.delete(row)
                    db.commit()
                    continue
                if email and valid_email(email):
                    pending["customer_email"] = email
                # An abandoned conversation is only eligible for automatic
                # submission after the customer has confirmed the issue summary.
                # A vague or unconfirmed message must never become a ticket.
                issue_summary = (
                    pending.get("issue_summary")
                    or pending.get("original_complaint")
                    or ""
                ).strip()
                if not pending.get("summary_confirmed") or len(issue_summary) < 12:
                    row.status = "awaiting_confirmation"
                    row.last_activity = now
                    db.commit()
                    continue

                # The customer may have left while contact fields were being
                # collected. Preserve what is available and record what is
                # missing so the support team can follow up.
                missing_fields = []
                global_missing = _next_missing_global_ticket_field(
                    pending, row.company_id
                )
                intake_missing = _next_missing_ticket_field(
                    pending, row.company_id
                )
                for field in (global_missing, intake_missing):
                    if field:
                        label = field.get("label") or field.get("key") or "customer information"
                        if label not in missing_fields:
                            missing_fields.append(label)
                pending["timeout_missing_fields"] = missing_fields

                # Recover safely if a process stopped after creating this
                # exact ticket but before removing its pending conversation.
                existing_ticket = db.query(Ticket).filter(
                    Ticket.session_id == row.session_id,
                    Ticket.company_id == row.company_id,
                    Ticket.chatbot_id == row.chatbot_id,
                    Ticket.customer_email == email,
                    Ticket.customer_message == (pending.get("original_complaint") or ""),
                ).first()
                if existing_ticket:
                    db.delete(row)
                    db.commit()
                    continue

                state["session_id"] = row.session_id
                state["company_id"] = row.company_id
                state["chatbot_id"] = row.chatbot_id
                state["_timeout_submission"] = True
                history = state.setdefault("history", [])
                try:
                    result = _finish_ticket_creation(
                        state,
                        history,
                        "The customer did not respond before the ticket conversation timed out.",
                        row.session_id,
                        pending,
                    )
                    state_key = (
                        f"{state.get('bot_public_id')}:{row.session_id}"
                        if state.get("bot_public_id")
                        else row.session_id
                    )
                    conversation_states[state_key] = state
                    print(
                        "TICKET CONVERSATION TIMEOUT:",
                        row.session_id,
                        result.get("ticket_id"),
                        result.get("conversation_status"),
                    )
                except Exception as exc:
                    print(f"TICKET CONVERSATION TIMEOUT SUBMISSION ERROR: {exc}")
                    row.status = "active"
                    row.last_activity = now
                    db.commit()
        except Exception as exc:
            db.rollback()
            print(f"Ticket conversation timeout checker error: {exc}")
        finally:
            db.close()
        await asyncio.sleep(10)


@app.on_event("startup")
async def initialize_knowledge_base_tables():
    Base.metadata.create_all(bind=engine)
    # create_all does not add columns to existing Supabase tables.
    with engine.begin() as connection:
        connection.execute(text(
            "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS "
            "custom_fields JSONB NOT NULL DEFAULT '{}'::jsonb"
        ))
        # Safe in-place migration: pre-existing uploaded files remain general KB.
        connection.execute(text(
            "ALTER TABLE knowledge_base_files ADD COLUMN IF NOT EXISTS "
            "knowledge_type VARCHAR(20) NOT NULL DEFAULT 'general'"
        ))
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_knowledge_base_files_knowledge_type "
            "ON knowledge_base_files (knowledge_type)"
        ))

    asyncio.create_task(
        historical_solution_timeout_checker()
    )
    asyncio.create_task(
        ticket_conversation_timeout_checker()
    )

# In-memory cache is only an optimization. Active ticket-raising state is
# also persisted in PostgreSQL so browser reloads and backend restarts are safe.
conversation_states = {}


def _persist_pending_ticket_state(state):
    """Persist only active ticket-raising workflows; never FAQ/general chat."""
    session_id = state.get("session_id")
    company_id = state.get("company_id")
    chatbot_id = state.get("chatbot_id")
    pending_ticket = state.get("pending_ticket")
    db = SessionLocal()
    try:
        row = db.query(PendingTicketConversation).filter(
            PendingTicketConversation.company_id == company_id,
            PendingTicketConversation.chatbot_id == chatbot_id,
            PendingTicketConversation.session_id == session_id,
        ).first()
        if not pending_ticket:
            if row:
                db.delete(row)
                db.commit()
            return
        snapshot = json.loads(json.dumps(state, ensure_ascii=False, default=str))
        status = "awaiting_confirmation" if state.get("duplicate_confirmation") else "active"
        if not row:
            row = PendingTicketConversation(
                company_id=company_id,
                chatbot_id=chatbot_id,
                session_id=session_id,
                customer_id=state.get("customer_id"),
                customer_email=pending_ticket.get("customer_email") or state.get("customer_email"),
                state_data=snapshot,
                status=status,
            )
            db.add(row)
        else:
            row.customer_id = state.get("customer_id")
            row.customer_email = pending_ticket.get("customer_email") or state.get("customer_email")
            row.state_data = snapshot
            row.status = status
            row.last_activity = datetime.now(timezone.utc)
        db.commit()
    except Exception as exc:
        db.rollback()
        print(f"PENDING TICKET STATE PERSIST ERROR: {exc}")
    finally:
        db.close()


# ------------------------------------------------
# CORS CONFIGURATION
# ------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "http://localhost:5175",
        "http://127.0.0.1:5175",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def home():
    return {"message": "AI Helpdesk Backend is running!"}


# ------------------------------------------------
# SMALL HELPERS
# ------------------------------------------------

def is_small_talk(message):
    """Identify very short greetings and acknowledgements."""
    normalized = message.lower().strip().rstrip("!.,?")

    small_talk_messages = {
        "hi",
        "hello",
        "hey",
        "hii",
        "hiii",
        "good morning",
        "good afternoon",
        "good evening",
        "how are you",
        "how are you doing",
        "thanks",
        "thank you",
        "thank you so much",
        "ok",
        "okay",
    }

    return normalized in small_talk_messages


def is_explicit_immediate_ticket_request(message):
    """Recognize a clear instruction to submit the pending support request now."""
    normalized = re.sub(r"[^a-z0-9' ]+", " ", str(message).lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    patterns = (
        r"\b(?:raise|create|submit|open|log)\s+(?:a\s+)?ticket\b",
        r"\b(ticket|support request)\s+(?:now|immediately)\b",
        r"\braise\s+(?:it|this|the request)\s+now\b",
    )
    return any(re.search(pattern, normalized) for pattern in patterns)


def is_ticket_cancellation(message):
    """Return True only when the customer explicitly withdraws the support request."""
    normalized = re.sub(r"[^a-z0-9' ]+", " ", str(message).lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    normalized = normalized.replace("don't", "do not")
    normalized = normalized.replace("doesn't", "does not")
    normalized = normalized.replace("didn't", "did not")

    # A bare "cancel" is deliberately excluded here. It is accepted only
    # in workflow states where the bot has explicitly offered CANCEL.
    explicit_patterns = (
        r"^(?:please )?(?:cancel|stop|withdraw|close) (?:the |my |this )?(?:(?:human )?support )?(?:ticket|request)$",
        r"^(?:i do not want|i do not need|i no longer want|i no longer need) (?:a |the )?(?:(?:human )?support )?(?:ticket|request)$",
        r"^(?:i do not want|i do not need|i no longer want|i no longer need) (?:a |the )?(?:human )?agent$",
        r"^(?:i do not want|i do not need|i no longer want|i no longer need) (?:human )?support$",
        r"^no (?:(?:human )?support )?(?:ticket|request) needed$",
        r"^no (?:human )?agent needed$",
        r"^(?:please )?do not (?:create|raise) (?:a |the )?(?:(?:human )?support )?(?:ticket|request)$",
        r"^(?:never mind|nevermind) (?:the )?(?:(?:human )?support )?(?:ticket|request)$",
    )
    return any(re.fullmatch(pattern, normalized) for pattern in explicit_patterns)


def is_urgent_safety_message(message):
    """Detect clear physical danger or robbery/theft situations."""
    normalized = re.sub(r"[^a-z0-9 ]+", " ", message.lower())
    normalized = " ".join(normalized.split())

    direct_danger_terms = (
        "robbed", "robbery", "mugged", "mugging",
        "snatched", "snatching", "attacked", "assaulted",
        "kidnapped", "threatened",
    )

    financial_context_terms = (
        "atm", "cash", "money", "withdrawal",
        "wallet", "purse", "bank", "rupees",
    )

    has_direct_danger = any(
        term in normalized for term in direct_danger_terms
    )
    has_financial_context = any(
        term in normalized for term in financial_context_terms
    )

    describes_cash_robbery = (
        has_financial_context
        and any(term in normalized for term in (
            "pulled the money",
            "took the money",
            "grabbed the money",
            "escaped with",
            "ran away with",
            "stole the cash",
            "stole my money",
        ))
    )

    return (
        (has_direct_danger and has_financial_context)
        or describes_cash_robbery
    )

def valid_email(email):
    """Validate email syntax and domain structure (not mailbox deliverability)."""
    if not isinstance(email, str):
        return False
    value = email.strip()
    if len(value) > 254 or not value or value.count("@") != 1:
        return False
    local, domain = value.rsplit("@", 1)
    if (
        not local or len(local) > 64 or local.startswith(".")
        or local.endswith(".") or ".." in local
        or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^`{|}~-]+", local)
    ):
        return False
    if not domain or len(domain) > 253 or "." not in domain:
        return False
    labels = domain.rstrip(".").split(".")
    if len(labels) < 2:
        return False
    if any(
        not label or len(label) > 63
        or label.startswith("-") or label.endswith("-")
        or not re.fullmatch(r"[A-Za-z0-9-]+", label)
        for label in labels
    ):
        return False
    return len(labels[-1]) >= 2 and labels[-1].isalpha()


def valid_phone(phone):
    """Validate a real phone-number pattern using Google's libphonenumber data.

    International format (+country code) is required so validation does not
    guess a country for a multi-tenant service.
    """
    if not isinstance(phone, str):
        return False
    value = phone.strip()
    if not value or not value.startswith("+"):
        return False
    try:
        import phonenumbers
        parsed = phonenumbers.parse(value, None)
        return phonenumbers.is_possible_number(parsed) and phonenumbers.is_valid_number(parsed)
    except Exception:
        return False


def save_history(history, user_message, reply):
    """Append the exchange while keeping the complete current-session transcript."""
    history = [item for item in history if not item.get("zep_memory")]
    history.append({"role": "user", "content": user_message})
    history.append({"role": "assistant", "content": reply})
    return history

def get_ticket_category(intent):
    """Map every trained complaint intent to a stable ticket category.

    The classifier labels are sourced from backend/data/intent_dataset.csv.
    Normalize punctuation/case so older labels and model output variants map
    consistently instead of silently becoming "Other".
    """
    intent_key = re.sub(
        r"[^a-z0-9]+", "_", str(intent or "").casefold()
    ).strip("_")

    category_mapping = {
        # Product condition, damage, faults and warranty
        "product_issue": "Product / Service Issues",
        "product_damage": "Product / Service Issues",
        "damaged_product": "Product / Service Issues",
        "technical_issue": "Technical Issues",
        "technical_issues": "Technical Issues",
        "bug_report": "Technical Issues",
        "warranty_request": "Warranty / Repairs",
        "repair_request": "Warranty / Repairs",
        # Orders and fulfilment
        "delivery_tracking": "Delivery / Shipping",
        "delivery_issue": "Delivery / Shipping",
        "order_status_enquiry": "Delivery / Shipping",
        "order_issue": "Delivery / Shipping",
        "cancellation_request": "Order / Cancellation",
        "exchange_request": "Refunds / Returns",
        # Billing and post-purchase
        "duplicate_payment": "Payment / Billing",
        "payment_issue": "Payment / Billing",
        "refund_request": "Refunds / Returns",
        "return_request": "Refunds / Returns",
        # Account access and profile
        "login_issue": "Login / Authentication",
        "authentication": "Login / Authentication",
        "account_issue": "Account Management",
        "account_management": "Account Management",
        # Non-complaint/legacy labels retained for compatibility
        "product_question": "Product / Service Questions",
        "feature_request": "Feature Requests",
        "general_enquiry": "General Enquiry",
    }

    return category_mapping.get(intent_key, "Other")

def create_support_ticket(
    customer_message,
    additional_details,
    customer_email,
    intent,
    session_id,
    company_id=None,
    chatbot_id=None,
    custom_fields=None,
):
    
    """Create a ticket in the configured database."""
    db = SessionLocal()
    try:
        ticket = Ticket(
            company_id=company_id,
            chatbot_id=chatbot_id,
            ticket_id=f"TKT-{uuid.uuid4().hex[:8].upper()}",
            session_id=session_id,
            customer_message=customer_message,
            additional_details=additional_details,
            customer_email=customer_email,
            custom_fields=custom_fields or {},
            intent=intent,
            category=get_ticket_category(intent),
            priority="Medium",
            status="Open",
        )
        db.add(ticket)
        db.commit()
        db.refresh(ticket)
        return ticket.ticket_id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def wants_human_support(message):
    """Detect common explicit requests for a human support representative."""
    message = message.lower().strip()
    request_phrases = [
        "create a ticket",
        "raise a ticket",
        "need to raise a ticket",
        "open a ticket",
        "support ticket",
        "human agent",
        "talk to an agent",
        "speak to an agent",
        "talk to a human",
        "speak to a human",
        "human support",
        "contact support team",
        "contact customer support",
        "contact customer support team",
        "customer support team",
        "connect me to support",
        "connect me with support",
        "need customer support",
        "want customer support",
        "want to contact support",
        "want to contact customer support",
        "need to contact support",
        "need to contact customer support",
        "talk to customer support",
        "speak to customer support",
        "connect me to a human",
        "connect me",
        "just connect me",
        "connect me to the human",
        "connect me to a human agent",
        "i need to speak to the human",
        "i need to speak to a human",
        "i need to talk to the human",
        "i need to talk to a human",
        "speak to the human",
        "talk to the human",
        "just connect me to the human",
        "just connect me to a human",
        "connect me with a human",
        "connect me with the human agent",
        "i want a human",
        "i want to speak to support",
        "i want to talk to support",
        "please connect me",
    ]
    return any(phrase in message for phrase in request_phrases)


def _save_and_return(state, history, user_message, reply, **payload):
    """Persist every current-chat exchange and retain ticket analytics logging."""

    state["history"] = save_history(history, user_message, reply)
    is_timeout_submission = bool(state.pop("_timeout_submission", False))

    # Full customer-visible transcript: one isolated record per chat session.
    try:
        save_chat_session_exchange(
            session_id=state.get("session_id"),
            company_id=state.get("company_id"),
            chatbot_id=state.get("chatbot_id"),
            customer_id=state.get("customer_id"),
            customer_email=state.get("customer_email"),
            user_message="" if is_timeout_submission else user_message,
            bot_reply=reply,
            session_factory=SessionLocal,
        )
    except Exception as exc:
        print(f"CHAT TRANSCRIPT SAVE ERROR: {exc}")

    # Preserve the existing ticket/approved-solution conversation analytics.
    ticket_buffer = state.get("ticket_conversation_buffer", [])
    if state.get("pending_ticket"):
        ticket_buffer.append({
            "user_message": "" if is_timeout_submission else user_message,
            "bot_reply": reply,
        })
        state["ticket_conversation_buffer"] = ticket_buffer

    elif payload.get("response_source") == "agent_approved_resolution":
        try:
            save_conversation_exchange(
                session_id=state.get("session_id"),
                company_id=state.get("company_id"),
                chatbot_id=state.get("chatbot_id"),
                customer_id=state.get("customer_id"),
                customer_email=state.get("customer_email"),
                user_message="" if is_timeout_submission else user_message,
                bot_reply=reply,
            )
        except Exception as exc:
            print(f"APPROVED SOLUTION CONVERSATION LOG ERROR: {exc}")

    elif payload.get("ticket_created") is True:
        ticket_buffer.append({
            "user_message": "" if is_timeout_submission else user_message,
            "bot_reply": reply,
        })
        try:
            for exchange in ticket_buffer:
                save_conversation_exchange(
                    session_id=state.get("session_id"),
                    company_id=state.get("company_id"),
                    chatbot_id=state.get("chatbot_id"),
                    customer_id=state.get("customer_id"),
                    customer_email=state.get("customer_email"),
                    user_message=exchange["user_message"],
                    bot_reply=exchange["bot_reply"],
                )
        except Exception as exc:
            print(f"CONVERSATION LOG ERROR: {exc}")
        finally:
            state.pop("ticket_conversation_buffer", None)
    else:
        state.pop("ticket_conversation_buffer", None)

    _persist_pending_ticket_state(state)

    thread_uuid = state.get("zep_thread_uuid")
    if thread_uuid:
        try:
            save_assistant_turn(thread_uuid, reply)
        except Exception as exc:
            print(f"ZEP: Assistant message save failed: {exc}")

    return {"reply": reply, **payload}

def _save_historical_solution_feedback(
    state,
    resolution_feedback,
    feedback,
):
    """Store customer feedback about a reused historical solution."""

    matched_ticket = resolution_feedback.get("matched_ticket", {})

    db = SessionLocal()

    try:
        record = HistoricalSolutionFeedback(
            company_id=matched_ticket.get("company_id"),
            matched_ticket_id=matched_ticket.get("ticket_id"),
            customer_complaint=resolution_feedback.get("complaint", ""),
            reused_solution=matched_ticket.get("solution", ""),
            feedback=feedback,
            similarity_score=matched_ticket.get("similarity"),
            session_id=state.get("session_id"),
        )

        db.add(record)
        db.commit()

        print(f"HISTORICAL SOLUTION FEEDBACK SAVED: {feedback}")

    except Exception as exc:
        db.rollback()
        print(f"HISTORICAL FEEDBACK SAVE ERROR: {exc}")

    finally:
        db.close()
def _create_historical_solution_attempt(
    state,
    complaint,
    matched_ticket,
    response_delivered,
):
    """Create a database record for a historical solution attempt."""

    db = SessionLocal()

    try:
        company_id = (
            matched_ticket.get("company_id")
            or state.get("company_id")
        )

        chatbot_id = state.get("chatbot_id")

        if not company_id or not chatbot_id:
            print(
                "HISTORICAL ATTEMPT ERROR: "
                "Company ID or Chatbot ID missing."
            )
            return None

        record = HistoricalSolutionAttempt(
            company_id=company_id,
            chatbot_id=chatbot_id,
            session_id=state.get("session_id"),
            customer_email=state.get("customer_email"),
            customer_complaint=complaint,
            matched_ticket_id=matched_ticket.get("ticket_id"),
            retrieved_solution=matched_ticket.get("solution"),
            similarity_score=matched_ticket.get("similarity"),
            response_delivered=response_delivered,
            resolution_confirmation="pending",
            attempt_status="pending",
        )

        db.add(record)
        db.commit()
        db.refresh(record)

        print(
            "HISTORICAL ATTEMPT CREATED:",
            f"id={record.id},",
            f"company={record.company_id},",
            f"chatbot={record.chatbot_id}",
        )

        return record.id

    except Exception as exc:
        db.rollback()
        print(f"HISTORICAL ATTEMPT SAVE ERROR: {exc}")
        return None

    finally:
        db.close()

def _update_historical_solution_attempt(
    attempt_id,
    chatbot_id,
    resolution_confirmation=None,
    attempt_status=None,
    created_ticket_id=None,
):
    """Update a historical solution attempt belonging to a chatbot."""

    if not attempt_id or not chatbot_id:
        return

    db = SessionLocal()

    try:
        record = (
            db.query(HistoricalSolutionAttempt)
            .filter(
                HistoricalSolutionAttempt.id == attempt_id,
                HistoricalSolutionAttempt.chatbot_id == chatbot_id,
            )
            .first()
        )

        if not record:
            print(
                "HISTORICAL ATTEMPT UPDATE: "
                f"Record {attempt_id} not found for chatbot {chatbot_id}."
            )
            return

        if resolution_confirmation is not None:
            record.resolution_confirmation = resolution_confirmation

        if attempt_status is not None:
            record.attempt_status = attempt_status

        if created_ticket_id is not None:
            record.created_ticket_id = created_ticket_id

        db.commit()

        print(
            f"HISTORICAL ATTEMPT UPDATED: "
            f"{attempt_id}, chatbot={chatbot_id}"
        )

    except Exception as exc:
        db.rollback()
        print(f"HISTORICAL ATTEMPT UPDATE ERROR: {exc}")

    finally:
        db.close()

def _is_usable_approved_solution(match):
    """Reject empty, generic, or callback/handoff-only historical responses."""
    solution = str((match or {}).get("solution") or "").strip()
    if len(solution) < 30:
        return False

    normalized = re.sub(r"\s+", " ", solution.lower()).strip()
    non_actionable_phrases = (
        "please wait",
        "wait for some time",
        "wait for a while",
        "i will call you",
        "we will call you",
        "will call you",
        "call you back",
        "calling you back",
        "i'll call you",
        "we'll call you",
        "i will contact you",
        "we will contact you",
        "will contact you",
        "contact you soon",
        "our team will contact",
        "support team will contact",
        "agent will contact",
        "someone will contact",
        "connect you to an agent",
        "connect you with an agent",
        "transfer you to support",
        "escalate this issue",
        "raise a ticket",
        "create a ticket",
        "i understand the issue",
        "i understand your issue",
        "sorry for the inconvenience",
    )
    return not any(phrase in normalized for phrase in non_actionable_phrases)


def _classify_issue(issue_text):
    """Run the existing BERT intent and human-intervention classifiers."""
    intent_result = classify_complaint(issue_text)
    try:
        intervention_result = classify_human_intervention(issue_text)
    except Exception as exc:
        print(f"Human intervention classification failed: {exc}")
        raise HTTPException(
            status_code=503,
            detail=(
                "We are temporarily unable to assess your request. "
                "Please try again later or contact human support."
            ),
        )

    return intent_result, intervention_result


def _first_investigation_question(
    complaint,
    conversation_history=None,
    company_id=None,
):
    """Ask the LLM to choose the next investigation question from the full case context."""
    context = (
        "The customer has described a support problem. Review the complete "
        "conversation and the complaint below. Ask exactly ONE useful, specific "
        "follow-up question that advances understanding of this particular issue. "
        "Do not use a fixed questionnaire, keyword-to-question mapping, or generic "
        "'tell me more' wording. Do not ask what went wrong if the customer has "
        "already explained the failure. Identify only the most important missing "
        "fact. Avoid repeating any question already asked or information already "
        "provided. The chatbot is embedded in the active company's website: when "
        "the issue concerns login/account access and no different third-party "
        "service is explicitly named, assume the active company's website account. "
        "Do not ask which website, device, app, service, or account type they mean, "
        "and never invent a 'service account' concept. Ask what error or behaviour "
        "occurs during sign-in. Do not request passwords, OTPs, recovery codes, "
        "or other secrets. Do not claim a ticket has been created."
    )
    try:
        question = generate_llm_response(
            customer_message=complaint or "",
            intent="customer_issue",
            context=context,
            conversation_history=conversation_history or [],
            company_id=company_id,
            knowledge_type="ticket",
        )
        question = (question or "").strip()
        if question and "?" in question:
            # The host website is already known from the active chatbot.
            # Reject generated questions that ask the customer to identify
            # the account type or the device/service/website being accessed.
            login_text = str(complaint or "").casefold()
            login_problem = bool(
                re.search(
                    r"\b(?:log[ -]?in|logging\s+in|logging\s+into|"
                    r"sign[ -]?in|signing\s+in|authenticate|authentication)\b",
                    login_text,
                )
                and re.search(
                    r"\b(?:issue|problem|trouble|cannot|can't|unable|failed|"
                    r"failure|not working|doesn't work|does not work|won't let)\b",
                    login_text,
                )
            )
            asks_for_known_context = bool(re.search(
                r"\b(?:what|which|kind|type)\b.{0,55}\b"
                r"(?:account|device|service|app|website|platform)\b|"
                r"\b(?:account|device|service|app|website|platform)\b"
                r".{0,45}\b(?:trying to access|trying to log|trying to sign|"
                r"are you using|do you mean)\b",
                question,
                re.IGNORECASE,
            ))
            if login_problem and asks_for_known_context:
                return (
                    "What happens when you try to sign in to your account "
                    "on this website? Do you see an error message, or does "
                    "something else happen?"
                )
            return question
        raise ValueError("The conversation model did not return a follow-up question.")
    except Exception as exc:
        print(f"LLM first-investigation question failed: {exc}")
        return "What is the most important detail about the problem that would help us understand what happened?"


def _company_scope_clarification_question(
    issue_text,
    conversation_history=None,
    company_id=None,
):
    """Use company context to resolve scope without asking the customer to identify the website hosting this chatbot."""
    context = (
        "The customer is speaking to this chatbot through the active company's "
        "website. Treat an unspecified login, sign-in, or account-access problem "
        "as referring to the website/account experience where this chatbot is "
        "embedded, unless the customer explicitly says they are trying to access "
        "a different third-party website, app, or service. Use the active company's "
        "saved configuration and the full conversation to determine relevance. "
        "Do not ask which website, app, device, account, or service they mean when "
        "the current company website is the natural context. Do not ask them to "
        "repeat a failure they have already described. Instead, ask the LLM to "
        "identify the single most useful missing diagnostic detail for this exact "
        "problem, based on what the customer has already said. Avoid fixed "
        "questionnaires, keyword-to-question mappings, and generic 'tell me more' "
        "questions. Do not request passwords, OTPs, or recovery codes. Do not "
        "request contact details yet or claim a ticket has been created."
    )
    try:
        question = generate_llm_response(
            customer_message=issue_text or "",
            intent="customer_issue",
            context=context,
            conversation_history=conversation_history or [],
            company_id=company_id,
            knowledge_type="ticket",
        )
        question = (question or "").strip()
        if question and "?" in question:
            return question
        raise ValueError("The conversation model did not return an issue-specific diagnostic question.")
    except Exception as exc:
        print(f"LLM company-scope clarification failed: {exc}")
        return "I’m having trouble working out the next step right now. Please try again in a moment."

def _start_ticket_collection(
    state,
    history,
    user_message,
    complaint,
    intent,
    intervention,
    intervention_confidence,
    reply,
):
    """Store ticket details and ask the customer for any missing information."""
    existing_pending = state.get("pending_ticket") or {}
    collected_email = (
        existing_pending.get("customer_email")
        or state.get("customer_email")
    )
    state["pending_ticket"] = {
        **existing_pending,
        "customer_email": collected_email,
        "original_complaint": complaint,
        "additional_details": existing_pending.get("additional_details", ""),
        "detail_messages": existing_pending.get("detail_messages", []),
        "issue_summary": complaint or "",
        "intent": intent,
        "intervention": intervention,
        "intervention_confidence": intervention_confidence,
        "human_support_requested": bool(existing_pending.get("human_support_requested")),
        "step": "additional_details",
        "custom_fields": existing_pending.get("custom_fields", {}),
        "asked_questions": existing_pending.get("asked_questions", []),
    }
    # Collect every company-configured required field as soon as the
    # complaint intent is known. This includes category-specific fields
    # (for example, an order number for Delivery / Shipping), not just
    # global contact fields.
    # Collect company-wide contact fields before asking any diagnostic
    # questions. This makes the first support response request the configured
    # email/phone/contact field immediately after a genuine issue is recognized.
    missing_global_fields = _missing_global_ticket_fields(
        state["pending_ticket"], state.get("company_id")
    )
    if missing_global_fields:
        return _ask_for_global_ticket_fields(
            state, history, user_message,
            state["pending_ticket"], missing_global_fields,
        )
    first_required_field = _next_missing_ticket_field(
        state["pending_ticket"],
        state.get("company_id"),
        include_optional=False,
    )
    if first_required_field:
        state["pending_ticket"]["intake_stage"] = "initial_contact"
        return _ask_for_ticket_field(
            state, history, user_message,
            state["pending_ticket"], first_required_field,
        )
    if reply and "?" in reply:
        normalized_reply = " ".join(reply.casefold().split())
        if not any(
            " ".join(str(question).casefold().split()) == normalized_reply
            for question in state["pending_ticket"]["asked_questions"]
        ):
            state["pending_ticket"]["asked_questions"].append(reply)
    return _save_and_return(
        state,
        history,
        user_message,
        reply,
        ticket_created=False,
        intervention=intervention,
        intervention_confidence=intervention_confidence,
        conversation_status="collecting_additional_details",
        response_source="ticket_information_collection",
    )



def _check_duplicate_ticket(
    pending_ticket,
    email,
    company_id=None,
    chatbot_id=None,
):
    """Return a duplicate match, if one exists."""
    db = SessionLocal()
    try:
        return detect_duplicate_ticket(
            db=db,
            customer_message=(
                (pending_ticket.get("issue_summary") or "").strip()
                or pending_ticket["original_complaint"]
            ),
            intent=pending_ticket["intent"],
            additional_details=pending_ticket.get("additional_details", ""),
            customer_email=email,
            company_id=company_id,
            chatbot_id=chatbot_id,
        )
    finally:
        db.close()



def _ticket_additional_details_for_storage(pending_ticket, company_id=None):
    sections = []

    # The confirmed issue summary is stored as customer_message.
    # Configured intake values are stored separately in Ticket.custom_fields.
    # Keep this field limited to diagnostic details from the conversation.
    details = str(pending_ticket.get("additional_details") or "").strip()
    if details:
        sections.append("Additional details from the conversation:\n" + details)

    missing_fields = pending_ticket.get("timeout_missing_fields") or []
    if missing_fields:
        sections.append(
            "Customer information still required (conversation abandoned):\n"
            + ", ".join(missing_fields)
            + ". Support team should follow up with the customer."
        )

    return "\n\n".join(sections)

def _ticket_intake_context(pending_ticket):
    parts = [
        pending_ticket.get("original_complaint") or "",
        pending_ticket.get("additional_details") or "",
        *(pending_ticket.get("detail_messages") or []),
    ]
    complaint = " ".join(
        str(part).strip() for part in parts if str(part).strip()
    )
    # Include values collected through company-configured intake fields in the
    # same case context sent to the investigation LLM. In particular, an order
    # number supplied during a required-field pause must remain visible when
    # the investigation resumes.
    custom_fields = pending_ticket.get("custom_fields") or {}
    if custom_fields:
        collected = "\n".join(
            f"{key}: {value}"
            for key, value in custom_fields.items()
            if value is not None and str(value).strip()
        )
        if collected:
            complaint += (
                "\n\nConfigured customer information:\n" + collected
            )
    return complaint


def _get_ticket_intake_fields(company_id, intent, complaint=""):
    db = SessionLocal()
    try:
        row = db.query(TicketIntakeConfiguration).filter(TicketIntakeConfiguration.company_id == company_id).first()
        if not row:
            return [{"key": "email", "label": "Email address", "type": "email", "required": True, "prompt": "What email address should our support team use to send you updates?"}]
        config = row.configuration if isinstance(row.configuration, dict) else {}
        fields = list(config.get("global_fields") or [])
        # Repair configurations saved by the earlier builder where an admin
        # changed Email to Phone but the field key remained "email".
        for field in fields:
            if field.get("key") == "email" and field.get("type") == "phone":
                field["key"] = "phone"
                field["required"] = True
                if "email address" in str(field.get("prompt") or "").lower():
                    field["prompt"] = "What phone number can our support team use to contact you?"
        category_name = get_ticket_category(intent or "").strip().lower()
        intent_key = re.sub(r"[^a-z0-9]+", "_", str(intent or "").lower()).strip("_")
        normalized_category = re.sub(r"[^a-z0-9]+", " ", category_name).strip()
        category_aliases = {
            "delivery shipping": {"order", "orders", "order issue", "order status", "delivery", "shipping"},
            "payment billing": {"payment", "payments", "billing"},
            "refunds returns": {"refund", "refunds", "return", "returns", "exchange"},
            "login authentication": {"login", "authentication", "account access"},
            "technical issues": {"technical", "technical issue", "bug report", "device fault", "software bug"},
            "account management": {"account", "profile"},
            "product service issues": {"product issue", "product issues", "damaged product", "product damage", "broken product"},
            "warranty repairs": {"warranty", "repair", "repairs", "replacement under warranty"},
            "order cancellation": {"cancellation", "cancel order", "order cancellation"},
            "general enquiry": {"general enquiry", "general question"},
        }
        categories = config.get("categories") or []
        for category in categories:
            key = str(category.get("key") or "").lower()
            label = re.sub(r"[^a-z0-9]+", " ", str(category.get("label") or "").lower()).strip()
            alias_match = label in category_aliases.get(normalized_category, set())
            if key == intent_key or (label and (label == normalized_category or alias_match)):
                category_fields = list(category.get("fields") or [])
                for field in category_fields:
                    if field.get("key") == "email" and field.get("type") == "phone":
                        field["key"] = "phone"
                        field["required"] = True
                        if "email address" in str(field.get("prompt") or "").lower():
                            field["prompt"] = "What phone number can our support team use to contact you?"
                fields.extend(category_fields)
                break

        # Order identifiers configured under Delivery / Shipping also apply
        # to a purchased product that arrived damaged or incorrect.
        complaint_text = str(complaint or "").lower()
        purchase_context = bool(re.search(
            r"\b(order|ordered|purchase|purchased|bought|received|delivered|package|shipment|shipping)\b",
            complaint_text,
        ))
        if purchase_context:
            existing_order_keys = {
                str(field.get("key") or "").lower() for field in fields
            }
            for category in categories:
                category_label = re.sub(
                    r"[^a-z0-9]+", " ",
                    str(category.get("label") or "").lower()
                ).strip()
                category_key = str(category.get("key") or "").lower()
                if not (
                    category_label == "delivery shipping"
                    or category_key in {"delivery_issue", "delivery_shipping"}
                ):
                    continue
                for configured_field in category.get("fields") or []:
                    field_key = str(configured_field.get("key") or "").lower()
                    field_label = str(configured_field.get("label") or "").lower()
                    is_order_identifier = (
                        field_key in {"order_id", "order_number", "order_reference"}
                        or "order number" in field_label
                        or "order id" in field_label
                        or "order reference" in field_label
                    )
                    if is_order_identifier and field_key not in existing_order_keys:
                        fields.append(dict(configured_field))
                        existing_order_keys.add(field_key)
                break
        # An order reference is essential for delivery investigations. Add
        # it only to delivery-related tickets when the company has not already
        # configured an equivalent required field for that category.
        is_delivery_category = normalized_category == "delivery shipping"
        order_reference_fields = [
            field for field in fields
            if str(field.get("key") or "").lower() in {
                "order_id", "order_number", "order_reference"
            }
            or "order number" in str(field.get("label") or "").lower()
        ]
        if is_delivery_category and order_reference_fields:
            for field in order_reference_fields:
                field["required"] = True
        if is_delivery_category and not order_reference_fields:
            fields.append({
                "key": "order_number",
                "label": "Order number",
                "type": "text",
                "required": True,
                "prompt": (
                    "Could you share your order number? Our team needs it "
                    "to locate the order and investigate the delivery."
                ),
            })
        return fields
    finally:
        db.close()


def _get_global_ticket_fields(company_id):
    """Return this company's configured global contact/intake fields."""
    db = SessionLocal()
    try:
        row = db.query(TicketIntakeConfiguration).filter(
            TicketIntakeConfiguration.company_id == company_id
        ).first()
        if not row:
            fields = [{
                "key": "email", "label": "Email address", "type": "email",
                "required": True,
                "prompt": "What email address should our support team use to send you updates?",
            }]
        else:
            config = row.configuration if isinstance(row.configuration, dict) else {}
            fields = list(config.get("global_fields") or [])
        for field in fields:
            if field.get("key") == "email" and field.get("type") == "phone":
                field["key"] = "phone"
                field["required"] = True
                if "email address" in str(field.get("prompt") or "").lower():
                    field["prompt"] = "What phone number can our support team use to contact you?"
        return fields
    finally:
        db.close()


def _missing_global_ticket_fields(pending_ticket, company_id):
    values = pending_ticket.setdefault("custom_fields", {})
    skipped = set(pending_ticket.get("skipped_intake_fields") or [])
    missing = []
    for field in _get_global_ticket_fields(company_id):
        key = field.get("key")
        if key in skipped or not field.get("required", False):
            continue
        value = (
            pending_ticket.get("customer_email")
            if key == "email" or field.get("type") == "email"
            else values.get(key)
        )
        if value is None or not str(value).strip():
            missing.append(field)
    return missing


def _next_missing_global_ticket_field(pending_ticket, company_id):
    missing = _missing_global_ticket_fields(pending_ticket, company_id)
    return missing[0] if missing else None


def _ask_for_global_ticket_fields(state, history, user_message, pending_ticket, fields):
    """Request required global contact fields together, in one customer message."""
    pending_ticket["step"] = "collecting_custom_fields"
    pending_ticket["intake_stage"] = "initial_contact"
    pending_ticket["current_intake_field"] = "__global_contact_fields__"
    labels = [
        str(field.get("label") or field.get("key") or "requested information").strip()
        for field in fields
    ]
    if len(labels) == 1:
        joined = labels[0]
    elif len(labels) == 2:
        joined = f"{labels[0]} and {labels[1]}"
    else:
        joined = ", ".join(labels[:-1]) + f", and {labels[-1]}"
    question = (
        f"To help our support team follow up on your issue, could you please "
        f"share your {joined}? You can provide them together in one reply."
    )
    return _save_and_return(
        state, history, user_message, question,
        ticket_created=False,
        awaiting_custom_field=True,
        required_fields=[field.get("key") for field in fields],
        conversation_status="collecting_ticket_information",
        response_source="combined_global_contact_fields",
    )


def _ticket_email_required(company_id, intent, complaint=""):
    return any(
        (field.get("key") == "email" or field.get("type") == "email") and field.get("required", False)
        for field in _get_ticket_intake_fields(company_id, intent, complaint)
    )


def _next_missing_ticket_field(pending_ticket, company_id, include_optional=False):
    values = pending_ticket.setdefault("custom_fields", {})
    skipped = set(pending_ticket.get("skipped_intake_fields") or [])
    for field in _get_ticket_intake_fields(company_id, pending_ticket.get("intent"), _ticket_intake_context(pending_ticket)):
        key = field.get("key")
        # Global fields are collected together in the initial contact step;
        # do not ask for them again as category-specific fields.
        global_keys = {
            str(item.get("key") or "")
            for item in _get_global_ticket_fields(company_id)
        }
        if key in global_keys or key == "email" or field.get("type") == "email":
            continue
        if key in skipped:
            continue
        if not field.get("required", False) and not include_optional:
            continue
        value = pending_ticket.get("customer_email") if (key == "email" or field.get("type") == "email") else values.get(key)
        if value is None or not str(value).strip():
            return field
    return None


def _ticket_custom_fields_for_storage(pending_ticket, company_id):
    values = pending_ticket.get("custom_fields") or {}
    labels = {}
    for field in _get_ticket_intake_fields(company_id, pending_ticket.get("intent"), _ticket_intake_context(pending_ticket)):
        key = field.get("key")
        if key in values and key != "email" and field.get("type") != "email":
            labels[field.get("label") or key] = values[key]
    # Retain any values from older or removed field definitions.
    for key, value in values.items():
        if key not in {
            field.get("key") for field in _get_ticket_intake_fields(company_id, pending_ticket.get("intent"), _ticket_intake_context(pending_ticket))
        }:
            labels[key] = value
    return labels


def _professionalize_ticket_field_question(field):
    """Generate a consistently polite, clear question for a configured intake field."""
    label = str(field.get("label") or "the requested information").strip()
    raw_prompt = str(field.get("prompt") or "").strip()
    field_type = str(field.get("type") or "text").strip().lower()
    if not raw_prompt:
        raw_prompt = f"Ask the customer for {label}."

    try:
        response = conversation_llm.invoke(
            "You are writing a customer-facing message for a professional support "
            "assistant. Rewrite the administrator's rough field prompt as exactly "
            "ONE warm, courteous, natural question. The customer has already "
            "described a support issue, so make the request feel helpful and "
            "connected to getting that issue resolved. Use polite phrasing such as "
            "'Could you please share...' or 'May I have...' rather than blunt "
            "wording. Never use abrupt questions such as 'What is your phone "
            "number?' or 'Give me your email'. Preserve exactly which information "
            "is requested. Do not add requirements, assumptions, explanations, "
            "greetings, or multiple questions. Do not answer the question. "
            "Return only the rewritten question.\n\n"
            "Tone examples:\n"
            "Phone: 'Could you please share your phone number so our support team "
            "can contact you regarding this issue?'\n"
            "Email: 'Could you please share the email address where our support "
            "team can send updates about this issue?'\n"
            "Customer ID: 'Could you please provide your customer ID so we can "
            "identify your account and assist you?'\n\n"
            f"Field label: {label}\nField type: {field_type}\n"
            f"Administrator's wording (guidance only, not text to copy): {raw_prompt}"
        )
        polished = extract_response_text(response.content).strip().strip('"').strip("'")
        polite_opening = re.match(
            r"^(could you please|would you please|may i|would you mind|"
            r"please share|please provide|please let us know)\b",
            polished,
            re.IGNORECASE,
        )
        if (
            polished
            and len(polished) <= 240
            and polite_opening
            and "?" in polished
            and not polished.lower().startswith(("as an ai", "here is"))
        ):
            return polished
    except Exception as exc:
        print(f"LLM intake question professionalization failed: {exc}")

    # Safe, consistently courteous fallback if the LLM returns blunt wording
    # or is temporarily unavailable.
    if field_type == "email":
        return (
            "Could you please share the email address where our support team "
            "can send updates about this issue?"
        )
    if field_type == "phone":
        return (
            "Could you please share your phone number so our support team can "
            "contact you regarding this issue?"
        )
    return f"Could you please provide your {label.lower()} so we can assist you with this issue?"

def _explain_ticket_field_purpose(field, pending_ticket, conversation_history=None):
    """Answer a customer's question about why a configured field is requested."""
    label = str(field.get("label") or field.get("key") or "this information").strip()
    purpose = str(
        field.get("purpose") or field.get("description") or field.get("help_text") or ""
    ).strip()
    issue = _ticket_intake_context(pending_ticket)
    try:
        response = conversation_llm.invoke(
            "You are a professional customer-support assistant. The customer has "
            "asked why a particular configured field is needed for their support "
            "request. Explain briefly, respectfully, and in plain language how "
            "this specific information may help resolve or investigate their "
            "stated issue. Use only the issue context and field purpose supplied "
            "below. Do not invent a transaction, account lookup, verification, "
            "or operational requirement. If the supplied context does not show "
            "a clear reason, say honestly that you cannot confirm the specific "
            "reason and that they may ask the support team for clarification. "
            "Never request a password, PIN, OTP, recovery code, or other secret. "
            "For UPI, make clear that only a UPI ID may be requested if relevant, "
            "never a UPI PIN or OTP. Do not pressure the customer. Finish by "
            "politely asking for the field again only if it is still required. "
            "Return only the customer-facing response.\n\n"
            f"Customer issue: {issue or 'Not yet fully described'}\n"
            f"Field: {label}\nConfigured purpose: {purpose or 'Not provided'}\n"
            f"Conversation context: {str(conversation_history or '')[-2500:]}"
        )
        answer = extract_response_text(response.content).strip()
        if answer and len(answer) <= 900:
            return answer
    except Exception as exc:
        print(f"Ticket field purpose explanation failed: {exc}")
    return (
        f"I understand your concern. This information is part of the details "
        f"requested for this support case, but I don't want to give you an "
        f"incorrect reason. If you are unsure about sharing it, our support "
        f"team can clarify why it is needed. "
        f"If you're comfortable, please provide your {label.lower()}."
    )


def _ask_for_ticket_field(state, history, user_message, pending_ticket, field):
    pending_ticket["step"] = "collecting_custom_fields"
    pending_ticket["current_intake_field"] = field.get("key")
    question = _professionalize_ticket_field_question(field)
    return _save_and_return(state, history, user_message, question, ticket_created=False, awaiting_custom_field=True, required_field=field.get("key"), conversation_status="collecting_ticket_information")


def _finish_ticket_creation(state, history, user_message, session_id, pending_ticket):
    """Reclassify the complete validated complaint before creating a ticket."""
    # Fail closed: normal ticket creation requires explicit confirmation
    # of a summary that has already been shown to the customer.
    if not pending_ticket.get("summary_confirmed") and not state.get("_timeout_submission"):
        summary = (
            pending_ticket.get("issue_summary")
            or pending_ticket.get("original_complaint")
            or ""
        ).strip()
        if not summary:
            summary = "We still need a clear description of the problem."
        pending_ticket["issue_summary"] = summary
        pending_ticket["step"] = "awaiting_anything_else"
        reply = (
            "Thank you. I have the key details. Is there anything else "
            "you'd like our support team to know before I prepare the "
            "summary? If not, reply NO."
        )
        return _save_and_return(
            state, history, user_message, reply,
            ticket_created=False,
            awaiting_additional_details=True,
            issue_summary=summary,
            conversation_status="checking_for_additional_information",
            response_source="ticket_anything_else_guard",
        )

    email = pending_ticket.get("customer_email")

    # The first message can be vague (for example, "I have a problem with
    # my order"). Do not let that early prediction determine the final ticket
    # category. Reclassify using the customer's complete complaint and answers.
    classification_parts = [
        _ticket_intake_context(pending_ticket),
        *(pending_ticket.get("detail_messages") or []),
        pending_ticket.get("additional_details", ""),
    ]
    complete_complaint = "\n".join(
        dict.fromkeys(
            str(part).strip()
            for part in classification_parts
            if part and str(part).strip()
        )
    )
    if complete_complaint:
        # Re-check the full complaint against this tenant's configured business
        # scope immediately before ticket creation. Earlier checks may have
        # seen only a vague opening message or incomplete details.
        domain_result = _check_company_domain(
            complete_complaint, history, state.get("company_id")
        )
        domain_decision = domain_result.get("decision", "UNCERTAIN")
        print(
            "FINAL TICKET DOMAIN VALIDATION:",
            domain_decision,
            domain_result.get("reason", ""),
        )
        if domain_decision == "OUT_OF_DOMAIN":
            state.pop("pending_ticket", None)
            state["issue_messages"] = []
            state["last_customer_complaint"] = ""
            return _save_and_return(
                state,
                history,
                user_message,
                _domain_rejection_message(state.get("company_id")),
                ticket_created=False,
                conversation_status="out_of_domain",
                response_source="company_domain_validation",
            )

        try:
            final_intent_result, final_intervention_result = _classify_issue(
                complete_complaint
            )
            pending_ticket["intent"] = final_intent_result["intent"]
            pending_ticket["intervention"] = final_intervention_result["intervention"]
            pending_ticket["intervention_confidence"] = final_intervention_result["confidence"]
            pending_ticket["final_intent_confidence"] = final_intent_result["confidence"]
            print(
                "FINAL TICKET CLASSIFICATION:",
                pending_ticket["intent"],
                "CONFIDENCE:",
                pending_ticket["final_intent_confidence"],
            )
        except Exception as exc:
            print(f"Final complaint classification failed: {exc}")
            raise HTTPException(
                status_code=503,
                detail="Unable to classify the complete complaint. Please try again.",
            )
    # Normal conversations must collect every required field. On a validated
    # inactivity timeout, create the complaint with available information and
    # explicitly mark missing contact details for agent follow-up.
    missing_field = None
    if not state.get("_timeout_submission"):
        # Global contact fields (email, phone, etc.) are intentionally
        # separate from investigation fields and must still be collected
        # before a confirmed ticket is submitted.
        missing_field = (
            _next_missing_global_ticket_field(
                pending_ticket, state.get("company_id")
            )
            or _next_missing_ticket_field(
                pending_ticket, state.get("company_id"), include_optional=True
            )
        )
    if missing_field:
        return _ask_for_ticket_field(state, history, user_message, pending_ticket, missing_field)

    if (
        email
        and not pending_ticket.get("force_new_ticket")
        and not pending_ticket.get("skip_duplicate_check")
    ):
        try:
            duplicate = _check_duplicate_ticket(
                pending_ticket,
                email,
                company_id=state.get("company_id"),
                chatbot_id=state.get("chatbot_id"),
            )
        except Exception as exc:
            print(f"Duplicate detection failed: {exc}")
            raise HTTPException(
                status_code=503,
                detail="Unable to verify existing tickets. Please try again.",
            )

        if duplicate:
            state["duplicate_confirmation"] = {
                "ticket_id": duplicate["ticket_id"]
            }
            reply = (
                "We found a similar unresolved support ticket.\n\n"
                f"Existing Ticket ID: {duplicate['ticket_id']}\n"
                f"Similarity: {duplicate['similarity']}\n\n"
                "Is this the same issue you have already reported?\n\n"
                "Reply YES to use the existing ticket, "
                "or NO to create a new ticket."
            )
            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                duplicate_found=True,
                existing_ticket_id=duplicate["ticket_id"],
                similarity=duplicate["similarity"],
                awaiting_duplicate_confirmation=True,
                conversation_status="awaiting_duplicate_confirmation",
            )

    try:
        confirmed_complaint = (
            pending_ticket.get("issue_summary")
            if pending_ticket.get("summary_confirmed")
            else None
        ) or pending_ticket.get("original_complaint") or ""

        ticket_id = create_support_ticket(
            customer_message=str(confirmed_complaint).strip(),
            additional_details=_ticket_additional_details_for_storage(pending_ticket, state.get("company_id")),
            customer_email=email,
            custom_fields=_ticket_custom_fields_for_storage(pending_ticket, state.get("company_id")),
            intent=pending_ticket["intent"],
            session_id=session_id,
            company_id=state.get("company_id"),
            chatbot_id=state.get("chatbot_id"),
        )
    except Exception as exc:
        print(f"Ticket creation failed: {exc}")
        raise HTTPException(
            status_code=500,
            detail="Unable to create your ticket. Please try again.",
        )

    # Link the failed historical solution attempt to the new ticket.
    _update_historical_solution_attempt(
        attempt_id=pending_ticket.get("historical_attempt_id"),
        chatbot_id=pending_ticket.get("chatbot_id"),
        resolution_confirmation="no",
        attempt_status="ticket_created",
        created_ticket_id=ticket_id,
    )

    intervention = pending_ticket["intervention"]
    intervention_confidence = pending_ticket["intervention_confidence"]

    queued_issue = state.pop("queued_separate_issue", None)

    state.pop("pending_ticket", None)
    state.pop("duplicate_confirmation", None)
    state.pop("issue_messages", None)
    state.pop("last_customer_complaint", None)
    state.pop("last_customer_intent", None)
    state.pop("last_intervention", None)
    state.pop("last_intervention_confidence", None)
    state.pop("human_escalation_count", None)
    state.pop("human_escalation_triggered", None)
    state.pop("human_support_issue_pending", None)

    if queued_issue:
        next_pending = dict(pending_ticket)
        next_pending["original_complaint"] = queued_issue
        next_pending["issue_summary"] = queued_issue
        next_pending["additional_details"] = ""
        next_pending["detail_messages"] = [queued_issue]
        next_pending["asked_questions"] = []
        next_pending["step"] = "additional_details"
        next_pending["historical_attempt_id"] = None
        next_pending.pop("new_issue_candidate", None)
        state["pending_ticket"] = next_pending

        reply = (
            "Your first support ticket has been created successfully.\n\n"
            f"Ticket ID: {ticket_id}\n"
            "Now let's work on your separate issue. Please share any details "
            "that will help our support team."
        )
        conversation_status = "ticket_created_next_issue_pending"
    else:
        reply = (
            "Thank you! Your support ticket has been successfully created.\n\n"
            f"Ticket ID: {ticket_id}\n"
            + (
                f"Updates will be sent to {email}."
                if email else
                "The support team will use the contact information you provided."
            )
        )
        conversation_status = "ticket_created"

    return _save_and_return(
        state,
        history,
        user_message,
        reply,
        ticket_created=True,
        ticket_id=ticket_id,
        intervention=intervention,
        intervention_confidence=intervention_confidence,
        conversation_status=conversation_status,
        response_source="automatic_ticket_creation",
    )


# ------------------------------------------------
# CHAT ENDPOINT
# ------------------------------------------------

@app.get("/chat/resume")
def resume_ticket_conversation(session_id: str, bot_public_id: str):
    """Restore the complete customer-visible transcript for this chat session."""
    db = SessionLocal()
    try:
        from database.models import Chatbot
        chatbot = db.query(Chatbot).filter(
            Chatbot.public_id == bot_public_id,
            Chatbot.status == "active",
        ).first()
        if not chatbot:
            return {"messages": []}

        messages = get_chat_session_history(
            session_id=session_id,
            company_id=chatbot.organization_id,
            chatbot_id=chatbot.id,
            session_factory=SessionLocal,
        )
        if messages:
            return {"messages": messages}

        # Backward compatibility for active ticket conversations created before
        # dedicated transcript storage was introduced.
        pending = db.query(PendingTicketConversation).filter(
            PendingTicketConversation.company_id == chatbot.organization_id,
            PendingTicketConversation.chatbot_id == chatbot.id,
            PendingTicketConversation.session_id == session_id,
            PendingTicketConversation.status.in_(["active", "awaiting_confirmation"]),
        ).first()
        history = (pending.state_data or {}).get("history", []) if pending else []
        return {
            "messages": [
                {
                    "sender": "user" if item.get("role") == "user" else "bot",
                    "text": item.get("content", ""),
                }
                for item in history
                if item.get("role") in {"user", "assistant"} and item.get("content")
            ]
        }
    finally:
        db.close()


@app.post("/chat")
def chat(data: dict):
    user_message = data.get("message", "")
    session_id = data.get("session_id", "demo-session")
    bot_public_id = data.get("bot_public_id")

    if not isinstance(user_message, str) or not user_message.strip():
        raise HTTPException(
            status_code=400,
            detail="Please provide a valid customer message.",
        )

    user_message = user_message.strip()

    # Resolve chatbot identity and its organization
    db = SessionLocal()
    try:
        if bot_public_id:
            from database.models import Chatbot

            chatbot = db.query(Chatbot).filter(
                Chatbot.public_id == bot_public_id,
                Chatbot.status == "active",
            ).first()

            if not chatbot:
                raise HTTPException(
                    status_code=404,
                    detail="Chatbot not found or inactive.",
                )

            company = db.query(Company).filter(
                Company.id == chatbot.organization_id,
                Company.is_active.is_(True),
            ).first()

            if not company:
                raise HTTPException(
                    status_code=404,
                    detail="Organization not found or inactive.",
                )

            company_id = company.id
            chatbot_id = chatbot.id

        else:
            raise HTTPException(
                status_code=400,
                detail="Chatbot ID is required.",
            )



    finally:
        db.close()

    # Separate conversation states between chatbots
    state_key = (
        f"{bot_public_id}:{session_id}"
        if bot_public_id
        else session_id
    )

    # Reset inactivity as soon as a customer message reaches the backend,
    # before semantic/LLM processing begins.
    activity_db = SessionLocal()
    try:
        activity_row = activity_db.query(PendingTicketConversation).filter(
            PendingTicketConversation.company_id == company_id,
            PendingTicketConversation.chatbot_id == chatbot_id,
            PendingTicketConversation.session_id == session_id,
            PendingTicketConversation.status.in_(["active", "awaiting_confirmation"]),
        ).first()
        if activity_row:
            activity_row.last_activity = datetime.now(timezone.utc)
            activity_row.status = "active"
            activity_db.commit()
    finally:
        activity_db.close()

    state = conversation_states.setdefault(state_key, {})
    # Restore the in-progress ticket workflow from PostgreSQL. This also
    # restores its transcript when the customer reloads the widget.
    restore_db = SessionLocal()
    try:
        saved = restore_db.query(PendingTicketConversation).filter(
            PendingTicketConversation.company_id == company_id,
            PendingTicketConversation.chatbot_id == chatbot_id,
            PendingTicketConversation.session_id == session_id,
            PendingTicketConversation.status.in_(["active", "awaiting_confirmation"]),
        ).first()
        if saved and isinstance(saved.state_data, dict):
            state.update(saved.state_data)
    finally:
        restore_db.close()
    print("CHAT STATE TRACE:", state_key, "pending:", (state.get("pending_ticket") or {}).get("step"), "state_id:", id(state))
    # The database transcript is authoritative and contains the complete
    # current session. Pending ticket state is restored separately below.
    transcript_messages = get_chat_session_history(
        session_id=session_id,
        company_id=company_id,
        chatbot_id=chatbot_id,
        session_factory=SessionLocal,
    )
    if transcript_messages:
        history = [
            {
                "role": "user" if item["sender"] == "user" else "assistant",
                "content": item["text"],
            }
            for item in transcript_messages
        ]
    else:
        history = state.get("history") or []
    state["history"] = history

    state["session_id"] = session_id
    state["company_id"] = company_id
    state["chatbot_id"] = chatbot_id
    state["bot_public_id"] = bot_public_id

    user_message = user_message.strip()

    # Store conversation metadata in the chatbot-specific state
    state["session_id"] = session_id
    state["company_id"] = company_id
    state["chatbot_id"] = chatbot_id
    state["bot_public_id"] = bot_public_id


    # ZEP MEMORY
    customer_id = data.get("customer_id")
    state["customer_id"] = customer_id
    zep_memory_context = ""

    if customer_id:
        zep_start_time = time.perf_counter()

        try:
            thread_uuid, zep_memory_context = start_user_turn(
                company_id=company_id,
                customer_id=customer_id,
                session_id=session_id,
                user_message=user_message,
            )

            if thread_uuid:
                state["zep_thread_uuid"] = thread_uuid

        except Exception as exc:
            print(f"ZEP: Memory integration failed: {exc}")

        finally:
            print(
                f"ZEP TOTAL TIME: "
                f"{time.perf_counter() - zep_start_time:.2f}s"
            )

    if zep_memory_context:
        history.append({
            "role": "system",
            "content": (
                "Context retrieved for this current chat session:\n"
                + zep_memory_context
            ),
            "zep_memory": True,
        })


    # Understand the message semantically before ticket and domain routing.
    conversation_context = {
        "last_customer_complaint": state.get("last_customer_complaint", ""),
        "issue_messages": state.get("issue_messages", []),
        "human_escalation_count": state.get("human_escalation_count", 0),
        "human_support_issue_pending": bool(state.get("human_support_issue_pending")),
        "pending_ticket_exists": bool(state.get("pending_ticket")),
        "pending_ticket_step": (state.get("pending_ticket") or {}).get("step", ""),
    }

    turn_result = None
    try:
        gemini_start = time.perf_counter()
        turn_result = classify_conversation_turn(
            customer_message=user_message,
            conversation_history=history,
            conversation_state=conversation_context,
        )
        print(
            "GEMINI CONVERSATION UNDERSTANDING TIME:",
            f"{time.perf_counter() - gemini_start:.2f}s",
        )
    except Exception as exc:
        # Keep normal chat available if the early semantic call fails.
        print(f"Early conversation understanding failed: {exc}")

    semantic_category = str(
        (turn_result or {}).get("category", "UNCERTAIN")
    ).upper()

    semantic_human_request = semantic_category == "HUMAN_SUPPORT_REQUEST"

    if turn_result and turn_result.get("safety_concern") is True:
        print("SEMANTIC SAFETY TYPE:", turn_result.get("safety_type", ""))

        reply = (
            "I'm sorry you're dealing with this. Your safety comes first. "
            "If you are in immediate danger, move to a safe place and call "
            "your local emergency number. If you are in India, call 112.\n\n"
            "Please report the incident to the local police as appropriate. "
            "Do not confront anyone who may have harmed or threatened you. "
            "Keep relevant evidence and details that may help authorities.\n\n"
            "If a bank account, card, ATM withdrawal, or unauthorized "
            "transaction is involved, contact your bank immediately. In India, "
            "1930 is for unauthorized digital financial transactions, not "
            "physical theft alone.\n\n"
            "I cannot contact the police or your bank on your behalf."
        )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            conversation_status="urgent_safety_guidance",
            response_source="semantic_safety_classification",
        )

    # Only an explicit withdrawal of the support request may cancel it.
    # Semantic classification alone must never discard an active complaint:
    # cancelled orders, shipments, payments, and bookings are issue details.
    support_request_pending = bool(
        state.get("pending_ticket")
        or state.get("human_support_issue_pending")
        or state.get("human_escalation_count")
    )

    if support_request_pending and is_ticket_cancellation(user_message):
        state.pop("pending_ticket", None)
        state.pop("duplicate_confirmation", None)
        state.pop("human_escalation_count", None)
        state.pop("human_escalation_triggered", None)
        state.pop("human_support_issue_pending", None)

        reply = (
            "No problem. I've cancelled your pending support request. "
            "No new ticket has been created."
        )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            conversation_status="ticket_cancelled",
        )

    # STEP 1: HANDLE DUPLICATE CONFIRMATION
    # ------------------------------------------------

    duplicate_confirmation = state.get("duplicate_confirmation")
    if duplicate_confirmation:
        choice = user_message.lower().strip()

        if choice in {"yes", "y", "same", "same issue", "existing ticket"}:
            existing_ticket_id = duplicate_confirmation["ticket_id"]
            state.pop("duplicate_confirmation", None)
            state.pop("pending_ticket", None)

            reply = (
                "We found an existing support ticket for a similar issue.\n\n"
                f"Ticket ID: {existing_ticket_id}\n\n"
                "Our support team can continue handling your issue "
                "through this existing ticket."
            )
            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                duplicate_found=True,
                existing_ticket_id=existing_ticket_id,
                conversation_status="existing_ticket_referenced",
            )

        if choice in {"no", "n", "different", "different issue", "new ticket"}:
            state.pop("duplicate_confirmation", None)
            pending_ticket = state.get("pending_ticket")
            if pending_ticket:
                pending_ticket["force_new_ticket"] = True
                # The email has already been collected. Create the new ticket now.
                return _finish_ticket_creation(
                    state, history, user_message, session_id, pending_ticket
                )

        reply = (
            "Please reply YES if this is the same issue, "
            "or NO if this is a different issue and you need a new ticket."
        )
        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            duplicate_found=True,
            awaiting_duplicate_confirmation=True,
            conversation_status="awaiting_duplicate_confirmation",
        )

    # ------------------------------------------------
    # STEP 2: HANDLE APPROVED RESOLUTION FEEDBACK
    # ------------------------------------------------

    resolution_feedback = state.get("awaiting_resolution_feedback")

    if resolution_feedback:

        choice = user_message.lower().strip()

        # --------------------------------------------
        # A. CUSTOMER CONFIRMS THE SOLUTION
        # --------------------------------------------

        if choice in {"yes", "y", "yes it did", "resolved", "it worked"}:

            _save_historical_solution_feedback(
                state,
                resolution_feedback,
                "resolved"
            )

            # Update the historical retrieval attempt.
            _update_historical_solution_attempt(
                attempt_id=resolution_feedback.get(
                    "historical_attempt_id"
                ),
                chatbot_id=state.get("chatbot_id"),
                resolution_confirmation="yes",
                attempt_status="resolved",
            )
            state.pop("awaiting_resolution_feedback", None)

            # Clear the completed issue context.
            state.pop("issue_messages", None)
            state.pop("last_customer_complaint", None)
            state.pop("last_customer_intent", None)
            state.pop("last_intervention", None)
            state.pop("last_intervention_confidence", None)

            reply = (
                "Glad I could help! Your issue has been marked as resolved. "
                "If you need anything else, feel free to ask."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                resolution_confirmed=True,
                matched_ticket=resolution_feedback["matched_ticket"],
                response_source="agent_approved_resolution",
                conversation_status="resolution_confirmed",
            )

        # --------------------------------------------
        # B. CUSTOMER SAYS THE SOLUTION DID NOT WORK
        # --------------------------------------------

        if choice in {"no", "n", "not resolved", "did not work", "didn't work"}:

            _save_historical_solution_feedback(
                state,
                resolution_feedback,
                "not_resolved"
            )

            # Mark the historical solution attempt as failed.
            _update_historical_solution_attempt(
                attempt_id=resolution_feedback.get(
                    "historical_attempt_id"
                ),
                chatbot_id=state.get("chatbot_id"),
                resolution_confirmation="no",
                attempt_status="failed",
            )

            state.pop("awaiting_resolution_feedback", None)

            complaint = resolution_feedback["complaint"]
            intent = resolution_feedback["intent"]
            intervention = resolution_feedback["intervention"]
            intervention_confidence = resolution_feedback[
                "intervention_confidence"
            ]

            # Preserve the complete confirmed issue.
            state["pending_ticket"] = {
                "original_complaint": complaint,
                "additional_details": "",
                "detail_messages": [],
                "issue_summary": complaint,
                "intent": intent,
                "intervention": intervention,
                "intervention_confidence": intervention_confidence,
                "historical_attempt_id": resolution_feedback.get("historical_attempt_id"),
                "step": "customer_email",
                "asked_questions": [],
            }

            reply = (
                "I'm sorry that didn't work. I'll arrange further "
                "assistance from our support team.\n\n"
                "Please provide your email address so we can send "
                "you updates about your support request."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                awaiting_email=True,
                conversation_status="collecting_customer_email",
            )

        # --------------------------------------------
        # C. CUSTOMER RESPONSE IS UNCLEAR
        # --------------------------------------------

        reply = (
            "Did the suggested solution resolve your issue?\n\n"
            "Please reply YES if it worked, or NO if you still need help."
        )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            awaiting_resolution_feedback=True,
            response_source="agent_approved_resolution",
            conversation_status="awaiting_resolution_feedback",
        )


    # ------------------------------------------------
    # STEP 2: HANDLE ONGOING TICKET INFORMATION COLLECTION
    # ------------------------------------------------

    pending_ticket = state.get("pending_ticket")
    current_step = (pending_ticket or {}).get("step", "additional_details")

    # An explicit request to raise a ticket is not consent to skip
    # investigation or summary review. Keep the customer in the current step.
    if (
        pending_ticket
        and is_explicit_immediate_ticket_request(user_message)
        and current_step in {
            "customer_email", "human_support_issue_details",
            "additional_details", "awaiting_summary_confirmation",
        }
    ):
        pending_ticket["human_support_requested"] = True
        if current_step == "awaiting_summary_confirmation":
            return _save_and_return(
                state, history, user_message,
                "I can arrange human support. Please review the summary above "
                "and reply YES if it is accurate, or NO if it needs corrections. "
                "I won't create the ticket until you confirm it.",
                ticket_created=False,
                awaiting_summary_confirmation=True,
                conversation_status="awaiting_summary_confirmation",
            )
        if not (
            pending_ticket.get("original_complaint")
            or pending_ticket.get("detail_messages")
            or pending_ticket.get("additional_details")
        ):
            reply = (
                "I can arrange human support. First, please describe the "
                "product and the actual problem you're experiencing."
            )
        else:
            reply = (
                "I can arrange human support. Before submitting anything, "
                "I need enough detail to prepare an accurate summary. "
                "What important detail about the problem have we not covered yet?"
            )
        return _save_and_return(
            state, history, user_message, reply,
            ticket_created=False,
            awaiting_additional_details=True,
            conversation_status="collecting_additional_details",
            response_source="human_support_request_requires_summary",
        )

    # --------------------------------------------
    # C. Confirm the issue summary
    # --------------------------------------------


    if pending_ticket and current_step == "collecting_custom_fields":
        field_key = pending_ticket.get("current_intake_field")
        field = next((item for item in _get_ticket_intake_fields(state.get("company_id"), pending_ticket.get("intent"), _ticket_intake_context(pending_ticket)) if item.get("key") == field_key), None)
        if not field and field_key != "__global_contact_fields__":
            pending_ticket.pop("current_intake_field", None)
            pending_ticket["step"] = "additional_details"
            return _finish_ticket_creation(state, history, user_message, session_id, pending_ticket)
        value = user_message.strip()
        normalized_question = re.sub(r"\s+", " ", value.casefold()).strip()
        asks_field_purpose = bool(re.search(
            r"\bwhy\b|\bwhat for\b|\bwhat is this for\b|"
            r"\bwhat is .* needed\b|\bdo i need to\b|\bis it necessary\b",
            normalized_question,
        ))
        if asks_field_purpose and field_key == "__global_contact_fields__":
            contact_labels = [
                str(item.get("label") or item.get("key") or "contact detail")
                for item in _missing_global_ticket_fields(
                    pending_ticket, state.get("company_id")
                )
            ]
            requested_contacts = " and ".join(contact_labels) or "your contact details"
            return _save_and_return(
                state, history, user_message,
                "We request " + requested_contacts.lower() +
                " so the support team has a way to follow up with you about this case. "
                "We only need the details configured for this support request. "
                "Could you please share " + requested_contacts.lower() + "?",
                ticket_created=False,
                awaiting_custom_field=True,
                required_fields=[
                    item.get("key") for item in _missing_global_ticket_fields(
                        pending_ticket, state.get("company_id")
                    )
                ],
                conversation_status="collecting_ticket_information",
                response_source="global_contact_field_explanation",
            )
        if asks_field_purpose:
            explanation = _explain_ticket_field_purpose(
                field, pending_ticket, conversation_history=history
            )
            return _save_and_return(
                state, history, user_message, explanation,
                ticket_created=False,
                awaiting_custom_field=True,
                required_field=field_key,
                conversation_status="collecting_ticket_information",
                response_source="configured_field_purpose_explanation",
            )

        # Global contact fields are requested together. Accept an email and
        # phone number from the same reply, regardless of their order.
        if field_key == "__global_contact_fields__":
            missing_fields = _missing_global_ticket_fields(
                pending_ticket, state.get("company_id")
            )
            email_match = re.search(
                r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
                value, re.IGNORECASE,
            )
            phone_match = re.search(
                r"(?<!\w)(?:\+\d{1,3}[\s-]?)?(?:\(?\d{2,5}\)?[\s-]?){2,5}\d{3,5}(?!\w)",
                value,
            )
            collected_any = False
            for contact_field in missing_fields:
                key = contact_field.get("key")
                kind = str(contact_field.get("type") or "").lower()
                label = str(contact_field.get("label") or "").lower()
                if kind == "email" or key == "email" or "email" in label:
                    candidate = email_match.group(0) if email_match else ""
                    if candidate and valid_email(candidate):
                        pending_ticket["customer_email"] = candidate
                        state["customer_email"] = candidate
                        collected_any = True
                elif kind == "phone" or "phone" in label or "mobile" in label:
                    candidate = phone_match.group(0).strip() if phone_match else ""
                    candidate = re.sub(r"[\s-]+", "", candidate)
                    if candidate and valid_phone(candidate):
                        pending_ticket.setdefault("custom_fields", {})[key] = candidate
                        collected_any = True
            still_missing = _missing_global_ticket_fields(
                pending_ticket, state.get("company_id")
            )
            if still_missing:
                if not collected_any:
                    return _save_and_return(
                        state, history, user_message,
                        "I couldn't identify the required contact details in that reply. "
                        "Could you please send your " + " and ".join(
                            str(item.get("label") or item.get("key"))
                            for item in still_missing
                        ) + "?",
                        ticket_created=False,
                        awaiting_custom_field=True,
                        required_fields=[item.get("key") for item in still_missing],
                        conversation_status="collecting_ticket_information",
                        response_source="combined_contact_fields_validation",
                    )
                return _ask_for_global_ticket_fields(
                    state, history, user_message, pending_ticket, still_missing
                )
            pending_ticket.pop("current_intake_field", None)
            pending_ticket.pop("intake_stage", None)
            category_field = _next_missing_ticket_field(
                pending_ticket, state.get("company_id"), include_optional=False
            )
            if category_field:
                pending_ticket["intake_stage"] = "initial_contact"
                return _ask_for_ticket_field(
                    state, history, user_message, pending_ticket, category_field
                )
            pending_ticket["step"] = "additional_details"
            initial_complaint = (
                pending_ticket.get("original_complaint") or ""
            ).strip()
            if initial_complaint:
                domain_result = _check_company_domain(
                    initial_complaint, history, state.get("company_id")
                )
                if domain_result.get("decision", "UNCERTAIN") == "OUT_OF_DOMAIN":
                    state.pop("pending_ticket", None)
                    return _save_and_return(
                        state, history, user_message,
                        _domain_rejection_message(state.get("company_id")),
                        ticket_created=False,
                        conversation_status="out_of_domain",
                        response_source="company_domain_validation",
                    )
                try:
                    intent_result, intervention_result = _classify_issue(initial_complaint)
                except Exception as exc:
                    print(f"Initial-contact complaint classification failed: {exc}")
                    return _save_and_return(
                        state, history, user_message,
                        "I couldn't assess the issue just now. Could you describe it once more?",
                        ticket_created=False,
                        conversation_status="complaint_validation_error",
                    )
                return _start_ticket_collection(
                    state, history, user_message, initial_complaint,
                    intent_result["intent"], intervention_result["intervention"],
                    intervention_result["confidence"],
                    _first_investigation_question(
                        initial_complaint,
                        conversation_history=history,
                        company_id=state.get("company_id"),
                    ),
                )
            pending_ticket["step"] = "additional_details"
            return _save_and_return(
                state, history, user_message,
                "Thank you. Could you tell me a little more about the issue?",
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="collecting_additional_details",
                response_source="contact_fields_collected",
            )

        is_contact_email_field = (
            field.get("type") == "email" or field_key == "email"
        )
        if is_contact_email_field and not valid_email(value):
            normalized_value = re.sub(r"\s+", " ", value.lower()).strip()
            looks_like_question = (
                "?" in value
                or bool(re.match(
                    r"^(?:do|does|did|can|could|would|what|which|who|where|when|why|how|is|are|am|tell me|show me)\b",
                    normalized_value,
                ))
            )
            is_side_question = (
                semantic_category in {"SMALL_TALK", "GENERAL_QUESTION", "PRODUCT_ENQUIRY"}
                or looks_like_question
            )
            is_issue_description = (
                semantic_category in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE"}
                or bool(re.search(
                    r"\b(not delivered|not shipped|not dispatched|not received|"
                    r"payment|refund|damaged|broken|not working|order problem|"
                    r"delivery problem|issue with my|problem with my)\b",
                    normalized_value,
                ))
            )
            if is_side_question:
                side_intent = (
                    "business_enquiry"
                    if semantic_category == "PRODUCT_ENQUIRY"
                    else "general_enquiry"
                )
                try:
                    side_reply = generate_llm_response(
                        customer_message=user_message,
                        intent=side_intent,
                        conversation_history=history,
                        company_id=state.get("company_id"),
                    )
                    side_reply = (side_reply or "").strip()
                    if not side_reply:
                        raise ValueError("Empty side-question response")
                except Exception as exc:
                    print(f"Initial-contact side-question response failed: {exc}")
                    side_reply = "I can help with that question. "
                question = (field.get("prompt") or "").strip() or (
                    f"Could you provide your {field.get('label', 'contact information')}?"
                )
                return _save_and_return(
                    state, history, user_message,
                    side_reply + "\n\nWhen you're ready, " + question[0].lower() + question[1:],
                    ticket_created=False,
                    awaiting_custom_field=True,
                    required_field=field_key,
                    conversation_status="collecting_ticket_information",
                    response_source="side_question_during_initial_contact",
                )
            if is_issue_description:
                generic_issue = normalized_value in {
                    "i have some issue", "i have somme issue", "i have an issue",
                    "i have a problem", "i have some problem", "some issue",
                    "some problem", "an issue", "a problem",
                }
                if not generic_issue:
                    if not pending_ticket.get("original_complaint"):
                        pending_ticket["original_complaint"] = value
                        pending_ticket["issue_summary"] = value
                    else:
                        pending_ticket.setdefault("detail_messages", []).append(value)
                        pending_ticket["additional_details"] = "\n".join(
                            pending_ticket["detail_messages"]
                        )
                question = (field.get("prompt") or "").strip() or (
                    f"Could you provide your {field.get('label', 'contact information')}?"
                )
                return _save_and_return(
                    state, history, user_message, question,
                    ticket_created=False,
                    awaiting_custom_field=True,
                    required_field=field_key,
                    conversation_status="collecting_ticket_information",
                    response_source="required_field_first_intake",
                )
        if value.lower() in {"skip", "skip this", "prefer not to say", "rather not say"}:
            if field.get("required", False):
                return _save_and_return(state, history, user_message, f"{field.get('label', 'This information')} is required to submit the ticket. Could you provide it?", ticket_created=False, awaiting_custom_field=True, conversation_status="collecting_ticket_information")
            pending_ticket.setdefault("skipped_intake_fields", []).append(field_key)
            pending_ticket.pop("current_intake_field", None)
            pending_ticket["step"] = "additional_details"
            return _finish_ticket_creation(state, history, user_message, session_id, pending_ticket)
        field_type = field.get("type", "text")
        if field_type == "email" or field_key == "email":
            if not valid_email(value):
                return _save_and_return(state, history, user_message, "That doesn't look like a valid email address. Could you check it and send it again?", ticket_created=False, awaiting_custom_field=True, conversation_status="collecting_ticket_information")
            pending_ticket["customer_email"] = value
            state["customer_email"] = value
        elif field_type == "phone":
            if not valid_phone(value):
                return _save_and_return(
                    state, history, user_message,
                    "That doesn't look like a valid phone number. Please resend it in international format, including + and your country code (for example, +919876543210).",
                    ticket_created=False, awaiting_custom_field=True,
                    conversation_status="collecting_ticket_information",
                )
            pending_ticket.setdefault("custom_fields", {})[field_key] = value
        elif field_type == "select":
            options = [str(option).strip().lower() for option in field.get("options", [])]
            if value.lower() not in options:
                return _save_and_return(state, history, user_message, "Please choose one of these options: " + ", ".join(str(option) for option in field.get("options", [])), ticket_created=False, awaiting_custom_field=True, conversation_status="collecting_ticket_information")
            pending_ticket.setdefault("custom_fields", {})[field_key] = value
        else:
            pending_ticket.setdefault("custom_fields", {})[field_key] = value
        pending_ticket.pop("current_intake_field", None)
        if pending_ticket.get("intake_stage") == "investigation":
            pending_ticket.pop("intake_stage", None)
            pending_ticket["step"] = "additional_details"
            followup = _first_investigation_question(
                _ticket_intake_context(pending_ticket),
                conversation_history=history,
                company_id=state.get("company_id"),
            )
            asked = pending_ticket.setdefault("asked_questions", [])
            normalized_followup = " ".join(followup.casefold().split())
            if not any(
                " ".join(str(question).casefold().split()) == normalized_followup
                for question in asked
            ):
                asked.append(followup)
            return _save_and_return(
                state, history, user_message, followup,
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="collecting_additional_details",
                response_source="ticket_investigation_resumed_after_required_field",
            )
        if pending_ticket.get("intake_stage") == "initial_contact":
            next_global_field = _next_missing_global_ticket_field(
                pending_ticket, state.get("company_id")
            )
            if next_global_field:
                return _ask_for_ticket_field(
                    state, history, user_message, pending_ticket, next_global_field
                )
            pending_ticket.pop("intake_stage", None)
            pending_ticket["step"] = "additional_details"
            initial_complaint = (
                pending_ticket.get("original_complaint") or ""
            ).strip()
            if initial_complaint:
                domain_result = _check_company_domain(
                    initial_complaint, history, state.get("company_id")
                )
                domain_decision = domain_result.get("decision", "UNCERTAIN")
                print("INITIAL-CONTACT COMPLAINT DOMAIN DECISION:", domain_decision)
                if domain_decision == "OUT_OF_DOMAIN":
                    state.pop("pending_ticket", None)
                    return _save_and_return(
                        state, history, user_message, _domain_rejection_message(state.get("company_id")),
                        ticket_created=False,
                        conversation_status="out_of_domain",
                        response_source="company_domain_validation",
                    )
                try:
                    intent_result, intervention_result = _classify_issue(
                        initial_complaint
                    )
                except Exception as exc:
                    print(f"Initial-contact complaint classification failed: {exc}")
                    return _save_and_return(
                        state, history, user_message,
                        "I couldn't assess the issue just now. Could you describe it once more?",
                        ticket_created=False,
                        conversation_status="complaint_validation_error",
                    )
                state["last_customer_complaint"] = initial_complaint
                state["last_customer_intent"] = intent_result["intent"]
                state["last_intervention"] = intervention_result["intervention"]
                state["last_intervention_confidence"] = intervention_result["confidence"]
                return _start_ticket_collection(
                    state, history, user_message, initial_complaint,
                    intent_result["intent"], intervention_result["intervention"],
                    intervention_result["confidence"],
                    _first_investigation_question(
                        initial_complaint,
                        conversation_history=history,
                        company_id=state.get("company_id"),
                    ),
                )
            pending_ticket["step"] = "human_support_issue_details"
            return _save_and_return(
                state, history, user_message,
                "What issue are you experiencing with the product, order, or service? "
                "Please describe what you noticed and when it started.",
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="collecting_support_issue",
                response_source="ticket_information_collection",
            )
        pending_ticket["step"] = "additional_details"
        return _finish_ticket_creation(state, history, user_message, session_id, pending_ticket)

    if pending_ticket and current_step == "awaiting_anything_else":
        choice = re.sub(r"\s+", " ", user_message.strip().lower()).strip(" .,!?")
        no_more_details = choice in {
            "no", "n", "nope", "nothing else", "nothing more",
            "that's all", "that is all", "no that's all", "no, that's all",
            "nothing", "nothing to add", "no additional details",
            "that's it", "that is it", "all good",
        }
        affirmative_only = choice in {"yes", "y", "yes please", "sure", "of course"}
        if affirmative_only:
            return _save_and_return(
                state, history, user_message,
                "Of course. What else would you like our support team to know?",
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="checking_for_additional_information",
                response_source="ticket_anything_else_followup",
            )
        if not no_more_details:
            # Preserve the customer's final addition rather than discarding it
            # or asking them to repeat the original complaint.
            pending_ticket.setdefault("detail_messages", []).append(
                user_message.strip()
            )
            pending_ticket["additional_details"] = "\n".join(
                pending_ticket["detail_messages"]
            )
            current_summary = (
                pending_ticket.get("issue_summary")
                or pending_ticket.get("original_complaint")
                or ""
            ).strip()
            pending_ticket["issue_summary"] = (
                current_summary + "\nAdditional information: "
                + user_message.strip()
            ).strip()
        summary = (
            pending_ticket.get("issue_summary")
            or pending_ticket.get("original_complaint")
            or ""
        ).strip()
        pending_ticket["issue_summary"] = summary
        pending_ticket["step"] = "awaiting_summary_confirmation"
        return _save_and_return(
            state, history, user_message,
            "Thank you. Here is the summary of your support issue:\n\n"
            + summary
            + "\n\nIs this summary accurate? Please reply YES to confirm "
            "or NO if you would like to make corrections.",
            ticket_created=False,
            awaiting_summary_confirmation=True,
            issue_summary=summary,
            conversation_status="awaiting_summary_confirmation",
            response_source="ticket_summary_review",
        )

    if current_step == "awaiting_summary_confirmation":
        choice = user_message.strip().lower()
        choice = choice.strip(" .,!")

        positive_choices = {
            "yes", "y", "yes confirm", "confirm",
            "correct", "looks good", "that's correct",
            "that is correct", "accurate",
        }

        negative_choices = {
            "no", "n", "nope", "incorrect",
            "not correct", "make corrections",
            "needs correction",
        }

        if choice in positive_choices:
            pending_ticket["summary_confirmed"] = True

            # Use the complete, customer-confirmed issue summary
            complaint = (
                pending_ticket.get("issue_summary")
                or pending_ticket.get("original_complaint")
                or ""
            ).strip()

            intent = pending_ticket.get("intent")
            intervention = pending_ticket.get("intervention")
            intervention_confidence = pending_ticket.get(
                "intervention_confidence"
            )

            # Honour an explicit human handoff instead of diverting
            # the customer into an automated historical-solution suggestion.
            approved_match = None
            if not pending_ticket.get("human_support_requested"):
                try:
                    from services.mcp_client_service import (
                        search_solved_tickets_via_mcp,
                    )

                    approved_match = search_solved_tickets_via_mcp(
                        user_message=complaint,
                        intent=intent,
                        company_id=state.get("company_id"),
                        chatbot_id=state.get("chatbot_id"),
                    )

                    if approved_match and not approved_match.get("found"):
                        approved_match = None

                except Exception as exc:
                    print(f"MCP approved solution retrieval failed: {exc}")
                    approved_match = None
            # If a suitable solution exists, offer it naturally
            if approved_match:

                reply = (
                    "Thanks for clarifying. You can try this:\n\n"
                    f"{approved_match['solution']}\n\n"
                    "Did this resolve the issue? Reply YES or NO."
                )

                # Create a permanent record of this retrieval attempt.
                attempt_id = _create_historical_solution_attempt(
                    state=state,
                    complaint=complaint,
                    matched_ticket=approved_match,
                    response_delivered=reply,
                )

                state["awaiting_resolution_feedback"] = {
                    "complaint": complaint,
                    "intent": intent,
                    "intervention": intervention,
                    "intervention_confidence": intervention_confidence,
                    "matched_ticket": approved_match,
                    "historical_attempt_id": attempt_id,
                }

                state.pop("pending_ticket", None)

                return _save_and_return(
                    state,
                    history,
                    user_message,
                    reply,
                    ticket_created=False,
                    awaiting_resolution_feedback=True,
                    conversation_status="awaiting_resolution_feedback",
                )               

            # Reuse the email collected before complaint validation.
            saved_email = (
                pending_ticket.get("customer_email")
                or state.get("customer_email")
            )
            if saved_email and valid_email(saved_email):
                pending_ticket["customer_email"] = saved_email
                return _finish_ticket_creation(
                    state, history, user_message, session_id, pending_ticket
                )

            return _finish_ticket_creation(
                state, history, user_message, session_id, pending_ticket
            )

        if choice in negative_choices:
            pending_ticket.pop("summary_confirmed", None)
            pending_ticket["step"] = "additional_details"

            reply = (
                "Of course. Please tell me what needs to be corrected "
                "or added to the summary."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="collecting_additional_details",
            )

        reply = (
            "Please reply YES to confirm the summary, "
            "or NO if you would like to correct it."
        )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            awaiting_summary_confirmation=True,
            conversation_status="awaiting_summary_confirmation",
        )



    # Do not let repeated human-support requests become issue details.
    # This state is reached only after the customer has supplied an email
    # but has not yet described the actual problem.
    if pending_ticket and current_step == "human_support_issue_details":
        if semantic_human_request:
            pending_ticket["human_support_requested"] = True
            state["human_support_issue_pending"] = True
            escalation_count = int(state.get("human_escalation_count", 0) or 0) + 1
            state["human_escalation_count"] = escalation_count

            email = pending_ticket.get("customer_email") or state.get("customer_email")
            if _ticket_email_required(state.get("company_id"), pending_ticket.get("intent"), _ticket_intake_context(pending_ticket)) and (not email or not valid_email(email)):
                pending_ticket["step"] = "customer_email"
                state["human_escalation_count"] = min(escalation_count, 2)
                return _save_and_return(
                    state, history, user_message,
                    "Of course. What email address should our support team use to contact you?",
                    ticket_created=False,
                    awaiting_email=True,
                    conversation_status="collecting_customer_email",
                )

            pending_ticket["customer_email"] = email
            state["customer_email"] = email

            if escalation_count >= 3:
                # Mark the handoff as human-only, but keep the normal issue
                # investigation and explicit summary confirmation safeguards.
                pending_ticket["human_support_requested"] = True
                pending_ticket["intervention"] = "HUMAN_ONLY"
                pending_ticket["intervention_confidence"] = 1.0
                state["human_escalation_triggered"] = True
                reply = (
                    "I understand that you want a member of our team to help. "
                    "I'll prepare this for human support. First, what happened "
                    "with the product or service, and what would you like the "
                    "team to help resolve?"
                )
            elif escalation_count == 2:
                reply = (
                    "I can help arrange human support. To make sure the right "
                    "person can assist, could you describe the problem you're "
                    "experiencing?"
                )
            else:
                reply = (
                    "Of course. What happened with the product, order, or "
                    "service? I'll use that to prepare the support request."
                )
            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="collecting_support_issue",
            )

        if semantic_category not in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE"}:
            reply = (
                "I'd be happy to help arrange support. Could you tell me "
                "a little about the problem you're experiencing?"
            )
            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="collecting_support_issue",
            )

        complaint = user_message.strip()
        domain_result = _check_company_domain(
            complaint, history, state.get("company_id")
        )
        domain_decision = domain_result.get("decision", "UNCERTAIN")
        print("HUMAN SUPPORT ISSUE DOMAIN DECISION:", domain_decision)

        if domain_decision == "OUT_OF_DOMAIN":
            state.pop("pending_ticket", None)
            return _save_and_return(
                state, history, user_message, _domain_rejection_message(state.get("company_id")),
                ticket_created=False,
                conversation_status="out_of_domain",
                response_source="company_domain_validation",
            )

        if domain_decision == "UNCERTAIN":
            return _save_and_return(
                state, history, user_message,
                "I can arrange human support. Please explain how this issue relates to this company's products or services.",
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="domain_clarification_required",
            )

        try:
            intent_result, intervention_result = _classify_issue(complaint)
        except Exception as exc:
            print(f"Human-support issue classification failed: {exc}")
            return _save_and_return(
                state, history, user_message,
                "I couldn't assess the issue just now. Please try again.",
                ticket_created=False,
                conversation_status="complaint_validation_error",
            )

        state["last_customer_complaint"] = complaint
        state["last_customer_intent"] = intent_result["intent"]
        state["last_intervention"] = intervention_result["intervention"]
        state["last_intervention_confidence"] = intervention_result["confidence"]
        pending_ticket["human_support_requested"] = True

        return _start_ticket_collection(
            state, history, user_message, complaint,
            intent_result["intent"],
            intervention_result["intervention"],
            intervention_result["confidence"],
            _first_investigation_question(
                complaint,
                conversation_history=history,
                company_id=state.get("company_id"),
            ),
        )

    # Email collection is handled by its dedicated handler below. Only
    # active investigation steps should enter the ticket interpretation engine.
    if pending_ticket and current_step not in {"customer_email", "awaiting_ticket_direction"}:

        if current_step == "awaiting_new_issue_confirmation":
            choice = user_message.strip().lower().strip(" .,!?")
            if choice in {"yes", "y", "separate", "separate issue", "yes separate"}:
                candidate = pending_ticket.get("new_issue_candidate", "").strip()
                result = _check_company_domain(candidate, history, state.get("company_id"))
                decision = result.get("decision", "UNCERTAIN")

                if decision == "OUT_OF_DOMAIN":
                    pending_ticket.pop("new_issue_candidate", None)
                    pending_ticket["step"] = "additional_details"
                    return _save_and_return(
                        state, history, user_message,
                        _domain_rejection_message(state.get("company_id")) + "\n\nYour original issue is unchanged.",
                        ticket_created=False,
                        conversation_status="new_issue_out_of_domain",
                    )

                if decision == "UNCERTAIN":
                    pending_ticket["step"] = "awaiting_new_issue_domain_explanation"
                    return _save_and_return(
                        state, history, user_message,
                        "Please explain how this separate problem relates to this company's products or services.",
                        ticket_created=False,
                        conversation_status="new_issue_domain_clarification",
                    )

                state["queued_separate_issue"] = candidate
                pending_ticket.pop("new_issue_candidate", None)
                pending_ticket["step"] = "additional_details"
                return _save_and_return(
                    state, history, user_message,
                    "Understood. I'll keep it separate. Let's finish your current issue first.",
                    ticket_created=False,
                    separate_issue_queued=True,
                    conversation_status="separate_issue_queued",
                )

            if choice in {"no", "n", "nope", "not separate"}:
                pending_ticket.pop("new_issue_candidate", None)
                pending_ticket["step"] = "additional_details"
                return _save_and_return(
                    state, history, user_message,
                    "Okay. I won't add it as a separate issue. Your original complaint remains unchanged.",
                    ticket_created=False,
                    conversation_status="new_issue_declined",
                )

            return _save_and_return(
                state, history, user_message,
                "Please answer YES or NO. Is this a separate issue related to this company's products or services?",
                ticket_created=False,
                awaiting_new_issue_confirmation=True,
                conversation_status="clarifying_new_issue",
            )

        if current_step == "awaiting_new_issue_domain_explanation":
            candidate = pending_ticket.get("new_issue_candidate", "").strip()
            result = _check_company_domain(
                candidate + "\nCustomer explanation: " + user_message.strip(),
                history, state.get("company_id")
            )
            decision = result.get("decision", "UNCERTAIN")

            if decision == "IN_DOMAIN":
                state["queued_separate_issue"] = candidate
                pending_ticket.pop("new_issue_candidate", None)
                pending_ticket["step"] = "additional_details"
                return _save_and_return(
                    state, history, user_message,
                    "Thanks. I'll keep this as a separate support request. Let's finish your current issue first.",
                    ticket_created=False,
                    separate_issue_queued=True,
                    conversation_status="separate_issue_queued",
                )

            if decision == "OUT_OF_DOMAIN":
                pending_ticket.pop("new_issue_candidate", None)
                pending_ticket["step"] = "additional_details"
                return _save_and_return(
                    state, history, user_message,
                    _domain_rejection_message(state.get("company_id")) + "\n\nYour original issue is unchanged.",
                    ticket_created=False,
                    conversation_status="new_issue_out_of_domain",
                )

            return _save_and_return(
                state, history, user_message,
                "I still couldn't confirm the connection. Please explain which company product or service this concerns.",
                ticket_created=False,
                conversation_status="new_issue_domain_clarification",
            )

        # Ensure older pending conversations have the new fields.
        pending_ticket.setdefault("additional_details", "")
        pending_ticket.setdefault("detail_messages", [])
        pending_ticket.setdefault("asked_questions", [])
        pending_ticket.setdefault(
            "issue_summary",
            pending_ticket.get("original_complaint") or "",
        )

        # If the previous assistant turn explicitly requested an order
        # identifier, treat the customer's next identifier-like reply as
        # that field. Do not send an order number through intent/domain
        # classification: it is an answer to the pending question, not a
        # new complaint or a new conversation.
        last_assistant_for_order_id = next(
            (
                str(item.get("content") or "")
                for item in reversed(history)
                if item.get("role") == "assistant"
            ),
            "",
        )
        order_id_was_requested = bool(re.search(
            r"\b(order\s*(?:id|number|no\.?|reference)|"
            r"share your order|provide your order)\b",
            last_assistant_for_order_id,
            re.IGNORECASE,
        ))
        normalized_order_id = user_message.strip()
        looks_like_order_id = bool(re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_/-]{4,49}",
            normalized_order_id,
        )) and bool(re.search(r"\d", normalized_order_id))
        if (
            current_step == "additional_details"
            and order_id_was_requested
            and looks_like_order_id
        ):
            custom_fields = pending_ticket.setdefault("custom_fields", {})
            custom_fields["order_number"] = normalized_order_id
            custom_fields["order_id"] = normalized_order_id
            pending_ticket["order_number"] = normalized_order_id
            pending_ticket["detail_messages"].append(
                "Order number: " + normalized_order_id
            )
            pending_ticket["additional_details"] = "\n".join(
                pending_ticket["detail_messages"]
            )
            pending_ticket["last_collected_field"] = "order_number"
            next_prompt = _first_investigation_question(
                _ticket_intake_context(pending_ticket),
                conversation_history=history,
                company_id=state.get("company_id"),
            )
            return _save_and_return(
                state, history, user_message, next_prompt,
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="collecting_additional_details",
                response_source="ticket_order_identifier_collected",
            )

        # Count explicit requests for a human while gathering ticket details.
        # The third request triggers ticket creation instead of another loop.
        if current_step == "additional_details" and semantic_human_request:
            pending_ticket["human_support_requested"] = True
            escalation_count = int(state.get("human_escalation_count", 0) or 0) + 1
            state["human_escalation_count"] = escalation_count
            state["human_support_issue_pending"] = True

            email = pending_ticket.get("customer_email") or state.get("customer_email")
            if _ticket_email_required(state.get("company_id"), pending_ticket.get("intent"), _ticket_intake_context(pending_ticket)) and (not email or not valid_email(email)):
                pending_ticket["step"] = "customer_email"
                state["human_escalation_count"] = min(escalation_count, 2)
                return _save_and_return(
                    state, history, user_message,
                    "I understand you'd like a human agent. Please provide your email address so the support team can contact you.",
                    ticket_created=False,
                    awaiting_email=True,
                    conversation_status="collecting_customer_email",
                )

            pending_ticket["customer_email"] = email
            state["customer_email"] = email

            if escalation_count >= 3:
                # The third explicit request confirms the customer's preference
                # for human support. Keep the issue open for investigation and
                # summary confirmation; do not reveal the internal threshold.
                pending_ticket["human_support_requested"] = True
                pending_ticket["intervention"] = "HUMAN_ONLY"
                pending_ticket["intervention_confidence"] = 1.0
                state["human_escalation_triggered"] = True
                try:
                    handoff_question = generate_llm_response(
                        customer_message=user_message,
                        intent="customer_issue",
                        context=(
                            "The customer has explicitly reiterated that they "
                            "want human support. Confirm that the request will "
                            "be prepared for the human support team. Then ask "
                            "exactly ONE new, specific diagnostic question that "
                            "will help the team investigate the existing issue. "
                            "Use the original complaint, collected details, and "
                            "questions already asked. Do not repeat any earlier "
                            "question, do not ask the customer to explain the "
                            "whole issue again, and do not mention counts or "
                            "internal escalation rules. Do not claim a ticket "
                            "has already been created.\n"
                            f"Original complaint: {pending_ticket.get('original_complaint', '')}\n"
                            f"Collected details: {pending_ticket.get('additional_details', '')}\n"
                            f"Questions already asked: {pending_ticket.get('asked_questions', [])}"
                        ),
                        conversation_history=history,
                        company_id=state.get("company_id"),
                        knowledge_type="ticket",
                    )
                    reply = (handoff_question or "").strip()
                    if not reply or "?" not in reply:
                        raise ValueError("No useful diagnostic question returned")
                except Exception as exc:
                    print(f"Human handoff follow-up generation failed: {exc}")
                    reply = (
                        "I'll prepare this for our human support team. "
                        "What did you notice immediately before the problem "
                        "started, and has anything changed since then?"
                    )
                pending_ticket.setdefault("asked_questions", []).append(reply)
            elif escalation_count == 2:
                reply = (
                    "I can help arrange that. What is the main difficulty "
                    "you're experiencing with the product or service?"
                )
            else:
                reply = (
                    "Of course. I can help prepare a request for our support "
                    "team. What happened with the product or service?"
                )
            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                awaiting_additional_details=True,
                human_escalation_count=escalation_count,
                conversation_status="collecting_additional_details",
            )

        # A request for help or the phrase "I have a problem" is not
        # the complaint itself. Ask for the actual event first; do not run
        # domain validation or request contact details against a vague phrase.
        if (
            not pending_ticket.get("original_complaint")
            and not pending_ticket.get("detail_messages")
            and not pending_ticket.get("additional_details")
        ):
            normalized_opening = re.sub(r"\s+", " ", user_message.lower()).strip(" .,!?")
            vague_openings = {
                "i have a problem", "i have some problem", "i have a few problems",
                "i have some problems", "i have an issue", "i have some issues",
                "i need help", "i need some help", "i need assistance",
                "i have trouble", "there is a problem", "there is an issue",
            }
            if normalized_opening in vague_openings or len(normalized_opening.split()) <= 4:
                return _save_and_return(
                    state, history, user_message,
                    "I'm happy to help. What exactly happened with the product, order, or service?",
                    ticket_created=False,
                    awaiting_issue_details=True,
                    conversation_status="clarifying_support_issue",
                    response_source="vague_issue_clarification",
                )

            pending_ticket["original_complaint"] = user_message
            pending_ticket["issue_summary"] = user_message

        pending_conflicts = pending_ticket.get(
            "pending_contradictions", []
        )

        try:
            interpretation = interpret_ticket_message(
                customer_message=user_message,
                pending_ticket=pending_ticket,
                conversation_history=history[-10:],
                company_config=_get_active_company_config(state.get("company_id")),
            )
        except Exception as exc:
            print(f"Ticket message interpretation failed: {exc}")
            interpretation = {
                "action": "UNCERTAIN",
                "confidence": 0.0,
                "relevant_details": "",
                "issue_summary": "",
                "needs_clarification": True,
                "clarification_question": (
                    "Could you clarify how this message relates "
                    "to the support issue?"
                ),
            }
       

        # Validate the interpreted issue details before continuing the
        # investigation. Skip NEW_ISSUE so the separate-issue workflow can
        # validate it independently without discarding the active ticket.
        if (
            current_step == "additional_details"
            and semantic_category in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE"}
            and interpretation.get("action") != "NEW_ISSUE"
            and interpretation.get("action") not in {
                "GREETING", "SIDE_QUESTION", "PAUSE", "CANCEL"
            }
        ):
            domain_parts = [
                str(pending_ticket.get("original_complaint") or "").strip(),
                str(pending_ticket.get("additional_details") or "").strip(),
                user_message.strip(),
            ]
            domain_text = "\n".join(part for part in domain_parts if part)
            domain_result = _check_company_domain(
                domain_text, history, state.get("company_id")
            )
            domain_decision = domain_result.get("decision", "UNCERTAIN")
            print(
                "ONGOING TICKET DOMAIN VALIDATION:",
                domain_decision,
                domain_result.get("reason", ""),
            )

            if domain_decision == "OUT_OF_DOMAIN":
                state.pop("pending_ticket", None)
                state.pop("human_support_issue_pending", None)
                state.pop("human_escalation_count", None)
                state["issue_messages"] = []
                state["last_customer_complaint"] = ""
                return _save_and_return(
                    state, history, user_message, _domain_rejection_message(state.get("company_id")),
                    ticket_created=False,
                    conversation_status="out_of_domain",
                    response_source="company_domain_validation",
                )

            if domain_decision == "UNCERTAIN":
                return _save_and_return(
                    state, history, user_message,
                    _company_scope_clarification_question(
                        domain_text,
                        conversation_history=history,
                        company_id=state.get("company_id"),
                    ),
                    ticket_created=False,
                    awaiting_additional_details=True,
                    conversation_status="domain_clarification_required",
                    response_source="company_domain_validation",
                )

        print(
            "TICKET INVESTIGATION RESULT:",
            {
                "message": user_message,
                "pending_step": pending_ticket.get("step"),
                "original_complaint": pending_ticket.get("original_complaint"),
                "action": interpretation.get("action"),
                "confidence": interpretation.get("confidence"),
                "next_question": interpretation.get("next_question"),
                "clarification_question": interpretation.get("clarification_question"),
            }
        )

        # Do not silently advance an investigation when the reasoning model
        # failed. Keep the pending ticket and transcript intact, and tell the
        # customer that processing is temporarily unavailable. A later turn
        # can retry the LLM analysis; no canned diagnostic question is invented.
        if interpretation.get("llm_unavailable") is True:
            return _save_and_return(
                state,
                history,
                user_message,
                (
                    "I'm having a temporary technical issue processing your "
                    "message. Your support request is still open. Please try "
                    "sending that message again shortly."
                ),
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="support_investigation_temporarily_unavailable",
                response_source="llm_investigation_unavailable",
            )

        # A customer may resolve an order contradiction by confirming that
        # no purchase was made. This is a pre-purchase enquiry, not a
        # delivery complaint: close the pending intake before any summary,
        # confirmation, or ticket-creation path can run.
        normalized_clarification = re.sub(
            r"\s+", " ", user_message.lower()
        ).strip(" .,!?")
        denial_prefix = bool(re.search(
            r"\b(?:i\s+)?(?:haven't|have not|didn't|did not|never)\b",
            normalized_clarification,
        ))
        purchase_terms = {
            "placed", "place", "made", "make", "ordered", "order",
            "bought", "buy", "purchased", "purchase",
        }
        clarification_words = re.findall(
            r"[a-z]+", normalized_clarification
        )
        # Customers frequently misspell "ordered" (for example,
        # "oreded"). Treat a close spelling after an explicit negative
        # as the same correction instead of leaving the old complaint
        # eligible for timeout submission.
        from difflib import SequenceMatcher
        fuzzy_purchase_verb = any(
            SequenceMatcher(None, word, term).ratio() >= 0.78
            for word in clarification_words
            for term in purchase_terms
        )
        no_purchase_confirmed = denial_prefix and fuzzy_purchase_verb
        earlier_order_fulfilment_claim = bool(re.search(
            r"\b(order|delivery|shipment)\b.{0,120}\b("
            r"not received|never received|haven't received|have not received|"
            r"not shipped|hasn't shipped|has not shipped|hasnt shipped|"
            r"hasn't been shipped|has not been shipped|hasnt been shipped|"
            r"not dispatched|hasn't dispatched|has not dispatched|hasnt dispatched|"
            r"hasn't arrived|has not arrived|hasnt arrived|not arrived|still waiting"
            r")\b|"
            r"\b(not received|never received|haven't received|have not received|"
            r"not shipped|hasn't shipped|has not shipped|hasnt shipped|"
            r"hasn't been shipped|has not been shipped|hasnt been shipped|"
            r"not dispatched|hasn't dispatched|has not dispatched|hasnt dispatched|"
            r"hasn't arrived|has not arrived|hasnt arrived|not arrived|still waiting"
            r").{0,120}\b(order|delivery|shipment)\b",
            str(pending_ticket.get("original_complaint") or ""),
            re.IGNORECASE,
        ))
        if pending_conflicts and no_purchase_confirmed and earlier_order_fulfilment_claim:
            print(
                "CONTRADICTION RESOLVED: customer confirms no order was placed; "
                "closing delivery ticket intake without creating a ticket."
            )
            state.pop("pending_ticket", None)
            state["issue_messages"] = []
            state["last_customer_complaint"] = ""
            state["human_support_issue_pending"] = False
            state["human_escalation_count"] = 0
            try:
                pre_purchase_reply = generate_llm_response(
                    customer_message=user_message,
                    intent="business_enquiry",
                    context=(
                        "The customer has clarified that they have NOT placed "
                        "an order. Their earlier delivery complaint is no longer "
                        "an active ticket request. Treat this as a pre-purchase "
                        "business/product enquiry. Answer the customer's actual "
                        "question naturally using the company's General Knowledge "
                        "Base and configuration. Do not create or mention a ticket. "
                        "Do not assume which product they want; ask what they are "
                        "interested in only if that is useful."
                    ),
                    conversation_history=history,
                    company_id=state.get("company_id"),
                    knowledge_type="general",
                )
                pre_purchase_reply = (pre_purchase_reply or "").strip()
                if not pre_purchase_reply:
                    raise ValueError("Empty pre-purchase response")
            except Exception as exc:
                print(f"Pre-purchase response generation failed: {exc}")
                pre_purchase_reply = (
                    "Understood—you haven't placed an order yet, so I won't "
                    "treat this as a delivery issue or create a support ticket. "
                    "Are you looking for information about a product before buying?"
                )
            return _save_and_return(
                state,
                history,
                user_message,
                pre_purchase_reply,
                ticket_created=False,
                awaiting_additional_details=False,
                conversation_status="pre_purchase_enquiry",
                response_source="resolved_order_contradiction",
            )

        # Resolve an outstanding contradiction before normal processing.
        if pending_conflicts:
            resolution_confidence = interpretation.get(
                "confidence", 0.0
            )

            resolved = (
                interpretation.get("resolves_pending_contradiction")
                is True
                and resolution_confidence >= 0.75
                and not interpretation.get("needs_clarification", False)
                and not interpretation.get("contradictions", [])
            )
            corrections = interpretation.get("corrections", [])
            clarification = (
                interpretation.get("clarification_question") or ""
            ).strip()

            if not resolved:
                if not clarification:
                    clarification = (
                        "I still need to clarify one detail before "
                        "continuing. Could you specify which information "
                        "is correct?"
                    )

                return _save_and_return(
                    state,
                    history,
                    user_message,
                    clarification,
                    ticket_created=False,
                    awaiting_additional_details=True,
                    conversation_status="clarifying_contradiction",
                )

            # The customer has clarified the conflicting information.
            pending_ticket.pop("pending_contradictions", None)
            pending_ticket.pop("pending_correction", None)

            corrected_summary = (
                interpretation.get("issue_summary") or ""
            ).strip()

            if corrected_summary:
                pending_ticket["issue_summary"] = corrected_summary

            # Store only the corrected fact as an additional detail,
            # not the entire issue summary.
            corrected_detail = (
                interpretation.get("relevant_details") or ""
            ).strip()

            if corrections:
                corrected_detail = "; ".join(
                    item.strip()
                    for item in corrections
                    if isinstance(item, str) and item.strip()
                ) or corrected_detail

            if not corrected_detail:
                corrected_detail = user_message.strip()

            interpretation["relevant_details"] = corrected_detail

        action = interpretation.get("action", "UNCERTAIN")
        confidence = interpretation.get("confidence", 0.0)

        # Contextual recovery: if the investigation model fails to classify
        # a substantive reply immediately after the bot asked the customer
        # to describe/explain the active issue, preserve it as a new detail.
        # This is conversation-state based, not a domain keyword classifier.
        if (
            action == "UNCERTAIN"
            and pending_ticket.get("original_complaint")
            and user_message.strip()
            and history
        ):
            last_assistant_message = next(
                (
                    str(item.get("content") or "")
                    for item in reversed(history)
                    if item.get("role") == "assistant"
                ),
                "",
            ).casefold()
            detail_request_patterns = (
                r"\b(describe|explain|tell me|share|elaborate)\b.{0,100}\b(problem|issue|happened|experiencing|details|help)\b",
                r"\bwhat happened\b",
                r"\bmore about (the )?(problem|issue)\b",
            )
            was_asked_for_issue_details = any(
                re.search(pattern, last_assistant_message)
                for pattern in detail_request_patterns
            )
            is_short_social_or_control_message = bool(re.fullmatch(
                r"\s*(hi|hello|hey|thanks|thank you|okay|ok|cancel|stop|pause|yes|no)\s*[.!?]*\s*",
                user_message,
                re.IGNORECASE,
            ))
            if was_asked_for_issue_details and not is_short_social_or_control_message:
                action = "ADD_DETAIL"
                confidence = max(float(confidence or 0.0), 0.70)
                interpretation["action"] = action
                interpretation["confidence"] = confidence
                interpretation["relevant_details"] = user_message.strip()
                interpretation["issue_summary"] = (
                    pending_ticket.get("issue_summary")
                    or _ticket_intake_context(pending_ticket)
                )
                interpretation["needs_clarification"] = False
                interpretation["clarification_question"] = ""
                interpretation["information_complete"] = False
                # Let the response model choose the next question from the
                # complete case context; do not inject a generic diagnostic prompt.
                interpretation["next_question"] = ""
                print(
                    "TICKET DETAIL RECOVERY: accepted substantive reply "
                    "to an explicit issue-description question."
                )

        # The investigation model owns semantic interpretation and follow-up planning.
        # Keep deterministic code limited to workflow safety and state integrity.

        # A semantic correction may need clarification even when the model
        # does not populate a contradiction list. Keep the active ticket state
        # and ask the clarification instead of treating the message as a new
        # detail or falling through to generic chat.
        if (
            interpretation.get("needs_clarification") is True
            and action not in {"GREETING", "SIDE_QUESTION", "UNRELATED", "PAUSE", "CANCEL"}
        ):
            clarification = (
                interpretation.get("clarification_question") or ""
            ).strip()
            if not clarification:
                clarification = (
                    "I want to make sure I understood correctly. "
                    "Could you clarify which of those details is correct?"
                )

            detected_conflicts = interpretation.get("contradictions") or [
                "The latest message may correct or conflict with an earlier detail."
            ]
            pending_ticket["pending_contradictions"] = detected_conflicts
            pending_ticket["pending_correction"] = (
                interpretation.get("relevant_details") or user_message
            ).strip()

            return _save_and_return(
                state,
                history,
                user_message,
                clarification,
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="clarifying_contradiction",
            )

        if action == "ADD_DETAIL":
            relevant_detail = (
                interpretation.get("relevant_details") or ""
            ).strip()

            # A statement that the customer has already explained the issue is
            # not a new fact. Keep the case open and ask for one useful detail.
            repeated_explanation = bool(re.search(
                r"\b(i\s+)?(already\s+)?(told|said|explained)\s+(you|u)\b"
                r"|\b(i\s+)?(have|already)\s+(told|explained)\s+you\b"
                r"|\byou\s+already\s+(know|have\s+that)\b",
                user_message,
                re.IGNORECASE,
            ))
            if repeated_explanation:
                follow_up = (
                    interpretation.get("next_question")
                    or interpretation.get("clarification_question")
                    or ""
                ).strip()
                if not follow_up or follow_up.casefold() in {
                    "could you briefly explain what happened?",
                    "could you tell me more?",
                    "please provide more details.",
                }:
                    follow_up = (
                        "I understand, and you don't need to repeat the same explanation. "
                        "What is one important detail that would help us verify the issue "
                        "—for example, what was shown on your order confirmation?"
                    )
                return _save_and_return(
                    state, history, user_message, follow_up,
                    ticket_created=False,
                    awaiting_additional_details=True,
                    conversation_status="collecting_additional_details",
                    response_source="ticket_investigation",
                )

            contradictions = interpretation.get(
                "contradictions", []
            )
            corrections = interpretation.get("corrections", [])
            missing_information = interpretation.get(
                "missing_information", []
            )
            next_question = (
                interpretation.get("next_question") or ""
            ).strip()

            # Clarify conflicting information before accepting it.
            if contradictions:
                clarification = (
                    interpretation.get("clarification_question") or ""
                ).strip()

                if not clarification:
                    clarification = (
                        "I noticed two details that don't seem to match. "
                        "Could you clarify which information is correct?"
                    )

                pending_ticket["pending_contradictions"] = contradictions
                pending_ticket["pending_correction"] = relevant_detail

                return _save_and_return(
                    state,
                    history,
                    user_message,
                    clarification,
                    ticket_created=False,
                    awaiting_additional_details=True,
                    conversation_status="clarifying_contradiction",
                )

            if not relevant_detail:
                action = "UNCERTAIN"
            else:
                if not pending_ticket.get("original_complaint"):
                    pending_ticket["original_complaint"] = relevant_detail

                    try:
                        intent_result, intervention_result = (
                            _classify_issue(relevant_detail)
                        )
                    except Exception as exc:
                        print(f"Complaint classification failed: {exc}")
                        raise HTTPException(
                            status_code=503,
                            detail=(
                                "Unable to classify your complaint. "
                                "Please try again."
                            ),
                        )

                    pending_ticket["intent"] = intent_result["intent"]
                    pending_ticket["intervention"] = (
                        intervention_result["intervention"]
                    )
                    pending_ticket["intervention_confidence"] = (
                        intervention_result["confidence"]
                    )
                else:
                    pending_ticket["detail_messages"].append(
                        relevant_detail
                    )
                    pending_ticket["additional_details"] = "\n".join(
                        pending_ticket["detail_messages"]
                    )

                new_summary = (
                    interpretation.get("issue_summary") or ""
                ).strip()

                if new_summary:
                    pending_ticket["issue_summary"] = new_summary

                # Purchase context can emerge after the initial contact
                # fields have already been collected. Re-check required fields
                # on each new detail and request newly relevant order IDs now.
                newly_relevant_field = _next_missing_ticket_field(
                    pending_ticket, state.get("company_id"),
                    include_optional=False,
                )
                if newly_relevant_field:
                    pending_ticket["intake_stage"] = "investigation"
                    return _ask_for_ticket_field(
                        state, history, user_message, pending_ticket,
                        newly_relevant_field,
                    )

                pending_ticket["missing_information"] = (
                    missing_information
                )
                pending_ticket["information_complete"] = (
                    interpretation.get("information_complete") is True
                )

                # Diagnostic sufficiency and the next question are selected by
                # the conversation interpreter using the full case context.
                # Backend code enforces workflow integrity, not symptom-specific
                # keyword checklists or hardcoded diagnostic questions.

                # Prefer a new follow-up question that has not been asked before.
                asked_questions = pending_ticket.setdefault("asked_questions", [])

                if pending_ticket["information_complete"]:
                    # Validate the complete, investigated complaint before
                    # inviting summary review. This prevents unrelated products
                    # (for example, cake complaints for an electronics company)
                    # from progressing into ticket creation.
                    complete_domain_text = "\n".join(
                        part for part in [
                            str(pending_ticket.get("original_complaint") or "").strip(),
                            str(pending_ticket.get("additional_details") or "").strip(),
                            str(pending_ticket.get("issue_summary") or "").strip(),
                        ] if part
                    )
                    domain_result = _check_company_domain(
                        complete_domain_text, history, state.get("company_id")
                    )
                    domain_decision = domain_result.get("decision", "UNCERTAIN")
                    print(
                        "PRE-SUMMARY COMPANY DOMAIN VALIDATION:",
                        domain_decision,
                        domain_result.get("reason", ""),
                    )
                    if domain_decision == "OUT_OF_DOMAIN":
                        state.pop("pending_ticket", None)
                        state["issue_messages"] = []
                        state["last_customer_complaint"] = ""
                        return _save_and_return(
                            state, history, user_message,
                            _domain_rejection_message(state.get("company_id")),
                            ticket_created=False,
                            conversation_status="out_of_domain",
                            response_source="company_domain_validation",
                        )
                    if domain_decision == "UNCERTAIN":
                        pending_ticket["information_complete"] = False
                        return _save_and_return(
                            state, history, user_message,
                            _company_scope_clarification_question(
                                complete_domain_text,
                                conversation_history=history,
                                company_id=state.get("company_id"),
                            ),
                            ticket_created=False,
                            awaiting_additional_details=True,
                            conversation_status="domain_clarification_required",
                            response_source="company_domain_validation",
                        )
                    # Collect required category-specific information (such as
                    # an order number for delivery complaints) before summary
                    # review, rather than asking for it after the customer says YES.
                    missing_required_field = (
                        _next_missing_global_ticket_field(
                            pending_ticket, state.get("company_id")
                        )
                        or _next_missing_ticket_field(
                            pending_ticket, state.get("company_id"),
                            include_optional=False,
                        )
                    )
                    if missing_required_field:
                        return _ask_for_ticket_field(
                            state, history, user_message, pending_ticket,
                            missing_required_field,
                        )

                    summary = (
                        pending_ticket.get("issue_summary")
                        or pending_ticket.get("original_complaint")
                        or ""
                    ).strip()
                    pending_ticket["issue_summary"] = summary
                    pending_ticket["step"] = "awaiting_anything_else"
                    return _save_and_return(
                        state, history, user_message,
                        "Thank you. I have the key details. Is there anything else "
                        "you'd like our support team to know before I prepare the "
                        "summary? If not, reply NO.",
                        ticket_created=False,
                        awaiting_additional_details=True,
                        issue_summary=summary,
                        conversation_status="checking_for_additional_information",
                        response_source="ticket_anything_else_check",
                    )
                elif next_question:
                    normalized_question = " ".join(next_question.lower().split())
                    already_asked = any(
                        " ".join(str(question).lower().split()) == normalized_question
                        for question in asked_questions
                    )
                    if not already_asked:
                        reply = next_question
                        asked_questions.append(next_question)
                    elif missing_information:
                        missing_detail = str(missing_information[0]).strip().rstrip(" .?")
                        reply = (
                            "To help our support team assess this accurately, "
                            f"could you clarify {missing_detail}?"
                        )
                    else:
                        reply = (
                            "I have reviewed the details already provided. "
                            "Could you share the most important remaining fact "
                            "that would help the support team investigate?"
                        )

                else:
                    try:
                        reply = generate_llm_response(
                            customer_message=user_message,
                            intent="customer_issue",
                            context=(
                                "The customer is explaining an existing "
                                "support issue.\n"
                                f"Original complaint: "
                                f"{pending_ticket.get('original_complaint', '')}\n"
                                f"Additional details: "
                                f"{pending_ticket.get('additional_details', '')}\n"
                                f"Issue summary: "
                                f"{pending_ticket.get('issue_summary', '')}\n"
                                f"Missing information: "
                                f"{missing_information}\n"
                                f"Corrections: {corrections}\n\n"
                                "You are continuing a universal support investigation. "
                                "Review the full conversation and all collected facts. "
                                "Decide whether a material uncertainty remains. If so, ask "
                                "exactly one high-value, complaint-specific question that "
                                "has not already been asked or answered. Do not use a fixed "
                                "industry checklist, keyword-triggered question, or generic "
                                "'tell me more' prompt. If the issue is already actionable, "
                                "acknowledge the information professionally and invite "
                                "summary review. Never invent facts or repeat questions. "
                                "Do not mention internal AI processes."
                            ),
                            conversation_history=history,
                            company_id=state.get("company_id"),
                            knowledge_type="ticket",
                        )

                        reply = (reply or "").strip()
                        if not reply:
                            raise ValueError(
                                "Gemini returned an empty response."
                            )

                    except Exception as exc:
                        print(
                            f"Conversational response generation failed: {exc}"
                        )
                        reply = (
                            "Thank you for sharing that information. I have recorded "
                            "the details provided. Please share any material information "
                            "that is still missing, or let me know when you would like "
                            "to review the support summary."
                        )

                if "?" in reply:
                    normalized_reply = " ".join(reply.casefold().split())
                    if not any(
                        " ".join(str(question).casefold().split()) == normalized_reply
                        for question in asked_questions
                    ):
                        asked_questions.append(reply)

                return _save_and_return(
                    state,
                    history,
                    user_message,
                    reply,
                    ticket_created=False,
                    awaiting_additional_details=True,
                    intervention=pending_ticket.get("intervention"),
                    intervention_confidence=pending_ticket.get(
                        "intervention_confidence"
                    ),
                    conversation_status="collecting_additional_details",
                )

        if action == "SIDE_QUESTION":
            try:
                reply = generate_llm_response(
                    customer_message=user_message,
                    intent="customer_issue",
                    context=(
                        "The customer has an active support investigation "
                        "and is asking for guidance or a side answer.\n"
                        "Answer the latest question directly. If they ask "
                        "for troubleshooting tips, provide safe, practical "
                        "steps relevant to the confirmed issue, using the "
                        "active company's Ticket Knowledge Base as the "
                        "primary source. Do not invent company-specific "
                        "settings, policies, or unavailable features. "
                        "Never ask for passwords, OTPs, or recovery codes. "
                        "If the knowledge base does not contain a verified "
                        "fix, say so and offer only low-risk general checks.\n"
                        "Do not replace the answer with a reminder about "
                        "the ticket. After answering, you may briefly say "
                        "the support request remains open.\n"
                        "Preserve the existing pending ticket and all "
                        "collected details. Do not add the question itself "
                        "to the issue summary, change the complaint, or "
                        "create/cancel/pause a ticket."
                    ),
                    conversation_history=history,
                    company_id=state.get("company_id"),
                    knowledge_type="ticket",
                )
                reply = (reply or "").strip()
                if not reply:
                    raise ValueError("Gemini returned an empty response.")

            except Exception as exc:
                print(f"Side-question response generation failed: {exc}")
                reply = (
                    "I'm your AI support assistant. I can help answer "
                    "questions and guide you through your support request. "
                    "What would you like to add or correct?"
                )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                awaiting_additional_details=True,
                conversation_status="collecting_additional_details",
            )

        if action == "GREETING":
            reply = (
                "Of course. We can continue with your support request. "
                "Please share any additional information that may help us "
                "understand or investigate the issue."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                conversation_status="collecting_additional_details",
            )

        if action == "NEW_ISSUE":
            pending_ticket["step"] = "awaiting_new_issue_confirmation"
            pending_ticket["new_issue_candidate"] = user_message.strip()

            reply = (
                "This sounds like a different support problem from your "
                "current issue. I won't combine them into one ticket. "
                "Is this a separate issue related to this company's "
                "products or services? Please answer YES or NO."
            )

            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                awaiting_new_issue_confirmation=True,
                conversation_status="clarifying_new_issue",
            )

        if action == "UNRELATED":
            pending_ticket["step"] = "awaiting_ticket_direction"

            reply = (
                "I noticed that this message may be about something "
                "different from your current support issue. "
                "Would you like to CONTINUE with the current issue, "
                "PAUSE this support request, or CANCEL it?"
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                awaiting_ticket_direction=True,
                conversation_status="clarifying_ticket_context",
            )

        if action == "PAUSE":
            pending_ticket["step"] = "paused"

            reply = (
                "No problem. Your support request is paused. "
                "You can resume explaining the issue whenever "
                "you are ready."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                conversation_status="ticket_paused",
            )

        if action == "CANCEL" and not is_ticket_cancellation(user_message):
            # The interpreter can mistake a cancelled order or shipment
            # for withdrawal of the support request. Preserve it as a
            # customer-provided complaint detail instead.
            print(
                "TICKET CANCELLATION GUARD: treating non-support cancellation as issue detail:",
                user_message,
            )
            pending_ticket.setdefault("detail_messages", [])
            pending_ticket.setdefault("additional_details", "")
            current_summary = (
                pending_ticket.get("issue_summary")
                or pending_ticket.get("original_complaint")
                or ""
            ).strip()
            if user_message.strip() and user_message.strip().lower() not in current_summary.lower():
                interpretation["issue_summary"] = (
                    (current_summary + "\n" if current_summary else "")
                    + user_message.strip()
                )
            else:
                interpretation["issue_summary"] = current_summary
            interpretation["action"] = "ADD_DETAIL"
            interpretation["relevant_details"] = user_message.strip()
            interpretation["confidence"] = max(
                float(interpretation.get("confidence") or 0.0), 0.70
            )
            interpretation["information_complete"] = False
            interpretation["missing_information"] = (
                interpretation.get("missing_information") or []
            )
            interpretation["next_question"] = (
                interpretation.get("next_question")
                or "What exact cancellation status or reason is shown in your order details?"
            )
            interpretation["needs_clarification"] = False
            interpretation["clarification_question"] = ""
            action = "ADD_DETAIL"

        if action == "CANCEL":
            state.pop("pending_ticket", None)

            reply = (
                "Your current support request has been cancelled. "
                "No new ticket has been created."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                conversation_status="ticket_cancelled",
            )

        if action == "COMPLETE":
            if not pending_ticket.get("original_complaint"):
                reply = (
                    "Before I prepare a summary, could you describe "
                    "the issue you need help with?"
                )

                return _save_and_return(
                    state,
                    history,
                    user_message,
                    reply,
                    ticket_created=False,
                    awaiting_complaint=True,
                    conversation_status="collecting_complaint",
                )

            # A completion signal cannot replace the investigation. At least
            # one additional customer-provided fact must be collected after the
            # initial complaint before the customer can review a summary.
            if not pending_ticket.get("detail_messages"):
                missing = interpretation.get("missing_information") or []
                follow_up = (
                    interpretation.get("next_question")
                    or interpretation.get("clarification_question")
                    or ""
                ).strip()
                if not follow_up and missing:
                    follow_up = (
                        "To help the support team investigate, could you share "
                        + str(missing[0]).strip().rstrip(" .?")
                        + "?"
                    )
                if not follow_up or follow_up.casefold() in {
                    "could you briefly explain what happened?",
                    "could you tell me more?",
                    "please provide more details.",
                }:
                    follow_up = _first_investigation_question(
                        pending_ticket.get("original_complaint"),
                        conversation_history=history,
                        company_id=state.get("company_id"),
                    )
                pending_ticket["information_complete"] = False
                pending_ticket["missing_information"] = missing
                return _save_and_return(
                    state, history, user_message, follow_up,
                    ticket_created=False,
                    awaiting_additional_details=True,
                    conversation_status="collecting_additional_details",
                    response_source="ticket_investigation",
                )

            # Never allow an early "I'm done" to bypass essential
            # investigation. The model must explicitly mark the gathered
            # facts sufficient before summary confirmation can begin.
            if interpretation.get("information_complete") is not True:
                missing = interpretation.get("missing_information") or []
                follow_up = (
                    interpretation.get("next_question")
                    or interpretation.get("clarification_question")
                    or ""
                ).strip()
                if not follow_up and missing:
                    first_missing = str(missing[0]).strip().rstrip(" .?")
                    follow_up = (
                        f"To make sure the support team can investigate, "
                        f"could you share {first_missing}?"
                    )
                if not follow_up:
                    follow_up = (
                        "Before I prepare the summary, I need one more "
                        "useful detail. What happened immediately after "
                        "the issue occurred?"
                    )

                pending_ticket["information_complete"] = False
                pending_ticket["missing_information"] = missing
                return _save_and_return(
                    state,
                    history,
                    user_message,
                    follow_up,
                    ticket_created=False,
                    awaiting_additional_details=True,
                    conversation_status="collecting_additional_details",
                )

            new_summary = (
                interpretation.get("issue_summary") or ""
            ).strip()

            if new_summary:
                pending_ticket["issue_summary"] = new_summary

            pending_ticket["step"] = "awaiting_summary_confirmation"

            summary = pending_ticket.get("issue_summary") or (
                pending_ticket["original_complaint"]
            )

            reply = (
                "Thank you. Here is the summary of your support issue:\n\n"
                f"{summary}\n\n"
                "Is this summary accurate? Please reply YES to confirm "
                "or NO if you would like to make corrections."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                awaiting_summary_confirmation=True,
                issue_summary=summary,
                conversation_status="awaiting_summary_confirmation",
            )

        # UNCERTAIN or an unsupported action.
        clarification = (
            interpretation.get("clarification_question") or ""
        ).strip()

        if not clarification:
            clarification = (
                "Could you clarify whether this message adds "
                "information about your current support issue?"
            )

        return _save_and_return(
            state,
            history,
            user_message,
            clarification,
            ticket_created=False,
            awaiting_ticket_clarification=True,
            conversation_status="clarifying_ticket_context",
        )

    # --------------------------------------------
    # B. Clarify what to do with the current ticket
    # --------------------------------------------

    if current_step == "awaiting_ticket_direction":
        choice = user_message.strip().lower()
        choice = choice.strip(" .,!?")

        if choice in {
            "continue", "continue ticket", "current issue",
            "keep going", "yes", "resume"
        }:
            pending_ticket["step"] = "additional_details"

            reply = (
                "Sure. Let's continue with your current support issue. "
                "Please share the next relevant detail."
            )

            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                conversation_status="collecting_additional_details",
            )

        if choice in {"pause", "pause ticket", "later"}:
            pending_ticket["step"] = "paused"

            reply = (
                "No problem. Your support request is paused. "
                "Reply RESUME to continue or CANCEL to discard it."
            )

            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                conversation_status="ticket_paused",
            )

        if choice in {"cancel", "cancel ticket", "stop"}:
            state.pop("pending_ticket", None)

            reply = (
                "Your support request has been cancelled. "
                "No new ticket has been created."
            )

            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                conversation_status="ticket_cancelled",
            )

        try:
            reply = generate_llm_response(
                customer_message=user_message,
                intent="customer_support",
                context=(
                    "The customer has an active pending support request. "
                    "They were asked whether to CONTINUE, PAUSE, or CANCEL, "
                    "but have now asked another question. Answer the latest "
                    "question directly and naturally, using general knowledge "
                    "when appropriate. Do not invent facts. After answering, "
                    "briefly remind them they can continue, pause, or cancel "
                    "their pending support request. Do not change ticket state "
                    "or claim a ticket was created."
                ),
                conversation_history=history,
                company_id=state.get("company_id"),
            )
            reply = (reply or "").strip()
            if not reply:
                raise ValueError("Empty Gemini response.")
        except Exception as exc:
            print(f"Side-question response failed: {exc}")
            reply = (
                "I can help with that question. You can also choose "
                "CONTINUE, PAUSE, or CANCEL for your support request."
            )

        return _save_and_return(
            state, history, user_message, reply,
            ticket_created=False,
            awaiting_ticket_direction=True,
            conversation_status="clarifying_ticket_context",
        )

    # --------------------------------------------
    # C. Paused ticket
    # --------------------------------------------

    if current_step == "paused":
        choice = user_message.strip().lower()

        if choice in {"resume", "continue", "continue ticket", "yes"}:
            pending_ticket["step"] = "additional_details"

            reply = (
                "Let's continue with your support request. "
                "Please share the next detail about the issue."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                conversation_status="collecting_additional_details",
            )

        if choice in {"cancel", "cancel ticket", "stop"}:
            state.pop("pending_ticket", None)

            reply = (
                "Your support request has been cancelled. "
                "No new ticket has been created."
            )

            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                conversation_status="ticket_cancelled",
            )

        reply = (
            "Your support request is still paused. "
            "Reply RESUME to continue or CANCEL to discard it."
        )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            conversation_status="ticket_paused",
        )
    
    # --------------------------------------------
    # D. Collect customer email after confirmation
    # --------------------------------------------

    if pending_ticket and current_step == "customer_email":
        email = user_message.strip()

        if valid_email(email):
            pending_ticket["customer_email"] = email
            state["customer_email"] = email

            if pending_ticket.get("summary_confirmed"):
                return _finish_ticket_creation(
                    state, history, user_message, session_id, pending_ticket
                )

            complaint = (
                pending_ticket.get("original_complaint")
                or pending_ticket.get("issue_summary")
                or ""
            ).strip()

            if not complaint:
                pending_ticket["step"] = "human_support_issue_details"
                pending_ticket["human_support_requested"] = True
                return _save_and_return(
                    state, history, user_message,
                    "Thank you. Now please describe the actual problem you're experiencing so I can prepare an accurate request for the support team.",
                    ticket_created=False,
                    awaiting_issue_details=True,
                    conversation_status="collecting_support_issue",
                )

            domain_result = _check_company_domain(
                complaint, history, state.get("company_id")
            )
            decision = domain_result.get("decision", "UNCERTAIN")
            print("POST-EMAIL COMPLAINT VALIDATION:", decision)

            # Reject only complaints the domain validator confidently marks
            # OUT_OF_DOMAIN. UNCERTAIN is not a rejection: retain the verified
            # customer email and continue investigating the complaint so a
            # short opening such as "I have a payment issue" is not discarded.
            if decision == "OUT_OF_DOMAIN":
                state.pop("pending_ticket", None)
                state["issue_messages"] = []
                state["last_customer_complaint"] = ""
                reply = (
                    _domain_rejection_message(state.get("company_id"))
                    if decision == "OUT_OF_DOMAIN"
                    else
                    "I couldn't verify how this issue relates to our services. "
                    "Could you explain that connection?"
                )
                return _save_and_return(
                    state, history, user_message, reply,
                    ticket_created=False,
                    conversation_status="complaint_not_verified",
                )

            try:
                intent_result, intervention_result = _classify_issue(complaint)
            except Exception as exc:
                print(f"Post-email issue classification failed: {exc}")
                return _save_and_return(
                    state, history, user_message,
                    "I couldn't verify the issue just now. Please try again.",
                    ticket_created=False,
                    conversation_status="complaint_validation_error",
                )

            intent = intent_result["intent"]
            intervention = intervention_result["intervention"]
            confidence = intervention_result["confidence"]

            state["last_customer_complaint"] = complaint
            state["last_customer_intent"] = intent
            state["last_intervention"] = intervention
            state["last_intervention_confidence"] = confidence

            return _start_ticket_collection(
                state, history, user_message, complaint,
                intent, intervention, confidence,
                _first_investigation_question(
                    complaint,
                    conversation_history=history,
                    company_id=state.get("company_id"),
                ),
            )

        normalized_email_turn = re.sub(
            r"\s+", " ", user_message.lower()
        ).strip()
        looks_like_question = (
            "?" in user_message
            or bool(re.match(
                r"^(?:do|does|did|can|could|would|what|which|who|where|when|why|how|is|are|am|tell me|show me)\b",
                normalized_email_turn,
            ))
        )
        is_side_question = (
            semantic_category in {"SMALL_TALK", "GENERAL_QUESTION", "PRODUCT_ENQUIRY"}
            or looks_like_question
        )
        is_issue_description = (
            semantic_category in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE"}
            or bool(re.search(
                r"\b(not delivered|not shipped|not dispatched|not received|"
                r"payment|refund|damaged|broken|not working|order problem|"
                r"delivery problem|issue with my|problem with my)\b",
                normalized_email_turn,
            ))
        )
        if is_side_question:
            side_intent = (
                "business_enquiry"
                if semantic_category == "PRODUCT_ENQUIRY"
                else "general_enquiry"
            )
            try:
                side_reply = generate_llm_response(
                    customer_message=user_message,
                    intent=side_intent,
                    conversation_history=history,
                    company_id=state.get("company_id"),
                )
                side_reply = (side_reply or "").strip()
                if not side_reply:
                    raise ValueError("Empty side-question response")
            except Exception as exc:
                print(f"Email-collection side-question response failed: {exc}")
                side_reply = "I can help with that question."
            return _save_and_return(
                state, history, user_message,
                side_reply + "\n\nWhen you're ready, please provide your email address so the support team can contact you.",
                ticket_created=False,
                awaiting_email=True,
                conversation_status="collecting_customer_email",
                response_source="side_question_during_contact_collection",
            )
        if is_issue_description:
            generic_issue = normalized_email_turn in {
                "i have some issue", "i have somme issue", "i have an issue",
                "i have a problem", "i have some problem", "some issue",
                "some problem", "an issue", "a problem",
            }
            if not generic_issue:
                if not pending_ticket.get("original_complaint"):
                    pending_ticket["original_complaint"] = user_message
                    pending_ticket["issue_summary"] = user_message
                else:
                    pending_ticket.setdefault("detail_messages", []).append(user_message)
                    pending_ticket["additional_details"] = "\n".join(
                        pending_ticket["detail_messages"]
                    )
            return _save_and_return(
                state, history, user_message,
                "I can continue with your support request. Please provide your email address so the team can contact you.",
                ticket_created=False,
                awaiting_email=True,
                conversation_status="collecting_customer_email",
                response_source="required_field_first_intake",
            )

        if semantic_human_request:
            reply = (
                "Your support request is ready for human follow-up. "
                "Please provide your email address so the support team "
                "can contact you."
            )
            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                awaiting_customer_email=True,
                conversation_status="collecting_customer_email",
            )

        reply = (
            "That doesn't appear to be a valid email address. "
            "Please enter a valid email address."
        )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            awaiting_email=True,
            conversation_status="collecting_customer_email",
        )

    # STEP 3: UNIVERSAL FIRST-LEVEL INTENT CLASSIFICATION
    # ------------------------------------------------

    CONFIDENCE_THRESHOLD = 0.75

    try:
        bert_start = time.perf_counter()
        first_level_result = classify_first_level_intent(user_message)
        print(f"BERT CLASSIFICATION TIME: {time.perf_counter() - bert_start:.2f}s")
        first_intent = first_level_result["intent"]
        first_confidence = first_level_result["confidence"]
        first_margin = first_level_result["margin"]
        first_uncertain = first_level_result["uncertain"]

        print("FIRST-LEVEL INTENT:", first_intent)
        print("FIRST-LEVEL CONFIDENCE:", first_confidence)
        print("FIRST-LEVEL MARGIN:", first_margin)
        print("FIRST-LEVEL UNCERTAIN:", first_uncertain)

    except Exception as exc:
        print(f"First-level classification failed: {exc}")
        raise HTTPException(
            status_code=503,
            detail="Unable to understand your message right now. Please try again.",
        )

    # ------------------------------------------------
    # STEP 4: GEMINI FALLBACK OR SUPPORT CONVERSATION UNDERSTANDING
    # ------------------------------------------------

    conversation_context = {
        "last_customer_complaint": state.get("last_customer_complaint", ""),
        "issue_messages": state.get("issue_messages", []),
        "human_escalation_count": state.get("human_escalation_count", 0),
    }

    # Reuse the early Gemini result whenever it is available.
    needs_gemini_understanding = (
        first_uncertain
        or first_intent == "CUSTOMER_SUPPORT"
        or state.get("human_escalation_count", 0) > 0
        # An open support clarification is a stateful conversation. A reply
        # such as "I have ordered a laptop" may look like a business enquiry
        # to the standalone classifier, but must still be interpreted with
        # the prior support question and conversation history.
        or state.get("awaiting_issue_details", False)
    )

    if turn_result is not None:
        category = str(
            turn_result.get("category", "UNCERTAIN")
        ).upper()

    elif needs_gemini_understanding:
        # Retry the existing support/uncertain path if the early call failed.
        try:
            gemini_start = time.perf_counter()
            turn_result = classify_conversation_turn(
                customer_message=user_message,
                conversation_history=history,
                conversation_state=conversation_context,
            )
            print(
                "GEMINI CONVERSATION UNDERSTANDING TIME:",
                f"{time.perf_counter() - gemini_start:.2f}s",
            )
            category = str(
                turn_result.get("category", "UNCERTAIN")
            ).upper()
        except Exception as exc:
            print(f"Conversation understanding failed: {exc}")
            raise HTTPException(
                status_code=503,
                detail="I'm having trouble understanding your message right now. Please try again.",
            )

    else:
        category = {
            "BUSINESS_ENQUIRY": "PRODUCT_ENQUIRY",
            "GENERAL_QUERY": "GENERAL_QUESTION",
        }.get(first_intent, "UNCERTAIN")

    # Policy/eligibility questions are informational, not ticket requests.
    # Route their factual lookup to the Ticket KB without starting intake.
    normalized_customer_turn = re.sub(r"\s+", " ", user_message.lower()).strip()
    policy_knowledge_type = None
    return_policy_question = bool(re.search(
        r"\b(?:can|could|may|am i|is it possible|would i be able to|"
        r"what is|what's|tell me about|explain)\b.{0,120}\b"
        r"(?:return|refund|exchange|replace|replacement|warranty)\b|"
        r"\b(?:return|refund|exchange|replacement|warranty)\s+"
        r"(?:policy|window|period|eligibility|rules|conditions)\b",
        normalized_customer_turn,
    ))
    return_problem_reported = bool(re.search(
        r"\b(damaged|defective|faulty|broken|cracked|wrong item|"
        r"missing|not working|doesn't work|does not work|failed|"
        r"problem|issue|poor quality)\b",
        normalized_customer_turn,
    ))
    if return_policy_question and not return_problem_reported:
        category = "GENERAL_QUESTION"
        policy_knowledge_type = "ticket"
        print("POLICY QUESTION ROUTING OVERRIDE: Ticket KB; no ticket intake")


    # Continue an open clarification using the semantic model's assessment.
    # Keep the full conversation context; do not guess the product or issue type.
    if state.get("awaiting_issue_details") and not state.get("pending_ticket"):
        state.setdefault("issue_messages", [])
        if user_message.strip() and (
            not state["issue_messages"]
            or state["issue_messages"][-1] != user_message.strip()
        ):
            state["issue_messages"].append(user_message.strip())
        state["issue_messages"] = state["issue_messages"][-8:]

        if semantic_category in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE"}:
            # Only an explicit semantic sufficiency decision advances to
            # domain validation. Missing output remains in clarification.
            if not turn_result or turn_result.get("needs_clarification") is not False:
                clarification = str(
                    (turn_result or {}).get("clarification_question") or ""
                ).strip()
                if not clarification:
                    clarification = (
                        "Thanks for explaining. What is going wrong, or what "
                        "would you like help with?"
                    )
                return _save_and_return(
                    state, history, user_message, clarification,
                    ticket_created=False,
                    awaiting_issue_details=True,
                    conversation_status="clarifying_support_issue",
                    response_source="semantic_issue_clarification",
                )

            state.pop("awaiting_issue_details", None)
            category = "CUSTOMER_ISSUE"
        else:
            # Keep the open clarification if a contextual answer is temporarily
            # labelled as a product/general enquiry; never start ticket intake.
            clarification = str(
                (turn_result or {}).get("clarification_question") or ""
            ).strip()
            if not clarification:
                try:
                    clarification = generate_llm_response(
                        customer_message=user_message,
                        intent="general_enquiry",
                        context=(
                            "The customer is answering a question about what "
                            "help they need. Continue clarifying their actual "
                            "need using the full conversation. Do not assume a "
                            "product or industry, and do not start ticket intake. "
                            "Ask one concise follow-up if the need is unclear."
                        ),
                        conversation_history=history,
                        company_id=state.get("company_id"),
                        knowledge_type="general",
                    )
                    clarification = (clarification or "").strip()
                except Exception as exc:
                    print(f"Open support clarification response failed: {exc}")
                    clarification = ""
            if not clarification:
                clarification = (
                    "Thanks for explaining. What is going wrong with the "
                    "product or service you mentioned?"
                )
            return _save_and_return(
                state, history, user_message, clarification,
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="clarifying_support_issue",
                response_source="semantic_issue_clarification",
            )

    # Validate company scope before asking for more complaint details.
    # A genuine but incomplete issue can still be outside this company's
    # configured domain; do not let semantic clarification bypass that gate.
    if (
        turn_result
        and turn_result.get("needs_clarification") is not False
        and semantic_category in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE"}
        and not state.get("pending_ticket")
        and not state.get("awaiting_issue_details")
    ):
        domain_result = _check_company_domain(
            user_message, history, state.get("company_id")
        )
        domain_decision = domain_result.get("decision", "UNCERTAIN")
        print(
            "PRE-CLARIFICATION COMPANY DOMAIN DECISION:",
            domain_decision,
            domain_result.get("reason", ""),
        )
        if domain_decision == "OUT_OF_DOMAIN":
            state["issue_messages"] = []
            state.pop("awaiting_issue_details", None)
            return _save_and_return(
                state, history, user_message,
                _domain_rejection_message(state.get("company_id")),
                ticket_created=False,
                conversation_status="out_of_domain",
                response_source="company_domain_validation",
            )
        if domain_decision == "UNCERTAIN":
            state["awaiting_issue_details"] = True
            state["issue_messages"] = [user_message.strip()] if user_message.strip() else []
            return _save_and_return(
                state, history, user_message,
                _company_scope_clarification_question(
                    user_message,
                    conversation_history=history,
                    company_id=state.get("company_id"),
                ),
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="domain_clarification_required",
                response_source="company_domain_validation",
            )

    # Let the conversation-understanding model decide whether the customer
    # has described a real issue or needs a clarifying question. Do not infer
    # complaint state from hardcoded phrase/keyword lists.
    if (
        turn_result
        and turn_result.get("needs_clarification") is not False
        and semantic_category in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE", "UNCERTAIN"}
        and not state.get("pending_ticket")
        and not state.get("purchase_context_active")
    ):
        clarification = str(
            turn_result.get("clarification_question") or ""
        ).strip()
        if not clarification:
            try:
                clarification = generate_llm_response(
                    customer_message=user_message,
                    intent="general_enquiry",
                    context=(
                        "The customer has not yet provided enough information "
                        "to establish a support complaint. Ask one concise, "
                        "natural follow-up that directly clarifies the subject "
                        "they mentioned. Do not assume an industry, product "
                        "category, or failure type. Do not ask for contact details "
                        "or imply that a ticket has been opened."
                    ),
                    conversation_history=history,
                    company_id=state.get("company_id"),
                    knowledge_type="general",
                )
                clarification = (clarification or "").strip()
            except Exception as exc:
                print(f"Semantic clarification generation failed: {exc}")
                clarification = ""
        if not clarification:
            clarification = (
                "Could you explain what happened and what you need help "
                "resolving? I won't start a support request until I understand "
                "the issue."
            )
        if clarification:
            state["awaiting_issue_details"] = True
            state.setdefault("issue_messages", [])
            if user_message.strip():
                state["issue_messages"].append(user_message.strip())
            state["issue_messages"] = state["issue_messages"][-8:]
            return _save_and_return(
                state, history, user_message, clarification,
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="clarifying_support_issue",
                response_source="semantic_issue_clarification",
            )

    # The universal classifier decides the conversation route. This optional
    # domain-neutral subtype model only enriches genuine business enquiries.
    business_intent_result = None
    if category == "PRODUCT_ENQUIRY":
        try:
            from services.business_intent_service import classify_business_intent

            business_intent_result = classify_business_intent(user_message)
            print(
                "BUSINESS ENQUIRY SUBTYPE:",
                business_intent_result.get("intent"),
                "CONFIDENCE:",
                business_intent_result.get("confidence"),
            )
        except Exception as exc:
            # A supporting classifier must never make the main chatbot unavailable.
            print(f"Business-intent classification unavailable: {exc}")
            business_intent_result = None

    print("FINAL ROUTING CATEGORY:", category)

    # PURCHASE_CONTEXT is a semantic conversation classification, not a
    # keyword heuristic. It preserves the purchase context without opening
    # complaint intake until the customer explains what help is needed.
    if category == "PURCHASE_CONTEXT":
        # Keep purchase details across turns. A later short message such as
        # "it is broken" must be interpreted together with the product/order
        # the customer has just identified.
        if not state.get("purchase_context_active"):
            state["purchase_context_messages"] = []
        state["purchase_context_active"] = True
        if user_message.strip():
            state.setdefault("purchase_context_messages", []).append(
                user_message.strip()
            )
        state["purchase_context_messages"] = state[
            "purchase_context_messages"
        ][-6:]
        return _save_and_return(
            state,
            history,
            user_message,
            "What would you like help with regarding your purchase?",
            ticket_created=False,
            conversation_status="clarifying_purchase_context",
            response_source="semantic_purchase_context",
        )

    # Explicit order-fulfilment failures are support complaints, not product
    # enquiries or routine shipment lookups. Route these through ticket intake
    # so the company's configured contact fields are collected first.
    normalized_customer_turn = re.sub(r"\s+", " ", user_message.lower()).strip()
    clear_order_fulfilment_problem = bool(re.search(
        r"\b("
        r"not delivered|not yet delivered|has not delivered|hasn't delivered|"
        r"not shipped|not yet shipped|has not shipped|hasn't shipped|hasnt shipped|"
        r"not dispatched|has not dispatched|hasn't dispatched|hasnt dispatched|"
        r"not yet arrived|has not arrived|hasn't arrived|"
        r"never arrived|not received|haven't received|have not received|"
        r"still waiting for (?:my )?(?:order|package|delivery)|"
        r"delivery is delayed|order is delayed|package is missing|"
        r"wrong item (?:was )?delivered|damaged (?:item|product|package)"
        r")\b",
        normalized_customer_turn,
    ))
    if clear_order_fulfilment_problem:
        category = "CUSTOMER_ISSUE"
        print("ORDER FULFILMENT COMPLAINT OVERRIDE: ticket intake required")

    # Complaint sufficiency is determined by semantic clarification above.

    # HUMAN SUPPORT REQUEST
    # ------------------------------------------------

    explicit_human_request = category == "HUMAN_SUPPORT_REQUEST"

    if explicit_human_request:
        existing_pending = state.get("pending_ticket") or {}
        complaint_parts = []
        existing_complaint = (
            existing_pending.get("issue_summary")
            or existing_pending.get("original_complaint")
        )
        if existing_complaint and str(existing_complaint).strip():
            complaint_parts.append(str(existing_complaint).strip())

        issue_messages = state.get("issue_messages", [])
        if isinstance(issue_messages, list):
            complaint_parts.extend(
                str(item).strip()
                for item in issue_messages
                if item and str(item).strip()
            )
        complaint = " ".join(dict.fromkeys(complaint_parts)).strip()

        email = existing_pending.get("customer_email") or state.get("customer_email")
        pending_ticket = {
            **existing_pending,
            "customer_email": email if email and valid_email(email) else None,
            "original_complaint": complaint,
            "issue_summary": complaint,
            "additional_details": existing_pending.get("additional_details", ""),
            "detail_messages": existing_pending.get("detail_messages", []),
            "asked_questions": existing_pending.get("asked_questions", []),
            "human_support_requested": True,
        }

        # Understand and validate the actual issue before collecting PII.
        # A generic request for help must never trigger email validation.
        if not complaint:
            pending_ticket["step"] = "human_support_issue_details"
            state["pending_ticket"] = pending_ticket
            return _save_and_return(
                state, history, user_message,
                "Of course. What exactly happened with the product, order, or service?",
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="collecting_support_issue",
            )

        # Establish company scope before requesting or retaining contact details.
        domain_result = _check_company_domain(
            complaint, history, state.get("company_id")
        )
        domain_decision = domain_result.get("decision", "UNCERTAIN")
        print(
            "HUMAN SUPPORT DOMAIN DECISION:",
            domain_decision,
            domain_result.get("reason", ""),
        )
        if domain_decision == "OUT_OF_DOMAIN":
            state.pop("pending_ticket", None)
            state.pop("human_support_issue_pending", None)
            return _save_and_return(
                state, history, user_message, _domain_rejection_message(state.get("company_id")),
                ticket_created=False,
                conversation_status="out_of_domain",
                response_source="company_domain_validation",
            )
        if domain_decision == "UNCERTAIN":
            pending_ticket["step"] = "human_support_issue_details"
            state["pending_ticket"] = pending_ticket
            return _save_and_return(
                state, history, user_message,
                _company_scope_clarification_question(
                    pending_ticket.get("original_complaint") or user_message,
                    conversation_history=history,
                    company_id=state.get("company_id"),
                ),
                ticket_created=False,
                awaiting_issue_details=True,
                conversation_status="domain_clarification_required",
                response_source="company_domain_validation",
            )

        if _ticket_email_required(state.get("company_id"), pending_ticket.get("intent"), _ticket_intake_context(pending_ticket)) and (not email or not valid_email(email)):
            pending_ticket["step"] = "customer_email"
            state["pending_ticket"] = pending_ticket
            return _save_and_return(
                state, history, user_message,
                "Certainly. I can arrange human support. Please provide your email address first so the support team can send you updates about your request.",
                ticket_created=False,
                awaiting_email=True,
                conversation_status="collecting_customer_email",
            )

        pending_ticket["customer_email"] = email
        state["customer_email"] = email

        try:
            intent_result, intervention_result = _classify_issue(complaint)
        except Exception as exc:
            print(f"Human-support issue classification failed: {exc}")
            state["pending_ticket"] = pending_ticket
            return _save_and_return(
                state, history, user_message,
                "I couldn't assess the issue just now. Please try again.",
                ticket_created=False,
                conversation_status="complaint_validation_error",
            )

        state["last_customer_complaint"] = complaint
        state["last_customer_intent"] = intent_result["intent"]
        state["last_intervention"] = intervention_result["intervention"]
        state["last_intervention_confidence"] = intervention_result["confidence"]
        state["pending_ticket"] = pending_ticket
        return _start_ticket_collection(
            state, history, user_message, complaint,
            intent_result["intent"],
            intervention_result["intervention"],
            intervention_result["confidence"],
            _first_investigation_question(
                    complaint,
                    conversation_history=history,
                    company_id=state.get("company_id"),
                ),
        )

    # STEP 5: NORMAL CHAT AND BUSINESS ENQUIRIES
    # ------------------------------------------------

    if category in {"SMALL_TALK", "GENERAL_QUESTION", "PRODUCT_ENQUIRY"}:

        response_intent = (
            "small_talk"
            if category == "SMALL_TALK" or is_small_talk(user_message)
            else (
                "business_enquiry"
                if category == "PRODUCT_ENQUIRY"
                else "general_enquiry"
            )
        )

        business_context = ""

        if category == "PRODUCT_ENQUIRY":
            if (
                business_intent_result
                and float(business_intent_result.get("confidence", 0.0)) >= 0.45
            ):
                business_context = (
                    "SUPPORTING BUSINESS-ENQUIRY CLASSIFICATION: "
                    f"{business_intent_result.get('intent', 'OTHER_BUSINESS_ENQUIRY')}. "
                    "Use this only as a tentative description of the customer's "
                    "business-enquiry type. The customer's actual message, active "
                    "company configuration, and retrieved company knowledge are "
                    "authoritative. Do not assume an industry or invent capabilities. "
                )

            business_context += (
                "The customer has a business-related enquiry. "
                "Understand the actual subject of the question using the "
                "active company's configuration and knowledge base. "
                "The enquiry may concern products, services, pricing, "
                "availability, features, bookings, demonstrations, or "
                "any other business-specific topic. "
                "Do not assume a particular industry or business domain. "
                "Never invent company-specific information."
            )

        try:
            reply = generate_llm_response(
                customer_message=user_message,
                intent=response_intent,
                context=business_context,
                conversation_history=history,
                company_id=state.get("company_id"),
                knowledge_type=policy_knowledge_type,
            )
        except Exception as exc:
            print(f"Gemini response generation failed: {exc}")
            reply = (
                "I can help with that. Could you share a little more detail "
                "so I can guide you accurately?"
            )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            conversation_status="conversation_active",
            response_source=(
                "gemini_business_enquiry"
                if category == "PRODUCT_ENQUIRY"
                else "gemini_conversation"
            ),
        )

    # ------------------------------------------------
    # STEP 6 CONTINUES WITH YOUR EXISTING SUPPORT LOGIC
    # ------------------------------------------------

    
    print("FRESH COMPLAINT BRANCH TRACE:", state_key, "pending:", (state.get("pending_ticket") or {}).get("step"))
    if category in {"CUSTOMER_ISSUE", "FOLLOW_UP_ISSUE"} and not state.get("pending_ticket"):
        prevalidated_complaint = state.get("domain_validated_complaint")
        purchase_context = (
            state.pop("purchase_context_messages", [])
            if state.pop("purchase_context_active", False)
            else []
        )
        if prevalidated_complaint:
            # Keep the exact conversation that passed domain validation so
            # the next stage does not silently discard it or revalidate a
            # shorter, different message.
            state["issue_messages"] = [prevalidated_complaint]
        elif purchase_context:
            # A complaint such as "it is broken" is incomplete on its own.
            # Validate it with the immediately preceding purchase context.
            state["issue_messages"] = purchase_context + [user_message]
        elif state.get("issue_messages") and state.get("issue_messages")[-1] == user_message.strip():
            # The semantic clarification flow already appended this turn.
            pass
        elif category == "CUSTOMER_ISSUE" or not state.get("issue_messages"):
            state["issue_messages"] = [user_message]
        else:
            state["issue_messages"].append(user_message)

        # Keep the issue context bounded to avoid growing the prompt forever.
        state["issue_messages"] = state["issue_messages"][-8:]
        issue_text = " ".join(state["issue_messages"])

        state["pending_ticket"] = {
            "original_complaint": issue_text,
            "issue_summary": issue_text,
            "additional_details": "",
            "detail_messages": [],
            "asked_questions": [],
            "step": "customer_email",
        }
        # Continue through domain and intent analysis before asking for
        # whichever contact fields this company has configured.

        if state.pop("domain_validated_complaint", None) == issue_text:
            domain_result = {
                "decision": "IN_DOMAIN",
                "reason": "The complete clarification was already validated.",
            }
        else:
            domain_result = _check_company_domain(
                issue_text, history, state.get("company_id")
            )
        domain_decision = domain_result.get("decision", "UNCERTAIN")
        print("COMPANY DOMAIN DECISION:", domain_decision, domain_result.get("reason", ""))

        if domain_decision != "IN_DOMAIN":
            state.pop("pending_ticket", None)
            state["last_customer_complaint"] = ""
            if domain_decision == "OUT_OF_DOMAIN":
                state["issue_messages"] = []
                state.pop("awaiting_issue_details", None)
                reply = _domain_rejection_message(state.get("company_id"))
                status = "out_of_domain"
            else:
                # A fresh, vague complaint must get a neutral clarification.
                # Do not assume this is a wrong-item/order problem: that
                # question belongs only to conversations that actually mention
                # receiving a different item.
                state["awaiting_issue_details"] = True
                reply = (
                    _company_scope_clarification_question(
                        issue_text,
                        conversation_history=history,
                        company_id=state.get("company_id"),
                    )
                )
                status = "domain_clarification_required"
            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                awaiting_issue_details=(domain_decision != "OUT_OF_DOMAIN"),
                conversation_status=status,
                response_source="company_domain_validation",
            )

        # Keep the BERT input grounded in the customer's actual wording.
        try:
            intent_result, intervention_result = _classify_issue(issue_text)
        except Exception as exc:
            print(f"Issue classification failed: {exc}")
            raise HTTPException(
                status_code=503,
                detail="Unable to classify your complaint. Please try again.",
            )

        intent = intent_result["intent"]
        intervention = intervention_result["intervention"]
        intervention_confidence = intervention_result["confidence"]
        if clear_order_fulfilment_problem:
            intervention = "AI_ASSISTED_HUMAN_REQUIRED"
            intervention_confidence = max(float(intervention_confidence or 0), 0.90)

        state["last_customer_complaint"] = issue_text
        state["last_customer_intent"] = intent
        state["last_intervention"] = intervention
        state["last_intervention_confidence"] = intervention_confidence

    elif category == "HUMAN_SUPPORT_REQUEST":
        # A request for a person is not itself the complaint. Reuse the
        # complaint already described in this conversation when available.
        issue_text = state.get("last_customer_complaint")
        if not issue_text:
            reply = (
                "Of course. I can connect you with our human support team. "
                "Could you briefly describe the issue you need help with?"
            )
            state["pending_ticket"] = {
                "original_complaint": None,
                "additional_details": "",
                "intent": "general_enquiry",
                "intervention": "HUMAN_ONLY",
                "intervention_confidence": 1.0,
                "step": "additional_details",
            }
            return _save_and_return(
                state,
                history,
                user_message,
                reply,
                ticket_created=False,
                conversation_status="collecting_complaint",
                response_source="ticket_information_collection",
            )

        domain_result = _check_company_domain(issue_text, history, state.get("company_id"))
        domain_decision = domain_result.get("decision", "UNCERTAIN")
        print("COMPANY DOMAIN DECISION:", domain_decision, domain_result.get("reason", ""))

        if domain_decision != "IN_DOMAIN":
            state["last_customer_complaint"] = ""
            state["issue_messages"] = []
            state.pop("pending_ticket", None)

            reply = (
                _domain_rejection_message(state.get("company_id"))
                if domain_decision == "OUT_OF_DOMAIN"
                else _company_scope_clarification_question(
                    issue_text,
                    conversation_history=history,
                    company_id=state.get("company_id"),
                )
            )
            return _save_and_return(
                state, history, user_message, reply,
                ticket_created=False,
                conversation_status="out_of_domain" if domain_decision == "OUT_OF_DOMAIN"
                else "domain_clarification_required",
                response_source="company_domain_validation",
            )

        intent_result, intervention_result = _classify_issue(issue_text)
        intent = intent_result["intent"]
        intervention = intervention_result["intervention"]
        intervention_confidence = intervention_result["confidence"]

    else:
        # A low-confidence/unknown classification is NOT a reason to fall
        # back to a generic scripted clarification. Let the conversational
        # model respond to the customer's actual message and recent context.
        # This path must never start, modify, or claim to create a ticket.
        try:
            reply = generate_llm_response(
                customer_message=user_message,
                intent="general_enquiry",
                context=(
                    "The conversation classifier could not confidently assign "
                    "a support action to this message. Continue the conversation "
                    "naturally. First answer the customer's actual question or "
                    "acknowledge what they said. Use the recent conversation to "
                    "understand short replies and references. If the meaning is "
                    "genuinely unclear, ask one specific, conversational "
                    "clarification question. Do not assume this is a complaint, "
                    "do not request an email address, do not start a ticket, and "
                    "do not mention classification or uncertainty."
                ),
                conversation_history=history,
                company_id=state.get("company_id"),
            )
            reply = (reply or "").strip()
            if not reply:
                raise ValueError("Gemini returned an empty conversational response.")
        except Exception as exc:
            print(f"Uncertain-turn conversational response failed: {exc}")
            reply = (
                "I may have misunderstood that. Could you rephrase what "
                "you'd like help with?"
            )

        return _save_and_return(
            state,
            history,
            user_message,
            reply,
            ticket_created=False,
            needs_clarification=False,
            conversation_status="conversation_active",
            response_source="gemini_uncertain_turn_fallback",
        )

    # ------------------------------------------------
    print("===== FINAL ISSUE CLASSIFICATION =====")
    print("ISSUE TEXT:", issue_text)
    print("INTENT:", intent)
    print("INTERVENTION:", intervention)
    print("INTERVENTION CONFIDENCE:", intervention_confidence)
    # ------------------------------------------------
    # Reuse a company- and chatbot-approved resolution before opening a new ticket.
    # This check must run BEFORE the human-required branch below; otherwise the
    # complaint is sent straight into ticket intake and approved solutions are skipped.
    try:
        approved_match = retrieve_approved_solution(
            issue_text,
            intent,
            company_id=state.get("company_id"),
            chatbot_id=state.get("chatbot_id"),
        )
    except Exception as exc:
        print(f"Approved solution retrieval failed: {exc}")
        approved_match = None

    if approved_match and category != "HUMAN_SUPPORT_REQUEST":
        approved_context = (
            "A support agent has previously approved the following resolution for a "
            "similar complaint in this same company and chatbot.\n"
            f"APPROVED RESOLUTION:\n{approved_match.get('solution', '')}\n\n"
            "Use this resolution only to the extent it applies to the customer's "
            "actual issue. Explain the relevant steps clearly and empathetically. "
            "Do not claim that you performed any action. If the resolution does not "
            "fully address the customer's situation, ask one focused follow-up "
            "question. Do not start a new ticket merely because the classifier says "
            "human support may be required; let the customer try the approved "
            "guidance first. If the customer explicitly asks for a person or the "
            "guidance is unsafe/inapplicable, continue with the normal ticket flow."
        )
        try:
            approved_reply = generate_llm_response(
                customer_message=issue_text,
                intent=intent,
                context=approved_context,
                conversation_history=history,
                company_id=state.get("company_id"),
                knowledge_type="ticket",
            )
            if not approved_reply or not approved_reply.strip():
                raise ValueError("Empty response for approved resolution.")
        except Exception as exc:
            print(f"Approved resolution response generation failed: {exc}")
            approved_reply = (
                "I found a support solution previously approved by our team that "
                "may help with this issue. "
                + str(approved_match.get("solution", "")).strip()
            )

        state["last_approved_solution_ticket_id"] = approved_match.get("ticket_id")
        # This is an answer-first resolution, not an active ticket-intake step.
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        return _save_and_return(
            state,
            history,
            user_message,
            approved_reply,
            ticket_created=False,
            conversation_status="approved_solution_suggested",
            response_source="agent_approved_resolution",
            historical_match=True,
            matched_ticket=approved_match,
        )

    # STEP 8: PROFESSIONAL CONVERSATION FOR HUMAN-REQUIRED ISSUES
    # ------------------------------------------------

    if intervention in {"AI_ASSISTED_HUMAN_REQUIRED", "HUMAN_ONLY"}:

        if intervention == "AI_ASSISTED_HUMAN_REQUIRED":
            opening_context = (
                "This is the beginning of a customer support conversation. "
                "The customer's issue may need assistance beyond automated "
                "support, but do not announce a classification or immediately "
                "tell the customer to create a ticket.\n"
                "Acknowledge the problem naturally and try to understand "
                "the situation. Ask one specific, useful diagnostic question "
                "based on the customer's actual message. You may suggest "
                "a safe basic check when appropriate.\n"
                "Do not assume the cause or invent product information. "
                "Do not claim that the issue is resolved or that an action "
                "has been performed."
            )
        else:
            opening_context = (
                "This is the beginning of a customer support conversation "
                "about an issue that requires careful handling.\n"
                "Acknowledge the customer's concern professionally. "
                "Begin by understanding exactly what happened. Ask one "
                "specific question that helps clarify the issue and gather "
                "useful information.\n"
                "Do not expose internal classifications. Do not promise "
                "that you can resolve the issue automatically. Do not "
                "invent facts or claim that an action has been performed."
            )

        opening_context += (
            "\n\nIMPORTANT CONVERSATION STYLE:\n"
            "- Sound like a professional, helpful support representative.\n"
            "- Do not begin with 'This issue requires human assistance'.\n"
            "- Do not immediately announce ticket creation.\n"
            "- Avoid generic requests such as 'provide more details'.\n"
            "- Ask only ONE relevant question.\n"
            "- Never assume information the customer has not provided.\n"
            "- Be concise, natural and empathetic."
        )

        try:
            opening_reply = generate_llm_response(
                customer_message=issue_text,
                intent=intent,
                context=opening_context,
                conversation_history=history,
                company_id=state.get("company_id"),
                knowledge_type="ticket",
            )

            if not opening_reply or not opening_reply.strip():
                raise ValueError("Gemini returned an empty opening response.")

        except Exception as exc:
            print(f"Professional opening generation failed: {exc}")

            opening_reply = (
                "I'm sorry you're experiencing this problem. "
                "I'd like to understand what's happening so I can "
                "guide you through the next steps. "
                "Could you tell me what happens when you try?"
            )

        return _start_ticket_collection(
            state,
            history,
            user_message,
            issue_text,
            intent,
            intervention,
            intervention_confidence,
            opening_reply,
        )

   
    # ------------------------------------------------
    # B. FALL BACK TO EXISTING LEGACY JSON RETRIEVAL
    # --------------------------------------------

    try:
        historical_match = retrieve_solution(issue_text, intent)
    except Exception as exc:
        print(f"Historical ticket retrieval failed: {exc}")
        historical_match = None

    context = historical_match.get("solution", "") if historical_match else ""

    try:
        support_reply = generate_llm_response(
            customer_message=issue_text,
            intent=intent,
            context=context,
            conversation_history=history,
            company_id=state.get("company_id"),
            knowledge_type="ticket",
        )
        source = "gemini_llm"

    except Exception as exc:
        print(f"Gemini response generation failed: {exc}")

        if historical_match:
            support_reply = (
                "I found a previously solved issue similar to yours.\n\n"
                f"Suggested solution:\n{historical_match['solution']}"
            )
            source = "historical_knowledge_base"

        else:
            support_reply = generate_support_response(intent, issue_text)
            source = "existing_support_response"

    state["history"] = save_history(
        history,
        user_message,
        support_reply
    )

    # Save the assistant response to Zep for this conversation (best-effort).
    thread_uuid = state.get("zep_thread_uuid")
    if thread_uuid:
        try:
            save_assistant_turn(thread_uuid, support_reply)
        except Exception as exc:
            print(f"ZEP: Assistant message save failed: {exc}")

    print("INTENT:", intent)
    print("INTERVENTION:", intervention)
    print("INTERVENTION CONFIDENCE:", intervention_confidence)
    print("RESPONSE SOURCE:", source)

    return {
        "user_message": user_message,
        "reply": support_reply,
        "intent": intent,
        "intent_confidence": intent_result["confidence"],
        "intervention": intervention,
        "intervention_confidence": intervention_confidence,
        "historical_match": historical_match is not None,
        "matched_ticket": historical_match,
        "ticket_created": False,
        "response_source": source,
        "conversation_status": "conversation_active",
    }



# ------------------------------------------------
# REGISTER ROUTERS
# ------------------------------------------------

app.include_router(image_router)
app.include_router(ticket_router)
app.include_router(company_router)
app.include_router(knowledge_base_router)
app.include_router(conversation_router)
app.include_router(historical_solution_router)
app.include_router(historical_attempt_router)
app.include_router(internal_admin_router)

