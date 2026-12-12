"""Per-company upgrade settings: which modules are "ours", which companies to check.

A profile is the only company-specific part of the upgrade platform. Everything
else is generic, so onboarding another Odoo.sh customer is writing one of these.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class CompanyRef:
    """A company whose totals are compared before and after the upgrade."""

    id: int
    code: str
    name: str
    currency: str


@dataclass(frozen=True)
class UpgradeProfile:
    key: str
    title: str
    #: Lower-case tokens that mark a module as the company's own when they
    #: appear as a ``_``-separated part of its technical name.
    name_tokens: tuple[str, ...] = ()
    #: Lower-case substrings that mark the *author* as the company.
    author_tokens: tuple[str, ...] = ()
    #: Lower-case substrings of implementation-partner authors. A module by a
    #: partner under an *open* licence (LGPL/AGPL/GPL) is bespoke work for the
    #: company and is migrated with its own code; the same partner's paid
    #: OPL-1 store apps stay with the vendor.
    partner_author_tokens: tuple[str, ...] = ()
    #: Extra technical names that are ours whatever their metadata says.
    extra_own_modules: frozenset[str] = frozenset()
    companies: tuple[CompanyRef, ...] = field(default_factory=tuple)

    def owns(self, *, name: str, author: str) -> str | None:
        """Return why a module is ours, or ``None`` if it is not."""
        if name in self.extra_own_modules:
            return f"listed as in-house in the {self.title} profile"
        parts = set(re.split(r"[_\W]+", name.lower()))
        for token in self.name_tokens:
            if token in parts:
                return f"technical name contains '{token}'"
        author_l = author.lower()
        for token in self.author_tokens:
            if token in author_l:
                return f"authored by {author}"
        return None

    def partner_of(self, author: str) -> str | None:
        """Return the partner token ``author`` matches, if any."""
        words = set(re.split(r"[^a-z0-9]+", author.lower()))
        for token in self.partner_author_tokens:
            if token in words or (len(token) > 4 and token in author.lower()):
                return token
        return None

    def company_ids(self) -> list[int]:
        return [c.id for c in self.companies]


#: Zafco: the nine companies that transact sales. Holding and elimination
#: companies are deliberately absent -- they carry no operational documents.
ZAFCO = UpgradeProfile(
    key="zafco",
    title="Zafco",
    name_tokens=("zafco", "zafcoea"),
    author_tokens=("zafco",),
    # Partners who built bespoke modules for Zafco (ppts_zafco_*, pragmatic_*,
    # OBS's zafco_* ...). Confirm with Zafco IT before relying on this list.
    partner_author_tokens=("ppts", "pragmatic", "obs", "uncanny", "uncannycs", "ucs", "bhumika"),
    # Studio export of Zafco's customisations (author "ZAFCO INTERNATIONAL LLC"
    # already matches; listed so a renamed author cannot drop it).
    extra_own_modules=frozenset({"studio_customization"}),
    companies=(
        CompanyRef(50, "1490", "United Tyre Company LTD", "GBP"),
        CompanyRef(56, "1510", "ZAFCO International LLC", "USD"),
        CompanyRef(70, "1520", "Tire Streets LLC", "USD"),
        CompanyRef(100, "1485", "United Tyre Company LTD (TS)", "EUR"),
        CompanyRef(61, "7000", "ZAFCO Fzco", "AED"),
        CompanyRef(97, "1610", "ZAFCO Europe GmbH (DE)", "EUR"),
        CompanyRef(98, "1630", "ZAFCO Europe GmbH (IT)", "EUR"),
        CompanyRef(99, "1650", "ZAFCO Europe Spain (PE)", "EUR"),
        CompanyRef(74, "1590", "ZAFCO Llantas Mexico", "MXN"),
    ),
)

PROFILES: dict[str, UpgradeProfile] = {ZAFCO.key: ZAFCO}


def get_profile(key: str) -> UpgradeProfile:
    try:
        return PROFILES[key]
    except KeyError:
        known = ", ".join(sorted(PROFILES))
        raise ValueError(f"unknown profile {key!r}; known: {known}") from None
