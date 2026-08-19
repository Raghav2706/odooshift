"""Tests for the Nemotron provider, against a real HTTP server.

Every other AI test substitutes the provider. These do not: they stand up a
local server speaking the OpenAI chat-completions protocol, point
``ODOOSHIFT_NEMOTRON_BASE_URL`` at it, and drive :class:`NemotronProvider`
through the genuine ``openai`` SDK.

That distinction matters. A faked provider proves the pipeline's logic; it proves
nothing about the request actually reaching a model in the shape a model expects.
This file is what covers the wire: the request body, the reasoning-toggle line,
the fields read back off the response, and how a server error surfaces.

The server is stdlib ``http.server`` on an ephemeral port -- no extra dependency,
and it is the same protocol NVIDIA NIM, vLLM, SGLang and Ollama all speak, which
is the whole reason one provider class covers all four.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.ai.prompts import NEMOTRON_THINKING_OFF, build_transform_prompt
from app.ai.parsing import parse_transform_reply
from app.ai.provider import ProviderError, ProviderUnavailable
from app.config import Settings, reset_settings_cache

# --- a server that speaks the OpenAI protocol ------------------------------------


class _Recorder:
    """Shared state between the test and the request handler."""

    def __init__(self) -> None:
        #: Decoded JSON bodies of every request received.
        self.requests: list[dict] = []
        #: Response to send: (status, body-dict). Replaced per test.
        self.status = 200
        self.body: dict = {}
        self.raw_body: str | None = None


def _make_handler(recorder: _Recorder):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib naming
            length = int(self.headers.get("Content-Length", 0))
            payload = self.rfile.read(length).decode("utf-8")
            recorder.requests.append(json.loads(payload))

            body = (
                recorder.raw_body
                if recorder.raw_body is not None
                else json.dumps(recorder.body)
            )
            encoded = body.encode("utf-8")
            self.send_response(recorder.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args) -> None:
            """Silence the default stderr logging."""

    return Handler


@pytest.fixture
def server() -> Iterator[tuple[str, _Recorder]]:
    """A live OpenAI-compatible endpoint; yields its base URL and recorder."""
    recorder = _Recorder()
    httpd = HTTPServer(("127.0.0.1", 0), _make_handler(recorder))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/v1", recorder
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def chat_response(
    content: str,
    *,
    finish_reason: str = "stop",
    prompt_tokens: int = 321,
    completion_tokens: int = 45,
    model: str = "nvidia/llama-3.3-nemotron-super-49b-v1",
    reasoning_content: str | None = None,
) -> dict:
    """A response shaped the way an OpenAI-compatible server replies."""
    message: dict = {"role": "assistant", "content": content}
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def reply_payload(new_code: str, rationale: str = "ported it") -> str:
    return json.dumps({"new_code": new_code, "rationale": rationale})


@pytest.fixture
def provider_for(monkeypatch: pytest.MonkeyPatch):
    """Build a :class:`NemotronProvider` pointed at a given base URL."""

    def build(base_url: str, **env: str):
        from app.ai.nemotron import NemotronProvider

        monkeypatch.setenv("ODOOSHIFT_NEMOTRON_BASE_URL", base_url)
        monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        reset_settings_cache()
        return NemotronProvider(Settings())

    return build


PROMPT_ARGS = {
    "file_path": "mod/models/thing.py",
    "code": "def name_get(self):\n    return []\n",
    "source_version": "18.0",
    "target_version": "19.0",
    "rule_id": "py.name_get_to_compute_display_name",
    "reason": "name_get() was removed",
    "ai_context": "Odoo 17 replaced name_get with _compute_display_name.",
}


def a_prompt():
    return build_transform_prompt(**PROMPT_ARGS)


# --- the request that goes on the wire -------------------------------------------


def test_a_local_endpoint_needs_no_api_key(server, provider_for) -> None:
    """Self-hosted vLLM/Ollama are usually unauthenticated."""
    base_url, recorder = server
    recorder.body = chat_response(reply_payload("x = 1\n"))

    provider = provider_for(base_url)
    completion = provider.complete(a_prompt())

    assert completion.text == reply_payload("x = 1\n")
    assert provider.describe().startswith("nemotron:")
    assert base_url in provider.describe()


def test_the_request_body_is_what_a_model_expects(server, provider_for) -> None:
    base_url, recorder = server
    recorder.body = chat_response(reply_payload("x = 1\n"))

    provider = provider_for(
        base_url, ODOOSHIFT_NEMOTRON_MODEL="nvidia/nemotron-mini-4b-instruct"
    )
    provider.complete(a_prompt())

    assert len(recorder.requests) == 1
    sent = recorder.requests[0]
    assert sent["model"] == "nvidia/nemotron-mini-4b-instruct"
    # Deterministic decoding: the cache key assumes one answer per input.
    assert sent["temperature"] == 0.0
    assert sent["max_tokens"] > 0

    roles = [m["role"] for m in sent["messages"]]
    assert roles == ["system", "user"]
    system, user = sent["messages"]
    assert '"new_code"' in system["content"]
    # The knowledge base's version context must reach the model, not just the file.
    assert "_compute_display_name" in user["content"]
    assert "def name_get(self):" in user["content"]


def test_reasoning_is_disabled_on_the_wire_by_default(server, provider_for) -> None:
    """Nemotron reasoning builds gate chain-of-thought on this exact line."""
    base_url, recorder = server
    recorder.body = chat_response(reply_payload("x = 1\n"))

    provider_for(base_url).complete(a_prompt())

    system = recorder.requests[0]["messages"][0]["content"]
    assert system.startswith(NEMOTRON_THINKING_OFF)


def test_reasoning_can_be_left_on(server, provider_for) -> None:
    base_url, recorder = server
    recorder.body = chat_response(reply_payload("x = 1\n"))

    provider = provider_for(base_url, ODOOSHIFT_NEMOTRON_REASONING="true")
    provider.complete(a_prompt())

    system = recorder.requests[0]["messages"][0]["content"]
    assert not system.startswith(NEMOTRON_THINKING_OFF)


# --- reading the response back ---------------------------------------------------


def test_token_usage_is_read_off_the_response(server, provider_for) -> None:
    base_url, recorder = server
    recorder.body = chat_response(
        reply_payload("x = 1\n"), prompt_tokens=1234, completion_tokens=56
    )

    completion = provider_for(base_url).complete(a_prompt())

    assert completion.input_tokens == 1234
    assert completion.output_tokens == 56
    assert completion.model == "nvidia/llama-3.3-nemotron-super-49b-v1"
    assert completion.truncated is False


def test_the_served_model_id_is_recorded_not_the_requested_one(
    server, provider_for
) -> None:
    """NIM may resolve an alias to a specific build; record what answered."""
    base_url, recorder = server
    recorder.body = chat_response(reply_payload("x = 1\n"), model="nemotron-super-v1.5")

    completion = provider_for(base_url).complete(a_prompt())

    assert completion.model == "nemotron-super-v1.5"


def test_hitting_the_token_ceiling_is_reported_as_truncated(
    server, provider_for
) -> None:
    """A truncated reply must never be written to a user's file."""
    base_url, recorder = server
    recorder.body = chat_response('{"new_code": "def f():\\n    ret', finish_reason="length")

    completion = provider_for(base_url).complete(a_prompt())

    assert completion.truncated is True
    # And the parser refuses it on that basis alone.
    from app.ai.parsing import MalformedReply

    with pytest.raises(MalformedReply, match="output-token limit"):
        parse_transform_reply(completion.text, truncated=completion.truncated)


