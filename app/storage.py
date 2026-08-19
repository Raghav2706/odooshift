"""Storage layer, kept behind interfaces.

Two concerns are separated so a hosted backend (e.g. Supabase Postgres +
object storage) can replace either half without the pipeline noticing:

``ArtifactStore``   byte blobs and source trees belonging to a job
``JobRepository``   job/finding/change/attempt records

Pipeline stages depend only on the abstract classes in this module. The local
implementations below are the v1 defaults.
"""

from __future__ import annotations

import shutil
from abc import ABC, abstractmethod
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import Attempt, Change, Finding, Job, JobStatus, User, utcnow


class _AnyOwner:
    """Sentinel meaning "skip the ownership filter" (pipeline-internal reads).

    Ownership is a required keyword on every job read, so a new call site cannot
    silently omit it -- it has to say ``owner_id=ANY_OWNER`` on purpose, which
    is greppable in review.
    """

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "ANY_OWNER"


ANY_OWNER = _AnyOwner()

OwnerFilter = str | _AnyOwner

#: Sub-directory names used inside a job workspace.
UPLOAD_FILENAME = "upload.zip"
ORIGINAL_DIR = "original"
MIGRATED_DIR = "migrated"
REPORT_FILENAME = "report.md"
MIGRATED_ZIP_FILENAME = "migrated.zip"


class UnsafePathError(ValueError):
    """Raised when a relative path would escape the job workspace."""


def safe_relpath(raw: str) -> PurePosixPath:
    """Validate and normalise a workspace-relative POSIX path.

    Rejects absolute paths, drive letters, and any ``..`` component. This is
    the single choke point for paths that originate in an uploaded archive or
    an API request, both of which are untrusted.
    """
    text = (raw or "").strip().replace("\\", "/")
    if not text:
        raise UnsafePathError("path must not be empty")
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        raise UnsafePathError(f"absolute paths are not allowed: {raw!r}")
    parts: list[str] = []
    for part in PurePosixPath(text).parts:
        if part in (".", ""):
            continue
        if part == "..":
            raise UnsafePathError(f"path traversal is not allowed: {raw!r}")
        parts.append(part)
    if not parts:
        raise UnsafePathError(f"path resolves to nothing: {raw!r}")
    return PurePosixPath(*parts)


class ArtifactStore(ABC):
    """Byte-level storage for a job's inputs, working trees and outputs."""

    @abstractmethod
    def create_workspace(self, job_id: str) -> None:
        """Create empty storage for ``job_id``, replacing anything present."""

    @abstractmethod
    def delete_workspace(self, job_id: str) -> None:
        """Remove all storage for ``job_id``. Idempotent."""

    @abstractmethod
    def write_bytes(self, job_id: str, rel_path: str, payload: bytes) -> None:
        """Write ``payload`` at ``rel_path`` inside the job workspace."""

    @abstractmethod
    def read_bytes(self, job_id: str, rel_path: str) -> bytes:
        """Return the bytes stored at ``rel_path``."""

    @abstractmethod
    def exists(self, job_id: str, rel_path: str) -> bool:
        """True when ``rel_path`` exists in the job workspace."""

    @abstractmethod
    def list_files(self, job_id: str, rel_dir: str) -> list[str]:
        """Return workspace-relative paths of every file under ``rel_dir``."""

    @abstractmethod
    def local_path(self, job_id: str, rel_path: str) -> Path:
        """Return a real filesystem path for ``rel_path``.

        Required because the Docker validator must bind-mount the migrated
        tree. A remote backend must materialise a temporary copy here.
        """

    # -- text convenience wrappers -------------------------------------------------

    def write_text(self, job_id: str, rel_path: str, text: str) -> None:
        """Write ``text`` as UTF-8 at ``rel_path``."""
        self.write_bytes(job_id, rel_path, text.encode("utf-8"))

    def read_text(self, job_id: str, rel_path: str) -> str:
        """Read ``rel_path`` as UTF-8, replacing undecodable bytes."""
        return self.read_bytes(job_id, rel_path).decode("utf-8", errors="replace")


