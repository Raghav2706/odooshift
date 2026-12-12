"""Business totals before and after the upgrade, and the comparison between them.

An upgrade that installs cleanly can still have lost data: a dropped field, a
journal entry whose lines were rewritten, a stock move left in a new state. The
cheapest strong check is to add things up on both sides and compare, per
company:

* the general ledger (posted debit, credit and balance) -- if the books still
  balance to the cent, accounting survived;
* customer invoices, credit notes, vendor bills and refunds (count and total);
* confirmed sales orders (count and total);
* done stock moves (count and quantity);
* customers.

Every query is bounded by a **cutoff**: only records created at or before it
count. Take the baseline when Odoo.sh copies production for the upgrade and use
that moment as the cutoff; records created on production afterwards then cannot
cause false mismatches. Records *edited* after the cutoff still can, which is
why :func:`measure_drift` exists.
"""

from __future__ import annotations

import enum
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.upgrade.odoo_rpc import OdooReader, OdooRpcError
from app.upgrade.profiles import UpgradeProfile

SNAPSHOT_FORMAT = 1


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    model: str
    domain: tuple[tuple[str, str, Any], ...]
    #: Fields summed per company. ``__count`` is always recorded as well.
    sums: tuple[str, ...] = ()
    #: Date field bounded by the cutoff.
    cutoff_field: str = "create_date"


METRICS: tuple[Metric, ...] = (
    Metric(
        "ledger",
        "Posted journal items",
        "account.move.line",
        (("parent_state", "=", "posted"),),
        ("debit", "credit", "balance"),
    ),
    Metric(
        "customer_invoices",
        "Posted customer invoices",
        "account.move",
        (("move_type", "=", "out_invoice"), ("state", "=", "posted")),
        ("amount_total_signed",),
    ),
    Metric(
        "customer_credit_notes",
        "Posted customer credit notes",
        "account.move",
        (("move_type", "=", "out_refund"), ("state", "=", "posted")),
        ("amount_total_signed",),
    ),
    Metric(
        "vendor_bills",
        "Posted vendor bills",
        "account.move",
        (("move_type", "=", "in_invoice"), ("state", "=", "posted")),
        ("amount_total_signed",),
    ),
    Metric(
        "vendor_refunds",
        "Posted vendor refunds",
        "account.move",
        (("move_type", "=", "in_refund"), ("state", "=", "posted")),
        ("amount_total_signed",),
    ),
    Metric(
        "sale_orders",
        "Confirmed sales orders",
        "sale.order",
        (("state", "=", "sale"),),
        ("amount_total",),
    ),
    Metric(
        "stock_moves",
        "Done stock moves",
        "stock.move",
        (("state", "=", "done"),),
        ("product_qty",),
    ),
    Metric(
        "customers",
        "Customers",
        "res.partner",
        (("customer_rank", ">", 0),),
    ),
)

COUNT = "__count"


def format_cutoff(moment: datetime) -> str:
    """Odoo stores UTC without a zone: ``YYYY-MM-DD HH:MM:SS``."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def parse_cutoff(raw: str) -> datetime:
    """Accept ISO-8601 (``2026-12-12T09:30:00Z``) or Odoo's own format."""
    text = raw.strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"cannot read cutoff {raw!r}; use ISO-8601") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _domain(metric: Metric, company_ids: list[int], cutoff: str) -> list[list[Any]]:
    domain = [list(term) for term in metric.domain]
    domain.append(["company_id", "in", company_ids])
    domain.append([metric.cutoff_field, "<=", cutoff])
    return domain


