"""Tests for the deterministic transformer.

Three things matter here and each has its own section: the edit is *correct*, the
surrounding formatting is *preserved* (or diffs become unreviewable), and a fix
that cannot be made faithfully *declines* instead of guessing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from lxml import etree

from app.kb import fixes
from app.kb.rules import AnalysisContext
from app.models import FindingStatus
from app.pipeline.analyzer import analyze_module
from app.pipeline.transformer import (
    finding_status_after,
    sha256_text,
    transform_module,
)
from tests.test_analyzer import MANIFEST, build_module


def context(source: str = "18.0", target: str = "19.0") -> AnalysisContext:
    from app.config import plan_hops

    return AnalysisContext(
        module_name="probe",
        source_version=source,
        target_version=target,
        hops=plan_hops(source, target),
    )


def run(module: Path, source: str = "18.0", target: str = "19.0"):
    return transform_module(
        module, module_name=module.name, source_version=source, target_version=target
    )


def read(module: Path, rel: str) -> str:
    return (module / rel).read_text(encoding="utf-8")


# ======================================================== attrs and states =====


@pytest.mark.parametrize(
    "attrs,expected",
    [
        ("{'invisible': [('state', '!=', 'draft')]}", 'invisible="state != \'draft\'"'),
        ("{'readonly': [('state', '=', 'done')]}", 'readonly="state == \'done\'"'),
        ("{'required': [('amount', '>', 0)]}", 'required="amount &gt; 0"'),
        (
            "{'invisible': [('partner_id', '=', False)]}",
            'invisible="not partner_id"',
        ),
        (
            "{'column_invisible': [('parent.state', '=', 'done')]}",
            "column_invisible=\"parent.state == 'done'\"",
        ),
    ],
)
def test_attrs_single_modifier(attrs: str, expected: str) -> None:
    source = f'<odoo><form><field name="x" attrs="{attrs}"/></form></odoo>'

    result = fixes.fix_attrs_to_python(source, context())

    assert result.applied == 1
    assert result.declined == []
    # The '>' inside the expression must be entity-escaped to stay valid XML.
    plain = result.text.replace("&gt;", ">")
    assert expected.replace("&gt;", ">") in plain
    assert "attrs=" not in result.text
    etree.fromstring(result.text.encode())  # still well-formed


def test_attrs_multiple_modifiers_are_all_emitted() -> None:
    source = (
        '<odoo><form><field name="x" '
        "attrs=\"{'invisible': [('a', '=', 1)], 'readonly': [('b', '=', 2)]}\"/>"
        "</form></odoo>"
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert 'invisible="a == 1"' in result.text
    assert 'readonly="b == 2"' in result.text


def test_attrs_nested_domain_uses_the_translator() -> None:
    source = (
        '<odoo><form><field name="x" attrs="'
        "{'invisible': ['|', ('a', '=', 1), '&amp;', ('b', '=', 2), ('c', '=', 3)]}"
        '"/></form></odoo>'
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert 'invisible="a == 1 or b == 2 and c == 3"' in result.text


def test_attrs_combines_with_an_existing_modifier() -> None:
    """Either condition hiding the element must still hide it."""
    source = (
        '<odoo><form><field name="x" invisible="a == 1" '
        "attrs=\"{'invisible': [('b', '=', 2)]}\"/></form></odoo>"
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert result.applied == 1
    assert 'invisible="(a == 1) or (b == 2)"' in result.text
    assert result.text.count("invisible=") == 1


def test_attrs_preserves_surrounding_attributes_and_indentation() -> None:
    source = (
        '<odoo>\n'
        '  <form>\n'
        '    <field name="x"\n'
        '           widget="badge"\n'
        '           attrs="{\'invisible\': [(\'a\', \'=\', 1)]}"\n'
        '           string="X"/>\n'
        '  </form>\n'
        '</odoo>\n'
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert 'widget="badge"' in result.text
    assert 'string="X"' in result.text
    # Indentation and line structure are untouched.
    assert result.text.count("\n") == source.count("\n")
    assert '           invisible="a == 1"' in result.text


def test_attrs_declines_untranslatable_operator() -> None:
    source = (
        '<odoo><form><field name="x" '
        "attrs=\"{'invisible': [('name', 'ilike', 'x')]}\"/></form></odoo>"
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert result.applied == 0
    assert result.text == source, "declining must leave the source untouched"
    assert any("search operator" in reason for reason in result.declined)


def test_attrs_declines_unknown_modifier_key() -> None:
    source = (
        '<odoo><form><field name="x" '
        "attrs=\"{'nonsense': [('a', '=', 1)]}\"/></form></odoo>"
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert result.applied == 0
    assert result.text == source
    assert any("nonsense" in reason for reason in result.declined)


def test_attrs_in_a_comment_is_not_rewritten() -> None:
    """The demo fixture has exactly this in its explanatory header."""
    source = (
        "<odoo>\n"
        "  <!-- exercises attrs=\"{'invisible': [('a','=',1)]}\" -->\n"
        '  <form><field name="x" attrs="{\'readonly\': [(\'b\', \'=\', 2)]}"/></form>\n'
        "</odoo>\n"
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert result.applied == 1
    assert "exercises attrs=" in result.text, "the comment must survive verbatim"
    assert 'readonly="b == 2"' in result.text


def test_attrs_value_containing_gt_is_parsed_not_truncated() -> None:
    """A regex looking for the next '>' would break on this."""
    source = (
        '<odoo><form><field name="x" '
        "attrs=\"{'invisible': [('amount', '&gt;', 100)]}\" string=\"Amt\"/>"
        "</form></odoo>"
    )

    result = fixes.fix_attrs_to_python(source, context())

    assert result.applied == 1
    assert 'string="Amt"' in result.text
    assert "amount &gt; 100" in result.text


def test_states_becomes_invisible() -> None:
    source = '<odoo><form><header><button name="go" states="draft,sent"/></header></form></odoo>'

    result = fixes.fix_states_to_invisible(source, context())

    assert result.applied == 1
    assert "invisible=\"state not in ('draft', 'sent')\"" in result.text
    assert "states=" not in result.text


def test_states_single_value_keeps_tuple_comma() -> None:
    source = '<odoo><form><button name="go" states="draft"/></form></odoo>'

    result = fixes.fix_states_to_invisible(source, context())

    assert "invisible=\"state not in ('draft',)\"" in result.text


def test_states_merges_into_existing_invisible() -> None:
    source = (
        '<odoo><form><button name="go" invisible="not flag" states="draft"/></form></odoo>'
    )

    result = fixes.fix_states_to_invisible(source, context())

    assert "states=" not in result.text
    assert "(not flag) or (state not in ('draft',))" in result.text


# ================================================== the tree -> list rename ====


def test_tree_becomes_list_including_close_tag() -> None:
    source = (
        '<odoo><record id="v" model="ir.ui.view"><field name="arch" type="xml">\n'
        '  <tree string="Things" editable="bottom">\n'
        '    <field name="name"/>\n'
        "  </tree>\n"
        "</field></record></odoo>"
    )

    result = fixes.fix_tree_to_list(source, context())

    assert result.applied == 1
    assert '<list string="Things" editable="bottom">' in result.text
    assert "</list>" in result.text
    assert "tree" not in result.text
    etree.fromstring(result.text.encode())


def test_tree_rename_does_not_touch_similar_names() -> None:
    source = '<odoo><treeview/><field name="tree_id"/><tree/></odoo>'

    result = fixes.fix_tree_to_list(source, context())

    assert "<treeview/>" in result.text
    assert 'name="tree_id"' in result.text
    assert "<list/>" in result.text


def test_xpath_tree_step_is_rewritten() -> None:
    source = (
        '<odoo><xpath expr="//field[@name=\'line_ids\']/tree" position="inside"/></odoo>'
    )

    result = fixes.fix_tree_in_xpath(source, context())

    assert result.applied == 1
    assert "/list" in result.text
    assert "line_ids" in result.text


def test_xpath_tree_inside_a_predicate_is_left_alone() -> None:
    """`[@name='tree']` is a field called tree, not the view type."""
    source = '<odoo><xpath expr="//field[@name=\'tree\']" position="after"/></odoo>'

    result = fixes.fix_tree_in_xpath(source, context())

    assert result.applied == 0
    assert result.text == source
    assert any("predicate" in reason for reason in result.declined)


def test_view_mode_tree_becomes_list_preserving_order() -> None:
    source = (
        "<odoo><record id=\"a\" model=\"ir.actions.act_window\">"
        '<field name="view_mode">tree,kanban,form</field></record></odoo>'
    )

    result = fixes.fix_view_mode_tree_to_list(source, context())

    assert result.applied == 1
    assert ">list,kanban,form<" in result.text


def test_view_mode_without_tree_is_untouched() -> None:
    source = (
        "<odoo><record id=\"a\" model=\"ir.actions.act_window\">"
        '<field name="view_mode">kanban,form</field></record></odoo>'
    )

    result = fixes.fix_view_mode_tree_to_list(source, context())

    assert result.applied == 0
    assert result.text == source


def test_tree_view_ref_key_is_renamed() -> None:
    source = '<odoo><field name="context">{\'tree_view_ref\': \'m.v\'}</field></odoo>'

    result = fixes.fix_tree_view_ref_key(source, context())

    assert result.applied == 1
    assert "list_view_ref" in result.text
    assert "'m.v'" in result.text


# ================================================== QWeb output directives =====


def test_t_esc_becomes_t_out_preserving_options() -> None:
    source = (
        "<odoo><template id=\"t\">"
        "<span t-esc=\"doc.amount\" t-options='{\"widget\": \"monetary\"}'/>"
        "</template></odoo>"
    )

    result = fixes.fix_t_esc_to_t_out(source, context())

    assert result.applied == 1
    assert 't-out="doc.amount"' in result.text
    assert "t-options=" in result.text


def test_t_raw_becomes_t_out() -> None:
    source = '<odoo><template id="t"><div t-raw="doc.body"/></template></odoo>'

    result = fixes.fix_t_raw_to_t_out(source, context())

    assert result.applied == 1
    assert 't-out="doc.body"' in result.text


def test_rename_declines_when_both_attributes_present() -> None:
    source = '<odoo><span t-esc="a" t-out="b"/></odoo>'

    result = fixes.fix_t_esc_to_t_out(source, context())

    assert result.applied == 0
    assert result.text == source


def test_openerp_root_becomes_odoo() -> None:
    source = '<openerp>\n  <data>\n    <record id="a" model="m"/>\n  </data>\n</openerp>\n'

    result = fixes.fix_openerp_xml_root(source, context())

    assert result.applied == 1
    assert result.text.startswith("<odoo>")
    assert result.text.rstrip().endswith("</odoo>")
    assert "<data>" in result.text


# ============================================================ Python fixes =====


def test_api_multi_line_is_deleted() -> None:
    source = (
        "from odoo import api, models\n"
        "\n"
        "\n"
        "class M(models.Model):\n"
        "    _name = 'm'\n"
        "\n"
        "    @api.multi\n"
        "    def action(self):\n"
        "        return True\n"
    )

    result = fixes.fix_drop_api_multi(source, context())

    assert result.applied == 1
    assert "@api.multi" not in result.text
    assert "    def action(self):" in result.text
    assert result.text.count("\n") == source.count("\n") - 1


def test_multiple_api_multi_decorators_all_removed() -> None:
    source = (
        "from odoo import api, models\n"
        "\n"
        "\n"
        "class M(models.Model):\n"
        "    @api.multi\n"
        "    def a(self):\n"
        "        pass\n"
        "\n"
        "    @api.multi\n"
        "    def b(self):\n"
        "        pass\n"
    )

    result = fixes.fix_drop_api_multi(source, context())

    assert result.applied == 2
    assert "@api.multi" not in result.text
    assert "def a(self):" in result.text and "def b(self):" in result.text


def test_api_one_inserts_ensure_one_with_matching_indentation() -> None:
    source = (
        "from odoo import api, models\n"
        "\n"
        "\n"
        "class M(models.Model):\n"
        "    @api.one\n"
        "    def action(self):\n"
        "        return self.id\n"
    )

    result = fixes.fix_api_one(source, context())

    assert result.applied == 1
    assert "@api.one" not in result.text
    assert "        self.ensure_one()\n        return self.id\n" in result.text


def test_api_one_inserts_after_a_docstring() -> None:
    """A docstring must remain the first statement."""
    source = (
        "from odoo import api, models\n"
        "\n"
        "\n"
        "class M(models.Model):\n"
        "    @api.one\n"
        "    def action(self):\n"
        '        """Do the thing."""\n'
        "        return self.id\n"
    )

    result = fixes.fix_api_one(source, context())

    lines = result.text.splitlines()
    docstring_index = lines.index('        """Do the thing."""')
    assert lines[docstring_index + 1].strip() == "self.ensure_one()"


def test_api_one_does_not_double_up_an_existing_guard() -> None:
    source = (
        "from odoo import api, models\n"
        "\n"
        "\n"
        "class M(models.Model):\n"
        "    @api.one\n"
        "    def action(self):\n"
        "        self.ensure_one()\n"
        "        return self.id\n"
    )

    result = fixes.fix_api_one(source, context())

    assert result.text.count("ensure_one()") == 1
    assert "@api.one" not in result.text
    assert any("already calls" in reason for reason in result.declined)


def test_openerp_import_is_rewritten_only_on_import_lines() -> None:
    source = (
        "from openerp import models\n"
        "import openerp.tools\n"
        "\n"
        "# openerp used to be the package name\n"
        "NOTE = 'openerp'\n"
    )

    result = fixes.fix_openerp_import(source, context())

    assert "from odoo import models" in result.text
    assert "import odoo.tools" in result.text
    # A mention in a comment or string is not an import.
    assert "# openerp used to be" in result.text
    assert "NOTE = 'openerp'" in result.text


def test_field_size_kwarg_is_stripped() -> None:
    source = (
        "from odoo import fields, models\n"
        "\n"
        "\n"
        "class M(models.Model):\n"
        "    code = fields.Char(string='Code', size=64, required=True)\n"
    )

    result = fixes.fix_field_size_kwarg(source, context())

    assert result.applied == 1
    assert "size=" not in result.text
    assert "string='Code'" in result.text
    assert "required=True" in result.text


def test_field_size_kwarg_last_argument_leaves_valid_syntax() -> None:
    import ast

    source = (
        "from odoo import fields, models\n"
        "\n"
        "\n"
        "class M(models.Model):\n"
        "    code = fields.Char('Code', size=64)\n"
    )

    result = fixes.fix_field_size_kwarg(source, context())

    assert "size=" not in result.text
    ast.parse(result.text)  # must still parse


# ================================================================= manifest ====


@pytest.mark.parametrize(
    "current,expected",
    [
        ("18.0.1.0.0", "19.0.1.0.0"),
        ("16.0.2.3.4", "19.0.2.3.4"),
        ("1.0.0", "19.0.1.0.0"),
        ("1.0", "19.0.1.0.0"),
    ],
)
def test_manifest_version_series_is_rewritten(current: str, expected: str) -> None:
    source = '{\n    "name": "P",\n    "version": "%s",\n}\n' % current

    result = fixes.fix_manifest_version(source, context())

    assert result.applied == 1
    assert f'"version": "{expected}"' in result.text


def test_manifest_version_preserves_the_module_version_part() -> None:
    """History must survive: only the series prefix changes."""
    source = '{"version": "16.0.7.2.1"}'

    result = fixes.fix_manifest_version(source, context())

    assert '"19.0.7.2.1"' in result.text


def test_manifest_version_already_correct_is_a_no_op() -> None:
    source = '{"version": "19.0.1.0.0"}'

    result = fixes.fix_manifest_version(source, context())

    assert result.applied == 0
    assert result.text == source


def test_manifest_version_declines_unrecognised_string() -> None:
    source = '{"version": "banana"}'

    result = fixes.fix_manifest_version(source, context())

    assert result.applied == 0
    assert result.text == source
    assert result.declined


def test_removed_manifest_keys_are_deleted() -> None:
    import ast

    source = (
        "{\n"
        '    "name": "P",\n'
        '    "version": "19.0.1.0.0",\n'
        '    "active": False,\n'
        '    "qweb": ["static/src/xml/t.xml"],\n'
        '    "installable": True,\n'
        "}\n"
    )

    result = fixes.fix_manifest_removed_keys(source, context())

    assert result.applied == 2
    manifest = ast.literal_eval(result.text)
    assert "active" not in manifest and "qweb" not in manifest
    assert manifest["name"] == "P"
    assert manifest["installable"] is True


def test_init_xml_is_not_deleted_because_it_holds_file_paths() -> None:
    """Deleting it would silently drop data files from the module."""
    source = '{\n    "name": "P",\n    "init_xml": ["views/v.xml"],\n}\n'

    result = fixes.fix_manifest_removed_keys(source, context())

    assert result.applied == 0
    assert "init_xml" in result.text
    assert any("merged into" in reason for reason in result.declined)


# ============================================================== transformer ====


def test_transformer_writes_files_and_records_hashes(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                '<odoo><record id="v" model="ir.ui.view"><field name="arch" type="xml">'
                '<tree><field name="x" attrs="{\'invisible\': [(\'a\', \'=\', 1)]}"/></tree>'
                "</field></record></odoo>"
            )
        },
    )
    before = read(module, "views/v.xml")

    result = run(module)

    after = read(module, "views/v.xml")
    assert after != before
    assert "views/v.xml" in result.modified_files
    assert "<list>" in after
    assert 'invisible="a == 1"' in after

    for fix in result.applied:
        if fix.file_path != "views/v.xml":
            continue
        assert len(fix.old_hash) == 64 and len(fix.new_hash) == 64
        assert fix.old_hash != fix.new_hash
    # The final hash of the last applied fix matches the file on disk.
    final = [f for f in result.applied if f.file_path == "views/v.xml"][-1]
    assert final.new_hash == sha256_text(after)


def test_transformer_produces_audit_rows(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'm'\n\n"
                "    @api.multi\n"
                "    def action(self):\n"
                "        return True\n"
            )
        },
    )

    changes = run(module).to_changes(attempt_no=2)

    assert changes
    row = next(c for c in changes if c.kb_rule_id == "legacy.api_multi_removed")
    assert row.source.value == "rule"
    assert row.attempt_no == 2
    assert "legacy.api_multi_removed" in row.rationale
    assert len(row.old_hash) == 64


def test_transformer_queues_unfixable_rules_for_the_ai(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "models/m.py": (
                "from odoo import models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'm'\n\n"
                "    def name_get(self):\n"
                "        return [(r.id, r.name) for r in self]\n"
            )
        },
    )

    result = run(module)

    queued = [p for p in result.pending_ai if p.rule_id.startswith("py.name_get")]
    assert queued, "a semantic rewrite must be queued, not silently skipped"
    assert queued[0].ai_context, "the AI needs instructions"
    assert queued[0].line_start


def test_transformer_leaves_untouched_files_alone(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            "__manifest__.py": '{"name": "P", "version": "19.0.1.0.0"}',
            "models/clean.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'm'\n\n"
                "    @api.model_create_multi\n"
                "    def create(self, vals_list):\n"
                "        return super().create(vals_list)\n"
            ),
        },
    )
    before = read(module, "models/clean.py")

    result = run(module)

    assert result.modified_files == set()
    assert read(module, "models/clean.py") == before


def test_only_files_restricts_the_pass(tmp_path: Path) -> None:
    """The self-correction loop re-transforms just the blamed file."""
    module = build_module(
        tmp_path,
        {
            "views/a.xml": '<odoo><form><field name="x" states="draft"/></form></odoo>',
            "views/b.xml": '<odoo><form><field name="y" states="draft"/></form></odoo>',
        },
    )

    result = transform_module(
        module,
        module_name="probe",
        source_version="18.0",
        target_version="19.0",
        only_files={"views/a.xml"},
    )

    assert result.modified_files == {"views/a.xml"}
    assert "states=" not in read(module, "views/a.xml")
    assert "states=" in read(module, "views/b.xml")


def test_transform_is_idempotent(tmp_path: Path) -> None:
    """Running twice must not change anything the second time."""
    module = build_module(
        tmp_path,
        {
            "views/v.xml": (
                "<odoo><record id=\"v\" model=\"ir.ui.view\"><field name=\"arch\" type=\"xml\">"
                "<tree><field name=\"x\" attrs=\"{'invisible': [('a', '=', 1)]}\"/></tree>"
                "</field></record></odoo>"
            ),
            "models/m.py": (
                "from odoo import api, models\n\n\n"
                "class M(models.Model):\n"
                "    _name = 'm'\n\n"
                "    @api.multi\n"
                "    def action(self):\n"
                "        return True\n"
            ),
        },
    )

    run(module)
    snapshot = {p: read(module, p) for p in ("views/v.xml", "models/m.py")}
    second = run(module)

    assert second.modified_files == set()
    for path, text in snapshot.items():
        assert read(module, path) == text


def test_a_crashing_fix_does_not_corrupt_the_file(tmp_path: Path) -> None:
    from app.kb.rules import Rule, RuleRegistry, RuleScope
    from app.models import Confidence, Detector

    def detect(_parsed, _source, _context):
        from app.kb.rules import RawFinding

        yield RawFinding(line_start=1, message="boom")

    def explode(_text, _context):
        raise RuntimeError("fix bug")

    registry = RuleRegistry()
    registry.register(
        Rule(
            id="test.crashing_fix",
            category="c",
            detector=Detector.AST,
            pattern_description="always crashes",
            confidence=Confidence.HIGH,
            detect=detect,
            scope=RuleScope.SWEEP,
            applies_from="14.0",
            mechanical_fix=explode,
        )
    )
    module = build_module(tmp_path, {"models/m.py": "x = 1\n"})
    before = read(module, "models/m.py")

    result = transform_module(
        module,
        module_name="probe",
        source_version="18.0",
        target_version="19.0",
        registry=registry,
    )

    assert read(module, "models/m.py") == before
    assert any("fix bug" in p.reason for p in result.pending_ai)


def test_declined_occurrences_become_pending_not_silence(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {
            # Already on the target series so the manifest fix stays quiet and
            # only the view under test could be modified.
            "__manifest__.py": '{"name": "P", "version": "19.0.1.0.0"}',
            "views/v.xml": (
                '<odoo><form><field name="x" '
                "attrs=\"{'invisible': [('name', 'ilike', 'x')]}\"/></form></odoo>"
            ),
        },
    )

    result = run(module)

    assert result.modified_files == set()
    assert any(p.rule_id == "xml.attrs_to_python" for p in result.pending_ai)


# --- finding status reconciliation ---


def test_status_is_auto_fixed_when_the_rule_edited_the_file(tmp_path: Path) -> None:
    module = build_module(
        tmp_path,
        {"views/v.xml": '<odoo><form><field name="x" states="draft"/></form></odoo>'},
    )

    result = run(module)

    assert finding_status_after(
        result, "xml.states_to_invisible", "views/v.xml", always_review=False
    ) is FindingStatus.AUTO_FIXED


def test_always_review_wins_over_a_successful_edit(tmp_path: Path) -> None:
    """A rewrite the sandbox cannot prove is still a human's problem."""
    module = build_module(
        tmp_path,
        {"report/r.xml": '<odoo><template id="t"><div t-raw="doc.body"/></template></odoo>'},
    )

    result = run(module)

    assert "t-out" in read(module, "report/r.xml")
    assert finding_status_after(
        result, "xml.t_raw_to_t_out", "report/r.xml", always_review=True
    ) is FindingStatus.NEEDS_REVIEW


