"""FastAPI application: routes, dependency wiring and app lifecycle.

Every job route is scoped to the authenticated account. Ownership is enforced in
the repository (``owner_id`` is a required keyword), so a route cannot forget it
-- and a job belonging to someone else is reported as 404 rather than 403, so
the API does not confirm which job ids exist.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import (
    FileResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from app import auth, schemas
from app.ai.provider import resolve_provider_name
from app.config import (
    implemented_hops,
    KNOWN_VERSIONS,
    VALIDATABLE_VERSIONS,
    VERSION_HOPS,
    Settings,
    get_settings,
    normalize_version,
    plan_hops,
    unimplemented_hops,
)
from app.db import get_session_factory, init_db, session_scope
from app.models import FindingStatus, Job, JobStatus
from app.packaging import ZipValidationError, extract_module, inspect_zip
from app.pipeline.events import bus
from app.upgrade import web as upgrade_web
from app.pipeline.validator import SandboxValidator
from app.storage import (
    MIGRATED_DIR,
    MIGRATED_ZIP_FILENAME,
    ORIGINAL_DIR,
    REPORT_FILENAME,
    UPLOAD_FILENAME,
    ArtifactStore,
    DuplicateEmailError,
    JobRepository,
    LocalArtifactStore,
    SqlJobRepository,
    SqlUserRepository,
    UnsafePathError,
    UserRepository,
    safe_relpath,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

API_TITLE = "OdooShift"
API_DESCRIPTION = (
    "AI-assisted migration of Odoo custom modules between major versions, "
    "verified by a real install in a disposable Docker sandbox."
)
API_VERSION = "0.2.0"

#: Login throttle: at most this many failures per key within the window.
LOGIN_MAX_FAILURES = 8
LOGIN_WINDOW_SECONDS = 300
_login_failures: dict[str, deque[float]] = defaultdict(deque)

#: Strong references to in-flight pipeline tasks. Without this the event loop is
#: free to garbage-collect a running task mid-migration.
_running_jobs: set[asyncio.Task] = set()

#: Statuses meaning "the pipeline is touching this job's files right now".
ACTIVE_STATUSES = frozenset(
    {
        JobStatus.ANALYZING,
        JobStatus.TRANSFORMING,
        JobStatus.VALIDATING,
        JobStatus.SELF_CORRECTING,
        JobStatus.REPORTING,
    }
)


async def _run_pipeline(job_id: str) -> None:
    """Drive one job in a worker thread.

    The pipeline is synchronous and blocks on Docker, so it runs off the event
    loop; the event bus is thread-safe, so SSE clients still see the install log
    stream in real time.
    """
    from app.pipeline.orchestrator import run_job

    def work() -> None:
        run_job(
            job_id,
            repo=SqlJobRepository(get_session_factory()),
            store=LocalArtifactStore(get_settings()),
        )

    try:
        await asyncio.to_thread(work)
    except Exception as exc:  # pragma: no cover - orchestrator handles its own
        bus.publish(
            job_id, "error", f"pipeline crashed: {type(exc).__name__}: {exc}",
            level="error",
        )


def schedule_pipeline(job_id: str) -> None:
    """Queue a job's pipeline run and keep a reference to the task."""
    task = asyncio.create_task(_run_pipeline(job_id))
    _running_jobs.add(task)
    task.add_done_callback(_running_jobs.discard)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Create the data directory and database schema on startup."""
    get_settings()
    init_db()
    yield


app = FastAPI(
    title=API_TITLE,
    description=API_DESCRIPTION,
    version=API_VERSION,
    lifespan=lifespan,
)


# --- dependencies ---------------------------------------------------------------


def get_artifact_store() -> ArtifactStore:
    """Return the configured artifact store (local filesystem in v1)."""
    return LocalArtifactStore(get_settings())


def get_job_repository() -> JobRepository:
    """Return the configured job repository (SQLite/SQLAlchemy in v1)."""
    return SqlJobRepository(get_session_factory())


def get_user_repository() -> UserRepository:
    """Return the configured account repository."""
    return SqlUserRepository(get_session_factory())


SettingsDep = Annotated[Settings, Depends(get_settings)]
StoreDep = Annotated[ArtifactStore, Depends(get_artifact_store)]
RepoDep = Annotated[JobRepository, Depends(get_job_repository)]
UsersDep = Annotated[UserRepository, Depends(get_user_repository)]


def optional_user(
    request: Request, users: UsersDep, settings: SettingsDep
) -> auth.SessionUser | None:
    """Resolve the session cookie to a user, or ``None`` when anonymous."""
    user_id = auth.read_session(
        request.cookies.get(auth.SESSION_COOKIE), settings
    )
    if user_id is None:
        return None
    user = users.get_by_id(user_id)
    if user is None or not user.is_active:
        return None
    return auth.SessionUser(
        id=user.id, email=user.email, display_name=user.display_name
    )


def current_user(
    user: Annotated[auth.SessionUser | None, Depends(optional_user)],
) -> auth.SessionUser:
    """Require an authenticated account."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in to continue.",
        )
    return user