def test_a_reasoning_trace_is_stripped_end_to_end(server, provider_for) -> None:
    """The full path: server sends <think>, usable code comes out."""
    base_url, recorder = server
    recorder.body = chat_response(
        "<think>I should use braces { } and \"quotes\" while reasoning.</think>\n"
        + reply_payload("display_name = fields.Char()\n", "ported name_get")
    )

    completion = provider_for(base_url).complete(a_prompt())
    reply = parse_transform_reply(completion.text, truncated=completion.truncated)

    assert reply.new_code == "display_name = fields.Char()\n"
    assert reply.rationale == "ported name_get"


def test_markdown_fences_from_a_real_server_are_stripped(server, provider_for) -> None:
    base_url, recorder = server
    recorder.body = chat_response(
        "```json\n" + reply_payload("x = 2\n") + "\n```"
    )

    completion = provider_for(base_url).complete(a_prompt())

    assert parse_transform_reply(completion.text).new_code == "x = 2\n"


def test_content_empty_falls_back_to_reasoning_content(server, provider_for) -> None:
    """Some reasoning deployments leave `content` empty."""
    base_url, recorder = server
    recorder.body = chat_response("", reasoning_content=reply_payload("y = 3\n"))

    completion = provider_for(base_url).complete(a_prompt())

    assert parse_transform_reply(completion.text).new_code == "y = 3\n"


# --- failure modes ---------------------------------------------------------------


def test_a_server_error_becomes_a_provider_error(server, provider_for) -> None:
    base_url, recorder = server
    recorder.status = 500
    recorder.body = {"error": {"message": "upstream unavailable"}}

    with pytest.raises(ProviderError, match="Nemotron call failed"):
        provider_for(base_url).complete(a_prompt())


