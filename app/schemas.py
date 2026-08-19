"""Pydantic response schemas for the HTTP API.

Kept separate from the SQLAlchemy models so the wire format is frontend-facing
and stable: a Base44 client can be written against these shapes without
knowing anything about the storage layer.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from app import models


class VersionOut(BaseModel):
    """One Odoo major version the tool knows about."""

    version: str = Field(examples=["19.0"])
    #: False when no Docker image exists, so a migration to it cannot be
    #: verified by installing it (currently true only of Odoo 20).
    validatable: bool


class HopOut(BaseModel):
    """One adjacent-version hop in the knowledge base."""

    source_version: str = Field(examples=["18.0"])
    target_version: str = Field(examples=["19.0"])
    #: False while the hop's rule module is still empty.
    implemented: bool


class VersionsOut(BaseModel):
    """Response for ``GET /api/versions``.

    Migrations are planned as a chain of adjacent hops, so the client shows a
    source and target picker and this payload tells it which hops in between
    actually have rules, and whether the target can be verified at all.
    """

    versions: list[VersionOut]
    hops: list[HopOut]


class PlanOut(BaseModel):
    """The route a given source→target request would take."""

    source_version: str
    target_version: str
    hops: list[HopOut]
    #: Hops with no rules yet; a migration over these is best-effort.
    unimplemented: list[HopOut]
    validatable: bool


class SignupIn(BaseModel):
    """Registration payload."""

    email: str
    password: str
    display_name: str = ""


class LoginIn(BaseModel):
    """Credential payload."""

    email: str
    password: str


class UserOut(BaseModel):
    """The authenticated account, as exposed to the client.

    Deliberately excludes the password hash and every other credential field.
    """

    id: str
    email: str
    display_name: str
    created_at: datetime
    job_count: int = 0


class CreateJobOut(BaseModel):
    """Response for ``POST /api/jobs``."""

    job_id: str
    module_name: str
    source_version: str
    target_version: str
    status: models.JobStatus
    file_count: int
    plan: PlanOut
    #: Caveats the client should surface up front rather than at the end:
    #: unimplemented hops, or a target that cannot be sandbox-verified.
    warnings: list[str] = []


class FindingOut(BaseModel):
    """One analyzer finding as exposed to clients."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    file_path: str
    line_start: int | None
    line_end: int | None
    category: str
    detector: models.Detector
    confidence: models.Confidence
    kb_rule_id: str | None
    message: str
    snippet: str | None
    status: models.FindingStatus
    review_reason: str | None


class ChangeOut(BaseModel):
    """One audited edit to user code."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    finding_id: str | None
    file_path: str
    old_hash: str
    new_hash: str
    source: models.ChangeSource
    kb_rule_id: str | None
    rationale: str
    attempt_no: int
    created_at: datetime


class AttemptOut(BaseModel):
    """One validate / self-correct round."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    attempt_no: int
    stage: models.AttemptStage
    status: models.ValidationStatus
    exit_code: int | None
    log: str | None
    traceback: str | None
    target_file: str | None
    notes: str | None
    created_at: datetime


class TokenUsageOut(BaseModel):
    """Per-job AI accounting."""

    input_tokens: int
    output_tokens: int
    ai_calls: int
    cache_hits: int


class ArtifactsOut(BaseModel):
    """Which downloadable artifacts exist for a job.

    Reported by the server rather than probed by the client: FastAPI does not
    auto-register HEAD for GET routes, so a client-side HEAD probe would 405.
    """

    report: bool = False
    zip: bool = False


class JobSummaryOut(BaseModel):
    """Compact job record for list views."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    status: models.JobStatus
    module_name: str
    source_version: str
    target_version: str
    hop_plan: str | None = None
    validation_status: models.ValidationStatus
    partial: bool
    retry_count: int
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class JobDetailOut(JobSummaryOut):
    """Full job state, including every finding, change and attempt."""

    original_filename: str | None
    validation_exit_code: int | None
    validation_log: str | None
    error: str | None
    token_usage: TokenUsageOut
    artifacts: ArtifactsOut
    findings: list[FindingOut]
    changes: list[ChangeOut]
    attempts: list[AttemptOut]

    @classmethod
    def from_job(
        cls, job: models.Job, artifacts: ArtifactsOut | None = None
    ) -> "JobDetailOut":
        """Build the detail payload from a loaded :class:`~app.models.Job`."""
        return cls(
            artifacts=artifacts or ArtifactsOut(),
            id=job.id,
            status=job.status,
            module_name=job.module_name,
            source_version=job.source_version,
            target_version=job.target_version,
            hop_plan=job.hop_plan,
            validation_status=job.validation_status,
            partial=job.partial,
            retry_count=job.retry_count,
            created_at=job.created_at,
            updated_at=job.updated_at,
            finished_at=job.finished_at,
            original_filename=job.original_filename,
            validation_exit_code=job.validation_exit_code,
            validation_log=job.validation_log,
            error=job.error,
            token_usage=TokenUsageOut(
                input_tokens=job.input_tokens,
                output_tokens=job.output_tokens,
                ai_calls=job.ai_calls,
                cache_hits=job.ai_cache_hits,
            ),
            findings=[FindingOut.model_validate(f) for f in job.findings],
            changes=[ChangeOut.model_validate(c) for c in job.changes],
            attempts=[AttemptOut.model_validate(a) for a in job.attempts],
        )


class FileDisposition(str, Enum):
    """What the pipeline did with a single file."""

    AUTO_FIXED = "auto_fixed"
    NEEDS_REVIEW = "needs_review"
    UNCHANGED = "unchanged"


class FileEntryOut(BaseModel):
    """One file in the module, with its migration outcome."""

    file_path: str
    disposition: FileDisposition
    finding_count: int
    change_count: int
    #: False when the pipeline created the file (e.g. a new manifest key file).
    in_original: bool
    #: False when the file was deleted during migration.
    in_migrated: bool


class DiffOut(BaseModel):
    """Old and new content of one file, plus the audit rows that explain it.

    The diff itself is computed client-side so the payload stays cacheable and
    the server never has to agree with the frontend about rendering.
    """

    file_path: str
    old_content: str | None
    new_content: str | None
    changed: bool
    changes: list[ChangeOut]
    findings: list[FindingOut]


class ErrorOut(BaseModel):
    """Uniform error envelope."""

    detail: str