class LocalArtifactStore(ArtifactStore):
    """Filesystem-backed store rooted at ``<data_dir>/jobs/<job_id>/``."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._root = self._settings.jobs_dir
        self._root.mkdir(parents=True, exist_ok=True)

    def workspace(self, job_id: str) -> Path:
        """Return the absolute directory holding ``job_id``'s artifacts."""
        if not job_id or "/" in job_id or "\\" in job_id or ".." in job_id:
            raise UnsafePathError(f"invalid job id: {job_id!r}")
        return self._root / job_id

    def _resolve(self, job_id: str, rel_path: str) -> Path:
        relative = safe_relpath(rel_path)
        workspace = self.workspace(job_id)
        target = (workspace / Path(*relative.parts)).resolve()
        # Belt-and-braces: re-check after resolution so a symlink planted in a
        # previous run cannot redirect a write outside the workspace.
        if not target.is_relative_to(workspace.resolve()):
            raise UnsafePathError(f"path escapes workspace: {rel_path!r}")
        return target

    def create_workspace(self, job_id: str) -> None:
        workspace = self.workspace(job_id)
        if workspace.exists():
            shutil.rmtree(workspace)
        workspace.mkdir(parents=True)

    def delete_workspace(self, job_id: str) -> None:
        workspace = self.workspace(job_id)
        if workspace.exists():
            shutil.rmtree(workspace)

    def write_bytes(self, job_id: str, rel_path: str, payload: bytes) -> None:
        target = self._resolve(job_id, rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)

    def read_bytes(self, job_id: str, rel_path: str) -> bytes:
        return self._resolve(job_id, rel_path).read_bytes()

    def exists(self, job_id: str, rel_path: str) -> bool:
        try:
            return self._resolve(job_id, rel_path).exists()
        except UnsafePathError:
            return False

    def list_files(self, job_id: str, rel_dir: str) -> list[str]:
        try:
            base = self._resolve(job_id, rel_dir)
        except UnsafePathError:
            return []
        if not base.is_dir():
            return []
        workspace = self.workspace(job_id)
        found = [
            path.relative_to(workspace).as_posix()
            for path in base.rglob("*")
            if path.is_file()
        ]
        return sorted(found)

    def local_path(self, job_id: str, rel_path: str) -> Path:
        return self._resolve(job_id, rel_path)


class JobRepository(ABC):
    """Persistence for job state and its audit records."""

    @abstractmethod
    def create_job(
        self,
        *,
        source_version: str,
        target_version: str,
        module_name: str,
        original_filename: str | None,
        user_id: str | None = None,
        hop_plan: str | None = None,
        job_id: str | None = None,
    ) -> str:
        """Insert a QUEUED job owned by ``user_id`` and return its id."""

    @abstractmethod
    def get_job(self, job_id: str, *, owner_id: OwnerFilter) -> Job | None:
        """Return a job with its audit rows loaded, or ``None``.

        ``owner_id`` is mandatory: pass the requesting user's id to scope the
        read, or :data:`ANY_OWNER` for pipeline-internal access. A job owned by
        someone else is reported as missing rather than forbidden, so the API
        does not leak which job ids exist.
        """

    @abstractmethod
    def list_jobs(self, *, owner_id: OwnerFilter, limit: int = 50) -> list[Job]:
        """Return the requesting user's most recent jobs, newest first."""

    @abstractmethod
    def set_status(
        self, job_id: str, status: JobStatus, *, error: str | None = None
    ) -> None:
        """Move a job to ``status``, stamping ``finished_at`` when terminal."""

    @abstractmethod
    def update_job(self, job_id: str, **fields: object) -> None:
        """Assign arbitrary scalar columns on a job."""

    @abstractmethod
    def add_findings(self, job_id: str, findings: Iterable[Finding]) -> list[str]:
        """Persist analyzer findings and return their ids."""

    @abstractmethod
    def add_change(self, job_id: str, change: Change) -> str:
        """Persist one audited edit and return its id."""

    @abstractmethod
    def add_attempt(self, job_id: str, attempt: Attempt) -> str:
        """Persist one validate / self-correct round and return its id."""

    @abstractmethod
    def set_finding_status(
        self, finding_id: str, status: str, *, review_reason: str | None = None
    ) -> None:
        """Update the disposition of a single finding."""


