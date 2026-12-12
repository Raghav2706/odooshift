"""Who upgrades what: classify every installed module by responsibility.

An Odoo.sh upgrade splits the work four ways, and getting the split wrong is the
most expensive mistake in the whole project -- a module nobody owns blocks the
production switch on the last day. So every installed module lands in exactly
one bucket, with the reason recorded:

``odoo``
    Odoo S.A.'s own Community (LGPL-3) and Enterprise (OEEL-1) modules. Odoo.sh's
    Upgrade button migrates their data and ships their code; nothing to do.
``own``
    Code the company owns: its own modules and its forks of third-party ones.
    The module pipeline migrates these.
``oca``
    Odoo Community Association modules. OCA usually publishes a branch per
    version; check it exists before porting anything.
``vendor``
    Paid or third-party apps. Their licence (often OPL-1) usually forbids
    redistributing a modified copy, so the vendor has to supply the new version.

Classification is a pure function of the module record plus a
:class:`~app.upgrade.profiles.UpgradeProfile`, so it is testable and the same
input always gives the same plan.
"""

from __future__ import annotations

import enum
import functools
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.upgrade.odoo_rpc import OdooReader
from app.upgrade.profiles import UpgradeProfile

#: Licences Odoo S.A. publishes its own modules under.
ODOO_LICENCES = frozenset({"LGPL-3", "OEEL-1"})
#: Licences that allow modifying and redistributing a port.
OPEN_LICENCES = frozenset({"LGPL-3", "AGPL-3", "GPL-3", "GPL-2", "LGPL-2", "MIT", "Apache-2.0"})
#: Module states that mean "this is part of the database being upgraded".
INSTALLED_STATES = frozenset({"installed", "to upgrade"})

_OCA_RE = re.compile(r"odoo community association|\(oca\)", re.IGNORECASE)
_OCA_REPO_RE = re.compile(r"github\.com/OCA/([A-Za-z0-9_.-]+)", re.IGNORECASE)
#: "Odoo S.A.", "Odoo SA", "Odoo Sa", "Odoo" -- spellings seen on real modules.
_ODOO_AUTHOR_RE = re.compile(r"^\s*odoo(\s*,?\s*s\.?\s*a\.?)?\s*$", re.IGNORECASE)
_ODOO_AUTHOR_IN_LIST_RE = re.compile(r"\bodoo\s*s\.?\s*a\b", re.IGNORECASE)
#: Authors and websites left over from ``odoo scaffold`` or a tutorial: nobody
#: publishes a module under these, so the module is in-house.
_SCAFFOLD_AUTHORS = frozenset({"my company", "your company", "your name", "yourcompany"})
_SCAFFOLD_WEBSITE_RE = re.compile(r"yourcompany\.com", re.IGNORECASE)

DATA_DIR = Path(__file__).resolve().parent / "data"


@functools.cache
def standard_modules(version: str) -> frozenset[str] | None:
    """Technical names of Odoo's Community modules for ``version``.

    Read from a list generated from the odoo/odoo repository (see
    ``scripts/refresh_odoo_module_lists.py``). ``None`` when no list exists for
    that version, in which case classification falls back to the author field.

    Enterprise modules are not listed (that repository is private); they are
    recognised by their OEEL-1 licence instead, which only Odoo S.A. uses.
    """
    path = DATA_DIR / f"odoo_community_{version}.txt"
    if not path.is_file():
        return None
    return frozenset(
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    )


class Responsibility(str, enum.Enum):
    ODOO = "odoo"
    OWN = "own"
    OCA = "oca"
    VENDOR = "vendor"


@dataclass(frozen=True)
class ModuleRecord:
    """The fields of ``ir.module.module`` the plan needs."""

    name: str
    author: str = ""
    license: str = ""
    installed_version: str = ""
    website: str = ""
    state: str = "installed"
    summary: str = ""

    @classmethod
    def from_odoo(cls, row: Mapping[str, Any]) -> "ModuleRecord":
        """Build from a ``search_read`` row; Odoo sends ``False`` for empty."""

        def text(key: str) -> str:
            value = row.get(key)
            return str(value).strip() if value not in (None, False) else ""

        return cls(
            name=text("name"),
            author=text("author"),
            license=text("license"),
            installed_version=text("installed_version") or text("latest_version"),
            website=text("website"),
            state=text("state") or "installed",
            summary=text("summary"),
        )


@dataclass(frozen=True)
class ClassifiedModule:
    module: ModuleRecord
    responsibility: Responsibility
    reason: str
    #: For OCA modules: the OCA repository name, when the website gives it away.
    oca_repo: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self.module)
        data.update(
            responsibility=self.responsibility.value,
            reason=self.reason,
            oca_repo=self.oca_repo,
        )
        return data


def _is_odoo_author(author: str) -> bool:
    return bool(_ODOO_AUTHOR_RE.match(author) or _ODOO_AUTHOR_IN_LIST_RE.search(author))


def _is_scaffold(module: ModuleRecord) -> bool:
    return (
        module.author.strip().lower() in _SCAFFOLD_AUTHORS
        or bool(_SCAFFOLD_WEBSITE_RE.search(module.website))
    )


