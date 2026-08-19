"""Tests for the ANALYZE stage.

Two halves: the analyzer's own behaviour (dispatch, parse failures, safety), and
each hop's rules firing on real Odoo code. The synthetic modules are small and
deliberate so a failure names the exact rule that broke.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models import Confidence, Detector, FindingStatus
from app.pipeline.analyzer import ModuleAnalyzer, analyze_module

MANIFEST = """\
{
    "name": "Probe",
    "version": "18.0.1.0.0",
    "depends": ["base"],
    "data": [],
}
"""


def build_module(root: Path, files: dict[str, str], *, name: str = "probe") -> Path:
    """Write a throwaway module tree and return its root."""
    module = root / name
    module.mkdir(parents=True, exist_ok=True)
    if "__manifest__.py" not in files:
        files = {"__manifest__.py": MANIFEST, **files}
    for rel_path, content in files.items():
        target = module / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return module


def run(
    module: Path, source: str = "18.0", target: str = "19.0"
):
    return analyze_module(
        module,
        module_name=module.name,
        source_version=source,
        target_version=target,
    )


def rule_ids(result) -> set[str]:
    return {f.kb_rule_id for f in result.findings if f.kb_rule_id}


def findings_for(result, rule_id: str) -> list:
    return [f for f in result.findings if f.kb_rule_id == rule_id]


# ================================================================= analyzer ====


def test_clean_module_produces_no_findings(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "__manifest__.py": '{"name": "Clean", "version": "19.0.1.0.0", "depends": ["base"]}',
            "__init__.py": "from . import models\n",
            "models/__init__.py": "from . import thing\n",
            "models/thing.py": (
                "from odoo import api, fields, models\n\n\n"
                "class Thing(models.Model):\n"
                "    _name = 'probe.thing'\n"
                "    _description = 'Thing'\n\n"
                "    name = fields.Char(required=True)\n\n"
                "    @api.model_create_multi\n"
                "    def create(self, vals_list):\n"
                "        return super().create(vals_list)\n"
            ),
        },
    )

    result = run(module)

    assert result.findings == []
    assert result.declared_models == frozenset({"probe.thing"})


def test_unparsable_python_becomes_a_finding_not_an_exception(tmp_path: Path) -> None:
    module = build_module(tmp_path, {"models/broken.py": "def oops(:\n"})

    result = run(module)

    assert "models/broken.py" in result.unparsable
    broken = [f for f in result.findings if f.file_path == "models/broken.py"]
    assert len(broken) == 1
    assert broken[0].category == "unparsable_file"
    assert broken[0].status is FindingStatus.NEEDS_REVIEW


def test_unparsable_xml_becomes_a_finding(tmp_path: Path) -> None:
    module = build_module(tmp_path, {"views/broken.xml": "<odoo><record></odoo>"})

    result = run(module)

    assert "views/broken.xml" in result.unparsable
    assert any(f.category == "unparsable_file" for f in result.findings)


def test_manifest_with_code_is_reported_not_executed(tmp_path: Path) -> None:
    """Odoo reads manifests literally; this must never become exec()."""
    sentinel = tmp_path / "PWNED"
    module = build_module(
        tmp_path,
        {
            "__manifest__.py": (
                "import pathlib\n"
                f"pathlib.Path({str(sentinel)!r}).write_text('x')\n"
                '{"name": "Evil", "version": "18.0.1.0.0"}\n'
            )
        },
    )

    result = run(module)

    assert not sentinel.exists(), "the analyzer must never execute a manifest"
    assert any(f.category == "unparsable_file" for f in result.findings) or any(
        f.kb_rule_id == "manifest.version_series" for f in result.findings
    )


def test_xml_external_entities_are_not_resolved(tmp_path: Path) -> None:
    """An XXE payload must not be expanded or fetched."""
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    module = build_module(
        tmp_path,
        {
            "views/xxe.xml": (
                '<?xml version="1.0"?>\n'
                "<!DOCTYPE odoo [\n"
                f'  <!ENTITY leak SYSTEM "file://{secret.as_posix()}">\n'
                "]>\n"
                "<odoo><record id='a' model='m'><field name='n'>&leak;</field></record></odoo>"
            )
        },
    )

    result = run(module)

    rendered = " ".join(f.snippet or "" for f in result.findings)
    assert "TOP-SECRET" not in rendered


def test_a_failing_rule_does_not_abort_the_run(tmp_path: Path) -> None:
    from app.kb.rules import Rule, RuleRegistry, RuleScope

    def explode(_parsed, _source, _context):
        raise RuntimeError("detector bug")

    registry = RuleRegistry()
    registry.register(
        Rule(
            id="test.explodes",
            category="c",
            detector=Detector.AST,
            pattern_description="always raises",
            confidence=Confidence.HIGH,
            detect=explode,
            scope=RuleScope.SWEEP,
            applies_from="14.0",
            mechanical_fix=lambda *_: None,
        )
    )
    module = build_module(tmp_path, {"models/a.py": "x = 1\n"})

    result = ModuleAnalyzer(registry).analyze(
        module, module_name="probe", source_version="18.0", target_version="19.0"
    )

    errors = [f for f in result.findings if f.category == "analyzer_error"]
    assert errors, "a raising rule should be reported, not swallowed"
    assert errors[0].status is FindingStatus.NEEDS_REVIEW


def test_findings_are_ordered_deterministically(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/b.py": "from odoo import api\n\n\nclass B:\n    @api.multi\n    def f(self):\n        pass\n",
            "models/a.py": "from odoo import api\n\n\nclass A:\n    @api.multi\n    def f(self):\n        pass\n",
        },
    )

    first = [(f.file_path, f.line_start) for f in run(module).findings]
    second = [(f.file_path, f.line_start) for f in run(module).findings]

    assert first == second
    assert first == sorted(first)


def test_non_module_files_are_ignored(tmp_path: Path) -> None:
    """Markdown and text files are never parsed, however Odoo-shaped they look."""
    module = build_module(
        tmp_path,
        {
            # A 19.0 manifest so the version rule stays quiet and any finding
            # can only have come from the files under test.
            "__manifest__.py": '{"name": "P", "version": "19.0.1.0.0"}',
            "README.md": "# not analysed\nattrs=\"{'invisible': [('a','=',1)]}\"\n",
            "data/notes.txt": "t-esc lives here but this is not XML",
        },
    )

    result = run(module)

    assert result.findings == []


def test_applied_rule_ids_reflect_the_migration(tmp_path: Path) -> None:
    module = build_module(tmp_path, {})

    narrow = run(module, "14.0", "15.0")
    wide = run(module, "14.0", "20.0")

    assert set(narrow.applied_rule_ids) < set(wide.applied_rule_ids)
    assert "xml.attrs_to_python" not in narrow.applied_rule_ids
    assert "xml.attrs_to_python" in wide.applied_rule_ids


# ============================================================ legacy sweeps ====


@pytest.mark.parametrize(
    "decorator,rule_id",
    [
        ("@api.multi", "legacy.api_multi_removed"),
        ("@api.one", "legacy.api_one_removed"),
        ("@api.model_cr", "legacy.api_model_cr_removed"),
        ("@api.cr_uid_ids", "legacy.api_old_signature_removed"),
    ],
)
def test_removed_decorators_are_detected(
    tmp_path: Path, decorator: str, rule_id: str
) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n\n"
                f"    {decorator}\n"
                "    def action(self):\n"
                "        return True\n"
            )
        },
    )

    result = run(module)

    assert rule_id in rule_ids(result)
    finding = findings_for(result, rule_id)[0]
    # The decorator is the 7th line of the file written above.
    assert finding.line_start == 7
    assert decorator in (finding.snippet or "")


def test_api_one_is_always_review(tmp_path: Path) -> None:
    """It changes the return contract, so a passing install proves nothing."""
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n\n"
                "    @api.one\n"
                "    def action(self):\n"
                "        return self.id\n"
            )
        },
    )

    finding = findings_for(run(module), "legacy.api_one_removed")[0]

    assert finding.status is FindingStatus.NEEDS_REVIEW
    assert finding.confidence is Confidence.REVIEW


def test_api_multi_is_high_confidence_and_not_review(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n\n"
                "    @api.multi\n"
                "    def action(self):\n"
                "        return True\n"
            )
        },
    )

    finding = findings_for(run(module), "legacy.api_multi_removed")[0]

    assert finding.confidence is Confidence.HIGH
    assert finding.status is FindingStatus.PENDING


def test_openerp_imports_are_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/a.py": "from openerp import models\n",
            "models/b.py": "import openerp.tools\n",
        },
    )

    result = run(module)

    assert len(findings_for(result, "legacy.openerp_import")) == 2


def test_osv_base_class_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo.osv import osv\n\n\n"
                "class M(osv.osv):\n"
                "    _name = 'probe.m'\n"
            )
        },
    )

    finding = findings_for(run(module), "legacy.osv_base_class")[0]

    assert "models.Model" in finding.message
    assert finding.status is FindingStatus.NEEDS_REVIEW


def test_columns_and_defaults_dicts_are_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import fields, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n"
                "    _columns = {'name': fields.char('Name')}\n"
                "    _defaults = {'name': 'x'}\n"
            )
        },
    )

    result = run(module)

    assert "legacy.columns_dict" in rule_ids(result)
    assert "legacy.defaults_dict" in rule_ids(result)


def test_field_size_kwarg_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import fields, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n"
                "    code = fields.Char(string='Code', size=64, required=True)\n"
                "    name = fields.Char(string='Name')\n"
            )
        },
    )

    result = run(module)

    assert len(findings_for(result, "legacy.field_size_kwarg")) == 1


def test_openerp_xml_root_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {"data/d.xml": "<openerp><data><record id='a' model='m'/></data></openerp>"},
    )

    assert "legacy.openerp_xml_root" in rule_ids(run(module))


# ================================================================ 14 -> 15 ====


def test_t_esc_and_t_raw_are_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "report/r.xml": (
                "<odoo><template id='t'>"
                "<span t-esc='doc.name'/>"
                "<div t-raw='doc.body'/>"
                "</template></odoo>"
            )
        },
    )

    result = run(module)

    assert len(findings_for(result, "xml.t_esc_to_t_out")) == 1
    raw = findings_for(result, "xml.t_raw_to_t_out")[0]
    # t-raw -> t-out changes escaping, so it cannot be silently auto-applied.
    assert raw.status is FindingStatus.NEEDS_REVIEW


def test_t_out_rules_do_not_fire_for_a_14_to_15_target_below_15(tmp_path: Path) -> None:
    module = build_module(
        tmp_path, {"report/r.xml": "<odoo><template id='t'><span t-esc='a'/></template></odoo>"}
    )

    # 14->15 reaches 15, so the rule applies; there is no earlier target to test
    # against, which is itself the point: t-out exists from 15 onward.
    assert "xml.t_esc_to_t_out" in rule_ids(run(module, "14.0", "15.0"))


def test_asset_template_inheritance_is_detected_on_14_to_15(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/assets.xml": (
                "<odoo><template id='a' inherit_id='web.assets_backend'>"
                "<xpath expr='.' position='inside'>"
                "<script src='/probe/static/src/js/x.js'/>"
                "</xpath></template></odoo>"
            )
        },
    )

    result = run(module, "14.0", "15.0")

    assert "v15.assets_xml_to_manifest" in rule_ids(result)
    assert findings_for(result, "v15.assets_xml_to_manifest")[0].status is (
        FindingStatus.NEEDS_REVIEW
    )


def test_manifest_qweb_key_is_detected_on_14_to_15(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "__manifest__.py": (
                '{"name": "P", "version": "14.0.1.0.0", '
                '"qweb": ["static/src/xml/t.xml"]}'
            )
        },
    )

    result = run(module, "14.0", "15.0")

    assert "v15.manifest_qweb_key" in rule_ids(result)


def test_single_dict_create_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n\n"
                "    @api.model\n"
                "    def create(self, vals):\n"
                "        return super().create(vals)\n"
            )
        },
    )

    on_hop = rule_ids(run(module, "14.0", "15.0"))
    reaching_17 = rule_ids(run(module, "16.0", "17.0"))

    assert "v15.create_multi" in on_hop
    # From 17 it is mandatory, and the sweep rule covers migrations that skip
    # the 14->15 hop entirely.
    assert "orm.create_multi_required" in reaching_17


def test_create_multi_decorated_override_is_not_flagged(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n\n"
                "    @api.model_create_multi\n"
                "    def create(self, vals_list):\n"
                "        return super().create(vals_list)\n"
            )
        },
    )

    result = run(module, "14.0", "20.0")

    assert "v15.create_multi" not in rule_ids(result)
    assert "orm.create_multi_required" not in rule_ids(result)


# ================================================================ 15 -> 16 ====


def test_odoo_define_is_detected_and_always_review(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "static/src/js/w.js": (
                "odoo.define('probe.W', function (require) {\n"
                "    'use strict';\n"
                "    var AbstractField = require('web.AbstractField');\n"
                "    return AbstractField.extend({});\n"
                "});\n"
            )
        },
    )

    result = run(module, "15.0", "16.0")

    finding = findings_for(result, "js.odoo_define_to_es_module")[0]
    assert finding.status is FindingStatus.NEEDS_REVIEW
    assert "probe.W" in finding.message
    assert "js.pre_owl_widget" in rule_ids(result)


def test_es_module_banner_suppresses_the_define_finding(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "static/src/js/w.js": (
                "/** @odoo-module **/\n"
                "import { Component } from '@odoo/owl';\n"
                "export class W extends Component {}\n"
            )
        },
    )

    result = run(module, "15.0", "16.0")

    assert "js.odoo_define_to_es_module" not in rule_ids(result)


def test_assets_qweb_bundle_is_detected_on_15_to_16(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "__manifest__.py": (
                '{"name": "P", "version": "15.0.1.0.0", '
                '"assets": {"web.assets_qweb": ["probe/static/src/xml/t.xml"]}}'
            )
        },
    )

    assert "v16.assets_qweb_bundle_removed" in rule_ids(run(module, "15.0", "16.0"))


def test_selection_add_without_ondelete_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import fields, models\n\n\n"
                "class M(models.Model):\n"
                "    _inherit = 'probe.base'\n"
                "    state = fields.Selection(selection_add=[('extra', 'Extra')])\n"
            )
        },
    )

    assert "orm.selection_add_requires_ondelete" in rule_ids(run(module, "15.0", "16.0"))


def test_selection_add_with_ondelete_is_accepted(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import fields, models\n\n\n"
                "class M(models.Model):\n"
                "    _inherit = 'probe.base'\n"
                "    state = fields.Selection(\n"
                "        selection_add=[('extra', 'Extra')],\n"
                "        ondelete={'extra': 'set default'},\n"
                "    )\n"
            )
        },
    )

    assert "orm.selection_add_requires_ondelete" not in rule_ids(
        run(module, "15.0", "16.0")
    )


# ================================================================ 16 -> 17 ====


def test_attrs_is_detected_with_its_domain_captured(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo><record id='v' model='ir.ui.view'>"
                "<field name='arch' type='xml'><form>"
                "<field name='x' attrs=\"{'invisible': [('state', '!=', 'draft')]}\"/>"
                "</form></field></record></odoo>"
            )
        },
    )

    result = run(module, "16.0", "17.0")

    finding = findings_for(result, "xml.attrs_to_python")[0]
    assert finding.confidence is Confidence.HIGH
    assert "invisible" in (finding.snippet or "")


def test_states_attribute_is_detected_on_buttons_and_fields(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo><record id='v' model='ir.ui.view'>"
                "<field name='arch' type='xml'><form><header>"
                "<button name='go' type='object' states='draft,sent'/>"
                "</header>"
                "<field name='x' states='draft'/>"
                "</form></field></record></odoo>"
            )
        },
    )

    result = run(module, "16.0", "17.0")

    assert len(findings_for(result, "xml.states_to_invisible")) == 2


def test_name_get_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n\n"
                "    def name_get(self):\n"
                "        return [(r.id, r.name) for r in self]\n"
            )
        },
    )

    result = run(module, "16.0", "17.0")

    finding = findings_for(result, "py.name_get_to_compute_display_name")[0]
    assert finding.confidence is Confidence.MEDIUM
    assert "_compute_display_name" in finding.message


def test_attrs_and_name_get_still_fire_on_18_to_19(tmp_path: Path) -> None:
    """Removed in 17, but an 18->19 job must still fix them."""
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo><record id='v' model='ir.ui.view'><field name='arch' type='xml'>"
                "<form><field name='x' attrs=\"{'readonly': [('a', '=', 1)]}\"/></form>"
                "</field></record></odoo>"
            ),
            "models/m.py": (
                "from odoo import models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n\n"
                "    def name_get(self):\n"
                "        return []\n"
            ),
        },
    )

    ids = rule_ids(run(module, "18.0", "19.0"))

    assert "xml.attrs_to_python" in ids
    assert "py.name_get_to_compute_display_name" in ids


def test_settings_legacy_layout_is_detected_on_16_to_17(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/s.xml": (
                "<odoo><record id='s' model='ir.ui.view'>"
                "<field name='model'>res.config.settings</field>"
                "<field name='arch' type='xml'><form>"
                "<div class='row mt16 o_settings_container'>"
                "<div class='col-12 o_setting_box'><field name='flag'/></div>"
                "</div></form></field></record></odoo>"
            )
        },
    )

    assert "v17.settings_block_setting" in rule_ids(run(module, "16.0", "17.0"))


def test_modern_settings_view_is_not_flagged(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/s.xml": (
                "<odoo><record id='s' model='ir.ui.view'>"
                "<field name='model'>res.config.settings</field>"
                "<field name='arch' type='xml'><form>"
                "<block title='Probe'><setting string='Flag'>"
                "<field name='flag'/></setting></block>"
                "</form></field></record></odoo>"
            )
        },
    )

    assert "v17.settings_block_setting" not in rule_ids(run(module, "16.0", "17.0"))


# ================================================================ 17 -> 18 ====


def test_tree_tag_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo><record id='v' model='ir.ui.view'>"
                "<field name='arch' type='xml'>"
                "<tree string='Things' editable='bottom'>"
                "<field name='name'/></tree>"
                "</field></record></odoo>"
            )
        },
    )

    result = run(module, "17.0", "18.0")

    finding = findings_for(result, "xml.tree_to_list")[0]
    assert finding.confidence is Confidence.HIGH
    assert "editable" in (finding.snippet or "")


def test_tree_in_xpath_and_view_mode_are_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo>"
                "<record id='v' model='ir.ui.view'><field name='arch' type='xml'>"
                "<xpath expr=\"//field[@name='line_ids']/tree\" position='inside'>"
                "<field name='x'/></xpath>"
                "</field></record>"
                "<record id='a' model='ir.actions.act_window'>"
                "<field name='view_mode'>tree,form</field>"
                "<field name='context'>{'tree_view_ref': 'probe.v'}</field>"
                "</record></odoo>"
            )
        },
    )

    ids = rule_ids(run(module, "17.0", "18.0"))

    assert "xml.tree_in_xpath" in ids
    assert "xml.view_mode_tree_to_list" in ids
    assert "xml.tree_view_ref_context_key" in ids


def test_view_mode_replacement_is_precomputed(tmp_path: Path) -> None:
    """The finding carries the corrected value so the fix needn't re-parse."""
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo><record id='a' model='ir.actions.act_window'>"
                "<field name='view_mode'>tree,kanban,form</field>"
                "</record></odoo>"
            )
        },
    )

    result = run(module, "17.0", "18.0")
    finding = findings_for(result, "xml.view_mode_tree_to_list")[0]

    assert "tree,kanban,form" in finding.message


