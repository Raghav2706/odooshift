"""The AI transform facade the pipeline talks to.

Wraps a provider with everything the pipeline is entitled to assume:

* the cache is consulted first, so a re-run of the same job is free;
* replies are parsed defensively, with **one** repair retry that shows the model
  its own malformed output;
* a failure is always an :class:`AiOutcome` carrying a reason -- never an
  exception escaping into the state machine, and never a silent no-op;
* token usage is accumulated per job.

This is the only non-deterministic step in the pipeline, and it is deliberately
the narrowest: it returns proposed file text, and the sandbox decides whether
that text was right.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.ai.cache import CacheKey, TransformCache, code_hash
from app.ai.parsing import MalformedReply, TransformReply, parse_transform_reply
from app.ai.prompts import (
    TransformPrompt,
    build_correction_prompt,
    build_repair_prompt,
    build_transform_prompt,
)
from app.ai.provider import (
    Completion,
    ProviderError,
    TransformProvider,
    build_provider,
)
from app.config import Settings, get_settings


@dataclass
class TokenUsage:
    """Running total for one job."""

    input_tokens: int = 0
    output_tokens: int = 0
    ai_calls: int = 0
    cache_hits: int = 0

    def record(self, completion: Completion) -> None:
        """Add one live model call."""
        self.input_tokens += completion.input_tokens
        self.output_tokens += completion.output_tokens
        self.ai_calls += 1

    def record_cache_hit(self) -> None:
        """Add one avoided model call."""
        self.cache_hits += 1

    def as_dict(self) -> dict[str, int]:
        """Serialisable form, matching the job API payload."""
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "ai_calls": self.ai_calls,
            "cache_hits": self.cache_hits,
        }

    def as_columns(self) -> dict[str, int]:
        """Form matching the :class:`~app.models.Job` columns.

        Separate from :meth:`as_dict` because the database calls it
        ``ai_cache_hits`` while the API calls it ``cache_hits``; passing the API
        spelling to ``update_job`` would silently set nothing.
        """
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "ai_calls": self.ai_calls,
            "ai_cache_hits": self.cache_hits,
        }


@dataclass
class AiOutcome:
    """The result of asking a model to transform one file.

    ``new_code`` is populated only when ``ok`` is true. When ``ok`` is false the
    caller must mark the finding ``needs_review`` and leave the file alone --
    there is no third option.
    """

    ok: bool
    new_code: str | None = None
    rationale: str = ""
    #: Why this failed, in words fit for the report.
    reason: str = ""
    cached: bool = False
    provider: str = ""
    model: str = ""
    #: True when the model returned the file unchanged. Not a failure -- an
    #: honest refusal, per the prompt contract -- but not a change either.
    unchanged: bool = False
    #: Every prompt/reply exchange made, for debugging a bad transform.
    attempts: list[str] = field(default_factory=list)


def syntax_error_in(file_path: str, code: str) -> str | None:
    """Why ``code`` is not even parseable as ``file_path``'s language, or None.

    The last line of defence before a model's output is written to a user's
    module. A whole-file rewrite is a blunt instrument: asked to change one
    method, a model may re-emit the file with a dropped block or an unbalanced
    quote, and the install then fails for a reason that has nothing to do with
    the migration. Refusing unparseable output turns that into an honest
    ``needs_review`` instead of a broken file plus a confusing traceback.

    Only cheap, certain checks. Being valid Python is not being correct Odoo --
    the sandbox still has the final say.
    """
    lowered = file_path.lower()
    if lowered.endswith(".py"):
        import ast

        try:
            ast.parse(code)
        except SyntaxError as exc:
            return f"the result is not valid Python: {exc.msg} (line {exc.lineno})"
        return None
    if lowered.endswith(".xml"):
        from lxml import etree

        try:
            etree.fromstring(
                code.encode("utf-8"),
                parser=etree.XMLParser(resolve_entities=False, no_network=True),
            )
        except etree.XMLSyntaxError as exc:
            return f"the result is not well-formed XML: {exc}"
        return None
    # JS and CSV have no cheap parser here; they are covered by always_review.
    return None


class AiTransformer:
    """Turns a pending finding into proposed file text."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        provider: TransformProvider | None = None,
        cache: TransformCache | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        #: Injectable so tests never touch a network.
        self.provider = provider if provider is not None else build_provider(self.settings)
        self.cache = (
            cache
            if cache is not None
            else TransformCache(
                self.settings.cache_db_path,
                enabled=self.settings.ai_cache_enabled,
            )
        )
        self.usage = TokenUsage()

    # -- availability -----------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """Whether a real model is configured."""
        return self.provider.name != "none"

    def describe(self) -> str:
        """Provider identity, for the report's provenance line."""
        return self.provider.describe()

    # -- entry points -----------------------------------------------------------

    def transform_file(
        self,
        *,
        code: str,
        file_path: str,
        source_version: str,
        target_version: str,
        rule_id: str,
        reason: str,
        ai_context: str,
        line_start: int | None = None,
        line_end: int | None = None,
        snippet: str | None = None,
    ) -> AiOutcome:
        """Ask the model to apply one rule to one file."""
        if not self.enabled:
            return AiOutcome(
                ok=False,
                reason="no AI provider is configured, so this needs a human",
                provider=self.provider.name,
            )

        if len(code) > self.settings.ai_max_input_chars:
            return AiOutcome(
                ok=False,
                reason=(
                    f"{file_path} is {len(code):,} characters, over the "
                    f"{self.settings.ai_max_input_chars:,} limit for AI transforms"
                ),
                provider=self.provider.name,
            )

        key = CacheKey(
            code_sha=code_hash(code),
            source_version=source_version,
            target_version=target_version,
            rule_id=rule_id,
            provider=self.provider.name,
            model=self.provider.model,
        )
        if hit := self.cache.get(key):
            self.usage.record_cache_hit()
            return self._outcome_from_reply(
                hit.reply, code, file_path=file_path, cached=True
            )

        prompt = build_transform_prompt(
            file_path=file_path,
            code=code,
            source_version=source_version,
            target_version=target_version,
            rule_id=rule_id,
            reason=reason,
            ai_context=ai_context,
            line_start=line_start,
            line_end=line_end,
            snippet=snippet,
        )
        return self._run(prompt, code, key, file_path=file_path)

    def correct_file(
        self,
        *,
        code: str,
        file_path: str,
        source_version: str,
        target_version: str,
        error_context: str,
        attempt_no: int,
    ) -> AiOutcome:
        """Ask the model to fix a file after a failed install.

        Never cached: the whole point is that the previous answer for this span
        was wrong, and a cache keyed on the span would hand back that same
        answer forever.
        """
        if not self.enabled:
            return AiOutcome(
                ok=False,
                reason=(
                    "the install failed and no AI provider is configured to "
                    "attempt a correction"
                ),
                provider=self.provider.name,
            )

        prompt = build_correction_prompt(
            file_path=file_path,
            code=code,
            source_version=source_version,
            target_version=target_version,
            error_context=error_context,
            attempt_no=attempt_no,
        )
        return self._run(prompt, code, cache_key=None, file_path=file_path)

    # -- the call ---------------------------------------------------------------

    def _run(
        self,
        prompt: TransformPrompt,
        original: str,
        cache_key: CacheKey | None,
        *,
        file_path: str,
    ) -> AiOutcome:
        """Call the provider, parse, and retry once on a malformed reply."""
        trace: list[str] = []

        for attempt in (1, 2):
            try:
                completion = self.provider.complete(prompt)
            except ProviderError as exc:
                # No answer at all. Retrying a transport failure here would
                # double the wait for no benefit; the provider already retries
                # connection resets once.
                return AiOutcome(
                    ok=False,
                    reason=f"the model could not be reached: {exc}",
                    provider=self.provider.name,
                    model=self.provider.model,
                    attempts=trace,
                )

            self.usage.record(completion)
            trace.append(completion.text)

            try:
                reply = parse_transform_reply(
                    completion.text, truncated=completion.truncated
                )
            except MalformedReply as exc:
                if attempt == 1:
                    # Show the model its own output; restating the contract
                    # alone is markedly less effective.
                    prompt = build_repair_prompt(prompt, completion.text)
                    continue
                return AiOutcome(
                    ok=False,
                    reason=(
                        f"the model's reply could not be used after two "
                        f"attempts: {exc}"
                    ),
                    provider=self.provider.name,
                    model=completion.model or self.provider.model,
                    attempts=trace,
                )

            if cache_key is not None:
                self.cache.put(
                    cache_key,
                    reply,
                    input_tokens=completion.input_tokens,
                    output_tokens=completion.output_tokens,
                )
            return self._outcome_from_reply(
                reply,
                original,
                file_path=file_path,
                model=completion.model or self.provider.model,
                attempts=trace,
            )

        raise AssertionError("unreachable: the retry loop always returns")

    def _outcome_from_reply(
        self,
        reply: TransformReply,
        original: str,
        *,
        file_path: str = "",
        cached: bool = False,
        model: str = "",
        attempts: list[str] | None = None,
    ) -> AiOutcome:
        """Wrap a parsed reply, noting whether it actually changed anything."""
        unchanged = reply.new_code == original
        if not unchanged and (problem := syntax_error_in(file_path, reply.new_code)):
            # Never write code that cannot even be parsed.
            return AiOutcome(
                ok=False,
                reason=f"{problem}; the file was left untouched",
                provider=self.provider.name,
                model=model or self.provider.model,
                attempts=attempts or [],
            )
        return AiOutcome(
            ok=True,
            new_code=reply.new_code,
            rationale=reply.rationale,
            cached=cached,
            provider=self.provider.name,
            model=model or self.provider.model,
            unchanged=unchanged,
            attempts=attempts or [],
        )