def classify(
    module: ModuleRecord,
    profile: UpgradeProfile,
    standard: frozenset[str] | None = None,
) -> ClassifiedModule:
    """Put one module in exactly one bucket and say why.

    ``standard`` is the set of Odoo Community module names for the source
    version. With it, "is this Odoo's?" is answered by Odoo's own source tree;
    the author field is only a fallback, because real databases are full of
    Odoo modules with other authors (``l10n_de`` by openbig.org) and custom
    modules that claim to be Odoo's (a scaffold copied from an Odoo module).

    Order matters. "Is it ours" is checked first, because a company's fork of an
    Odoo or vendor module (``merge_picking_zafco``) keeps the original's author
    and licence but is now the company's to migrate.
    """
    name = module.name
    author = module.author

    own = profile.owns(name=name, author=author)
    if own:
        return ClassifiedModule(module, Responsibility.OWN, own)

    if module.license == "OEEL-1":
        return ClassifiedModule(
            module, Responsibility.ODOO,
            "Odoo Enterprise module (OEEL-1); upgraded by Odoo.sh",
        )
    if standard is not None and name in standard:
        return ClassifiedModule(
            module, Responsibility.ODOO,
            "in Odoo's Community source; upgraded by Odoo.sh",
        )

    if _OCA_RE.search(author) or _OCA_REPO_RE.search(module.website):
        match = _OCA_REPO_RE.search(module.website)
        return ClassifiedModule(
            module,
            Responsibility.OCA,
            "Odoo Community Association module",
            oca_repo=match.group(1) if match else None,
        )

    if _is_odoo_author(author):
        if standard is not None:
            return ClassifiedModule(
                module, Responsibility.OWN,
                "claims Odoo S.A. as author but is not in Odoo's source: "
                "a custom module that kept a copied author",
            )
        if module.license in ODOO_LICENCES:
            return ClassifiedModule(
                module, Responsibility.ODOO,
                f"Odoo S.A. module ({module.license}); no module list for this "
                "version, so judged by author",
            )
        return ClassifiedModule(
            module, Responsibility.OWN,
            f"author says Odoo S.A. but licence is {module.license or 'unset'}, "
            "which Odoo does not use: a custom module with a default author",
        )

    if not author:
        return ClassifiedModule(
            module, Responsibility.OWN, "no author set: almost always an in-house module"
        )
    if _is_scaffold(module):
        return ClassifiedModule(
            module, Responsibility.OWN,
            f"placeholder author/website ({author}) left from a scaffold: in-house",
        )
    partner = profile.partner_of(author)
    if partner and module.license in OPEN_LICENCES:
        return ClassifiedModule(
            module, Responsibility.OWN,
            f"bespoke work by implementation partner {author} ({module.license}): "
            "migrated with the company's own code",
        )

    return ClassifiedModule(
        module,
        Responsibility.VENDOR,
        f"third-party module by {author} ({module.license or 'no licence'}); "
        "the vendor must supply the new version",
    )


@dataclass
class Inventory:
    """Every installed module, classified."""

    source_version: str
    modules: list[ClassifiedModule] = field(default_factory=list)
    #: False when no Odoo module list exists for the source version and the
    #: Odoo/own split was judged from authors alone.
    standard_list_used: bool = True

    def by(self, responsibility: Responsibility) -> list[ClassifiedModule]:
        return sorted(
            (m for m in self.modules if m.responsibility is responsibility),
            key=lambda m: m.module.name,
        )

    def counts(self) -> dict[str, int]:
        return {r.value: len(self.by(r)) for r in Responsibility}

    def vendors(self) -> dict[str, list[ClassifiedModule]]:
        """Vendor modules grouped by author: one conversation per vendor."""
        grouped: dict[str, list[ClassifiedModule]] = {}
        display: dict[str, str] = {}
        for item in self.by(Responsibility.VENDOR):
            key = _vendor_key(item.module.author)
            grouped.setdefault(key, []).append(item)
            # Show the vendor as they spell themselves, not a re-cased key.
            display.setdefault(key, re.sub(r"\s+", " ", item.module.author).strip())
        ordered = sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        return {display[key]: items for key, items in ordered}

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.source_version,
            "standard_list_used": self.standard_list_used,
            "counts": self.counts(),
            "modules": [m.to_dict() for m in self.modules],
        }


def _vendor_key(author: str) -> str:
    """Normalise author spelling so "KSRO Labs" and "KSRO labs" group together."""
    return re.sub(r"\s+", " ", author).strip().casefold()


def build_inventory(
    rows: Iterable[Mapping[str, Any]],
    profile: UpgradeProfile,
    *,
    source_version: str,
) -> Inventory:
    """Classify ``ir.module.module`` rows, keeping only installed modules."""
    modules = [ModuleRecord.from_odoo(r) for r in rows]
    installed = [m for m in modules if m.name and m.state in INSTALLED_STATES]
    standard = standard_modules(source_version)
    return Inventory(
        source_version=source_version,
        modules=[
            classify(m, profile, standard)
            for m in sorted(installed, key=lambda m: m.name)
        ],
        standard_list_used=standard is not None,
    )


MODULE_FIELDS = [
    "name",
    "author",
    "license",
    "installed_version",
    "latest_version",
    "website",
    "state",
    "summary",
]


def fetch_inventory(reader: OdooReader, profile: UpgradeProfile) -> Inventory:
    """Read the installed modules from a live instance and classify them."""
    rows = reader.search_read(
        "ir.module.module",
        [["state", "in", sorted(INSTALLED_STATES)]],
        MODULE_FIELDS,
        order="name asc",
    )
    version = major_version(reader.server_version())
    return build_inventory(rows, profile, source_version=version)


def major_version(raw: str) -> str:
    """``"17.0+e"`` / ``"saas~17.2"`` / ``"17.0.1.3"`` -> ``"17.0"``."""
    match = re.search(r"(\d+)\.(\d+)", raw or "")
    if not match:
        raise ValueError(f"cannot read an Odoo version from {raw!r}")
    return f"{match.group(1)}.0"
