"""Tests for failure analysis and the retry policy.

The log samples are the real shapes Odoo produces. Blaming the wrong file sends
the next attempt to rewrite innocent code, so the ordering of the patterns
(explicit > traceback > inferred > mentioned) is what these tests pin down.
"""

from __future__ import annotations

import pytest

from app.pipeline.corrector import (
    BlameKind,
    CorrectionState,
    StopReason,
    analyse_failure,
    build_error_context,
    decide,
    failure_signature,
)

MODULE = "sale_discount_approval"

PARSE_ERROR_LOG = """\
2026-08-17 10:14:23,880 1 INFO scratch odoo.modules.loading: loading sale_discount_approval
2026-08-17 10:14:24,102 1 ERROR scratch odoo.modules.registry: Failed to load registry
Traceback (most recent call last):
  File "/usr/lib/python3/dist-packages/odoo/modules/registry.py", line 92, in new
    odoo.modules.load_modules(registry, force_demo, status, update_module)
  File "/usr/lib/python3/dist-packages/odoo/tools/convert.py", line 700, in parse
    self._tag_root(de)
odoo.tools.convert.ParseError: while parsing views/discount_approval_views.xml:24
Invalid view sale.discount.approval.form: unknown attribute 'states' on <button>
"""

PYTHON_TRACEBACK_LOG = """\
2026-08-17 10:20:01,001 1 INFO scratch odoo.modules.loading: loading sale_discount_approval
Traceback (most recent call last):
  File "/usr/lib/python3/dist-packages/odoo/modules/loading.py", line 236, in load_module_graph
    load_openerp_module(package.name)
  File "/usr/lib/python3/dist-packages/odoo/modules/module.py", line 456, in load_openerp_module
    __import__('odoo.addons.' + module_name)
  File "/mnt/extra-addons/sale_discount_approval/models/sale_order.py", line 88, in <module>
    class SaleOrder(models.Model):
AttributeError: module 'odoo.api' has no attribute 'one'
"""

MISSING_MEMBER_LOG = """\
2026-08-17 10:25:00,000 1 ERROR scratch odoo.modules.loading: Failed to initialize
AttributeError: module 'odoo.api' has no attribute 'model_cr'
"""

VAGUE_LOG = """\
2026-08-17 10:30:00,000 1 WARNING scratch odoo.modules.loading: something odd
2026-08-17 10:30:01,000 1 ERROR scratch odoo: could not load sale_discount_approval/views/sale_order_views.xml
"""

OPAQUE_LOG = """\
2026-08-17 10:35:00,000 1 ERROR scratch odoo.sql_db: bad query
psycopg2.OperationalError: server closed the connection unexpectedly
"""


# --- explicit parse errors -------------------------------------------------------


def test_parse_error_names_file_and_line() -> None:
    analysis = analyse_failure(PARSE_ERROR_LOG, module_name=MODULE)

    assert analysis.blame is not None
    assert analysis.blame.file_path == "views/discount_approval_views.xml"
    assert analysis.blame.line == 24
    assert analysis.blame.kind is BlameKind.EXPLICIT
    assert analysis.blame.confident is True
    assert analysis.error_type == "odoo.tools.convert.ParseError"


def test_parse_error_wins_over_framework_traceback_frames() -> None:
    """The odoo/ frames in the traceback must not be blamed."""
    analysis = analyse_failure(PARSE_ERROR_LOG, module_name=MODULE)

    assert "dist-packages" not in (analysis.blame.file_path if analysis.blame else "")


def test_innermost_parse_error_is_used() -> None:
    log = (
        "ParseError: while parsing views/a.xml:5\n"
        "ParseError: while parsing views/b.xml:9\n"
    )

    analysis = analyse_failure(log, module_name=MODULE)

    assert analysis.blame.file_path == "views/b.xml"
    assert analysis.blame.line == 9


# --- python tracebacks -----------------------------------------------------------


