"""The state machine: drives every stage and owns all job state transitions.

```
QUEUED -> ANALYZING -> TRANSFORMING -> VALIDATING -(pass)-> REPORTING -> DONE
                                           |(fail)
                                           v
                                   SELF_CORRECTING -(retry)-> TRANSFORMING
                                           |(no progress / cap)
                                           v
                                    NEEDS_REVIEW -> REPORTING -> DONE (partial)

any stage -(unrecoverable)-> FAILED
```

Two invariants this module is responsible for:

* **A job reaches a non-partial ``DONE`` only when the install exited 0.** Any
  other outcome -- failure, unverified, or work left for a human -- is ``partial``.
* **REPORTING always runs.** Even a failed or unverified job produces diffs, a
  report and a zip, because those are what let someone see what happened.

Entirely synchronous. The API runs it via ``asyncio.to_thread``, and the event bus
is thread-safe, so the live log streams while this blocks on Docker.
"""

from __future__ import annotations

import shutil
import traceback
from dataclasses import dataclass
from pathlib import Path

from app.ai.client import AiTransformer
from app.config import Settings, get_settings, plan_hops
from app.kb.rules import RuleRegistry, load_rules
from app.models import (
    Attempt,
    AttemptStage,
    Change,
    ChangeSource,
    Finding,
    FindingStatus,
    Job,
    JobStatus,
    ValidationStatus,
)
from app.pipeline import reporter
from app.pipeline.analyzer import AnalysisResult, ModuleAnalyzer
from app.pipeline.corrector import (
    CorrectionState,
    StopReason,
    analyse_failure,
    build_error_context,
    decide,
    failure_signature,
)
from app.pipeline.events import EventBus, bus as default_bus
from app.pipeline.transformer import (
    AppliedFix,
    ModuleTransformer,
    TransformResult,
    sha256_text,
)
from app.pipeline.validator import SandboxValidator, ValidationOutcome
from app.storage import (
    ANY_OWNER,
    MIGRATED_DIR,
    ORIGINAL_DIR,
    ArtifactStore,
    JobRepository,
)


@dataclass
class JobOutcome:
    """Terminal summary of a run, for callers and tests."""

    status: JobStatus
    partial: bool
    validation: ValidationStatus
    changes: int
    needs_review: int
    attempts: int
    error: str | None = None


class PipelineError(RuntimeError):
    """An unrecoverable problem: the job goes to FAILED."""


