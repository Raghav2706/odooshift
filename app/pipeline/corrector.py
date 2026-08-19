"""SELF_CORRECT stage: read the failure, blame a file, try again -- bounded.

Two jobs:

1. **Parse the install log** into a :class:`Blame` naming the module file that
   broke and why. Odoo reports failures in several shapes -- a Python traceback,
   a ``ParseError`` citing an XML file and line, a bare ``AttributeError`` about
   a removed ORM member -- so the patterns are ordered most-specific first.

2. **Decide whether another attempt is worth making.** The cap is three, but the
   loop also stops when an attempt produces no change: retrying an identical
   transform against an identical failure cannot converge, and burning two more
   rounds to discover that wastes the user's time and tokens. A file that
   survives the loop is marked ``needs_review`` -- never silently shipped.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum

#: How much of the log to hand the AI. The tail carries the traceback.
ERROR_EXCERPT_CHARS = 6_000


class BlameKind(str, Enum):
    """How confidently the log points at a file."""

    #: Odoo named the file and line outright.
    EXPLICIT = "explicit"
    #: A traceback frame landed inside the module.
    TRACEBACK = "traceback"
    #: Inferred from a symbol in the message (e.g. a removed ORM attribute).
    INFERRED = "inferred"
    #: The log mentions a module path but nothing more precise.
    MENTIONED = "mentioned"


@dataclass(frozen=True)
class Blame:
    """The file a failure points at, and the evidence for that."""

    file_path: str
    kind: BlameKind
    reason: str
    line: int | None = None
    #: Other module files the log mentioned, best candidate first.
    alternates: tuple[str, ...] = ()

    @property
    def confident(self) -> bool:
        """Whether the log named the file rather than us inferring it."""
        return self.kind in (BlameKind.EXPLICIT, BlameKind.TRACEBACK)


@dataclass
class FailureAnalysis:
    """Everything the corrector understood about one failed install."""

    blame: Blame | None
    error_type: str | None
    error_message: str | None
    #: Tail of the log, for the AI prompt.
    excerpt: str
    #: True when the container was killed rather than exiting on its own.
    timed_out: bool = False

    @property
    def target_file(self) -> str | None:
        """The file the next attempt should re-transform."""
        return self.blame.file_path if self.blame else None


# --- log patterns ----------------------------------------------------------------

#: `while parsing views/x.xml:24` -- Odoo's XML data loader.
_PARSE_ERROR = re.compile(
    r"while parsing\s+(?P<path>[\w./\\-]+\.xml)\s*:?\s*(?P<line>\d+)?",
    re.IGNORECASE,
)

#: `File "/mnt/extra-addons/mod/models/x.py", line 42`
_TRACEBACK_FRAME = re.compile(
    r'File\s+"(?P<path>[^"]+)",\s+line\s+(?P<line>\d+)'
)

#: The last `SomeError: message` line of a traceback.
_EXCEPTION_LINE = re.compile(
    r"^(?P<type>[A-Za-z_][\w.]*(?:Error|Exception|Warning))\s*:\s*(?P<message>.*)$",
    re.MULTILINE,
)

#: `module 'odoo.api' has no attribute 'one'`
_MISSING_ATTRIBUTE = re.compile(
    r"has no attribute '(?P<name>\w+)'"
)

#: `cannot import name 'osv' from 'odoo'`
_IMPORT_NAME = re.compile(
    r"cannot import name '(?P<name>\w+)'"
)

#: Any path that looks like it belongs to the uploaded module.
_MODULE_PATH = re.compile(r"[\w./\\-]+\.(?:py|xml|csv|js)")

#: Symbols whose presence in a file explains a removed-member failure.
_SYMBOL_HINTS: dict[str, tuple[str, ...]] = {
    "one": ("@api.one", "api.one"),
    "multi": ("@api.multi", "api.multi"),
    "model_cr": ("@api.model_cr", "api.model_cr"),
    "model_cr_context": ("@api.model_cr_context",),
    "osv": ("osv.osv", "from odoo.osv", "from openerp.osv"),
    "name_get": ("def name_get",),
}


def _normalise(path: str, module_name: str) -> str | None:
    """Reduce an absolute container path to a module-relative POSIX path."""
    text = path.replace("\\", "/")
    marker = f"/{module_name}/"
    if marker in text:
        return text.split(marker, 1)[1]
    if text.startswith(f"{module_name}/"):
        return text[len(module_name) + 1 :]
    # Odoo's ParseError cites paths already relative to the module.
    if not text.startswith("/") and "/" in text:
        return text
    return None


def _module_files_mentioned(log: str, module_name: str) -> list[str]:
    """Every module-relative path the log mentions, in first-seen order."""
    seen: list[str] = []
    for match in _MODULE_PATH.finditer(log):
        relative = _normalise(match.group(0), module_name)
        if relative and relative not in seen:
            seen.append(relative)
    return seen


def _last_exception(log: str) -> tuple[str | None, str | None]:
    """The final ``Type: message`` pair in the log."""
    matches = list(_EXCEPTION_LINE.finditer(log))
    if not matches:
        return None, None
    final = matches[-1]
    return final.group("type"), final.group("message").strip()


def _blame_from_symbol(
    log: str, known_files: Iterable[str], read_text
) -> Blame | None:
    """Infer the culprit from a removed ORM member named in the error."""
    for pattern in (_MISSING_ATTRIBUTE, _IMPORT_NAME):
        match = pattern.search(log)
        if match is None:
            continue
        symbol = match.group("name")
        hints = _SYMBOL_HINTS.get(symbol)
        if not hints:
            continue
        for rel_path in known_files:
            if not rel_path.endswith(".py"):
                continue
            text = read_text(rel_path)
            if text is None:
                continue
            if any(hint in text for hint in hints):
                return Blame(
                    file_path=rel_path,
                    kind=BlameKind.INFERRED,
                    reason=(
                        f"the install failed on the removed member {symbol!r}, and "
                        f"this file still uses it"
                    ),
                )
    return None


def analyse_failure(
    log: str,
    *,
    module_name: str,
    module_files: Iterable[str] = (),
    read_text=None,
    timed_out: bool = False,
) -> FailureAnalysis:
    """Work out which module file an install failure points at.

    ``read_text`` maps a module-relative path to its text (or ``None``); it is
    used only for the symbol-inference fallback, so it may be omitted when the
    caller has no tree to hand.
    """
    log = log or ""
    error_type, error_message = _last_exception(log)
    excerpt = log[-ERROR_EXCERPT_CHARS:] if log else ""
    files = list(module_files)
    mentioned = _module_files_mentioned(log, module_name)

    def resolve(reader):
        if reader is not None:
            return reader
        return lambda _path: None

    reader = resolve(read_text)

    # 1. Odoo named an XML file and line outright -- the strongest signal.
    parse_error = None
    for parse_error in _PARSE_ERROR.finditer(log):
        pass  # keep the last, which is the innermost failure
    if parse_error is not None:
        relative = _normalise(parse_error.group("path"), module_name)
        if relative:
            raw_line = parse_error.group("line")
            return FailureAnalysis(
                blame=Blame(
                    file_path=relative,
                    kind=BlameKind.EXPLICIT,
                    reason="Odoo reported a parse error in this file",
                    line=int(raw_line) if raw_line else None,
                    alternates=tuple(p for p in mentioned if p != relative),
                ),
                error_type=error_type,
                error_message=error_message,
                excerpt=excerpt,
                timed_out=timed_out,
            )

    # 2. The deepest traceback frame that lands inside the module.
    module_frames = [
        (match.group("path"), int(match.group("line")))
        for match in _TRACEBACK_FRAME.finditer(log)
    ]
    for path, line in reversed(module_frames):
        relative = _normalise(path, module_name)
        if relative and (not files or relative in files):
            return FailureAnalysis(
                blame=Blame(
                    file_path=relative,
                    kind=BlameKind.TRACEBACK,
                    reason="the deepest traceback frame inside the module is here",
                    line=line,
                    alternates=tuple(p for p in mentioned if p != relative),
                ),
                error_type=error_type,
                error_message=error_message,
                excerpt=excerpt,
                timed_out=timed_out,
            )

    # 3. A removed ORM member named in the message, matched against the tree.
    inferred = _blame_from_symbol(log, files or mentioned, reader)
    if inferred is not None:
        return FailureAnalysis(
            blame=inferred,
            error_type=error_type,
            error_message=error_message,
            excerpt=excerpt,
            timed_out=timed_out,
        )

    # 4. Nothing precise: fall back to the first module path mentioned at all.
    #    When the caller supplied an authoritative file list, a path outside it is
    #    not a candidate -- blaming a file the module does not contain would send
    #    the next attempt to re-transform nothing, which is worse than admitting
    #    the failure is undiagnosed.
    candidates = [p for p in mentioned if p in files] if files else mentioned
    if candidates:
        return FailureAnalysis(
            blame=Blame(
                file_path=candidates[0],
                kind=BlameKind.MENTIONED,
                reason="the log mentions this file but does not pinpoint the error",
                alternates=tuple(candidates[1:]),
            ),
            error_type=error_type,
            error_message=error_message,
            excerpt=excerpt,
            timed_out=timed_out,
        )

    return FailureAnalysis(
        blame=None,
        error_type=error_type,
        error_message=error_message,
        excerpt=excerpt,
        timed_out=timed_out,
    )


# --- retry policy ----------------------------------------------------------------


class StopReason(str, Enum):
    """Why the self-correction loop stopped."""

    PASSED = "passed"
    ATTEMPTS_EXHAUSTED = "attempts_exhausted"
    #: An attempt changed nothing, so another identical attempt cannot help.
    NO_PROGRESS = "no_progress"
    #: The log gave nothing to act on.
    UNDIAGNOSED = "undiagnosed"
    #: Validation never ran, so there is nothing to correct.
    UNVERIFIED = "unverified"


@dataclass
class CorrectionDecision:
    """Whether to try again, and what to hand the next attempt."""

    should_retry: bool
    stop_reason: StopReason | None = None
    target_file: str | None = None
    #: Human-readable note stored on the Attempt row.
    note: str = ""
    #: Text appended to the AI prompt: "your previous fix produced this error".
    error_context: str = ""


@dataclass
class CorrectionState:
    """Bookkeeping across the retry loop."""

    max_attempts: int
    attempt_no: int = 0
    #: Failure signatures already seen, to detect going in circles.
    seen_signatures: set[str] = field(default_factory=set)

    @property
    def attempts_remaining(self) -> int:
        """Attempts left before the cap is reached."""
        return max(0, self.max_attempts - self.attempt_no)


def failure_signature(analysis: FailureAnalysis) -> str:
    """A stable key for "the same failure again".

    Deliberately coarse -- file, error type and message -- because line numbers
    shift as fixes are applied while the underlying problem stays put.
    """
    return "|".join(
        [
            analysis.target_file or "?",
            analysis.error_type or "?",
            (analysis.error_message or "")[:200],
        ]
    )


def decide(
    analysis: FailureAnalysis,
    state: CorrectionState,
    *,
    made_changes: bool,
) -> CorrectionDecision:
    """Decide whether another correction round is worth attempting.

    ``made_changes`` reports whether the *previous* transform actually edited
    anything. It is the guard that stops the loop spinning: an unchanged tree
    against an unchanged failure will fail identically next time.
    """
    if state.attempts_remaining <= 0:
        return CorrectionDecision(
            should_retry=False,
            stop_reason=StopReason.ATTEMPTS_EXHAUSTED,
            note=(
                f"Stopped after {state.attempt_no} attempt(s): the configured cap "
                "was reached. The file is left for review rather than shipped."
            ),
        )

    if analysis.blame is None:
        return CorrectionDecision(
            should_retry=False,
            stop_reason=StopReason.UNDIAGNOSED,
            note=(
                "The install log did not point at any file in the module, so there "
                "is nothing to re-transform. Left for review."
            ),
        )

    if not made_changes:
        return CorrectionDecision(
            should_retry=False,
            stop_reason=StopReason.NO_PROGRESS,
            target_file=analysis.target_file,
            note=(
                "The previous round changed nothing, so retrying would reproduce "
                f"the same failure in {analysis.target_file}. Left for review."
            ),
        )

    signature = failure_signature(analysis)
    if signature in state.seen_signatures:
        return CorrectionDecision(
            should_retry=False,
            stop_reason=StopReason.NO_PROGRESS,
            target_file=analysis.target_file,
            note=(
                "This exact failure has already been seen, so the loop is not "
                f"converging on {analysis.target_file}. Left for review."
            ),
        )

    return CorrectionDecision(
        should_retry=True,
        target_file=analysis.target_file,
        note=(
            f"Attempt {state.attempt_no + 1}: re-transforming "
            f"{analysis.target_file} ({analysis.blame.reason})."
        ),
        error_context=build_error_context(analysis),
    )


def build_error_context(analysis: FailureAnalysis) -> str:
    """The prompt fragment describing what went wrong last time."""
    lines = ["Your previous fix produced this install error:"]
    if analysis.timed_out:
        lines.append(
            "The install did not finish within the timeout and was killed, which "
            "usually means an import loop or a blocking call at module load."
        )
    if analysis.error_type:
        message = analysis.error_message or ""
        lines.append(f"{analysis.error_type}: {message}")
    if analysis.blame:
        location = analysis.blame.file_path
        if analysis.blame.line:
            location += f":{analysis.blame.line}"
        lines.append(f"Reported at: {location} ({analysis.blame.reason}).")
    lines.append("")
    lines.append("Install log tail:")
    lines.append(analysis.excerpt)
    lines.append("")
    lines.append(
        "Fix the cause of this error. Change only what the error requires -- do "
        "not revisit unrelated code, and do not undo an edit that was correct."
    )
    return "\n".join(lines)
