"""Defensive extraction of the ``{"new_code", "rationale"}`` contract.

Models break this contract in predictable ways: markdown fences, a sentence of
preamble, a trailing "Let me know if...", or -- for Nemotron reasoning builds --
a ``<think>`` block before the answer. All of that is recoverable, and this
module recovers it.

What is *not* recovered is a truncated or structurally invalid reply. Writing
half a file into someone's module is worse than declining, so those raise and
the caller marks the finding ``needs_review``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

#: Reasoning traces from Nemotron (and other reasoning builds). Removed before
#: the JSON scan, since a trace often *discusses* JSON and would otherwise be
#: mistaken for the answer.
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
#: An unterminated trace: the model started reasoning and hit the token ceiling.
_OPEN_THINK = re.compile(r"<think>", re.IGNORECASE)

_MAX_RATIONALE_CHARS = 300


class MalformedReply(ValueError):
    """The reply could not be read as the agreed JSON object.

    The client retries once on this, showing the model its own output, then
    gives up and marks the finding ``needs_review``.
    """


@dataclass(frozen=True)
class TransformReply:
    """A validated model answer."""

    new_code: str
    rationale: str


def strip_reasoning(text: str) -> str:
    """Remove ``<think>`` traces from ``text``.

    An unclosed ``<think>`` means the model spent its whole budget reasoning and
    never answered; everything from that tag on is discarded, which leaves no
    JSON and produces a clear :class:`MalformedReply` downstream.
    """
    cleaned = _THINK_BLOCK.sub("", text)
    if match := _OPEN_THINK.search(cleaned):
        cleaned = cleaned[: match.start()]
    return cleaned


def _strip_fences(text: str) -> str:
    """Drop a wrapping markdown code fence, if the reply is entirely inside one."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    newline = stripped.find("\n")
    if newline == -1:
        return stripped
    body = stripped[newline + 1 :]
    closing = body.rfind("```")
    return (body[:closing] if closing != -1 else body).strip()


def _find_json_object(text: str) -> str:
    """Return the first complete top-level ``{...}`` in ``text``.

    Brace counting is string-aware. A naive ``text[find("{"):rfind("}")+1]``
    breaks on the very payload we expect, because ``new_code`` routinely
    contains braces -- Python dicts, XML ``t-att`` expressions, JS objects --
    and may contain escaped quotes.
    """
    start = text.find("{")
    if start == -1:
        raise MalformedReply("no JSON object in the reply")

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]

    raise MalformedReply(
        "the JSON object is unterminated -- the reply was probably truncated"
    )


def parse_transform_reply(raw: str, *, truncated: bool = False) -> TransformReply:
    """Parse a model reply into a :class:`TransformReply`.

    Args:
        raw: The model's text, exactly as received.
        truncated: Whether the provider reported hitting the output ceiling. A
            truncated reply is rejected without parsing: it may still be valid
            JSON while holding a half-written file.

    Raises:
        MalformedReply: on anything that is not a usable answer.
    """
    if truncated:
        raise MalformedReply(
            "the reply hit the output-token limit, so the code it contains is "
            "incomplete"
        )

    candidate = _find_json_object(_strip_fences(strip_reasoning(raw)))
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise MalformedReply(f"the reply is not valid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise MalformedReply(f"expected a JSON object, got {type(payload).__name__}")

    if "new_code" not in payload:
        raise MalformedReply("the reply has no 'new_code' key")

    new_code = payload["new_code"]
    if not isinstance(new_code, str):
        raise MalformedReply(
            f"'new_code' must be a string, got {type(new_code).__name__}"
        )
    if not new_code.strip():
        raise MalformedReply("'new_code' is empty")

    rationale = payload.get("rationale") or "(no rationale given)"
    if not isinstance(rationale, str):
        rationale = str(rationale)
    # One line, bounded: it goes straight into the audit trail and the report.
    rationale = " ".join(rationale.split())
    if len(rationale) > _MAX_RATIONALE_CHARS:
        rationale = rationale[: _MAX_RATIONALE_CHARS - 1].rstrip() + "…"

    return TransformReply(new_code=new_code, rationale=rationale)
