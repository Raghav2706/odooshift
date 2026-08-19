"""Tests for zip inspection, extraction and repackaging.

Uploaded archives are untrusted, so the negative cases here are the point:
traversal, absolute paths, entry-count and size bounds, and non-module zips
must all be rejected before anything is written to disk.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from app.packaging import (
    ZipValidationError,
    extract_module,
    inspect_zip,
    zip_directory,
)
from tests.conftest import DEMO_MODULE_NAME, make_zip

MINIMAL_MANIFEST = "{'name': 'Thing', 'version': '18.0.1.0.0'}"


def test_inspect_demo_module(demo_module_zip: bytes) -> None:
    inspection = inspect_zip(demo_module_zip, original_filename="upload.zip")

    assert inspection.module_name == DEMO_MODULE_NAME
    assert inspection.root_prefix == DEMO_MODULE_NAME
    assert "__manifest__.py" in inspection.files
    assert "models/sale_order.py" in inspection.files
    assert "views/sale_order_views.xml" in inspection.files
    assert "security/ir.model.access.csv" in inspection.files
    assert inspection.total_uncompressed_bytes > 0


def test_manifest_at_archive_root_uses_filename() -> None:
    payload = make_zip(
        {"__manifest__.py": MINIMAL_MANIFEST, "models/__init__.py": ""}
    )

    inspection = inspect_zip(payload, original_filename="my_module-18.0.zip")

    assert inspection.module_name == "my_module"
    assert inspection.root_prefix == ""
    assert set(inspection.files) == {"__manifest__.py", "models/__init__.py"}


def test_shallowest_manifest_wins_over_vendored_submodule() -> None:
    payload = make_zip(
        {
            "outer_mod/__manifest__.py": MINIMAL_MANIFEST,
            "outer_mod/models/__init__.py": "",
            "outer_mod/vendor/inner_mod/__manifest__.py": MINIMAL_MANIFEST,
        }
    )

    inspection = inspect_zip(payload)

    assert inspection.module_name == "outer_mod"
    assert "vendor/inner_mod/__manifest__.py" in inspection.files


def test_macos_resource_forks_are_ignored() -> None:
    payload = make_zip(
        {
            "mod/__manifest__.py": MINIMAL_MANIFEST,
            "__MACOSX/mod/._manifest": b"\x00",
            "mod/.DS_Store": b"\x00",
        }
    )

    inspection = inspect_zip(payload)

    assert inspection.files == ("__manifest__.py",)


def test_rejects_non_zip() -> None:
    with pytest.raises(ZipValidationError, match="not a valid zip"):
        inspect_zip(b"this is definitely not a zip file")


def test_rejects_empty_payload() -> None:
    with pytest.raises(ZipValidationError, match="empty"):
        inspect_zip(b"")


def test_rejects_archive_without_manifest() -> None:
    payload = make_zip({"mod/models.py": "x = 1"})

    with pytest.raises(ZipValidationError, match="__manifest__.py"):
        inspect_zip(payload)


@pytest.mark.parametrize(
    "evil_path",
    [
        "../escape/__manifest__.py",
        "mod/../../escape/__manifest__.py",
        "/abs/mod/__manifest__.py",
    ],
)
def test_rejects_path_traversal(evil_path: str) -> None:
    payload = make_zip({evil_path: MINIMAL_MANIFEST})

    with pytest.raises(ZipValidationError):
        inspect_zip(payload)


def test_rejects_symlink_entries() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mod/__manifest__.py", MINIMAL_MANIFEST)
        info = zipfile.ZipInfo("mod/evil_link")
        # 0xA1FF = S_IFLNK | 0777
        info.external_attr = 0xA1FF << 16
        archive.writestr(info, "/etc/passwd")

    with pytest.raises(ZipValidationError, match="symlink"):
        inspect_zip(buffer.getvalue())


def test_rejects_upload_over_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings, reset_settings_cache

    monkeypatch.setenv("ODOOSHIFT_MAX_UPLOAD_BYTES", "10")
    reset_settings_cache()
    payload = make_zip({"mod/__manifest__.py": MINIMAL_MANIFEST})

    with pytest.raises(ZipValidationError, match="limit is 10"):
        inspect_zip(payload, settings=Settings())


def test_rejects_too_many_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings, reset_settings_cache

    monkeypatch.setenv("ODOOSHIFT_MAX_ZIP_ENTRIES", "2")
    reset_settings_cache()
    payload = make_zip(
        {
            "mod/__manifest__.py": MINIMAL_MANIFEST,
            "mod/a.py": "",
            "mod/b.py": "",
        }
    )

    with pytest.raises(ZipValidationError, match="limit is 2"):
        inspect_zip(payload, settings=Settings())


def test_rejects_zip_bomb(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings, reset_settings_cache

    monkeypatch.setenv("ODOOSHIFT_MAX_UNCOMPRESSED_BYTES", "1024")
    reset_settings_cache()
    payload = make_zip(
        {"mod/__manifest__.py": MINIMAL_MANIFEST, "mod/big.txt": "A" * 5000}
    )

    with pytest.raises(ZipValidationError, match="expands to more than"):
        inspect_zip(payload, settings=Settings())


def test_extract_module_writes_expected_tree(
    demo_module_zip: bytes, tmp_path: Path
) -> None:
    inspection = inspect_zip(demo_module_zip)

    module_root = extract_module(demo_module_zip, inspection, tmp_path / "original")

    assert module_root == (tmp_path / "original" / DEMO_MODULE_NAME).resolve()
    assert (module_root / "__manifest__.py").is_file()
    assert (module_root / "models" / "sale_order.py").is_file()
    assert "18.0.1.0.0" in (module_root / "__manifest__.py").read_text(encoding="utf-8")


def test_extract_strips_wrapper_directory(tmp_path: Path) -> None:
    payload = make_zip(
        {
            "wrapper/mod/__manifest__.py": MINIMAL_MANIFEST,
            "wrapper/mod/models/__init__.py": "",
        }
    )
    inspection = inspect_zip(payload)

    module_root = extract_module(payload, inspection, tmp_path / "original")

    assert module_root.name == "mod"
    assert (module_root / "__manifest__.py").is_file()
    assert not (tmp_path / "original" / "wrapper").exists()


def test_zip_directory_roundtrip_is_deterministic(tmp_path: Path) -> None:
    source = tmp_path / "mod"
    (source / "models").mkdir(parents=True)
    (source / "__manifest__.py").write_text(MINIMAL_MANIFEST, encoding="utf-8")
    (source / "models" / "a.py").write_text("x = 1\n", encoding="utf-8")

    first = zip_directory(source, "mod")
    second = zip_directory(source, "mod")

    assert first == second
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert sorted(archive.namelist()) == [
            "mod/__manifest__.py",
            "mod/models/a.py",
        ]

    # And the result is re-ingestible by our own inspector.
    assert inspect_zip(first).module_name == "mod"
