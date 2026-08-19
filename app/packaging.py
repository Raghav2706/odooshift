"""Safe zip inspection, extraction and repackaging.

Uploaded archives are untrusted. Everything in this module assumes an attacker
authored the zip: entry paths are validated, symlinks are rejected, the entry
count and total uncompressed size are bounded, and nothing is ever imported or
executed. Only the AST/lxml parsers ever look at the contents.
"""

from __future__ import annotations

import io
import re
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.config import Settings, get_settings
from app.storage import UnsafePathError, safe_relpath

MANIFEST_FILENAME = "__manifest__.py"

#: Odoo technical names are Python identifiers in practice; be strict.
_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Junk directories some archivers add; never part of the module.
_IGNORED_PREFIXES = ("__MACOSX/", "._")
_IGNORED_BASENAMES = {".DS_Store", "Thumbs.db"}


class ZipValidationError(ValueError):
    """Raised when an uploaded archive is malformed, unsafe or not a module."""


@dataclass(frozen=True)
class ZipInspection:
    """Result of a read-only pass over an uploaded archive."""

    #: Odoo technical name of the module (the directory holding the manifest).
    module_name: str
    #: Archive path of the module root, ``""`` when the manifest is at the top.
    root_prefix: str
    #: Module-relative POSIX paths of every file that will be extracted.
    files: tuple[str, ...]
    total_uncompressed_bytes: int


def _is_ignored(archive_path: str) -> bool:
    if archive_path.startswith(_IGNORED_PREFIXES):
        return True
    name = PurePosixPath(archive_path).name
    return name in _IGNORED_BASENAMES or name.startswith("._")


def _reject_symlink(info: zipfile.ZipInfo) -> None:
    """Reject entries whose stored mode marks them as symlinks."""
    mode = info.external_attr >> 16
    if mode and stat.S_ISLNK(mode):
        raise ZipValidationError(
            f"archive contains a symlink, which is not allowed: {info.filename!r}"
        )


def _derive_module_name(root_prefix: str, fallback_filename: str | None) -> str:
    """Return the module technical name from the manifest's parent directory."""
    if root_prefix:
        candidate = PurePosixPath(root_prefix).name
    elif fallback_filename:
        candidate = Path(fallback_filename).stem
    else:
        candidate = ""
    # Tolerate common decorations like "my_module-18.0" or "my_module (1)".
    candidate = candidate.strip()
    candidate = re.split(r"[-\s(]", candidate, maxsplit=1)[0]
    if not _MODULE_NAME_RE.match(candidate):
        raise ZipValidationError(
            "could not determine a valid Odoo module name from the archive; "
            "expected a single top-level directory containing __manifest__.py"
        )
    return candidate


def inspect_zip(
    payload: bytes,
    *,
    original_filename: str | None = None,
    settings: Settings | None = None,
) -> ZipInspection:
    """Validate ``payload`` as an Odoo module archive without extracting it.

    Checks, in order: it is a zip; entry count and uncompressed size are within
    bounds; no entry escapes the archive root or is a symlink; exactly one
    module root containing ``__manifest__.py`` can be identified.

    Raises :class:`ZipValidationError` with an operator-readable message on any
    failure.
    """
    cfg = settings or get_settings()

    if len(payload) > cfg.max_upload_bytes:
        raise ZipValidationError(
            f"upload is {len(payload)} bytes, limit is {cfg.max_upload_bytes}"
        )
    if not payload:
        raise ZipValidationError("upload is empty")

    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise ZipValidationError(f"not a valid zip archive: {exc}") from exc

    with archive:
        infos = archive.infolist()
        if len(infos) > cfg.max_zip_entries:
            raise ZipValidationError(
                f"archive has {len(infos)} entries, limit is {cfg.max_zip_entries}"
            )

        total = 0
        manifest_prefixes: list[str] = []
        members: list[tuple[str, str]] = []  # (archive_path, normalised_path)

        for info in infos:
            archive_path = info.filename.replace("\\", "/")
            if _is_ignored(archive_path):
                continue
            if info.is_dir():
                continue

            _reject_symlink(info)
            try:
                normalised = safe_relpath(archive_path).as_posix()
            except UnsafePathError as exc:
                raise ZipValidationError(str(exc)) from exc

            total += info.file_size
            if total > cfg.max_uncompressed_bytes:
                raise ZipValidationError(
                    "archive expands to more than "
                    f"{cfg.max_uncompressed_bytes} bytes"
                )

            members.append((archive_path, normalised))
            path = PurePosixPath(normalised)
            if path.name == MANIFEST_FILENAME:
                manifest_prefixes.append(path.parent.as_posix().strip("."))

        if not manifest_prefixes:
            raise ZipValidationError(
                f"archive does not contain a {MANIFEST_FILENAME} -- "
                "this does not look like an Odoo module"
            )

        # Shallowest manifest wins; a module may legally vendor sub-modules.
        root_prefix = min(manifest_prefixes, key=lambda p: (p.count("/"), len(p)))
        module_name = _derive_module_name(root_prefix, original_filename)

        prefix_with_slash = f"{root_prefix}/" if root_prefix else ""
        module_files = tuple(
            sorted(
                normalised[len(prefix_with_slash) :]
                for _, normalised in members
                if not prefix_with_slash or normalised.startswith(prefix_with_slash)
            )
        )
        if MANIFEST_FILENAME not in module_files:
            raise ZipValidationError(
                f"{MANIFEST_FILENAME} is not at the module root of the archive"
            )

    return ZipInspection(
        module_name=module_name,
        root_prefix=root_prefix,
        files=module_files,
        total_uncompressed_bytes=total,
    )


def extract_module(
    payload: bytes,
    inspection: ZipInspection,
    dest_dir: Path,
) -> Path:
    """Extract the module described by ``inspection`` into ``dest_dir``.

    Returns the path of the created module directory
    (``dest_dir / inspection.module_name``). Only entries under the detected
    module root are written, and each destination is re-validated against the
    module directory before any bytes are written.
    """
    module_root = (dest_dir / inspection.module_name).resolve()
    module_root.mkdir(parents=True, exist_ok=True)
    prefix_with_slash = (
        f"{inspection.root_prefix}/" if inspection.root_prefix else ""
    )

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        for info in archive.infolist():
            archive_path = info.filename.replace("\\", "/")
            if info.is_dir() or _is_ignored(archive_path):
                continue
            _reject_symlink(info)
            normalised = safe_relpath(archive_path).as_posix()
            if prefix_with_slash:
                if not normalised.startswith(prefix_with_slash):
                    continue
                relative = normalised[len(prefix_with_slash) :]
            else:
                relative = normalised
            if not relative:
                continue

            target = (module_root / Path(*safe_relpath(relative).parts)).resolve()
            if not target.is_relative_to(module_root):
                raise ZipValidationError(
                    f"entry escapes the module directory: {archive_path!r}"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source:
                target.write_bytes(source.read())

    return module_root


def zip_directory(source_dir: Path, arc_root: str) -> bytes:
    """Return a deterministic zip of ``source_dir`` rooted at ``arc_root``.

    Entries are sorted and timestamps fixed so the same tree always produces
    byte-identical output -- useful for hashing and for stable downloads.
    """
    source_dir = source_dir.resolve()
    buffer = io.BytesIO()
    files = sorted(p for p in source_dir.rglob("*") if p.is_file())
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            relative = path.relative_to(source_dir).as_posix()
            info = zipfile.ZipInfo(filename=f"{arc_root}/{relative}")
            info.date_time = (1980, 1, 1, 0, 0, 0)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())
    return buffer.getvalue()