def _company_id(value: Any) -> int | None:
    # read_group returns many2one groups as [id, display_name] or False.
    if isinstance(value, (list, tuple)) and value:
        return int(value[0])
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _measure(
    reader: OdooReader, metric: Metric, company_ids: list[int], cutoff: str
) -> dict[int, dict[str, float]]:
    fields = [f"{name}:sum" for name in metric.sums]
    rows = reader.read_group(
        metric.model, _domain(metric, company_ids, cutoff), fields, ["company_id"]
    )
    values: dict[int, dict[str, float]] = {cid: {COUNT: 0} for cid in company_ids}
    for row in rows:
        cid = _company_id(row.get("company_id"))
        if cid is None or cid not in values:
            continue
        count = row.get("__count", row.get("company_id_count", 0))
        bucket = values[cid]
        bucket[COUNT] = int(count or 0)
        for name in metric.sums:
            bucket[name] = round(float(row.get(name) or 0.0), 6)
    for bucket in values.values():
        for name in metric.sums:
            bucket.setdefault(name, 0.0)
    return values


@dataclass
class Snapshot:
    label: str
    database: str
    server_version: str
    profile: str
    cutoff: str
    taken_at: str
    #: metric key -> company id (as str, for JSON) -> measure -> value
    values: dict[str, dict[str, dict[str, float]]] = field(default_factory=dict)
    #: metric key -> error, for metrics the instance could not answer
    errors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": SNAPSHOT_FORMAT,
            "label": self.label,
            "database": self.database,
            "server_version": self.server_version,
            "profile": self.profile,
            "cutoff": self.cutoff,
            "taken_at": self.taken_at,
            "values": self.values,
            "errors": self.errors,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Snapshot":
        if data.get("format") != SNAPSHOT_FORMAT:
            raise ValueError(
                f"unsupported snapshot format {data.get('format')!r}; "
                f"expected {SNAPSHOT_FORMAT}"
            )
        return cls(
            label=data["label"],
            database=data["database"],
            server_version=data["server_version"],
            profile=data["profile"],
            cutoff=data["cutoff"],
            taken_at=data["taken_at"],
            values=data.get("values", {}),
            errors=data.get("errors", {}),
        )


def take_snapshot(
    reader: OdooReader,
    profile: UpgradeProfile,
    *,
    cutoff: datetime,
    label: str,
    database: str,
    metrics: Iterable[Metric] = METRICS,
) -> Snapshot:
    """Measure every metric for the profile's companies, up to ``cutoff``."""
    cutoff_text = format_cutoff(cutoff)
    snapshot = Snapshot(
        label=label,
        database=database,
        server_version=reader.server_version(),
        profile=profile.key,
        cutoff=cutoff_text,
        taken_at=format_cutoff(datetime.now(timezone.utc)),
    )
    ids = profile.company_ids()
    for metric in metrics:
        try:
            measured = _measure(reader, metric, ids, cutoff_text)
        except OdooRpcError as exc:
            # A missing app (no stock, say) is reported, not fatal.
            snapshot.errors[metric.key] = str(exc)
            continue
        snapshot.values[metric.key] = {str(cid): v for cid, v in measured.items()}
    return snapshot


# --- comparison ---------------------------------------------------------------


