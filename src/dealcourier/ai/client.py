"""Provider-agnostic AI client. Sends a chat completion to the configured
OpenAI-compatible backend and returns parsed JSON to the caller."""

import json
import logging

from dealcourier.ai.providers import get_provider
from dealcourier.config import get_config

logger = logging.getLogger("dealcourier.ai.client")


def single_message(
    system: str,
    user_content: str,
    model: str | None = None,
    max_tokens: int | None = None,
    timeout: int | None = None,
) -> dict | None:
    """Send a single chat completion and return the parsed JSON response.

    `model` defaults to `cfg.default_model` when not supplied. Pass a different
    model id (e.g. `cfg.terms_model`) to route a specific call to another model
    on the same backend. `timeout` overrides the configured request timeout for
    calls that legitimately run long.
    """
    cfg = get_config()
    chosen_model = model or cfg.default_model
    max_tokens = max_tokens or cfg.ai_max_tokens

    text = get_provider().complete(
        system=system,
        user_content=user_content,
        model=chosen_model,
        max_tokens=max_tokens,
        timeout=timeout,
    )

    if text is None:
        return None

    return _extract_json(text)


def vision_message(
    system: str,
    user_content: str,
    image_data_urls: list[str],
    model: str,
    max_tokens: int | None = None,
) -> dict | None:
    """Like single_message, with images attached to the user turn.

    The model is required: vision goes to `vision_model`, which is configured
    separately because the cheap high-volume evaluation model usually cannot
    see. Images make the request slow, so it gets double the usual timeout.
    """
    cfg = get_config()
    text = get_provider().complete(
        system=system,
        user_content=user_content,
        model=model,
        max_tokens=max_tokens or cfg.ai_max_tokens,
        timeout=cfg.ai_request_timeout_seconds * 2,
        images=image_data_urls,
    )
    if text is None:
        return None
    return _extract_json(text)


def _extract_json(text: str) -> dict | None:
    """Parse JSON from a text response. Tolerates markdown code fences."""
    text = text.strip()

    # Direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # ```json ... ```
    if "```json" in text:
        try:
            start = text.index("```json") + 7
            end = text.index("```", start)
            return json.loads(text[start:end].strip())
        except (ValueError, json.JSONDecodeError):
            pass

    # ``` ... ```
    if "```" in text:
        try:
            start = text.index("```") + 3
            end = text.index("```", start)
            return json.loads(text[start:end].strip())
        except (ValueError, json.JSONDecodeError):
            pass

    # First { to last } fallback — helps with verbose models
    first = text.find("{")
    last = text.rfind("}")
    if first != -1 and last > first:
        try:
            return json.loads(text[first:last + 1])
        except json.JSONDecodeError:
            pass

    logger.warning(f"Response is not valid JSON: {text[:200]}")
    return None