# ============================================================== demo fixture ====


def test_demo_fixture_transforms_to_valid_parsable_files(
    demo_module_dir: Path, tmp_path: Path
) -> None:
    """End to end on the exhibition artifact: every file must still parse."""
    import ast
    import shutil

    work = tmp_path / "sale_discount_approval"
    shutil.copytree(demo_module_dir, work)

    result = transform_module(
        work,
        module_name="sale_discount_approval",
        source_version="18.0",
        target_version="19.0",
    )

    assert result.change_count > 8
    assert result.modified_files

    for path in work.rglob("*.py"):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for path in work.rglob("*.xml"):
        etree.fromstring(path.read_bytes())

    manifest = ast.literal_eval((work / "__manifest__.py").read_text(encoding="utf-8"))
    assert manifest["version"] == "19.0.1.0.0"
    assert "qweb" not in manifest
    assert "active" not in manifest
    assert manifest["depends"] == ["base", "sale_management"]

    # Assert on the parsed tree, not the raw text: the fixture's explanatory
    # comment mentions <tree> and attrs=, and a comment must survive verbatim.
    views_path = work / "views" / "discount_approval_views.xml"
    root = etree.fromstring(views_path.read_bytes())
    assert root.xpath("//tree") == [], "a real <tree> element survived"
    assert root.xpath("//list"), "no <list> element was produced"
    assert root.xpath("//*[@attrs]") == []
    assert root.xpath("//*[@states]") == []
    assert root.xpath("//*[@invisible]")

    views = views_path.read_text(encoding="utf-8")
    assert "<tree> root tag" in views, "the explanatory comment must be untouched"

    report_root = etree.fromstring(
        (work / "report" / "discount_report.xml").read_bytes()
    )
    assert report_root.xpath("//*[@t-esc]") == []
    assert report_root.xpath("//*[@t-out]")

    # Again via the AST: the docstrings legitimately *mention* @api.multi.
    from app.kb.detectors import iter_decorated

    for path in work.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        removed = frozenset({"api.multi", "api.one", "api.model_cr"})
        assert list(iter_decorated(tree, removed)) == [], (
            f"a removed decorator survived in {path.name}"
        )

    models = (work / "models" / "sale_order.py").read_text(encoding="utf-8")
    assert "def action_request_discount_approval(self):" in models
    # @api.one becomes an explicit single-record guard, not a silent deletion.
    approval = (work / "models" / "discount_approval.py").read_text(encoding="utf-8")
    assert "self.ensure_one()" in approval


