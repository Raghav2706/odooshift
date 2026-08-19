"""TRANSFORM stage: rules first, AI second.

Every finding with a deterministic fix is handled here, with no AI call. What is
left -- semantic rewrites, structural moves, JavaScript -- is queued for the AI
transformer (phase 4); until that exists the queue becomes needs-review, which is
honest rather than silently dropped.

The stage **re-detects** rather than trusting the analyzer's stored findings. That
is deliberate: after a self-correction round the file on disk has changed, so
line numbers and payloads from the original analysis would be stale. Re-detecting
against the current text is the only correct behaviour inside a retry loop.

Every edit produces one :class:`~app.models.Change` row carrying the sha256 of
the file before and after, so a reviewer can verify the report against the
shipped zip without trusting this code.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from app.kb.rules import AnalysisContext, FixResult, Rule, RuleRegistry, load_rules
from app.models import Change, ChangeSource, Detector, FindingStatus
from app.pipeline.analyzer import ModuleAnalyzer


def sha256_text(text: str) -> str:
    """Hex sha256 of ``text`` as UTF-8 -- the hash recorded on every Change."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class AppliedFix:
    """One rule successfully applied to one file."""

    rule_id: str
    file_path: str
    occurrences: int
    old_hash: str
    new_hash: str
    rationale: str


@dataclass
class PendingAiFix:
    """A finding a rule could not fix deterministically.

    Carries everything the AI transformer needs: the span, the rule's version
    context, and why the mechanical path declined.
    """

    rule_id: str
    file_path: str
    reason: str
    ai_context: str
    line_start: int | None = None
    line_end: int | None = None
    snippet: str | None = None


@dataclass
class TransformResult:
    """Everything the TRANSFORM stage produces."""

    applied: list[AppliedFix] = field(default_factory=list)
    pending_ai: list[PendingAiFix] = field(default_factory=list)
    #: Files whose text changed, for the reporter and the validator.
    modified_files: set[str] = field(default_factory=set)

    @property
    def change_count(self) -> int:
        """Number of audited edits made."""
        return len(self.applied)

    def rule_ids_applied_to(self, file_path: str) -> set[str]:
        """Rules that edited a given file."""
        return {a.rule_id for a in self.applied if a.file_path == file_path}

    def to_changes(self, *, attempt_no: int = 0) -> list[Change]:
        """Build the audit rows for persistence."""
        return [
            Change(
                file_path=fix.file_path,
                old_hash=fix.old_hash,
                new_hash=fix.new_hash,
                source=ChangeSource.RULE,
                kb_rule_id=fix.rule_id,
                rationale=fix.rationale,
                attempt_no=attempt_no,
            )
            for fix in self.applied
        ]


#: Which detector kinds a mechanical fix can operate on. A fix always receives
#: the file's *text*, whatever parser the rule's detector used to find the issue.
_TEXT_FIXABLE = frozenset(
    {Detector.AST, Detector.XML, Detector.MANIFEST, Detector.JS, Detector.CSV}
)


