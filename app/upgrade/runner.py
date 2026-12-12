"""The two upgrade operations, shared by the command line and the web page.

``run_prepare`` is the one-click path; ``run_verify`` is the check after the
Odoo.sh test upgrade. Both report progress through a callback and write only
inside the output directory they are given.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import Settings, normalize_version, version_index
from app.upgrade.code_migration import ModuleMigrationResult, migrate_modules
from app.upgrade.inventory import Inventory, Responsibility, build_inventory, fetch_inventory
from app.upgrade.oca import OcaCheck, check_oca
from app.upgrade.odoo_rpc import OdooConnection, OdooReader, XmlRpcOdooReader
from app.upgrade.profiles import UpgradeProfile
from app.upgrade.repo_scan import ModuleSource, scan_repository
from app.upgrade.report import render_plan, render_verification
from app.upgrade.snapshot import (
    Comparison,
    Snapshot,
    compare,
    format_cutoff,
    measure_drift,
    parse_cutoff,
    take_snapshot,
)

#: Steps of ``run_prepare``, in order. The web page draws its tracker from this.
PREPARE_STEPS: tuple[tuple[str, str], ...] = (
    ("inventory", "Read installed modules"),
    ("repository", "Find module source"),
    ("code", "Migrate own code"),
    ("oca", "Check OCA ports"),
    ("baseline", "Baseline totals"),
    ("plan", "Write the plan"),
)

PLAN_FILENAME = "UPGRADE_PLAN.md"
VERIFICATION_FILENAME = "VERIFICATION.md"

#: ``progress(step, message, level)``
Progress = Callable[[str, str, str], None]
ReaderFactory = Callable[[OdooConnection], OdooReader]


class UpgradeError(ValueError):
    """A request that cannot be run as given (bad version, missing input...)."""


def _quiet(_step: str, _message: str, _level: str = "info") -> None:
    pass


def check_target(target_raw: str, source: str) -> str:
    target = normalize_version(target_raw)
    if version_index(target) <= version_index(source):
        raise UpgradeError(f"target {target} is not newer than the source {source}")
    return target


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )


@dataclass
class PrepareRequest:
    profile: UpgradeProfile
    target: str
    #: Live source instance. Required unless ``module_rows`` is given.
    connection: OdooConnection | None = None
    #: Offline alternative to ``connection``: exported ``ir.module.module`` rows.
    module_rows: list[Mapping[str, Any]] | None = None
    source_version: str | None = None
    repo_dir: Path | None = None
    check_oca: bool = False
    take_baseline: bool = True
    cutoff: datetime | None = None
    skip_code: bool = False
    use_sandbox: bool = False
    #: Account the per-module jobs belong to, so they show up in its job list.
    owner_id: str | None = None


@dataclass
class PrepareResult:
    inventory: Inventory
    target: str
    repo_modules: dict[str, ModuleSource] | None = None
    migrations: list[ModuleMigrationResult] | None = None
    oca_checks: list[OcaCheck] | None = None
    baseline: Snapshot | None = None
    plan_path: Path | None = None
    missing_own: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        migrations = self.migrations or []
        return {
            "source_version": self.inventory.source_version,
            "target_version": self.target,
            "counts": self.inventory.counts(),
            "repo_modules": None if self.repo_modules is None else len(self.repo_modules),
            "own_missing_source": len(self.missing_own),
            "migrated": len(migrations),
            "migration_changes": sum(m.changes for m in migrations),
            "migration_needs_review": sum(m.needs_review for m in migrations),
            "migration_failed": sum(1 for m in migrations if m.status != "DONE"),
            "oca_available": sum(1 for c in self.oca_checks or [] if c.status.value == "available"),
            "oca_not_ported": sum(1 for c in self.oca_checks or [] if c.status.value == "not_ported"),
            "vendors": len(self.inventory.vendors()),
            "baseline_cutoff": self.baseline.cutoff if self.baseline else None,
        }


def run_prepare(
    request: PrepareRequest,
    out_dir: Path,
    *,
    progress: Progress = _quiet,
    reader_factory: ReaderFactory = XmlRpcOdooReader,
    oca_fetch: Callable[[str], int] | None = None,
    settings: Settings | None = None,
) -> PrepareResult:
    """Plan the upgrade, migrate own code and take the baseline."""
    out_dir.mkdir(parents=True, exist_ok=True)
    profile = request.profile
    reader = reader_factory(request.connection) if request.connection else None

    # ---- inventory
    progress("inventory", "reading installed modules", "info")
    if request.module_rows is not None:
        if not request.source_version:
            raise UpgradeError("a source version is required with exported module rows")
        inventory = build_inventory(
            request.module_rows, profile,
            source_version=normalize_version(request.source_version),
        )
    elif reader is not None:
        inventory = fetch_inventory(reader, profile)
    else:
        raise UpgradeError("give a source instance or exported module rows")
    target = check_target(request.target, inventory.source_version)
    counts = inventory.counts()
    write_json(out_dir / "inventory.json", inventory.to_dict())
    progress(
        "inventory",
        f"Odoo {inventory.source_version} -> {target}: {sum(counts.values())} modules "
        f"({counts['odoo']} Odoo, {counts['own']} own, {counts['oca']} OCA, "
        f"{counts['vendor']} vendor)",
        "success",
    )
    result = PrepareResult(inventory=inventory, target=target)

    # ---- repository + code
    own_names = [m.module.name for m in inventory.by(Responsibility.OWN)]
    if request.repo_dir is not None:
        progress("repository", "scanning the repository", "info")
        result.repo_modules = scan_repository(request.repo_dir)
        result.missing_own = [n for n in own_names if n not in result.repo_modules]
        found = len(own_names) - len(result.missing_own)
        progress(
            "repository",
            f"{len(result.repo_modules)} module(s) in the repository; "
            f"{found} of {len(own_names)} own module(s) located",
            "warn" if result.missing_own else "success",
        )
        sources = [result.repo_modules[n] for n in own_names if n in result.repo_modules]
        if request.skip_code:
            progress("code", "code migration skipped", "warn")
        elif not sources:
            progress("code", "no own-module source to migrate", "warn")
        else:
            result.migrations = migrate_modules(
                sources,
                source_version=inventory.source_version,
                target_version=target,
                output_dir=out_dir,
                settings=settings,
                use_sandbox=request.use_sandbox,
                owner_id=request.owner_id,
                progress=lambda msg: progress("code", msg, "info"),
            )
            write_json(out_dir / "code_migration.json", [m.to_dict() for m in result.migrations])
            failed = sum(1 for m in result.migrations if m.status != "DONE")
            review = sum(m.needs_review for m in result.migrations)
            progress(
                "code",
                f"migrated {len(result.migrations)} module(s): "
                f"{sum(m.changes for m in result.migrations)} change(s), "
                f"{review} finding(s) need review, {failed} failed",
                "warn" if failed or review else "success",
            )
    else:
        progress("repository", "no repository given: module source not located", "warn")
        progress("code", "skipped: no repository", "warn")

    # ---- OCA
    if request.check_oca:
        progress("oca", "looking up OCA ports on GitHub", "info")
        kwargs = {"fetch": oca_fetch} if oca_fetch else {}
        result.oca_checks = check_oca(inventory.modules, target, **kwargs)
        missing = sum(1 for c in result.oca_checks if c.status.value != "available")
        progress(
            "oca",
            f"{len(result.oca_checks) - missing} of {len(result.oca_checks)} OCA "
            f"module(s) already ported to {target}",
            "warn" if missing else "success",
        )
    else:
        progress("oca", "OCA lookup skipped", "warn")

    # ---- baseline
    if request.take_baseline and reader is not None:
        cutoff = request.cutoff or datetime.now(timezone.utc)
        progress("baseline", f"measuring totals up to {format_cutoff(cutoff)} UTC", "info")
        assert request.connection is not None
        result.baseline = take_snapshot(
            reader, profile, cutoff=cutoff,
            label="source (before upgrade)", database=request.connection.database,
        )
        write_json(out_dir / "baseline.json", result.baseline.to_dict())
        level = "warn" if result.baseline.errors else "success"
        note = (
            f"; could not measure {', '.join(sorted(result.baseline.errors))}"
            if result.baseline.errors else ""
        )
        progress("baseline", f"baseline taken at cutoff {result.baseline.cutoff} UTC{note}", level)
    else:
        progress("baseline", "baseline skipped", "warn")

    # ---- plan
    plan = render_plan(
        profile=profile, inventory=inventory, target_version=target,
        repo_modules=result.repo_modules, migrations=result.migrations,
        oca_checks=result.oca_checks, baseline=result.baseline,
    )
    result.plan_path = out_dir / PLAN_FILENAME
    result.plan_path.write_text(plan, encoding="utf-8")
    write_json(out_dir / "summary.json", result.summary())
    progress("plan", f"wrote {PLAN_FILENAME}", "success")
    return result


def load_baseline(path: Path) -> Snapshot:
    return Snapshot.from_dict(json.loads(path.read_text(encoding="utf-8")))


def run_verify(
    profile: UpgradeProfile,
    baseline: Snapshot,
    staging: OdooConnection,
    out_dir: Path,
    *,
    source: OdooConnection | None = None,
    progress: Progress = _quiet,
    reader_factory: ReaderFactory = XmlRpcOdooReader,
) -> Comparison:
    """Measure the upgraded staging database and compare it with the baseline."""
    if baseline.profile != profile.key:
        raise UpgradeError(f"baseline was taken with profile {baseline.profile!r}")
    progress("measure", f"measuring {staging.database} up to the baseline cutoff "
             f"{baseline.cutoff} UTC", "info")
    after = take_snapshot(
        reader_factory(staging), profile, cutoff=parse_cutoff(baseline.cutoff),
        label="staging (after upgrade)", database=staging.database,
    )
    drift = None
    if source is not None:
        progress("drift", "checking the source for records edited after the cutoff", "info")
        drift = measure_drift(reader_factory(source), profile, cutoff=baseline.cutoff)
    comparison = compare(baseline, after, drift=drift)
    write_json(out_dir / "after.json", after.to_dict())
    write_json(out_dir / "verification.json", comparison.to_dict())
    (out_dir / VERIFICATION_FILENAME).write_text(
        render_verification(comparison, profile), encoding="utf-8"
    )
    if comparison.passed:
        progress("compare", "PASS: every total matches", "success")
    else:
        progress(
            "compare",
            f"FAIL: {len(comparison.failures)} mismatch(es), "
            f"{len(comparison.drifted)} drift",
            "error",
        )
    return comparison
