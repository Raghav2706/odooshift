"""Odoo domain → Python expression translator.

Odoo domains are **prefix (Polish) notation**: a flat list where ``'&'`` and
``'|'`` are binary operators, ``'!'`` is unary, and anything else is a
``(field, operator, value)`` leaf. Consecutive leaves are implicitly ANDed. So

    ['|', ('a', '=', 1), '&', ('b', '=', 2), ('c', '=', 3)]

means ``a == 1 or (b == 2 and c == 3)`` -- which a regex cannot work out, because
the grouping is positional rather than delimited. Hence a real parser.

Used by the Odoo 17 ``attrs``/``states`` rewrite, where a domain has to become a
Python expression evaluated against the record.

**Operators that cannot be translated raise.** ``like``, ``ilike``, ``child_of``
and friends are ORM *search* operators with no meaning in a view modifier, so
producing something plausible-looking would be worse than declining: the caller
turns the exception into a needs-review finding.
"""

from __future__ import annotations

import ast
from abc import ABC, abstractmethod
from dataclasses import dataclass

#: Domain operators that map onto a Python comparison.
COMPARISON_OPERATORS: dict[str, str] = {
    "=": "==",
    "==": "==",
    "!=": "!=",
    "<>": "!=",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
    "in": "in",
    "not in": "not in",
}

#: Search-only operators. Valid in a domain, meaningless in a view modifier.
UNTRANSLATABLE_OPERATORS = frozenset(
    {
        "like",
        "not like",
        "ilike",
        "not ilike",
        "=like",
        "=ilike",
        "child_of",
        "parent_of",
        "=?",
        "any",
        "not any",
    }
)

_AND = "&"
_OR = "|"
_NOT = "!"

# Python operator precedence, lowest first. Used to decide parenthesisation.
_PREC_OR = 1
_PREC_AND = 2
_PREC_NOT = 3
_PREC_ATOM = 4


class DomainTranslationError(ValueError):
    """Raised when a domain cannot be expressed as a Python expression."""


class Node(ABC):
    """A parsed domain node."""

    #: Precedence of the rendered expression, for parenthesisation.
    precedence: int = _PREC_ATOM

    @abstractmethod
    def render(self) -> str:
        """Render this node as a Python expression."""

    def render_within(self, parent_precedence: int) -> str:
        """Render, parenthesised if the parent binds more tightly."""
        text = self.render()
        return f"({text})" if self.precedence < parent_precedence else text


@dataclass(frozen=True)
class Leaf(Node):
    """A ``(field, operator, value)`` condition."""

    field: str
    operator: str
    value: object

    precedence: int = _PREC_ATOM

    def render(self) -> str:
        operator = self.operator.strip().lower()
        if operator in UNTRANSLATABLE_OPERATORS:
            raise DomainTranslationError(
                f"operator {self.operator!r} is a search operator with no "
                "equivalent in a view modifier expression"
            )
        python_operator = COMPARISON_OPERATORS.get(operator)
        if python_operator is None:
            raise DomainTranslationError(f"unknown domain operator {self.operator!r}")

        field = self.field.strip()
        if not field:
            raise DomainTranslationError("domain leaf has an empty field name")

        # `= False` / `!= False` are the two cases where the literal comparison is
        # actively wrong: an unset x2many is `[]`, and `[] == False` is False in
        # Python. Odoo's own guidance is the truthiness test, which is correct for
        # every field type.
        if self.value is False and python_operator in ("==", "!="):
            return f"not {field}" if python_operator == "==" else field

        if python_operator in ("in", "not in"):
            return f"{field} {python_operator} {self._render_collection()}"
        return f"{field} {python_operator} {self._render_scalar(self.value)}"

    def _render_collection(self) -> str:
        value = self.value
        if isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
            if not items:
                # `x in ()` is always False, which is legal but almost certainly a
                # mistake in the source domain -- say so rather than emit it.
                raise DomainTranslationError(
                    f"`{self.operator}` against an empty collection is always "
                    "constant; the source domain is probably wrong"
                )
            rendered = ", ".join(self._render_scalar(item) for item in items)
            # Trailing comma keeps a single-element tuple a tuple.
            return f"({rendered},)" if len(items) == 1 else f"({rendered})"
        # Odoo tolerates a scalar on the right of `in`; normalise to a 1-tuple.
        return f"({self._render_scalar(value)},)"

    @staticmethod
    def _render_scalar(value: object) -> str:
        if isinstance(value, bool) or value is None:
            return repr(value)
        if isinstance(value, (int, float, str)):
            return repr(value)
        raise DomainTranslationError(
            f"cannot render value of type {type(value).__name__} in an expression"
        )


@dataclass(frozen=True)
class Not(Node):
    """Negation of a single child."""

    child: Node

    precedence: int = _PREC_NOT

    def render(self) -> str:
        return f"not {self.child.render_within(_PREC_NOT)}"


