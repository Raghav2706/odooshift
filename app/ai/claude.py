"""Anthropic provider, kept as the alternative to Nemotron.

Structured outputs are not available on ``claude-sonnet-4-6``, so the JSON
contract is enforced by the prompt and by defensive parsing in
:mod:`app.ai.client` -- the same path Nemotron takes. Both providers are held to
one contract rather than each getting its own reliability story.
"""

from __future__ import annotations

from app.ai.prompts import TransformPrompt
from app.ai.provider import (
    Completion,
    ProviderError,
    ProviderUnavailable,
    TransformProvider,
)
from app.config import Settings


class ClaudeProvider(TransformProvider):
    """Calls the Anthropic Messages API."""

    name = "anthropic"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        if not settings.anthropic_api_key:
            raise ProviderUnavailable(
                "ANTHROPIC_API_KEY is required for the Anthropic provider"
            )
        try:
            from anthropic import Anthropic
        except ImportError as exc:  # pragma: no cover - dependency is pinned
            raise ProviderUnavailable(
                "the 'anthropic' package is required; install it with "
                "`pip install anthropic`"
            ) from exc

        self._client = Anthropic(
            api_key=settings.anthropic_api_key,
            timeout=float(settings.ai_timeout_seconds),
            max_retries=1,
        )

    @property
    def model(self) -> str:
        return self.settings.ai_model

    def complete(self, prompt: TransformPrompt) -> Completion:
        """Run one message and return its raw text."""
        try:
            response = self._client.messages.create(
                model=self.model,
                max_tokens=self.settings.ai_max_output_tokens,
                temperature=0.0,
                system=prompt.system,
                messages=[{"role": "user", "content": prompt.user}],
            )
        except Exception as exc:
            raise ProviderError(
                f"Anthropic call failed ({type(exc).__name__}): {exc}"
            ) from exc

        text = "".join(
            block.text
            for block in getattr(response, "content", [])
            if getattr(block, "type", None) == "text"
        )
        if not text.strip():
            raise ProviderError("Anthropic returned an empty message")

        usage = getattr(response, "usage", None)
        return Completion(
            text=text,
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
            model=getattr(response, "model", "") or self.model,
            truncated=getattr(response, "stop_reason", None) == "max_tokens",
        )
