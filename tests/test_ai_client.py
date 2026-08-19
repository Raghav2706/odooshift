"""Tests for the AI transform layer.

No test here touches a network. The provider is a fake, which is what lets the
retry, cache and refusal paths be driven exactly.
"""

from __future__ import annotations

import json

import pytest

from app.ai.cache import CacheKey, TransformCache, code_hash
from app.ai.client import AiTransformer, TokenUsage
from app.ai.parsing import MalformedReply, TransformReply, parse_transform_reply
from app.ai.prompts import (
    NEMOTRON_THINKING_OFF,
    build_correction_prompt,
    build_transform_prompt,
)
from app.ai.provider import (
    Completion,
    NullProvider,
    ProviderError,
    ProviderUnavailable,
    TransformProvider,
    build_provider,
    resolve_provider_name,
)
from app.config import Settings, reset_settings_cache

# --- fake provider ---------------------------------------------------------------


class FakeProvider(TransformProvider):
    """Replays a scripted list of replies."""

    name = "fake"

    def __init__(self, replies, *, settings=None, model="fake-model-1"):
        super().__init__(settings or Settings())
        #: Each entry is a ``Completion``, or an exception to raise.
        self.replies = list(replies)
        self.prompts = []
        self._model = model

    @property
    def model(self) -> str:
        return self._model

    def complete(self, prompt):
        self.prompts.append(prompt)
        if not self.replies:
            raise AssertionError("provider called more times than scripted")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def reply(new_code: str, rationale: str = "did the thing", **kwargs) -> Completion:
    """A well-formed completion."""
    payload = json.dumps({"new_code": new_code, "rationale": rationale})
    return Completion(text=payload, input_tokens=100, output_tokens=50, **kwargs)


def make_transformer(replies, *, settings=None, cache=None) -> AiTransformer:
    settings = settings or Settings()
    return AiTransformer(
        settings,
        provider=FakeProvider(replies, settings=settings),
        cache=cache if cache is not None else TransformCache(None, enabled=False),
    )


TRANSFORM_ARGS = {
    "file_path": "mod/models/thing.py",
    "source_version": "18.0",
    "target_version": "19.0",
    "rule_id": "py.name_get_to_compute_display_name",
    "reason": "name_get() was removed",
    "ai_context": "Odoo 17 replaced name_get with _compute_display_name.",
}


# --- provider resolution ---------------------------------------------------------


def test_no_credentials_resolves_to_none_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A demo must run with no keys at all."""
    for name in ("NVIDIA_API_KEY", "ANTHROPIC_API_KEY", "ODOOSHIFT_NEMOTRON_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    reset_settings_cache()
    settings = Settings()

    assert resolve_provider_name(settings) == "none"
    provider = build_provider(settings)
    assert isinstance(provider, NullProvider)
    assert provider.describe() == "none (rules only)"


def test_nvidia_key_selects_nemotron(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    reset_settings_cache()

    # Nemotron wins when both are present: configuring it is the deliberate act.
    assert resolve_provider_name(Settings()) == "nemotron"


def test_local_base_url_needs_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Self-hosted vLLM/Ollama endpoints are usually unauthenticated."""
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ODOOSHIFT_NEMOTRON_BASE_URL", "http://localhost:8000/v1")
    reset_settings_cache()
    settings = Settings()

    assert settings.nemotron_configured is True
    assert resolve_provider_name(settings) == "nemotron"


def test_explicit_provider_overrides_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setenv("ODOOSHIFT_AI_PROVIDER", "none")
    reset_settings_cache()

    assert resolve_provider_name(Settings()) == "none"


def test_unknown_provider_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODOOSHIFT_AI_PROVIDER", "gpt-9")
    reset_settings_cache()

    with pytest.raises(ProviderUnavailable, match="unknown AI provider"):
        build_provider(Settings())


