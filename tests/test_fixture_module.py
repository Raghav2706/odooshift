"""Guards on the demo fixture module.

The fixture is both a pytest input and the exhibition demo artifact. These tests
assert the deliberate breakages are still present, so a well-meaning cleanup of
the fixture can't silently make the analyzer tests vacuous.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from lxml import etree


@pytest.fixture
def manifest_source(demo_module_dir: Path) -> str:
    return (demo_module_dir / "__manifest__.py").read_text(encoding="utf-8")


def test_module_layout(demo_module_dir: Path) -> None:
    expected = [
        "__init__.py",
        "__manifest__.py",
        "models/__init__.py",
        "models/discount_approval.py",
        "models/sale_order.py",
        "report/discount_report.xml",
        "security/ir.model.access.csv",
        "static/src/js/discount_widget.js",
        "static/src/xml/discount_widget.xml",
        "views/discount_approval_views.xml",
        "views/sale_order_views.xml",
    ]
    actual = sorted(
        p.relative_to(demo_module_dir).as_posix()
        for p in demo_module_dir.rglob("*")
        if p.is_file()
    )
    assert actual == expected


def test_manifest_is_literal_evaluable(manifest_source: str) -> None:
    """The analyzer must never exec a manifest -- literal_eval has to suffice."""
    manifest = ast.literal_eval(
        ast.parse(manifest_source, mode="exec").body[-1].value  # type: ignore[arg-type]
    )

    assert manifest["version"] == "18.0.1.0.0"
    assert manifest["depends"] == ["base", "sale_management"]
    # Removed manifest keys the manifest rules must flag.
    assert "qweb" in manifest
    assert "active" in manifest
    assert "assets" in manifest


def test_python_files_parse(demo_module_dir: Path) -> None:
    for path in demo_module_dir.rglob("*.py"):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_xml_files_parse(demo_module_dir: Path) -> None:
    for path in demo_module_dir.rglob("*.xml"):
        etree.fromstring(path.read_bytes())


def test_deprecated_decorators_present(demo_module_dir: Path) -> None:
    sources = {
        path.name: path.read_text(encoding="utf-8")
        for path in (demo_module_dir / "models").glob("*.py")
    }

    assert "@api.multi" in sources["sale_order.py"]
    assert "@api.multi" in sources["discount_approval.py"]
    assert "@api.one" in sources["discount_approval.py"]
    assert "@api.model_cr" in sources["discount_approval.py"]


def test_name_get_overrides_present(demo_module_dir: Path) -> None:
    for name in ("sale_order.py", "discount_approval.py"):
        source = (demo_module_dir / "models" / name).read_text(encoding="utf-8")
        assert "def name_get(self):" in source


def test_field_states_kwarg_present(demo_module_dir: Path) -> None:
    source = (demo_module_dir / "models" / "sale_order.py").read_text(encoding="utf-8")
    assert "states={" in source


def test_sql_constraints_present(demo_module_dir: Path) -> None:
    for name in ("sale_order.py", "discount_approval.py"):
        source = (demo_module_dir / "models" / name).read_text(encoding="utf-8")
        if name == "discount_approval.py":
            assert "_sql_constraints" in source


def test_views_still_use_tree_root(demo_module_dir: Path) -> None:
    for path in (demo_module_dir / "views").glob("*.xml"):
        tree = etree.fromstring(path.read_bytes())
        arch_roots = tree.xpath("//field[@name='arch']/*")
        assert arch_roots, f"no view arch found in {path.name}"
    combined = "\n".join(
        p.read_text(encoding="utf-8") for p in (demo_module_dir / "views").glob("*.xml")
    )
    assert "<tree " in combined
    assert "view_mode\">tree,form" in combined


def test_views_use_attrs_and_states(demo_module_dir: Path) -> None:
    combined = "\n".join(
        p.read_text(encoding="utf-8") for p in (demo_module_dir / "views").glob("*.xml")
    )

    assert "attrs=" in combined
    assert "states=" in combined
    assert "column_invisible" in combined
    # Domain operators the translator has to handle.
    for operator in ("'|'", "'&amp;'", "'not in'", "'in'", "'!='", "&gt;", "&lt;="):
        assert operator in combined, f"missing domain operator {operator}"


def test_qweb_templates_use_t_esc(demo_module_dir: Path) -> None:
    report = (demo_module_dir / "report" / "discount_report.xml").read_text(
        encoding="utf-8"
    )
    widget = (
        demo_module_dir / "static" / "src" / "xml" / "discount_widget.xml"
    ).read_text(encoding="utf-8")

    assert "t-esc=" in report
    assert "t-esc=" in widget
    assert "t-out=" not in report


def test_legacy_js_uses_odoo_define(demo_module_dir: Path) -> None:
    source = (
        demo_module_dir / "static" / "src" / "js" / "discount_widget.js"
    ).read_text(encoding="utf-8")

    assert "odoo.define(" in source
    assert "require('web.AbstractField')" in source


def test_security_csv_is_well_formed(demo_module_dir: Path) -> None:
    import csv

    path = demo_module_dir / "security" / "ir.model.access.csv"
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    expected_columns = {
        "id",
        "name",
        "model_id:id",
        "group_id:id",
        "perm_read",
        "perm_write",
        "perm_create",
        "perm_unlink",
    }
    for row in rows:
        assert set(row) == expected_columns
        assert row["model_id:id"] == "model_sale_discount_approval"