UserDep = Annotated[auth.SessionUser, Depends(current_user)]
MaybeUserDep = Annotated[auth.SessionUser | None, Depends(optional_user)]


def _load_job(repo: JobRepository, job_id: str, user: auth.SessionUser) -> Job:
    job = repo.get_job(job_id, owner_id=user.id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown job {job_id!r}"
        )
    return job


# --- version planning -----------------------------------------------------------


def _hop_out(hop: tuple[str, str]) -> schemas.HopOut:
    return schemas.HopOut(
        source_version=hop[0],
        target_version=hop[1],
        implemented=hop in implemented_hops(),
    )


def _build_plan(source_raw: str, target_raw: str) -> schemas.PlanOut:
    """Normalise a requested migration and plan it as adjacent hops."""
    try:
        source = normalize_version(source_raw)
        target = normalize_version(target_raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    try:
        hops = plan_hops(source, target)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    return schemas.PlanOut(
        source_version=source,
        target_version=target,
        hops=[_hop_out(h) for h in hops],
        unimplemented=[_hop_out(h) for h in unimplemented_hops(source, target)],
        validatable=target in VALIDATABLE_VERSIONS,
    )


def _plan_warnings(plan: schemas.PlanOut) -> list[str]:
    """Caveats worth telling the user before they wait for a result."""
    warnings: list[str] = []
    if plan.unimplemented:
        missing = ", ".join(
            f"{h.source_version} -> {h.target_version}" for h in plan.unimplemented
        )
        warnings.append(
            f"No migration rules exist yet for {missing}. Those hops will be "
            "analysed but largely left for review, so this migration is "
            "incomplete rather than wrong."
        )
    if not plan.validatable:
        warnings.append(
            f"Odoo {plan.target_version} has no published Docker image, so the "
            "migrated module cannot be installed and verified. The result will "
            "be reported as unverified."
        )
    return warnings


# --- auth routes ----------------------------------------------------------------


def _throttle_key(request: Request, email: str) -> str:
    client = request.client.host if request.client else "unknown"
    return f"{client}|{email}"


def _check_login_throttle(key: str) -> None:
    now = time.monotonic()
    attempts = _login_failures[key]
    while attempts and now - attempts[0] > LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    if len(attempts) >= LOGIN_MAX_FAILURES:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed sign-in attempts. Try again in a few minutes.",
        )


def _record_login_failure(key: str) -> None:
    _login_failures[key].append(time.monotonic())


def _issue_session_cookie(
    response: Response, user_id: str, settings: Settings
) -> None:
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.issue_session(user_id, settings),
        max_age=settings.session_max_age_seconds,
        **auth.cookie_kwargs(settings),  # type: ignore[arg-type]
    )


def _user_out(users: UserRepository, repo: JobRepository, user_id: str) -> schemas.UserOut:
    record = users.get_by_id(user_id)
    if record is None:  # pragma: no cover - session validated upstream
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in.")
    return schemas.UserOut(
        id=record.id,
        email=record.email,
        display_name=record.display_name,
        created_at=record.created_at,
        job_count=len(repo.list_jobs(owner_id=record.id, limit=200)),
    )


