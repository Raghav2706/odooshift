"""Tests for the Odoo.sh instance upgrade (``app.upgrade``).

No test reaches a network or an Odoo server: the reader and the OCA fetcher are
replaced with in-memory fakes.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.upgrade import cli
from app.upgrade.code_migration import migrate_modules
from app.upgrade.inventory import (
    ModuleRecord,
    Responsibility,
    build_inventory,
    classify,
    major_version,
)
from app.upgrade.oca import OcaStatus, check_oca
from app.upgrade.odoo_rpc import OdooConnection, OdooRpcError, XmlRpcOdooReader
from app.upgrade.profiles import ZAFCO
from app.upgrade.repo_scan import scan_repository
from app.upgrade.report import render_plan, render_verification
from app.upgrade.snapshot import (
    COUNT,
    METRICS,
    Snapshot,
    Verdict,
    compare,
    format_cutoff,
    measure_drift,
    parse_cutoff,
    take_snapshot,
)

from tests.conftest import DEMO_MODULE_DIR, DEMO_MODULE_NAME

# Shapes copied from real ir.module.module rows.
ROWS = [
    {"name": "account_accountant", "author": "Odoo S.A.", "license": "OEEL-1",
     "installed_version": "17.0.1.1", "state": "installed", "website": False},
    {"name": "sale", "author": "Odoo S.A.", "license": "LGPL-3",
     "installed_version": "17.0.1.2", "state": "installed", "website": ""},
    {"name": "zafco_stock", "author": "Zafco", "license": "AGPL-3",
     "installed_version": "17.0.1.0", "state": "installed", "website": ""},
    {"name": "merge_picking_zafco", "author": "", "license": "OPL-1",
     "installed_version": "17.0.1.0", "state": "installed", "website": ""},
    {"name": "oi_workflow_zafco", "author": "Odoo S.A.", "license": "OPL-1",
     "installed_version": "17.0.1.0", "state": "installed", "website": ""},
    {"name": "uncannycs_cr", "author": "Odoo S.A.", "license": "AGPL-3",
     "installed_version": "17.0.14.0.0", "state": "installed", "website": ""},
    {"name": "studio_customization", "author": "ZAFCO INTERNATIONAL LLC",
     "license": "OPL-1", "installed_version": "17.0.1.0", "state": "installed",
     "website": False},
    {"name": "stock_no_negative", "author": "Akretion,Odoo Community Association (OCA)",
     "license": "AGPL-3", "installed_version": "17.0.1.0", "state": "installed",
     "website": "https://github.com/OCA/stock-logistics-workflow"},
    {"name": "hr_attendance_autoclose", "author": "Odoo Community Association (OCA)",
     "license": "AGPL-3", "installed_version": "17.0.1.0", "state": "installed",
     "website": "https://github.com/OCA/hr-attendance"},
    {"name": "mcp_server_odoo", "author": "KSRO Labs", "license": "OPL-1",
     "installed_version": "17.0.4.0.0", "state": "installed", "website": "https://ksrolabs.com"},
    {"name": "mcp_server_odoo_oauth", "author": "KSRO labs", "license": "OPL-1",
     "installed_version": "17.0.1.0.0", "state": "installed", "website": "https://ksrolabs.com"},
    {"name": "oi_base", "author": "Openinside", "license": "OPL-1",
     "installed_version": "17.0.1.1.46", "state": "installed",
     "website": "https://www.open-inside.com"},
    # Real-world oddities: Odoo modules with other authors ...
    {"name": "documents", "author": "Odoo", "license": "OEEL-1",
     "installed_version": "17.0.1.3", "state": "installed", "website": ""},
    {"name": "l10n_de", "author": "openbig.org (http://www.openbig.org)",
     "license": "LGPL-3", "installed_version": "17.0.2.0", "state": "installed",
     "website": ""},
    {"name": "l10n_es_reports", "author": "Spanish Localization Team",
     "license": "OEEL-1", "installed_version": "17.0.4.3", "state": "installed",
     "website": ""},
    # ... custom modules that claim to be Odoo's or kept scaffold placeholders ...
    {"name": "custom_hr_holidays", "author": "Odoo S.A.", "license": "LGPL-3",
     "installed_version": "17.0.1.0", "state": "installed", "website": ""},
    {"name": "account_lvm", "author": "My Company", "license": "LGPL-3",
     "installed_version": "17.0.1.0.0", "state": "installed",
     "website": "https://www.yourcompany.com"},
    {"name": "budget_adjustment", "author": "Your Name", "license": "LGPL-3",
     "installed_version": "17.0.1.0", "state": "installed", "website": ""},
    # ... an OCA module co-authored by Odoo S.A., and an LGPL vendor app.
    {"name": "hr_attendance_reason", "author": "Odoo S.A., Tecnativa, Odoo Community Association (OCA)",
     "license": "LGPL-3", "installed_version": "17.0.1.0", "state": "installed",
     "website": "https://github.com/OCA/hr-attendance"},
    {"name": "ks_barcode_customization", "author": "Ksolves India Ltd.",
     "license": "LGPL-3", "installed_version": "17.0.1.0.0", "state": "installed",
     "website": "https://www.ksolves.com"},
    {"name": "crm", "author": "Odoo S.A.", "license": "LGPL-3",
     "installed_version": False, "state": "uninstalled", "website": ""},
]


def _bucket(name: str) -> Responsibility:
    inventory = build_inventory(ROWS, ZAFCO, source_version="17.0")
    return next(m.responsibility for m in inventory.modules if m.module.name == name)


# --- inventory -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("account_accountant", Responsibility.ODOO),
        ("sale", Responsibility.ODOO),
        ("zafco_stock", Responsibility.OWN),
        ("merge_picking_zafco", Responsibility.OWN),  # fork of a vendor module
        ("oi_workflow_zafco", Responsibility.OWN),
        ("uncannycs_cr", Responsibility.OWN),  # Odoo S.A. author, AGPL licence
        ("studio_customization", Responsibility.OWN),
        ("stock_no_negative", Responsibility.OCA),
        ("hr_attendance_autoclose", Responsibility.OCA),
        ("mcp_server_odoo", Responsibility.VENDOR),
        ("oi_base", Responsibility.VENDOR),
        ("documents", Responsibility.ODOO),
        ("l10n_de", Responsibility.ODOO),
        ("l10n_es_reports", Responsibility.ODOO),
        ("custom_hr_holidays", Responsibility.OWN),
        ("account_lvm", Responsibility.OWN),
        ("budget_adjustment", Responsibility.OWN),
        ("hr_attendance_reason", Responsibility.OCA),
        ("ks_barcode_customization", Responsibility.VENDOR),
    ],
)
def test_classification(name: str, expected: Responsibility) -> None:
    assert _bucket(name) is expected


def test_uninstalled_modules_are_not_planned() -> None:
    inventory = build_inventory(ROWS, ZAFCO, source_version="17.0")
    assert "crm" not in {m.module.name for m in inventory.modules}
    assert sum(inventory.counts().values()) == len(ROWS) - 1


@pytest.mark.parametrize(
    ("author", "licence", "expected"),
    [
        ("PPTS [India] Pvt.Ltd.", "LGPL-3", Responsibility.OWN),
        ("Pragmatic", "LGPL-3", Responsibility.OWN),
        # The same partner's paid store app is still the vendor's.
        ("Pragmatic Techsoft Pvt.Ltd", "OPL-1", Responsibility.VENDOR),
        ("OBS", "LGPL-3", Responsibility.OWN),
        # "obs" must not match inside another vendor's name.
        ("Jobsoft Ltd", "LGPL-3", Responsibility.VENDOR),
    ],
)
def test_partner_built_modules(author: str, licence: str, expected: Responsibility) -> None:
    record = ModuleRecord(name="some_module", author=author, license=licence)
    assert classify(record, ZAFCO).responsibility is expected


def test_without_a_module_list_authors_decide() -> None:
    # Odoo 20 has no bundled list: fall back to the author, and say so.
    inventory = build_inventory(ROWS, ZAFCO, source_version="20.0")
    assert not inventory.standard_list_used
    item = next(m for m in inventory.modules if m.module.name == "custom_hr_holidays")
    assert item.responsibility is Responsibility.ODOO
    assert "judged by author" in item.reason


def test_bundled_lists_cover_shipped_versions() -> None:
    from app.upgrade.inventory import standard_modules

    for version in ("14.0", "15.0", "16.0", "17.0", "18.0", "19.0"):
        names = standard_modules(version)
        assert names and {"base", "sale", "account", "stock"} <= names


def test_ownership_wins_over_odoo_metadata() -> None:
    # A copy of an Odoo module renamed for Zafco is Zafco's to migrate.
    record = ModuleRecord(name="sale_zafco", author="Odoo S.A.", license="LGPL-3")
    assert classify(record, ZAFCO).responsibility is Responsibility.OWN


def test_name_token_is_whole_word() -> None:
    # "zafcolike" must not match the "zafco" token.
    record = ModuleRecord(name="zafcolike_tool", author="Someone", license="OPL-1")
    assert classify(record, ZAFCO).responsibility is Responsibility.VENDOR


def test_oca_repo_read_from_website() -> None:
    inventory = build_inventory(ROWS, ZAFCO, source_version="17.0")
    item = next(m for m in inventory.modules if m.module.name == "stock_no_negative")
    assert item.oca_repo == "stock-logistics-workflow"


def test_vendors_group_case_insensitively() -> None:
    vendors = build_inventory(ROWS, ZAFCO, source_version="17.0").vendors()
    assert [m.module.name for m in vendors["KSRO Labs"]] == [
        "mcp_server_odoo",
        "mcp_server_odoo_oauth",
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("17.0+e", "17.0"), ("saas~17.2", "17.0"), ("18.0-20251201", "18.0")],
)
def test_major_version(raw: str, expected: str) -> None:
    assert major_version(raw) == expected


# --- read-only client ------------------------------------------------------------


def test_client_refuses_write_methods() -> None:
    reader = XmlRpcOdooReader(OdooConnection("https://example.invalid", "db", "u", "k"))
    for method in ("write", "create", "unlink", "action_post"):
        with pytest.raises(OdooRpcError, match="refusing"):
            reader._call("res.partner", method, [], {})


def test_connection_repr_hides_secret() -> None:
    assert "s3cret" not in repr(OdooConnection("https://x", "db", "u", "s3cret"))


# --- repository scan -------------------------------------------------------------


def _module(root: Path, rel: str, version: str = "17.0.1.0") -> None:
    path = root / rel
    path.mkdir(parents=True)
    (path / "__manifest__.py").write_text(
        f"{{'name': 'x', 'version': '{version}', 'depends': ['base']}}",
        encoding="utf-8",
    )


def test_scan_finds_modules_and_prefers_non_submodule_copy(tmp_path: Path) -> None:
    _module(tmp_path, "custom/zafco_stock")
    _module(tmp_path, "vendor/openinside/oi_base", "17.0.9.9")
    _module(tmp_path, "custom/oi_base", "17.0.1.1")
    _module(tmp_path, "custom/zafco_stock/tests/not_a_module")  # nested: ignored
    (tmp_path / ".gitmodules").write_text(
        '[submodule "openinside"]\n\tpath = vendor/openinside\n\turl = x\n',
        encoding="utf-8",
    )

    found = scan_repository(tmp_path)

    assert set(found) == {"zafco_stock", "oi_base"}
    assert found["oi_base"].rel_path == "custom/oi_base"
    assert not found["oi_base"].in_submodule
    assert found["zafco_stock"].version == "17.0.1.0"


def test_scan_does_not_execute_manifest(tmp_path: Path) -> None:
    path = tmp_path / "evil"
    path.mkdir()
    marker = tmp_path / "pwned"
    (path / "__manifest__.py").write_text(
        f"__import__('pathlib').Path({str(marker)!r}).write_text('x')", encoding="utf-8"
    )
    found = scan_repository(tmp_path)
    assert "evil" in found and found["evil"].version == ""
    assert not marker.exists()


# --- OCA -------------------------------------------------------------------------


def test_oca_check_uses_target_branch() -> None:
    inventory = build_inventory(ROWS, ZAFCO, source_version="17.0")
    seen: list[str] = []

    def fake_fetch(url: str) -> int:
        seen.append(url)
        return 200 if "stock_no_negative" in url else 404

    results = {r.module: r for r in check_oca(inventory.modules, "18.0", fetch=fake_fetch)}

    assert results["stock_no_negative"].status is OcaStatus.AVAILABLE
    assert results["hr_attendance_autoclose"].status is OcaStatus.NOT_YET
    assert all("/18.0/" in url for url in seen)
    assert len(seen) == 3  # only the three OCA modules are looked up


# --- snapshots -------------------------------------------------------------------


class FakeReader:
    """Answers read_group from a table of per-company values."""

    def __init__(self, version: str, values: dict, edited: int = 0) -> None:
        self.version = version
        self.values = values  # metric model -> company id -> {measure: value}
        self.edited = edited
        self.domains: list[list] = []

    def server_version(self) -> str:
        return self.version

    def search_read(self, model, domain, fields, *, limit=0, order=None):
        return []

    def search_count(self, model, domain):
        return self.edited

    def read_group(self, model, domain, fields, groupby):
        self.domains.append(domain)
        if model not in self.values:
            raise OdooRpcError(f"Object {model} doesn't exist")
        rows = []
        for cid, measures in self.values[model].items():
            row = {"company_id": [cid, f"Company {cid}"], "__count": measures[COUNT]}
            row.update({k: v for k, v in measures.items() if k != COUNT})
            rows.append(row)
        return rows


def _values(invoice_total: float = 1000.0) -> dict:
    return {
        "account.move": {50: {COUNT: 3, "amount_total_signed": invoice_total}},
        "account.move.line": {50: {COUNT: 9, "debit": 10.0, "credit": 10.0, "balance": 0.0}},
        "sale.order": {50: {COUNT: 2, "amount_total": 500.0}},
        "stock.move": {50: {COUNT: 4, "product_qty": 40.0}},
        "res.partner": {50: {COUNT: 7}},
    }


CUTOFF = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def _snap(reader: FakeReader, label: str) -> Snapshot:
    return take_snapshot(reader, ZAFCO, cutoff=CUTOFF, label=label, database=label)


def test_snapshot_bounds_every_query_by_company_and_cutoff() -> None:
    reader = FakeReader("17.0+e", _values())
    _snap(reader, "before")
    assert len(reader.domains) == len(METRICS)
    for domain in reader.domains:
        assert ["company_id", "in", ZAFCO.company_ids()] in domain
        assert ["create_date", "<=", "2026-12-01 08:00:00"] in domain


def test_snapshot_records_zero_for_companies_without_rows() -> None:
    snapshot = _snap(FakeReader("17.0", _values()), "before")
    assert snapshot.values["sale_orders"]["61"] == {COUNT: 0, "amount_total": 0.0}


def test_missing_app_is_an_error_not_a_crash() -> None:
    values = _values()
    del values["stock.move"]
    snapshot = _snap(FakeReader("17.0", values), "before")
    assert "stock_moves" in snapshot.errors
    assert "stock_moves" not in snapshot.values


def test_identical_totals_pass() -> None:
    before = _snap(FakeReader("17.0", _values()), "before")
    after = _snap(FakeReader("18.0", _values()), "after")
    result = compare(before, after)
    assert result.passed
    assert all(d.verdict is Verdict.MATCH for d in result.differences)


def test_changed_total_fails() -> None:
    before = _snap(FakeReader("17.0", _values(1000.0)), "before")
    after = _snap(FakeReader("18.0", _values(999.0)), "after")
    result = compare(before, after)
    assert not result.passed
    # The fake answers every account.move metric with the same rows, so the
    # change shows up once per move type -- and nowhere else.
    assert {(f.metric, f.company_id, f.measure) for f in result.failures} == {
        (key, 50, "amount_total_signed")
        for key in ("customer_invoices", "customer_credit_notes",
                    "vendor_bills", "vendor_refunds")
    }
    assert all(f.delta == pytest.approx(-1.0) for f in result.failures)


def test_rounding_inside_tolerance_passes() -> None:
    before = _snap(FakeReader("17.0", _values(1000.0)), "before")
    after = _snap(FakeReader("18.0", _values(1000.004)), "after")
    assert compare(before, after).passed


def test_drift_is_flagged_but_still_not_a_pass() -> None:
    before = _snap(FakeReader("17.0", _values(1000.0)), "before")
    after = _snap(FakeReader("18.0", _values(1200.0)), "after")
    drift = measure_drift(FakeReader("17.0", _values(), edited=3), ZAFCO, cutoff=before.cutoff)
    result = compare(before, after, drift=drift)
    assert not result.failures
    assert result.drifted and not result.passed


def test_snapshot_roundtrip_and_cutoff_parsing() -> None:
    snapshot = _snap(FakeReader("17.0", _values()), "before")
    again = Snapshot.from_dict(json.loads(json.dumps(snapshot.to_dict())))
    assert again.values == snapshot.values
    assert format_cutoff(parse_cutoff("2026-12-01T12:00:00+04:00")) == "2026-12-01 08:00:00"


def test_verification_report_states_the_verdict() -> None:
    before = _snap(FakeReader("17.0", _values(1000.0)), "before")
    after = _snap(FakeReader("18.0", _values(999.0)), "after")
    text = render_verification(compare(before, after), ZAFCO)
    assert "FAIL" in text and "[1490] United Tyre Company LTD" in text


# --- code migration and the one-click command ----------------------------------------


def _fake_checkout(tmp_path: Path) -> Path:
    """An Odoo.sh-style repo holding the demo module under an own-code name."""
    repo = tmp_path / "checkout"
    shutil.copytree(DEMO_MODULE_DIR / DEMO_MODULE_NAME, repo / "custom" / DEMO_MODULE_NAME)
    return repo


def test_migrate_modules_writes_to_output_only(tmp_path: Path) -> None:
    repo = _fake_checkout(tmp_path)
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}

    out = tmp_path / "out"
    results = migrate_modules(
        list(scan_repository(repo).values()),
        source_version="18.0",
        target_version="19.0",
        output_dir=out,
    )

    [result] = results
    assert result.status == "DONE"
    assert result.validation == "SKIPPED"  # never claimed as passed
    assert result.partial
    assert result.changes > 0
    assert (out / "addons" / DEMO_MODULE_NAME / "__manifest__.py").is_file()
    assert (out / "module_reports" / f"{DEMO_MODULE_NAME}.md").is_file()
    # The checkout is untouched.
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before


def test_prepare_offline_end_to_end(tmp_path: Path) -> None:
    repo = _fake_checkout(tmp_path)
    rows = ROWS + [{"name": DEMO_MODULE_NAME, "author": "", "license": "LGPL-3",
                    "installed_version": "18.0.1.0", "state": "installed", "website": ""}]
    modules_json = tmp_path / "modules.json"
    modules_json.write_text(json.dumps({"records": rows}), encoding="utf-8")
    out = tmp_path / "plan"

    code = cli.main([
        "prepare", "--modules-json", str(modules_json), "--source-version", "18.0",
        "--target", "19.0", "--repo", str(repo), "--out", str(out),
    ])

    assert code == 0
    plan = (out / "UPGRADE_PLAN.md").read_text(encoding="utf-8")
    assert "Odoo 18.0 → 19.0" in plan
    assert f"`{DEMO_MODULE_NAME}`" in plan and "DONE" in plan
    assert "**source not found in checkout**" in plan  # zafco_stock etc.
    assert "KSRO Labs" in plan
    assert (out / "addons" / DEMO_MODULE_NAME).is_dir()
    assert json.loads((out / "code_migration.json").read_text())[0]["status"] == "DONE"


def test_cli_refuses_downgrade_and_missing_key(tmp_path: Path, monkeypatch) -> None:
    modules_json = tmp_path / "m.json"
    modules_json.write_text(json.dumps(ROWS), encoding="utf-8")
    assert cli.main(["inventory", "--modules-json", str(modules_json),
                     "--source-version", "17.0", "--target", "16.0",
                     "--out", str(tmp_path / "o")]) == 2

    monkeypatch.delenv("ODOO_API_KEY", raising=False)
    assert cli.main(["snapshot", "--url", "https://x", "--db", "d", "--login", "u",
                     "--output", str(tmp_path / "s.json")]) == 2


def test_plan_flags_standard_module_copied_into_repo(tmp_path: Path) -> None:
    _module(tmp_path, "custom/sale")
    inventory = build_inventory(ROWS, ZAFCO, source_version="17.0")
    plan = render_plan(profile=ZAFCO, inventory=inventory, target_version="18.0",
                       repo_modules=scan_repository(tmp_path), migrations=None,
                       oca_checks=None, baseline=None)
    assert "Standard modules copied into the repository" in plan
    assert "`sale` (custom/sale)" in plan


def test_plan_folds_the_baseline_table() -> None:
    inventory = build_inventory(ROWS, ZAFCO, source_version="17.0")
    baseline = _snap(FakeReader("17.0", _values()), "zafco-main")
    plan = render_plan(profile=ZAFCO, inventory=inventory, target_version="18.0",
                       repo_modules=None, migrations=None, oca_checks=None,
                       baseline=baseline)
    section = plan.split("## Baseline totals", 1)[1].split("## Odoo.sh checklist", 1)[0]
    head, folded = section.split("<details>", 1)
    assert "cutoff" in head and "|" not in head  # the intro stays visible
    summary, rest = folded.split("</summary>", 1)
    rows = [line for line in rest.split("</details>")[0].splitlines() if line.startswith("|")]
    assert f"Show all {len(rows) - 2} figures across 9 companies" in summary
    assert rest.startswith("\n\n")  # blank line, so Markdown renders the table
