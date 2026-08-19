"""Tests for the storage interfaces."""

from __future__ import annotations

import pytest

from app.db import get_session_factory, init_db
from app.models import (
    Attempt,
    AttemptStage,
    Change,
    ChangeSource,
    Confidence,
    Detector,
    Finding,
    FindingStatus,
    JobStatus,
    ValidationStatus,
)
from app.storage import (
    ANY_OWNER,
    LocalArtifactStore,
    SqlJobRepository,
    UnsafePathError,
    safe_relpath,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("models/sale_order.py", "models/sale_order.py"),
        ("models\\sale_order.py", "models/sale_order.py"),
        ("./views/./x.xml", "views/x.xml"),
        ("  a/b.py  ", "a/b.py"),
    ],
)
def test_safe_relpath_normalises(raw: str, expected: str) -> None:
    assert safe_relpath(raw).as_posix() == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "/etc/passwd", "C:/Windows/system32", "../x", "a/../../b", ".."],
)
def test_safe_relpath_rejects_unsafe(raw: str) -> None:
    with pytest.raises(UnsafePathError):
        safe_relpath(raw)


def test_artifact_store_roundtrip(settings) -> None:
    store = LocalArtifactStore(settings)
    store.create_workspace("job1")

    store.write_text("job1", "original/mod/__manifest__.py", "{'name': 'x'}")
    store.write_bytes("job1", "upload.zip", b"PK\x03\x04")

    assert store.read_text("job1", "original/mod/__manifest__.py") == "{'name': 'x'}"
    assert store.read_bytes("job1", "upload.zip") == b"PK\x03\x04"
    assert store.exists("job1", "upload.zip")
    assert not store.exists("job1", "nope.txt")
    assert store.list_files("job1", "original") == ["original/mod/__manifest__.py"]


def test_artifact_store_blocks_traversal(settings) -> None:
    store = LocalArtifactStore(settings)
    store.create_workspace("job1")

    with pytest.raises(UnsafePathError):
        store.write_text("job1", "../../escaped.txt", "nope")
    with pytest.raises(UnsafePathError):
        store.write_text("../other", "x.txt", "nope")


def test_artifact_store_create_workspace_is_destructive(settings) -> None:
    store = LocalArtifactStore(settings)
    store.create_workspace("job1")
    store.write_text("job1", "a.txt", "first")

    store.create_workspace("job1")

    assert not store.exists("job1", "a.txt")


def test_delete_workspace_is_idempotent(settings) -> None:
    store = LocalArtifactStore(settings)
    store.delete_workspace("never-existed")
    store.create_workspace("job1")
    store.delete_workspace("job1")
    store.delete_workspace("job1")

    assert not store.workspace("job1").exists()


def _repo() -> SqlJobRepository:
    init_db()
    return SqlJobRepository(get_session_factory())


def test_job_repository_lifecycle() -> None:
    repo = _repo()

    job_id = repo.create_job(
        source_version="18.0",
        target_version="19.0",
        module_name="demo_mod",
        original_filename="demo.zip",
    )

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert job is not None
    assert job.status is JobStatus.QUEUED
    assert job.validation_status is ValidationStatus.PENDING
    assert job.is_terminal is False

    repo.set_status(job_id, JobStatus.ANALYZING)
    assert repo.get_job(job_id, owner_id=ANY_OWNER).status is JobStatus.ANALYZING  # type: ignore[union-attr]

    repo.update_job(job_id, retry_count=2, partial=True, input_tokens=100)
    reloaded = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert reloaded is not None
    assert (reloaded.retry_count, reloaded.partial, reloaded.input_tokens) == (
        2,
        True,
        100,
    )

    repo.set_status(job_id, JobStatus.DONE)
    done = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert done is not None
    assert done.is_terminal is True
    assert done.finished_at is not None


def test_job_repository_rejects_unknown_column() -> None:
    repo = _repo()
    job_id = repo.create_job(
        source_version="18.0",
        target_version="19.0",
        module_name="m",
        original_filename=None,
    )

    with pytest.raises(AttributeError):
        repo.update_job(job_id, not_a_column=1)


def test_audit_records_are_persisted() -> None:
    repo = _repo()
    job_id = repo.create_job(
        source_version="18.0",
        target_version="19.0",
        module_name="m",
        original_filename=None,
    )

    finding_ids = repo.add_findings(
        job_id,
        [
            Finding(
                file_path="views/x.xml",
                line_start=10,
                line_end=10,
                category="view_attrs",
                detector=Detector.XML,
                confidence=Confidence.HIGH,
                kb_rule_id="xml.attrs_to_python",
                message="attrs= is removed",
                snippet="attrs=\"{'invisible': [('state','=','draft')]}\"",
            )
        ],
    )
    assert len(finding_ids) == 1

    repo.add_change(
        job_id,
        Change(
            finding_id=finding_ids[0],
            file_path="views/x.xml",
            old_hash="a" * 64,
            new_hash="b" * 64,
            source=ChangeSource.RULE,
            kb_rule_id="xml.attrs_to_python",
            rationale="Translated attrs domain to a Python expression.",
        ),
    )
    repo.add_attempt(
        job_id,
        Attempt(
            attempt_no=0,
            stage=AttemptStage.VALIDATE,
            status=ValidationStatus.FAILED,
            exit_code=1,
            log="ParseError",
            target_file="views/x.xml",
        ),
    )
    repo.set_finding_status(
        finding_ids[0], FindingStatus.AUTO_FIXED, review_reason=None
    )

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    assert job is not None
    assert len(job.findings) == 1
    assert job.findings[0].status is FindingStatus.AUTO_FIXED
    assert len(job.changes) == 1
    assert job.changes[0].source is ChangeSource.RULE
    assert len(job.attempts) == 1
    assert job.attempts[0].status is ValidationStatus.FAILED


def test_add_findings_with_empty_iterable_is_noop() -> None:
    repo = _repo()
    job_id = repo.create_job(
        source_version="18.0",
        target_version="19.0",
        module_name="m",
        original_filename=None,
    )

    assert repo.add_findings(job_id, []) == []