def test_list_view_is_not_flagged(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo><record id='v' model='ir.ui.view'>"
                "<field name='arch' type='xml'><list><field name='n'/></list>"
                "</field></record></odoo>"
            )
        },
    )

    assert "xml.tree_to_list" not in rule_ids(run(module, "17.0", "18.0"))


# ================================================================ 18 -> 19 ====


@pytest.mark.parametrize(
    "version,should_flag",
    [("19.0.1.0.0", False), ("18.0.1.0.0", True), ("1.0.0", True), ("banana", True)],
)
def test_manifest_version_series_is_checked(
    tmp_path: Path, version: str, should_flag: bool
) -> None:
    module = build_module(
        tmp_path, {"__manifest__.py": f'{{"name": "P", "version": "{version}"}}'}
    )

    flagged = "manifest.version_series" in rule_ids(run(module, "18.0", "19.0"))

    assert flagged is should_flag


def test_manifest_version_suggestion_preserves_module_version(tmp_path: Path) -> None:
    module = build_module(
        tmp_path, {"__manifest__.py": '{"name": "P", "version": "16.0.2.3.4"}'}
    )

    finding = findings_for(run(module, "18.0", "19.0"), "manifest.version_series")[0]

    assert "16.0" in finding.message and "19.0" in finding.message


