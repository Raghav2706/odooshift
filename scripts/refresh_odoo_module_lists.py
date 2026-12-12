"""Regenerate ``app/upgrade/data/odoo_community_<version>.txt``.

The instance-upgrade classifier decides "is this Odoo's own module?" from these
lists rather than from the author field, which real databases get wrong in both
directions. Each list is the directory names under ``addons/`` and
``odoo/addons/`` on a branch of the public odoo/odoo repository.

Uses a blob-less, depth-1 clone, so only trees are downloaded (a few MB per
branch), into a temporary directory that is removed afterwards.

    python scripts/refresh_odoo_module_lists.py            # 14.0 .. 19.0
    python scripts/refresh_odoo_module_lists.py 20.0       # just one
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

REPO = "https://github.com/odoo/odoo.git"
DATA_DIR = Path(__file__).resolve().parent.parent / "app" / "upgrade" / "data"
DEFAULT_VERSIONS = ("14.0", "15.0", "16.0", "17.0", "18.0", "19.0")


def _names(checkout: Path, tree: str) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(checkout), "ls-tree", "--name-only", "HEAD", f"{tree}/"],
        check=True, capture_output=True, text=True,
    ).stdout
    names = [line.rsplit("/", 1)[-1] for line in out.splitlines()]
    return [n for n in names if n and not n.startswith("__") and "." not in n]


def refresh(version: str) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        checkout = Path(tmp) / "odoo"
        subprocess.run(
            ["git", "clone", "-q", "--filter=blob:none", "--no-checkout",
             "--depth", "1", "-b", version, REPO, str(checkout)],
            check=True,
        )
        names = sorted(set(_names(checkout, "addons") + _names(checkout, "odoo/addons")))
    header = (
        f"# Technical names of the modules in odoo/odoo branch {version} "
        "(addons/ and odoo/addons/).\n"
        "# Regenerate: python scripts/refresh_odoo_module_lists.py\n"
    )
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / f"odoo_community_{version}.txt").write_text(
        header + "\n".join(names) + "\n", encoding="utf-8"
    )
    return len(names)


if __name__ == "__main__":
    for v in sys.argv[1:] or DEFAULT_VERSIONS:
        print(f"{v}: {refresh(v)} modules")
