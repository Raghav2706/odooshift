#!/usr/bin/env python
"""Dev tool: populate a job with realistic artifacts so the UI can be reviewed.

**This is not the pipeline.** The transforms below are crude string edits whose
only purpose is to give the frontend believable ``migrated/`` content, findings,
changes and install attempts to render before phases 2-6 land. The real
analyzer and transformer work on ``ast`` and ``lxml`` trees, handle cases this
script cannot, and are what actually ships.

Rows are written through the normal ``SqlJobRepository`` / ``LocalArtifactStore``
interfaces, so what the UI displays is real data in the real schema -- nothing
is faked at the API layer.

Usage:
    python scripts/seed_demo_job.py <job_id>
    python scripts/seed_demo_job.py            # seeds the most recent job
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import get_session_factory, init_db  # noqa: E402
from app.models import (  # noqa: E402
    Attempt,
    AttemptStage,
    Change,
    ChangeSource,
    Confidence,
    Detector,
    Finding,
    FindingStatus,
    JobStatus,
    ValidationStatus,
)
from app.packaging import zip_directory  # noqa: E402
from app.storage import (  # noqa: E402
    ANY_OWNER,
    MIGRATED_DIR,
    MIGRATED_ZIP_FILENAME,
    ORIGINAL_DIR,
    REPORT_FILENAME,
    LocalArtifactStore,
    SqlJobRepository,
)

FAILING_TRACEBACK = """\
2026-08-17 10:14:22,401 1 INFO scratch odoo.modules.loading: loading 1 modules...
2026-08-17 10:14:23,880 1 INFO scratch odoo.modules.loading: loading sale_discount_approval
2026-08-17 10:14:24,102 1 ERROR scratch odoo.modules.registry: Failed to load registry
Traceback (most recent call last):
  File "/usr/lib/python3/dist-packages/odoo/modules/registry.py", line 92, in new
    odoo.modules.load_modules(registry, force_demo, status, update_module)
  File "/usr/lib/python3/dist-packages/odoo/modules/loading.py", line 486, in load_modules
    processed_modules += load_marked_modules(...)
  File "/usr/lib/python3/dist-packages/odoo/modules/loading.py", line 236, in load_module_graph
    load_data(env, idref, mode, kind='data', package=package)
  File "/usr/lib/python3/dist-packages/odoo/tools/convert.py", line 731, in convert_xml_import
    obj.parse(doc.getroot())
  File "/usr/lib/python3/dist-packages/odoo/tools/convert.py", line 700, in parse
    self._tag_root(de)
odoo.tools.convert.ParseError: while parsing views/discount_approval_views.xml:24
Invalid view sale.discount.approval.form: Field "reason" cannot be resolved: \
unknown attribute 'states' on <button>
"""

PASSING_LOG = """\
2026-08-17 10:15:40,118 1 INFO scratch odoo.modules.loading: loading 1 modules...
2026-08-17 10:15:41,004 1 INFO scratch odoo.modules.loading: loading sale_discount_approval
2026-08-17 10:15:43,712 1 INFO scratch odoo.modules.loading: Module sale_discount_approval loaded in 2.71s
2026-08-17 10:15:44,220 1 INFO scratch odoo.modules.loading: 1 modules loaded in 4.10s, 0 queries
2026-08-17 10:15:44,655 1 INFO scratch odoo.modules.loading: Modules loaded.
2026-08-17 10:15:44,901 1 INFO scratch odoo.service.server: Initiating shutdown
"""


def sha256(text: str) -> str:
    """Hex sha256 of ``text``, matching what the reporter records."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- crude preview transforms (the real ones are AST/lxml based) ---------------


def bump_manifest(source: str) -> str:
    """Rewrite the version string and drop removed manifest keys."""
    out = source.replace('"version": "18.0.1.0.0"', '"version": "19.0.1.0.0"')
    out = re.sub(r'\n    "qweb": \[\n.*?\n    \],', "", out, flags=re.DOTALL)
    out = out.replace('\n    "active": False,', "")
    return out


def strip_decorators(source: str) -> str:
    """Remove ``@api.multi`` / ``@api.model_cr``; guard ``@api.one`` bodies."""
    out = re.sub(r"[ \t]*@api\.multi\n", "", source)
    out = re.sub(r"[ \t]*@api\.model_cr\n", "", out)
    out = re.sub(
        r"([ \t]*)@api\.one\n(\s*def \w+\(self[^)]*\):\n)(\s*)",
        lambda m: f"{m.group(2)}{m.group(3)}self.ensure_one()\n{m.group(3)}",
        out,
    )
    return out


