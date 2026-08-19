"""Tests for the Odoo domain → Python expression translator.

Domains are prefix notation, so grouping is positional and the parser is where
this either works or silently produces a wrong condition. These tests are dense
on purpose: a mistranslated modifier hides or shows the wrong field in
production, and an install would still pass.
"""

from __future__ import annotations

import pytest

from app.kb.domain import (
    DomainTranslationError,
    combine_invisible,
    parse_attrs_literal,
    parse_domain,
    states_to_invisible,
    translate_domain,
    translate_domain_literal,
)

# --- single leaves --------------------------------------------------------------


@pytest.mark.parametrize(
    "domain,expected",
    [
        ([("state", "=", "draft")], "state == 'draft'"),
        ([("state", "!=", "draft")], "state != 'draft'"),
        ([("state", "<>", "draft")], "state != 'draft'"),
        ([("amount", ">", 0)], "amount > 0"),
        ([("amount", ">=", 20.5)], "amount >= 20.5"),
        ([("amount", "<", 100)], "amount < 100"),
        ([("amount", "<=", 0)], "amount <= 0"),
        ([("qty", "==", 3)], "qty == 3"),
    ],
)
def test_comparison_operators(domain, expected: str) -> None:
    assert translate_domain(domain) == expected


@pytest.mark.parametrize(
    "domain,expected",
    [
        ([("state", "in", ["a", "b"])], "state in ('a', 'b')"),
        ([("state", "not in", ["a", "b"])], "state not in ('a', 'b')"),
        ([("state", "in", ("a",))], "state in ('a',)"),
        ([("state", "in", "draft")], "state in ('draft',)"),
        ([("id", "in", [1, 2, 3])], "id in (1, 2, 3)"),
    ],
)
def test_membership_operators(domain, expected: str) -> None:
    assert translate_domain(domain) == expected


def test_single_element_membership_keeps_tuple_comma() -> None:
    """Without the trailing comma `('a')` is a string, not a tuple."""
    assert translate_domain([("state", "in", ["a"])]) == "state in ('a',)"


def test_dotted_and_parent_fields_pass_through() -> None:
    assert translate_domain([("partner_id.country_id", "=", 1)]) == (
        "partner_id.country_id == 1"
    )
    assert translate_domain([("parent.state", "=", "done")]) == "parent.state == 'done'"


# --- the False special case -----------------------------------------------------


def test_equals_false_becomes_truthiness_test() -> None:
    """`[] == False` is False in Python, so the literal comparison is wrong."""
    assert translate_domain([("partner_id", "=", False)]) == "not partner_id"


def test_not_equals_false_becomes_bare_field() -> None:
    assert translate_domain([("partner_id", "!=", False)]) == "partner_id"


def test_true_keeps_an_explicit_comparison() -> None:
    assert translate_domain([("flag", "=", True)]) == "flag == True"


def test_none_value_is_rendered_as_none() -> None:
    assert translate_domain([("x", "!=", None)]) == "x != None"


# --- implicit AND ---------------------------------------------------------------


def test_consecutive_leaves_are_implicitly_anded() -> None:
    assert translate_domain(
        [("state", "=", "draft"), ("amount", ">", 0)]
    ) == "state == 'draft' and amount > 0"


def test_three_consecutive_leaves() -> None:
    assert translate_domain(
        [("a", "=", 1), ("b", "=", 2), ("c", "=", 3)]
    ) == "a == 1 and b == 2 and c == 3"


# --- explicit operators ---------------------------------------------------------


def test_explicit_and() -> None:
    assert translate_domain(
        ["&", ("a", "=", 1), ("b", "=", 2)]
    ) == "a == 1 and b == 2"


def test_explicit_or() -> None:
    assert translate_domain(["|", ("a", "=", 1), ("b", "=", 2)]) == "a == 1 or b == 2"


def test_not_wraps_its_operand() -> None:
    assert translate_domain(["!", ("a", "=", 1)]) == "not a == 1"


