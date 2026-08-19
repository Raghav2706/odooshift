"""Nemotron provider, over any OpenAI-compatible endpoint.

NVIDIA's Nemotron models are open weights, which means the same model can be
reached three ways, all of them speaking the OpenAI chat-completions protocol::

    # NVIDIA NIM (hosted)
    ODOOSHIFT_NEMOTRON_BASE_URL=https://integrate.api.nvidia.com/v1
    NVIDIA_API_KEY=nvapi-...

    # self-hosted vLLM / SGLang
    ODOOSHIFT_NEMOTRON_BASE_URL=http://localhost:8000/v1

    # Ollama
    ODOOSHIFT_NEMOTRON_BASE_URL=http://localhost:11434/v1
    ODOOSHIFT_NEMOTRON_MODEL=nemotron-mini

Only the URL and the model name differ, which is why this is one class rather
than three. Nothing here is NVIDIA-specific except two accommodations for
reasoning builds: the ``detailed thinking off`` system line, and tolerating a
``reasoning_content`` field alongside the answer.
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

#: Local endpoints usually accept any non-empty key. Sending a placeholder keeps
#: the client library happy without pretending we hold a real credential.
LOCAL_PLACEHOLDER_KEY = "not-needed"


class NemotronProvider(TransformProvider):
    """Calls a Nemotron model through an OpenAI-compatible chat endpoint."""

    name = "nemotron"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - dependency is pinned
            raise ProviderUnavailable(
                "the 'openai' package is required for the Nemotron provider "
                "(it speaks the OpenAI protocol); install it with "
                "`pip install openai`"
            ) from exc

        base_url = settings.nemotron_base_url.rstrip("/")
        api_key = settings.nemotron_api_key
        if not api_key:
            if "integrate.api.nvidia.com" in base_url:
                raise ProviderUnavailable(
                    "NVIDIA_API_KEY is required to reach Nemotron on NVIDIA NIM; "
                    "set ODOOSHIFT_NEMOTRON_BASE_URL instead to use a "
                    "self-hosted endpoint"
                )
            api_key = LOCAL_PLACEHOLDER_KEY

        self._client = OpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=float(settings.ai_timeout_seconds),
            # One retry, for connection resets only. Retrying a *model* problem
            # is the client's job, not the transport's, and it must be counted
            # against the audited attempt budget rather than hidden here.
            max_retries=1,
        )
        self._base_url = base_url

    @property
    def model(self) -> str:
        return self.settings.nemotron_model

    def describe(self) -> str:
        return f"nemotron:{self.model} @ {self._base_url}"

    def complete(self, prompt: TransformPrompt) -> Completion:
        """Run one chat completion and return its raw text."""
        if not self.settings.nemotron_reasoning:
            prompt = prompt.with_thinking_off()

        try:
            response = self._client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": prompt.system},
                    {"role": "user", "content": prompt.user},
                ],
                max_tokens=self.settings.ai_max_output_tokens,
                # Deterministic decoding: two runs over the same file should not
                # produce two different migrations, and the cache key assumes as
                # much.
                temperature=0.0,
            )
        except Exception as exc:
            raise ProviderError(
                f"Nemotron call failed ({type(exc).__name__}): {exc}"
            ) from exc

        return self._to_completion(response)

    def _to_completion(self, response) -> Completion:
        """Normalise an OpenAI-shaped response.

        Written defensively because the servers differ at the edges: Ollama omits
        usage fields, vLLM may not set ``finish_reason``, and NIM reasoning
        builds add ``reasoning_content``.
        """
        choices = getattr(response, "choices", None) or []
        if not choices:
            raise ProviderError("Nemotron returned no choices")

        choice = choices[0]
        message = getattr(choice, "message", None)
        text = (getattr(message, "content", None) or "") if message else ""

        # Some reasoning deployments put the trace in `reasoning_content` and
        # leave `content` empty. Falling back to it beats failing outright --
        # the JSON extractor downstream can still find the object inside.
        if not text.strip() and message is not None:
            text = getattr(message, "reasoning_content", None) or ""

        if not text.strip():
            raise ProviderError("Nemotron returned an empty message")

        usage = getattr(response, "usage", None)
        return Completion(
            text=text,
            input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            model=getattr(response, "model", "") or self.model,
            truncated=getattr(choice, "finish_reason", None) == "length",
        )
