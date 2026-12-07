import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.conversation_logging_service import get_chat_session_history
import main


class ChatSessionTranscriptTests(unittest.TestCase):
    def test_history_keeps_the_entire_current_session(self):
        earlier_turns = [
            {"role": "user", "content": f"customer message {index}"}
            for index in range(30)
        ]
        earlier_turns.append({
            "role": "system",
            "content": "temporary Zep context",
            "zep_memory": True,
        })

        result = main.save_history(
            earlier_turns,
            "final customer message",
            "final assistant reply",
        )

        self.assertEqual(len(result), 32)
        self.assertEqual(result[0]["content"], "customer message 0")
        self.assertEqual(result[-2]["content"], "final customer message")
        self.assertEqual(result[-1]["content"], "final assistant reply")
        self.assertFalse(any(item.get("zep_memory") for item in result))

    @patch("services.conversation_logging_service.SessionLocal")
    def test_history_is_loaded_from_the_requested_session_scope(self, session_factory):
        db = MagicMock()
        session_factory.return_value = db

        transcript = SimpleNamespace(id=77)
        transcript_query = MagicMock()
        transcript_query.filter.return_value.first.return_value = transcript

        messages = [
            SimpleNamespace(sender="customer", content="I need a refund"),
            SimpleNamespace(sender="bot", content="I can help with that"),
            SimpleNamespace(sender="customer", content="I bought it in store"),
        ]
        message_query = MagicMock()
        message_query.filter.return_value.order_by.return_value.all.return_value = messages

        def query_side_effect(model):
            if model.__name__ == "ChatSessionTranscript":
                return transcript_query
            if model.__name__ == "ChatSessionMessage":
                return message_query
            raise AssertionError(f"Unexpected model: {model.__name__}")

        db.query.side_effect = query_side_effect

        result = get_chat_session_history(
            session_id="current-session",
            company_id=12,
            chatbot_id=34,
            session_factory=session_factory,
        )

        self.assertEqual(
            result,
            [
                {"sender": "user", "text": "I need a refund"},
                {"sender": "bot", "text": "I can help with that"},
                {"sender": "user", "text": "I bought it in store"},
            ],
        )
        transcript_query.filter.assert_called_once()
        message_query.filter.assert_called_once()
        db.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