@app.post(
    "/api/auth/signup",
    response_model=schemas.UserOut,
    status_code=status.HTTP_201_CREATED,
    tags=["auth"],
)
def signup(
    payload: schemas.SignupIn,
    response: Response,
    users: UsersDep,
    repo: RepoDep,
    settings: SettingsDep,
) -> schemas.UserOut:
    """Create an account and start a session."""
    try:
        email = auth.normalize_email(payload.email)
        display_name = auth.normalize_display_name(payload.display_name, email=email)
        password_hash = auth.hash_password(payload.password)
    except auth.AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    try:
        user = users.create_user(
            email=email, display_name=display_name, password_hash=password_hash
        )
    except DuplicateEmailError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account already exists for that email address.",
        ) from exc

    users.record_login(user.id)
    _issue_session_cookie(response, user.id, settings)
    return _user_out(users, repo, user.id)


@app.post("/api/auth/login", response_model=schemas.UserOut, tags=["auth"])
def login(
    payload: schemas.LoginIn,
    request: Request,
    response: Response,
    users: UsersDep,
    repo: RepoDep,
    settings: SettingsDep,
) -> schemas.UserOut:
    """Verify credentials and start a session."""
    try:
        email = auth.normalize_email(payload.email)
    except auth.AuthError:
        # Don't leak whether the address was even well-formed vs unknown.
        email = (payload.email or "").strip().lower()

    key = _throttle_key(request, email)
    _check_login_throttle(key)

    record = users.get_by_email(email)
    stored_hash = record.password_hash if record else None
    if not auth.verify_password(payload.password or "", stored_hash):
        _record_login_failure(key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password.",
        )
    assert record is not None  # verify_password returns False when absent
    if not record.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This account is disabled."
        )

    # Opportunistically upgrade the stored hash if argon2 parameters moved on.
    if auth.needs_rehash(record.password_hash):
        users.set_password_hash(record.id, auth.hash_password(payload.password))

    _login_failures.pop(key, None)
    users.record_login(record.id)
    _issue_session_cookie(response, record.id, settings)
    return _user_out(users, repo, record.id)


@app.post(
    "/api/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    tags=["auth"],
)
def logout(settings: SettingsDep) -> Response:
    """End the session by clearing the cookie."""
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(auth.SESSION_COOKIE, **auth.cookie_kwargs(settings))  # type: ignore[arg-type]
    return response


@app.get("/api/auth/me", response_model=schemas.UserOut, tags=["auth"])
def whoami(user: UserDep, users: UsersDep, repo: RepoDep) -> schemas.UserOut:
    """Return the signed-in account."""
    return _user_out(users, repo, user.id)


# --- meta routes ----------------------------------------------------------------


@app.get("/api/health", tags=["meta"])
def health() -> dict[str, object]:
    """Liveness probe, plus what this instance can actually do.

    Reports the two capabilities that change what a result means: whether a
    sandbox can verify an install, and whether a model is available for the
    findings no rule can fix. Both are absent by default and both degrade
    honestly, so the UI states them rather than letting a user assume them.
    """
    settings = get_settings()
    docker_ready, docker_reason = SandboxValidator(settings).available()
    return {
        "status": "ok",
        "version": API_VERSION,
        "sandbox": {
            "available": docker_ready,
            "reason": docker_reason,
            "detail": "without a sandbox, validation is reported as SKIPPED, "
            "never as a pass",
        },
        "ai": {
            "provider": resolve_provider_name(settings),
            "available": resolve_provider_name(settings) != "none",
            "detail": "without a provider, findings needing judgement are "
            "reported as needs_review",
        },
    }


@app.get("/api/versions", response_model=schemas.VersionsOut, tags=["meta"])
def list_versions() -> schemas.VersionsOut:
    """Return the Odoo versions and adjacent hops the tool knows about."""
    return schemas.VersionsOut(
        versions=[
            schemas.VersionOut(version=v, validatable=v in VALIDATABLE_VERSIONS)
            for v in KNOWN_VERSIONS
        ],
        hops=[_hop_out(h) for h in VERSION_HOPS],
    )


