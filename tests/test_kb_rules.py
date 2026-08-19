"""Tests for the rule registry and rule metadata.

These guard the KB's invariants rather than any single Odoo delta: scope
validation, no duplicate ids, hop adjacency, and the sweep semantics that make a
pre-14 removal fire on a 16->17 migration.
"""

from __future__ import annotations

import pytest

from app.config import KNOWN_VERSIONS, implemented_hops, plan_hops
from app.kb.rules import (
    AnalysisContext,
    Rule,
    RuleRegistry,
    RuleScope,
    load_rules,
)
from app.models import Confidence, Detector


def _context(source: str, target: str) -> AnalysisContext:
    return AnalysisContext(
        module_name="m",
        source_version=source,
        target_version=target,
        hops=plan_hops(source, target),
    )


def _noop_detect(_parsed, _source, _context):
    return ()


@pytest.fixture(scope="module")
def registry():
    return load_rules()


# --- registry invariants --------------------------------------------------------


def test_all_rule_modules_load(registry) -> None:
    assert len(registry) > 20, "expected a populated knowledge base"


def test_rule_ids_are_unique_and_namespaced(registry) -> None:
    ids = [rule.id for rule in registry]

    assert len(ids) == len(set(ids))
    for rule_id in ids:
        assert "." in rule_id, f"{rule_id} should be namespaced, e.g. 'xml.foo'"


def test_every_rule_has_usable_metadata(registry) -> None:
    for rule in registry:
        assert rule.pattern_description, f"{rule.id} has no pattern_description"
        assert rule.message or rule.pattern_description
        assert callable(rule.detect), f"{rule.id} has no detector"
        # A rule with no mechanical fix must tell the model what to do.
        if not rule.is_mechanical:
            assert rule.ai_context, f"{rule.id} routes to AI but has no ai_context"


def test_review_confidence_implies_review_status(registry) -> None:
    """A rule the sandbox cannot prove must not silently claim success."""
    for rule in registry:
        if rule.confidence is Confidence.REVIEW:
            assert rule.always_review or not rule.is_mechanical, (
                f"{rule.id} is REVIEW confidence but would be auto-applied "
                "without review"
            )


def test_javascript_rules_always_require_review(registry) -> None:
    """JS correctness is not provable by a module install."""
    for rule in registry:
        if rule.detector is Detector.JS:
            assert rule.always_review, f"{rule.id} must be always_review"


def test_duplicate_registration_is_rejected() -> None:
    local = RuleRegistry()
    rule = Rule(
        id="test.dupe",
        category="c",
        detector=Detector.AST,
        pattern_description="p",
        confidence=Confidence.HIGH,
        detect=_noop_detect,
        scope=RuleScope.SWEEP,
        applies_from="14.0",
        mechanical_fix=lambda *_: None,
    )
    local.register(rule)

    with pytest.raises(ValueError, match="duplicate rule id"):
        local.register(rule)


# --- scope validation -----------------------------------------------------------


def test_hop_rule_requires_adjacent_versions() -> None:
    with pytest.raises(ValueError, match="not an adjacent hop"):
        Rule(
            id="test.far",
            category="c",
            detector=Detector.AST,
            pattern_description="p",
            confidence=Confidence.HIGH,
            detect=_noop_detect,
            scope=RuleScope.HOP,
            source_version="14.0",
            target_version="17.0",
        )


def test_hop_rule_rejects_applies_from() -> None:
    with pytest.raises(ValueError, match="must not set applies_from"):
        Rule(
            id="test.mixed",
            category="c",
            detector=Detector.AST,
            pattern_description="p",
            confidence=Confidence.HIGH,
            detect=_noop_detect,
            scope=RuleScope.HOP,
            source_version="14.0",
            target_version="15.0",
            applies_from="14.0",
        )


def test_sweep_rule_requires_applies_from() -> None:
    with pytest.raises(ValueError, match="needs applies_from"):
        Rule(
            id="test.sweepless",
            category="c",
            detector=Detector.AST,
            pattern_description="p",
            confidence=Confidence.HIGH,
            detect=_noop_detect,
            scope=RuleScope.SWEEP,
        )


def test_unknown_version_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown"):
        Rule(
            id="test.badversion",
            category="c",
            detector=Detector.AST,
            pattern_description="p",
            confidence=Confidence.HIGH,
            detect=_noop_detect,
            scope=RuleScope.SWEEP,
            applies_from="9.0",
        )