def test_nemotron_on_nim_without_a_key_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Naming a provider that cannot be built must fail loudly, not fall back."""
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setenv("ODOOSHIFT_AI_PROVIDER", "nemotron")
    reset_settings_cache()

    with pytest.raises(ProviderUnavailable, match="NVIDIA_API_KEY"):
        build_provider(Settings())


# --- prompts ---------------------------------------------------------------------


def test_transform_prompt_carries_the_kb_context_not_model_memory() -> None:
    prompt = build_transform_prompt(
        code="def f(): pass\n", line_start=12, line_end=18, **TRANSFORM_ARGS
    )

    assert "Odoo 18.0 to Odoo 19.0" in prompt.user
    assert "_compute_display_name" in prompt.user
    assert "lines 12-18" in prompt.user
    assert "def f(): pass" in prompt.user
    # The contract is stated in the system prompt, once.
    assert '"new_code"' in prompt.system
    assert "No markdown code fences" in prompt.system


def test_thinking_is_disabled_for_nemotron_and_is_idempotent() -> None:
    prompt = build_transform_prompt(code="x = 1\n", **TRANSFORM_ARGS)

    once = prompt.with_thinking_off()
    twice = once.with_thinking_off()

    assert once.system.startswith(NEMOTRON_THINKING_OFF)
    assert twice.system == once.system, "must not stack the directive"


def test_correction_prompt_quotes_the_install_error_verbatim() -> None:
    trace = 'ParseError: Element odoo has extra content: tree, line 42'
    prompt = build_correction_prompt(
        file_path="mod/views/thing.xml",
        code="<odoo/>\n",
        source_version="18.0",
        target_version="19.0",
        error_context=trace,
        attempt_no=2,
    )

    assert trace in prompt.user
    assert "attempt 2" in prompt.user
    # The model must not be able to "fix" the error by undoing the migration.
    assert "do\nnot revert" in prompt.user or "not revert" in prompt.user


# --- parsing ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "raw"),
    [
        ("bare", '{"new_code":"a = 1\\n","rationale":"r"}'),
        ("fenced", '```json\n{"new_code":"a = 1\\n","rationale":"r"}\n```'),
        ("unlabelled fence", '```\n{"new_code":"a = 1\\n","rationale":"r"}\n```'),
        ("preamble", 'Sure:\n{"new_code":"a = 1\\n","rationale":"r"}\nHope this helps!'),
        (
            "reasoning trace",
            '<think>I need braces { } and "quotes" here</think>\n'
            '{"new_code":"a = 1\\n","rationale":"r"}',
        ),
    ],
)
def test_recoverable_replies_are_recovered(label: str, raw: str) -> None:
    assert parse_transform_reply(raw).new_code == "a = 1\n"


def test_braces_and_quotes_inside_the_code_survive() -> None:
    """The payload routinely contains the delimiters used to find it."""
    code = 'attrs = {"invisible": [("state", "!=", "draft")]}\n'
    raw = json.dumps({"new_code": code, "rationale": "r"})

    assert parse_transform_reply(raw).new_code == code


def test_trailing_prose_after_the_object_is_ignored() -> None:
    code = "a = 1\n"
    raw = json.dumps({"new_code": code, "rationale": "r"}) + "\n\nLet me know!"

    assert parse_transform_reply(raw).new_code == code


@pytest.mark.parametrize(
    ("label", "raw"),
    [
        ("truncated json", '{"new_code":"a = 1'),
        ("no json at all", "I am unable to help with that."),
        ("empty code", '{"new_code":"   ","rationale":"r"}'),
        ("missing key", '{"rationale":"r"}'),
        ("wrong type", '{"new_code":42}'),
        ("unclosed think", "<think>reasoning that never ends"),
    ],
)
def test_unusable_replies_are_rejected(label: str, raw: str) -> None:
    with pytest.raises(MalformedReply):
        parse_transform_reply(raw)


def test_a_truncated_reply_is_rejected_even_when_it_parses() -> None:
    """Valid JSON can still hold half a file, and half a file is not a fix."""
    raw = json.dumps({"new_code": "def f():\n    return", "rationale": "r"})

    with pytest.raises(MalformedReply, match="output-token limit"):
        parse_transform_reply(raw, truncated=True)


def test_rationale_is_collapsed_to_one_bounded_line() -> None:
    raw = json.dumps({"new_code": "a\n", "rationale": "line one\nline two   " + "x" * 500})

    rationale = parse_transform_reply(raw).rationale

    assert "\n" not in rationale
    assert len(rationale) <= 300


# --- the client ------------------------------------------------------------------


def test_a_good_reply_becomes_a_successful_outcome() -> None:
    transformer = make_transformer([reply("new = 1\n", "ported name_get")])

    outcome = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)

    assert outcome.ok is True
    assert outcome.new_code == "new = 1\n"
    assert outcome.rationale == "ported name_get"
    assert outcome.unchanged is False
    assert transformer.usage.ai_calls == 1
    assert transformer.usage.input_tokens == 100


def test_an_unchanged_reply_is_an_honest_refusal_not_a_failure() -> None:
    """The prompt invites returning the file as-is when a change is unsafe."""
    code = "old = 1\n"
    transformer = make_transformer([reply(code, "no safe equivalent in 19.0")])

    outcome = transformer.transform_file(code=code, **TRANSFORM_ARGS)

    assert outcome.ok is True
    assert outcome.unchanged is True
    assert "no safe equivalent" in outcome.rationale


def test_a_malformed_reply_is_retried_once_with_its_own_output() -> None:
    junk = Completion(text="Here is the code you asked for!", output_tokens=9)
    transformer = make_transformer([junk, reply("fixed = 1\n")])

    outcome = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)

    assert outcome.ok is True
    assert outcome.new_code == "fixed = 1\n"
    assert transformer.usage.ai_calls == 2
    # The repair prompt shows the model what it actually sent.
    repair = transformer.provider.prompts[1]
    assert "could not be parsed as JSON" in repair.user
    assert "Here is the code you asked for!" in repair.user


def test_two_malformed_replies_give_up_rather_than_guess() -> None:
    junk = Completion(text="no json here")
    transformer = make_transformer([junk, junk])

    outcome = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)

    assert outcome.ok is False
    assert outcome.new_code is None
    assert "after two attempts" in outcome.reason
    assert transformer.usage.ai_calls == 2


def test_an_unreachable_model_is_reported_not_raised() -> None:
    """A transport failure must never escape into the state machine."""
    transformer = make_transformer([ProviderError("connection refused")])

    outcome = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)

    assert outcome.ok is False
    assert "could not be reached" in outcome.reason
    assert "connection refused" in outcome.reason


def test_no_provider_returns_a_reason_instead_of_crashing() -> None:
    transformer = AiTransformer(
        Settings(),
        provider=NullProvider(Settings()),
        cache=TransformCache(None, enabled=False),
    )

    outcome = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)

    assert outcome.ok is False
    assert transformer.enabled is False
    assert "no AI provider is configured" in outcome.reason


def test_an_oversized_file_is_declined_not_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Half a file is worse than no answer."""
    monkeypatch.setenv("ODOOSHIFT_AI_MAX_INPUT_CHARS", "100")
    reset_settings_cache()
    settings = Settings()
    transformer = make_transformer([reply("x\n")], settings=settings)

    outcome = transformer.transform_file(code="y = 1\n" * 100, **TRANSFORM_ARGS)

    assert outcome.ok is False
    assert "over the" in outcome.reason
    assert transformer.usage.ai_calls == 0, "must not call the model at all"