@app.get("/api/plan", response_model=schemas.PlanOut, tags=["meta"])
def preview_plan(source_version: str, target_version: str) -> schemas.PlanOut:
    """Show the hop chain a given migration would take, before uploading."""
    return _build_plan(source_version, target_version)


# --- job routes -----------------------------------------------------------------


@app.post(
    "/api/jobs",
    response_model=schemas.CreateJobOut,
    status_code=status.HTTP_201_CREATED,
    tags=["jobs"],
)
async def create_job(
    settings: SettingsDep,
    store: StoreDep,
    repo: RepoDep,
    user: UserDep,
    file: Annotated[UploadFile, File(description="Zipped Odoo module")],
    source_version: Annotated[str, Form()],
    target_version: Annotated[str, Form()],
) -> schemas.CreateJobOut:
    """Accept a zipped module and queue a migration job for this account.

    The archive is validated before anything is persisted: it must be a real
    zip within the size bound, must contain ``__manifest__.py`` at a single
    module root, and must not contain traversal paths or symlinks.
    """
    plan = _build_plan(source_version, target_version)

    # Refuse before reading the body: a queued-up account should not get to
    # upload 20 MB first. Each running job holds an Odoo container and a
    # Postgres, so this is the difference between a busy host and an exhausted
    # one once signup is public.
    limit = settings.max_active_jobs_per_user
    if limit > 0:
        active = sum(
            1
            for existing in repo.list_jobs(owner_id=user.id, limit=200)
            if existing.status in ACTIVE_STATUSES
        )
        if active >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"you already have {active} migration(s) running; wait for "
                    f"one to finish (limit {limit})"
                ),
            )

    payload = await file.read()
    if len(payload) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"upload is {len(payload)} bytes; limit is "
                f"{settings.max_upload_bytes}"
            ),
        )

    try:
        inspection = inspect_zip(
            payload, original_filename=file.filename, settings=settings
        )
    except ZipValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    hop_plan = ",".join(
        f"{h.source_version}>{h.target_version}" for h in plan.hops
    )
    job_id = repo.create_job(
        source_version=plan.source_version,
        target_version=plan.target_version,
        module_name=inspection.module_name,
        original_filename=file.filename,
        user_id=user.id,
        hop_plan=hop_plan,
    )

    # Persist the raw upload plus a pristine copy of the source tree. The
    # pipeline never mutates ``original/`` -- diffs are computed against it.
    store.create_workspace(job_id)
    store.write_bytes(job_id, UPLOAD_FILENAME, payload)
    try:
        extract_module(payload, inspection, store.local_path(job_id, ORIGINAL_DIR))
    except ZipValidationError as exc:
        store.delete_workspace(job_id)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    # The client opens the SSE stream after this returns, and the bus replays
    # retained events, so nothing emitted before it connects is lost.
    if settings.autorun_pipeline:
        schedule_pipeline(job_id)

    return schemas.CreateJobOut(
        job_id=job_id,
        module_name=inspection.module_name,
        source_version=plan.source_version,
        target_version=plan.target_version,
        status=JobStatus.QUEUED,
        file_count=len(inspection.files),
        plan=plan,
        warnings=_plan_warnings(plan),
    )


@app.get("/api/jobs", response_model=list[schemas.JobSummaryOut], tags=["jobs"])
def list_jobs(
    repo: RepoDep, user: UserDep, limit: int = 50
) -> list[schemas.JobSummaryOut]:
    """Return this account's recent jobs, newest first."""
    limit = max(1, min(limit, 200))
    return [
        schemas.JobSummaryOut.model_validate(j)
        for j in repo.list_jobs(owner_id=user.id, limit=limit)
    ]


