"""Rules owned by the 17.0 â†’ 18.0 transition.

Odoo 18 renamed the list view type: the ``<tree>`` arch root became ``<list>``,
and every place that named the view type in a string -- ``view_mode``, an xpath
expression, ``<field name="view_mode">`` -- moved with it.

Both rules sweep forward from 18.0 because ``<list>`` is the valid form in 18 and
19; a module still shipping ``<tree>`` must be fixed by any migration landing at
18 or later.
"""

from __future__ import annotations

from collections.abc import Iterable

from lxml import etree

from app.kb import detectors as d, fixes
from app.kb.rules import AnalysisContext, RawFinding, Rule, RuleScope, register
from app.models import Confidence, Detector


def _detect_tree_tag(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """Every `<tree>` element in view architecture."""
    for element in d.iter_tagged(root, "tree"):
        # A <tree> outside a view arch would be unusual, but report the fact so
        # the transformer can decide rather than guessing.
        yield RawFinding(
            line_start=d.line_of(element),
            line_end=d.line_of(element),
            message="<tree> view root was renamed to <list> in Odoo 18.",
            snippet=d.element_snippet(element),
            payload={
                "old_tag": "tree",
                "new_tag": "list",
                "in_view_arch": d.in_view_arch(element),
                "is_root": element.getparent() is not None
                and element.getparent().get("name") == "arch",
            },
        )


register(
    Rule(
        id="xml.tree_to_list",
        mechanical_fix=fixes.fix_tree_to_list,
        category="view_arch",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="18.0",
        confidence=Confidence.HIGH,
        pattern_description="<tree> element in a view arch.",
        message="The <tree> view root was renamed to <list> in Odoo 18.",
        detect=_detect_tree_tag,
        ai_context=(
            "Odoo 18 renamed the list view type from `tree` to `list`. Rename the "
            "element and its closing tag, keeping every attribute exactly as it "
            "was -- `editable`, `decoration-*`, `default_order`, `create`, "
            "`multi_edit` all carry over unchanged. Only the tag name changes; do "
            "not touch the child fields."
        ),
    )
)


def _detect_tree_in_xpath(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """xpath expressions that select the renamed `tree` element."""
    for element in d.iter_tagged(root, "xpath"):
        expression = element.get("expr") or ""
        if "tree" not in expression:
            continue
        yield RawFinding(
            line_start=d.line_of(element),
            line_end=d.line_of(element),
            message=f"xpath expr {expression!r} selects the renamed `tree` element.",
            snippet=d.element_snippet(element),
            payload={"expr": expression},
        )


register(
    Rule(
        id="xml.tree_in_xpath",
        mechanical_fix=fixes.fix_tree_in_xpath,
        category="view_arch",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="18.0",
        confidence=Confidence.MEDIUM,
        pattern_description="xpath expression naming the `tree` element.",
        message="An xpath selecting `tree` will not match after the rename to `list`.",
        detect=_detect_tree_in_xpath,
        ai_context=(
            "An inherited view whose xpath selects `tree` (for example "
            "expr=\"//field[@name='order_line']/tree\") silently stops matching "
            "once the base view uses `list`, and the inheritance fails at install "
            "time. Replace the `tree` step with `list`. Be careful only to change "
            "the element-name step: a `tree` appearing inside an attribute "
            "predicate or a field name is unrelated and must be left alone."
        ),
    )
)


def _detect_tree_view_mode(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """`view_mode` values still naming the renamed `tree` view type."""
    for element in d.iter_tagged(root, "field"):
        if element.get("name") != "view_mode":
            continue
        value = (element.text or "").strip()
        modes = [m.strip() for m in value.split(",") if m.strip()]
        if "tree" not in modes:
            continue
        yield RawFinding(
            line_start=d.line_of(element),
            line_end=d.line_of(element),
            message=f"view_mode {value!r} names the renamed `tree` view type.",
            snippet=f'<field name="view_mode">{value}</field>',
            payload={
                "view_mode": value,
                "modes": modes,
                "replacement": ",".join(
                    "list" if m == "tree" else m for m in modes
                ),
            },
        )


register(
    Rule(
        id="xml.view_mode_tree_to_list",
        mechanical_fix=fixes.fix_view_mode_tree_to_list,
        category="action_view_mode",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="18.0",
        confidence=Confidence.HIGH,
        pattern_description="view_mode containing `tree`.",
        message="`view_mode` must name `list` rather than `tree` from Odoo 18.",
        detect=_detect_tree_view_mode,
        ai_context=(
            "An `ir.actions.act_window` `view_mode` such as 'tree,form' names view "
            "types. Replace the `tree` entry with `list`, preserving the order of "
            "the remaining modes, because the first entry decides which view opens "
            "by default."
        ),
    )
)


def _detect_tree_in_action_context(
    root: etree._Element, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """`<tree_view_ref>` style context keys naming the tree view."""
    for element in d.iter_tagged(root, "field"):
        if element.get("name") != "context":
            continue
        value = (element.text or "").strip()
        if "tree_view_ref" not in value:
            continue
        yield RawFinding(
            line_start=d.line_of(element),
            line_end=d.line_of(element),
            message="Action context uses `tree_view_ref`, renamed to `list_view_ref`.",
            snippet=value[:200],
            payload={"context": value},
        )


register(
    Rule(
        id="xml.tree_view_ref_context_key",
        mechanical_fix=fixes.fix_tree_view_ref_key,
        category="action_view_mode",
        detector=Detector.XML,
        scope=RuleScope.SWEEP,
        applies_from="18.0",
        confidence=Confidence.MEDIUM,
        pattern_description="`tree_view_ref` key in an action context.",
        message="The `tree_view_ref` context key was renamed to `list_view_ref`.",
        detect=_detect_tree_in_action_context,
        ai_context=(
            "The context key that pins which list view an action opens was renamed "
            "from `tree_view_ref` to `list_view_ref` along with the view type. "
            "Rename the key and leave its value -- the external id of the view -- "
            "unchanged."
        ),
    )
)

