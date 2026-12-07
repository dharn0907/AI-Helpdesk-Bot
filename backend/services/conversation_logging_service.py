
from database.database import SessionLocal
from database.models import Conversation, ConversationMessage
from sqlalchemy.sql import func


def save_conversation_exchange(
    session_id,
    company_id,
    chatbot_id,
    customer_id,
    customer_email,
    user_message,
    bot_reply,
):
    """Persist a customer-bot exchange scoped to its company and chatbot."""

    if not session_id or not company_id:
        print("CONVERSATION LOG: Missing session/company ID.")
        return

    db = SessionLocal()

    try:
        conversation = (
            db.query(Conversation)
            .filter(
                Conversation.session_id == session_id,
                Conversation.company_id == company_id,
                Conversation.chatbot_id == chatbot_id,
            )
            .first()
        )

        if not conversation:
            conversation = Conversation(
                session_id=session_id,
                company_id=company_id,
                chatbot_id=chatbot_id,
                customer_id=customer_id,
                customer_email=customer_email,
                status="Active",
            )

            db.add(conversation)
            db.flush()

        else:
            if customer_id:
                conversation.customer_id = customer_id

            if customer_email:
                conversation.customer_email = customer_email

        if user_message:
            db.add(
                ConversationMessage(
                    conversation_id=conversation.id,
                    sender="customer",
                    content=user_message,
                )
            )

        if bot_reply:
            db.add(
                ConversationMessage(
                    conversation_id=conversation.id,
                    sender="bot",
                    content=bot_reply,
                )
            )

        conversation.last_activity = func.now()

        db.commit()

        print(
            f"CONVERSATION LOG: Saved session={session_id}, "
            f"company={company_id}, chatbot={chatbot_id}"
        )

    except Exception as exc:
        db.rollback()
        print(f"CONVERSATION LOG ERROR: {exc}")

    finally:
        db.close()


def save_chat_session_exchange(
    session_id,
    company_id,
    chatbot_id,
    customer_id,
    customer_email,
    user_message,
    bot_reply,
    session_factory=None,
):
    """Persist every exchange in a private session transcript, separate from ticket analytics."""

    if not session_id or not company_id or not chatbot_id:
        print("CHAT TRANSCRIPT: Missing session/company/chatbot ID.")
        return

    from database.models import ChatSessionTranscript, ChatSessionMessage

    db = (session_factory or SessionLocal)()
    try:
        transcript = (
            db.query(ChatSessionTranscript)
            .filter(
                ChatSessionTranscript.session_id == session_id,
                ChatSessionTranscript.company_id == company_id,
                ChatSessionTranscript.chatbot_id == chatbot_id,
            )
            .first()
        )
        if not transcript:
            transcript = ChatSessionTranscript(
                session_id=session_id,
                company_id=company_id,
                chatbot_id=chatbot_id,
                customer_id=customer_id,
                customer_email=customer_email,
            )
            db.add(transcript)
            db.flush()
        else:
            if customer_id:
                transcript.customer_id = customer_id
            if customer_email:
                transcript.customer_email = customer_email

        if user_message:
            db.add(ChatSessionMessage(
                transcript_id=transcript.id,
                sender="customer",
                content=str(user_message),
            ))
        if bot_reply:
            db.add(ChatSessionMessage(
                transcript_id=transcript.id,
                sender="bot",
                content=str(bot_reply),
            ))

        transcript.last_activity = func.now()
        db.commit()
    except Exception as exc:
        db.rollback()
        print(f"CHAT TRANSCRIPT SAVE ERROR: {exc}")
    finally:
        db.close()


def get_chat_session_history(session_id, company_id, chatbot_id, session_factory=None):
    """Return the full chronological transcript for exactly one chat session."""

    from database.models import ChatSessionTranscript, ChatSessionMessage

    if not session_id or not company_id or not chatbot_id:
        return []

    db = (session_factory or SessionLocal)()
    try:
        transcript = db.query(ChatSessionTranscript).filter(
            ChatSessionTranscript.session_id == session_id,
            ChatSessionTranscript.company_id == company_id,
            ChatSessionTranscript.chatbot_id == chatbot_id,
        ).first()
        if not transcript:
            return []

        messages = db.query(ChatSessionMessage).filter(
            ChatSessionMessage.transcript_id == transcript.id,
        ).order_by(
            ChatSessionMessage.timestamp.asc(),
            ChatSessionMessage.id.asc(),
        ).all()
        return [
            {
                "sender": "user" if item.sender == "customer" else "bot",
                "text": item.content,
            }
            for item in messages
        ]
    except Exception as exc:
        print(f"CHAT TRANSCRIPT LOAD ERROR: {exc}")
        return []
    finally:
        db.close()
