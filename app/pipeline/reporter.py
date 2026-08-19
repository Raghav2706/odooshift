"""REPORTING stage: diffs, the markdown report, and the packaged module.

The report is the deliverable a reviewer actually reads, so it is written to be
checkable rather than reassuring: every change carries its rationale and the
sha256 of the file before and after, and an unverified result says so at the top
instead of in a footnote.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.models import (
    Attempt,
    Change,
    ChangeSource,
    Finding,
    FindingStatus,
    Job,
    ValidationStatus,
)
from app.packaging import zip_directory
from app.storage import (
    MIGRATED_DIR,
    MIGRATED_ZIP_FILENAME,
    ORIGINAL_DIR,
    REPORT_FILENAME,
    ArtifactStore,
)

#: Diffs longer than this are truncated in the markdown; the zip has the truth.
MAX_DIFF_LINES = 400


@dataclass
class FileDiff:
    """A per-file unified diff plus the audit rows that explain it."""

    file_path: str
    unified: str
    added: int
    removed: int
    changes: list[Change] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    truncated: bool = False

    @property
    def needs_review(self) -> bool:
        """Whether any finding on this file still needs a human."""
        return any(f.status is FindingStatus.NEEDS_REVIEW for f in self.findings)

    @property
    def rule_count(self) -> int:
        """Distinct rules that edited this file."""
        return len({c.kb_rule_id for c in self.changes if c.kb_rule_id})


def _read(store: ArtifactStore, job: Job, tree: str, rel_path: str) -> str | None:
    full = f"{tree}/{job.module_name}/{rel_path}"
    if not store.exists(job.id, full):
        return None
    return store.read_text(job.id, full)


def build_file_diffs(store: ArtifactStore, job: Job) -> list[FileDiff]:
    """Build a unified diff for every file the pipeline touched.

    Driven by the ``Change`` rows rather than by comparing trees, so the report
    can only ever describe edits the pipeline actually recorded -- a file that
    differs with no audit row would be a bug, and this makes that visible.
    """
    by_file: dict[str, list[Change]] = {}
    for change in job.changes:
        by_file.setdefault(change.file_path, []).append(change)

    findings_by_file: dict[str, list[Finding]] = {}
    for finding in job.findings:
        findings_by_file.setdefault(finding.file_path, []).append(finding)

    diffs: list[FileDiff] = []
    for rel_path in sorted(by_file):
        before = _read(store, job, ORIGINAL_DIR, rel_path) or ""
        after = _read(store, job, MIGRATED_DIR, rel_path) or ""
        lines = list(
            difflib.unified_diff(
                before.splitlines(),
                after.splitlines(),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
                lineterm="",
                n=3,
            )
        )
        truncated = len(lines) > MAX_DIFF_LINES
        if truncated:
            omitted = len(lines) - MAX_DIFF_LINES
            lines = lines[:MAX_DIFF_LINES] + [
                f"... {omitted} more diff lines omitted; see the downloaded zip ..."
            ]
        diffs.append(
            FileDiff(
                file_path=rel_path,
                unified="\n".join(lines),
                added=sum(
                    1 for line in lines if line.startswith("+") and not line.startswith("+++")
                ),
                removed=sum(
                    1 for line in lines if line.startswith("-") and not line.startswith("---")
                ),
                changes=sorted(by_file[rel_path], key=lambda c: (c.attempt_no, c.created_at)),
                findings=findings_by_file.get(rel_path, []),
                truncated=truncated,
            )
        )
    return diffs


def package_migrated_module(store: ArtifactStore, job: Job) -> bytes:
    """Zip the migrated tree, rooted at the module's technical name."""
    module_root = store.local_path(job.id, f"{MIGRATED_DIR}/{job.module_name}")
    return zip_directory(module_root, job.module_name)


# --- markdown ---------------------------------------------------------------------