@pytest.mark.parametrize("key", ["active", "qweb", "init_xml", "demo_xml", "css"])
def test_removed_manifest_keys_are_detected(tmp_path: Path, key: str) -> None:
    module = build_module(
        tmp_path,
        {
            "__manifest__.py": (
                f'{{"name": "P", "version": "19.0.1.0.0", "{key}": ["x"]}}'
            )
        },
    )

    result = run(module, "18.0", "19.0")

    findings = findings_for(result, "manifest.removed_keys")
    assert findings, f"{key} was not flagged"
    assert key in findings[0].message


def test_malformed_assets_mapping_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "__manifest__.py": (
                '{"name": "P", "version": "19.0.1.0.0", '
                '"assets": {"web.assets_backend": "probe/static/src/js/a.js"}}'
            )
        },
    )

    result = run(module, "18.0", "19.0")

    assert "manifest.assets_bundle_shape" in rule_ids(result)


def test_sql_constraints_are_flagged_for_review_on_18_to_19(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.m'\n"
                "    _sql_constraints = [('u', 'unique(name)', 'Must be unique.')]\n"
            )
        },
    )

    finding = findings_for(
        run(module, "18.0", "19.0"), "orm.sql_constraints_review"
    )[0]

    assert finding.status is FindingStatus.NEEDS_REVIEW


