"""Optional GPT fallback for primary LLM calls.

The fallback provider is initialized lazily, only after the primary provider
fails or returns output rejected by a caller-supplied validator.
"""
import logging
import os
from dataclasses import dataclass
from typing import Callable, Optional

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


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
        raise RuntimeError(
            "GPT fallback is not configured. Add OPENAI_API_KEY and "
            "OPENAI_MODEL to the backend .env file when ready."
        )

    # Lazy import/client creation keeps primary-only use independent of GPT.
    from langchain_openai import ChatOpenAI

    fallback_llm = ChatOpenAI(
        model=model_name,
        api_key=api_key,
        temperature=0.2,
        timeout=30,
        max_retries=0,
    )
    logger.warning("Primary LLM failed for task '%s'; invoking GPT fallback.", task_name)
    return fallback_llm.invoke(prompt)


def invoke_with_gpt_fallback(
    primary_llm,
    prompt: str,
    *,
    task_name: str,
    validator: Optional[Callable[[str], bool]] = None,
) -> LLMInvocationResult:
    """Invoke the primary LLM, then GPT on provider failure or invalid output.

    A validator can enforce JSON parsing and required fields. The fallback
    response is checked by the same validator before it is returned.
    """
    try:
        primary_response = primary_llm.invoke(prompt)
        primary_text = _response_text(primary_response)
        if not primary_text:
            raise ValueError("Primary LLM returned an empty response.")
        if validator is not None and not validator(primary_text):
            raise ValueError("Primary LLM response failed validation.")
        return LLMInvocationResult(content=primary_text, provider="primary")
    except Exception as primary_error:
        logger.warning(
            "Primary LLM invocation/validation failed for task '%s': %s",
            task_name,
            primary_error,
        )

    try:
        fallback_response = _invoke_gpt(prompt, task_name=task_name)
        fallback_text = _response_text(fallback_response)
        if not fallback_text:
            raise ValueError("GPT fallback returned an empty response.")
        if validator is not None and not validator(fallback_text):
            raise ValueError("GPT fallback response failed validation.")
        return LLMInvocationResult(content=fallback_text, provider="gpt")
    except Exception as fallback_error:
        logger.exception("GPT fallback failed for task '%s'.", task_name)
        raise RuntimeError(
            f"Both primary and GPT fallback failed for task '{task_name}'."
        ) from fallback_error