def test_traceback_frame_inside_the_module_is_blamed() -> None:
    analysis = analyse_failure(PYTHON_TRACEBACK_LOG, module_name=MODULE)

    assert analysis.blame.file_path == "models/sale_order.py"
    assert analysis.blame.line == 88
    assert analysis.blame.kind is BlameKind.TRACEBACK
    assert analysis.error_type == "AttributeError"
    assert "no attribute 'one'" in analysis.error_message


def test_framework_only_traceback_is_not_blamed_on_the_module() -> None:
    log = (
        "Traceback (most recent call last):\n"
        '  File "/usr/lib/python3/dist-packages/odoo/service/server.py", line 1, in x\n'
        "RuntimeError: boom\n"
    )

    analysis = analyse_failure(log, module_name=MODULE)

    assert analysis.blame is None
    assert analysis.error_type == "RuntimeError"


def test_traceback_frames_are_filtered_against_the_known_file_list() -> None:
    """A frame naming a file the module does not contain must be ignored."""
    analysis = analyse_failure(
        PYTHON_TRACEBACK_LOG,
        module_name=MODULE,
        module_files=["models/discount_approval.py"],  # sale_order.py absent
    )

    assert analysis.blame is None or analysis.blame.file_path != "models/sale_order.py"


# --- symbol inference ------------------------------------------------------------


def test_removed_member_is_matched_against_file_contents() -> None:
    files = ["models/a.py", "models/b.py"]
    contents = {
        "models/a.py": "from odoo import models\n\n\nclass A(models.Model):\n    pass\n",
        "models/b.py": "from odoo import api\n\n\n@api.model_cr\ndef init(self):\n    pass\n",
    }

    analysis = analyse_failure(
        MISSING_MEMBER_LOG,
        module_name=MODULE,
        module_files=files,
        read_text=contents.get,
    )

    assert analysis.blame.file_path == "models/b.py"
    assert analysis.blame.kind is BlameKind.INFERRED


def test_symbol_inference_needs_a_matching_file() -> None:
    analysis = analyse_failure(
        MISSING_MEMBER_LOG,
        module_name=MODULE,
        module_files=["models/a.py"],
        read_text=lambda _p: "x = 1\n",
    )

    assert analysis.blame is None


def test_symbol_inference_ignores_unreadable_files() -> None:
    analysis = analyse_failure(
        MISSING_MEMBER_LOG,
        module_name=MODULE,
        module_files=["models/a.py"],
        read_text=lambda _p: None,
    )

    assert analysis.blame is None


# --- weak fallbacks --------------------------------------------------------------


def test_mentioned_path_is_the_last_resort() -> None:
    analysis = analyse_failure(VAGUE_LOG, module_name=MODULE)

    assert analysis.blame.file_path == "views/sale_order_views.xml"
    assert analysis.blame.kind is BlameKind.MENTIONED
    assert analysis.blame.confident is False


def test_log_with_no_module_reference_yields_no_blame() -> None:
    analysis = analyse_failure(OPAQUE_LOG, module_name=MODULE)

    assert analysis.blame is None
    assert analysis.target_file is None
    assert analysis.error_type == "psycopg2.OperationalError"


def test_empty_log_is_handled() -> None:
    analysis = analyse_failure("", module_name=MODULE)

    assert analysis.blame is None
    assert analysis.excerpt == ""


def test_alternates_are_recorded_for_a_human_to_check() -> None:
    log = (
        "ParseError: while parsing views/a.xml:3\n"
        "also touched models/b.py and views/c.xml\n"
    )

    analysis = analyse_failure(log, module_name=MODULE)

    assert analysis.blame.file_path == "views/a.xml"
    assert "models/b.py" in analysis.blame.alternates


def test_excerpt_is_bounded() -> None:
    analysis = analyse_failure("x" * 50_000, module_name=MODULE)

    assert len(analysis.excerpt) <= 6_000


