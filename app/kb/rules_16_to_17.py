"""Rules owned by the 16.0 â†’ 17.0 transition.

Odoo 17 is the most destructive release for custom modules:

* ``attrs="{...}"`` was **removed** in favour of Python expression attributes
  (``invisible=``, ``readonly=``, ``required=``, ``column_invisible=``).
* ``states="a,b"`` on fields and buttons was **removed**, folded into ``invisible``.
* ``name_get()`` was replaced by ``_compute_display_name()``.

All three sweep forward from 17.0 rather than being gated on the 16â†’17 hop: the
replacement syntax is valid in 17, 18 and 19, so a module still using the old form
must be fixed by any migration that lands at 17 or later. Gating them on the hop
would let an 18â†’19 job ship code Odoo 17 already rejected.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable

from lxml import etree

from app.kb import detectors as d, fixes
from app.kb.rules import AnalysisContext, RawFinding, Rule, RuleScope, register
from app.models import Confidence, Detector

#: The four modifier keys `attrs` could carry. Anything else in an attrs dict is
#: not translatable to an expression attribute and must be reported as such.
ATTRS_MODIFIERS = ("invisible", "readonly", "required", "column_invisible")


def _detect_attrs(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for element in d.iter_with_attribute(root, "attrs"):
        raw = element.get("attrs") or ""
        yield RawFinding(
            line_start=d.line_of(element),
            line_end=d.line_of(element),
            message=f"<{element.tag}> uses the removed attrs= attribute.",
            snippet=d.element_snippet(element),
            payload={
                "attrs": raw,
                "tag": element.tag,
                "field_name": element.get("name"),
                "in_view_arch": d.in_view_arch(element),
            },
        )


register(
    Rule(
        id="xml.attrs_to_python",
        mechanical_fix=fixes.fix_attrs_to_python,
        category="view_attrs",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="17.0",
        confidence=Confidence.HIGH,
        pattern_description="attrs={'invisible': <domain>} on a view element.",
        message="attrs= was removed in Odoo 17; use Python expression attributes.",
        detect=_detect_attrs,
        ai_context=(
            "Odoo 17 removed `attrs`. Each key of the attrs dict becomes its own "
            "attribute holding a Python expression evaluated against the record: "
            "attrs=\"{'invisible': [('state', '!=', 'draft')]}\" becomes "
            "invisible=\"state != 'draft'\". Translate the Odoo domain to Python: "
            "'&' is `and`, '|' is `or`, '!' is `not`, '=' is `==`, and `in` / "
            "`not in` keep their names. Domains are prefix notation, so "
            "['|', A, B] means (A) or (B). Inside an embedded list view, "
            "`parent.` refers to the parent record and stays as-is. Preserve "
            "every other attribute on the element untouched."
        ),
    )
)


def _detect_states_attribute(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for element in d.iter_with_attribute(root, "states"):
        # `states` on a <record> field value is data, not a view modifier.
        if element.tag not in {"field", "button", "page", "group", "div"}:
            continue
        raw = (element.get("states") or "").strip()
        if not raw:
            continue
        states = [s.strip() for s in raw.split(",") if s.strip()]
        yield RawFinding(
            line_start=d.line_of(element),
            line_end=d.line_of(element),
            message=(
                f"<{element.tag}> uses the removed states= attribute "
                f"({', '.join(states)})."
            ),
            snippet=d.element_snippet(element),
            payload={"states": states, "tag": element.tag},
        )


register(
    Rule(
        id="xml.states_to_invisible",
        mechanical_fix=fixes.fix_states_to_invisible,
        category="view_states",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="17.0",
        confidence=Confidence.HIGH,
        pattern_description="states=\"draft,sent\" on a field or button.",
        message="states= was removed in Odoo 17; express it as invisible=.",
        detect=_detect_states_attribute,
        ai_context=(
            "Odoo 17 removed the `states` attribute, which showed an element only "
            "while the record's `state` field held one of the listed values. The "
            "equivalent is the inverse test on `invisible`: states=\"draft,sent\" "
            "becomes invisible=\"state not in ('draft', 'sent')\". If the element "
            "already has an `invisible` attribute, the two conditions must be "
            "combined with `or`, since either one hiding the element hides it. "
            "Keep the tuple form even for a single state so the expression stays "
            "a membership test."
        ),
    )
)


def _detect_name_get(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    for function in d.iter_methods_named(tree, "name_get"):
        start, end = d.node_span(function)
        yield RawFinding(
            line_start=start,
            line_end=end,
            message="name_get() was replaced by _compute_display_name() in Odoo 17.",
            snippet=d.source_segment(source, function),
            payload={"function": "name_get"},
        )


register(
    Rule(
        id="py.name_get_to_compute_display_name",
        category="display_name",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="17.0",
        confidence=Confidence.MEDIUM,
        pattern_description="name_get() override.",
        message="name_get() was replaced by _compute_display_name() in Odoo 17.",
        detect=_detect_name_get,
        ai_context=(
            "Odoo 17 removed the `name_get()` hook. Replace it with a compute "
            "method on the inherited `display_name` field:\n"
            "  @api.depends(<fields the label reads>)\n"
            "  def _compute_display_name(self):\n"
            "      for record in self:\n"
            "          record.display_name = <label>\n"
            "The old method built and returned a list of (id, name) tuples; the "
            "new one assigns to `record.display_name` and returns nothing. Derive "
            "the @api.depends list from the fields the label actually reads, "
            "including dotted paths for related fields. If the old body used "
            "`self.env.context` to vary the label, keep that but add "
            "`@api.depends_context('<key>')`."
        ),
    )
)


def _detect_settings_legacy_layout(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """res.config.settings views using the pre-17 div/o_setting_box markup."""
    for record in d.iter_tagged(root, "record"):
        model_field = None
        for child in record:
            if isinstance(child.tag, str) and child.tag == "field" and child.get(
                "name"
            ) == "model":
                model_field = (child.text or "").strip()
        if model_field != "res.config.settings":
            continue
        arch = record.find(".//field[@name='arch']")
        if arch is None:
            continue
        if arch.find(".//setting") is not None or arch.find(".//block") is not None:
            continue
        uses_old_markup = any(
            "o_setting" in (element.get("class") or "")
            or "o_settings_container" in (element.get("class") or "")
            for element in d.iter_elements(arch)
        )
        if not uses_old_markup:
            continue
        yield RawFinding(
            line_start=d.line_of(record),
            line_end=d.line_of(record),
            message=(
                "res.config.settings view uses the pre-17 o_setting_box markup; "
                "Odoo 17 introduced <block> and <setting>."
            ),
            snippet=d.element_snippet(record),
            payload={"model": model_field},
        )


register(
    Rule(
        id="v17.settings_block_setting",
        category="view_arch",
        detector=Detector.XML,
        scope=RuleScope.HOP,
        source_version="16.0",
        target_version="17.0",
        confidence=Confidence.REVIEW,
        pattern_description="res.config.settings view using the pre-17 div layout.",
        message="Odoo 17 restructured settings views around <block> and <setting>.",
        detect=_detect_settings_legacy_layout,
        always_review=True,
        ai_context=(
            "Odoo 17 replaced the hand-rolled "
            "`<div class='row mt16 o_settings_container'>` / `o_setting_box` "
            "markup in res.config.settings views with `<block title='...'>` and "
            "`<setting string='...' help='...'>` elements. Convert each setting "
            "box to a `<setting>` inside a `<block>`, moving the label into "
            "`string=` and any help text into `help=`. The rendered layout "
            "changes, so a human should check the result."
        ),
    )
)


def _detect_create_multi_mandatory(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """From 17, a single-dict create() override is no longer tolerated."""
    for function in d.iter_methods_named(tree, "create"):
        decorators = {d.decorator_name(x) for x in function.decorator_list}
        if "api.model_create_multi" in decorators:
            continue
        arguments = [a.arg for a in function.args.args]
        if len(arguments) != 2 or arguments[0] != "self":
            continue
        start, end = d.node_span(function)
        yield RawFinding(
            line_start=start,
            line_end=end,
            message=(
                "create() override is not decorated with @api.model_create_multi; "
                "batch creation is mandatory from Odoo 17."
            ),
            snippet=f"def create(self, {arguments[1]}):",
            payload={"vals_arg": arguments[1]},
        )


register(
    Rule(
        id="orm.create_multi_required",
        category="orm_create_signature",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="17.0",
        confidence=Confidence.REVIEW,
        pattern_description="create() override without @api.model_create_multi.",
        message=(
            "From Odoo 17, create() is always called with a list of dicts and the "
            "override must be decorated with @api.model_create_multi."
        ),
        detect=_detect_create_multi_mandatory,
        always_review=True,
        ai_context=(
            "Decorate the override with `@api.model_create_multi`, rename the "
            "argument to `vals_list`, wrap the existing per-record preparation in "
            "`for vals in vals_list:`, and call `super().create(vals_list)` once. "
            "Return the recordset super() gives back. A wrong conversion here "
            "silently drops records on batch creates, so it must be reviewed."
        ),
    )
)

