"""Command line for the Odoo.sh instance upgrade.

``prepare`` is the one-click path: inventory, locate and migrate own code, check
OCA, take the baseline, write the plan. ``verify`` is the second click, after the
Odoo.sh test upgrade. The other commands run single steps.

Secrets are never accepted as arguments (they would land in shell history and
process listings): the API key is read from the environment variable named by
``--key-env``.

Nothing in here writes to an Odoo database, pushes to a git remote, or modifies
the repository checkout. Output goes only to ``--out``.

Examples::

    export ODOO_API_KEY=...            # production, read-only user is enough
    python -m app.upgrade prepare --profile zafco --target 18.0 \\
        --url https://zafco.odoo.com --db zafco-main-123 --login you@zafco.com \\
        --repo ~/src/zafco-odoo --check-oca --out upgrade-18

    export STAGING_ODOO_API_KEY=...
    python -m app.upgrade verify --profile zafco --baseline upgrade-18/baseline.json \\
        --url https://zafco-staging-18.dev.odoo.com --db zafco-staging-456 \\
        --login you@zafco.com --key-env STAGING_ODOO_API_KEY --out upgrade-18
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.config import KNOWN_VERSIONS, normalize_version
from app.upgrade.inventory import Inventory, build_inventory, fetch_inventory, major_version
from app.upgrade.oca import check_oca
from app.upgrade.odoo_rpc import OdooConnection, OdooRpcError, XmlRpcOdooReader
from app.upgrade.profiles import UpgradeProfile, get_profile
from app.upgrade.repo_scan import scan_repository
from app.upgrade.report import render_plan
from app.upgrade.runner import (
    PrepareRequest,
    UpgradeError,
    check_target,
    load_baseline,
    run_prepare,
    run_verify,
    write_json,
)
from app.upgrade.snapshot import format_cutoff, parse_cutoff, take_snapshot


class CliError(Exception):
    pass


def _say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# --- argument helpers ------------------------------------------------------------


def _add_connection(parser: argparse.ArgumentParser, *, required: bool = True,
                    prefix: str = "", default_key_env: str = "ODOO_API_KEY") -> None:
    dash = f"{prefix}-" if prefix else ""
    parser.add_argument(f"--{dash}url", required=required, help="instance URL")
    parser.add_argument(f"--{dash}db", required=required, help="database name")
    parser.add_argument(f"--{dash}login", required=required, help="user login")
    parser.add_argument(
        f"--{dash}key-env",
        default=default_key_env,
        help=f"environment variable holding the API key (default {default_key_env})",
    )


def _connection(args: argparse.Namespace, prefix: str = "") -> OdooConnection | None:
    attr = f"{prefix}_" if prefix else ""
    url = getattr(args, f"{attr}url")
    if not url:
        return None
    key_env = getattr(args, f"{attr}key_env")
    secret = os.environ.get(key_env, "")
    if not secret:
        raise CliError(f"set the API key in ${key_env} (it is never taken as an argument)")
    return OdooConnection(
        url=url,
        database=getattr(args, f"{attr}db"),
        login=getattr(args, f"{attr}login"),
        secret=secret,
    )


def _target(raw: str, source: str) -> str:
    return check_target(raw, source)


_write_json = write_json


def _load_inventory(args: argparse.Namespace, profile: UpgradeProfile) -> Inventory:
    """From a live instance, or from a JSON export of ``ir.module.module`` rows."""
    if args.modules_json:
        data = json.loads(Path(args.modules_json).read_text(encoding="utf-8"))
        rows = data.get("records", data) if isinstance(data, dict) else data
        if not args.source_version:
            raise CliError("--source-version is required with --modules-json")
        return build_inventory(rows, profile, source_version=normalize_version(args.source_version))
    conn = _connection(args)
    if conn is None:
        raise CliError("give --url/--db/--login, or --modules-json")
    _say(f"reading installed modules from {conn.url} ...")
    return fetch_inventory(XmlRpcOdooReader(conn), profile)


# --- commands --------------------------------------------------------------------


def cmd_inventory(args: argparse.Namespace) -> int:
    profile = get_profile(args.profile)
    inventory = _load_inventory(args, profile)
    target = _target(args.target, inventory.source_version)
    out = Path(args.out)
    repo_modules = scan_repository(Path(args.repo)) if args.repo else None
    oca = check_oca(inventory.modules, target) if args.check_oca else None
    _write_json(out / "inventory.json", inventory.to_dict())
    (out / "UPGRADE_PLAN.md").write_text(
        render_plan(profile=profile, inventory=inventory, target_version=target,
                    repo_modules=repo_modules, migrations=None, oca_checks=oca,
                    baseline=None),
        encoding="utf-8",
    )
    _say(f"{inventory.counts()} -> {out / 'UPGRADE_PLAN.md'}")
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    profile = get_profile(args.profile)
    conn = _connection(args)
    assert conn is not None
    cutoff = parse_cutoff(args.cutoff) if args.cutoff else datetime.now(timezone.utc)
    _say(f"measuring totals on {conn.database} up to {format_cutoff(cutoff)} UTC ...")
    snapshot = take_snapshot(XmlRpcOdooReader(conn), profile, cutoff=cutoff,
                             label=args.label, database=conn.database)
    _write_json(Path(args.output), snapshot.to_dict())
    _say(f"wrote {args.output}")
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    """The one-click path."""
    rows = None
    if args.modules_json:
        data = json.loads(Path(args.modules_json).read_text(encoding="utf-8"))
        rows = data.get("records", data) if isinstance(data, dict) else data
    request = PrepareRequest(
        profile=get_profile(args.profile),
        target=args.target,
        connection=None if rows is not None else _connection(args),
        module_rows=rows,
        source_version=args.source_version,
        repo_dir=Path(args.repo) if args.repo else None,
        check_oca=args.check_oca,
        take_baseline=not args.no_baseline,
        cutoff=parse_cutoff(args.cutoff) if args.cutoff else None,
        skip_code=args.skip_code,
        use_sandbox=args.sandbox,
    )
    if request.connection is None and rows is None:
        raise CliError("give --url/--db/--login, or --modules-json")
    result = run_prepare(request, Path(args.out), progress=_progress)
    _say(f"done: {result.plan_path}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    staging = _connection(args)
    assert staging is not None
    comparison = run_verify(
        get_profile(args.profile),
        load_baseline(Path(args.baseline)),
        staging,
        Path(args.out),
        source=_connection(args, "source"),
        progress=_progress,
    )
    return 0 if comparison.passed else 1


def _progress(step: str, message: str, level: str = "info") -> None:
    _say(f"[{step}] {message}")


# --- parser ----------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.upgrade",
        description="Plan, prepare and verify an Odoo.sh instance upgrade (read-only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    versions = ", ".join(KNOWN_VERSIONS)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--profile", default="zafco", help="company profile (default zafco)")

    def inventory_source(p: argparse.ArgumentParser) -> None:
        _add_connection(p, required=False)
        p.add_argument("--modules-json", help="offline: JSON export of ir.module.module rows")
        p.add_argument("--source-version", help="source version, with --modules-json")

    p = sub.add_parser("inventory", help="classify installed modules and write the plan")
    common(p)
    inventory_source(p)
    p.add_argument("--target", required=True, help=f"target version ({versions})")
    p.add_argument("--repo", help="local checkout of the Odoo.sh repository (read-only)")
    p.add_argument("--check-oca", action="store_true", help="look up OCA ports on GitHub")
    p.add_argument("--out", required=True, help="output directory")
    p.set_defaults(func=cmd_inventory)

    p = sub.add_parser("snapshot", help="measure business totals up to a cutoff")
    common(p)
    _add_connection(p)
    p.add_argument("--cutoff", help="ISO-8601 time; default now")
    p.add_argument("--label", default="snapshot")
    p.add_argument("--output", required=True, help="JSON file to write")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("prepare", help="one click: plan, migrate own code, take baseline")
    common(p)
    inventory_source(p)
    p.add_argument("--target", required=True, help=f"target version ({versions})")
    p.add_argument("--repo", help="local checkout of the Odoo.sh repository (read-only)")
    p.add_argument("--check-oca", action="store_true", help="look up OCA ports on GitHub")
    p.add_argument("--skip-code", action="store_true", help="do not migrate own code")
    p.add_argument("--sandbox", action="store_true",
                   help="also install each module in the Docker sandbox (usually "
                   "fails on Enterprise/vendor dependencies; Odoo.sh staging is the "
                   "real check)")
    p.add_argument("--no-baseline", action="store_true", help="skip the baseline totals")
    p.add_argument("--cutoff", help="baseline cutoff, ISO-8601; default now")
    p.add_argument("--out", required=True, help="output directory")
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("verify", help="compare upgraded staging against the baseline")
    common(p)
    _add_connection(p, default_key_env="STAGING_ODOO_API_KEY")
    _add_connection(p, required=False, prefix="source")
    p.add_argument("--baseline", required=True, help="baseline.json from prepare/snapshot")
    p.add_argument("--out", required=True, help="output directory")
    p.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (CliError, UpgradeError, OdooRpcError, ValueError, FileNotFoundError) as exc:
        _say(f"error: {exc}")
        return 2


__all__ = ["main", "build_parser", "major_version"]
