"""Prompt construction for the AI transform step.

The contract is deliberately narrow: the model receives one file, is told which
Odoo version boundary it is crossing and what specifically is wrong, and must
answer with a single JSON object::

    {"new_code": "...", "rationale": "one line"}

Nothing here trusts the model. :mod:`app.ai.client` parses the reply
defensively, and the sandbox — not the model's confidence — decides whether the
result was correct.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Prepended to Nemotron reasoning models (Nemotron Super/Ultra v1 and later
#: switch their chain-of-thought on and off with exactly this line). Harmless on
#: models that do not recognise it, and we want it *off*: the reply must be a
#: bare JSON object, and reasoning traces are one more thing to strip.
NEMOTRON_THINKING_OFF = "detailed thinking off"

#: The one thing every provider is told, in the same words, so that swapping
#: models cannot quietly change the contract.
OUTPUT_CONTRACT = """\
Reply with ONE JSON object and nothing else:

{"new_code": "<the complete new content of the file>", "rationale": "<one line>"}

Rules for your reply:
- No markdown code fences. No prose before or after the JSON.
- "new_code" is the ENTIRE file, not a fragment and not a diff.
- "rationale" is a single line, under 120 characters, naming what you changed
  and why the target version needs it.
- If you cannot make the change safely, return the file byte-for-byte unchanged
  and use the rationale to say what blocked you. An honest refusal is a correct
  answer; a guess is not."""

SYSTEM_PROMPT = f"""\
You are a careful Odoo upgrade engineer. You port a single file of a custom \
Odoo module from one major version to the next.

How you work:
- Change ONLY what the named problem requires. Leave unrelated code, comments,
  formatting, import order and blank lines exactly as they are.
- Preserve behaviour. A migration that changes what the module does is a bug,
  even when it runs.
- Never invent fields, models, methods or module dependencies that are not
  already present or part of standard Odoo.
- Never delete logic you do not understand. If a construct has no clean
  equivalent in the target version, leave it and say so in the rationale.
- Keep the file's existing indentation style and its Python or XML syntax valid.

{OUTPUT_CONTRACT}"""


@dataclass(frozen=True)
class TransformPrompt:
    """A rendered prompt pair, ready to hand to a provider."""

    system: str
    user: str

    def with_thinking_off(self) -> TransformPrompt:
        """Return a copy whose system prompt disables Nemotron reasoning."""
        if self.system.startswith(NEMOTRON_THINKING_OFF):
            return self
        return TransformPrompt(
            system=f"{NEMOTRON_THINKING_OFF}\n\n{self.system}", user=self.user
        )


def _language_of(file_path: str) -> str:
    """Best-effort language label for the prompt header."""
    lowered = file_path.lower()
    if lowered.endswith(".py"):
        return "Python"
    if lowered.endswith(".xml"):
        return "XML"
    if lowered.endswith(".js"):
        return "JavaScript"
    if lowered.endswith(".csv"):
        return "CSV"
    return "text"


def build_transform_prompt(
    *,
    file_path: str,
    code: str,
    source_version: str,
    target_version: str,
    rule_id: str,
    reason: str,
    ai_context: str,
    line_start: int | None = None,
    line_end: int | None = None,
    snippet: str | None = None,
) -> TransformPrompt:
    """Render the first-attempt prompt for one file.

    ``ai_context`` is the rule's own description of the version change — the
    knowledge base, not the model's memory, is the authority on what Odoo
    changed between versions.
    """
    location = ""
    if line_start is not None:
        span = (
            f"line {line_start}"
            if line_end is None or line_end == line_start
            else f"lines {line_start}-{line_end}"
        )
        location = f"\nLocation: {span}"

    excerpt = ""
    if snippet:
        excerpt = f"\n\nThe specific code that must change:\n```\n{snippet}\n```"

    user = f"""\
Migrate this file from Odoo {source_version} to Odoo {target_version}.

File: {file_path} ({_language_of(file_path)})
Problem ({rule_id}): {reason}{location}

What changed in Odoo {target_version}:
{ai_context}{excerpt}

Here is the complete current file:
```
{code}
```"""
    return TransformPrompt(system=SYSTEM_PROMPT, user=user)


def build_correction_prompt(
    *,
    file_path: str,
    code: str,
    source_version: str,
    target_version: str,
    error_context: str,
    attempt_no: int,
) -> TransformPrompt:
    """Render the retry prompt after a failed install.

    The install log is the ground truth here, so it is quoted verbatim rather
    than summarised. ``attempt_no`` is stated so the model knows a previous
    attempt at this same file already failed.
    """
    user = f"""\
Your previous migration of this file was installed into a real Odoo \
{target_version} database and the install FAILED. This is attempt {attempt_no}.

File: {file_path} ({_language_of(file_path)})
Migrating from Odoo {source_version} to Odoo {target_version}.

The installer reported:
```
{error_context}
```

Fix the cause of this specific failure. Do not make unrelated changes, and do
not revert the migration to the old version's syntax to make the error go away.

Here is the current content of the file:
```
{code}
```"""
    return TransformPrompt(system=SYSTEM_PROMPT, user=user)


def build_repair_prompt(previous: TransformPrompt, raw_reply: str) -> TransformPrompt:
    """Render the single retry given after an unparsable reply.

    Shows the model its own malformed output, which is far more effective than
    restating the contract alone.
    """
    excerpt = raw_reply.strip()
    if len(excerpt) > 2000:
        excerpt = f"{excerpt[:2000]}\n... (truncated)"
    user = f"""\
{previous.user}

---

Your previous reply could not be parsed as JSON. You sent:
```
{excerpt}
```

{OUTPUT_CONTRACT}"""
    return TransformPrompt(system=previous.system, user=user)