class Orchestrator:
    """Runs one job end to end."""

    def __init__(
        self,
        repo: JobRepository,
        store: ArtifactStore,
        *,
        settings: Settings | None = None,
        registry: RuleRegistry | None = None,
        event_bus: EventBus | None = None,
        validator: SandboxValidator | None = None,
        ai: AiTransformer | None = None,
    ) -> None:
        self._repo = repo
        self._store = store
        self._settings = settings or get_settings()
        self._registry = registry or load_rules()
        self._bus = event_bus or default_bus
        self._analyzer = ModuleAnalyzer(self._registry)
        self._transformer = ModuleTransformer(self._registry)
        self._validator = validator or SandboxValidator(self._settings)
        #: Injectable so tests drive the AI step without a network. Defaults to
        #: whatever is configured, which may be nothing at all.
        self._ai = ai if ai is not None else AiTransformer(self._settings)

    # -- event helpers ----------------------------------------------------------

    def _stage(self, job_id: str, status: JobStatus, message: str) -> None:
        self._repo.set_status(job_id, status)
        self._bus.publish(
            job_id, "stage", message, status=status.value, level="info"
        )

    def _log(self, job_id: str, message: str, level: str = "info") -> None:
        self._bus.publish(job_id, "log", message, level=level)  # type: ignore[arg-type]

    # -- entry point ------------------------------------------------------------

    def run(self, job_id: str) -> JobOutcome:
        """Run the pipeline for ``job_id``, never raising."""
        job = self._repo.get_job(job_id, owner_id=ANY_OWNER)
        if job is None:
            raise KeyError(f"unknown job {job_id!r}")

        try:
            return self._run(job)
        except PipelineError as exc:
            return self._fail(job_id, str(exc))
        except Exception as exc:  # pragma: no cover - genuinely unexpected
            detail = f"{type(exc).__name__}: {exc}"
            self._log(job_id, traceback.format_exc(), level="error")
            return self._fail(job_id, detail)

    def _fail(self, job_id: str, error: str) -> JobOutcome:
        """Move to FAILED, still writing whatever artifacts are possible."""
        self._log(job_id, f"pipeline failed: {error}", level="error")
        self._repo.set_status(job_id, JobStatus.FAILED, error=error)
        job = self._repo.get_job(job_id, owner_id=ANY_OWNER)
        if job is not None:
            try:
                reporter.write_artifacts(self._store, job)
            except Exception:
                # A failure writing the post-mortem must not mask the real error.
                pass
        self._bus.publish(job_id, "error", error, level="error")
        return JobOutcome(
            status=JobStatus.FAILED,
            partial=True,
            validation=job.validation_status if job else ValidationStatus.PENDING,
            changes=len(job.changes) if job else 0,
            needs_review=0,
            attempts=len(job.attempts) if job else 0,
            error=error,
        )

    # -- the pipeline -----------------------------------------------------------

    def _run(self, job: Job) -> JobOutcome:
        job_id = job.id
        module_root = self._prepare_working_tree(job)

        # ---- ANALYZE
        self._stage(job_id, JobStatus.ANALYZING, "analyzing module")
        analysis = self._analyze(job, module_root)

        # ---- TRANSFORM / VALIDATE / SELF_CORRECT
        state = CorrectionState(max_attempts=self._settings.max_correction_attempts)
        only_files: set[str] | None = None
        outcome: ValidationOutcome | None = None
        stop_reason: StopReason | None = None
        transform: TransformResult | None = None

        while True:
            self._stage(
                job_id,
                JobStatus.TRANSFORMING,
                "applying rule transforms"
                if state.attempt_no == 0
                else f"re-transforming after attempt {state.attempt_no}",
            )
            transform = self._transform(job, module_root, only_files, state.attempt_no)

            self._stage(job_id, JobStatus.VALIDATING, "installing in sandbox")
            outcome = self._validate(job, module_root, state.attempt_no)

            if outcome.status is ValidationStatus.PASSED:
                break
            if outcome.status is ValidationStatus.SKIPPED:
                self._log(
                    job_id,
                    f"validation skipped: {outcome.skipped_reason}",
                    level="warn",
                )
                break

            # ---- SELF_CORRECT
            self._stage(
                job_id, JobStatus.SELF_CORRECTING, "reading the install failure"
            )
            failure = analyse_failure(
                outcome.log,
                module_name=job.module_name,
                module_files=self._module_files(module_root),
                read_text=lambda rel: self._read_module_file(module_root, rel),
                timed_out=outcome.timed_out,
            )
            decision = decide(
                failure, state, made_changes=bool(transform.modified_files)
            )
            self._record_correction(job_id, state.attempt_no, failure, decision)

            if not decision.should_retry:
                stop_reason = decision.stop_reason
                self._log(job_id, decision.note, level="warn")
                break

            self._log(job_id, decision.note, level="warn")
            state.attempt_no += 1
            state.seen_signatures.add(failure_signature(failure))
            only_files = {failure.target_file} if failure.target_file else None
            self._repo.update_job(job_id, retry_count=state.attempt_no)

            # Show the model the traceback. Without this the retry only re-runs
            # rules that already fired, changes nothing, and the loop stops for
            # lack of progress -- correct, but it never actually corrects.
            self._correct_with_ai(job, module_root, failure, state.attempt_no)

        # ---- reconcile findings with what actually happened
        needs_review = self._reconcile_findings(job_id, analysis, transform, stop_reason)

        # ---- REPORTING
        self._stage(job_id, JobStatus.REPORTING, "writing diffs, report and zip")
        job = self._repo.get_job(job_id, owner_id=ANY_OWNER)
        assert job is not None
        _report, zip_bytes = reporter.write_artifacts(self._store, job)
        self._log(job_id, f"packaged migrated module ({zip_bytes} bytes)")

        # ---- terminal state
        verified = outcome is not None and outcome.status is ValidationStatus.PASSED
        partial = (not verified) or needs_review > 0
        self._repo.update_job(job_id, partial=partial)

        if verified and not partial:
            self._log(job_id, "migration verified: install exited 0", level="success")
        elif verified:
            self._log(
                job_id,
                f"install passed, but {needs_review} finding(s) still need a human",
                level="warn",
            )

        self._repo.set_status(job_id, JobStatus.DONE)
        final = self._repo.get_job(job_id, owner_id=ANY_OWNER)
        assert final is not None
        self._bus.publish(
            job_id,
            "done",
            "migration complete" if not partial else "migration complete (partial)",
            level="success" if not partial else "warn",
            partial=partial,
            validation=final.validation_status.value,
        )
        return JobOutcome(
            status=JobStatus.DONE,
            partial=partial,
            validation=final.validation_status,
            changes=len(final.changes),
            needs_review=needs_review,
            attempts=len(final.attempts),
        )

    # -- stages -----------------------------------------------------------------

    def _prepare_working_tree(self, job: Job) -> Path:
        """Copy ``original/`` to ``migrated/`` so diffs keep a pristine baseline."""
        source = self._store.local_path(job.id, f"{ORIGINAL_DIR}/{job.module_name}")
        if not source.is_dir():
            raise PipelineError(
                f"the uploaded module tree is missing at {ORIGINAL_DIR}/"
                f"{job.module_name}"
            )
        target = self._store.local_path(job.id, f"{MIGRATED_DIR}/{job.module_name}")
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target)
        self._log(job.id, f"prepared working copy of {job.module_name}")
        return target

    def _analyze(self, job: Job, module_root: Path) -> AnalysisResult:
        try:
            analysis = self._analyzer.analyze(
                module_root,
                module_name=job.module_name,
                source_version=job.source_version,
                target_version=job.target_version,
            )
        except ValueError as exc:  # an impossible version plan
            raise PipelineError(str(exc)) from exc

        hops = plan_hops(job.source_version, job.target_version)
        self._log(
            job.id,
            f"route: {' -> '.join([job.source_version] + [h[1] for h in hops])} "
            f"({len(hops)} hop(s), {len(analysis.applied_rule_ids)} rules applicable)",
        )
        self._repo.add_findings(job.id, analysis.findings)
        self._log(
            job.id,
            f"analyzer found {len(analysis.findings)} issue(s) across "
            f"{len({f.file_path for f in analysis.findings})} file(s)",
        )
        for path, reason in sorted(analysis.unparsable.items()):
            self._log(job.id, f"could not parse {path}: {reason}", level="warn")
        self._bus.publish(
            job.id,
            "finding",
            f"{len(analysis.findings)} findings",
            count=len(analysis.findings),
        )
        return analysis

    def _transform(
        self,
        job: Job,
        module_root: Path,
        only_files: set[str] | None,
        attempt_no: int,
    ) -> TransformResult:
        result = self._transformer.transform(
            module_root,
            module_name=job.module_name,
            source_version=job.source_version,
            target_version=job.target_version,
            only_files=only_files,
        )
        for change in result.to_changes(attempt_no=attempt_no):
            self._repo.add_change(job.id, change)
        for fix in result.applied:
            self._log(
                job.id,
                f"{fix.file_path}: {fix.rule_id} rewrote "
                f"{fix.occurrences} occurrence(s)",
                level="success",
            )
        if result.pending_ai:
            self._apply_ai_fixes(job, module_root, result, attempt_no)
        self._bus.publish(
            job.id,
            "change",
            f"{result.change_count} audited change(s)",
            count=result.change_count,
            files=sorted(result.modified_files),
        )
        return result

    def _apply_ai_fixes(
        self,
        job: Job,
        module_root: Path,
        result: TransformResult,
        attempt_no: int,
    ) -> None:
        """Hand the findings no rule could fix to the model, one file at a time.

        Mutates ``result`` so the AI's edits join the same audit trail as the
        mechanical ones -- a ``Change`` row apiece, with ``source=AI``.

        Every failure path here ends in the file being left exactly as it was.
        A finding this stage cannot fix stays ``needs_review``, which is what
        ``_reconcile_findings`` will conclude from the absence of a change.
        """
        if not self._ai.enabled:
            self._log(
                job.id,
                f"{len(result.pending_ai)} item(s) need judgement; no AI "
                f"provider is configured, so they are left for review",
                level="warn",
            )
            return

        self._log(
            job.id,
            f"{len(result.pending_ai)} item(s) need judgement; asking "
            f"{self._ai.describe()}",
        )

        # One request per file, not per finding: two rules touching the same file
        # would otherwise race, and the second would overwrite the first.
        by_file: dict[str, list] = {}
        for pending in result.pending_ai:
            by_file.setdefault(pending.file_path, []).append(pending)

        for file_path, pendings in sorted(by_file.items()):
            # Finding paths are relative to the module root, matching
            # ``_module_files`` and the transformer.
            target = module_root / file_path
            try:
                before = target.read_text(encoding="utf-8")
            except OSError as exc:
                self._log(
                    job.id, f"{file_path}: cannot read for AI transform ({exc})",
                    level="warn",
                )
                continue

            current = before
            for pending in pendings:
                outcome = self._ai.transform_file(
                    code=current,
                    file_path=file_path,
                    source_version=job.source_version,
                    target_version=job.target_version,
                    rule_id=pending.rule_id,
                    reason=pending.reason,
                    ai_context=pending.ai_context,
                    line_start=pending.line_start,
                    line_end=pending.line_end,
                    snippet=pending.snippet,
                )
                if not outcome.ok:
                    self._log(
                        job.id,
                        f"{file_path}: {pending.rule_id} not fixed -- "
                        f"{outcome.reason}",
                        level="warn",
                    )
                    continue
                if outcome.unchanged:
                    self._log(
                        job.id,
                        f"{file_path}: {pending.rule_id} declined by the model -- "
                        f"{outcome.rationale}",
                        level="warn",
                    )
                    continue

                new_code = outcome.new_code or ""
                old_hash = sha256_text(current)
                new_hash = sha256_text(new_code)
                current = new_code
                result.applied.append(
                    AppliedFix(
                        rule_id=pending.rule_id,
                        file_path=file_path,
                        occurrences=1,
                        old_hash=old_hash,
                        new_hash=new_hash,
                        rationale=outcome.rationale,
                    )
                )
                self._repo.add_change(
                    job.id,
                    Change(
                        file_path=file_path,
                        old_hash=old_hash,
                        new_hash=new_hash,
                        source=ChangeSource.AI,
                        kb_rule_id=pending.rule_id,
                        rationale=outcome.rationale,
                        attempt_no=attempt_no,
                    ),
                )
                suffix = " (cached)" if outcome.cached else ""
                self._log(
                    job.id,
                    f"{file_path}: {pending.rule_id} rewritten by "
                    f"{outcome.model}{suffix} -- {outcome.rationale}",
                    level="success",
                )

            # Write once, after every rule for this file has had its turn.
            if current != before:
                target.write_text(current, encoding="utf-8")
                result.modified_files.add(file_path)

        self._repo.update_job(
            job.id,
            ai_provider=self._ai.provider.name,
            ai_model=self._ai.provider.model,
            **self._ai.usage.as_columns(),
        )

    def _correct_with_ai(
        self,
        job: Job,
        module_root: Path,
        failure,
        attempt_no: int,
    ) -> None:
        """Rewrite the blamed file with the install error in hand.

        Silent when there is nothing to act on -- no provider, or no file the
        corrector could blame. In both cases the loop proceeds and stops for
        lack of progress, which is the honest outcome: an unfixed failure must
        not look like a fixed one.
        """
        if not self._ai.enabled or not failure.target_file:
            return

        file_path = failure.target_file
        target = module_root / file_path
        try:
            before = target.read_text(encoding="utf-8")
        except OSError as exc:
            self._log(job.id, f"{file_path}: cannot read to correct ({exc})", "warn")
            return

        self._log(job.id, f"asking {self._ai.describe()} to fix {file_path}")
        result = self._ai.correct_file(
            code=before,
            file_path=file_path,
            source_version=job.source_version,
            target_version=job.target_version,
            error_context=build_error_context(failure),
            attempt_no=attempt_no,
        )
        self._repo.update_job(
            job.id,
            ai_provider=self._ai.provider.name,
            ai_model=self._ai.provider.model,
            **self._ai.usage.as_columns(),
        )

        if not result.ok:
            self._log(job.id, f"{file_path}: correction failed -- {result.reason}", "warn")
            return
        if result.unchanged:
            self._log(
                job.id,
                f"{file_path}: the model left the file unchanged -- {result.rationale}",
                "warn",
            )
            return

        new_code = result.new_code or ""
        old_hash = sha256_text(before)
        target.write_text(new_code, encoding="utf-8")
        self._repo.add_change(
            job.id,
            Change(
                file_path=file_path,
                old_hash=old_hash,
                new_hash=sha256_text(new_code),
                source=ChangeSource.AI,
                kb_rule_id=None,
                rationale=f"self-correction after failed install: {result.rationale}",
                attempt_no=attempt_no,
            ),
        )
        self._log(
            job.id,
            f"{file_path}: corrected by {result.model} -- {result.rationale}",
            level="success",
        )

    def _validate(
        self, job: Job, module_root: Path, attempt_no: int
    ) -> ValidationOutcome:
        outcome = self._validator.validate(
            module_root,
            module_name=job.module_name,
            target_version=job.target_version,
            job_id=job.id,
            on_log=lambda line: self._log(
                job.id, line, level="error" if _looks_like_error(line) else "info"
            ),
        )
        self._repo.add_attempt(
            job.id,
            Attempt(
                attempt_no=attempt_no,
                stage=AttemptStage.VALIDATE,
                status=outcome.status,
                exit_code=outcome.exit_code,
                log=outcome.log or outcome.skipped_reason,
                notes=outcome.skipped_reason,
            ),
        )
        self._repo.update_job(
            job.id,
            validation_status=outcome.status,
            validation_exit_code=outcome.exit_code,
            validation_log=outcome.log or outcome.skipped_reason,
        )
        self._bus.publish(
            job.id,
            "validation",
            f"install {outcome.status.value.lower()}",
            level="success" if outcome.passed else "warn",
            status=outcome.status.value,
            exit_code=outcome.exit_code,
        )
        return outcome

    def _record_correction(
        self, job_id: str, attempt_no: int, failure, decision
    ) -> None:
        self._repo.add_attempt(
            job_id,
            Attempt(
                attempt_no=attempt_no,
                stage=AttemptStage.SELF_CORRECT,
                status=ValidationStatus.FAILED,
                log=failure.excerpt,
                traceback=failure.excerpt if failure.error_type else None,
                target_file=failure.target_file,
                notes=decision.note,
            ),
        )
        self._bus.publish(
            job_id,
            "attempt",
            decision.note,
            level="warn",
            attempt_no=attempt_no,
            target_file=failure.target_file,
            error_type=failure.error_type,
        )

    # -- finding reconciliation -------------------------------------------------

    def _reconcile_findings(
        self,
        job_id: str,
        analysis: AnalysisResult,
        transform: TransformResult | None,
        stop_reason: StopReason | None,
    ) -> int:
        """Set each finding's final disposition. Nothing claims an unmade fix."""
        job = self._repo.get_job(job_id, owner_id=ANY_OWNER)
        if job is None or transform is None:  # pragma: no cover - defensive
            return 0

        fixed_pairs = {(a.rule_id, a.file_path) for a in transform.applied}
        rules_by_id = {rule.id: rule for rule in self._registry}
        needs_review = 0

        for finding in job.findings:
            rule = rules_by_id.get(finding.kb_rule_id or "")
            key = (finding.kb_rule_id, finding.file_path)

            if finding.status is FindingStatus.FLAGGED:
                continue
            # always_review beats a successful edit: some rewrites simply cannot
            # be proven by an install.
            if rule is not None and rule.always_review:
                self._set_status(
                    finding,
                    FindingStatus.NEEDS_REVIEW,
                    finding.review_reason
                    or "Not provable by a module install; needs a human.",
                )
                needs_review += 1
                continue
            if key in fixed_pairs:
                self._set_status(finding, FindingStatus.AUTO_FIXED, None)
                continue

            reason = "No deterministic fix exists; this needs judgement."
            if rule is not None and rule.is_mechanical:
                reason = (
                    "The deterministic fix declined this occurrence rather than "
                    "risk an unfaithful edit."
                )
            if stop_reason is not None:
                reason += f" Self-correction stopped: {stop_reason.value}."
            self._set_status(finding, FindingStatus.NEEDS_REVIEW, reason)
            needs_review += 1

        return needs_review

    def _set_status(
        self, finding: Finding, status: FindingStatus, reason: str | None
    ) -> None:
        self._repo.set_finding_status(finding.id, status, review_reason=reason)

    # -- module tree helpers ----------------------------------------------------

    @staticmethod
    def _module_files(module_root: Path) -> list[str]:
        return sorted(
            path.relative_to(module_root).as_posix()
            for path in module_root.rglob("*")
            if path.is_file()
        )

    @staticmethod
    def _read_module_file(module_root: Path, rel_path: str) -> str | None:
        target = module_root / rel_path
        try:
            return target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None


def _looks_like_error(line: str) -> bool:
    """Colour install output so a failure is obvious in the live terminal."""
    lowered = line.lower()
    return any(
        marker in lowered
        for marker in ("error", "traceback", "critical", "exception", "failed")
    )


def run_job(
    job_id: str,
    *,
    repo: JobRepository,
    store: ArtifactStore,
    settings: Settings | None = None,
    registry: RuleRegistry | None = None,
    event_bus: EventBus | None = None,
    validator: SandboxValidator | None = None,
) -> JobOutcome:
    """Run one job to completion. Convenience wrapper around :class:`Orchestrator`."""
    return Orchestrator(
        repo,
        store,
        settings=settings,
        registry=registry,
        event_bus=event_bus,
        validator=validator,
    ).run(job_id)
