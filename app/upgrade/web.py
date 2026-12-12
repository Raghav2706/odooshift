"""Web API for the one-click Odoo.sh upgrade.

Routes, all scoped to the signed-in account (someone else's run is a 404):

* ``POST /api/upgrade/runs`` -- start ``prepare`` (multipart form, optional
  repository zip)
* ``GET  /api/upgrade/runs`` / ``GET /api/upgrade/runs/{id}`` -- state
* ``GET  /api/upgrade/runs/{id}/events`` -- live progress (SSE)
* ``GET  /api/upgrade/runs/{id}/plan`` -- ``UPGRADE_PLAN.md``
* ``GET  /api/upgrade/runs/{id}/download`` -- zip of everything produced
* ``POST /api/upgrade/runs/{id}/verify`` -- compare staging with the baseline
* ``GET  /api/upgrade/runs/{id}/verification`` -- ``VERIFICATION.md``

**Credentials are never stored.** An API key arrives with the request, lives in
memory for the duration of that one background run, and is not written to the
run record, a log line or an event. Verifying later means entering the staging
key then.

Each run is a directory under ``<data_dir>/upgrades/<id>/`` holding ``run.json``
and ``out/``. An uploaded repository is extracted to ``repo/`` and deleted when
the run ends, since only the migrated copy in ``out/addons`` is needed.
"""


import asyncio
import json
import os
import secrets
import shutil
import stat
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, Response, PlainTextResponse, StreamingResponse

from app import auth
from app.config import KNOWN_VERSIONS, Settings, get_settings, version_index
from app.packaging import zip_directory
from app.pipeline.events import EventBus, bus as default_bus
from app.storage import UnsafePathError, safe_relpath
from app.upgrade.inventory import standard_modules
from app.upgrade.odoo_rpc import OdooConnection, OdooRpcError, XmlRpcOdooReader
from app.upgrade.profiles import PROFILES, get_profile
from app.upgrade.runner import (
    PLAN_FILENAME,
    PREPARE_STEPS,
    VERIFICATION_FILENAME,
    PrepareRequest,
    UpgradeError,
    load_baseline,
    run_prepare,
    run_verify,
)

RUN_FILE = "run.json"
OUT_DIR = "out"
REPO_DIR = "repo"

#: Repository archives are whole addons trees, so they get their own bounds.
MAX_REPO_BYTES = int(os.getenv("ODOOSHIFT_UPGRADE_MAX_REPO_BYTES", str(200 * 1024 * 1024)))
MAX_REPO_UNCOMPRESSED = int(
    os.getenv("ODOOSHIFT_UPGRADE_MAX_REPO_UNCOMPRESSED", str(1024 * 1024 * 1024))
)
MAX_REPO_ENTRIES = int(os.getenv("ODOOSHIFT_UPGRADE_MAX_REPO_ENTRIES", "60000"))
#: ``http://`` sends the API key in clear text; only allowed when switched on
#: (a local Odoo during development).
ALLOW_HTTP = os.getenv("ODOOSHIFT_UPGRADE_ALLOW_HTTP", "false").lower() in ("1", "true", "yes")

ACTIVE = frozenset({"queued", "running", "verifying"})


