import os
import types
import unittest
from unittest.mock import Mock, patch

from services.llm_fallback import invoke_with_gpt_fallback


class LLMFallbackTests(unittest.TestCase):
    def test_primary_success_does_not_create_gpt_client(self):
        primary = Mock()
        primary.invoke.return_value = types.SimpleNamespace(content="primary answer")
        with patch("services.llm_fallback._invoke_gpt") as fallback:
            result = invoke_with_gpt_fallback(primary, "prompt", task_name="response")
        self.assertEqual(result.content, "primary answer")
        self.assertEqual(result.provider, "primary")
        fallback.assert_not_called()

    def test_primary_exception_uses_gpt_fallback(self):
        primary = Mock()
        primary.invoke.side_effect = TimeoutError("primary timeout")
        with patch(
            "services.llm_fallback._invoke_gpt",
            return_value=types.SimpleNamespace(content="fallback answer"),
        ) as fallback:
            result = invoke_with_gpt_fallback(
                primary, "prompt", task_name="classification"
            )
        self.assertEqual(result.content, "fallback answer")
        self.assertEqual(result.provider, "gpt")
        fallback.assert_called_once()

    def test_invalid_primary_output_uses_gpt_fallback(self):
        primary = Mock()
        primary.invoke.return_value = types.SimpleNamespace(content="not-json")
        with patch(
            "services.llm_fallback._invoke_gpt",
            return_value=types.SimpleNamespace(content='{"ok": true}'),
        ):
            result = invoke_with_gpt_fallback(
                primary,
                "prompt",
                task_name="structured",
                validator=lambda value: value.startswith("{"),
            )
        self.assertEqual(result.provider, "gpt")
        self.assertEqual(result.content, '{"ok": true}')

    def test_unconfigured_gpt_preserves_primary_invalid_output(self):
        primary = Mock()
        primary.invoke.return_value = types.SimpleNamespace(content="not-json")
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "", "OPENAI_MODEL": ""},
        ):
            result = invoke_with_gpt_fallback(
                primary,
                "prompt",
                task_name="structured",
                validator=lambda value: value.startswith("{"),
            )
        self.assertEqual(result.content, "not-json")
        self.assertEqual(result.provider, "primary_unvalidated")

    def test_unconfigured_gpt_reraises_primary_provider_error(self):
        primary = Mock()
        primary.invoke.side_effect = TimeoutError("Gemini timeout")
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "", "OPENAI_MODEL": ""},
        ):
            with self.assertRaisesRegex(TimeoutError, "Gemini timeout"):
                invoke_with_gpt_fallback(primary, "prompt", task_name="response")

    def test_both_providers_failing_raises_clear_error(self):
        primary = Mock()
        primary.invoke.side_effect = TimeoutError("primary timeout")
        with patch(
            "services.llm_fallback._invoke_gpt",
            side_effect=RuntimeError("fallback unavailable"),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "Both primary and GPT fallback failed"
            ):
                invoke_with_gpt_fallback(primary, "prompt", task_name="response")


if __name__ == "__main__":
    unittest.main()