def test_not_over_a_boolop_is_parenthesised() -> None:
    assert translate_domain(
        ["!", "|", ("a", "=", 1), ("b", "=", 2)]
    ) == "not (a == 1 or b == 2)"


# --- precedence and nesting -----------------------------------------------------


def test_or_of_and_needs_no_parens() -> None:
    """`and` binds tighter than `or`, so the natural rendering is correct."""
    assert translate_domain(
        ["|", ("a", "=", 1), "&", ("b", "=", 2), ("c", "=", 3)]
    ) == "a == 1 or b == 2 and c == 3"


def test_and_of_or_must_be_parenthesised() -> None:
    """This is the case a naive translator gets wrong."""
    assert translate_domain(
        ["&", "|", ("a", "=", 1), ("b", "=", 2), ("c", "=", 3)]
    ) == "(a == 1 or b == 2) and c == 3"


def test_and_of_or_on_the_right_is_parenthesised() -> None:
    assert translate_domain(
        ["&", ("c", "=", 3), "|", ("a", "=", 1), ("b", "=", 2)]
    ) == "c == 3 and (a == 1 or b == 2)"


def test_same_operator_chains_are_flattened() -> None:
    assert translate_domain(
        ["&", ("a", "=", 1), "&", ("b", "=", 2), ("c", "=", 3)]
    ) == "a == 1 and b == 2 and c == 3"
    assert translate_domain(
        ["|", ("a", "=", 1), "|", ("b", "=", 2), ("c", "=", 3)]
    ) == "a == 1 or b == 2 or c == 3"


def test_deeply_nested_mixed_domain() -> None:
    domain = [
        "&",
        "|",
        ("state", "=", "draft"),
        ("state", "=", "sent"),
        "!",
        "&",
        ("partner_id", "!=", False),
        ("amount", ">", 100),
    ]

    assert translate_domain(domain) == (
        "(state == 'draft' or state == 'sent') "
        "and not (partner_id and amount > 100)"
    )


def test_or_of_two_ands() -> None:
    domain = [
        "|",
        "&",
        ("a", "=", 1),
        ("b", "=", 2),
        "&",
        ("c", "=", 3),
        ("d", "=", 4),
    ]

    assert translate_domain(domain) == (
        "a == 1 and b == 2 or c == 3 and d == 4"
    )


def test_the_fixture_nested_domain_translates() -> None:
    """The exact shape used in the demo fixture's sale order view."""
    domain = [
        "&",
        ("state", "not in", ("draft", "sent")),
        "|",
        ("needs_discount_approval", "=", True),
        ("discount_approval_id", "!=", False),
    ]

    assert translate_domain(domain) == (
        "state not in ('draft', 'sent') "
        "and (needs_discount_approval == True or discount_approval_id)"
    )


# --- structural parsing ---------------------------------------------------------


def test_tuple_domain_is_accepted() -> None:
    assert translate_domain((("a", "=", 1),)) == "a == 1"


def test_list_leaves_are_accepted() -> None:
    """Odoo domains from JSON use lists, not tuples, for leaves."""
    assert translate_domain([["a", "=", 1]]) == "a == 1"


def test_parse_returns_a_node_tree() -> None:
    node = parse_domain(["|", ("a", "=", 1), ("b", "=", 2)])

    assert node.render() == "a == 1 or b == 2"


# --- refusals -------------------------------------------------------------------


@pytest.mark.parametrize(
    "operator",
    ["like", "not like", "ilike", "not ilike", "=like", "=ilike", "child_of", "parent_of", "=?", "any", "not any"],
)
def test_search_only_operators_are_refused(operator: str) -> None:
    """Producing a plausible-looking expression here would be worse than failing."""
    with pytest.raises(DomainTranslationError, match="search operator|unknown"):
        translate_domain([("name", operator, "x")])


def test_unknown_operator_is_refused() -> None:
    with pytest.raises(DomainTranslationError, match="unknown domain operator"):
        translate_domain([("name", "≈", "x")])