@app.get("/api/jobs/{job_id}", response_model=schemas.JobDetailOut, tags=["jobs"])
def get_job(
    repo: RepoDep, store: StoreDep, user: UserDep, job_id: str
) -> schemas.JobDetailOut:
    """Return full job state including findings, changes and attempts."""
    job = _load_job(repo, job_id, user)
    artifacts = schemas.ArtifactsOut(
        report=store.exists(job_id, REPORT_FILENAME),
        zip=store.exists(job_id, MIGRATED_ZIP_FILENAME),
    )
    return schemas.JobDetailOut.from_job(job, artifacts)


@app.delete(
    "/api/jobs/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    tags=["jobs"],
)
def delete_job(
    repo: RepoDep, store: StoreDep, user: UserDep, job_id: str
) -> Response:
    """Delete a job and every artifact belonging to it.

    Refused while the pipeline is mid-run: removing the workspace underneath a
    running migration races its file writes, which on Windows fails outright and
    elsewhere leaves a half-deleted tree. ``QUEUED`` and terminal jobs delete
    freely.
    """
    job = _load_job(repo, job_id, user)
    if job.status in ACTIVE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"job is still running ({job.status.value}); wait for it to finish "
                "before deleting it"
            ),
        )
    store.delete_workspace(job_id)
    with session_scope() as session:
        job = session.get(Job, job_id)
        if job is not None:
            session.delete(job)
    bus.forget(job_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- artifacts: files, diffs, report, download -----------------------------------


def _module_relative_files(store: ArtifactStore, job: Job, tree: str) -> list[str]:
    """Return module-relative paths of every file in ``original`` or ``migrated``."""
    prefix = f"{tree}/{job.module_name}/"
    return [
        path[len(prefix) :]
        for path in store.list_files(job.id, tree)
        if path.startswith(prefix)
    ]


def _read_tree_file(
    store: ArtifactStore, job: Job, tree: str, rel_path: str
) -> str | None:
    """Read a module-relative file from ``original`` or ``migrated``, or None."""
    full = f"{tree}/{job.module_name}/{rel_path}"
    if not store.exists(job.id, full):
        return None
    return store.read_text(job.id, full)


@app.get(
    "/api/jobs/{job_id}/files",
    response_model=list[schemas.FileEntryOut],
    tags=["artifacts"],
)
def list_job_files(
    repo: RepoDep, store: StoreDep, user: UserDep, job_id: str
) -> list[schemas.FileEntryOut]:
    """Return every file in the module with its migration disposition."""
    job = _load_job(repo, job_id, user)

    original = set(_module_relative_files(store, job, ORIGINAL_DIR))
    migrated = set(_module_relative_files(store, job, MIGRATED_DIR))

    changed_paths = {c.file_path for c in job.changes}
    review_paths = {
        f.file_path for f in job.findings if f.status is FindingStatus.NEEDS_REVIEW
    }
    finding_counts: dict[str, int] = {}
    for finding in job.findings:
        finding_counts[finding.file_path] = finding_counts.get(finding.file_path, 0) + 1

    entries: list[schemas.FileEntryOut] = []
    for rel_path in sorted(original | migrated):
        if rel_path in review_paths:
            disposition = schemas.FileDisposition.NEEDS_REVIEW
        elif rel_path in changed_paths:
            disposition = schemas.FileDisposition.AUTO_FIXED
        else:
            disposition = schemas.FileDisposition.UNCHANGED
        entries.append(
            schemas.FileEntryOut(
                file_path=rel_path,
                disposition=disposition,
                finding_count=finding_counts.get(rel_path, 0),
                change_count=sum(1 for c in job.changes if c.file_path == rel_path),
                in_original=rel_path in original,
                in_migrated=rel_path in migrated,
            )
        )
    return entries


@app.get(
    "/api/jobs/{job_id}/diff/{file_path:path}",
    response_model=schemas.DiffOut,
    tags=["artifacts"],
)
def get_job_diff(
    repo: RepoDep, store: StoreDep, user: UserDep, job_id: str, file_path: str
) -> schemas.DiffOut:
    """Return the old and new content of one file for side-by-side rendering."""
    job = _load_job(repo, job_id, user)
    try:
        rel_path = safe_relpath(file_path).as_posix()
    except UnsafePathError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    old_content = _read_tree_file(store, job, ORIGINAL_DIR, rel_path)
    new_content = _read_tree_file(store, job, MIGRATED_DIR, rel_path)
    if old_content is None and new_content is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{rel_path!r} is not part of job {job_id}",
        )

    return schemas.DiffOut(
        file_path=rel_path,
        old_content=old_content,
        new_content=new_content,
        changed=old_content != new_content,
        changes=[
            schemas.ChangeOut.model_validate(c)
            for c in job.changes
            if c.file_path == rel_path
        ],
        findings=[
            schemas.FindingOut.model_validate(f)
            for f in job.findings
            if f.file_path == rel_path
        ],
    )


