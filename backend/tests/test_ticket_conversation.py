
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
            name="Nova",
            is_active=True,
        )

        configuration = SimpleNamespace(
            bot_name="Test Support Bot",
            what_this_bot_helps_with="Electronics products including laptops, smartphones, headphones and accessories.",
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

        self.transcript_load_patcher = patch(
            "main.get_chat_session_history", return_value=[]
        )
        self.transcript_load_patcher.start()
        self.transcript_save_patcher = patch(
            "main.save_chat_session_exchange"
        )
        self.transcript_save_patcher.start()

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

        # Domain validation is isolated from live Gemini calls in workflow
        # tests; individual domain regression tests override this mock.
        self.domain_patcher = patch(
            "main._check_company_domain",
            return_value={
                "decision": "IN_DOMAIN",
                "reason": "Mocked in-domain company scope for this test.",
            },
        )
        self.domain_patcher.start()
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
        self.domain_patcher.stop()
        self.gemini_patcher.stop()
        self.logging_patcher.stop()
        self.transcript_load_patcher.stop()
        self.transcript_save_patcher.stop()
        self.db_patcher.stop()

    def send_message(self, message):
        return main.chat({
            "message": message,
            "session_id": self.session_id,
            "bot_public_id": self.bot_public_id,
        })

    @patch("main._classify_issue")
    def test_purchase_context_is_preserved_when_next_turn_reports_damage(
        self, mock_classify_issue
    ):
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state.pop("issue_messages", None)
        state.pop("awaiting_issue_details", None)
        mock_classify_issue.return_value = (
            {"intent": "PRODUCT_ISSUE", "confidence": 0.95},
            {"intervention": "AI_ASSISTED_HUMAN_REQUIRED", "confidence": 0.9},
        )

        with patch(
            "main.classify_conversation_turn",
            side_effect=[
                {
                    "category": "PURCHASE_CONTEXT",
                    "safety_concern": False,
                    "safety_type": "",
                },
                {
                    "category": "CUSTOMER_ISSUE",
                    "safety_concern": False,
                    "safety_type": "",
                },
            ],
        ), patch(
            "main.classify_first_level_intent",
            return_value={
                "intent": "GENERAL_QUERY",
                "confidence": 0.95,
                "margin": 0.5,
                "uncertain": False,
            },
        ):
            first = self.send_message("I have ordered a laptop.")
            self.assertEqual(
                first["conversation_status"], "clarifying_purchase_context"
            )

            second = self.send_message("It is broken.")

        pending = state["pending_ticket"]
        self.assertIn("ordered a laptop", pending["original_complaint"].lower())
        self.assertIn("it is broken", pending["original_complaint"].lower())
        self.assertIn("ordered a laptop", state["last_customer_complaint"].lower())
        self.assertFalse(second["ticket_created"])
        self.assertNotEqual(
            second["conversation_status"], "domain_clarification_required"
        )
        self.assertFalse(state.get("purchase_context_active"))
        self.assertNotIn("purchase_context_messages", state)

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
        pending["summary_confirmed"] = True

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

        main.conversation_states[self.session_id]["pending_ticket"]["customer_email"] = "customer@example.com"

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

            ticket_result = self.send_message("YES")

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

        self.assertTrue(result["awaiting_custom_field"])
        self.assertIn("email address", result["reply"].lower())
        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"],
            "collecting_ticket_information",
        )


    @patch("main._check_company_domain")
    @patch("main.interpret_ticket_message")
    def test_active_ticket_rejects_explicitly_out_of_domain_followup(
        self, mock_interpret, mock_domain
    ):
        mock_domain.return_value = {
            "decision": "OUT_OF_DOMAIN",
            "reason": "Ice cream is unrelated to the electronics support scope.",
        }
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.98,
            "relevant_details": "The customer ordered ice cream.",
            "issue_summary": "The customer received the wrong ice cream.",
            "needs_clarification": False,
            "clarification_question": "",
        }

        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["original_complaint"] = (
            "I ordered a product but received a different product."
        )
        pending["issue_summary"] = pending["original_complaint"]

        result = self.send_message(
            "I ordered vanilla ice cream but received chocolate ice cream."
        )

        self.assertEqual(result["conversation_status"], "out_of_domain")
        self.assertFalse(result["ticket_created"])
        self.assertNotIn(
            "pending_ticket",
            main.conversation_states[self.session_id],
        )
        mock_interpret.assert_called_once()
        mock_domain.assert_called_once()

    @patch("main.generate_llm_response", return_value="Which product did you receive?")
    @patch("main._check_company_domain")
    @patch("main.interpret_ticket_message")
    def test_active_ticket_pauses_for_domain_clarification(
        self, mock_interpret, mock_domain, mock_generate
    ):
        mock_domain.return_value = {
            "decision": "UNCERTAIN",
            "reason": "The product has not been identified.",
        }
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.90,
            "relevant_details": "The customer received the wrong product.",
            "issue_summary": "The customer received the wrong product.",
            "needs_clarification": False,
            "clarification_question": "",
        }

        result = self.send_message(
            "I received the wrong product."
        )

        self.assertEqual(
            result["conversation_status"],
            "domain_clarification_required",
        )
        self.assertFalse(result["ticket_created"])
        self.assertIn("which product did you receive", result["reply"].lower())
        self.assertNotIn("email address", result["reply"].lower())
        mock_interpret.assert_called_once()
        mock_domain.assert_called_once()

    @patch("main._check_company_domain")
    @patch("main.interpret_ticket_message")
    def test_active_electronics_issue_continues_when_domain_is_confirmed(
        self, mock_interpret, mock_domain
    ):
        mock_domain.return_value = {
            "decision": "IN_DOMAIN",
            "reason": "The laptop issue matches the configured electronics scope.",
        }
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.98,
            "relevant_details": "The laptop screen is cracked.",
            "issue_summary": "The customer's laptop screen is cracked.",
            "missing_information": ["Whether the display still works"],
            "next_question": "Does the laptop display still turn on?",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
        }

        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["original_complaint"] = "My laptop is damaged."
        pending["issue_summary"] = pending["original_complaint"]

        result = self.send_message("The screen is cracked.")

        self.assertEqual(
            result["conversation_status"],
            "collecting_additional_details",
        )
        self.assertEqual(
            result["reply"],
            "Does the laptop display still turn on?",
        )
        self.assertFalse(result["ticket_created"])
        mock_domain.assert_called_once()
        mock_interpret.assert_called_once()

    def test_vague_help_uses_semantic_clarification_without_ticket_intake(self):
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        main.classify_conversation_turn.return_value = {
            "category": "UNCERTAIN",
            "confidence": 0.98,
            "needs_clarification": True,
            "clarification_question": "Of course. What would you like help with?",
            "safety_concern": False,
            "safety_type": "",
        }

        with patch(
            "main.classify_first_level_intent",
            return_value={
                "intent": "BUSINESS_ENQUIRY",
                "confidence": 0.91,
                "margin": 0.30,
                "uncertain": False,
            },
        ):
            result = self.send_message("I need help")

        self.assertEqual(
            result["conversation_status"], "clarifying_support_issue"
        )
        self.assertTrue(state.get("awaiting_issue_details"))
        self.assertFalse(result["ticket_created"])
        self.assertNotIn("pending_ticket", state)
        self.assertIn("what would you like help with", result["reply"].lower())

    def test_payment_topic_uses_semantic_followup_without_product_assumption(self):
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        main.classify_conversation_turn.return_value = {
            "category": "CUSTOMER_ISSUE",
            "confidence": 0.98,
            "needs_clarification": True,
            "clarification_question": (
                "What happened with the payment? Was it declined, deducted "
                "without confirmation, or charged incorrectly?"
            ),
            "safety_concern": False,
            "safety_type": "",
        }

        with patch(
            "main.classify_first_level_intent",
            return_value={
                "intent": "CUSTOMER_SUPPORT",
                "confidence": 0.91,
                "margin": 0.30,
                "uncertain": False,
            },
        ):
            result = self.send_message("I have some issue related to payment")

        self.assertEqual(
            result["conversation_status"], "clarifying_support_issue"
        )
        self.assertFalse(result["ticket_created"])
        self.assertNotIn("pending_ticket", state)
        self.assertIn("what happened with the payment", result["reply"].lower())
        self.assertNotIn("laptop", result["reply"].lower())
        self.assertNotIn("smartphone", result["reply"].lower())

    @patch("main.generate_llm_response", return_value="Which product did you order?")
    @patch("main._check_company_domain")
    def test_uncertain_domain_clarification_preserves_all_customer_turns(
        self, mock_domain, mock_generate
    ):
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        main.classify_conversation_turn.side_effect = [
            {
                "category": "UNCERTAIN",
                "needs_clarification": True,
                "clarification_question": "What would you like help with?",
                "safety_concern": False,
                "safety_type": "",
            },
            {
                "category": "UNCERTAIN",
                "needs_clarification": True,
                "clarification_question": "Could you explain what kind of problem you are facing?",
                "safety_concern": False,
                "safety_type": "",
            },
            {
                "category": "CUSTOMER_ISSUE",
                "needs_clarification": False,
                "clarification_question": "",
                "safety_concern": False,
                "safety_type": "",
            },
        ]
        mock_domain.return_value = {
            "decision": "UNCERTAIN",
            "reason": "The exact ordered and received products are unknown.",
        }

        with patch(
            "main.classify_first_level_intent",
            return_value={
                "intent": "BUSINESS_ENQUIRY",
                "confidence": 0.91,
                "margin": 0.30,
                "uncertain": False,
            },
        ):
            first = self.send_message("I need help")
            second = self.send_message("I have some problems \\")
            third = self.send_message(
                "I ordered a product but received another"
            )

        self.assertEqual(first["conversation_status"], "clarifying_support_issue")
        self.assertEqual(second["conversation_status"], "clarifying_support_issue")
        self.assertEqual(
            third["conversation_status"], "domain_clarification_required"
        )
        self.assertTrue(state.get("awaiting_issue_details"))
        self.assertEqual(
            state["issue_messages"],
            [
                "I need help",
                "I have some problems \\",
                "I ordered a product but received another",
            ],
        )
        self.assertIn("which product did you order", third["reply"].lower())
        self.assertFalse(third["ticket_created"])
        self.assertNotIn("pending_ticket", state)
        self.assertEqual(mock_domain.call_count, 1)
        self.assertIn(
            "I need help I have some problems \\ I ordered a product but received another",
            mock_domain.call_args.args[0],
        )

    @patch("main.generate_llm_response", return_value="Which product did you order?")
    @patch("main._check_company_domain")
    def test_out_of_domain_clarification_clears_pending_intake_without_contact(
        self, mock_domain, mock_generate
    ):
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        main.classify_conversation_turn.side_effect = [
            {
                "category": "UNCERTAIN",
                "needs_clarification": True,
                "clarification_question": "What would you like help with?",
                "safety_concern": False,
                "safety_type": "",
            },
            {
                "category": "CUSTOMER_ISSUE",
                "needs_clarification": False,
                "clarification_question": "",
                "safety_concern": False,
                "safety_type": "",
            },
            {
                "category": "CUSTOMER_ISSUE",
                "needs_clarification": False,
                "clarification_question": "",
                "safety_concern": False,
                "safety_type": "",
            },
        ]
        mock_domain.side_effect = [
            {
                "decision": "UNCERTAIN",
                "reason": "The product is not identified.",
            },
            {
                "decision": "OUT_OF_DOMAIN",
                "reason": "Ice cream is outside Nova's electronics scope.",
            },
        ]

        with patch(
            "main.classify_first_level_intent",
            return_value={
                "intent": "BUSINESS_ENQUIRY",
                "confidence": 0.91,
                "margin": 0.30,
                "uncertain": False,
            },
        ):
            self.send_message("I need help")
            self.send_message("I ordered a product but received another")
            result = self.send_message(
                "I ordered vanilla ice cream and received chocolate ice cream"
            )

        self.assertEqual(result["conversation_status"], "out_of_domain")
        self.assertFalse(result["ticket_created"])
        self.assertFalse(result.get("awaiting_email", False))
        self.assertFalse(state.get("awaiting_issue_details", False))
        self.assertEqual(state.get("issue_messages"), [])
        self.assertNotIn("pending_ticket", state)
        self.assertIn("electronics", result["reply"].lower())

    @patch("main._start_ticket_collection")
    @patch("main._classify_issue")
    @patch("main._check_company_domain")
    def test_in_domain_product_clarification_continues_with_full_complaint(
        self, mock_domain, mock_classify_issue, mock_start_collection
    ):
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        main.classify_conversation_turn.side_effect = [
            {
                "category": "UNCERTAIN",
                "needs_clarification": True,
                "clarification_question": "What would you like help with?",
                "safety_concern": False,
                "safety_type": "",
            },
            {
                "category": "CUSTOMER_ISSUE",
                "needs_clarification": False,
                "clarification_question": "",
                "safety_concern": False,
                "safety_type": "",
            },
            {
                "category": "CUSTOMER_ISSUE",
                "needs_clarification": False,
                "clarification_question": "",
                "safety_concern": False,
                "safety_type": "",
            },
        ]
        mock_domain.side_effect = [
            {
                "decision": "UNCERTAIN",
                "reason": "The product is not identified.",
            },
            {
                "decision": "IN_DOMAIN",
                "reason": "Laptop and smartphone are within Nova's electronics scope.",
            },
        ]
        mock_classify_issue.return_value = (
            {"intent": "PRODUCT_ISSUE"},
            {"intervention": "AI_ASSISTED_HUMAN_REQUIRED", "confidence": 0.9},
        )
        mock_start_collection.return_value = {
            "reply": "What happened with the products?",
            "ticket_created": False,
            "conversation_status": "collecting_additional_details",
        }

        with patch(
            "main.classify_first_level_intent",
            return_value={
                "intent": "BUSINESS_ENQUIRY",
                "confidence": 0.91,
                "margin": 0.30,
                "uncertain": False,
            },
        ):
            self.send_message("I need help")
            self.send_message("I ordered a product but received another")
            result = self.send_message(
                "I ordered a laptop but received a smartphone"
            )

        self.assertEqual(
            result["conversation_status"], "collecting_additional_details"
        )
        self.assertFalse(result["ticket_created"])
        self.assertEqual(mock_domain.call_count, 2)
        mock_classify_issue.assert_called_once()
        complaint = mock_classify_issue.call_args.args[0]
        self.assertIn("I ordered a product but received another", complaint)
        self.assertIn("I ordered a laptop but received a smartphone", complaint)
        self.assertEqual(mock_start_collection.call_args.args[3], complaint)
        self.assertNotIn("domain_validated_complaint", state)

    @patch("main.generate_llm_response", return_value="Which product did you receive?")
    @patch("main._check_company_domain")
    def test_new_vague_wrong_item_complaint_does_not_collect_contact_details(
        self, mock_domain, mock_generate
    ):
        mock_domain.return_value = {
            "decision": "UNCERTAIN",
            "reason": "The actual product has not been identified.",
        }
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []

        result = self.send_message(
            "I ordered a product but received another product."
        )

        self.assertEqual(
            result["conversation_status"],
            "domain_clarification_required",
        )
        self.assertFalse(result["ticket_created"])
        self.assertFalse(result.get("awaiting_email", False))
        self.assertFalse(result.get("awaiting_custom_field", False))
        self.assertNotIn("pending_ticket", state)
        self.assertIn("which product did you receive", result["reply"].lower())

    @patch("main._check_company_domain")
    def test_product_purchase_statement_does_not_start_ticket_intake(
        self, mock_domain
    ):
        mock_domain.return_value = {
            "decision": "IN_DOMAIN",
            "reason": "Laptop is within the company's electronics scope.",
        }
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        state.pop("awaiting_issue_details", None)

        vague = self.send_message("I have some problems.")
        self.assertEqual(
            vague["conversation_status"], "clarifying_support_issue"
        )

        result = self.send_message("I have ordered a laptop.")

        self.assertEqual(
            result["conversation_status"], "clarifying_support_issue"
        )
        self.assertFalse(result["ticket_created"])
        self.assertFalse(result.get("awaiting_email", False))
        self.assertNotIn("pending_ticket", state)
        self.assertIn("what is going wrong", result["reply"].lower())

    @patch("main.generate_llm_response", return_value="Which product or service are you trying to use?")
    @patch("main._check_company_domain")
    def test_new_unrelated_problem_does_not_get_wrong_order_followup(
        self, mock_domain, mock_generate
    ):
        mock_domain.return_value = {
            "decision": "UNCERTAIN",
            "reason": "The customer has not identified the electronics product or issue.",
        }
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)
        state["issue_messages"] = []
        state.pop("awaiting_issue_details", None)

        result = self.send_message("I have another problem.")

        self.assertEqual(
            result["conversation_status"],
            "domain_clarification_required",
        )
        self.assertFalse(result["ticket_created"])
        self.assertNotIn("pending_ticket", state)
        self.assertIn("product or service", result["reply"].lower())
        self.assertNotIn("which exact product did you order", result["reply"].lower())

    @patch("services.llm_service.conversation_llm")
    def test_company_domain_validator_returns_structured_out_of_domain_result(
        self, mock_llm
    ):
        from services.llm_service import validate_company_domain

        mock_llm.invoke.return_value.content = """
        {
            "decision": "OUT_OF_DOMAIN",
            "reason": "Ice cream is not part of the configured electronics business."
        }
        """

        result = validate_company_domain(
            customer_message=(
                "I ordered vanilla ice cream but received chocolate ice cream."
            ),
            company_config={
                "company_name": "Nova",
                "what_this_bot_helps_with": (
                    "Electronics products including laptops, smartphones, "
                    "headphones and accessories."
                ),
                "about_business": "Electronics retailer and support provider.",
            },
            conversation_history=[],
        )

        prompt = mock_llm.invoke.call_args.args[0]
        self.assertIn("active company's configuration", prompt.lower())
        self.assertIn("ice-cream order", prompt.lower())
        self.assertEqual(result["decision"], "OUT_OF_DOMAIN")
        self.assertIn("Ice cream", result["reason"])







    def test_order_id_reply_is_saved_without_restarting_ticket_flow(self):
        state = main.conversation_states[self.session_id]
        state["pending_ticket"] = {
            "original_complaint": "My new laptop arrived broken into two pieces.",
            "additional_details": "",
            "detail_messages": [],
            "issue_summary": "My new laptop arrived broken into two pieces.",
            "intent": "PRODUCT_ISSUE",
            "intervention": "REQUIRED",
            "intervention_confidence": 0.9,
            "step": "additional_details",
        }
        state["history"] = [
            {"role": "assistant", "content": "Please share your order ID."}
        ]

        result = self.send_message("od111111111123")

        pending = state["pending_ticket"]
        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            pending["custom_fields"]["order_number"], "od111111111123"
        )
        self.assertEqual(
            pending["custom_fields"]["order_id"], "od111111111123"
        )
        self.assertIn("shipping box", result["reply"].lower())
        self.assertEqual(pending["step"], "additional_details")



    @patch("main.generate_llm_response", return_value="Which account or app are you trying to sign in to?")
    def test_first_investigation_question_is_selected_by_llm_from_full_context(
        self, mock_generate
    ):
        history = [
            {"role": "user", "content": "I need some help."},
            {"role": "assistant", "content": "What do you need help with?"},
            {"role": "user", "content": "I cannot log in."},
        ]
        question = main._first_investigation_question(
            "I cannot log in.",
            conversation_history=history,
            company_id=42,
        )
        self.assertEqual(question, "Which account or app are you trying to sign in to?")
        kwargs = mock_generate.call_args.kwargs
        self.assertEqual(kwargs["conversation_history"], history)
        self.assertEqual(kwargs["company_id"], 42)
        self.assertEqual(kwargs["intent"], "customer_issue")
        self.assertIn("fixed", kwargs["context"].lower())
        self.assertIn("already explained", kwargs["context"].lower())

    @patch("main.generate_llm_response", side_effect=RuntimeError("LLM unavailable"))
    def test_first_investigation_question_has_safe_fallback(self, mock_generate):
        question = main._first_investigation_question("I cannot log in.")
        self.assertIn("most important detail", question.lower())
        self.assertEqual(mock_generate.call_count, 1)

    @patch("main.generate_llm_response", return_value="Which company account or service are you trying to access?")
    def test_company_scope_clarification_uses_llm_without_reasking_issue(
        self, mock_generate
    ):
        history = [{"role": "user", "content": "I cannot log in."}]
        question = main._company_scope_clarification_question(
            "I cannot log in.",
            conversation_history=history,
            company_id=42,
        )
        self.assertIn("which company account", question.lower())
        kwargs = mock_generate.call_args.kwargs
        self.assertEqual(kwargs["conversation_history"], history)
        self.assertEqual(kwargs["company_id"], 42)
        self.assertIn("do not ask them to explain", kwargs["context"].lower())


    @patch("services.llm_service.conversation_llm")
    def test_login_failure_is_semantically_recognized_as_a_real_issue(
        self, mock_llm
    ):
        from services.llm_service import classify_conversation_turn

        mock_llm.invoke.return_value.content = """
        {
            "category": "CUSTOMER_ISSUE",
            "confidence": 0.98,
            "reason": "The customer cannot sign in.",
            "issue_summary": "The customer cannot log in.",
            "needs_clarification": true,
            "clarification_question": "Which account, app, or website are you trying to sign in to?",
            "safety_concern": false,
            "safety_type": ""
        }
        """
        history = [
            {"role": "user", "content": "I need some help."},
            {"role": "assistant", "content": "What do you need help with?"},
            {"role": "user", "content": "I have some issue."},
            {"role": "assistant", "content": "What issue are you experiencing?"},
        ]
        result = classify_conversation_turn(
            customer_message="I cannot log in.",
            conversation_history=history,
            conversation_state={"issue_messages": ["I have some issue."]},
        )
        prompt = mock_llm.invoke.call_args.args[0]
        self.assertEqual(result["category"], "CUSTOMER_ISSUE")
        self.assertTrue(result["needs_clarification"])
        self.assertIn("cannot log in", prompt.lower())
        self.assertIn("which one they are trying", prompt.lower())
        self.assertIn("I have some issue.", prompt)
    @patch("main._next_missing_ticket_field")
    @patch("main._ask_for_ticket_field")
    def test_start_collection_requests_category_required_field_immediately(
        self, mock_ask, mock_next_field
    ):
        required_order = {
            "key": "order_number",
            "label": "Order Number",
            "type": "text",
            "required": True,
            "prompt": "Could you please provide your order number?",
        }
        mock_next_field.return_value = required_order
        mock_ask.return_value = {
            "reply": required_order["prompt"],
            "ticket_created": False,
            "awaiting_custom_field": True,
        }
        state = main.conversation_states[self.session_id]
        state.pop("pending_ticket", None)

        result = main._start_ticket_collection(
            state, [], "My order arrived damaged.",
            "My order arrived damaged.", "DELIVERY_ISSUE",
            "AI_ASSISTED_HUMAN_REQUIRED", 0.9,
            "What happened to the order?",
        )

        self.assertTrue(result["awaiting_custom_field"])
        # _ask_for_ticket_field is mocked in this unit test, so it cannot
        # mutate pending_ticket["step"]; verify the real orchestration contract
        # by checking that the required field was handed to that helper.
        self.assertEqual(result["reply"], required_order["prompt"])
        mock_next_field.assert_called_once_with(
            state["pending_ticket"],
            state.get("company_id"),
            include_optional=False,
        )
        mock_ask.assert_called_once()
        self.assertEqual(mock_ask.call_args.args[-1]["key"], "order_number")

    @patch("main.generate_llm_response")
    def test_third_human_request_marks_human_handoff_without_exposing_count(
        self, mock_response
    ):
        mock_response.return_value = (
            "I'll prepare this for our human support team. "
            "Was the damage present when the package arrived?"
        )
        state = main.conversation_states[self.session_id]
        pending = state["pending_ticket"]
        pending["customer_email"] = "customer@example.com"
        pending["original_complaint"] = "My laptop arrived damaged."
        pending["issue_summary"] = pending["original_complaint"]
        pending["asked_questions"] = ["What happened to the laptop?"]
        state["customer_email"] = "customer@example.com"
        state["human_escalation_count"] = 2
        main.classify_conversation_turn.return_value = {
            "category": "HUMAN_SUPPORT_REQUEST",
            "safety_concern": False,
            "safety_type": "",
        }

        result = self.send_message("I still want a human agent.")

        self.assertTrue(state["human_escalation_triggered"])
        self.assertEqual(state["human_escalation_count"], 3)
        self.assertEqual(pending["intervention"], "HUMAN_ONLY")
        self.assertFalse(result["ticket_created"])
        self.assertNotIn("3 times", result["reply"].lower())
        self.assertNotIn("(3/3)", result["reply"].lower())
        self.assertIn("human support", result["reply"].lower())
        self.assertIn("?", result["reply"])



    @patch("main.interpret_ticket_message")
    def test_repeated_explanation_is_not_saved_as_new_investigation_detail(
        self, mock_interpret
    ):
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.96,
            "relevant_details": "The customer already explained the issue.",
            "issue_summary": "Customer ordered Model A but received Model B.",
            "missing_information": ["What the order confirmation shows"],
            "next_question": "",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
        }
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["original_complaint"] = (
            "I ordered a Model A laptop but received a Model B laptop."
        )
        pending["issue_summary"] = pending["original_complaint"]

        result = self.send_message("I told you already what happened.")

        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"], "collecting_additional_details"
        )
        self.assertEqual(pending["detail_messages"], [])
        self.assertIn("don't need to repeat", result["reply"].lower())

    @patch("main.interpret_ticket_message")
    def test_generic_not_working_symptom_cannot_complete_investigation(
        self, mock_interpret
    ):
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.99,
            "relevant_details": "The laptop is not working.",
            "issue_summary": "Customer's laptop is not working.",
            "missing_information": ["what happens when the customer tries to use the laptop"],
            "next_question": "What happens when you try to turn the laptop on or use it?",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
            "contradictions": [],
            "corrections": [],
        }
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["customer_email"] = "customer@example.com"
        main.conversation_states[self.session_id]["customer_email"] = "customer@example.com"
        pending["original_complaint"] = "I ordered a laptop."
        pending["issue_summary"] = pending["original_complaint"]
        pending["detail_messages"] = []
        pending["additional_details"] = ""
        pending["step"] = "additional_details"

        result = self.send_message("The laptop is not working.")

        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"], "collecting_additional_details"
        )
        self.assertNotIn("awaiting_summary_confirmation", result)
        self.assertIn("what happens when you try to turn the laptop on", result["reply"].lower())

    @patch("main.interpret_ticket_message")
    def test_model_identifier_alone_cannot_complete_damage_investigation(
        self, mock_interpret
    ):
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.99,
            "relevant_details": "Model A",
            "issue_summary": "The customer's laptop is broken. Model A.",
            "missing_information": ["which components are damaged and whether the laptop powers on"],
            "next_question": "Which parts are damaged, and does the laptop still power on?",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
            "contradictions": [],
            "corrections": [],
        }
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["customer_email"] = "customer@example.com"
        main.conversation_states[self.session_id]["customer_email"] = "customer@example.com"
        pending["original_complaint"] = "My laptop is broken into two pieces."
        pending["issue_summary"] = pending["original_complaint"]
        pending["detail_messages"] = []
        pending["additional_details"] = ""
        pending["step"] = "additional_details"

        result = self.send_message("Model A")

        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"], "collecting_additional_details"
        )
        self.assertNotIn("awaiting_summary_confirmation", result)
        self.assertIn("which parts are damaged", result["reply"].lower())
        self.assertIn("does the laptop still power on", result["reply"].lower())

    def test_ticket_creation_guard_displays_summary_before_creating(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["summary_confirmed"] = False
        pending["step"] = "additional_details"

        result = main._finish_ticket_creation(
            main.conversation_states[self.session_id],
            main.conversation_states[self.session_id]["history"],
            "Create the ticket now",
            self.session_id,
            pending,
        )

        self.assertFalse(result["ticket_created"])
        self.assertTrue(result.get("awaiting_additional_details"))
        self.assertEqual(pending["step"], "awaiting_anything_else")
        self.assertIn("anything else", result["reply"].lower())
        self.assertIn("reply no", result["reply"].lower())

    def test_immediate_human_ticket_request_does_not_bypass_summary(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["human_support_requested"] = True
        pending["step"] = "additional_details"

        result = self.send_message("Please raise the ticket now.")

        self.assertFalse(result["ticket_created"])
        self.assertNotIn("summary_confirmed", pending)
        self.assertEqual(pending["step"], "additional_details")
        self.assertIn("accurate summary", result["reply"].lower())

    @patch("main.interpret_ticket_message")
    def test_im_done_cannot_complete_investigation_without_any_new_detail(
        self, mock_interpret
    ):
        mock_interpret.return_value = {
            "action": "COMPLETE",
            "confidence": 0.99,
            "relevant_details": "",
            "issue_summary": "Customer ordered Model A but received Model B.",
            "missing_information": [],
            "next_question": "",
            "information_complete": True,
            "needs_clarification": False,
            "clarification_question": "",
        }
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending["original_complaint"] = (
            "I ordered a Model A laptop but received a Model B laptop."
        )
        pending["issue_summary"] = pending["original_complaint"]
        pending["detail_messages"] = []
        pending["additional_details"] = ""

        with patch(
            "main.generate_llm_response",
            return_value="Could you share the order confirmation details so we can verify which model was sent?",
        ):
            result = self.send_message("I'm done.")

        self.assertFalse(result["ticket_created"])
        self.assertEqual(
            result["conversation_status"], "collecting_additional_details"
        )
        self.assertEqual(pending["step"], "additional_details")
        self.assertIn("order confirmation", result["reply"].lower())
        self.assertNotIn("awaiting_summary_confirmation", result)


    @patch("main.SessionLocal")
    def test_order_field_configured_under_delivery_applies_to_purchased_damaged_product(
        self, mock_session_local
    ):
        configured_order_field = {
            "key": "order_number",
            "label": "Order Number",
            "type": "text",
            "required": True,
            "prompt": "Could you provide your order number?",
        }
        row = SimpleNamespace(configuration={
            "global_fields": [{
                "key": "email", "label": "Email", "type": "email",
                "required": True, "prompt": "Email?",
            }],
            "categories": [{
                "key": "delivery_shipping",
                "label": "Delivery / Shipping",
                "fields": [configured_order_field],
            }],
        })
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = row
        mock_session_local.return_value = db

        fields = main._get_ticket_intake_fields(
            202,
            "PRODUCT_ISSUE",
            "I bought a laptop and it arrived damaged.",
        )

        order_field = next(
            field for field in fields if field.get("key") == "order_number"
        )
        self.assertTrue(order_field["required"])
        self.assertEqual(order_field["prompt"], configured_order_field["prompt"])

    @patch("main.interpret_ticket_message")
    def test_severe_laptop_damage_requires_distinct_diagnostic_followups(
        self, mock_interpret
    ):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending.update({
            "original_complaint": "The laptop I ordered is broken into two pieces.",
            "issue_summary": "The laptop I ordered is broken into two pieces.",
            "additional_details": "",
            "detail_messages": [],
            "asked_questions": [],
            "customer_email": "customer@example.com",
            "step": "additional_details",
        })
        main.conversation_states[self.session_id]["customer_email"] = "customer@example.com"
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.95,
            "relevant_details": "The laptop is damaged.",
            "issue_summary": "The ordered laptop is broken into two pieces.",
            "missing_information": ["which parts are damaged and whether the laptop can still power on"],
            "next_question": "I understand it is badly damaged. Which parts are damaged, and does it still power on?",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
        }

        first = self.send_message("No, it is damaged.")
        self.assertFalse(first["ticket_created"])
        self.assertIn("which parts", first["reply"].lower())
        self.assertNotIn("awaiting_summary_confirmation", first)

        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.95,
            "relevant_details": (
                "The screen and hinge have separated and it will not power on."
            ),
            "issue_summary": (
                "The ordered laptop is broken into two pieces; the screen and "
                "hinge have separated and it will not power on."
            ),
            "missing_information": ["whether the damage was already present when the laptop was delivered"],
            "next_question": "Was the laptop already damaged when it was delivered, or did the damage happen after you received it?",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
        }
        second = self.send_message(
            "The screen and hinge have separated and it will not power on."
        )
        self.assertFalse(second["ticket_created"])
        self.assertIn("delivered", second["reply"].lower())
        self.assertNotIn("awaiting_summary_confirmation", second)

    @patch("main.interpret_ticket_message")
    @patch("main._next_missing_ticket_field")
    def test_order_field_is_requested_when_purchase_context_emerges_mid_investigation(
        self, mock_next_field, mock_interpret
    ):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending.update({
            "original_complaint": "The product is broken.",
            "issue_summary": "The product is broken.",
            "additional_details": "",
            "detail_messages": [],
            "intent": "PRODUCT_ISSUE",
            "customer_email": "customer@example.com",
            "step": "additional_details",
        })
        main.conversation_states[self.session_id]["customer_email"] = "customer@example.com"
        order_field = {
            "key": "order_number",
            "label": "Order Number",
            "type": "text",
            "required": True,
            "prompt": "Could you please provide your order number?",
        }
        mock_next_field.return_value = order_field
        mock_interpret.return_value = {
            "action": "ADD_DETAIL",
            "confidence": 0.96,
            "relevant_details": "The laptop I ordered is broken into two pieces.",
            "issue_summary": "The ordered laptop is broken into two pieces.",
            "missing_information": ["order number"],
            "next_question": "",
            "information_complete": False,
            "needs_clarification": False,
            "clarification_question": "",
        }

        first = self.send_message(
            "The laptop I ordered is broken into two pieces."
        )
        self.assertTrue(first["awaiting_custom_field"])
        self.assertEqual(first["reply"], order_field["prompt"])
        self.assertEqual(pending["intake_stage"], "investigation")

        with patch(
            "main._get_ticket_intake_fields",
            return_value=[
                {"key": "email", "type": "email", "required": True},
                order_field,
            ],
        ):
            with patch(
                "main.generate_llm_response",
                return_value="Which parts of the laptop are damaged, and can it still power on?",
            ) as mock_followup:
                second = self.send_message("ORD-123456")


        self.assertFalse(second["ticket_created"])
        self.assertEqual(
            pending["custom_fields"]["order_number"], "ORD-123456"
        )
        self.assertIn("which parts", second["reply"].lower())
        self.assertEqual(pending["step"], "additional_details")
        self.assertEqual(
            mock_followup.call_args.kwargs["conversation_history"][-1]["content"],
            "Could you please provide your order number?",
        )
        self.assertIn(
            "ORD-123456",
            mock_followup.call_args.kwargs["customer_message"],
        )

    def test_invalid_investigation_json_preserves_customer_answer(self):
        from services import ticket_conversation_service as service

        response = SimpleNamespace(content="This is not valid JSON")
        with patch.object(
            service,
            "conversation_llm",
            SimpleNamespace(invoke=MagicMock(return_value=response)),
        ):
            result = service.interpret_ticket_message(
                customer_message="The screen is cracked.",
                pending_ticket={
                    "original_complaint": "My laptop arrived damaged.",
                    "additional_details": "",
                    "issue_summary": "My laptop arrived damaged.",
                },
                conversation_history=[
                    {"role": "assistant", "content": "Which part is damaged?"}
                ],
            )

        self.assertEqual(result["action"], "ADD_DETAIL")
        self.assertEqual(result["relevant_details"], "The screen is cracked.")
        self.assertFalse(result["needs_clarification"])
        self.assertFalse(result["information_complete"])

    @patch("services.llm_service.conversation_llm")
    def test_missing_semantic_sufficiency_defaults_to_safe_clarification(self, mock_llm):
        from services import llm_service

        mock_llm.invoke.return_value = SimpleNamespace(
            content='{"category":"CUSTOMER_ISSUE","confidence":0.94}'
        )
        result = llm_service.classify_conversation_turn(
            customer_message="I have some issue",
            conversation_history=[],
            conversation_state={},
        )
        self.assertEqual(result["category"], "CUSTOMER_ISSUE")
        self.assertTrue(result["needs_clarification"])

        mock_llm.invoke.return_value = SimpleNamespace(
            content='{"category":"PRODUCT_ENQUIRY","confidence":0.94}'
        )
        result = llm_service.classify_conversation_turn(
            customer_message="Tell me about your products",
            conversation_history=[],
            conversation_state={},
        )
        self.assertEqual(result["category"], "PRODUCT_ENQUIRY")
        self.assertFalse(result["needs_clarification"])




    def test_nothing_is_not_added_to_the_ticket_summary(self):
        pending = main.conversation_states[self.session_id]["pending_ticket"]
        pending.update({
            "original_complaint": "My payment was debited twice for a laptop order.",
            "issue_summary": "My payment was debited twice for a laptop order.",
            "additional_details": "",
            "detail_messages": [],
            "step": "awaiting_anything_else",
        })

        result = self.send_message("nothing")

        self.assertTrue(result["awaiting_summary_confirmation"])
        self.assertNotIn("Additional information: nothing", result["reply"])
        self.assertNotIn("nothing", pending["issue_summary"].lower())

    def test_ticket_interpreter_prompt_uses_contextual_human_tone(self):
        from services import ticket_conversation_service as service

        response = SimpleNamespace(content='{"action":"ADD_DETAIL","confidence":0.9,"relevant_details":"The payment was debited twice.","issue_summary":"The payment was debited twice.","missing_information":["the related order"],"next_question":"Was this payment for an order with us?","information_complete":false}')
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = response

        with patch.object(service, "conversation_llm", mock_llm):
            service.interpret_ticket_message(
                customer_message="The payment was debited twice.",
                pending_ticket={
                    "original_complaint": "I have a payment issue.",
                    "additional_details": "",
                    "issue_summary": "I have a payment issue.",
                    "asked_questions": [],
                },
                conversation_history=[
                    {"role": "assistant", "content": "What happened with your payment?"}
                ],
            )

        prompt = mock_llm.invoke.call_args.args[0].lower()
        self.assertIn("customer-facing conversational reply", prompt)
        self.assertIn("briefly acknowledge the impact", prompt)
        self.assertIn("never bundle unrelated requests", prompt)



if __name__ == "__main__":
    unittest.main(verbosity=2)
