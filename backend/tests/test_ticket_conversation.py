
import unittest
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

import main


class TicketConversationTests(unittest.TestCase):

    def setUp(self):
        self.session_id = "test-ticket-conversation"
        self.bot_public_id = "test-chatbot-public-id"

        # Mock an active chatbot and its owning company.
        self.db = MagicMock()
        chatbot = SimpleNamespace(
            id=101,
            public_id=self.bot_public_id,
            status="active",
            organization_id=202,
        )
        company = SimpleNamespace(
            id=202,
            name="Test Company",
            is_active=True,
        )

        configuration = SimpleNamespace(
            bot_name="Test Support Bot",
            what_this_bot_helps_with="Account and login support",
            about_business="Test business",
            how_to_respond="Provide helpful support.",
            when_to_handoff="Escalate unresolved issues.",
            dos="Be helpful.",
            donts="Do not invent information.",
            advanced_instructions="",
        )

        chatbot_query = MagicMock()
        chatbot_query.filter.return_value.first.return_value = chatbot

        company_query = MagicMock()
        company_query.filter.return_value.first.return_value = company

        config_query = MagicMock()
        config_query.filter.return_value.first.return_value = configuration

        knowledge_query = MagicMock()
        knowledge_query.filter.return_value.all.return_value = []

        # The chat endpoint checks for and restores persisted ticket state.
        # These unit tests exercise the in-memory workflow, so no saved row
        # should be returned by either PendingTicketConversation lookup.
        pending_ticket_query = MagicMock()
        pending_ticket_query.filter.return_value.first.return_value = None

        def fake_query(model):
            model_name = model.__name__

            if model_name == "Chatbot":
                return chatbot_query
            if model_name == "Company":
                return company_query
            if model_name == "BotConfiguration":
                return config_query
            if model_name == "KnowledgeBaseRecord":
                return knowledge_query
            if model_name == "PendingTicketConversation":
                return pending_ticket_query
            if model_name == "TicketIntakeConfiguration":
                intake_query = MagicMock()
                intake_query.filter.return_value.first.return_value = None
                return intake_query

            raise AssertionError(
                f"Unexpected database model in test: {model_name}"
            )

        self.db.query.side_effect = fake_query
        self.db_patcher = patch("main.SessionLocal", return_value=self.db)
        self.db_patcher.start()

        # Keep conversation logging out of the real database.
        self.logging_patcher = patch("main.save_conversation_exchange")
        self.logging_patcher.start()

        # Keep unit tests independent of live Gemini API latency.
        self.gemini_patcher = patch(
            "main.classify_conversation_turn",
            return_value={
                "category": "FOLLOW_UP_ISSUE",
                "safety_concern": False,
                "safety_type": "",
            },
        )
        self.gemini_patcher.start()
        main.conversation_states.pop(self.session_id, None)

        main.conversation_states[self.session_id] = {
            "history": [],
            "pending_ticket": {
                "original_complaint": "My account login is failing.",
                "additional_details": "",
                "detail_messages": [],
                "issue_summary": "Customer cannot log in.",
                "intent": "ACCOUNT_ISSUE",
                "intervention": "REQUIRED",
                "intervention_confidence": 0.9,
                "step": "additional_details",
            },
        }

        # Keep the old test key as an alias for existing assertions.
        main.conversation_states[
            f"{self.bot_public_id}:{self.session_id}"
        ] = main.conversation_states[self.session_id]

    def tearDown(self):
        main.conversation_states.pop(self.session_id, None)
        main.conversation_states.pop(
            f"{self.bot_public_id}:{self.session_id}", None
        )
        self.gemini_patcher.stop()
        self.logging_patcher.stop()
        self.db_patcher.stop()

    def send_message(self, message):
        return main.chat({
            "message": message,
            "session_id": self.session_id,
            "bot_public_id": self.bot_public_id,
        })

    @patch("main.interpret_ticket_message")
    def test_add_relevant_detail(self, mock_interpret):
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.95,
            "relevant_details": "The error appears after entering the password.",
            "issue_summary": "Customer cannot log in because an error appears after password entry.",
            "needs_clarification": False,
            "clarification_question": "",
        }

        result = self.send_message(
            "The error appears after entering my password."
        )

        pending = main.conversation_states[self.session_id]["pending_ticket"]

        self.assertEqual(
            pending["additional_details"],
            "The error appears after entering the password.",
        )
        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"],
            "collecting_additional_details",
        )

    @patch("main.interpret_ticket_message")
    def test_greeting_does_not_modify_ticket(self, mock_interpret):
        mock_interpret.return_value = {
            "action": "GREETING",
            "confidence": 0.95,
            "relevant_details": "",
            "issue_summary": "",
            "needs_clarification": False,
            "clarification_question": "",
        }

        result = self.send_message("Hello")

        pending = main.conversation_states[self.session_id]["pending_ticket"]

        self.assertEqual(pending["step"], "additional_details")
        self.assertEqual(pending["additional_details"], "")
        self.assertFalse(result["ticket_created"])

    @patch("main.interpret_ticket_message")
    def test_unrelated_message_asks_for_direction(self, mock_interpret):
        mock_interpret.return_value = {
            "action": "UNRELATED",
            "confidence": 0.95,
            "relevant_details": "",
            "issue_summary": "",
            "needs_clarification": False,
            "clarification_question": "",
        }

        result = self.send_message("What is the weather today?")

        pending = main.conversation_states[self.session_id]["pending_ticket"]

        self.assertEqual(
            pending["step"],
            "awaiting_ticket_direction",
        )
        self.assertTrue(result["awaiting_ticket_direction"])
        self.assertFalse(result["ticket_created"])

    def test_continue_resumes_detail_collection(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "awaiting_ticket_direction"

        result = self.send_message("CONTINUE")

        self.assertEqual(pending["step"], "additional_details")
        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"],
            "collecting_additional_details",
        )

    def test_pause_preserves_pending_ticket(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "awaiting_ticket_direction"

        result = self.send_message("PAUSE")

        self.assertEqual(pending["step"], "paused")
        self.assertIn(
            "pending_ticket",
            main.conversation_states[self.session_id],
        )
        self.assertFalse(result["ticket_created"])
        self.assertEqual(result["conversation_status"], "ticket_paused")

    def test_cancel_clears_pending_ticket(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "awaiting_ticket_direction"

        result = self.send_message("CANCEL")

        self.assertNotIn(
            "pending_ticket",
            main.conversation_states[self.session_id],
        )
        self.assertFalse(result["ticket_created"])
        self.assertEqual(result["conversation_status"], "ticket_cancelled")

    @patch("services.ticket_conversation_service.conversation_llm")
    def test_pause_does_not_modify_issue_summary(self, mock_llm):
        from services.ticket_conversation_service import (
            interpret_ticket_message,
        )

        mock_llm.invoke.return_value.content = """
        {
            "action": "PAUSE",
            "confidence": 1.0,
            "relevant_details": "I will continue tomorrow.",
            "issue_summary": "Customer wants to continue tomorrow.",
            "needs_clarification": false,
            "clarification_question": ""
        }
        """

        pending = main.conversation_states[self.session_id]["pending_ticket"]
        original_summary = pending["issue_summary"]

        result = interpret_ticket_message(
            customer_message="I will continue tomorrow.",
            pending_ticket=pending,
        )

        self.assertEqual(result["action"], "PAUSE")
        self.assertEqual(result["issue_summary"], "")
        self.assertEqual(result["relevant_details"], "")
        self.assertEqual(pending["issue_summary"], original_summary)

    @patch("services.ticket_conversation_service.conversation_llm")
    def test_cancel_does_not_modify_issue_summary(self, mock_llm):
        from services.ticket_conversation_service import (
            interpret_ticket_message,
        )

        mock_llm.invoke.return_value.content = """
        {
            "action": "CANCEL",
            "confidence": 1.0,
            "relevant_details": "Cancel my request.",
            "issue_summary": "Customer cancelled the request.",
            "needs_clarification": false,
            "clarification_question": ""
        }
        """

        pending = main.conversation_states[self.session_id]["pending_ticket"]
        original_summary = pending["issue_summary"]

        result = interpret_ticket_message(
            customer_message="Cancel my request.",
            pending_ticket=pending,
        )

        self.assertEqual(result["action"], "CANCEL")
        self.assertEqual(result["issue_summary"], "")
        self.assertEqual(result["relevant_details"], "")
        self.assertEqual(pending["issue_summary"], original_summary)

    def test_summary_yes_moves_to_configured_contact_collection(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "awaiting_summary_confirmation"

        result = self.send_message("YES")

        self.assertEqual(pending["step"], "collecting_custom_fields")
        self.assertTrue(result["awaiting_custom_field"])
        self.assertFalse(result["ticket_created"])

    def test_summary_no_returns_to_detail_collection(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "awaiting_summary_confirmation"

        result = self.send_message("NO")

        self.assertEqual(pending["step"], "additional_details")
        self.assertTrue(result["awaiting_additional_details"])
        self.assertFalse(result["ticket_created"])

    @patch("main.interpret_ticket_message")
    def test_customer_correction_is_saved(self, mock_interpret):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "awaiting_summary_confirmation"

        self.send_message("NO")

        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.95,
            "relevant_details": "The error occurs only on mobile.",
            "issue_summary": "Customer cannot log in; the error occurs only on mobile.",
            "needs_clarification": False,
            "clarification_question": "",
        }

        result = self.send_message("The error occurs only on mobile.")

        self.assertIn(
            "The error occurs only on mobile.",
            pending["additional_details"],
        )
        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"],
            "collecting_additional_details",
        )

    def test_email_validation_rejects_malformed_addresses(self):
        for value in ("dhar.com", "name@", "a..b@example.com", "name@example", "name@-bad.com"):
            with self.subTest(value=value):
                self.assertFalse(main.valid_email(value))

    def test_email_validation_accepts_normal_address(self):
        self.assertTrue(main.valid_email("dhar@gmail.com"))

    def test_phone_validation_requires_valid_international_number(self):
        self.assertTrue(main.valid_phone("+919876543210"))
        self.assertFalse(main.valid_phone("1234567"))
        self.assertFalse(main.valid_phone("+910000000000"))

    def test_invalid_email_is_rejected(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "collecting_custom_fields"
        pending["current_intake_field"] = "email"

        result = self.send_message("invalid-email")

        self.assertEqual(pending["step"], "collecting_custom_fields")
        self.assertTrue(result["awaiting_custom_field"])
        self.assertFalse(result["ticket_created"])

    def test_valid_email_creates_ticket_with_details(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["step"] = "collecting_custom_fields"
        pending["current_intake_field"] = "email"
        pending["additional_details"] = (
            "The error appears after entering the password."
        )
        pending["issue_summary"] = (
            "Customer cannot log in because an error appears after password entry."
        )

        with patch("main._check_duplicate_ticket", return_value=None), \
             patch("main.create_support_ticket", return_value="TKT-TEST123") as mock_create:

            result = self.send_message("customer@example.com")

        self.assertTrue(result["ticket_created"])
        self.assertIn("TKT-TEST123", result["reply"])
        self.assertNotIn(
            "pending_ticket",
            main.conversation_states[self.session_id],
        )

        mock_create.assert_called_once()
        saved_data = mock_create.call_args.kwargs

        self.assertEqual(
            saved_data["customer_message"],
            "My account login is failing.",
        )
        self.assertIn(
            "The error appears after entering the password.",
            saved_data["additional_details"],
        )
        self.assertIn(
            "Confirmed issue summary:",
            saved_data["additional_details"],
        )
        self.assertEqual(
            saved_data["customer_email"],
            "customer@example.com",
        )

    @patch("main.interpret_ticket_message")
    def test_complete_ticket_conversation_end_to_end(self, mock_interpret):

        mock_interpret.side_effect = [
            {
                "action": "ADD_DETAIL",
                "confidence": 0.98,
                "relevant_details": "The error appears after entering the password.",
                "issue_summary": "The customer cannot log in because an error appears after entering the password.",
                "needs_clarification": False,
                "clarification_question": "",
            },
            {
                "action": "ADD_DETAIL",
                "confidence": 0.99,
                "relevant_details": "The issue occurs only on the customer's mobile phone.",
                "issue_summary": "The customer cannot log in because an error appears after entering the password, and the issue occurs only on mobile.",
                "needs_clarification": False,
                "clarification_question": "",
            },
            {
                "action": "COMPLETE",
                "confidence": 1.0,
                "relevant_details": "",
                "issue_summary": "The customer cannot log in because an error appears after entering the password, and the issue occurs only on mobile.",
                "needs_clarification": False,
                "clarification_question": "",
                "information_complete": True,
                "missing_information": [],
            },
        ]

        with patch("main._check_duplicate_ticket", return_value=None), \
             patch("main.create_support_ticket", return_value="TKT-E2E123") as mock_create:

            self.send_message(
                "The error appears after entering my password."
            )
            self.send_message("It happens only on my mobile phone.")

            complete_result = self.send_message("That's all.")

            self.assertTrue(
                complete_result["awaiting_summary_confirmation"]
            )

            summary_result = self.send_message("YES")

            self.assertTrue(summary_result["awaiting_custom_field"])

            ticket_result = self.send_message("customer@example.com")

        self.assertTrue(ticket_result["ticket_created"])
        self.assertEqual(ticket_result["ticket_id"], "TKT-E2E123")

        mock_create.assert_called_once()

        saved_data = mock_create.call_args.kwargs

        self.assertIn(
            "The error appears after entering the password.",
            saved_data["additional_details"],
        )

        self.assertIn(
            "The issue occurs only on the customer's mobile phone.",
            saved_data["additional_details"],
        )

        self.assertIn(
            "Confirmed issue summary:",
            saved_data["additional_details"],
        )

        self.assertEqual(
            saved_data["customer_email"],
            "customer@example.com",
        )

        self.assertNotIn(
            "pending_ticket",
            main.conversation_states[self.session_id],
        )



    def test_timeout_submission_creates_validated_ticket_without_missing_contact(self):
        state = {
            "session_id": self.session_id,
            "company_id": 202,
            "chatbot_id": 101,
            "_timeout_submission": True,
            "pending_ticket": {},
        }
        pending = {
            "original_complaint": "My account login is failing.",
            "issue_summary": "I cannot log in because the app rejects my correct password.",
            "summary_confirmed": True,
            "intent": "ACCOUNT_ISSUE",
            "intervention": "REQUIRED",
            "intervention_confidence": 0.9,
            "timeout_missing_fields": ["Email address"],
        }

        with (
            patch(
                "main._next_missing_ticket_field",
                side_effect=AssertionError(
                    "Timeout submission must not block on unavailable contact fields."
                ),
            ),
            patch("main._check_duplicate_ticket", return_value=None),
            patch("main.create_support_ticket", return_value="TKT-TIMEOUT") as mock_create,
            patch(
                "main._ticket_additional_details_for_storage",
                return_value="Customer information still required: Email address",
            ),
            patch("main._ticket_custom_fields_for_storage", return_value={}),
            patch("main._update_historical_solution_attempt"),
            patch(
                "main._save_and_return",
                return_value={
                    "ticket_created": True,
                    "ticket_id": "TKT-TIMEOUT",
                },
            ),
        ):
            result = main._finish_ticket_creation(
                state,
                [],
                "The customer did not respond before timeout.",
                self.session_id,
                pending,
            )

        self.assertTrue(result["ticket_created"])
        self.assertEqual(result["ticket_id"], "TKT-TIMEOUT")
        self.assertIsNone(mock_create.call_args.kwargs["customer_email"])
        self.assertNotIn("pending_ticket", state)

    def test_robbery_triggers_safety_guidance_before_ticket_creation(self):
        safety_result = {
            "category": "CUSTOMER_ISSUE",
            "safety_concern": True,
            "safety_type": "ROBBERY",
        }

        with patch("main.classify_conversation_turn", return_value=safety_result):
            result = self.send_message(
                "I withdrew 20000 rupees from the ATM yesterday. "
                "Two men wearing black masks pulled the money and escaped on a bike."
            )

        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"],
            "urgent_safety_guidance",
        )
        self.assertEqual(
            result["response_source"],
            "semantic_safety_classification",
        )

    @patch("main.interpret_ticket_message")
    def test_uncertain_reply_to_issue_description_is_saved_as_detail(self, mock_interpret):
        state = main.conversation_states[self.session_id]
        state["history"] = [
            {
                "role": "assistant",
                "content": (
                    "Could you briefly describe what you need help with "
                    "so the team knows how best to assist?"
                ),
            }
        ]
        mock_interpret.return_value = {
            "action": "UNCERTAIN",
            "confidence": 0.2,
            "relevant_details": "",
            "issue_summary": state["pending_ticket"]["issue_summary"],
            "needs_clarification": True,
            "clarification_question": (
                "Could you briefly describe what you need help with?"
            ),
        }

        result = self.send_message(
            "The laptop arrived broken into pieces."
        )

        pending = main.conversation_states[self.session_id]["pending_ticket"]
        self.assertFalse(result["ticket_created"])
        self.assertIn(
            "The laptop arrived broken into pieces.",
            pending.get("additional_details", ""),
        )
        self.assertNotIn(
            "Could you briefly describe what you need help with?",
            result.get("reply", ""),
        )
        self.assertEqual(
            result.get("conversation_status"),
            "collecting_additional_details",
        )

    def test_all_trained_complaint_intents_map_to_ticket_categories(self):
        expected = {
            "cancellation_request": "Order / Cancellation",
            "return_request": "Refunds / Returns",
            "product_issue": "Product / Service Issues",
            "refund_request": "Refunds / Returns",
            "login_issue": "Login / Authentication",
            "payment_issue": "Payment / Billing",
            "order_status_enquiry": "Delivery / Shipping",
            "delivery_issue": "Delivery / Shipping",
            "exchange_request": "Refunds / Returns",
            "general_enquiry": "General Enquiry",
            "warranty_request": "Warranty / Repairs",
            "account_issue": "Account Management",
        }

        for intent, expected_category in expected.items():
            with self.subTest(intent=intent):
                self.assertEqual(
                    main.get_ticket_category(intent),
                    expected_category,
                )

    def test_ticket_category_mapping_is_case_and_separator_insensitive(self):
        self.assertEqual(
            main.get_ticket_category("PRODUCT-ISSUE"),
            "Product / Service Issues",
        )
        self.assertEqual(
            main.get_ticket_category(" Warranty Request "),
            "Warranty / Repairs",
        )

    def test_unknown_ticket_intent_keeps_safe_other_fallback(self):
        self.assertEqual(
            main.get_ticket_category("unseen_intent_label"),
            "Other",
        )


    @patch("services.ticket_conversation_service.conversation_llm")
    def test_investigation_prompt_is_universal_and_not_a_fixed_checklist(self, mock_llm):
        from services.ticket_conversation_service import interpret_ticket_message

        mock_llm.invoke.return_value.content = """
        {
            "action": "ADD_DETAIL",
            "confidence": 0.95,
            "relevant_details": "The service stopped unexpectedly.",
            "issue_summary": "The service stopped unexpectedly.",
            "missing_information": ["When the issue began"],
            "contradictions": [],
            "corrections": [],
            "resolves_pending_contradiction": false,
            "next_question": "When did you first notice the service stopping?",
            "information_complete": false,
            "needs_clarification": false,
            "clarification_question": ""
        }
        """

        result = interpret_ticket_message(
            customer_message="It stopped again this morning.",
            pending_ticket={
                "original_complaint": "The service keeps stopping.",
                "additional_details": "It stopped unexpectedly yesterday.",
                "issue_summary": "The service keeps stopping.",
                "asked_questions": [],
            },
            conversation_history=[
                {"role": "user", "content": "The service keeps stopping."},
                {"role": "assistant", "content": "When did you first notice it?"},
                {"role": "user", "content": "Yesterday."},
            ],
            company_config={"industry": "professional services"},
        )

        prompt = mock_llm.invoke.call_args.args[0]
        self.assertIn("universal customer-support investigation", prompt)
        self.assertIn("Do not use a fixed checklist", prompt)
        self.assertIn("information_complete=true", prompt)
        self.assertNotIn("outer packaging", prompt)
        self.assertNotIn("duplicate-charge complaint", prompt)
        self.assertEqual(result["action"], "ADD_DETAIL")
        self.assertEqual(
            result["next_question"],
            "When did you first notice the service stopping?",
        )


    @patch("main.interpret_ticket_message")
    def test_sufficient_information_uses_professional_summary_invitation(self, mock_interpret):
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.98,
            "relevant_details": "The outage affects all users.",
            "issue_summary": (
                "The service is unavailable to all users since this morning."
            ),
            "missing_information": [],
            "next_question": "",
            "information_complete": True,
            "needs_clarification": False,
            "clarification_question": "",
        }

        result = self.send_message("It affects all users.")

        self.assertIn(
            "When you are ready, I can present it for your review.",
            result["reply"],
        )
        self.assertNotIn("I'm done", result["reply"])
        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"],
            "collecting_additional_details",
        )

if __name__ == "__main__":
    unittest.main(verbosity=2)
