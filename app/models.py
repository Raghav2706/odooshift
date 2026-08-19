"""SQLAlchemy models for job state.

Four tables carry the full audit trail the pipeline is required to produce:

``Job``      one migration run and its terminal outcome
``Finding``  one thing the analyzer noticed, with its provenance
``Change``   one edit made to user code (old/new hash, rationale, rule vs ai)
``Attempt``  one self-correction round, including the install log that drove it

Every column that a report or the API surfaces is stored -- nothing about a
change is reconstructed after the fact.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Timezone-aware UTC now, used for every timestamp column."""
    return datetime.now(timezone.utc)


def new_id() -> str:
    """Return a short, URL-safe unique identifier."""
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    """Declarative base for all OdooShift tables."""


class JobStatus(str, enum.Enum):
    """States of the pipeline state machine.

    ``QUEUED -> ANALYZING -> TRANSFORMING -> VALIDATING -> REPORTING -> DONE``
    with ``SELF_CORRECTING`` looping back to ``TRANSFORMING`` and
    ``NEEDS_REVIEW`` / ``FAILED`` as the off-ramps.
    """

    QUEUED = "QUEUED"
    ANALYZING = "ANALYZING"
    TRANSFORMING = "TRANSFORMING"
    VALIDATING = "VALIDATING"
    SELF_CORRECTING = "SELF_CORRECTING"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    REPORTING = "REPORTING"
    DONE = "DONE"
    FAILED = "FAILED"


#: Statuses from which no further transition happens.
TERMINAL_STATUSES: frozenset[JobStatus] = frozenset(
    {JobStatus.DONE, JobStatus.FAILED}
)


class ValidationStatus(str, enum.Enum):
    """Outcome of the Docker sandbox install.

    ``SKIPPED`` is reachable only when no Docker daemon is available; a job
    may never reach a non-partial ``DONE`` unless this is ``PASSED``.
    """

    PENDING = "PENDING"
    PASSED = "PASSED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class FindingStatus(str, enum.Enum):
    """Disposition of a single analyzer finding."""

    PENDING = "PENDING"
    AUTO_FIXED = "AUTO_FIXED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    #: Detected and reported, but intentionally not transformed (flag-only rules).
    FLAGGED = "FLAGGED"


class Confidence(str, enum.Enum):
    """How sure the knowledge base is about a finding.

    ``HIGH`` findings with a mechanical fix are transformed without any AI
    call. ``REVIEW`` findings are always also marked ``NEEDS_REVIEW`` because
    the install sandbox cannot prove them correct.
    """

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    REVIEW = "review"


class Detector(str, enum.Enum):
    """Which static-analysis walker produced a finding."""

    AST = "ast"
    XML = "xml"
    MANIFEST = "manifest"
    CSV = "csv"
    JS = "js"


class ChangeSource(str, enum.Enum):
    """Whether an edit came from deterministic rule code or from the AI."""

    RULE = "rule"
    AI = "ai"


class AttemptStage(str, enum.Enum):
    """Which pipeline stage an attempt record belongs to."""

    VALIDATE = "validate"
    SELF_CORRECT = "self_correct"