# --- applicability --------------------------------------------------------------


def test_hop_rule_only_fires_for_its_own_hop(registry) -> None:
    rule = registry.get("v15.manifest_qweb_key")

    assert rule.applies_to(_context("14.0", "15.0")) is True
    assert rule.applies_to(_context("14.0", "20.0")) is True  # hop is in the chain
    assert rule.applies_to(_context("18.0", "19.0")) is False


def test_sweep_rule_fires_for_any_migration_reaching_its_version(registry) -> None:
    """The point of sweeps: a pre-14 removal must be caught at every hop."""
    api_one = registry.get("legacy.api_one_removed")

    for source, target in (("14.0", "15.0"), ("16.0", "17.0"), ("18.0", "19.0")):
        assert api_one.applies_to(_context(source, target)) is True


def test_attrs_rule_fires_on_18_to_19_even_though_removed_in_17(registry) -> None:
    """The regression this design exists to prevent."""
    attrs = registry.get("xml.attrs_to_python")

    assert attrs.applies_to(_context("18.0", "19.0")) is True
    assert attrs.applies_to(_context("16.0", "17.0")) is True
    # A migration that never reaches 17 must not apply 17 syntax.
    assert attrs.applies_to(_context("14.0", "15.0")) is False


def test_tree_to_list_does_not_fire_before_18(registry) -> None:
    tree_rule = registry.get("xml.tree_to_list")

    assert tree_rule.applies_to(_context("17.0", "18.0")) is True
    assert tree_rule.applies_to(_context("18.0", "19.0")) is True
    assert tree_rule.applies_to(_context("15.0", "16.0")) is False


def test_t_out_rules_do_not_fire_before_15(registry) -> None:
    """`t-out` does not exist before Odoo 15, so rewriting to it would break."""
    t_esc = registry.get("xml.t_esc_to_t_out")

    assert t_esc.applies_to(_context("14.0", "15.0")) is True
    assert t_esc.applies_to(_context("18.0", "19.0")) is True


def test_for_detector_filters_by_kind(registry) -> None:
    context = _context("18.0", "19.0")

    xml_rules = registry.for_detector(Detector.XML, context)
    ast_rules = registry.for_detector(Detector.AST, context)

    assert xml_rules and ast_rules
    assert all(r.detector is Detector.XML for r in xml_rules)
    assert all(r.detector is Detector.AST for r in ast_rules)
    assert {r.id for r in xml_rules} & {r.id for r in ast_rules} == set()


# --- coverage reporting ---------------------------------------------------------


def test_all_five_real_hops_are_implemented() -> None:
    """Every shipped Odoo transition has rules; the unreleased one does not."""
    covered = implemented_hops()

    assert covered == {
        ("14.0", "15.0"),
        ("15.0", "16.0"),
        ("16.0", "17.0"),
        ("17.0", "18.0"),
        ("18.0", "19.0"),
    }
    # Odoo 20 has not shipped, so claiming coverage would be a fabrication.
    assert ("19.0", "20.0") not in covered
    assert KNOWN_VERSIONS[-1] == "20.0"


def test_each_hop_module_registers_at_least_one_hop_rule(registry) -> None:
    """Each of the five files owns real, hop-specific knowledge."""
    hop_rules: dict[tuple[str, str], list[str]] = {}
    for rule in registry:
        if rule.scope is RuleScope.HOP:
            key = (rule.source_version, rule.target_version)
            hop_rules.setdefault(key, []).append(rule.id)

    for hop in (
        ("14.0", "15.0"),
        ("15.0", "16.0"),
        ("16.0", "17.0"),
        ("18.0", "19.0"),
    ):
        assert hop_rules.get(hop), f"no hop-specific rule for {hop}"

    # 17->18 is entirely the tree->list rename, which sweeps forward.
    sweeps_from_18 = [
        r.id for r in registry if r.scope is RuleScope.SWEEP and r.applies_from == "18.0"
    ]
    assert sweeps_from_18


def test_no_rules_claim_to_cover_odoo_20() -> None:
    """Odoo 20 is unreleased; inventing rules for it would be worse than none."""
    registry = load_rules()

    for rule in registry:
        if rule.scope is RuleScope.HOP:
            assert rule.target_version != "20.0", (
                f"{rule.id} claims to migrate to Odoo 20, which has not shipped"
            )
        else:
            assert rule.applies_from != "20.0", f"{rule.id} sweeps from Odoo 20"