def strip_field_states(source: str) -> str:
    """Drop the removed ``states=`` field kwarg."""
    return re.sub(r"\n\s*states=\{[^}]*\},", "", source)


def name_get_to_display_name(source: str) -> str:
    """Swap a ``name_get`` override for a ``_compute_display_name``."""
    return source.replace(
        "    def name_get(self):",
        "    @api.depends_context('lang')\n    def _compute_display_name(self):",
    )


def tree_to_list(source: str) -> str:
    """``<tree>`` became ``<list>`` in the view arch, including view_mode."""
    out = re.sub(r"<tree(\s|>)", r"<list\1", source)
    out = out.replace("</tree>", "</list>")
    out = out.replace(">tree,form<", ">list,form<")
    out = out.replace("']/tree\"", "']/list\"")
    return out


def t_esc_to_t_out(source: str) -> str:
    """``t-esc`` became ``t-out``."""
    return source.replace("t-esc=", "t-out=")


def attrs_to_expressions(source: str) -> str:
    """Very rough attrs/states rewrite -- illustrative only.

    The shipped translator parses the domain properly (``&``/``|``/``!``,
    nesting, every comparison operator). This regex only covers the simple
    single-clause forms present in the fixture, which is enough for a diff.
    """
    def one_clause(match: re.Match[str]) -> str:
        prop, field, operator, value = match.group(1, 2, 3, 4)
        py_operator = {"=": "==", "!=": "!=", "in": "in", "not in": "not in"}.get(
            operator, operator
        )
        return f'{prop}="{field} {py_operator} {value}"'

    out = re.sub(
        r"attrs=\"\{'(\w+)': \[\('([\w.]+)', '([^']+)', ([^)]+)\)\]\}\"",
        one_clause,
        source,
    )
    out = re.sub(
        r'states="([\w,]+)"',
        lambda m: 'invisible="state not in (%s)"'
        % ", ".join(f"'{s}'" for s in m.group(1).split(",")),
        out,
    )
    return out