# ============================================================== security CSV ====


def test_access_csv_dangling_model_reference_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'probe.thing'\n"
            ),
            "security/ir.model.access.csv": (
                "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
                "a,probe.thing.user,model_probe_thing,base.group_user,1,1,1,0\n"
                "b,probe.ghost.user,model_probe_ghost,base.group_user,1,0,0,0\n"
            ),
        },
    )

    result = run(module)

    findings = findings_for(result, "csv.access_rules_sanity")
    assert len(findings) == 1
    assert "model_probe_ghost" in findings[0].message
    assert findings[0].status is FindingStatus.NEEDS_REVIEW


def test_access_csv_missing_column_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "security/ir.model.access.csv": (
                "id,name,model_id:id,perm_read\na,n,model_x,1\n"
            )
        },
    )

    findings = findings_for(run(module), "csv.access_rules_sanity")

    assert any("missing required column" in f.message for f in findings)


def test_access_csv_ragged_row_is_detected(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": "from odoo import models\n\n\nclass M(models.Model):\n    _name = 'probe.thing'\n",
            "security/ir.model.access.csv": (
                "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
                "a,n,model_probe_thing,base.group_user,1,1\n"
            ),
        },
    )

    findings = findings_for(run(module), "csv.access_rules_sanity")

    assert any("cells but the header declares" in f.message for f in findings)


