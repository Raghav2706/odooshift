"""Rules owned by the 15.0 → 16.0 transition.

Odoo 16's headline change for custom modules is the JavaScript framework: OWL 2
landed, the `odoo.define()` module system was superseded by native ES modules
declared with an `/** @odoo-module **/` banner, and the `web.assets_qweb` bundle
was folded into `web.assets_backend`.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable

from lxml import etree

from app.kb import detectors as d
from app.kb.rules import AnalysisContext, RawFinding, Rule, RuleScope, register
from app.models import Confidence, Detector

_ODOO_DEFINE = re.compile(r"^\s*odoo\.define\s*\(\s*['\"]([^'\"]+)['\"]", re.MULTILINE)
_MODULE_BANNER = re.compile(r"@odoo-module")
_LEGACY_REQUIRE = re.compile(r"""require\s*\(\s*['"](web\.[^'"]+)['"]\s*\)""")


def _detect_odoo_define(
    source: str, _raw: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """Report `odoo.define()` modules that have no ES-module banner."""
    if _MODULE_BANNER.search(source):
        return
    for match in _ODOO_DEFINE.finditer(source):
        line = source.count("\n", 0, match.start()) + 1
        required = sorted(set(_LEGACY_REQUIRE.findall(source)))
        yield RawFinding(
            line_start=line,
            line_end=line,
            message=(
                f"Legacy odoo.define() module {match.group(1)!r}"
                + (f"; requires {', '.join(required)}" if required else "")
            ),
            snippet=match.group(0).strip(),
            payload={"module_name": match.group(1), "requires": required},
        )


register(
    Rule(
        id="js.odoo_define_to_es_module",
        category="legacy_js",
        detector=Detector.JS,
        scope=RuleScope.SWEEP,
        applies_from="16.0",
        confidence=Confidence.REVIEW,
        pattern_description="`odoo.define()` module without an @odoo-module banner.",
        message=(
            "Odoo 16 replaced odoo.define() with native ES modules. JavaScript "
            "correctness cannot be proven by a module install, so this always "
            "needs a human."
        ),
        detect=_detect_odoo_define,
        always_review=True,
        ai_context=(
            "Odoo 16 moved the web client to native ES modules and OWL 2. A "
            "legacy module is converted by adding the `/** @odoo-module **/` "
            "banner as the first line, replacing `require('web.x')` calls with "
            "`import` statements, and replacing the `return` of the define "
            "callback with `export`. Widgets extending `web.AbstractField` or "
            "`Widget` have no direct ES-module equivalent: they must be rewritten "
            "as OWL components, which is a redesign rather than a translation. "
            "Propose the conversion but state plainly that a module install "
            "cannot verify JavaScript, so a human must test the UI."
        ),
    )
)


def _detect_abstract_field_widget(
    source: str, _raw: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """Report pre-OWL widget base classes."""
    for pattern, label in (
        (r"""require\s*\(\s*['"]web\.AbstractField['"]\s*\)""", "web.AbstractField"),
        (r"""require\s*\(\s*['"]web\.field_registry['"]\s*\)""", "web.field_registry"),
        (r"""require\s*\(\s*['"]web\.Widget['"]\s*\)""", "web.Widget"),
    ):
        for match in re.finditer(pattern, source):
            line = source.count("\n", 0, match.start()) + 1
            yield RawFinding(
                line_start=line,
                line_end=line,
                message=f"{label} is a pre-OWL API with no ES-module equivalent.",
                snippet=match.group(0),
                payload={"legacy_api": label},
            )


register(
    Rule(
        id="js.pre_owl_widget",
        category="legacy_js",
        detector=Detector.JS,
        scope=RuleScope.SWEEP,
        applies_from="16.0",
        confidence=Confidence.REVIEW,
        pattern_description="Pre-OWL widget APIs (AbstractField, field_registry, Widget).",
        message="Pre-OWL widget APIs require a rewrite as an OWL component.",
        detect=_detect_abstract_field_widget,
        always_review=True,
        ai_context=(
            "`web.AbstractField`, `web.Widget` and `web.field_registry` belong to "
            "the pre-OWL web client. In OWL 2 a custom field is a Component "
            "registered in the `fields` registry from "
            "'@web/core/registry', with its template defined in a separate XML "
            "file and its value read from `this.props.record.data`. There is no "
            "mechanical translation: describe the component the widget should "
            "become and leave the work to a human."
        ),
    )
)


def _detect_assets_qweb_bundle(
    manifest: dict, _source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    assets = manifest.get("assets")
    if not isinstance(assets, dict):
        return
    for bundle in assets:
        if bundle == "web.assets_qweb":
            yield RawFinding(
                message=(
                    "The `web.assets_qweb` bundle was removed in Odoo 16; OWL "
                    "templates belong in `web.assets_backend`."
                ),
                payload={"bundle": bundle},
            )


register(
    Rule(
        id="v16.assets_qweb_bundle_removed",
        category="assets",
        detector=Detector.MANIFEST,
        scope=RuleScope.HOP,
        source_version="15.0",
        target_version="16.0",
        confidence=Confidence.MEDIUM,
        pattern_description="`web.assets_qweb` asset bundle in the manifest.",
        message="`web.assets_qweb` was removed in Odoo 16.",
        detect=_detect_assets_qweb_bundle,
        ai_context=(
            "Odoo 16 removed the separate `web.assets_qweb` bundle. Move the XML "
            "template paths it listed into `web.assets_backend`, keeping the same "
            "file paths and their order."
        ),
    )
)


def _detect_selection_add_without_ondelete(
    tree: ast.Module, source: str, _context: AnalysisContext
) -> Iterable[RawFinding]:
    """`selection_add=` on an inherited Selection needs an `ondelete=` policy."""
    for call in d.iter_field_calls(tree):
        if d.dotted_name(call.func) != "fields.Selection":
            continue
        if d.field_keyword(call, "selection_add") is None:
            continue
        if d.field_keyword(call, "ondelete") is not None:
            continue
        start, end = d.node_span(call)
        yield RawFinding(
            line_start=start,
            line_end=end,
            message=(
                "fields.Selection uses selection_add= without ondelete=; Odoo "
                "requires an explicit removal policy."
            ),
            snippet=d.source_segment(source, call),
            payload={"keyword": "ondelete"},
        )


register(
    Rule(
        id="orm.selection_add_requires_ondelete",
        category="field_kwarg",
        detector=Detector.AST,
        scope=RuleScope.SWEEP,
        applies_from="16.0",
        confidence=Confidence.REVIEW,
        pattern_description="selection_add= without an ondelete= policy.",
        message="`selection_add=` requires `ondelete=` declaring what happens to existing rows.",
        detect=_detect_selection_add_without_ondelete,
        always_review=True,
        ai_context=(
            "When a module extends an existing Selection field with "
            "`selection_add=`, Odoo requires an `ondelete=` mapping that says "
            "what to do with records holding a value the extending module is "
            "removing, e.g. ondelete={'my_value': 'set default'}. Valid policies "
            "are 'set null', 'cascade', 'set default' and a callable. Choosing "
            "the policy is a data-loss decision, so propose one and require "
            "review rather than assuming."
        ),
    )
)


# The Odoo 17 settings-view restructure lives in rules_16_to_17.py, which owns
# that hop.