@pytest.mark.parametrize(
    "domain",
    [
        [],
        "not a list",
        42,
        ["&", ("a", "=", 1)],  # operator missing its second operand
        ["!"],  # negation with no operand
        [("a", "=")],  # 2-tuple is not a leaf
        [("a", "=", 1, 2)],  # 4-tuple is not a leaf
        ["nonsense"],
        [(1, "=", 1)],  # non-string field
        [("a", 5, 1)],  # non-string operator
    ],
)
def test_malformed_domains_are_refused(domain) -> None:
    with pytest.raises(DomainTranslationError):
        translate_domain(domain)


def test_empty_membership_collection_is_refused() -> None:
    with pytest.raises(DomainTranslationError, match="always"):
        translate_domain([("state", "in", [])])


def test_constant_boolean_domain_is_refused() -> None:
    with pytest.raises(DomainTranslationError, match="constant boolean"):
        translate_domain([True])


def test_unrenderable_value_is_refused() -> None:
    with pytest.raises(DomainTranslationError, match="cannot render value"):
        translate_domain([("x", "=", {1: 2})])


def test_empty_field_name_is_refused() -> None:
    with pytest.raises(DomainTranslationError, match="empty field"):
        translate_domain([("  ", "=", 1)])


# --- literal parsing ------------------------------------------------------------


def test_translate_from_literal_text() -> None:
    assert translate_domain_literal("[('state', '!=', 'draft')]") == "state != 'draft'"


def test_non_literal_text_is_refused() -> None:
    with pytest.raises(DomainTranslationError, match="not a Python literal"):
        translate_domain_literal("[('state', '=', some_variable)]")


def test_code_in_a_domain_is_not_executed(tmp_path) -> None:
    """literal_eval, never eval."""
    sentinel = tmp_path / "PWNED"
    payload = (
        "[('x', '=', __import__('pathlib').Path(%r).write_text('x'))]" % str(sentinel)
    )

    with pytest.raises(DomainTranslationError):
        translate_domain_literal(payload)

    assert not sentinel.exists()


def test_parse_attrs_literal() -> None:
    attrs = parse_attrs_literal(
        "{'invisible': [('state', '=', 'draft')], 'readonly': [('a', '=', 1)]}"
    )

    assert set(attrs) == {"invisible", "readonly"}
    assert translate_domain(attrs["invisible"]) == "state == 'draft'"


def test_parse_attrs_rejects_non_dict() -> None:
    with pytest.raises(DomainTranslationError, match="attrs must be a dict"):
        parse_attrs_literal("[('a', '=', 1)]")


# --- states shorthand -----------------------------------------------------------


def test_states_single_value() -> None:
    assert states_to_invisible(["draft"]) == "state not in ('draft',)"


def test_states_multiple_values() -> None:
    assert states_to_invisible(["draft", "sent"]) == "state not in ('draft', 'sent')"


def test_states_strips_whitespace_and_blanks() -> None:
    assert states_to_invisible([" draft ", "", "sent"]) == (
        "state not in ('draft', 'sent')"
    )


def test_empty_states_is_refused() -> None:
    with pytest.raises(DomainTranslationError):
        states_to_invisible([])


# --- combining ------------------------------------------------------------------


def test_combine_single_expression_is_unchanged() -> None:
    assert combine_invisible("state == 'draft'") == "state == 'draft'"


def test_combine_parenthesises_each_operand() -> None:
    """Precedence of the existing expression is unknown, so always parenthesise."""
    assert combine_invisible("a and b", "state not in ('draft',)") == (
        "(a and b) or (state not in ('draft',))"
    )


def test_combine_ignores_blanks() -> None:
    assert combine_invisible("", "  ", "a == 1") == "a == 1"


def test_combine_with_nothing_is_refused() -> None:
    with pytest.raises(DomainTranslationError):
        combine_invisible("", "   ")