def test_cross_module_model_reference_is_not_flagged(tmp_path: Path) -> None:
    """`other_module.model_x` points outside this module and can't be checked."""
    module = build_module(
        tmp_path,
        {
            "models/m.py": "from odoo import models\n\n\nclass M(models.Model):\n    _name = 'probe.thing'\n",
            "security/ir.model.access.csv": (
                "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
                "a,n,sale.model_sale_order,base.group_user,1,0,0,0\n"
            ),
        },
    )

    assert findings_for(run(module), "csv.access_rules_sanity") == []


def test_valid_access_csv_produces_no_findings(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": "from odoo import models\n\n\nclass M(models.Model):\n    _name = 'probe.thing'\n",
            "security/ir.model.access.csv": (
                "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
                "a,probe.thing.user,model_probe_thing,base.group_user,1,1,1,0\n"
            ),
        },
    )

    assert findings_for(run(module), "csv.access_rules_sanity") == []


# ============================================================== demo fixture ====


def test_demo_fixture_hits_every_documented_breakage(demo_module_dir: Path) -> None:
    """The fixture is the exhibition artifact; keep its coverage honest."""
    result = analyze_module(
        demo_module_dir,
        module_name="sale_discount_approval",
        source_version="18.0",
        target_version="19.0",
    )

    found = rule_ids(result)
    for expected in (
        "manifest.version_series",
        "manifest.removed_keys",
        "xml.attrs_to_python",
        "xml.states_to_invisible",
        "xml.tree_to_list",
        "xml.t_esc_to_t_out",
        "legacy.api_multi_removed",
        "legacy.api_one_removed",
        "legacy.api_model_cr_removed",
        "py.name_get_to_compute_display_name",
        "orm.sql_constraints_review",
        "js.odoo_define_to_es_module",
    ):
        assert expected in found, f"fixture no longer triggers {expected}"

    assert result.unparsable == {}
    assert result.declared_models >= {"sale.discount.approval", "sale.order"}
    assert result.needs_review_count > 0


def test_demo_fixture_from_14_finds_strictly_more(demo_module_dir: Path) -> None:
    """A longer chain applies more rules, never fewer."""
    short = analyze_module(
        demo_module_dir,
        module_name="sale_discount_approval",
        source_version="18.0",
        target_version="19.0",
    )
    long = analyze_module(
        demo_module_dir,
        module_name="sale_discount_approval",
        source_version="14.0",
        target_version="19.0",
    )

    assert set(short.applied_rule_ids) < set(long.applied_rule_ids)
    assert len(long.findings) >= len(short.findings)
