"""Optional GPT fallback for primary LLM calls.

The primary provider remains Gemini. GPT is initialized lazily and is used
only when a primary call fails or its response fails caller validation.
"""
import logging
import os
from dataclasses import dataclass
from typing import Callable, Optional

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


class GPTFallbackNotConfiguredError(RuntimeError):
    """Raised when fallback credentials/model are not configured."""


@dataclass
class LLMInvocationResult:
    """Normalized result returned by the provider fallback pipeline."""

    content: str
    provider: str


def _response_text(response) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return " ".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ).strip()
    return str(content).strip()


def _invoke_gpt(prompt: str, *, task_name: str):
    """Create the GPT client only when fallback is actually required."""
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    model_name = os.getenv("OPENAI_MODEL", "").strip()
    if not api_key or not model_name:
        raise GPTFallbackNotConfiguredError(
            "GPT fallback is not configured. Set OPENAI_API_KEY and "
            "OPENAI_MODEL in the backend .env file to enable it."
        )

    # Lazy import/client creation keeps Gemini-only use independent of GPT.
    from langchain_openai import ChatOpenAI

    fallback_llm = ChatOpenAI(
        model=model_name,
        api_key=api_key,
        temperature=0.2,
        timeout=30,
        max_retries=0,
    )
    logger.warning(
        "Primary LLM failed validation or invocation for '%s'; using GPT fallback.",
        task_name,
    )
    return fallback_llm.invoke(prompt)


def invoke_with_gpt_fallback(
    primary_llm,
    prompt: str,
    *,
    task_name: str,
    validator: Optional[Callable[[str], bool]] = None,
) -> LLMInvocationResult:
    """Invoke Gemini first, then GPT when configured and needed.

    If GPT is not configured, preserve the primary provider's original output
    behavior so enabling this optional feature is not required for the app to
    continue operating. A primary provider exception is re-raised unchanged
    when no GPT fallback is configured.
    """
    primary_text = ""
    primary_returned = False
    primary_exception = None

    try:
        primary_response = primary_llm.invoke(prompt)
        primary_text = _response_text(primary_response)
        primary_returned = True
        if not primary_text:
            raise ValueError("Primary LLM returned an empty response.")
        if validator is not None and not validator(primary_text):
            raise ValueError("Primary LLM response failed validation.")
        return LLMInvocationResult(content=primary_text, provider="primary")
    except Exception as exc:
        # Keep a separate reference: Python clears the exception target after
        # the except block, so it cannot safely be used later.
        primary_exception = exc
        logger.warning(
            "Primary LLM invocation/validation failed for task '%s': %s",
            task_name,
            exc,
        )

    try:
        fallback_response = _invoke_gpt(prompt, task_name=task_name)
        fallback_text = _response_text(fallback_response)
        if not fallback_text:
            raise ValueError("GPT fallback returned an empty response.")
        if validator is not None and not validator(fallback_text):
            raise ValueError("GPT fallback response failed validation.")
        logger.info("GPT fallback succeeded for task '%s'.", task_name)
        return LLMInvocationResult(content=fallback_text, provider="gpt")
    except GPTFallbackNotConfiguredError:
        if primary_returned:
            logger.warning(
                "GPT fallback is not configured; retaining the primary output "
                "for task '%s' and allowing the caller's existing safe handling.",
                task_name,
            )
            return LLMInvocationResult(
                content=primary_text,
                provider="primary_unvalidated",
            )
        raise primary_exception
    except Exception as fallback_error:
        logger.exception("GPT fallback failed for task '%s'.", task_name)
        raise RuntimeError(
            f"Both primary and GPT fallback failed for task '{task_name}'."
        ) from fallback_error