@app.get(
    "/api/jobs/{job_id}/report",
    response_class=PlainTextResponse,
    tags=["artifacts"],
)
def get_job_report(
    repo: RepoDep, store: StoreDep, user: UserDep, job_id: str
) -> PlainTextResponse:
    """Return the migration report as markdown."""
    _load_job(repo, job_id, user)
    if not store.exists(job_id, REPORT_FILENAME):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="report is not available yet; the job has not reached REPORTING",
        )
    return PlainTextResponse(
        store.read_text(job_id, REPORT_FILENAME),
        media_type="text/markdown; charset=utf-8",
    )


@app.get("/api/jobs/{job_id}/download", tags=["artifacts"])
def download_migrated_module(
    repo: RepoDep, store: StoreDep, user: UserDep, job_id: str
) -> FileResponse:
    """Download the migrated module as a zip."""
    job = _load_job(repo, job_id, user)
    if not store.exists(job_id, MIGRATED_ZIP_FILENAME):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="migrated zip is not available yet; the job has not been packaged",
        )
    return FileResponse(
        store.local_path(job_id, MIGRATED_ZIP_FILENAME),
        media_type="application/zip",
        filename=f"{job.module_name}-{job.target_version}.zip",
    )


# --- live event stream ----------------------------------------------------------


@app.get("/api/jobs/{job_id}/events", tags=["artifacts"])
async def stream_job_events(
    repo: RepoDep, user: UserDep, request: Request, job_id: str
) -> StreamingResponse:
    """Stream stage transitions and install log lines as Server-Sent Events.

    Retained events are replayed first, so a client that connects after the job
    started still sees the whole run. ``Last-Event-ID`` is honoured on reconnect.
    """
    _load_job(repo, job_id, user)

    try:
        after_seq = int(request.headers.get("last-event-id") or 0)
    except ValueError:
        after_seq = 0

    async def event_source():
        # Prime the connection so proxies flush headers immediately.
        yield ": connected\n\n"
        try:
            async for event in bus.subscribe(job_id, after_seq=after_seq):
                if await request.is_disconnected():
                    return
                yield event.to_sse()
        except asyncio.CancelledError:  # pragma: no cover - client hangup
            return

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- pages ----------------------------------------------------------------------


@app.get("/", include_in_schema=False, response_model=None)
def landing_page(user: MaybeUserDep) -> Response:
    """Marketing landing page; signed-in visitors go straight to the tool."""
    if user is not None:
        return RedirectResponse("/app", status_code=status.HTTP_303_SEE_OTHER)
    return FileResponse(STATIC_DIR / "landing.html")


@app.get("/app", include_in_schema=False, response_model=None)
def app_page(user: MaybeUserDep) -> Response:
    """The migration workspace. Anonymous visitors are sent to sign in."""
    if user is None:
        return RedirectResponse("/?auth=login", status_code=status.HTTP_303_SEE_OTHER)
    return FileResponse(STATIC_DIR / "app.html")


@app.get("/upgrade", include_in_schema=False, response_model=None)
def upgrade_page(user: MaybeUserDep) -> Response:
    """One-click whole-instance upgrade (Odoo.sh). Requires sign-in."""
    if user is None:
        return RedirectResponse("/?auth=login", status_code=status.HTTP_303_SEE_OTHER)
    return FileResponse(STATIC_DIR / "upgrade.html")


app.include_router(upgrade_web.build_router(current_user))


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