class User(Base):
    """An account. Jobs are owned by exactly one user and never shared.

    Only an argon2id hash of the password is stored; the plaintext never touches
    the database, the logs, or any API response.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    #: Stored lower-cased so lookups are case-insensitive.
    email: Mapped[str] = mapped_column(
        String(320), nullable=False, unique=True, index=True
    )
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    jobs: Mapped[list["Job"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class Job(Base):
    """One migration run over one uploaded module."""

    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    #: Owner. Nullable so pre-auth rows survive, but every new job sets it and
    #: every read path filters on it.
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, native_enum=False, length=32),
        default=JobStatus.QUEUED,
        nullable=False,
        index=True,
    )
    source_version: Mapped[str] = mapped_column(String(16), nullable=False)
    target_version: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Comma-separated adjacent hops actually planned, e.g. "14.0>15.0,15.0>16.0".
    #: Stored so a report can show the route taken, not just the endpoints.
    hop_plan: Mapped[str | None] = mapped_column(String(255))

    module_name: Mapped[str] = mapped_column(String(255), nullable=False)
    original_filename: Mapped[str | None] = mapped_column(String(512))

    validation_status: Mapped[ValidationStatus] = mapped_column(
        Enum(ValidationStatus, native_enum=False, length=16),
        default=ValidationStatus.PENDING,
        nullable=False,
    )
    #: Combined stdout/stderr of the final install attempt.
    validation_log: Mapped[str | None] = mapped_column(Text)
    validation_exit_code: Mapped[int | None] = mapped_column(Integer)

    #: Number of self-correction rounds consumed (bounded by settings).
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: True when the job finished but at least one file is needs_review.
    partial: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    #: Populated only on FAILED.
    error: Mapped[str | None] = mapped_column(Text)

    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_cache_hits: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: Which model actually edited the code, recorded because "an AI changed
    #: this" is far weaker provenance than naming the model that did. Null when
    #: the run was rules-only.
    ai_provider: Mapped[str | None] = mapped_column(String(32))
    ai_model: Mapped[str | None] = mapped_column(String(128))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["User | None"] = relationship(back_populates="jobs")
    findings: Mapped[list["Finding"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="Finding.file_path"
    )
    changes: Mapped[list["Change"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="Change.created_at"
    )
    attempts: Mapped[list["Attempt"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="Attempt.attempt_no",
    )

    @property
    def is_terminal(self) -> bool:
        """True when no further state transition will happen."""
        return self.status in TERMINAL_STATUSES


class Finding(Base):
    """One issue the analyzer found in the uploaded module."""

    __tablename__ = "findings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )

    #: Module-relative POSIX path, e.g. ``views/sale_order_views.xml``.
    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    line_start: Mapped[int | None] = mapped_column(Integer)
    line_end: Mapped[int | None] = mapped_column(Integer)

    category: Mapped[str] = mapped_column(String(128), nullable=False)
    detector: Mapped[Detector] = mapped_column(
        Enum(Detector, native_enum=False, length=16), nullable=False
    )
    confidence: Mapped[Confidence] = mapped_column(
        Enum(Confidence, native_enum=False, length=16), nullable=False
    )
    #: Rule that fired, or ``None`` for structural findings with no KB entry.
    kb_rule_id: Mapped[str | None] = mapped_column(String(128), index=True)

    message: Mapped[str] = mapped_column(Text, nullable=False)
    #: The offending source span, kept verbatim for the report and AI prompt.
    snippet: Mapped[str | None] = mapped_column(Text)

    status: Mapped[FindingStatus] = mapped_column(
        Enum(FindingStatus, native_enum=False, length=16),
        default=FindingStatus.PENDING,
        nullable=False,
    )
    #: Set when a fix was attempted and could not be applied.
    review_reason: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    job: Mapped[Job] = relationship(back_populates="findings")


class Change(Base):
    """One edit applied to user code, with full provenance.

    Every mutation of uploaded code produces exactly one row. ``old_hash`` and
    ``new_hash`` are sha256 of the whole file before and after the edit, so a
    reviewer can verify the report against the shipped zip.
    """

    __tablename__ = "changes"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    finding_id: Mapped[str | None] = mapped_column(
        ForeignKey("findings.id", ondelete="SET NULL"), index=True
    )

    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    old_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    new_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    source: Mapped[ChangeSource] = mapped_column(
        Enum(ChangeSource, native_enum=False, length=8), nullable=False
    )
    #: Rule id for rule changes; prompt/rule context id for AI changes.
    kb_rule_id: Mapped[str | None] = mapped_column(String(128))
    #: One line explaining why the edit was made.
    rationale: Mapped[str] = mapped_column(Text, nullable=False)

    #: Which self-correction round produced this edit (0 = first pass).
    attempt_no: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    job: Mapped[Job] = relationship(back_populates="changes")


class Attempt(Base):
    """One validate / self-correct round, with the log that justified it."""

    __tablename__ = "attempts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )

    #: 0 for the first validation, incrementing per self-correction round.
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    stage: Mapped[AttemptStage] = mapped_column(
        Enum(AttemptStage, native_enum=False, length=16), nullable=False
    )
    status: Mapped[ValidationStatus] = mapped_column(
        Enum(ValidationStatus, native_enum=False, length=16),
        default=ValidationStatus.PENDING,
        nullable=False,
    )

    exit_code: Mapped[int | None] = mapped_column(Integer)
    log: Mapped[str | None] = mapped_column(Text)
    #: Parsed Python traceback, when the install failed with one.
    traceback: Mapped[str | None] = mapped_column(Text)
    #: File the corrector decided to re-transform, if any.
    target_file: Mapped[str | None] = mapped_column(String(1024))
    notes: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    job: Mapped[Job] = relationship(back_populates="attempts")