class Verdict(str, enum.Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    #: Differs, but records in scope were edited on the source after the cutoff,
    #: so the difference may be ordinary activity rather than upgrade damage.
    DRIFT = "drift"
    MISSING = "missing"


@dataclass(frozen=True)
class Difference:
    metric: str
    company_id: int
    measure: str
    before: float | None
    after: float | None
    verdict: Verdict

    @property
    def delta(self) -> float | None:
        if self.before is None or self.after is None:
            return None
        return self.after - self.before


#: Absolute tolerance for summed amounts: rounding in a currency's smallest unit.
AMOUNT_TOLERANCE = 0.01


def _equal(measure: str, before: float, after: float) -> bool:
    if measure == COUNT:
        return int(before) == int(after)
    return math.isclose(before, after, rel_tol=0.0, abs_tol=AMOUNT_TOLERANCE)


@dataclass
class Comparison:
    before: Snapshot
    after: Snapshot
    differences: list[Difference]
    warnings: list[str]

    @property
    def failures(self) -> list[Difference]:
        return [
            d for d in self.differences
            if d.verdict in (Verdict.MISMATCH, Verdict.MISSING)
        ]

    @property
    def drifted(self) -> list[Difference]:
        return [d for d in self.differences if d.verdict is Verdict.DRIFT]

    @property
    def passed(self) -> bool:
        return not self.failures and not self.drifted

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "before": {"label": self.before.label, "database": self.before.database,
                       "server_version": self.before.server_version},
            "after": {"label": self.after.label, "database": self.after.database,
                      "server_version": self.after.server_version},
            "cutoff": self.before.cutoff,
            "warnings": self.warnings,
            "differences": [
                {
                    "metric": d.metric,
                    "company_id": d.company_id,
                    "measure": d.measure,
                    "before": d.before,
                    "after": d.after,
                    "delta": d.delta,
                    "verdict": d.verdict.value,
                }
                for d in self.differences
            ],
        }


def compare(
    before: Snapshot,
    after: Snapshot,
    *,
    drift: dict[str, dict[int, int]] | None = None,
) -> Comparison:
    """Compare two snapshots measure by measure.

    ``drift`` (from :func:`measure_drift`) downgrades a mismatch to
    :attr:`Verdict.DRIFT` where in-scope records were edited after the cutoff.
    Drift still fails the check: it means "re-run the baseline", not "fine".
    """
    warnings: list[str] = []
    if before.cutoff != after.cutoff:
        warnings.append(
            f"snapshots use different cutoffs ({before.cutoff} vs {after.cutoff}); "
            "totals are not comparable"
        )
    if before.profile != after.profile:
        warnings.append(f"snapshots use different profiles ({before.profile} vs {after.profile})")
    for side in (before, after):
        for key, error in side.errors.items():
            warnings.append(f"{side.label}: could not measure {key}: {error}")

    drift = drift or {}
    differences: list[Difference] = []
    for metric_key in sorted(set(before.values) | set(after.values)):
        b_metric = before.values.get(metric_key)
        a_metric = after.values.get(metric_key)
        if b_metric is None or a_metric is None:
            continue  # already reported as a measuring error
        for company_key in sorted(set(b_metric) | set(a_metric), key=int):
            b_vals = b_metric.get(company_key, {})
            a_vals = a_metric.get(company_key, {})
            for measure in sorted(set(b_vals) | set(a_vals)):
                b = b_vals.get(measure)
                a = a_vals.get(measure)
                if b is None or a is None:
                    verdict = Verdict.MISSING
                elif _equal(measure, b, a):
                    verdict = Verdict.MATCH
                elif drift.get(metric_key, {}).get(int(company_key), 0) > 0:
                    verdict = Verdict.DRIFT
                else:
                    verdict = Verdict.MISMATCH
                differences.append(
                    Difference(metric_key, int(company_key), measure, b, a, verdict)
                )
    return Comparison(before, after, differences, warnings)


def measure_drift(
    reader: OdooReader,
    profile: UpgradeProfile,
    *,
    cutoff: str,
    metrics: Iterable[Metric] = METRICS,
) -> dict[str, dict[int, int]]:
    """Count in-scope records on the *source* edited after the cutoff.

    Those records existed when the copy was taken but have changed since, so a
    difference in their totals is expected and says nothing about the upgrade.
    """
    result: dict[str, dict[int, int]] = {}
    for metric in metrics:
        per_company: dict[int, int] = {}
        for cid in profile.company_ids():
            domain = [list(t) for t in metric.domain] + [
                ["company_id", "=", cid],
                [metric.cutoff_field, "<=", cutoff],
                ["write_date", ">", cutoff],
            ]
            try:
                per_company[cid] = reader.search_count(metric.model, domain)
            except OdooRpcError:
                per_company[cid] = 0
        result[metric.key] = per_company
    return result