def test_demo_fixture_reanalysis_after_transform_drops_fixed_findings(
    demo_module_dir: Path, tmp_path: Path
) -> None:
    """The proof the fixes work: re-analysing finds far fewer issues."""
    import shutil

    work = tmp_path / "sale_discount_approval"
    shutil.copytree(demo_module_dir, work)

    before = analyze_module(
        work,
        module_name="sale_discount_approval",
        source_version="18.0",
        target_version="19.0",
    )
    transform_module(
        work,
        module_name="sale_discount_approval",
        source_version="18.0",
        target_version="19.0",
    )
    after = analyze_module(
        work,
        module_name="sale_discount_approval",
        source_version="18.0",
        target_version="19.0",
    )

    assert len(after.findings) < len(before.findings)

    mechanical_rules = {
        "xml.attrs_to_python",
        "xml.states_to_invisible",
        "xml.tree_to_list",
        "xml.t_esc_to_t_out",
        "legacy.api_multi_removed",
        "manifest.version_series",
        "manifest.removed_keys",
    }
    remaining = {f.kb_rule_id for f in after.findings}
    assert not (mechanical_rules & remaining), (
        f"mechanically fixable issues survived: {mechanical_rules & remaining}"
    )

    # What remains is exactly the work that needs judgement.
    assert "py.name_get_to_compute_display_name" in remaining
    assert "js.odoo_define_to_es_module" in remaining


