"""Provider interface. All AI backends must implement complete()."""

from abc import ABC, abstractmethod


class BaseProvider(ABC):
    """Abstract AI provider. Returns raw text; JSON parsing is caller's job."""

    name: str = "base"

    @abstractmethod
    def complete(
        self,
        system: str,
        user_content: str,
        model: str,
        max_tokens: int,
        timeout: int | None = None,
        images: list[str] | None = None,
    ) -> str | None:
        """Send a completion request. Return the raw text response or None on failure.

        `timeout` overrides the provider's configured request timeout for calls
        that legitimately take longer (e.g. generating long-form content).
        `images` are data URLs or https URLs attached to the user message, for
        vision-capable models.
        """
        raise NotImplementedError