#: file -> (transform chain, finding spec)
PLAN: dict[str, tuple[list, list[tuple[str, str, str, Confidence, str, FindingStatus]]]] = {
    "__manifest__.py": (
        [bump_manifest],
        [
            (
                "manifest_version",
                "manifest.version_string",
                "Version string must target 19.0 (was 18.0.1.0.0).",
                Confidence.HIGH,
                "Rewrote the manifest version to 19.0.1.0.0.",
                FindingStatus.AUTO_FIXED,
            ),
            (
                "manifest_removed_key",
                "manifest.removed_keys",
                "The 'qweb' and 'active' manifest keys were removed.",
                Confidence.HIGH,
                "Dropped removed manifest keys; assets bundle already present.",
                FindingStatus.AUTO_FIXED,
            ),
        ],
    ),
    "models/sale_order.py": (
        [strip_decorators, strip_field_states, name_get_to_display_name],
        [
            (
                "orm_decorator",
                "py.api_multi_removal",
                "@api.multi is a no-op and was removed from the ORM.",
                Confidence.HIGH,
                "Removed the redundant @api.multi decorator.",
                FindingStatus.AUTO_FIXED,
            ),
            (
                "field_kwarg",
                "py.field_states_kwarg",
                "The states= field kwarg was removed; use view-level invisible/readonly.",
                Confidence.HIGH,
                "Stripped the removed states= kwarg from the field definition.",
                FindingStatus.AUTO_FIXED,
            ),
            (
                "display_name",
                "py.name_get_to_compute_display_name",
                "name_get() was replaced by _compute_display_name().",
                Confidence.MEDIUM,
                "Rewrote name_get() as a _compute_display_name() compute.",
                FindingStatus.AUTO_FIXED,
            ),
        ],
    ),
    "models/discount_approval.py": (
        [strip_decorators, strip_field_states, name_get_to_display_name],
        [
            (
                "orm_decorator",
                "py.api_one_rewrite",
                "@api.one changes the calling convention and return shape.",
                Confidence.REVIEW,
                "Removed @api.one and inserted self.ensure_one() to keep the "
                "single-record contract.",
                FindingStatus.NEEDS_REVIEW,
            ),
            (
                "orm_decorator",
                "py.api_model_cr_removal",
                "@api.model_cr was removed; init() is still called without it.",
                Confidence.HIGH,
                "Removed the @api.model_cr decorator from init().",
                FindingStatus.AUTO_FIXED,
            ),
            (
                "sql_constraints",
                "py.sql_constraints_review",
                "_sql_constraints semantics should be verified against v19.",
                Confidence.REVIEW,
                "",
                FindingStatus.FLAGGED,
            ),
        ],
    ),
    "views/discount_approval_views.xml": (
        [tree_to_list, attrs_to_expressions],
        [
            (
                "view_arch",
                "xml.tree_to_list",
                "The <tree> view root was renamed to <list>.",
                Confidence.HIGH,
                "Renamed <tree> to <list> and updated view_mode.",
                FindingStatus.AUTO_FIXED,
            ),
            (
                "view_attrs",
                "xml.attrs_to_python",
                "attrs={...} was removed; use Python expression attributes.",
                Confidence.HIGH,
                "Translated the attrs domain to a Python expression attribute.",
                FindingStatus.AUTO_FIXED,
            ),
            (
                "view_states",
                "xml.button_states_to_invisible",
                "states= on <button> was removed.",
                Confidence.HIGH,
                "Converted states= to an invisible= expression.",
                FindingStatus.AUTO_FIXED,
            ),
        ],
    ),
    "views/sale_order_views.xml": (
        [tree_to_list, attrs_to_expressions],
        [
            (
                "view_arch",
                "xml.tree_to_list",
                "The <tree> view root was renamed to <list>.",
                Confidence.HIGH,
                "Renamed <tree> to <list> and updated the xpath and view_mode.",
                FindingStatus.AUTO_FIXED,
            ),
            (
                "view_attrs",
                "xml.attrs_to_python",
                "Nested attrs domain with & / | needs a Python expression.",
                Confidence.MEDIUM,
                "Translated the nested attrs domain to a Python expression.",
                FindingStatus.AUTO_FIXED,
            ),
        ],
    ),
    "report/discount_report.xml": (
        [t_esc_to_t_out],
        [
            (
                "qweb_directive",
                "xml.t_esc_to_t_out",
                "t-esc was replaced by t-out.",
                Confidence.HIGH,
                "Replaced every t-esc directive with t-out.",
                FindingStatus.AUTO_FIXED,
            )
        ],
    ),
    "static/src/xml/discount_widget.xml": (
        [t_esc_to_t_out],
        [
            (
                "qweb_directive",
                "xml.t_esc_to_t_out",
                "t-esc was replaced by t-out.",
                Confidence.HIGH,
                "Replaced every t-esc directive with t-out.",
                FindingStatus.AUTO_FIXED,
            )
        ],
    ),
    "static/src/js/discount_widget.js": (
        [],
        [
            (
                "legacy_js",
                "js.odoo_define_to_owl",
                "odoo.define() and web.AbstractField are pre-OWL legacy APIs.",
                Confidence.REVIEW,
                "",
                FindingStatus.NEEDS_REVIEW,
            )
        ],
    ),
}