# --- Odoo 19: the search-view Group By wrapper -----------------------------------
#
# Found by the sandbox, not by review: Odoo 19's RelaxNG rejects `expand` AND
# `string` on a <group> inside <search>, and expects <field> children. The
# classic Group By wrapper is invalid three ways over and aborts the install.

SEARCH_WITH_GROUP_BY = """<odoo>
  <record id="v" model="ir.ui.view">
    <field name="arch" type="xml">
      <search string="Approvals">
        <field name="name"/>
        <filter name="pending" string="Pending" domain="[('state','=','draft')]"/>
        <group expand="0" string="Group By">
          <filter name="by_state" string="Status" context="{'group_by': 'state'}"/>
          <filter name="by_user" string="User" context="{'group_by': 'user_id'}"/>
        </group>
      </search>
    </field>
  </record>
</odoo>
"""


def _apply(fix, source: str):
    return fix(source, context())


def test_group_by_wrapper_is_unwrapped_and_filters_survive() -> None:
    from app.kb.fixes import fix_search_group_by_unwrap

    result = _apply(fix_search_group_by_unwrap, SEARCH_WITH_GROUP_BY)

    assert result.applied == 1
    assert result.declined == []
    tree = etree.fromstring(result.text.encode("utf-8"))
    search = tree.find(".//search")
    # The wrapper is gone...
    assert search.find("group") is None
    assert "expand=" not in result.text
    # ...and every filter it held is now a direct child, in order.
    names = [f.get("name") for f in search.findall("filter")]
    assert names == ["pending", "by_state", "by_user"]
    # The group-by contexts must be untouched -- they are the whole point.
    assert "{'group_by': 'state'}" in result.text
    assert "{'group_by': 'user_id'}" in result.text