# --- run records -----------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RunStore:
    """One JSON record per run; writes are atomic and serialised."""

    def __init__(self, settings: Settings) -> None:
        self.root = settings.data_dir / "upgrades"
        self._lock = threading.Lock()

    def dir(self, run_id: str) -> Path:
        if not run_id.isalnum():
            raise KeyError(run_id)
        return self.root / run_id

    def create(self, record: dict[str, Any]) -> dict[str, Any]:
        run_id = secrets.token_hex(8)
        record = {**record, "id": run_id, "created_at": _now(), "updated_at": _now()}
        (self.dir(run_id) / OUT_DIR).mkdir(parents=True)
        self._write(run_id, record)
        return record

    def _write(self, run_id: str, record: dict[str, Any]) -> None:
        path = self.dir(run_id) / RUN_FILE
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, path)

    def get(self, run_id: str) -> dict[str, Any] | None:
        try:
            path = self.dir(run_id) / RUN_FILE
        except KeyError:
            return None
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def update(self, run_id: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            record = self.get(run_id) or {}
            record.update(fields, updated_at=_now())
            self._write(run_id, record)
            return record

    def list(self, owner_id: str, limit: int = 50) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        records = []
        for child in self.root.iterdir():
            record = self.get(child.name) if child.is_dir() else None
            if record and record.get("owner_id") == owner_id:
                records.append(record)
        records.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return records[:limit]

    def delete(self, run_id: str) -> None:
        shutil.rmtree(self.dir(run_id), ignore_errors=True)


#: Runs executing in this process. A record that says "running" but is not here
#: was interrupted by a restart.
_live: dict[str, str] = {}
_tasks: set[asyncio.Task] = set()


def _claim(run_id: str) -> str:
    token = secrets.token_hex(4)
    _live[run_id] = token
    return token


def _release(run_id: str, token: str) -> None:
    # Only the task that claimed the run may release it: a prepare thread
    # finishing late must not clear a verify that has already started.
    if _live.get(run_id) == token:
        del _live[run_id]


def _busy(record: dict[str, Any]) -> bool:
    return record.get("status") in ACTIVE and record.get("id") in _live


def _public(record: dict[str, Any]) -> dict[str, Any]:
    """The record as the API shows it: no owner id, interruption made explicit."""
    shown = {k: v for k, v in record.items() if k != "owner_id"}
    if shown.get("status") in ACTIVE and shown["id"] not in _live:
        shown["status"] = "interrupted"
        shown["error"] = "the server restarted while this run was in progress; start it again"
    return shown


# --- repository archive ------------------------------------------------------------


def _extract_repository(archive: Path, dest: Path) -> None:
    """Extract an uploaded repository zip safely (no traversal, links, or bombs)."""
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise UpgradeError(f"repository upload is not a zip archive: {exc}") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_REPO_ENTRIES:
            raise UpgradeError(
                f"repository archive has {len(infos)} entries; limit is {MAX_REPO_ENTRIES}"
            )
        total = 0
        dest = dest.resolve()
        dest.mkdir(parents=True, exist_ok=True)
        for info in infos:
            name = info.filename.replace("\\", "/")
            if info.is_dir() or name.startswith("__MACOSX/"):
                continue
            mode = info.external_attr >> 16
            if mode and stat.S_ISLNK(mode):
                continue  # links are skipped, never followed
            try:
                rel = safe_relpath(name)
            except UnsafePathError as exc:
                raise UpgradeError(f"unsafe path in repository archive: {name!r}") from exc
            total += info.file_size
            if total > MAX_REPO_UNCOMPRESSED:
                raise UpgradeError("repository archive expands beyond the size limit")
            target = (dest / Path(*rel.parts)).resolve()
            if not target.is_relative_to(dest):
                raise UpgradeError(f"unsafe path in repository archive: {name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


async def _save_upload(upload: UploadFile, path: Path) -> int:
    """Stream an upload to disk, refusing it past ``MAX_REPO_BYTES``."""
    size = 0
    with open(path, "wb") as out:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_REPO_BYTES:
                raise UpgradeError(
                    f"repository upload exceeds {MAX_REPO_BYTES // (1024 * 1024)} MB; "
                    "zip only the custom addons folders"
                )
            out.write(chunk)
    return size


def _connection(url: str, db: str, login: str, key: str, what: str) -> OdooConnection:
    url, db, login = url.strip(), db.strip(), login.strip()
    if not (url and db and login and key):
        raise UpgradeError(f"{what}: URL, database, login and API key are all required")
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise UpgradeError(f"{what}: URL must look like https://<instance>.odoo.com")
    if parsed.scheme == "http" and not ALLOW_HTTP:
        raise UpgradeError(f"{what}: use https:// (the API key would travel in clear text)")
    return OdooConnection(url=url.rstrip("/"), database=db, login=login, secret=key)


# --- the router --------------------------------------------------------------------


#: Swappable so tests can drive runs with an in-memory Odoo and no network.
READER_FACTORY = XmlRpcOdooReader
OCA_FETCH = None


def build_router(current_user, *, event_bus: EventBus = default_bus) -> APIRouter:
    """Build the router around the app's auth dependency."""
    router = APIRouter(prefix="/api/upgrade", tags=["upgrade"])
    UserDep = Annotated[auth.SessionUser, Depends(current_user)]

    def store() -> RunStore:
        return RunStore(get_settings())

    def load(run_id: str, user: auth.SessionUser) -> dict[str, Any]:
        record = store().get(run_id)
        if record is None or record.get("owner_id") != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown run {run_id!r}")
        return record

    def channel(run_id: str, kind: str) -> str:
        return f"upgrade-{run_id}-{kind}"

    def launch(work) -> None:
        task = asyncio.create_task(asyncio.to_thread(work))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    # -- meta

    @router.get("/options")
    def options() -> dict[str, Any]:
        return {
            "profiles": [
                {"key": p.key, "title": p.title,
                 "companies": [{"id": c.id, "code": c.code, "name": c.name,
                                "currency": c.currency} for c in p.companies]}
                for p in PROFILES.values()
            ],
            "versions": list(KNOWN_VERSIONS),
            "module_lists": [v for v in KNOWN_VERSIONS if standard_modules(v) is not None],
            "steps": [{"key": k, "label": label} for k, label in PREPARE_STEPS],
            "max_repo_mb": MAX_REPO_BYTES // (1024 * 1024),
            "allow_http": ALLOW_HTTP,
        }

    # -- runs

    @router.get("/runs")
    def list_runs(user: UserDep) -> list[dict[str, Any]]:
        return [_public(r) for r in store().list(user.id)]

    @router.get("/runs/{run_id}")
    def get_run(run_id: str, user: UserDep) -> dict[str, Any]:
        return _public(load(run_id, user))

    @router.delete("/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT,
                   response_class=Response)
    def delete_run(run_id: str, user: UserDep) -> Response:
        record = load(run_id, user)
        if _busy(record):
            raise HTTPException(status.HTTP_409_CONFLICT, "run is still in progress")
        store().delete(record["id"])
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/runs", status_code=status.HTTP_201_CREATED)
    async def start_run(
        user: UserDep,
        url: Annotated[str, Form()],
        database: Annotated[str, Form()],
        login: Annotated[str, Form()],
        api_key: Annotated[str, Form()],
        target_version: Annotated[str, Form()],
        profile: Annotated[str, Form()] = "zafco",
        check_oca: Annotated[bool, Form()] = True,
        take_baseline: Annotated[bool, Form()] = True,
        cutoff: Annotated[str, Form()] = "",
        repository: Annotated[UploadFile | None, File()] = None,
    ) -> dict[str, Any]:
        runs = store()
        if any(_busy(r) for r in runs.list(user.id)):
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "an upgrade run is already in progress for this account; wait for it",
            )
        try:
            prof = get_profile(profile)
            conn = _connection(url, database, login, api_key, "source instance")
            if target_version not in KNOWN_VERSIONS:
                raise UpgradeError(f"unknown target version {target_version!r}")
            cutoff_at = None
            if cutoff.strip():
                from app.upgrade.snapshot import parse_cutoff
                cutoff_at = parse_cutoff(cutoff)
        except (UpgradeError, ValueError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

        record = runs.create({
            "owner_id": user.id,
            "status": "queued",
            "profile": prof.key,
            "target_version": target_version,
            "source": {"url": conn.url, "database": conn.database, "login": conn.login},
            "options": {"check_oca": check_oca, "take_baseline": take_baseline,
                        "cutoff": cutoff or None,
                        "repository": repository.filename if repository and repository.filename else None},
            "steps": {key: "pending" for key, _ in PREPARE_STEPS},
            "summary": None,
            "verification": None,
            "error": None,
        })
        run_id = record["id"]
        run_dir = runs.dir(run_id)

        repo_dir: Path | None = None
        if repository is not None and repository.filename:
            archive = run_dir / "repository.zip"
            try:
                await _save_upload(repository, archive)
                _extract_repository(archive, run_dir / REPO_DIR)
            except UpgradeError as exc:
                runs.delete(run_id)
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
            finally:
                archive.unlink(missing_ok=True)
            repo_dir = run_dir / REPO_DIR

        request = PrepareRequest(
            profile=prof, target=target_version, connection=conn,
            repo_dir=repo_dir, check_oca=check_oca, take_baseline=take_baseline,
            cutoff=cutoff_at, owner_id=user.id,
        )
        events = channel(run_id, "prepare")
        token = _claim(run_id)

        def progress(step: str, message: str, level: str = "info") -> None:
            steps = (runs.get(run_id) or {}).get("steps", {})
            order = [k for k, _ in PREPARE_STEPS]
            if step in steps:
                # Steps run in order: everything before this one is finished.
                for key in order[: order.index(step)]:
                    if steps.get(key) in ("pending", "running"):
                        steps[key] = "done"
                if level in ("warn", "error"):
                    steps[step] = level
                elif steps.get(step) not in ("warn", "error"):
                    steps[step] = "done" if level == "success" else "running"
                runs.update(run_id, steps=steps, status="running", step=step)
            event_bus.publish(events, "log", message, level=level, step=step)  # type: ignore[arg-type]

        def work() -> None:
            try:
                result = run_prepare(request, run_dir / OUT_DIR, progress=progress,
                                     reader_factory=READER_FACTORY, oca_fetch=OCA_FETCH)
                steps = (runs.get(run_id) or {}).get("steps", {})
                for key in steps:
                    if steps[key] in ("pending", "running"):
                        steps[key] = "done"
                migrations = [
                    {"module": m.module, "job_id": m.job_id, "status": m.status,
                     "changes": m.changes, "needs_review": m.needs_review}
                    for m in result.migrations or []
                ]
                runs.update(run_id, status="done", steps=steps, summary=result.summary(),
                            migrations=migrations, has_baseline=result.baseline is not None)
                event_bus.publish(events, "done", "upgrade prepared", level="success")
            except (UpgradeError, OdooRpcError, FileNotFoundError, ValueError) as exc:
                runs.update(run_id, status="failed", error=str(exc))
                event_bus.publish(events, "error", str(exc), level="error")
            except Exception as exc:  # pragma: no cover - unexpected
                runs.update(run_id, status="failed", error=f"{type(exc).__name__}: {exc}")
                event_bus.publish(events, "error", f"{type(exc).__name__}: {exc}", level="error")
            finally:
                shutil.rmtree(run_dir / REPO_DIR, ignore_errors=True)
                _release(run_id, token)

        launch(work)
        return _public(runs.get(run_id) or record)

    @router.post("/runs/{run_id}/verify")
    async def verify_run(
        run_id: str,
        user: UserDep,
        url: Annotated[str, Form()],
        database: Annotated[str, Form()],
        login: Annotated[str, Form()],
        api_key: Annotated[str, Form()],
        source_api_key: Annotated[str, Form()] = "",
    ) -> dict[str, Any]:
        record = load(run_id, user)
        runs = store()
        if _busy(record):
            raise HTTPException(status.HTTP_409_CONFLICT, "run is still in progress")
        baseline_path = runs.dir(run_id) / OUT_DIR / "baseline.json"
        if record.get("status") != "done" or not baseline_path.is_file():
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "this run has no baseline; prepare it with the baseline switched on first",
            )
        try:
            staging = _connection(url, database, login, api_key, "staging instance")
            if staging.url == record["source"]["url"] and staging.database == record["source"]["database"]:
                raise UpgradeError(
                    "staging points at the same database as the source; give the "
                    "upgraded staging branch's URL and database"
                )
            source = None
            if source_api_key:
                src = record["source"]
                source = _connection(src["url"], src["database"], src["login"],
                                     source_api_key, "source instance")
        except UpgradeError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

        events = channel(run_id, f"verify-{secrets.token_hex(4)}")
        runs.update(run_id, status="verifying",
                    verification={"status": "running", "channel": events,
                                  "staging": {"url": staging.url, "database": staging.database}})
        token = _claim(run_id)

        def progress(step: str, message: str, level: str = "info") -> None:
            event_bus.publish(events, "log", message, level=level, step=step)  # type: ignore[arg-type]

        def work() -> None:
            verification = dict((runs.get(run_id) or {}).get("verification") or {})
            try:
                comparison = run_verify(
                    get_profile(record["profile"]), load_baseline(baseline_path), staging,
                    runs.dir(run_id) / OUT_DIR, source=source, progress=progress,
                    reader_factory=READER_FACTORY,
                )
                verification.update(
                    status="passed" if comparison.passed else "failed",
                    passed=comparison.passed,
                    failures=len(comparison.failures),
                    drift=len(comparison.drifted),
                    measures=len(comparison.differences),
                    warnings=comparison.warnings,
                    at=_now(),
                )
                event_bus.publish(events, "done", "verification finished",
                                  level="success" if comparison.passed else "warn",
                                  passed=comparison.passed)
            except (UpgradeError, OdooRpcError, ValueError) as exc:
                verification.update(status="error", error=str(exc), at=_now())
                event_bus.publish(events, "error", str(exc), level="error")
            except Exception as exc:  # pragma: no cover - unexpected
                verification.update(status="error", error=f"{type(exc).__name__}: {exc}")
                event_bus.publish(events, "error", f"{type(exc).__name__}: {exc}", level="error")
            finally:
                runs.update(run_id, status="done", verification=verification)
                _release(run_id, token)

        launch(work)
        return _public(runs.get(run_id) or record)

    # -- outputs

    def _markdown(run_id: str, user, name: str, what: str) -> PlainTextResponse:
        load(run_id, user)
        path = store().dir(run_id) / OUT_DIR / name
        if not path.is_file():
            raise HTTPException(status.HTTP_409_CONFLICT, f"the {what} is not ready yet")
        return PlainTextResponse(path.read_text(encoding="utf-8"),
                                 media_type="text/markdown; charset=utf-8")

    @router.get("/runs/{run_id}/plan", response_class=PlainTextResponse)
    def get_plan(run_id: str, user: UserDep) -> PlainTextResponse:
        return _markdown(run_id, user, PLAN_FILENAME, "plan")

    @router.get("/runs/{run_id}/verification", response_class=PlainTextResponse)
    def get_verification(run_id: str, user: UserDep) -> PlainTextResponse:
        return _markdown(run_id, user, VERIFICATION_FILENAME, "verification")

    @router.get("/runs/{run_id}/download")
    def download(run_id: str, user: UserDep) -> FileResponse:
        record = load(run_id, user)
        if _busy(record):
            raise HTTPException(status.HTTP_409_CONFLICT, "run is still in progress")
        out = store().dir(run_id) / OUT_DIR
        if not (out / PLAN_FILENAME).is_file():
            raise HTTPException(status.HTTP_409_CONFLICT, "nothing to download yet")
        name = f"{record['profile']}-upgrade-{record['target_version']}-{run_id}"
        archive = store().dir(run_id) / f"{name}.zip"
        archive.write_bytes(zip_directory(out, name))
        return FileResponse(archive, media_type="application/zip", filename=f"{name}.zip")

    @router.get("/runs/{run_id}/events")
    async def stream(run_id: str, user: UserDep, request: Request,
                     kind: str = "prepare") -> StreamingResponse:
        record = load(run_id, user)
        if kind == "verify":
            events = ((record.get("verification") or {}).get("channel")) or channel(run_id, "verify")
        else:
            events = channel(run_id, "prepare")
        try:
            after = int(request.headers.get("last-event-id") or 0)
        except ValueError:
            after = 0

        async def source():
            yield ": connected\n\n"
            if not event_bus.history(events) and run_id not in _live:
                # Finished before this process started (or long ago): nothing to
                # replay, and nothing will come. Say so and close.
                yield 'event: done\ndata: {"seq":0,"message":"no live events","level":"info","data":{}}\n\n'
                return
            async for event in event_bus.subscribe(events, after_seq=after):
                if await request.is_disconnected():
                    return
                yield event.to_sse()

        return StreamingResponse(source(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache, no-transform", "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        })

    return router


def target_options(source: str) -> list[str]:
    """Versions newer than ``source`` (used by the page's target picker)."""
    return [v for v in KNOWN_VERSIONS if version_index(v) > version_index(source)]