class SqlJobRepository(JobRepository):
    """SQLAlchemy implementation of :class:`JobRepository`."""

    def __init__(self, session_factory) -> None:  # type: ignore[no-untyped-def]
        self._session_factory = session_factory

    def _session(self) -> Session:
        return self._session_factory()

    def create_job(
        self,
        *,
        source_version: str,
        target_version: str,
        module_name: str,
        original_filename: str | None,
        user_id: str | None = None,
        hop_plan: str | None = None,
        job_id: str | None = None,
    ) -> str:
        with self._session() as session:
            job = Job(
                user_id=user_id,
                source_version=source_version,
                target_version=target_version,
                hop_plan=hop_plan,
                module_name=module_name,
                original_filename=original_filename,
                status=JobStatus.QUEUED,
            )
            if job_id:
                job.id = job_id
            session.add(job)
            session.commit()
            return job.id

    def get_job(self, job_id: str, *, owner_id: OwnerFilter) -> Job | None:
        with self._session() as session:
            job = session.get(Job, job_id)
            if job is None:
                return None
            if not isinstance(owner_id, _AnyOwner) and job.user_id != owner_id:
                return None
            # Force-load collections before the session closes.
            _ = (job.findings, job.changes, job.attempts)
            return job

    def list_jobs(self, *, owner_id: OwnerFilter, limit: int = 50) -> list[Job]:
        with self._session() as session:
            stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
            if not isinstance(owner_id, _AnyOwner):
                stmt = stmt.where(Job.user_id == owner_id)
            jobs = list(session.scalars(stmt))
            for job in jobs:
                _ = (job.findings, job.changes, job.attempts)
            return jobs

    def set_status(
        self, job_id: str, status: JobStatus, *, error: str | None = None
    ) -> None:
        with self._session() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise KeyError(job_id)
            job.status = status
            if error is not None:
                job.error = error
            if status in (JobStatus.DONE, JobStatus.FAILED):
                job.finished_at = utcnow()
            session.commit()

    def update_job(self, job_id: str, **fields: object) -> None:
        with self._session() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise KeyError(job_id)
            for key, value in fields.items():
                if not hasattr(job, key):
                    raise AttributeError(f"Job has no column {key!r}")
                setattr(job, key, value)
            session.commit()

    def add_findings(self, job_id: str, findings: Iterable[Finding]) -> list[str]:
        rows = list(findings)
        if not rows:
            return []
        with self._session() as session:
            for row in rows:
                row.job_id = job_id
                session.add(row)
            session.commit()
            return [row.id for row in rows]

    def add_change(self, job_id: str, change: Change) -> str:
        with self._session() as session:
            change.job_id = job_id
            session.add(change)
            session.commit()
            return change.id

    def add_attempt(self, job_id: str, attempt: Attempt) -> str:
        with self._session() as session:
            attempt.job_id = job_id
            session.add(attempt)
            session.commit()
            return attempt.id

    def set_finding_status(
        self, finding_id: str, status: str, *, review_reason: str | None = None
    ) -> None:
        with self._session() as session:
            finding = session.get(Finding, finding_id)
            if finding is None:
                raise KeyError(finding_id)
            finding.status = status  # type: ignore[assignment]
            if review_reason is not None:
                finding.review_reason = review_reason
            session.commit()


class DuplicateEmailError(ValueError):
    """Raised when a signup targets an address that already has an account."""


class UserRepository(ABC):
    """Persistence for accounts."""

    @abstractmethod
    def create_user(
        self, *, email: str, display_name: str, password_hash: str
    ) -> User:
        """Insert a user, or raise :class:`DuplicateEmailError`."""

    @abstractmethod
    def get_by_email(self, email: str) -> User | None:
        """Look a user up by (already normalised) email address."""

    @abstractmethod
    def get_by_id(self, user_id: str) -> User | None:
        """Look a user up by id."""

    @abstractmethod
    def record_login(self, user_id: str) -> None:
        """Stamp ``last_login_at``."""

    @abstractmethod
    def set_password_hash(self, user_id: str, password_hash: str) -> None:
        """Replace a stored password hash (used for transparent rehashing)."""


class SqlUserRepository(UserRepository):
    """SQLAlchemy implementation of :class:`UserRepository`."""

    def __init__(self, session_factory) -> None:  # type: ignore[no-untyped-def]
        self._session_factory = session_factory

    def _session(self) -> Session:
        return self._session_factory()

    def create_user(
        self, *, email: str, display_name: str, password_hash: str
    ) -> User:
        with self._session() as session:
            existing = session.scalar(select(User).where(User.email == email))
            if existing is not None:
                raise DuplicateEmailError(email)
            user = User(
                email=email,
                display_name=display_name,
                password_hash=password_hash,
            )
            session.add(user)
            try:
                session.commit()
            except IntegrityError as exc:  # lost the race on the unique index
                session.rollback()
                raise DuplicateEmailError(email) from exc
            return user

    def get_by_email(self, email: str) -> User | None:
        with self._session() as session:
            return session.scalar(select(User).where(User.email == email))

    def get_by_id(self, user_id: str) -> User | None:
        with self._session() as session:
            return session.get(User, user_id)

    def record_login(self, user_id: str) -> None:
        with self._session() as session:
            user = session.get(User, user_id)
            if user is None:
                raise KeyError(user_id)
            user.last_login_at = utcnow()
            session.commit()

    def set_password_hash(self, user_id: str, password_hash: str) -> None:
        with self._session() as session:
            user = session.get(User, user_id)
            if user is None:
                raise KeyError(user_id)
            user.password_hash = password_hash
            session.commit()


__all__ = [
    "ANY_OWNER",
    "ArtifactStore",
    "DuplicateEmailError",
    "JobRepository",
    "OwnerFilter",
    "SqlUserRepository",
    "UserRepository",
    "LocalArtifactStore",
    "MIGRATED_DIR",
    "MIGRATED_ZIP_FILENAME",
    "ORIGINAL_DIR",
    "REPORT_FILENAME",
    "SqlJobRepository",
    "UPLOAD_FILENAME",
    "UnsafePathError",
    "safe_relpath",
]