def test_a_correction_is_never_served_from_cache(tmp_path) -> None:
    """The cached answer for this span is exactly the one that just failed."""
    cache = TransformCache(tmp_path / "cache.sqlite")
    transformer = make_transformer([reply("first = 1\n")], cache=cache)
    code = "broken = 1\n"

    transformer.transform_file(code=code, **TRANSFORM_ARGS)

    # Same code, but arriving through the correction path.
    transformer.provider.replies.append(reply("second = 1\n", "fixed the traceback"))
    outcome = transformer.correct_file(
        code=code,
        file_path=TRANSFORM_ARGS["file_path"],
        source_version="18.0",
        target_version="19.0",
        error_context="ParseError: bad element",
        attempt_no=2,
    )

    assert outcome.cached is False
    assert outcome.new_code == "second = 1\n"


# --- the cache -------------------------------------------------------------------


def test_the_cache_avoids_a_second_call_for_the_same_span(tmp_path) -> None:
    cache = TransformCache(tmp_path / "cache.sqlite")
    transformer = make_transformer([reply("new = 1\n")], cache=cache)

    first = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)
    second = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)

    assert first.cached is False
    assert second.cached is True
    assert second.new_code == first.new_code
    assert transformer.usage.ai_calls == 1, "the second call must be avoided"
    assert transformer.usage.cache_hits == 1


