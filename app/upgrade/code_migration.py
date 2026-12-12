"""Run the module pipeline over every module the company owns.

Each module becomes an ordinary OdooShift job, so it gets the same rules, AI
pass, audit trail and report as an upload through the UI. The migrated trees are
then copied into one output directory laid out like an addons folder, ready for
a person to review and commit to an Odoo.sh staging branch themselves.

Nothing here touches the source checkout or any remote: input is read from the
checkout, output goes to ``output_dir``.

On the sandbox: the Docker validator installs one module into a bare Odoo
image. Company modules depend on Enterprise and paid apps that are not in that
image, so the install would fail for reasons unrelated to the migration. The
default is therefore to skip it (results are labelled *unverified*, never
*passed*); the Odoo.sh staging build, which has every dependency, is the real
install check.
"""

from __future__ import annotations

import dataclasses
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings, get_settings, plan_hops
from app.db import get_session_factory, init_db
from app.packaging import ZipValidationError, extract_module, inspect_zip, zip_directory
from app.pipeline.orchestrator import Orchestrator
from app.storage import (
    ANY_OWNER,
    MIGRATED_DIR,
    ORIGINAL_DIR,
    REPORT_FILENAME,
    LocalArtifactStore,
    SqlJobRepository,
)
from app.upgrade.repo_scan import ModuleSource


@dataclass
class ModuleMigrationResult:
    module: str
    rel_path: str
    job_id: str | None
    status: str
    validation: str
    partial: bool
    changes: int = 0
    needs_review: int = 0
    error: str | None = None
    report_path: str | None = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


Progress = Callable[[str], None]


def migrate_modules(
    sources: list[ModuleSource],
    *,
    source_version: str,
    target_version: str,
    output_dir: Path,
    settings: Settings | None = None,
    use_sandbox: bool = False,
    owner_id: str | None = None,
    progress: Progress | None = None,
) -> list[ModuleMigrationResult]:
    """Migrate each module in ``sources`` into ``output_dir/addons/<name>``."""
    base = settings or get_settings()
    cfg = base if use_sandbox else dataclasses.replace(base, docker_enabled=False)
    say = progress or (lambda _msg: None)

    hops = plan_hops(source_version, target_version)
    hop_plan = ",".join(f"{a}>{b}" for a, b in hops)

    init_db()
    repo = SqlJobRepository(get_session_factory())
    store = LocalArtifactStore(cfg)
    orchestrator = Orchestrator(repo, store, settings=cfg)

    addons_dir = output_dir / "addons"
    reports_dir = output_dir / "module_reports"
    addons_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    results: list[ModuleMigrationResult] = []
    for index, source in enumerate(sorted(sources, key=lambda s: s.name), start=1):
        say(f"[{index}/{len(sources)}] migrating {source.name}")
        try:
            payload = zip_directory(source.path, source.name)
            inspection = inspect_zip(
                payload, original_filename=f"{source.name}.zip", settings=cfg
            )
        except ZipValidationError as exc:
            results.append(
                ModuleMigrationResult(
                    module=source.name,
                    rel_path=source.rel_path,
                    job_id=None,
                    status="REJECTED",
                    validation="SKIPPED",
                    partial=True,
                    error=f"{exc} (raise ODOOSHIFT_MAX_UPLOAD_BYTES / "
                    "ODOOSHIFT_MAX_ZIP_ENTRIES if the module is just large)",
                )
            )
            continue

        job_id = repo.create_job(
            source_version=source_version,
            target_version=target_version,
            module_name=inspection.module_name,
            original_filename=f"{source.rel_path} (instance upgrade)",
            user_id=owner_id,
            hop_plan=hop_plan,
        )
        store.create_workspace(job_id)
        extract_module(payload, inspection, store.local_path(job_id, ORIGINAL_DIR))

        outcome = orchestrator.run(job_id)
        job = repo.get_job(job_id, owner_id=ANY_OWNER)

        migrated = store.local_path(job_id, f"{MIGRATED_DIR}/{inspection.module_name}")
        if migrated.is_dir():
            target = addons_dir / inspection.module_name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(migrated, target)

        report_rel = None
        if store.exists(job_id, REPORT_FILENAME):
            report_file = reports_dir / f"{inspection.module_name}.md"
            report_file.write_text(store.read_text(job_id, REPORT_FILENAME), encoding="utf-8")
            report_rel = report_file.relative_to(output_dir).as_posix()

        results.append(
            ModuleMigrationResult(
                module=inspection.module_name,
                rel_path=source.rel_path,
                job_id=job_id,
                status=outcome.status.value,
                validation=(job.validation_status.value if job else outcome.validation.value),
                partial=outcome.partial,
                changes=outcome.changes,
                needs_review=outcome.needs_review,
                error=outcome.error,
                report_path=report_rel,
            )
        )
    return results
