"""Does OCA already publish a module for the target version?

OCA keeps one branch per Odoo version (``18.0``) in each repository, so the
question is whether ``<module>/__manifest__.py`` exists on that branch. If it
does, the upgrade uses OCA's port instead of migrating a copy ourselves.

Read-only, public, unauthenticated: the only request made is a GET for a public
file on raw.githubusercontent.com.
"""

from __future__ import annotations

import enum
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from app.upgrade.inventory import ClassifiedModule, Responsibility

RAW_URL = "https://raw.githubusercontent.com/OCA/{repo}/{branch}/{module}/__manifest__.py"


class OcaStatus(str, enum.Enum):
    AVAILABLE = "available"
    NOT_YET = "not_ported"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OcaCheck:
    module: str
    repo: str | None
    status: OcaStatus
    url: str | None
    note: str = ""


#: ``fetch(url) -> HTTP status code``; injectable so tests make no requests.
Fetcher = Callable[[str], int]


def _http_status(url: str) -> int:
    request = urllib.request.Request(
        url, method="GET", headers={"User-Agent": "odooshift-upgrade-check"}
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def check_oca(
    modules: list[ClassifiedModule],
    target_version: str,
    *,
    fetch: Fetcher = _http_status,
) -> list[OcaCheck]:
    results: list[OcaCheck] = []
    for item in modules:
        if item.responsibility is not Responsibility.OCA:
            continue
        name = item.module.name
        if not item.oca_repo:
            results.append(
                OcaCheck(name, None, OcaStatus.UNKNOWN, None,
                         "website does not name an OCA repository")
            )
            continue
        url = RAW_URL.format(repo=item.oca_repo, branch=target_version, module=name)
        try:
            code = fetch(url)
        except (OSError, urllib.error.URLError) as exc:
            results.append(
                OcaCheck(name, item.oca_repo, OcaStatus.UNKNOWN, url, f"lookup failed: {exc}")
            )
            continue
        if code == 200:
            status, note = OcaStatus.AVAILABLE, ""
        elif code == 404:
            status, note = OcaStatus.NOT_YET, f"no {target_version} port yet"
        else:
            status, note = OcaStatus.UNKNOWN, f"HTTP {code}"
        results.append(OcaCheck(name, item.oca_repo, status, url, note))
    return results
