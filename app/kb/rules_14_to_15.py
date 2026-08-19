"""Rules owned by the 14.0 â†’ 15.0 transition.

This module also carries the **pre-14 removals**, as sweeps applying from 14.0.
Those APIs (``@api.one``, ``osv.osv``, ``openerp`` imports, ``_columns``) were
removed in Odoo 10â€“13, so a module declaring itself "14.0" that still uses them is
already broken. They live here because 14.0 is the oldest version this tool
accepts, and they must fire for *every* migration, not just a 14â†’15 one.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable

from lxml import etree

from app.kb import detectors as d, fixes
from app.kb.rules import AnalysisContext, RawFinding, Rule, RuleScope, register
from app.models import Confidence, Detector

# --- pre-14 ORM decorators ------------------------------------------------------

#: Removed in Odoo 13. A pure no-op: every method is already multi-record.
_MULTI = frozenset({"api.multi"})
#: Removed in Odoo 13. Changed the calling convention -- the decorated method
#: received a single record and returned a scalar.
_ONE = frozenset({"api.one"})
#: Removed in Odoo 13 along with the cursor-passing old API.
_MODEL_CR = frozenset({"api.model_cr", "api.model_cr_context"})
#: The full old-API signature family, removed in Odoo 10-13.
_OLD_SIGNATURES = frozenset(
    {
        "api.cr",
        "api.cr_context",
        "api.cr_uid",
        "api.cr_uid_context",
        "api.cr_uid_id",
        "api.cr_uid_id_context",
        "api.cr_uid_ids",
        "api.cr_uid_ids_context",
        "api.cr_uid_records",
        "api.v7",
        "api.v8",
    }
)


def _decorator_detector(names: frozenset[str]):
    """Build a detector that reports every occurrence of ``names``."""

    def detect(
        tree: ast.Module, source: str, _context: AnalysisContext
    ) -> Iterable[RawFinding]:
        for function, decorator, name in d.iter_decorated(tree, names):
            start, end = d.node_span(decorator)
            # ast gives the decorator *expression*, so the leading '@' is not
            # part of the segment. Put it back or the report reads oddly.
            segment = d.source_segment(source, decorator) or name
            yield RawFinding(
                line_start=start,
                line_end=end,
                message=f"@{name} on {function.name}() was removed from the ORM.",
                snippet=segment if segment.startswith("@") else f"@{segment}",
                payload={"decorator": name, "function": function.name},
            )

    return detect


register(
    Rule(
        id="legacy.api_multi_removed",
        mechanical_fix=fixes.fix_drop_api_multi,
        category="orm_decorator",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.HIGH,
        pattern_description="@api.multi decorator, removed in Odoo 13.",
        message="@api.multi was removed in Odoo 13 and is a no-op.",
        detect=_decorator_detector(_MULTI),
        ai_context=(
            "@api.multi was removed in Odoo 13. Every method already receives a "
            "recordset, so the decorator is a pure no-op: delete the decorator "
            "line and change nothing else."
        ),
    )
)

register(
    Rule(
        id="legacy.api_one_removed",
        mechanical_fix=fixes.fix_api_one,
        category="orm_decorator",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.REVIEW,
        pattern_description="@api.one decorator, removed in Odoo 13.",
        message=(
            "@api.one was removed in Odoo 13. It changed both the calling "
            "convention and the return shape, so callers may need updating."
        ),
        detect=_decorator_detector(_ONE),
        always_review=True,
        ai_context=(
            "@api.one was removed in Odoo 13. It made the method run once per "
            "record with `self` bound to a single record, and returned a scalar "
            "rather than a list. Remove the decorator and insert "
            "`self.ensure_one()` as the first statement so the single-record "
            "contract is preserved. Do not wrap the body in a `for` loop: that "
            "would change the return value. Flag that callers relying on the "
            "old scalar-per-record return need checking."
        ),
    )
)

register(
    Rule(
        id="legacy.api_model_cr_removed",
        mechanical_fix=fixes.fix_drop_api_model_cr,
        category="orm_decorator",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.HIGH,
        pattern_description="@api.model_cr / @api.model_cr_context, removed in Odoo 13.",
        message="@api.model_cr was removed in Odoo 13; init() is still called without it.",
        detect=_decorator_detector(_MODEL_CR),
        ai_context=(
            "@api.model_cr and @api.model_cr_context were removed in Odoo 13. "
            "The `init(self)` auto-init hook is still called by the registry "
            "without any decorator, so deleting the decorator line is sufficient."
        ),
    )
)

register(
    Rule(
        id="legacy.api_old_signature_removed",
        category="orm_decorator",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.REVIEW,
        pattern_description="Old-API cursor/uid decorators (@api.cr_uid_ids etc).",
        message=(
            "Old-API cursor decorators were removed. The method signature must be "
            "rewritten for the new API."
        ),
        detect=_decorator_detector(_OLD_SIGNATURES),
        always_review=True,
        ai_context=(
            "The @api.cr* / @api.v7 / @api.v8 decorator family was removed when "
            "the old API was dropped. These methods took explicit (cr, uid, ids, "
            "context) arguments. Rewrite the signature to the new API: `self` is "
            "the recordset, `self.env.cr` is the cursor, `self.env.user` the user "
            "and `self.env.context` the context. This changes the method's "
            "signature, so every caller must be checked."
        ),
    )
)


# --- pre-14 module and class layout ---------------------------------------------


def _detect_openerp_imports(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for statement in d.iter_imports_from(tree, "openerp"):
        start, end = d.node_span(statement)
        yield RawFinding(
            line_start=start,
            line_end=end,
            snippet=d.source_segment(source, statement),
        )


register(
    Rule(
        id="legacy.openerp_import",
        mechanical_fix=fixes.fix_openerp_import,
        category="module_rename",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.HIGH,
        pattern_description="Imports from the pre-10.0 `openerp` package.",
        message="The `openerp` package was renamed to `odoo` in Odoo 10.",
        detect=_detect_openerp_imports,
        ai_context=(
            "The top-level package was renamed from `openerp` to `odoo` in Odoo "
            "10. Rewrite the import, changing only the package root and leaving "
            "the imported names alone."
        ),
    )
)

#: Old-API model base classes, removed with the `osv` module.
_LEGACY_BASES = {
    "osv.osv": "models.Model",
    "osv.Model": "models.Model",
    "osv.osv_memory": "models.TransientModel",
    "osv.TransientModel": "models.TransientModel",
    "osv.AbstractModel": "models.AbstractModel",
    "orm.Model": "models.Model",
    "orm.TransientModel": "models.TransientModel",
    "orm.AbstractModel": "models.AbstractModel",
}


def _detect_legacy_base_class(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for class_node, base, name in d.iter_base_classes(tree):
        if name in _LEGACY_BASES:
            start, end = d.node_span(base)
            yield RawFinding(
                line_start=start or class_node.lineno,
                line_end=end or class_node.lineno,
                message=(
                    f"{class_node.name} inherits {name}, which was removed; "
                    f"use {_LEGACY_BASES[name]}."
                ),
                snippet=d.source_segment(source, base),
                payload={"old_base": name, "new_base": _LEGACY_BASES[name]},
            )


register(
    Rule(
        id="legacy.osv_base_class",
        category="model_base_class",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.REVIEW,
        pattern_description="Model inheriting osv.osv / orm.Model.",
        message="The `osv` and `orm` model base classes were removed.",
        detect=_detect_legacy_base_class,
        always_review=True,
        ai_context=(
            "The `osv` and `orm` modules were removed. Replace the base class "
            "with the `models` equivalent (osv.osv -> models.Model, "
            "osv.osv_memory -> models.TransientModel) and import `models` from "
            "`odoo`. Note that a class using an old base class usually also uses "
            "old-API method signatures, which need separate attention."
        ),
    )
)


def _class_dict_detector(attribute: str, replacement: str):
    def detect(
        tree: ast.Module, source: str, _context: AnalysisContext
    ) -> Iterable[RawFinding]:
        for class_node, assignment in d.iter_class_assignments(tree, attribute):
            start, end = d.node_span(assignment)
            yield RawFinding(
                line_start=start,
                line_end=end,
                message=(
                    f"{class_node.name} declares `{attribute}`, removed in Odoo "
                    f"10; use {replacement}."
                ),
                snippet=d.source_segment(source, assignment),
                payload={"attribute": attribute, "class": class_node.name},
            )

    return detect


register(
    Rule(
        id="legacy.columns_dict",
        category="field_declaration",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.REVIEW,
        pattern_description="Old-API `_columns = {...}` field declaration.",
        message="`_columns` was removed in Odoo 10; declare fields as class attributes.",
        detect=_class_dict_detector("_columns", "class-level `fields.*` attributes"),
        always_review=True,
        ai_context=(
            "`_columns = {'name': fields.char(...)}` was the pre-10.0 way to "
            "declare fields. Convert each entry to a class attribute using the "
            "new field classes, which are capitalised: fields.char -> "
            "fields.Char, fields.many2one -> fields.Many2one. The first "
            "positional argument of the old field constructors was the label, "
            "which becomes `string=`. This is a structural rewrite; preserve "
            "every keyword the old declaration set."
        ),
    )
)

register(
    Rule(
        id="legacy.defaults_dict",
        category="field_declaration",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.REVIEW,
        pattern_description="Old-API `_defaults = {...}`.",
        message="`_defaults` was removed in Odoo 10; use `default=` on each field.",
        detect=_class_dict_detector("_defaults", "`default=` on the field"),
        always_review=True,
        ai_context=(
            "`_defaults = {'field': value}` was removed in Odoo 10. Move each "
            "default onto its field declaration as `default=value`. A callable "
            "default that took (cr, uid, context) must be rewritten to take only "
            "`self`."
        ),
    )
)


def _detect_field_size_kwarg(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for call in d.iter_field_calls(tree):
        keyword = d.field_keyword(call, "size")
        if keyword is None:
            continue
        start, end = d.node_span(keyword.value)
        yield RawFinding(
            line_start=start or call.lineno,
            line_end=end or call.lineno,
            message=(
                f"{d.dotted_name(call.func)} passes the removed `size=` keyword."
            ),
            snippet=d.source_segment(source, call),
            payload={"keyword": "size"},
        )


register(
    Rule(
        id="legacy.field_size_kwarg",
        mechanical_fix=fixes.fix_field_size_kwarg,
        category="field_kwarg",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.HIGH,
        pattern_description="`size=` keyword on a field, removed with the old API.",
        message="The `size=` field keyword was removed; column width is not enforced.",
        detect=_detect_field_size_kwarg,
        ai_context=(
            "The `size=` keyword on Char fields was removed with the old API and "
            "is silently ignored. Delete the keyword argument, leaving every "
            "other argument untouched. If the length limit was load-bearing, it "
            "belongs in a Python constraint instead."
        ),
    )
)


def _detect_openerp_xml_root(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    if root.tag == "openerp":
        yield RawFinding(
            line_start=d.line_of(root),
            line_end=d.line_of(root),
            snippet=d.element_snippet(root),
            payload={"old_tag": "openerp", "new_tag": "odoo"},
        )


register(
    Rule(
        id="legacy.openerp_xml_root",
        mechanical_fix=fixes.fix_openerp_xml_root,
        category="data_file_root",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        confidence=Confidence.HIGH,
        pattern_description="`<openerp>` data-file root tag.",
        message="The `<openerp>` root tag was replaced by `<odoo>` in Odoo 10.",
        detect=_detect_openerp_xml_root,
        ai_context=(
            "Rename the `<openerp>` root element to `<odoo>`. The nested `<data>` "
            "wrapper is optional in modern Odoo but harmless; leave it in place "
            "unless it carries no attributes, in which case it may be unwrapped."
        ),
    )
)


# --- 15.0: QWeb output directives ----------------------------------------------
#
# Odoo 15 introduced `t-out` as the single output directive, removed `t-raw`, and
# deprecated `t-esc`. Both rewrites sweep forward from 15.0 rather than being
# gated on the 14->15 hop, because `t-out` is valid in every later version too --
# an 18->19 migration of a module still using `t-esc` must fix it.


def _qweb_attr_detector(attribute: str):
    def detect(
        root: etree._Element, _source: str, _context: AnalysisContext
    ) -> Iterable[RawFinding]:
        for element in d.iter_with_attribute(root, attribute):
            yield RawFinding(
                line_start=d.line_of(element),
                line_end=d.line_of(element),
                snippet=d.element_snippet(element),
                payload={
                    "attribute": attribute,
                    "expression": element.get(attribute),
                    "tag": element.tag,
                },
            )

    return detect


register(
    Rule(
        id="xml.t_esc_to_t_out",
        mechanical_fix=fixes.fix_t_esc_to_t_out,
        category="qweb_directive",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="15.0",
        confidence=Confidence.HIGH,
        pattern_description="`t-esc` QWeb output directive.",
        message="`t-esc` was superseded by `t-out` in Odoo 15.",
        detect=_qweb_attr_detector("t-esc"),
        ai_context=(
            "Odoo 15 introduced `t-out` as the single output directive and "
            "deprecated `t-esc`. `t-out` escapes plain strings exactly as `t-esc` "
            "did, so this is a direct attribute rename with no change to the "
            "expression or to any sibling attribute such as `t-options`."
        ),
    )
)

register(
    Rule(
        id="xml.t_raw_to_t_out",
        mechanical_fix=fixes.fix_t_raw_to_t_out,
        category="qweb_directive",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="15.0",
        confidence=Confidence.REVIEW,
        pattern_description="`t-raw` QWeb output directive, removed in Odoo 15.",
        message=(
            "`t-raw` was removed in Odoo 15. `t-out` escapes plain strings, so an "
            "unescaped value must now be wrapped in Markup."
        ),
        detect=_qweb_attr_detector("t-raw"),
        always_review=True,
        ai_context=(
            "`t-raw` was removed in Odoo 15 and rendered its value without "
            "escaping. `t-out` only skips escaping when the value is a "
            "`markupsafe.Markup` instance; a plain string is escaped. Renaming "
            "the attribute therefore changes the output for any expression that "
            "produced raw HTML. Rename it to `t-out`, and flag that the "
            "expression may need to return Markup (or the field be an Html "
            "field) to keep rendering unescaped. This is a behaviour change, not "
            "a rename -- it must be reviewed."
        ),
    )
)


# --- 15.0 hop rules -------------------------------------------------------------


def _detect_asset_template_inheritance(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """Find `<template inherit_id="web.assets_*">` asset injection."""
    for element in d.iter_tagged(root, "template"):
        inherit_id = element.get("inherit_id") or ""
        if ".assets" in inherit_id or inherit_id.endswith("_assets"):
            yield RawFinding(
                line_start=d.line_of(element),
                line_end=d.line_of(element),
                message=(
                    f"Assets injected by inheriting {inherit_id!r}; Odoo 15 "
                    "declares assets in the manifest instead."
                ),
                snippet=d.element_snippet(element),
                payload={"inherit_id": inherit_id},
            )


register(
    Rule(
        id="v15.assets_xml_to_manifest",
        category="assets",
        detector=Detector.XML,
        scope=RuleScope.HOP,
        source_version="14.0",
        target_version="15.0",
        confidence=Confidence.REVIEW,
        pattern_description="Asset bundles injected via template inheritance.",
        message="Odoo 15 moved asset declaration from XML inheritance to the manifest.",
        detect=_detect_asset_template_inheritance,
        always_review=True,
        ai_context=(
            "Before Odoo 15, JS and SCSS were added to a bundle by inheriting an "
            "assets template and appending <script>/<link> tags. Odoo 15 replaced "
            "this with an `assets` key in __manifest__.py mapping bundle names to "
            "lists of file paths, e.g. "
            "'assets': {'web.assets_backend': ['my_module/static/src/js/x.js']}. "
            "This change spans two files -- the template must be deleted and the "
            "manifest extended -- so report what needs moving rather than "
            "attempting a partial edit."
        ),
    )
)


def _detect_manifest_qweb_key(
    manifest: dict, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    if "qweb" in manifest:
        yield RawFinding(
            message=(
                "The `qweb` manifest key is obsolete from Odoo 15; client-side "
                "templates belong in an assets bundle."
            ),
            payload={"key": "qweb", "value": manifest.get("qweb")},
        )


register(
    Rule(
        id="v15.manifest_qweb_key",
        category="manifest_removed_key",
        detector=Detector.MANIFEST,
        scope=RuleScope.HOP,
        source_version="14.0",
        target_version="15.0",
        confidence=Confidence.MEDIUM,
        pattern_description="`qweb` key in __manifest__.py.",
        message="The `qweb` manifest key was superseded by the `assets` key.",
        detect=_detect_manifest_qweb_key,
        ai_context=(
            "From Odoo 15, client-side QWeb templates listed under the `qweb` "
            "manifest key must instead be listed in an assets bundle, normally "
            "'web.assets_qweb' in 15 and 'web.assets_backend' from 16. Remove the "
            "`qweb` key and add the same paths to the `assets` mapping."
        ),
    )
)


def _detect_single_dict_create(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """Find `def create(self, vals)` overrides lacking @api.model_create_multi."""
    for function in d.iter_methods_named(tree, "create"):
        decorators = {d.decorator_name(x) for x in function.decorator_list}
        if "api.model_create_multi" in decorators:
            continue
        arguments = [a.arg for a in function.args.args]
        # A model `create` takes (self, vals); anything else is not the ORM hook.
        if len(arguments) != 2 or arguments[0] != "self":
            continue
        start, end = d.node_span(function)
        yield RawFinding(
            line_start=start,
            line_end=end,
            message=(
                "create() override takes a single dict; modern Odoo calls create() "
                "with a list of dicts."
            ),
            snippet=d.source_segment(source, function.args) or f"def create(self, {arguments[1]})",
            payload={"vals_arg": arguments[1], "decorators": sorted(decorators)},
        )


register(
    Rule(
        id="v15.create_multi",
        category="orm_create_signature",
        detector=Detector.AST,
        scope=RuleScope.HOP,
        source_version="14.0",
        target_version="15.0",
        confidence=Confidence.REVIEW,
        pattern_description="create() override without @api.model_create_multi.",
        message=(
            "create() should accept a list of value dicts and be decorated with "
            "@api.model_create_multi."
        ),
        detect=_detect_single_dict_create,
        always_review=True,
        ai_context=(
            "Odoo moved to batch creation: `create()` receives a list of value "
            "dicts. Decorate the override with `@api.model_create_multi`, rename "
            "the argument to `vals_list`, and iterate it -- typically "
            "`for vals in vals_list:` around the existing per-record logic -- "
            "before calling `super().create(vals_list)`. Returning the recordset "
            "from super() is required; returning a single record breaks callers. "
            "Getting this wrong silently corrupts multi-record creates, so it "
            "must be reviewed."
        ),
    )
)

