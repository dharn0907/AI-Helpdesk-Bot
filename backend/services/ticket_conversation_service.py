import json
import re

from services.llm_service import (
    conversation_llm,
    extract_response_text,
    parse_json_response,
)


def interpret_ticket_message(
    customer_message: str,
    pending_ticket: dict,
    conversation_history: list = None,
    company_config: dict = None,
) -> dict:
    """
    Analyse the customer's support conversation.

    Gemini identifies relevant details, missing information,
    contradictions, corrections and the next useful question using
    an adaptive, domain-aware investigation strategy.

    The backend remains responsible for ticket workflow.
    """

    original_complaint = pending_ticket.get("original_complaint", "")
    existing_details = pending_ticket.get("additional_details", "")
    existing_summary = pending_ticket.get("issue_summary", "")
    company_context = json.dumps(
        company_config or {},
        ensure_ascii=False,
        default=str,
    )

    history_text = ""

    if conversation_history:
        for message in conversation_history[-12:]:
            role = message.get("role", "user")
            content = message.get("content", "")
            history_text += f"{role.upper()}: {content}\n"

    prompt = f"""
You are the reasoning engine for a universal customer-support investigation.
You are not a scripted chatbot and must not follow a fixed industry checklist.

Understand the COMPLETE conversation and the customer's actual goal. Use
customer statements as facts; use assistant messages only to interpret answers.
Company context is authoritative for the business and its support scope.

CASE CONTEXT
Original complaint: {original_complaint or "Not provided"}
Collected details: {existing_details or "None"}
Current summary: {existing_summary or "Not available"}
Company context: {company_context if company_context != "{}" else "Not supplied"}
Pending contradictions: {pending_ticket.get("pending_contradictions", [])}
Pending correction: {pending_ticket.get("pending_correction", "")}
Questions already asked: {pending_ticket.get("asked_questions", []) or "None"}
Conversation:
{history_text or "No previous conversation"}
Latest customer message: {customer_message}

DECISION PROCESS
1. Interpret the latest message in context. Classify it as exactly one action:
   ADD_DETAIL, GREETING, SIDE_QUESTION, UNRELATED, COMPLETE, PAUSE, CANCEL,
   or UNCERTAIN. A request for troubleshooting advice, an explanation, or
   practical steps to resolve the SAME active issue is SIDE_QUESTION, not
   ADD_DETAIL. Do not append the customer's request for advice to the issue
   summary; the backend will answer it while preserving the pending case.
2. ADD_DETAIL means the customer supplied a fact, answered a question (including
   "yes", "no", "I don't know", or unavailable information), or corrected a fact.
   Record only the new information in relevant_details. Do not discard earlier
   valid facts. Resolve corrections explicitly; clarify genuine contradictions.
3. COMPLETE means the customer clearly wants to finish or review the request.
   It does not mean the underlying problem is solved. Assess information
   sufficiency separately using information_complete.
4. PAUSE and CANCEL apply only when the customer pauses or withdraws this
   support request. A cancelled transaction or service is complaint information,
   not cancellation of the support request. If ambiguous, clarify.
5. Ask at most ONE next question. Choose it by considering what the support team
   would still need to understand, verify, reproduce, prioritize, or route THIS
   particular issue. Use the company's business context and the actual facts.
6. Do not use a fixed checklist, fixed number of questions, industry templates,
   keyword triggers, or assumed product/service-specific questions. Do not ask
   a question merely because it is common in another case.
7. Before asking, compare against the full conversation and questions already
   asked. Never repeat a question or request information already supplied.
   Incorporate negative answers, corrections, constraints, and failed attempts.
8. Prefer high-value missing facts that materially change investigation or
   resolution. Do not collect administrative identifiers as diagnostic details.
   Do not ask for secrets such as passwords, OTPs, recovery codes, or full
   payment credentials.
9. Set information_complete=true when the complaint is sufficiently clear and
   actionable for a support team to take the next step. Do not demand arbitrary
   extra details. Set it false only when a specific material uncertainty remains.
   If the customer asks to proceed or cannot provide a detail, record that and
   use judgment rather than blocking the request.
9a. A product name, model number, purchase statement, or contact detail is not
    evidence that the actual problem has been explained. If the customer only
    says a device/service is "not working", "has a problem", "is broken", or
    uses another broad symptom without describing what they observe, do NOT
    mark the investigation complete. Ask one diagnostic question that elicits
    the observable behaviour (for example, what happens when they try to use
    or turn it on), without assuming a cause. Once the customer describes a
    concrete symptom, decide whether any further material fact is genuinely
    needed. Do not ask for the same issue description again.
10. If information_complete=false, missing_information must name the material
    gap and next_question MUST contain one focused, natural question about it.
    Never use generic prompts such as "tell me more" or "anything else".
    Continue the investigation over as many turns as are genuinely useful:
    each customer answer should lead to a different next question when another
    material fact remains. Do not stop after the first follow-up merely because
    the complaint has a short summary.
10a. Before selecting next_question, compare it with every question already
     asked and every fact already answered. Do not repeat the same question
     with slightly different wording. Move to a different unresolved aspect
     of the issue; if no material gap remains, mark information_complete=true.
11. If information_complete=true, next_question should be empty. The backend
    will invite summary review. Do not ask the customer to manage the workflow.
12. Write next_question as a customer-facing conversational reply, not
    as an isolated form question. Be professional, warm, empathetic, concise,
    and natural. When the customer reports a frustrating, worrying, or
    inconvenient experience (for example, a duplicate payment, lost order,
    damaged product, or failed service), briefly acknowledge the impact in
    plain language before asking the next useful question. Make the
    acknowledgement specific to the customer's situation; do not use empty
    sympathy or repeat generic phrases such as "I understand", "I'm sorry",
    or "Thank you" on every turn. If the customer has already received an
    acknowledgement, continue naturally without another one. Keep exactly
    one focused question, preserve the investigative purpose of that
    question, and never bundle unrelated requests (such as a model number
    and transaction reference) into one turn. Do not expose internal
    reasoning, labels, confidence thresholds, or workflow rules.
13. Build issue_summary from customer-confirmed facts only. Preserve the
    original issue, relevant context, requested outcome, and meaningful updates.
    Do not invent causes, dates, actions, identifiers, or outcomes.
14. For non-issue actions (GREETING, SIDE_QUESTION, UNRELATED, PAUSE, CANCEL),
    leave relevant_details and issue_summary empty.
15. Use UNCERTAIN only when the meaning cannot reasonably be inferred from
    context. Ask one short clarification that distinguishes plausible meanings.

OUTPUT
Return ONLY valid JSON with exactly these fields:
{{
  "action": "ADD_DETAIL",
  "confidence": 0.0,
  "relevant_details": "",
  "issue_summary": "",
  "missing_information": [],
  "contradictions": [],
  "corrections": [],
  "resolves_pending_contradiction": false,
  "next_question": "",
  "information_complete": false,
  "needs_clarification": false,
  "clarification_question": ""
}}
Use arrays of concise strings for missing_information, contradictions, corrections.
Use booleans for the boolean fields and a number from 0 to 1 for confidence.
"""
    try:
        response = conversation_llm.invoke(prompt)
        response_text = extract_response_text(response.content)
        result = parse_json_response(response_text)
        if not isinstance(result, dict):
            # Preserve a short diagnostic preview so malformed model output
            # is distinguishable from a genuine UNCERTAIN classification.
            preview = response_text[:500].replace("\\n", " ")
            print(
                "Ticket investigation returned invalid JSON; "
                f"response preview: {preview}"
            )
    except Exception as exc:
        print(f"Ticket conversation analysis failed: {type(exc).__name__}: {exc}")
        result = None

    allowed_actions = {
        "ADD_DETAIL",
        "GREETING",
        "SIDE_QUESTION",
        "UNRELATED",
        "NEW_ISSUE",
        "COMPLETE",
        "PAUSE",
        "CANCEL",
        "UNCERTAIN",
    }

    if not isinstance(result, dict):
        # A malformed model response must not make the customer repeat a
        # detail they have already supplied. Preserve the latest answer as
        # customer-provided evidence and let the normal investigation path
        # choose the next question from the conversation context.
        print(
            "Ticket investigation fallback: preserving customer answer "
            "and continuing without a generic clarification."
        )
        return {
            "action": "ADD_DETAIL",
            "confidence": 0.35,
            "relevant_details": customer_message.strip(),
            "issue_summary": existing_summary or original_complaint,
            "missing_information": [
                "the next material fact needed to assess the reported issue"
            ],
            "contradictions": [],
            "corrections": [],
            "resolves_pending_contradiction": False,
            "next_question": "",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
            "llm_unavailable": True,
        }

    action = str(result.get("action", "UNCERTAIN")).upper()

    if action not in allowed_actions:
        action = "UNCERTAIN"

    try:
        confidence = float(result.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0

    confidence = max(0.0, min(1.0, confidence))

    relevant_details = str(
        result.get("relevant_details") or ""
    ).strip()

    issue_summary = str(
        result.get("issue_summary") or ""
    ).strip()

    def clean_list(value):
        if not isinstance(value, list):
            return []
        return [
            str(item).strip()
            for item in value
            if isinstance(item, str) and item.strip()
        ]

    missing_information = clean_list(
        result.get("missing_information")
    )

    contradictions = clean_list(
        result.get("contradictions")
    )

    corrections = clean_list(
        result.get("corrections")
    )

    next_question = str(
        result.get("next_question") or ""
    ).strip()

    clarification_question = str(
        result.get("clarification_question") or ""
    ).strip()

    information_complete = (
        result.get("information_complete") is True
    )

    needs_clarification = (
        result.get("needs_clarification") is True
    )

    # Deterministic safeguard for a direct contradiction between an
    # earlier undelivered-order complaint and a later statement that no
    # order was placed. The LLM must not silently resolve this ambiguity.
    earlier_delivery_claim = bool(
        re.search(
            r"\b(order|delivery|shipment)\b.{0,100}\b("
            r"not received|never received|haven't received|have not received|"
            r"rec(e)?iv(ed)|hasn't arrived|has not arrived|not arrived|still waiting"
            r")\b|\b("
            r"not received|never received|haven't received|have not received|"
            r"rec(e)?iv(ed)|hasn't arrived|has not arrived|not arrived|still waiting"
            r").{0,100}\b(order|delivery|shipment)\b",
            original_complaint,
            re.IGNORECASE,
        )
    )
    latest_denies_purchase = bool(
        re.search(
            r"\b(didn'?t|did not|haven't|have not|never)\b"
            r".{0,35}\b(place|placed|buy|bought|purchase|purchased|order)\b",
            customer_message,
            re.IGNORECASE,
        )
    )
    if (
        earlier_delivery_claim
        and latest_denies_purchase
        and not pending_ticket.get("pending_contradictions")
    ):
        action = "ADD_DETAIL"
        relevant_details = customer_message.strip()
        issue_summary = existing_summary or original_complaint
        contradictions = [
            "Customer previously reported an order had not arrived, "
            "but now says they did not place an order."
        ]
        corrections = []
        information_complete = False
        needs_clarification = True
        clarification_question = (
            "Just to clarify: earlier you mentioned that your order hadn't "
            "arrived, but now you've said you haven't placed an order. "
            "Did you mean that you haven't placed an order yet, or that you "
            "placed one but haven't received it?"
        )
        result["resolves_pending_contradiction"] = False

    # Keep semantic contradictions inside the active ticket-investigation
    # path. Without this normalization, a model response that correctly
    # detects a conflict but labels the action UNCERTAIN can fall through to
    # ordinary chat and lose the customer's pending support context.
    if contradictions and action not in {
        "GREETING", "SIDE_QUESTION", "UNRELATED", "PAUSE", "CANCEL"
    }:
        action = "ADD_DETAIL"
        needs_clarification = True
        information_complete = False
        if not clarification_question:
            clarification_question = (
                "I may have misunderstood one detail. Did you mean that "
                "you haven't placed an order yet, or that you placed one "
                "but it hasn't arrived?"
            )
        if not issue_summary:
            issue_summary = existing_summary or original_complaint

    if action in {
        "GREETING",
        "SIDE_QUESTION",
        "UNRELATED",
        "NEW_ISSUE",
        "PAUSE",
        "CANCEL",
    }:
        relevant_details = ""
        issue_summary = ""
        missing_information = []
        contradictions = []
        corrections = []
        next_question = ""
        information_complete = False
        needs_clarification = False
        clarification_question = ""

    return {
        "action": action,
        "confidence": round(confidence, 4),
        "relevant_details": relevant_details,
        "issue_summary": issue_summary,
        "missing_information": missing_information,
        "contradictions": contradictions,
        "corrections": corrections,
        "resolves_pending_contradiction": (
            result.get("resolves_pending_contradiction") is True
        ),
        "next_question": next_question,
        "information_complete": information_complete,
        "needs_clarification": needs_clarification,


        "clarification_question": clarification_question,
    }
