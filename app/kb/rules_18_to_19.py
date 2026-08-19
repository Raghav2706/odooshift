"""Rules owned by the 18.0 â†’ 19.0 transition, plus the target-wide checks.

This module also carries the rules whose *content* depends on where the migration
lands rather than on a single hop: the manifest version string, removed manifest
keys, and the security-CSV sanity checks. They sweep from 14.0 so they run on every
migration and read the job's target version from the analysis context.
"""

from __future__ import annotations

import ast
import csv
import io
import re
from collections.abc import Iterable

from lxml import etree

from app.kb import detectors as d, fixes
from app.kb.rules import AnalysisContext, RawFinding, Rule, RuleScope, register
from app.models import Confidence, Detector

# --- manifest -------------------------------------------------------------------

_VERSION_RE = re.compile(r"^(?P<series>\d+\.\d+)\.(?P<rest>\d+\.\d+\.\d+)$")
#: Short form some modules use, e.g. "1.0.0" with no Odoo series prefix.
_SHORT_VERSION_RE = re.compile(r"^\d+\.\d+(\.\d+)?$")


def _detect_manifest_version(
    manifest: dict, _source: str, context: AnalysisContext
) -> Iterable[RawFinding]:
    raw = manifest.get("version")
    if not isinstance(raw, str) or not raw.strip():
        yield RawFinding(
            message=(
                "__manifest__.py has no version string; it should be "
                f"{context.target_version}.1.0.0."
            ),
            payload={"expected_series": context.target_version, "current": raw},
        )
        return

    current = raw.strip()
    match = _VERSION_RE.match(current)
    if match is None:
        # A bare "1.0.0" is legal but does not pin the Odoo series.
        if _SHORT_VERSION_RE.match(current):
            yield RawFinding(
                message=(
                    f"Version {current!r} does not name an Odoo series; prefix it "
                    f"with {context.target_version}."
                ),
                snippet=f'"version": "{current}"',
                payload={
                    "current": current,
                    "expected_series": context.target_version,
                    "suggested": f"{context.target_version}.{current}",
                },
            )
        else:
            yield RawFinding(
                message=f"Version {current!r} is not a recognised Odoo version string.",
                snippet=f'"version": "{current}"',
                payload={
                    "current": current,
                    "expected_series": context.target_version,
                },
            )
        return

    if match.group("series") == context.target_version:
        return
    yield RawFinding(
        message=(
            f"Version {current!r} targets Odoo {match.group('series')}, but this "
            f"migration lands on {context.target_version}."
        ),
        snippet=f'"version": "{current}"',
        payload={
            "current": current,
            "expected_series": context.target_version,
            "suggested": f"{context.target_version}.{match.group('rest')}",
        },
    )


register(
    Rule(
        id="manifest.version_series",
        mechanical_fix=fixes.fix_manifest_version,
        category="manifest_version",
        detector=Detector.MANIFEST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.HIGH,
        pattern_description="Manifest version string not matching the target series.",
        message="The manifest version string must name the target Odoo series.",
        detect=_detect_manifest_version,
        ai_context=(
            "An Odoo module version is `<series>.<major>.<minor>.<patch>`, e.g. "
            "'19.0.1.0.0'. Replace only the series prefix with the migration "
            "target and keep the module's own three-part version, so history is "
            "preserved. If the version has no series prefix, add one."
        ),
    )
)

#: Manifest keys removed from Odoo, mapped to what replaced them.
_REMOVED_MANIFEST_KEYS = {
    "active": "auto_install",
    "qweb": "the `assets` bundle mapping",
    "js": "the `assets` bundle mapping",
    "css": "the `assets` bundle mapping",
    "web": None,
    "certificate": None,
    "complexity": None,
    "init_xml": "`data`",
    "update_xml": "`data`",
    "demo_xml": "`demo`",
}