def test_an_empty_choices_list_is_an_error_not_a_crash(server, provider_for) -> None:
    base_url, recorder = server
    recorder.body = {"id": "x", "model": "m", "choices": [], "usage": {}}

    with pytest.raises(ProviderError, match="no choices"):
        provider_for(base_url).complete(a_prompt())


def test_an_all_whitespace_reply_is_an_error(server, provider_for) -> None:
    base_url, recorder = server
    recorder.body = chat_response("   \n  ")

    with pytest.raises(ProviderError, match="empty message"):
        provider_for(base_url).complete(a_prompt())


def test_a_dead_endpoint_is_a_provider_error(provider_for) -> None:
    """Nothing listening: the pipeline must get a reason, not a traceback."""
    # Port 1 is reserved and never has a listener.
    provider = provider_for("http://127.0.0.1:1/v1")

    with pytest.raises(ProviderError, match="Nemotron call failed"):
        provider.complete(a_prompt())


def test_nim_without_a_key_refuses_to_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Naming the hosted API with no credential must fail loudly at construction."""
    from app.ai.nemotron import NemotronProvider

    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("ODOOSHIFT_NEMOTRON_API_KEY", raising=False)
    monkeypatch.setenv(
        "ODOOSHIFT_NEMOTRON_BASE_URL", "https://integrate.api.nvidia.com/v1"
    )
    reset_settings_cache()

    with pytest.raises(ProviderUnavailable, match="NVIDIA_API_KEY"):
        NemotronProvider(Settings())


def test_the_api_key_is_sent_when_configured(server, provider_for) -> None:
    base_url, recorder = server
    recorder.body = chat_response(reply_payload("x = 1\n"))

    provider = provider_for(base_url, ODOOSHIFT_NEMOTRON_API_KEY="nvapi-secret")
    provider.complete(a_prompt())

    # The SDK sends it as a bearer token; the recorder only keeps bodies, so
    # assert the call succeeded and the key never leaked into the payload.
    assert recorder.requests
    assert "nvapi-secret" not in json.dumps(recorder.requests[0])


# --- through the full client -----------------------------------------------------


def test_the_client_drives_a_real_endpoint_and_caches_the_result(
    server, provider_for, tmp_path
) -> None:
    """End to end over HTTP: transform, audit-ready result, then a cache hit."""
    from app.ai.cache import TransformCache
    from app.ai.client import AiTransformer

    base_url, recorder = server
    recorder.body = chat_response(
        reply_payload("def _compute_display_name(self):\n    pass\n", "ported name_get")
    )

    provider = provider_for(base_url)
    transformer = AiTransformer(
        Settings(),
        provider=provider,
        cache=TransformCache(tmp_path / "cache.sqlite"),
    )

    first = transformer.transform_file(code=PROMPT_ARGS["code"], **{
        k: v for k, v in PROMPT_ARGS.items() if k != "code"
    })
    second = transformer.transform_file(code=PROMPT_ARGS["code"], **{
        k: v for k, v in PROMPT_ARGS.items() if k != "code"
    })

    assert first.ok is True
    assert first.cached is False
    assert "_compute_display_name" in (first.new_code or "")
    assert first.rationale == "ported name_get"
    assert first.provider == "nemotron"

    assert second.cached is True
    assert len(recorder.requests) == 1, "the second call must not hit the server"
    assert transformer.usage.ai_calls == 1
    assert transformer.usage.input_tokens == 321
    assert transformer.usage.cache_hits == 1


def test_a_malformed_reply_is_repaired_over_a_real_connection(
    server, provider_for
) -> None:
    """The one repair retry, exercised on the wire rather than against a stub."""
    from app.ai.cache import TransformCache
    from app.ai.client import AiTransformer

    base_url, recorder = server
    # First response is prose; the handler flips to valid JSON afterwards.
    recorder.body = chat_response("Sure! Here is the migrated file.")

    provider = provider_for(base_url)
    transformer = AiTransformer(
        Settings(), provider=provider, cache=TransformCache(None, enabled=False)
    )

    original_complete = provider.complete
    calls = {"n": 0}

    def flipping(prompt):
        calls["n"] += 1
        if calls["n"] == 2:
            recorder.body = chat_response(reply_payload("fixed = 1\n"))
        return original_complete(prompt)

    provider.complete = flipping  # type: ignore[method-assign]

    outcome = transformer.transform_file(code=PROMPT_ARGS["code"], **{
        k: v for k, v in PROMPT_ARGS.items() if k != "code"
    })

    assert outcome.ok is True
    assert outcome.new_code == "fixed = 1\n"
    assert len(recorder.requests) == 2
    # The repair prompt shows the model its own bad output.
    repair_user = recorder.requests[1]["messages"][1]["content"]
    assert "could not be parsed as JSON" in repair_user
    assert "Sure! Here is the migrated file." in repair_user