def test_the_cache_key_separates_hops_models_and_rules(tmp_path) -> None:
    """A cache that ignored these would misattribute an audited change."""
    base = CacheKey(
        code_sha=code_hash("x = 1\n"),
        source_version="18.0",
        target_version="19.0",
        rule_id="r1",
        provider="nemotron",
        model="m1",
    )
    from dataclasses import replace

    variants = [
        replace(base, target_version="20.0"),
        replace(base, source_version="17.0"),
        replace(base, rule_id="r2"),
        replace(base, provider="anthropic"),
        replace(base, model="m2"),
        replace(base, code_sha=code_hash("x = 2\n")),
    ]

    digests = {base.digest()} | {v.digest() for v in variants}
    assert len(digests) == len(variants) + 1, "keys must not collide"


def test_a_broken_cache_degrades_to_a_miss(tmp_path) -> None:
    """A cache problem must never fail a migration."""
    unwritable = tmp_path / "nope.sqlite"
    unwritable.mkdir()  # a directory where a database file should be
    cache = TransformCache(unwritable)
    key = CacheKey(
        code_sha="abc",
        source_version="18.0",
        target_version="19.0",
        rule_id="r",
        provider="p",
        model="m",
    )

    cache.put(key, TransformReply(new_code="x", rationale="y"))

    assert cache.get(key) is None


def test_disabling_the_cache_forces_fresh_calls(tmp_path) -> None:
    cache = TransformCache(tmp_path / "cache.sqlite", enabled=False)
    transformer = make_transformer([reply("a\n"), reply("b\n")], cache=cache)

    transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)
    second = transformer.transform_file(code="old = 1\n", **TRANSFORM_ARGS)

    assert second.cached is False
    assert transformer.usage.ai_calls == 2


# --- usage accounting ------------------------------------------------------------


def test_token_usage_serialises_for_the_job_payload() -> None:
    usage = TokenUsage()
    usage.record(Completion(text="{}", input_tokens=10, output_tokens=3))
    usage.record_cache_hit()

    assert usage.as_dict() == {
        "input_tokens": 10,
        "output_tokens": 3,
        "ai_calls": 1,
        "cache_hits": 1,
    }


# --- the syntax guard ------------------------------------------------------------
#
# Added after a real 49B Nemotron run: asked to change one method, it re-emitted
# discount_approval.py with a syntax error, the install failed, and the
# self-correction round then tried to patch its own damage. Unparseable output
# must never reach a user's file.


def test_unparseable_python_is_refused_not_written() -> None:
    transformer = make_transformer(
        [reply("def broken(:\n    pass\n", "ported it")]
    )

    outcome = transformer.transform_file(code="x = 1\n", **TRANSFORM_ARGS)

    assert outcome.ok is False
    assert outcome.new_code is None
    assert "not valid Python" in outcome.reason
    assert "left untouched" in outcome.reason


def test_malformed_xml_is_refused() -> None:
    transformer = make_transformer([reply("<odoo><record></odoo>\n", "fixed")])
    args = {**TRANSFORM_ARGS, "file_path": "mod/views/thing.xml"}

    outcome = transformer.transform_file(code="<odoo/>\n", **args)

    assert outcome.ok is False
    assert "well-formed XML" in outcome.reason


def test_valid_python_still_passes_the_guard() -> None:
    transformer = make_transformer(
        [reply("def fine():\n    return 1\n", "ported it")]
    )

    outcome = transformer.transform_file(code="x = 1\n", **TRANSFORM_ARGS)

    assert outcome.ok is True
    assert outcome.new_code == "def fine():\n    return 1\n"


def test_the_guard_does_not_reject_an_unchanged_refusal() -> None:
    """An echo of already-broken input is a refusal, not the model's fault."""
    broken = "def broken(:\n    pass\n"
    transformer = make_transformer([reply(broken, "cannot fix this safely")])

    outcome = transformer.transform_file(code=broken, **TRANSFORM_ARGS)

    assert outcome.ok is True
    assert outcome.unchanged is True


def test_javascript_is_not_syntax_checked_here() -> None:
    """No cheap JS parser; those rules carry always_review instead."""
    from app.ai.client import syntax_error_in

    assert syntax_error_in("a/b.js", "this ( is not ] javascript") is None
    assert syntax_error_in("a/b.csv", "not,really,checked") is None