def _detect_removed_manifest_keys(
    manifest: dict, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for key in manifest:
        if key not in _REMOVED_MANIFEST_KEYS:
            continue
        replacement = _REMOVED_MANIFEST_KEYS[key]
        detail = f" Use {replacement}." if replacement else " It has no replacement."
        yield RawFinding(
            message=f"Manifest key {key!r} was removed from Odoo.{detail}",
            snippet=f'"{key}": ...',
            payload={"key": key, "replacement": replacement},
        )


register(
    Rule(
        id="manifest.removed_keys",
        mechanical_fix=fixes.fix_manifest_removed_keys,
        category="manifest_removed_key",
        detector=Detector.MANIFEST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.HIGH,
        pattern_description="Removed manifest keys (active, qweb, init_xml, ...).",
        message="The manifest declares a key Odoo no longer reads.",
        detect=_detect_removed_manifest_keys,
        ai_context=(
            "Remove the obsolete key. `active` became `auto_install`; `init_xml` "
            "and `update_xml` became `data`; `demo_xml` became `demo`; `qweb`, "
            "`js` and `css` became entries in the `assets` mapping. `web`, "
            "`certificate` and `complexity` are simply dropped. Where the key had "
            "a replacement carrying the same values, move the values rather than "
            "discarding them."
        ),
    )
)


def _detect_assets_bundle_shape(
    manifest: dict, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """The `assets` key must map bundle names to lists of path strings."""
    assets = manifest.get("assets")
    if assets is None:
        return
    if not isinstance(assets, dict):
        yield RawFinding(
            message="The `assets` manifest key must be a dict of bundle -> paths.",
            payload={"kind": type(assets).__name__},
        )
        return
    for bundle, entries in assets.items():
        if not isinstance(bundle, str) or "." not in bundle:
            yield RawFinding(
                message=(
                    f"Asset bundle name {bundle!r} is not of the form "
                    "'module.bundle_name'."
                ),
                payload={"bundle": bundle},
            )
        if not isinstance(entries, (list, tuple)):
            yield RawFinding(
                message=f"Asset bundle {bundle!r} must map to a list of paths.",
                payload={"bundle": bundle, "kind": type(entries).__name__},
            )


register(
    Rule(
        id="manifest.assets_bundle_shape",
        category="assets",
        detector=Detector.MANIFEST,
        scope=RuleScope.SWEEP,
        applies_from="15.0",
        confidence=Confidence.MEDIUM,
        pattern_description="Malformed `assets` manifest mapping.",
        message="The `assets` manifest key is not shaped as bundle -> list of paths.",
        detect=_detect_assets_bundle_shape,
        ai_context=(
            "The `assets` manifest key maps a bundle name such as "
            "'web.assets_backend' to a list of file paths, each beginning with the "
            "module's technical name. Fix the shape without inventing paths: if a "
            "value is a bare string, wrap it in a list."
        ),
    )
)


# --- security CSV ---------------------------------------------------------------

_ACCESS_COLUMNS = (
    "id",
    "name",
    "model_id:id",
    "group_id:id",
    "perm_read",
    "perm_write",
    "perm_create",
    "perm_unlink",
)


def _model_external_id(model_name: str) -> str:
    """`sale.discount.approval` -> `model_sale_discount_approval`."""
    return "model_" + model_name.replace(".", "_")


def _detect_access_csv_problems(
    text: str, _source: str, context: AnalysisContext
) -> Iterable[RawFinding]:
    """Column-shape and dangling-model checks on ir.model.access.csv."""
    try:
        reader = csv.reader(io.StringIO(text))
        rows = [row for row in reader if any(cell.strip() for cell in row)]
    except csv.Error as exc:
        yield RawFinding(message=f"Security CSV could not be parsed: {exc}")
        return
    if not rows:
        yield RawFinding(message="Security CSV is empty.")
        return

    header = [cell.strip() for cell in rows[0]]
    missing = [column for column in _ACCESS_COLUMNS if column not in header]
    if missing:
        yield RawFinding(
            line_start=1,
            line_end=1,
            message=(
                "Security CSV header is missing required column(s): "
                + ", ".join(missing)
            ),
            snippet=",".join(header),
            payload={"missing": missing, "header": header},
        )

    if "model_id:id" not in header:
        return
    model_column = header.index("model_id:id")
    known = {_model_external_id(name) for name in context.declared_models}

    for offset, row in enumerate(rows[1:], start=2):
        if len(row) != len(header):
            yield RawFinding(
                line_start=offset,
                line_end=offset,
                message=(
                    f"Row {offset} has {len(row)} cells but the header declares "
                    f"{len(header)}."
                ),
                snippet=",".join(row)[:200],
                payload={"row": offset},
            )
            continue
        reference = row[model_column].strip()
        if not reference:
            yield RawFinding(
                line_start=offset,
                line_end=offset,
                message=f"Row {offset} has an empty model_id:id.",
                payload={"row": offset},
            )
            continue
        # Only judge unqualified references: `other_module.model_x` points
        # outside this module and cannot be checked from here.
        if "." in reference or not known:
            continue
        if reference not in known:
            yield RawFinding(
                line_start=offset,
                line_end=offset,
                message=(
                    f"Row {offset} references {reference!r}, which no model in "
                    "this module declares."
                ),
                snippet=",".join(row)[:200],
                payload={
                    "row": offset,
                    "reference": reference,
                    "declared": sorted(known),
                },
            )


register(
    Rule(
        id="csv.access_rules_sanity",
        category="security_csv",
        detector=Detector.CSV,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.REVIEW,
        pattern_description="ir.model.access.csv column shape and model references.",
        message="The security CSV has a shape or reference problem.",
        detect=_detect_access_csv_problems,
        always_review=True,
        ai_context=(
            "This rule reports only. A malformed access CSV fails the install with "
            "a confusing error, and a dangling `model_id:id` usually means the "
            "model was renamed or its file dropped from the manifest. Do not "
            "invent access rows or guess at a model name -- report what is wrong "
            "and let a human decide."
        ),
    )
)


# --- 19.0 -----------------------------------------------------------------------


def _detect_sql_constraints(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for class_node, assignment in d.iter_class_assignments(tree, "_sql_constraints"):
        start, end = d.node_span(assignment)
        yield RawFinding(
            line_start=start,
            line_end=end,
            message=(
                f"{class_node.name} declares _sql_constraints; Odoo 19 introduced a "
                "declarative constraint API."
            ),
            snippet=d.source_segment(source, assignment),
            payload={"class": class_node.name},
        )


register(
    Rule(
        id="orm.sql_constraints_review",
        category="sql_constraints",
        detector=Detector.AST,
        scope=RuleScope.HOP,
        source_version="18.0",
        target_version="19.0",
        confidence=Confidence.REVIEW,
        pattern_description="_sql_constraints list on a model.",
        message=(
            "Odoo 19 added a declarative constraint API; verify _sql_constraints "
            "still behaves as intended."
        ),
        detect=_detect_sql_constraints,
        always_review=True,
        ai_context=(
            "Odoo 19 introduced declarative model constraints alongside the "
            "long-standing `_sql_constraints` list of (name, definition, message) "
            "tuples. The old form is still read, so this is a review item rather "
            "than a break: report the constraints found and note that they can be "
            "migrated to the new API, but do not rewrite them speculatively -- a "
            "wrong constraint definition either fails to apply or silently stops "
            "enforcing a data invariant."
        ),
    )
)



def _detect_group_expand(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """Every ``<group>`` carrying the ``expand`` attribute."""
    for element in d.iter_tagged(root, "group"):
        if element.get("expand") is None:
            continue
        yield RawFinding(
            line_start=d.line_of(element),
            line_end=d.line_of(element),
            message=(
                "The 'expand' attribute on <group> is rejected by Odoo 19's view "
                "schema and fails the install."
            ),
            snippet=d.element_snippet(element),
            payload={
                "expand": element.get("expand"),
                "in_view_arch": d.in_view_arch(element),
            },
        )


register(
    Rule(
        id="xml.search_group_by_unwrap",
        mechanical_fix=fixes.fix_search_group_by_unwrap,
        category="view_arch",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="19.0",
        confidence=Confidence.HIGH,
        pattern_description="<group expand=\"...\"> in a view arch.",
        message=(
            "Odoo 19 removed the 'expand' attribute from <group>; the view is "
            "refused by RelaxNG validation."
        ),
        detect=_detect_group_expand,
        ai_context=(
            "Odoo 19's view schema no longer allows the `expand` attribute on a "
            "`<group>` element. Its validator reports `Invalid attribute expand "
            "for element group` and rejects the entire view, which aborts module "
            "installation. Remove the attribute and change nothing else: it only "
            "set whether a search view's Group By panel started expanded, so "
            "dropping it costs a presentation default and no behaviour. Keep "
            "`string`, `name` and every child filter exactly as they are."
        ),
    )
)
