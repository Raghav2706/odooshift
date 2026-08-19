"""End-to-end tests for the orchestrator and reporter.

The sandbox is stubbed so the state machine can be driven through every branch --
pass, fail-then-stop, unverified, and unrecoverable -- on a machine with no
Docker. The genuine install is the ``@pytest.mark.docker`` test at the bottom.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from lxml import etree

from app.config import Settings
from app.db import get_session_factory, init_db
from app.models import (
    ChangeSource,
    FindingStatus,
    JobStatus,
    ValidationStatus,
)
from app.pipeline import reporter
from app.pipeline.events import EventBus
from app.pipeline.orchestrator import Orchestrator, PipelineError, run_job
from app.pipeline.validator import ValidationOutcome
from app.storage import (
    ANY_OWNER,
    MIGRATED_DIR,
    MIGRATED_ZIP_FILENAME,
    ORIGINAL_DIR,
    REPORT_FILENAME,
    LocalArtifactStore,
    SqlJobRepository,
)
from tests.conftest import DEMO_MODULE_NAME


# --- stub sandbox ----------------------------------------------------------------


class StubValidator:
    """Returns scripted outcomes so every branch can be driven without Docker."""

    def __init__(self, *outcomes: ValidationOutcome):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def validate(self, module_root, *, module_name, target_version, job_id, on_log=None):
        self.calls.append(
            {
                "module_root": Path(module_root),
                "module_name": module_name,
                "target_version": target_version,
            }
        )
        outcome = self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]
        if on_log and outcome.log:
            for line in outcome.log.splitlines():
                on_log(line)
        return outcome


def passed(log: str = "odoo: Modules loaded.\n") -> ValidationOutcome:
    return ValidationOutcome(
        status=ValidationStatus.PASSED, exit_code=0, log=log
    )


def failed(log: str) -> ValidationOutcome:
    return ValidationOutcome(status=ValidationStatus.FAILED, exit_code=1, log=log)


def skipped(reason: str = "No usable Docker daemon") -> ValidationOutcome:
    return ValidationOutcome(status=ValidationStatus.SKIPPED, skipped_reason=reason)


PARSE_FAILURE = (
    "2026-08-17 10:14:23 1 INFO scratch odoo.modules.loading: loading "
    f"{DEMO_MODULE_NAME}\n"
    "Traceback (most recent call last):\n"
    '  File "/usr/lib/python3/dist-packages/odoo/tools/convert.py", line 700, in parse\n'
    "odoo.tools.convert.ParseError: while parsing views/sale_order_views.xml:31\n"
    "Invalid view: unknown field 'nope'\n"
)


# --- fixtures --------------------------------------------------------------------


@pytest.fixture
def repo() -> SqlJobRepository:
    init_db()
    return SqlJobRepository(get_session_factory())


@pytest.fixture
def store(settings) -> LocalArtifactStore:
    return LocalArtifactStore(settings)


@pytest.fixture
def seeded_job(repo, store, demo_module_dir: Path):
    """A QUEUED job with the demo module already extracted, as the API leaves it."""

    def build(*, source: str = "18.0", target: str = "19.0") -> str:
        job_id = repo.create_job(
            source_version=source,
            target_version=target,
            module_name=DEMO_MODULE_NAME,
            original_filename="demo.zip",
            hop_plan=f"{source}>{target}",
        )
        store.create_workspace(job_id)
        destination = store.local_path(job_id, f"{ORIGINAL_DIR}/{DEMO_MODULE_NAME}")
        shutil.copytree(demo_module_dir, destination)
        return job_id

    return build


def orchestrate(repo, store, job_id, validator, event_bus=None, ai=None):
    return Orchestrator(
        repo, store, validator=validator, event_bus=event_bus or EventBus(), ai=ai
    ).run(job_id)


def make_ai(replies):
    """An :class:`AiTransformer` backed by a scripted fake provider."""
    from app.ai.cache import TransformCache
    from app.ai.client import AiTransformer
    from tests.test_ai_client import FakeProvider

    settings = Settings()
    return AiTransformer(
        settings,
        provider=FakeProvider(replies, settings=settings),
        cache=TransformCache(None, enabled=False),
    )


def make_no_ai():
    """An :class:`AiTransformer` with no provider at all -- the default demo."""
    from app.ai.cache import TransformCache
    from app.ai.client import AiTransformer
    from app.ai.provider import NullProvider

    settings = Settings()
    return AiTransformer(
        settings,
        provider=NullProvider(settings),
        cache=TransformCache(None, enabled=False),
    )


def reply_json(new_code: str, rationale: str = "model edit"):
    """A well-formed model reply, as the provider would return it."""
    import json

    from app.ai.provider import Completion

    return Completion(
        text=json.dumps({"new_code": new_code, "rationale": rationale}),
        input_tokens=120,
        output_tokens=60,
        model="fake-model-1",
    )


def _file_in_prompt(prompt) -> str:
    """The file content the prompt sent, read back out of its last code fence.

    Lets a fake provider echo its input, which is how a refusal ("returned
    unchanged") is simulated without the test knowing which file was chosen.
    """
    fences = prompt.user.split("```")
    # Fenced blocks are the odd-indexed segments; the file is always the last.
    body = fences[-2] if len(fences) >= 3 else ""
    # The fence contributes one newline at each end. Strip exactly those --
    # `strip()` would also eat the file's own trailing newline and the echo
    # would no longer be byte-identical.
    if body.startswith("\n"):
        body = body[1:]
    if body.endswith("\n"):
        body = body[:-1]
    return body


def _echo_completion(prompt):
    """A reply that returns the file exactly as received -- an honest refusal."""
    return reply_json(_file_in_prompt(prompt), "no safe equivalent in the target")


# --- the happy path --------------------------------------------------------------


def test_passing_install_reaches_done(repo, store, seeded_job) -> None:
    job_id = seeded_job()

    outcome = orchestrate(repo, store, job_id, StubValidator(passed()))

    assert outcome.status is JobStatus.DONE
    assert outcome.validation is ValidationStatus.PASSED
    assert outcome.changes > 8
    assert outcome.attempts == 1

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert job.status is JobStatus.DONE
    assert job.validation_status is ValidationStatus.PASSED
    assert job.validation_exit_code == 0


def test_needs_review_makes_a_passing_job_partial(repo, store, seeded_job) -> None:
    """The fixture has legacy JS, which no install can vouch for."""
    job_id = seeded_job()

    outcome = orchestrate(repo, store, job_id, StubValidator(passed()))

    assert outcome.validation is ValidationStatus.PASSED
    assert outcome.needs_review > 0
    assert outcome.partial is True, "outstanding review work means partial"
    assert repo.get_job(job_id, owner_id=ANY_OWNER).partial is True


def test_working_tree_is_written_and_original_untouched(
    repo, store, seeded_job
) -> None:
    job_id = seeded_job()
    original_manifest = store.read_text(
        job_id, f"{ORIGINAL_DIR}/{DEMO_MODULE_NAME}/__manifest__.py"
    )

    orchestrate(repo, store, job_id, StubValidator(passed()))

    migrated = store.read_text(
        job_id, f"{MIGRATED_DIR}/{DEMO_MODULE_NAME}/__manifest__.py"
    )
    assert '"19.0.1.0.0"' in migrated
    # The diff baseline must never be mutated.
    assert (
        store.read_text(job_id, f"{ORIGINAL_DIR}/{DEMO_MODULE_NAME}/__manifest__.py")
        == original_manifest
    )
    assert '"18.0.1.0.0"' in original_manifest


def test_findings_and_changes_are_persisted(repo, store, seeded_job) -> None:
    job_id = seeded_job()

    orchestrate(repo, store, job_id, StubValidator(passed()))

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert len(job.findings) > 30
    assert len(job.changes) > 8
    assert all(c.source is ChangeSource.RULE for c in job.changes)
    assert all(len(c.old_hash) == 64 and len(c.new_hash) == 64 for c in job.changes)
    assert all(c.rationale for c in job.changes)

    statuses = {f.status for f in job.findings}
    assert FindingStatus.AUTO_FIXED in statuses
    assert FindingStatus.NEEDS_REVIEW in statuses
    assert FindingStatus.PENDING not in statuses, "every finding must be resolved"


def test_javascript_findings_stay_needs_review_even_on_a_pass(
    repo, store, seeded_job
) -> None:
    job_id = seeded_job()

    orchestrate(repo, store, job_id, StubValidator(passed()))

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    js = [f for f in job.findings if f.file_path.endswith(".js")]
    assert js
    assert all(f.status is FindingStatus.NEEDS_REVIEW for f in js)
    assert all("install" in (f.review_reason or "") for f in js)


# --- failure and self-correction --------------------------------------------------


def test_failed_install_stops_early_instead_of_burning_the_cap(
    repo, store, seeded_job
) -> None:
    """One retry is warranted; a second is not.

    The first transform really did change files, so re-transforming the blamed
    file is worth a try. That retry changes nothing -- the deterministic pass is
    idempotent and there is no AI provider -- so the loop stops at two installs
    rather than spending the full three-attempt budget rediscovering that.
    """
    job_id = seeded_job()
    validator = StubValidator(failed(PARSE_FAILURE))

    outcome = orchestrate(repo, store, job_id, validator)

    assert outcome.status is JobStatus.DONE
    assert outcome.partial is True
    assert outcome.validation is ValidationStatus.FAILED
    assert len(validator.calls) == 2, "stopped short of the 3-attempt cap"

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    correcting = [a for a in job.attempts if a.stage.value == "self_correct"]
    assert len(correcting) == 2
    assert correcting[0].target_file == "views/sale_order_views.xml"
    # The second round is the one that reports no progress.
    assert "changed nothing" in correcting[1].notes
    assert job.retry_count == 1


def test_self_correction_records_the_blamed_file(repo, store, seeded_job) -> None:
    job_id = seeded_job()

    orchestrate(repo, store, job_id, StubValidator(failed(PARSE_FAILURE)))

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    attempt = next(a for a in job.attempts if a.stage.value == "self_correct")
    assert attempt.target_file == "views/sale_order_views.xml"
    assert "ParseError" in (attempt.traceback or "")


def test_undiagnosable_failure_stops_immediately(repo, store, seeded_job) -> None:
    job_id = seeded_job()
    opaque = "psycopg2.OperationalError: server closed the connection\n"

    outcome = orchestrate(repo, store, job_id, StubValidator(failed(opaque)))

    assert outcome.partial is True
    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    attempt = next(a for a in job.attempts if a.stage.value == "self_correct")
    assert attempt.target_file is None
    assert "did not point at any file" in attempt.notes


def test_a_failed_job_still_gets_a_report_and_a_zip(repo, store, seeded_job) -> None:
    """Diffs are what let someone see what happened, pass or fail."""
    job_id = seeded_job()

    orchestrate(repo, store, job_id, StubValidator(failed(PARSE_FAILURE)))

    assert store.exists(job_id, REPORT_FILENAME)
    assert store.exists(job_id, MIGRATED_ZIP_FILENAME)
    report = store.read_text(job_id, REPORT_FILENAME)
    assert "Not verified" in report


# --- unverified ------------------------------------------------------------------


def test_skipped_validation_still_completes_but_is_partial(
    repo, store, seeded_job
) -> None:
    job_id = seeded_job()

    outcome = orchestrate(repo, store, job_id, StubValidator(skipped()))

    assert outcome.status is JobStatus.DONE
    assert outcome.validation is ValidationStatus.SKIPPED
    assert outcome.partial is True, "unverified is never a clean pass"

    report = store.read_text(job_id, REPORT_FILENAME)
    assert "Unverified" in report
    assert "This is not a pass" in report


def test_odoo_20_target_is_reported_unverified(repo, store, seeded_job) -> None:
    job_id = seeded_job(source="19.0", target="20.0")

    outcome = orchestrate(
        repo,
        store,
        job_id,
        StubValidator(skipped("Odoo 20.0 has no published Docker image")),
    )

    assert outcome.partial is True
    assert outcome.validation is ValidationStatus.SKIPPED
    assert "no published Docker image" in store.read_text(job_id, REPORT_FILENAME)


# --- unrecoverable ---------------------------------------------------------------


def test_missing_source_tree_fails_the_job(repo, store) -> None:
    job_id = repo.create_job(
        source_version="18.0",
        target_version="19.0",
        module_name="ghost",
        original_filename=None,
    )
    store.create_workspace(job_id)

    outcome = orchestrate(repo, store, job_id, StubValidator(passed()))

    assert outcome.status is JobStatus.FAILED
    assert "missing" in outcome.error
    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert job.status is JobStatus.FAILED
    assert job.error


def test_unknown_job_raises(repo, store) -> None:
    with pytest.raises(KeyError):
        orchestrate(repo, store, "nope", StubValidator(passed()))


def test_run_job_wrapper_works(repo, store, seeded_job) -> None:
    job_id = seeded_job()

    outcome = run_job(
        job_id, repo=repo, store=store, validator=StubValidator(passed()),
        event_bus=EventBus(),
    )

    assert outcome.status is JobStatus.DONE


# --- events ----------------------------------------------------------------------


def test_stage_transitions_are_published_in_order(repo, store, seeded_job) -> None:
    job_id = seeded_job()
    event_bus = EventBus()

    orchestrate(repo, store, job_id, StubValidator(passed()), event_bus)

    stages = [
        e.data["status"]
        for e in event_bus.history(job_id)
        if e.kind == "stage"
    ]
    assert stages == [
        "ANALYZING",
        "TRANSFORMING",
        "VALIDATING",
        "REPORTING",
    ]


def test_failing_run_publishes_the_self_correcting_stage(
    repo, store, seeded_job
) -> None:
    """The stage the UI paints amber must actually be emitted."""
    job_id = seeded_job()
    event_bus = EventBus()

    orchestrate(repo, store, job_id, StubValidator(failed(PARSE_FAILURE)), event_bus)

    stages = [e.data["status"] for e in event_bus.history(job_id) if e.kind == "stage"]
    assert "SELF_CORRECTING" in stages
    assert stages.index("VALIDATING") < stages.index("SELF_CORRECTING")


def test_install_log_lines_are_streamed(repo, store, seeded_job) -> None:
    job_id = seeded_job()
    event_bus = EventBus()

    orchestrate(
        repo, store, job_id, StubValidator(passed("line one\nline two\n")), event_bus
    )

    logs = [e.message for e in event_bus.history(job_id) if e.kind == "log"]
    assert "line one" in logs and "line two" in logs


def test_error_lines_are_marked_as_errors(repo, store, seeded_job) -> None:
    job_id = seeded_job()
    event_bus = EventBus()

    orchestrate(repo, store, job_id, StubValidator(failed(PARSE_FAILURE)), event_bus)

    error_logs = [
        e.message for e in event_bus.history(job_id) if e.kind == "log" and e.level == "error"
    ]
    assert any("ParseError" in message for message in error_logs)


def test_terminal_event_closes_the_stream(repo, store, seeded_job) -> None:
    job_id = seeded_job()
    event_bus = EventBus()

    orchestrate(repo, store, job_id, StubValidator(passed()), event_bus)

    kinds = [e.kind for e in event_bus.history(job_id)]
    assert kinds[-1] == "done"
    assert event_bus.is_closed(job_id) is True


def test_pipeline_failure_publishes_an_error_event(repo, store) -> None:
    job_id = repo.create_job(
        source_version="18.0",
        target_version="19.0",
        module_name="ghost",
        original_filename=None,
    )
    store.create_workspace(job_id)
    event_bus = EventBus()

    orchestrate(repo, store, job_id, StubValidator(passed()), event_bus)

    assert [e.kind for e in event_bus.history(job_id)][-1] == "error"
    assert event_bus.is_closed(job_id) is True


# --- reporter --------------------------------------------------------------------


def test_report_contains_diffs_rationales_and_hashes(repo, store, seeded_job) -> None:
    job_id = seeded_job()
    orchestrate(repo, store, job_id, StubValidator(passed()))

    report = store.read_text(job_id, REPORT_FILENAME)

    assert f"# Migration report — {DEMO_MODULE_NAME}" in report
    assert "**Verified.**" in report
    assert "```diff" in report
    assert "-                            states=" in report
    assert "+                            invisible=" in report
    # Every change's rationale and hash pair must be present.
    assert "[rule]" in report
    assert "→ `" in report
    assert "## Needs review" in report
    assert "## Install log" in report
    assert job_id in report


def test_report_lists_the_hop_route(repo, store, seeded_job) -> None:
    job_id = seeded_job(source="16.0", target="19.0")
    repo.update_job(job_id, hop_plan="16.0>17.0,17.0>18.0,18.0>19.0")

    orchestrate(repo, store, job_id, StubValidator(passed()))

    report = store.read_text(job_id, REPORT_FILENAME)
    assert "16.0 -> 17.0 -> 18.0 -> 19.0" in report


def test_report_shows_the_attempt_table(repo, store, seeded_job) -> None:
    job_id = seeded_job()

    orchestrate(repo, store, job_id, StubValidator(failed(PARSE_FAILURE)))

    report = store.read_text(job_id, REPORT_FILENAME)
    assert "| Attempt | Stage | Result | Exit code | File blamed |" in report
    assert "**FAILED**" in report
    assert "`views/sale_order_views.xml`" in report


def test_zip_is_the_migrated_module_and_reingestible(repo, store, seeded_job) -> None:
    from app.packaging import inspect_zip

    job_id = seeded_job()
    orchestrate(repo, store, job_id, StubValidator(passed()))

    payload = store.read_bytes(job_id, MIGRATED_ZIP_FILENAME)
    inspection = inspect_zip(payload, original_filename="migrated.zip")

    assert inspection.module_name == DEMO_MODULE_NAME
    assert "__manifest__.py" in inspection.files
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        manifest = archive.read(f"{DEMO_MODULE_NAME}/__manifest__.py").decode()
        views = archive.read(
            f"{DEMO_MODULE_NAME}/views/discount_approval_views.xml"
        ).decode()
    assert '"19.0.1.0.0"' in manifest
    assert etree.fromstring(views.encode()).xpath("//tree") == []


def test_diffs_are_built_from_audit_rows(repo, store, seeded_job) -> None:
    """A file that differs with no Change row would be a bug; this makes it visible."""
    job_id = seeded_job()
    orchestrate(repo, store, job_id, StubValidator(passed()))
    job = repo.get_job(job_id, owner_id=ANY_OWNER)

    diffs = reporter.build_file_diffs(store, job)

    changed_files = {c.file_path for c in job.changes}
    assert {d.file_path for d in diffs} == changed_files
    for diff in diffs:
        assert diff.unified, f"{diff.file_path} has no diff text"
        assert diff.added or diff.removed


def test_long_diffs_are_truncated_with_a_pointer_to_the_zip(
    repo, store, seeded_job, monkeypatch
) -> None:
    monkeypatch.setattr(reporter, "MAX_DIFF_LINES", 5)
    job_id = seeded_job()
    orchestrate(repo, store, job_id, StubValidator(passed()))
    job = repo.get_job(job_id, owner_id=ANY_OWNER)

    diffs = reporter.build_file_diffs(store, job)

    truncated = [d for d in diffs if d.truncated]
    assert truncated
    assert "omitted" in truncated[0].unified
    assert "downloaded zip" in truncated[0].unified


def test_report_survives_a_job_with_no_changes(repo, store, demo_module_dir) -> None:
    """A clean module produces an honest, empty report rather than an error."""
    job_id = repo.create_job(
        source_version="18.0",
        target_version="19.0",
        module_name="clean_mod",
        original_filename=None,
    )
    store.create_workspace(job_id)
    root = store.local_path(job_id, f"{ORIGINAL_DIR}/clean_mod")
    root.mkdir(parents=True)
    (root / "__manifest__.py").write_text(
        '{"name": "Clean", "version": "19.0.1.0.0", "depends": ["base"]}',
        encoding="utf-8",
    )

    outcome = orchestrate(repo, store, job_id, StubValidator(passed()))

    assert outcome.status is JobStatus.DONE
    assert outcome.changes == 0
    assert outcome.partial is False, "nothing to fix and a passing install is clean"
    report = store.read_text(job_id, REPORT_FILENAME)
    assert "No files were modified." in report


# --- API wiring ------------------------------------------------------------------


def test_uploading_a_module_starts_the_pipeline(
    auth_client, demo_module_zip: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/jobs must actually kick the job off, not leave it QUEUED."""
    import time

    from app.config import reset_settings_cache

    monkeypatch.setenv("ODOOSHIFT_AUTORUN_PIPELINE", "true")
    reset_settings_cache()

    response = auth_client.post(
        "/api/jobs",
        files={"file": ("demo.zip", demo_module_zip, "application/zip")},
        data={"source_version": "18.0", "target_version": "19.0"},
    )
    assert response.status_code == 201
    job_id = response.json()["job_id"]

    # Docker is disabled under test, so the run settles quickly on SKIPPED.
    deadline = time.monotonic() + 60
    body = None
    while time.monotonic() < deadline:
        body = auth_client.get(f"/api/jobs/{job_id}").json()
        if body["status"] in ("DONE", "FAILED"):
            break
        time.sleep(0.25)

    assert body is not None
    assert body["status"] == "DONE", body
    assert body["validation_status"] == "SKIPPED"
    assert body["partial"] is True
    assert body["findings"], "the analyzer should have run"
    assert body["changes"], "the transformer should have run"
    assert body["artifacts"] == {"report": True, "zip": True}


@pytest.mark.docker
def test_full_pipeline_against_a_real_odoo_container(
    repo, store, seeded_job, monkeypatch
) -> None:
    """The only test that proves a migration. Needs a running Docker daemon."""
    monkeypatch.setenv("ODOOSHIFT_DOCKER_ENABLED", "true")
    # The fixture depends on sale_management, whose dependency tree takes minutes
    # to install into a cold database. The 120s production default would kill the
    # run mid-install and report a failure that says nothing about the migration.
    monkeypatch.setenv("ODOOSHIFT_INSTALL_TIMEOUT_SECONDS", "900")
    from app.config import Settings, reset_settings_cache

    reset_settings_cache()
    from app.pipeline.validator import SandboxValidator

    job_id = seeded_job()
    settings = Settings()
    validator = SandboxValidator(settings)
    ok, reason = validator.available()
    if not ok:
        pytest.skip(f"docker unavailable: {reason}")

    outcome = Orchestrator(
        repo, store, settings=settings, validator=validator, event_bus=EventBus()
    ).run(job_id)

    assert outcome.status is JobStatus.DONE
    # STRICT: rules-only on the demo fixture is a green install, so require it.
    # Accepting FAILED here made the job pass whatever the sandbox decided,
    # which is the one thing this test exists to check.
    assert outcome.validation is ValidationStatus.PASSED, (
        "the full pipeline no longer produces an installable module; "
        f"validation={outcome.validation.value}. Install log tail:\n"
        f"{(repo.get_job(job_id, owner_id=ANY_OWNER).validation_log or '')[-4000:]}"
    )
    assert store.exists(job_id, REPORT_FILENAME)
    assert store.exists(job_id, MIGRATED_ZIP_FILENAME)
    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert job.validation_log

    # A non-partial DONE is only reachable through exit code 0, so this is the
    # one assertion that distinguishes a proven migration from a reported one.
    if outcome.validation is ValidationStatus.PASSED:
        assert job.validation_exit_code == 0
    else:
        print(f"\n[docker] install failed; tail:\n{job.validation_log[-3000:]}")


# --- the AI transform step -------------------------------------------------------


def _ai_changes(job) -> list:
    """Audit rows attributed to the model rather than a rule."""
    return [c for c in job.changes if c.source is ChangeSource.AI]


def test_ai_fixes_are_audited_like_rule_fixes(repo, store, seeded_job) -> None:
    """An AI edit is a Change row with source=AI, hashes and a rationale.

    The fixture's `name_get` and `_sql_constraints` findings have no mechanical
    fix, so they are exactly what reaches the model.
    """
    job_id = seeded_job()
    # Enough scripted replies for every pending item; the fake asserts if the
    # pipeline asks for more than it was given.
    replies = [
        reply_json("# migrated by the model\n", "ported name_get to _compute_display_name")
        for _ in range(40)
    ]
    ai = make_ai(replies)

    outcome = orchestrate(repo, store, job_id, StubValidator(passed()), ai=ai)

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    ai_rows = _ai_changes(job)
    assert ai_rows, "the model's edits must be recorded"
    for row in ai_rows:
        assert row.old_hash and row.new_hash
        assert row.old_hash != row.new_hash
        assert row.rationale
        assert row.kb_rule_id, "an AI fix still names the rule that triggered it"
    assert outcome.status is JobStatus.DONE
    # Token accounting reaches the job record.
    assert job.ai_calls > 0
    assert job.input_tokens > 0


def test_a_declined_ai_fix_leaves_the_file_alone(repo, store, seeded_job) -> None:
    """Returning the file unchanged is an honest refusal, not a change."""
    job_id = seeded_job()
    # The provider echoes back whatever it was given, which the client detects
    # as `unchanged`.
    ai = make_ai([])
    ai.provider.complete = lambda prompt: _echo_completion(prompt)

    orchestrate(repo, store, job_id, StubValidator(passed()), ai=ai)

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert _ai_changes(job) == [], "a refusal must not produce an audit row"
    # And the finding is still flagged for a human.
    assert any(f.status is FindingStatus.NEEDS_REVIEW for f in job.findings)


def test_an_unreachable_model_does_not_fail_the_job(repo, store, seeded_job) -> None:
    """A provider outage degrades to needs-review, never to a crash."""
    from app.ai.provider import ProviderError

    job_id = seeded_job()
    ai = make_ai([])

    def always_down(_prompt):
        raise ProviderError("connection refused")

    ai.provider.complete = always_down

    outcome = orchestrate(repo, store, job_id, StubValidator(passed()), ai=ai)

    assert outcome.status is JobStatus.DONE
    assert outcome.partial is True
    assert outcome.needs_review > 0
    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert _ai_changes(job) == []


def test_self_correction_sends_the_traceback_and_records_the_fix(
    repo, store, seeded_job
) -> None:
    """A failed install must actually reach the model, then pass."""
    job_id = seeded_job()
    trace = (
        "Traceback (most recent call last):\n"
        '  File "/mnt/extra-addons/sale_discount_approval/models/sale_order.py", '
        "line 12, in <module>\n"
        "AttributeError: module 'odoo.api' has no attribute 'multi'\n"
    )
    ai = make_ai([])
    prompts = []

    def answer(prompt):
        prompts.append(prompt)
        # The correction must propose something *different* from what is already
        # on disk, or the client rightly treats it as a no-op and records
        # nothing. Keying on the prompt keeps the two rounds distinguishable.
        if "install FAILED" in prompt.user:
            return reply_json(
                "# corrected after the failed install\n",
                "removed the stale api.multi decorator",
            )
        return reply_json("# first pass\n", "ported to the 19.0 API")

    ai.provider.complete = answer
    validator = StubValidator(failed(trace), passed())

    outcome = orchestrate(repo, store, job_id, validator, ai=ai)

    assert outcome.validation is ValidationStatus.PASSED
    assert len(validator.calls) == 2, "one failed install, then one that passed"
    assert repo.get_job(job_id, owner_id=ANY_OWNER).retry_count == 1

    # The correction prompt quoted the real error.
    correction = next(p for p in prompts if "install FAILED" in p.user)
    assert "AttributeError" in correction.user
    assert "has no attribute 'multi'" in correction.user
    assert "attempt 1" in correction.user

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    corrections = [c for c in _ai_changes(job) if "self-correction" in c.rationale]
    assert corrections, "the corrective edit must be attributed as such"
    assert all(c.attempt_no == 1 for c in corrections)
    # It edited the file the traceback blamed, not some other file.
    assert all(c.file_path == "models/sale_order.py" for c in corrections)


def test_a_correction_that_changes_nothing_records_nothing(
    repo, store, seeded_job
) -> None:
    """A no-op must not become an audit row.

    If the model answers a correction with the content already on disk, there is
    no change to record. Writing one anyway would put a hash pair in the report
    that the zip cannot corroborate.
    """
    job_id = seeded_job()
    trace = (
        "Traceback (most recent call last):\n"
        '  File "/mnt/extra-addons/sale_discount_approval/models/sale_order.py", '
        "line 12, in <module>\n"
        "AttributeError: module 'odoo.api' has no attribute 'multi'\n"
    )
    ai = make_ai([])
    # The same answer every time, so the correction round proposes exactly what
    # the transform round already wrote.
    ai.provider.complete = lambda prompt: reply_json("# same\n", "unchanged answer")

    orchestrate(repo, store, job_id, StubValidator(failed(trace), passed()), ai=ai)

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert not [c for c in _ai_changes(job) if "self-correction" in c.rationale]
    # Each recorded change is a genuine transition.
    assert all(c.old_hash != c.new_hash for c in job.changes)


def test_without_a_provider_the_pipeline_still_completes(repo, store, seeded_job) -> None:
    """The rules-only path stays fully functional."""
    job_id = seeded_job()

    outcome = orchestrate(repo, store, job_id, StubValidator(passed()), ai=make_no_ai())

    assert outcome.status is JobStatus.DONE
    assert outcome.changes > 8, "the rule transforms still all apply"
    assert outcome.needs_review > 0, "AI-only findings are handed to a human"
    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert job.ai_calls == 0
    assert _ai_changes(job) == []


def test_an_ai_edit_does_not_clear_an_always_review_finding(
    repo, store, seeded_job
) -> None:
    """A model rewriting the JS does not make the JS verified.

    `always_review` rules stay needs-review however well the transform went and
    however green the install is, because no module install exercises browser
    code. This is the one place a successful edit must NOT clear the flag.
    """
    job_id = seeded_job()
    ai = make_ai([])
    ai.provider.complete = lambda prompt: reply_json(
        "export class Widget {}\n", "converted to an ES module"
    )

    orchestrate(repo, store, job_id, StubValidator(passed()), ai=ai)

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    js_findings = [f for f in job.findings if f.file_path.endswith(".js")]
    assert js_findings
    assert all(f.status is FindingStatus.NEEDS_REVIEW for f in js_findings)
    assert all("install" in (f.review_reason or "") for f in js_findings)

    # The edit itself was still made and audited -- it is reviewed, not skipped.
    js_changes = [c for c in _ai_changes(job) if c.file_path.endswith(".js")]
    assert js_changes, "the model's JS edit is still recorded"


def test_a_successful_ai_edit_still_leaves_javascript_needs_review(
    repo, store, seeded_job
) -> None:
    """`always_review` must beat a successful AI transform.

    The spec is explicit that legacy JS is routed to the model AND always marked
    needs-review, because no install can prove JavaScript correct -- Odoo loads
    assets in the browser, not during `-i`. A model confidently rewriting
    `odoo.define()` is exactly the case where a green install would otherwise
    read as a guarantee it cannot give.
    """
    job_id = seeded_job()
    ai = make_ai([reply_json("// rewritten as an ES module\n", "ported to ESM")] * 40)

    orchestrate(repo, store, job_id, StubValidator(passed()), ai=ai)

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    js_findings = [f for f in job.findings if f.file_path.endswith(".js")]
    assert js_findings, "the fixture's legacy JS must be found"
    assert all(f.status is FindingStatus.NEEDS_REVIEW for f in js_findings), (
        "a model rewrite must not upgrade JS to auto-fixed"
    )
    # The model's edit is still recorded -- suppressed review status, not a
    # suppressed change: the diff has to show what it did.
    js_changes = [c for c in job.changes if c.file_path.endswith(".js")]
    assert js_changes and all(c.source is ChangeSource.AI for c in js_changes)


def test_the_report_names_the_model_that_edited_the_code(
    repo, store, seeded_job
) -> None:
    """"An AI changed this" is not provenance; the model has to be named."""
    job_id = seeded_job()
    ai = make_ai([reply_json("# by the model\n", "ported name_get")] * 40)

    orchestrate(repo, store, job_id, StubValidator(passed()), ai=ai)

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert job.ai_provider == "fake"
    assert job.ai_model == "fake-model-1"

    report = store.read_text(job_id, REPORT_FILENAME)
    assert "fake-model-1" in report, "the report must name the model"
    assert "AI model" in report