def _verification_banner(job: Job) -> list[str]:
    """The first thing a reader sees: was this proven or not?"""
    if job.validation_status is ValidationStatus.PASSED:
        return [
            "> **Verified.** The migrated module was installed in a disposable "
            f"Odoo {job.target_version} container and the install exited 0.",
        ]
    if job.validation_status is ValidationStatus.FAILED:
        return [
            "> **Not verified — the install failed.** The diffs below are what the "
            "pipeline produced, but Odoo did not accept the result. Do not ship "
            "this without fixing the errors in the install log.",
        ]
    if job.validation_status is ValidationStatus.SKIPPED:
        return [
            "> **Unverified.** The module was never installed, so nothing here is "
            "proven. This is not a pass.",
        ]
    return ["> **Unverified.** Validation did not run."]


def _hop_route(job: Job) -> str:
    if not job.hop_plan:
        return f"{job.source_version} -> {job.target_version}"
    hops = [h for h in job.hop_plan.split(",") if h]
    versions = [job.source_version] + [h.split(">")[1] for h in hops]
    return " -> ".join(versions)


def _attempts_table(attempts: list[Attempt]) -> list[str]:
    if not attempts:
        return ["No install attempt was made."]
    rows = [
        "| Attempt | Stage | Result | Exit code | File blamed |",
        "|---|---|---|---|---|",
    ]
    for attempt in sorted(attempts, key=lambda a: a.attempt_no):
        exit_code = "—" if attempt.exit_code is None else str(attempt.exit_code)
        rows.append(
            f"| {attempt.attempt_no + 1} | {attempt.stage.value} | "
            f"**{attempt.status.value}** | `{exit_code}` | "
            f"{f'`{attempt.target_file}`' if attempt.target_file else '—'} |"
        )
    return rows


def _language_for(path: str) -> str:
    if path.endswith(".py"):
        return "python"
    if path.endswith(".xml"):
        return "xml"
    if path.endswith(".js"):
        return "javascript"
    return ""


