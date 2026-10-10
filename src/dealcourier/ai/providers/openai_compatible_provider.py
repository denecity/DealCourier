"""Unified OpenAI-compatible chat completions provider.

DealCourier no longer cares which vendor you use. Any endpoint that speaks the
OpenAI Chat Completions schema works here, including:

  - OpenAI            -> https://api.openai.com/v1
  - OpenRouter        -> https://openrouter.ai/api/v1   (use model ids like "z-ai/glm-5.2")
  - DeepSeek          -> https://api.deepseek.com/v1
  - Together / Groq / Fireworks / local vLLM / Ollama's OpenAI shim / etc.

Point `base_url` and `api_key` in config.yaml at your provider, pick the
`default_model` / `terms_model` ids that provider understands, and you're done.
"""

import logging

import httpx

from dealcourier.ai.providers.base import BaseProvider

logger = logging.getLogger("dealcourier.ai.providers.openai_compatible")


# App attribution. OpenRouter reads these two optional headers to label usage in
# its dashboard and rankings -- without them every request shows up as
# "unknown", so per-app cost can't be broken out. Other OpenAI-compatible
# backends ignore unrecognised headers, so sending them unconditionally is safe.
APP_TITLE = "DealCourier"
APP_URL = "https://github.com/denecity/DealCourier"


class OpenAICompatibleProvider(BaseProvider):
    """Single provider that targets any OpenAI-compatible /chat/completions endpoint."""

    name = "openai_compatible"

    def __init__(self, api_key: str, base_url: str, timeout: int = 60):
        self._api_key = (api_key or "").strip()
        # Normalise: strip trailing slash so we can append "/chat/completions"
        self._base_url = (base_url or "").rstrip("/")
        self._timeout = timeout

        if not self._api_key:
            logger.warning("No api_key configured -- AI calls will fail until one is set")
        if not self._base_url:
            logger.warning("No base_url configured -- AI calls will fail until one is set")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Title": APP_TITLE,
            "HTTP-Referer": APP_URL,
        }

    def list_models(self) -> list[dict]:
        """Models this backend offers, via GET /models.

        Returns `{"id", "prompt", "completion"}` per model, where the two
        prices are USD per *token* or None. Pricing is not part of the
        OpenAI-compatible spec -- OpenRouter reports it, most backends do not --
        so it is surfaced when present and simply omitted otherwise rather than
        guessed at.

        Best-effort throughout: any failure returns an empty list so the caller
        can fall back to free-text entry rather than blocking the UI.
        """
        if not self._api_key or not self._base_url:
            return []

        url = f"{self._base_url}/models"
        try:
            with httpx.Client(timeout=self._timeout) as client:
                r = client.get(url, headers=self._headers())
                r.raise_for_status()
                data = r.json()
        except Exception as e:
            logger.warning(f"Could not list models from {url}: {e}")
            return []

        entries = data.get("data") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            logger.warning(f"Unexpected /models payload from {url}")
            return []

        def price(entry, key):
            pricing = entry.get("pricing")
            if not isinstance(pricing, dict):
                return None
            try:
                value = float(pricing.get(key))
            except (TypeError, ValueError):
                return None
            # Free models report "0"; that is a real answer, not a missing one.
            return value if value >= 0 else None

        models = [
            {
                "id": e["id"],
                "prompt": price(e, "prompt"),
                "completion": price(e, "completion"),
            }
            for e in entries
            if isinstance(e, dict) and isinstance(e.get("id"), str)
        ]
        seen, unique = set(), []
        for model in sorted(models, key=lambda m: m["id"]):
            if model["id"] not in seen:
                seen.add(model["id"])
                unique.append(model)
        return unique

    def complete(
        self,
        system: str,
        user_content: str,
        model: str,
        max_tokens: int,
        timeout: int | None = None,
        images: list[str] | None = None,
    ) -> str | None:
        if not self._api_key:
            logger.error("api_key not configured")
            return None
        if not self._base_url:
            logger.error("base_url not configured")
            return None
        if not model:
            logger.error("No model specified and no default_model configured")
            return None

        url = f"{self._base_url}/chat/completions"
        headers = self._headers()
        # Ask for JSON output when the prompt clearly expects JSON. Most OpenAI-
        # compatible backends honour response_format={"type":"json_object"}; the
        # ones that don't simply ignore the field, so it's safe to send always.
        wants_json = "JSON" in (system or "") or "JSON" in (user_content or "")
        # Plain string content unless there are images: the content-array form
        # is the standard vision format, but a few text-only backends reject
        # it outright, so it is only used when it has to be.
        user_message: str | list = user_content
        if images:
            user_message = [{"type": "text", "text": user_content}] + [
                {"type": "image_url", "image_url": {"url": url}} for url in images
            ]
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_message},
            ],
        }
        if wants_json:
            body["response_format"] = {"type": "json_object"}

        try:
            with httpx.Client(timeout=timeout or self._timeout) as client:
                r = client.post(url, headers=headers, json=body)
                r.raise_for_status()
                data = r.json()
            return data["choices"][0]["message"]["content"]
        except httpx.HTTPStatusError as e:
            logger.error(
                f"AI request to {url} failed: HTTP {e.response.status_code}: "
                f"{e.response.text[:300]}"
            )
            return None
        except (KeyError, IndexError) as e:
            logger.error(f"Malformed response from {url}: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error calling {url}: {e}")
            return None