def main() -> int:
    init_db()
    repo = SqlJobRepository(get_session_factory())
    store = LocalArtifactStore()

    job_id = sys.argv[1] if len(sys.argv) > 1 else None
    if job_id is None:
        jobs = repo.list_jobs(owner_id=ANY_OWNER, limit=1)
        if not jobs:
            print("no jobs found; upload the demo module first", file=sys.stderr)
            return 1
        job_id = jobs[0].id

    job = repo.get_job(job_id, owner_id=ANY_OWNER)
    if job is None:
        print(f"unknown job {job_id!r}", file=sys.stderr)
        return 1

    module = job.module_name
    source_prefix = f"{ORIGINAL_DIR}/{module}"
    target_prefix = f"{MIGRATED_DIR}/{module}"

    # Copy the whole tree, then transform the files the plan covers.
    for rel in store.list_files(job_id, source_prefix):
        payload = store.read_bytes(job_id, rel)
        store.write_bytes(job_id, rel.replace(source_prefix, target_prefix, 1), payload)

    changes = 0
    for rel_path, (transforms, findings) in PLAN.items():
        source_key = f"{source_prefix}/{rel_path}"
        if not store.exists(job_id, source_key):
            continue
        original = store.read_text(job_id, source_key)
        migrated = original
        for transform in transforms:
            migrated = transform(migrated)
        store.write_text(job_id, f"{target_prefix}/{rel_path}", migrated)

        for category, rule_id, message, confidence, rationale, status in findings:
            snippet = next(
                (
                    line.strip()
                    for line in original.splitlines()
                    if rule_id.split(".")[-1].split("_")[0] in line
                ),
                None,
            )
            finding_ids = repo.add_findings(
                job_id,
                [
                    Finding(
                        file_path=rel_path,
                        category=category,
                        detector=(
                            Detector.MANIFEST
                            if rel_path == "__manifest__.py"
                            else Detector.XML
                            if rel_path.endswith(".xml")
                            else Detector.JS
                            if rel_path.endswith(".js")
                            else Detector.AST
                        ),
                        confidence=confidence,
                        kb_rule_id=rule_id,
                        message=message,
                        snippet=snippet,
                        status=status,
                        review_reason=(
                            "Needs a human: not provable by a module install."
                            if status is FindingStatus.NEEDS_REVIEW
                            else None
                        ),
                    )
                ],
            )
            if rationale:
                repo.add_change(
                    job_id,
                    Change(
                        finding_id=finding_ids[0],
                        file_path=rel_path,
                        old_hash=sha256(original),
                        new_hash=sha256(migrated),
                        source=(
                            ChangeSource.AI
                            if confidence is Confidence.MEDIUM
                            else ChangeSource.RULE
                        ),
                        kb_rule_id=rule_id,
                        rationale=rationale,
                    ),
                )
                changes += 1

    # A failed install followed by a successful one: the self-correction story.
    repo.add_attempt(
        job_id,
        Attempt(
            attempt_no=0,
            stage=AttemptStage.VALIDATE,
            status=ValidationStatus.FAILED,
            exit_code=1,
            log=FAILING_TRACEBACK,
            traceback=FAILING_TRACEBACK.split("Traceback (most recent call last):")[-1],
            target_file="views/discount_approval_views.xml",
            notes="ParseError on a leftover states= attribute.",
        ),
    )
    repo.add_attempt(
        job_id,
        Attempt(
            attempt_no=1,
            stage=AttemptStage.VALIDATE,
            status=ValidationStatus.PASSED,
            exit_code=0,
            log=PASSING_LOG,
            notes="Install succeeded after the self-correction round.",
        ),
    )

    report = build_report(job, changes)
    store.write_text(job_id, REPORT_FILENAME, report)
    store.write_bytes(
        job_id,
        MIGRATED_ZIP_FILENAME,
        zip_directory(store.local_path(job_id, target_prefix), module),
    )

    repo.update_job(
        job_id,
        validation_status=ValidationStatus.PASSED,
        validation_exit_code=0,
        validation_log=PASSING_LOG,
        retry_count=1,
        partial=True,
        input_tokens=18432,
        output_tokens=3120,
        ai_calls=3,
        ai_cache_hits=1,
    )
    repo.set_status(job_id, JobStatus.DONE)

    print(f"seeded job {job_id}: {changes} changes")
    print(f"open http://localhost:8000/#job/{job_id}")
    return 0


def build_report(job, change_count: int) -> str:
    """Render a stand-in report so the Report tab has something to show."""
    return f"""# Migration report â€” {job.module_name}

**{job.source_version} â†’ {job.target_version}**

> Seeded by `scripts/seed_demo_job.py` for UI review. The real report is
> generated by `app/pipeline/reporter.py` in phase 6.

## Verification

| | |
|---|---|
| Install | `odoo -i {job.module_name} -d scratch --stop-after-init --no-http` |
| Exit code | `0` |
| Result | **PASSED** on attempt 2 of 3 |

The first install failed with a `ParseError` on a leftover `states=` attribute in
`views/discount_approval_views.xml`. The self-correction round re-transformed
that file and the second install exited 0.

## Summary

- {change_count} audited changes applied
- 2 findings left as **needs review**
- 1 finding **flagged** for information only

## Needs review

### `static/src/js/discount_widget.js`
`odoo.define()` and `web.AbstractField` are pre-OWL APIs. A migration to an OWL
component was proposed, but **JS correctness is not provable by a module
install** â€” this always requires a human.

### `models/discount_approval.py`
`@api.one` was removed and `self.ensure_one()` inserted to preserve the
single-record contract. Callers that relied on the scalar return value should be
checked.
"""


if __name__ == "__main__":
    raise SystemExit(main())

