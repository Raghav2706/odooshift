"""Rule registry: the version-delta knowledge base.

Two kinds of rule, because Odoo breakages come in two shapes:

**Hop rules** fire only when a specific adjacent hop is in the migration plan.
Use these for changes that are meaningful *at* that transition -- a settings view
restructure, a new manifest requirement.

**Sweep rules** fire whenever the job's target version is at or past the release
where the replacement API landed, regardless of the declared source. This exists
because most real breakages predate the hop a user asks for: ``@api.one`` was
removed in v13, so a module declared as "14.0" that still uses it is *already*
broken, and a 16→17 migration must still catch it. Gating that on a 13→14 hop
nobody requests would silently skip it.

A rule owns its own detection. The analyzer parses each file once and hands the
tree to every applicable rule of the matching detector kind, so the analyzer
stays rule-agnostic and knowledge stays here.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.config import KNOWN_VERSIONS, version_index
from app.models import Confidence, Detector


class RuleScope(str, enum.Enum):
    """When a rule is applicable to a migration."""

    #: Only when this exact adjacent hop is in the plan.
    HOP = "hop"
    #: Whenever the target version is >= ``applies_from``.
    SWEEP = "sweep"


@dataclass(frozen=True)
class AnalysisContext:
    """What a detector knows about the job beyond the file in front of it."""

    module_name: str
    source_version: str
    target_version: str
    #: Adjacent hops the orchestrator planned, e.g. ``(("18.0", "19.0"),)``.
    hops: tuple[tuple[str, str], ...]
    #: Module-relative paths of every file in the module, for cross-file checks
    #: (a security CSV referencing a model defined elsewhere, for instance).
    files: tuple[str, ...] = ()
    #: Model names declared by the module's Python, filled in by the analyzer
    #: before XML/CSV rules run.
    declared_models: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RawFinding:
    """A detector's output, before it becomes a persisted ``Finding``.

    Carries only what the detector can know; the analyzer attaches the rule id,
    category, confidence and detector kind.
    """

    line_start: int | None = None
    line_end: int | None = None
    #: Overrides the rule's default message when the detail matters.
    message: str | None = None
    snippet: str | None = None
    #: Anything the transformer needs that re-parsing would not reveal, e.g. the
    #: attribute name and domain string for an ``attrs`` rewrite.
    payload: dict[str, Any] = field(default_factory=dict)


#: A detector receives the parsed artefact for its kind plus the context.
#: ast rules get an ``ast.Module``, xml rules an ``lxml`` root element,
#: manifest rules the evaluated dict, csv/js rules the raw text.
Detect = Callable[[Any, str, AnalysisContext], Iterable[RawFinding]]

@dataclass
class FixResult:
    """Outcome of running one mechanical fix over one file.

    File-level rather than per-occurrence: a fix rewrites every instance of its
    pattern in the file in one pass. That avoids offset bookkeeping between
    successive edits, and matches the audit model of one ``Change`` row per
    (rule, file).
    """

    text: str
    #: Occurrences successfully rewritten.
    applied: int = 0
    #: Occurrences deliberately left alone, with why -- these become
    #: needs-review notes rather than silent omissions.
    declined: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        """Whether anything was actually rewritten."""
        return self.applied > 0


#: Applies a deterministic edit to a whole file. A rule with ``None`` here has no
#: mechanical fix and routes to the AI instead.
MechanicalFix = Callable[[str, "AnalysisContext"], FixResult]


@dataclass(frozen=True)
class Rule:
    """One version delta: how to spot it, and how (or whether) to fix it."""

    id: str
    category: str
    detector: Detector
    pattern_description: str
    confidence: Confidence
    detect: Detect
    #: Injected into the AI prompt when there is no mechanical fix.
    ai_context: str = ""
    #: Default finding message; a detector may override per occurrence.
    message: str = ""

    scope: RuleScope = RuleScope.SWEEP
    #: Required for ``HOP`` scope.
    source_version: str | None = None
    target_version: str | None = None
    #: Required for ``SWEEP`` scope: the release where the replacement exists.
    applies_from: str | None = None

    mechanical_fix: MechanicalFix | None = None
    #: Force ``needs_review`` even after a successful edit. Set for anything the
    #: install sandbox cannot prove -- JavaScript above all.
    always_review: bool = False

    def __post_init__(self) -> None:
        if self.scope is RuleScope.HOP:
            if not (self.source_version and self.target_version):
                raise ValueError(
                    f"rule {self.id!r}: HOP scope needs source_version and "
                    "target_version"
                )
            if self.applies_from is not None:
                raise ValueError(
                    f"rule {self.id!r}: HOP scope must not set applies_from"
                )
            for version in (self.source_version, self.target_version):
                if version not in KNOWN_VERSIONS:
                    raise ValueError(f"rule {self.id!r}: unknown version {version!r}")
            if version_index(self.target_version) - version_index(
                self.source_version
            ) != 1:
                raise ValueError(
                    f"rule {self.id!r}: {self.source_version} -> "
                    f"{self.target_version} is not an adjacent hop"
                )
        else:
            if not self.applies_from:
                raise ValueError(f"rule {self.id!r}: SWEEP scope needs applies_from")
            if self.source_version or self.target_version:
                raise ValueError(
                    f"rule {self.id!r}: SWEEP scope must not set source/target"
                )
            if self.applies_from not in KNOWN_VERSIONS:
                raise ValueError(
                    f"rule {self.id!r}: unknown applies_from {self.applies_from!r}"
                )

    @property
    def is_mechanical(self) -> bool:
        """True when a deterministic fix exists, so no AI call is needed."""
        return self.mechanical_fix is not None

    def applies_to(self, context: AnalysisContext) -> bool:
        """Whether this rule should run for the given migration."""
        if self.scope is RuleScope.HOP:
            return (self.source_version, self.target_version) in context.hops
        return version_index(context.target_version) >= version_index(
            self.applies_from  # type: ignore[arg-type]
        )


class RuleRegistry:
    """Ordered collection of rules, keyed by id."""

    def __init__(self) -> None:
        self._rules: dict[str, Rule] = {}

    def register(self, rule: Rule) -> Rule:
        """Add a rule, rejecting duplicate ids."""
        if rule.id in self._rules:
            raise ValueError(f"duplicate rule id {rule.id!r}")
        self._rules[rule.id] = rule
        return rule

    def __len__(self) -> int:
        return len(self._rules)

    def __iter__(self) -> Iterator[Rule]:
        return iter(self._rules.values())

    def __contains__(self, rule_id: object) -> bool:
        return rule_id in self._rules

    def get(self, rule_id: str) -> Rule:
        """Return a rule by id, raising ``KeyError`` if unknown."""
        return self._rules[rule_id]

    def all(self) -> tuple[Rule, ...]:
        """Every registered rule, in registration order."""
        return tuple(self._rules.values())

    def for_context(self, context: AnalysisContext) -> tuple[Rule, ...]:
        """Rules applicable to one migration."""
        return tuple(r for r in self._rules.values() if r.applies_to(context))

    def for_detector(
        self, detector: Detector, context: AnalysisContext
    ) -> tuple[Rule, ...]:
        """Applicable rules that consume a given parsed artefact kind."""
        return tuple(r for r in self.for_context(context) if r.detector is detector)

    def implemented_hops(self) -> frozenset[tuple[str, str]]:
        """Adjacent hops the knowledge base actually says something about.

        A hop counts as implemented when a ``HOP`` rule targets it, or when a
        ``SWEEP`` rule *landed at* its target version (``applies_from == target``).

        The equality matters. A sweep from 15.0 stays applicable to every later
        migration, but that is inherited baggage, not knowledge about the 19→20
        transition -- treating ``applies_from <= target`` as coverage would let
        the API claim every future hop is implemented the moment one old rule
        exists, which is precisely the false confidence this tool exists to
        avoid.
        """
        hops: set[tuple[str, str]] = set()
        for index in range(len(KNOWN_VERSIONS) - 1):
            source, target = KNOWN_VERSIONS[index], KNOWN_VERSIONS[index + 1]
            for rule in self._rules.values():
                if rule.scope is RuleScope.HOP:
                    if (rule.source_version, rule.target_version) == (source, target):
                        hops.add((source, target))
                        break
                elif rule.applies_from == target:
                    hops.add((source, target))
                    break
        return frozenset(hops)


#: Process-wide registry. Rule modules populate it at import time.
registry = RuleRegistry()


def register(rule: Rule) -> Rule:
    """Register ``rule`` in the process-wide registry."""
    return registry.register(rule)


#: Rule modules, imported for their registration side effects. Adding a hop
#: means adding one module here.
RULE_MODULES: Sequence[str] = (
    "app.kb.rules_14_to_15",
    "app.kb.rules_15_to_16",
    "app.kb.rules_16_to_17",
    "app.kb.rules_17_to_18",
    "app.kb.rules_18_to_19",
)

_loaded = False


def load_rules() -> RuleRegistry:
    """Import every rule module once and return the populated registry."""
    global _loaded
    if not _loaded:
        import importlib

        for module in RULE_MODULES:
            importlib.import_module(module)
        _loaded = True
    return registry