class ModuleTransformer:
    """Applies the knowledge base's deterministic fixes to a module tree."""

    def __init__(self, registry: RuleRegistry | None = None) -> None:
        self._registry = registry or load_rules()
        self._analyzer = ModuleAnalyzer(self._registry)

    def transform(
        self,
        module_root: Path,
        *,
        module_name: str,
        source_version: str,
        target_version: str,
        only_files: set[str] | None = None,
    ) -> TransformResult:
        """Rewrite ``module_root`` in place, returning the audit trail.

        ``only_files`` restricts the pass to specific module-relative paths,
        which is how the self-correction loop re-transforms just the file a
        traceback blamed.
        """
        analysis = self._analyzer.analyze(
            module_root,
            module_name=module_name,
            source_version=source_version,
            target_version=target_version,
        )
        context = AnalysisContext(
            module_name=module_name,
            source_version=source_version,
            target_version=target_version,
            hops=self._analyzer_hops(source_version, target_version),
            files=tuple(sorted({f.file_path for f in analysis.findings})),
            declared_models=analysis.declared_models,
        )

        result = TransformResult()

        # Group findings by file so each file is read and written once per rule.
        by_file: dict[str, list] = {}
        for finding in analysis.findings:
            if only_files is not None and finding.file_path not in only_files:
                continue
            by_file.setdefault(finding.file_path, []).append(finding)

        for file_path in sorted(by_file):
            self._transform_file(
                module_root, file_path, by_file[file_path], context, result
            )

        return result

    @staticmethod
    def _analyzer_hops(source: str, target: str) -> tuple[tuple[str, str], ...]:
        from app.config import plan_hops

        return plan_hops(source, target)

    def _transform_file(
        self,
        module_root: Path,
        file_path: str,
        findings: list,
        context: AnalysisContext,
        result: TransformResult,
    ) -> None:
        target = module_root / file_path
        if not target.is_file():
            return

        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return

        # One pass per rule that fired on this file, in registration order so the
        # sequence is deterministic and reproducible.
        rules_here = self._rules_for(findings)
        original = text

        for rule in rules_here:
            if rule.mechanical_fix is None:
                self._queue_for_ai(rule, file_path, findings, result)
                continue
            if rule.detector not in _TEXT_FIXABLE:  # pragma: no cover - defensive
                continue

            before = text
            try:
                outcome = rule.mechanical_fix(text, context)
            except Exception as exc:
                # A fix that crashes must not corrupt the file or sink the job.
                result.pending_ai.append(
                    PendingAiFix(
                        rule_id=rule.id,
                        file_path=file_path,
                        reason=(
                            f"the deterministic fix raised "
                            f"{type(exc).__name__}: {exc}"
                        ),
                        ai_context=rule.ai_context,
                    )
                )
                continue

            if not isinstance(outcome, FixResult):  # pragma: no cover - defensive
                continue

            if outcome.changed and outcome.text != before:
                text = outcome.text
                result.applied.append(
                    AppliedFix(
                        rule_id=rule.id,
                        file_path=file_path,
                        occurrences=outcome.applied,
                        old_hash=sha256_text(before),
                        new_hash=sha256_text(text),
                        rationale=self._rationale(rule, outcome),
                    )
                )

            # Anything the fix declined is reported, never silently dropped.
            for reason in outcome.declined:
                result.pending_ai.append(
                    PendingAiFix(
                        rule_id=rule.id,
                        file_path=file_path,
                        reason=reason,
                        ai_context=rule.ai_context,
                    )
                )

        if text != original:
            target.write_text(text, encoding="utf-8")
            result.modified_files.add(file_path)

    def _rules_for(self, findings: list) -> list[Rule]:
        """Distinct rules that fired, in registry order."""
        fired = {f.kb_rule_id for f in findings if f.kb_rule_id}
        return [rule for rule in self._registry if rule.id in fired]

    @staticmethod
    def _queue_for_ai(
        rule: Rule, file_path: str, findings: list, result: TransformResult
    ) -> None:
        for finding in findings:
            if finding.kb_rule_id != rule.id:
                continue
            result.pending_ai.append(
                PendingAiFix(
                    rule_id=rule.id,
                    file_path=file_path,
                    reason=finding.message,
                    ai_context=rule.ai_context,
                    line_start=finding.line_start,
                    line_end=finding.line_end,
                    snippet=finding.snippet,
                )
            )

    @staticmethod
    def _rationale(rule: Rule, outcome: FixResult) -> str:
        """One line explaining the edit, for the report."""
        plural = "" if outcome.applied == 1 else "s"
        return (
            f"{rule.pattern_description.rstrip('.')} "
            f"-- rewrote {outcome.applied} occurrence{plural} "
            f"({rule.id})."
        )


def transform_module(
    module_root: Path,
    *,
    module_name: str,
    source_version: str,
    target_version: str,
    only_files: set[str] | None = None,
    registry: RuleRegistry | None = None,
) -> TransformResult:
    """Convenience wrapper around :class:`ModuleTransformer`."""
    return ModuleTransformer(registry).transform(
        module_root,
        module_name=module_name,
        source_version=source_version,
        target_version=target_version,
        only_files=only_files,
    )


def finding_status_after(
    result: TransformResult, rule_id: str, file_path: str, *, always_review: bool
) -> FindingStatus:
    """Disposition of a finding once the transformer has run.

    ``always_review`` wins even over a successful edit: a rewrite the install
    sandbox cannot prove -- JavaScript, an ``@api.one`` contract change -- is
    reported as needing a human regardless of whether the text changed.
    """
    if always_review:
        return FindingStatus.NEEDS_REVIEW
    if rule_id in result.rule_ids_applied_to(file_path):
        return FindingStatus.AUTO_FIXED
    if any(
        p.rule_id == rule_id and p.file_path == file_path for p in result.pending_ai
    ):
        return FindingStatus.NEEDS_REVIEW
    return FindingStatus.PENDING
