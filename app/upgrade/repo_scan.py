"""Find module source in a local checkout of an Odoo.sh repository.

Strictly read-only: this walks a directory the user cloned. It never runs git
commands against it, never writes into it and never pushes. Migrated code is
written somewhere else entirely (see :mod:`app.upgrade.code_migration`).
"""

from __future__ import annotations

import ast
import configparser
from dataclasses import dataclass
from pathlib import Path

MANIFEST_NAMES = ("__manifest__.py", "__openerp__.py")
#: Directories never worth descending into.
SKIP_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", "static"}
)
MAX_DEPTH = 6


@dataclass(frozen=True)
class ModuleSource:
    name: str
    path: Path
    #: Repository-relative path, POSIX style, for reports.
    rel_path: str
    version: str
    #: Inside a git submodule: vendored code the company does not edit directly.
    in_submodule: bool


def _read_manifest(manifest: Path) -> dict:
    """Parse a manifest without executing it."""
    try:
        data = ast.literal_eval(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, SyntaxError):
        return {}
    return data if isinstance(data, dict) else {}


def _submodule_paths(root: Path) -> list[str]:
    gitmodules = root / ".gitmodules"
    if not gitmodules.is_file():
        return []
    parser = configparser.ConfigParser()
    try:
        parser.read(gitmodules, encoding="utf-8")
    except configparser.Error:
        return []
    return [
        parser[section]["path"].strip().strip("/")
        for section in parser.sections()
        if "path" in parser[section]
    ]


def scan_repository(root: Path) -> dict[str, ModuleSource]:
    """Return every module under ``root`` keyed by technical name.

    When the same name appears twice (a fork next to a submodule copy, say) the
    copy outside submodules wins, since that is the one the company edits.
    """
    root = root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"repository checkout not found: {root}")
    submodules = _submodule_paths(root)
    found: dict[str, ModuleSource] = {}

    def walk(directory: Path, depth: int) -> None:
        manifest = next(
            (directory / n for n in MANIFEST_NAMES if (directory / n).is_file()), None
        )
        if manifest is not None and directory != root:
            rel = directory.relative_to(root).as_posix()
            source = ModuleSource(
                name=directory.name,
                path=directory,
                rel_path=rel,
                version=str(_read_manifest(manifest).get("version", "")),
                in_submodule=any(
                    rel == s or rel.startswith(f"{s}/") for s in submodules
                ),
            )
            existing = found.get(source.name)
            if existing is None or (existing.in_submodule and not source.in_submodule):
                found[source.name] = source
            return  # a module's subdirectories are not modules
        if depth >= MAX_DEPTH:
            return
        try:
            children = sorted(p for p in directory.iterdir() if p.is_dir())
        except OSError:
            return
        for child in children:
            if child.name in SKIP_DIRS or child.is_symlink():
                continue
            walk(child, depth + 1)

    walk(root, 0)
    return found
