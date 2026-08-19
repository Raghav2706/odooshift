"""Model provider abstraction for the TRANSFORM step.

One interface, three ways to serve Nemotron plus Anthropic:

============  =====================================================
provider      served by
============  =====================================================
``nemotron``  NVIDIA NIM, or any OpenAI-compatible endpoint — vLLM,
              SGLang, Ollama, llama.cpp — pointed at by base URL
``anthropic`` the Anthropic API
============  =====================================================

Nemotron is an open-weight model family, so the same implementation covers the
hosted API and a self-hosted GPU box; only ``base_url`` and ``model`` differ.
That is the whole reason this layer is OpenAI-shaped rather than NVIDIA-shaped.

Providers return raw text. Parsing, caching, retrying and auditing all happen
one layer up in :mod:`app.ai.client`, so a new provider cannot accidentally
weaken any of those guarantees.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass

from app.ai.prompts import TransformPrompt
from app.config import Settings


class ProviderError(RuntimeError):
    """The model could not be reached, or refused the request.

    Distinct from a *parse* failure: a parse failure means the model answered
    and the answer was unusable, which the client retries once. A
    ``ProviderError`` means there is no answer at all.
    """


class ProviderUnavailable(ProviderError):
    """No provider is configured, or its dependency/credentials are missing.

    Raised at construction time, never mid-job: the pipeline checks
    availability before it starts so that a missing key is reported as
    ``needs_review``, not as a crashed migration.
    """


@dataclass(frozen=True)
class Completion:
    """One model reply, plus what it cost."""

    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    #: Provider-reported model id. May differ from what was requested (an
    #: alias, or a NIM deployment resolving to a specific build), so it is
    #: recorded rather than assumed.
    model: str = ""
    #: True when the reply hit the output-token ceiling. Such a reply is almost
    #: certainly truncated JSON, and truncated code must never be written to a
    #: user's file.
    truncated: bool = False


class TransformProvider(abc.ABC):
    """Sends a prompt to a model and returns its text."""

    #: Stable short name, recorded on every change and mixed into the cache key.
    name: str = "abstract"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    @abc.abstractmethod
    def model(self) -> str:
        """The configured model id."""

    @abc.abstractmethod
    def complete(self, prompt: TransformPrompt) -> Completion:
        """Run one completion.

        Raises:
            ProviderError: if the model cannot be reached.
        """

    def describe(self) -> str:
        """Human-readable identity, for reports and log lines."""
        return f"{self.name}:{self.model}"


class NullProvider(TransformProvider):
    """Stands in when no model is configured.

    Rather than making every caller check for ``None``, the pipeline always has
    a provider — this one simply reports that it cannot help, which the
    orchestrator turns into ``needs_review``. Findings that need judgement are
    therefore never silently dropped just because no API key was set.
    """

    name = "none"

    @property
    def model(self) -> str:
        return "none"

    def complete(self, prompt: TransformPrompt) -> Completion:
        raise ProviderUnavailable(
            "no AI provider is configured; set NVIDIA_API_KEY for Nemotron "
            "(or ODOOSHIFT_NEMOTRON_BASE_URL for a self-hosted endpoint), or "
            "ANTHROPIC_API_KEY for Claude"
        )

    def describe(self) -> str:
        return "none (rules only)"


def resolve_provider_name(settings: Settings) -> str:
    """Decide which provider ``auto`` means for these settings.

    Nemotron wins when configured, because choosing it is the deliberate act
    (it needs a key or a base URL); Anthropic is the fallback. Returns
    ``"none"`` when neither is set up, which is a supported state — the
    rules-only pipeline still runs.
    """
    explicit = settings.ai_provider.strip().lower()
    if explicit and explicit != "auto":
        return explicit
    if settings.nemotron_configured:
        return "nemotron"
    if settings.anthropic_api_key:
        return "anthropic"
    return "none"


def build_provider(settings: Settings) -> TransformProvider:
    """Construct the configured provider.

    Never raises for a *missing* provider — that returns :class:`NullProvider`
    so a demo runs without any credentials. It does raise
    :class:`ProviderUnavailable` when a provider was named explicitly but
    cannot be built, since silently falling back would hide a misconfiguration.
    """
    name = resolve_provider_name(settings)
    if name == "none":
        return NullProvider(settings)
    if name == "nemotron":
        from app.ai.nemotron import NemotronProvider

        return NemotronProvider(settings)
    if name == "anthropic":
        from app.ai.claude import ClaudeProvider

        return ClaudeProvider(settings)
    raise ProviderUnavailable(
        f"unknown AI provider {name!r}; expected 'nemotron', 'anthropic', "
        f"'none' or 'auto'"
    )