@dataclass(frozen=True)
class BoolOp(Node):
    """``and`` / ``or`` over two or more children."""

    operator: str  # "and" | "or"
    children: tuple[Node, ...]

    @property
    def precedence(self) -> int:  # type: ignore[override]
        return _PREC_AND if self.operator == "and" else _PREC_OR

    def render(self) -> str:
        joiner = f" {self.operator} "
        return joiner.join(
            child.render_within(self.precedence) for child in self.children
        )


def _is_leaf(token: object) -> bool:
    return isinstance(token, (list, tuple)) and len(token) == 3


def _parse_one(tokens: list[object], index: int) -> tuple[Node, int]:
    """Parse one node starting at ``index``; return it and the next index."""
    if index >= len(tokens):
        raise DomainTranslationError(
            "domain ends while an operator is still expecting an operand"
        )

    token = tokens[index]

    if token == _NOT:
        child, next_index = _parse_one(tokens, index + 1)
        return Not(child), next_index

    if token in (_AND, _OR):
        left, after_left = _parse_one(tokens, index + 1)
        right, after_right = _parse_one(tokens, after_left)
        operator = "and" if token == _AND else "or"
        # Flatten same-operator chains so `& a & b c` renders as `a and b and c`
        # rather than a nest of redundant parentheses.
        children: list[Node] = []
        for node in (left, right):
            if isinstance(node, BoolOp) and node.operator == operator:
                children.extend(node.children)
            else:
                children.append(node)
        return BoolOp(operator, tuple(children)), after_right

    if _is_leaf(token):
        field, operator, value = token  # type: ignore[misc]
        if not isinstance(field, str):
            raise DomainTranslationError(
                f"domain leaf field must be a string, got {field!r}"
            )
        if not isinstance(operator, str):
            raise DomainTranslationError(
                f"domain leaf operator must be a string, got {operator!r}"
            )
        return Leaf(field, operator, value), index + 1

    if token in (True, False):
        # Odoo allows the constant leaves TRUE_DOMAIN / FALSE_DOMAIN as bare
        # booleans in some paths; they carry no field so they cannot be a modifier.
        raise DomainTranslationError(
            "constant boolean domain cannot be expressed as a record expression"
        )

    raise DomainTranslationError(f"unexpected domain token {token!r}")


def parse_domain(domain: object) -> Node:
    """Parse an Odoo domain into a node tree.

    Consecutive top-level nodes are implicitly ANDed, matching Odoo semantics.
    """
    if isinstance(domain, tuple):
        domain = list(domain)
    if not isinstance(domain, list):
        raise DomainTranslationError(
            f"domain must be a list, got {type(domain).__name__}"
        )
    if not domain:
        raise DomainTranslationError("domain is empty")

    nodes: list[Node] = []
    index = 0
    while index < len(domain):
        node, index = _parse_one(domain, index)
        nodes.append(node)

    if len(nodes) == 1:
        return nodes[0]

    flattened: list[Node] = []
    for node in nodes:
        if isinstance(node, BoolOp) and node.operator == "and":
            flattened.extend(node.children)
        else:
            flattened.append(node)
    return BoolOp("and", tuple(flattened))


def translate_domain(domain: object) -> str:
    """Translate an Odoo domain to an equivalent Python expression.

    Raises :class:`DomainTranslationError` when no faithful translation exists.
    """
    return parse_domain(domain).render()


def parse_domain_literal(text: str) -> object:
    """Evaluate a domain written as a Python literal, without executing it."""
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError) as exc:
        raise DomainTranslationError(
            f"domain is not a Python literal: {exc}"
        ) from exc


def translate_domain_literal(text: str) -> str:
    """Translate a domain given as literal text (as it appears in XML)."""
    return translate_domain(parse_domain_literal(text))


def parse_attrs_literal(text: str) -> dict[str, object]:
    """Parse an ``attrs="{...}"`` attribute value into a dict of domains."""
    value = parse_domain_literal(text)
    if not isinstance(value, dict):
        raise DomainTranslationError(
            f"attrs must be a dict, got {type(value).__name__}"
        )
    for key in value:
        if not isinstance(key, str):
            raise DomainTranslationError(f"attrs key must be a string, got {key!r}")
    return value


def states_to_invisible(states: list[str]) -> str:
    """Render the ``states="a,b"`` shorthand as an ``invisible`` expression.

    ``states`` showed the element only while ``state`` was one of the listed
    values, so the equivalent is the inverse membership test.
    """
    cleaned = [s.strip() for s in states if s and s.strip()]
    if not cleaned:
        raise DomainTranslationError("states attribute is empty")
    rendered = ", ".join(repr(s) for s in cleaned)
    suffix = ",)" if len(cleaned) == 1 else ")"
    return f"state not in ({rendered}{suffix}"


def combine_invisible(*expressions: str) -> str:
    """OR together several ``invisible`` expressions.

    Either condition hiding the element hides it, so the combination is ``or``.
    Each operand is parenthesised because the existing expression's precedence
    is unknown.
    """
    parts = [e.strip() for e in expressions if e and e.strip()]
    if not parts:
        raise DomainTranslationError("no expressions to combine")
    if len(parts) == 1:
        return parts[0]
    return " or ".join(f"({part})" for part in parts)