def test_a_group_holding_fields_is_declined_not_unwrapped() -> None:
    """Unwrapping real layout would silently change the UI."""
    from app.kb.fixes import fix_search_group_by_unwrap

    source = """<odoo>
  <record id="v" model="ir.ui.view">
    <field name="arch" type="xml">
      <search string="S">
        <group string="Details">
          <field name="partner_id"/>
        </group>
      </search>
    </field>
  </record>
</odoo>
"""
    result = _apply(fix_search_group_by_unwrap, source)

    assert result.applied == 0
    assert result.changed is False
    assert result.text == source, "a declined fix must not touch the file"
    assert result.declined and "needs a human" in result.declined[0]


def test_form_view_groups_are_never_touched() -> None:
    """Only <search> descendants are in scope; form groups are layout."""
    from app.kb.fixes import fix_search_group_by_unwrap

    source = """<odoo>
  <record id="v" model="ir.ui.view">
    <field name="arch" type="xml">
      <form>
        <group name="left">
          <field name="a"/>
        </group>
      </form>
    </field>
  </record>
</odoo>
"""
    result = _apply(fix_search_group_by_unwrap, source)

    assert result.applied == 0
    assert result.text == source


def test_the_rule_only_fires_when_landing_on_19_or_later() -> None:
    """A 17->18 job must not strip a wrapper Odoo 18 still accepts."""
    from app.kb.rules import load_rules

    registry = load_rules()
    rule = next(r for r in registry.all() if r.id == "xml.search_group_by_unwrap")

    assert rule.applies_from == "19.0"
    assert rule.id in {r.id for r in registry.for_context(context("18.0", "19.0"))}
    assert rule.id not in {r.id for r in registry.for_context(context("17.0", "18.0"))}