def render_report(job: Job, diffs: list[FileDiff]) -> str:
    """Render the migration report as markdown."""
    auto_fixed = [f for f in job.findings if f.status is FindingStatus.AUTO_FIXED]
    needs_review = [f for f in job.findings if f.status is FindingStatus.NEEDS_REVIEW]
    flagged = [f for f in job.findings if f.status is FindingStatus.FLAGGED]
    rule_changes = [c for c in job.changes if c.source is ChangeSource.RULE]
    ai_changes = [c for c in job.changes if c.source is ChangeSource.AI]

    out: list[str] = []
    out.append(f"# Migration report — {job.module_name}")
    out.append("")
    out.append(f"**Odoo {_hop_route(job)}**")
    out.append("")
    out.extend(_verification_banner(job))
    out.append("")

    # -- summary
    out.append("## Summary")
    out.append("")
    out.append("| | |")
    out.append("|---|---|")
    out.append(f"| Module | `{job.module_name}` |")
    out.append(f"| Route | {_hop_route(job)} |")
    out.append(f"| Findings | {len(job.findings)} |")
    out.append(f"| Auto-fixed | {len(auto_fixed)} |")
    out.append(f"| Needs review | {len(needs_review)} |")
    if flagged:
        out.append(f"| Flagged (information only) | {len(flagged)} |")
    out.append(f"| Files changed | {len(diffs)} |")
    out.append(
        f"| Audited changes | {len(job.changes)} "
        f"({len(rule_changes)} by rule, {len(ai_changes)} by AI) |"
    )
    out.append(f"| Validation | **{job.validation_status.value}** |")
    if job.retry_count:
        out.append(f"| Self-correction rounds | {job.retry_count} |")
    if job.ai_calls:
        out.append(
            f"| AI usage | {job.ai_calls} call(s), "
            f"{job.input_tokens} in / {job.output_tokens} out, "
            f"{job.ai_cache_hits} cache hit(s) |"
        )
    if ai_changes and job.ai_model:
        # Name the model, not just "AI": whoever audits this later needs to know
        # which one, since a different model is a different set of mistakes.
        provider = job.ai_provider or "unknown provider"
        out.append(f"| AI model | `{provider}` / `{job.ai_model}` |")
    out.append("")

    # -- verification detail
    out.append("## Verification")
    out.append("")
    if job.validation_status is ValidationStatus.SKIPPED:
        out.append(
            "The sandbox did not run, so the result is **unverified**. The most "
            "common causes are no reachable Docker daemon and a target version "
            "with no published Odoo image."
        )
    else:
        out.append("The migrated module was installed with:")
        out.append("")
        out.append("```")
        out.append(
            f"odoo --init {job.module_name} --database scratch_<job> "
            "--stop-after-init --no-http --without-demo=all"
        )
        out.append("```")
        out.append("")
        out.append("Exit code 0 is the only result treated as a pass.")
    out.append("")
    out.extend(_attempts_table(list(job.attempts)))
    out.append("")

    # -- needs review, before the diffs: it is the part that needs a human
    if needs_review:
        out.append("## Needs review")
        out.append("")
        out.append(
            "These were not fixed automatically, or were fixed in a way an "
            "install cannot prove. Each needs a human."
        )
        out.append("")
        for finding in sorted(needs_review, key=lambda f: (f.file_path, f.line_start or 0)):
            location = f"`{finding.file_path}`"
            if finding.line_start:
                location += f" line {finding.line_start}"
            out.append(f"### {location}")
            out.append("")
            out.append(f"{finding.message}")
            if finding.review_reason:
                out.append("")
                out.append(f"*Why:* {finding.review_reason}")
            if finding.kb_rule_id:
                out.append("")
                out.append(f"*Rule:* `{finding.kb_rule_id}` ({finding.confidence.value})")
            if finding.snippet:
                out.append("")
                out.append(f"```{_language_for(finding.file_path)}")
                out.append(finding.snippet.strip())
                out.append("```")
            out.append("")

    if flagged:
        out.append("## Flagged for information")
        out.append("")
        for finding in flagged:
            out.append(f"- `{finding.file_path}` — {finding.message}")
        out.append("")

    # -- changes
    out.append("## Changes")
    out.append("")
    if not diffs:
        out.append("No files were modified.")
        out.append("")
    for diff in diffs:
        out.append(f"### `{diff.file_path}`")
        out.append("")
        out.append(f"+{diff.added} / -{diff.removed} across {diff.rule_count} rule(s)")
        out.append("")
        for change in diff.changes:
            source = "AI" if change.source is ChangeSource.AI else "rule"
            rule = f" `{change.kb_rule_id}`" if change.kb_rule_id else ""
            out.append(f"- **[{source}]**{rule} {change.rationale}")
            out.append(
                f"  <br/>`{change.old_hash[:12]}` → `{change.new_hash[:12]}`"
                + (f" (attempt {change.attempt_no + 1})" if change.attempt_no else "")
            )
        out.append("")
        if diff.unified:
            out.append("```diff")
            out.append(diff.unified)
            out.append("```")
            out.append("")

    # -- install log last: it is long and only needed on failure
    if job.validation_log:
        out.append("## Install log")
        out.append("")
        out.append("```")
        out.append(job.validation_log.strip())
        out.append("```")
        out.append("")

    out.append("---")
    out.append("")
    generated = (job.finished_at or datetime.now(timezone.utc)).isoformat(
        timespec="seconds"
    )
    out.append(
        f"Generated by OdooShift for job `{job.id}` at {generated}. "
        "Every change above records the sha256 of the file before and after, so "
        "this report can be verified against the downloaded zip."
    )
    out.append("")
    return "\n".join(out)


def write_artifacts(store: ArtifactStore, job: Job) -> tuple[str, int]:
    """Write ``report.md`` and ``migrated.zip``; return the report and zip size."""
    diffs = build_file_diffs(store, job)
    report = render_report(job, diffs)
    store.write_text(job.id, REPORT_FILENAME, report)
    payload = package_migrated_module(store, job)
    store.write_bytes(job.id, MIGRATED_ZIP_FILENAME, payload)
    return report, len(payload)