# --- retry policy ----------------------------------------------------------------


def _analysis(file_path: str = "views/v.xml", message: str = "boom"):
    log = f"ParseError: while parsing {file_path}:1\nValueError: {message}\n"
    return analyse_failure(log, module_name=MODULE)


def test_retries_while_progress_is_being_made() -> None:
    state = CorrectionState(max_attempts=3, attempt_no=1)

    decision = decide(_analysis(), state, made_changes=True)

    assert decision.should_retry is True
    assert decision.target_file == "views/v.xml"
    assert "Attempt 2" in decision.note
    assert "Your previous fix produced this install error" in decision.error_context


def test_stops_when_the_attempt_cap_is_reached() -> None:
    state = CorrectionState(max_attempts=3, attempt_no=3)

    decision = decide(_analysis(), state, made_changes=True)

    assert decision.should_retry is False
    assert decision.stop_reason is StopReason.ATTEMPTS_EXHAUSTED
    assert "review" in decision.note


def test_stops_early_when_nothing_changed() -> None:
    """Retrying an unchanged tree against an unchanged failure cannot converge."""
    state = CorrectionState(max_attempts=3, attempt_no=1)

    decision = decide(_analysis(), state, made_changes=False)

    assert decision.should_retry is False
    assert decision.stop_reason is StopReason.NO_PROGRESS
    assert state.attempts_remaining == 2, "the cap was not the reason it stopped"


def test_stops_when_the_same_failure_recurs() -> None:
    analysis = _analysis()
    state = CorrectionState(max_attempts=3, attempt_no=1)
    state.seen_signatures.add(failure_signature(analysis))

    decision = decide(analysis, state, made_changes=True)

    assert decision.should_retry is False
    assert decision.stop_reason is StopReason.NO_PROGRESS
    assert "not converging" in decision.note


def test_stops_when_the_failure_cannot_be_diagnosed() -> None:
    state = CorrectionState(max_attempts=3)

    decision = decide(
        analyse_failure(OPAQUE_LOG, module_name=MODULE), state, made_changes=True
    )

    assert decision.should_retry is False
    assert decision.stop_reason is StopReason.UNDIAGNOSED


def test_signature_ignores_line_numbers() -> None:
    """Line numbers shift as fixes land; the underlying failure does not."""
    first = analyse_failure(
        "ParseError: while parsing views/v.xml:10\nValueError: same\n",
        module_name=MODULE,
    )
    second = analyse_failure(
        "ParseError: while parsing views/v.xml:42\nValueError: same\n",
        module_name=MODULE,
    )

    assert failure_signature(first) == failure_signature(second)


def test_signature_distinguishes_different_files() -> None:
    assert failure_signature(_analysis("views/a.xml")) != failure_signature(
        _analysis("views/b.xml")
    )


def test_attempts_remaining_never_goes_negative() -> None:
    assert CorrectionState(max_attempts=3, attempt_no=9).attempts_remaining == 0


# --- prompt context --------------------------------------------------------------


def test_error_context_carries_type_location_and_log() -> None:
    context = build_error_context(analyse_failure(PARSE_ERROR_LOG, module_name=MODULE))

    assert "Your previous fix produced this install error" in context
    assert "ParseError" in context
    assert "views/discount_approval_views.xml:24" in context
    assert "Install log tail" in context
    assert "do not undo an edit that was correct" in context


def test_error_context_explains_a_timeout() -> None:
    analysis = analyse_failure(
        PARSE_ERROR_LOG, module_name=MODULE, timed_out=True
    )

    context = build_error_context(analysis)

    assert "did not finish within the timeout" in context


@pytest.mark.parametrize("log", ["", "   ", "no exception here at all"])
def test_error_context_survives_a_useless_log(log: str) -> None:
    context = build_error_context(analyse_failure(log, module_name=MODULE))

    assert "Your previous fix produced this install error" in context
