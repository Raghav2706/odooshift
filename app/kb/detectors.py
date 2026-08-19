"""Shared AST and XML predicates used by the rule modules.

These are deliberately small and boring. Keeping them here means each rule reads
as a sentence about Odoo ("find every ``@api.multi``") rather than as tree
plumbing, and it keeps the traversal correct in one place instead of five.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from lxml import etree

# --- Python / ast ---------------------------------------------------------------


def dotted_name(node: ast.expr) -> str:
    """Render a dotted attribute/name expression, e.g. ``api.model_create_multi``.

    Returns ``""`` for anything that is not a plain name or attribute chain.
    """
    parts: list[str] = []
    current: ast.expr | None = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))
    return ""


def decorator_name(node: ast.expr) -> str:
    """Dotted name of a decorator, ignoring any call arguments."""
    target = node.func if isinstance(node, ast.Call) else node
    return dotted_name(target)


def iter_functions(tree: ast.AST) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Every function/method definition in the module."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def iter_decorated(
    tree: ast.AST, names: frozenset[str]
) -> Iterator[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.expr, str]]:
    """Yield ``(function, decorator_node, name)`` for matching decorators."""
    for function in iter_functions(tree):
        for decorator in function.decorator_list:
            name = decorator_name(decorator)
            if name in names:
                yield function, decorator, name


def iter_methods_named(tree: ast.AST, name: str) -> Iterator[ast.FunctionDef]:
    """Every ``def <name>(...)`` in the module."""
    for function in iter_functions(tree):
        if isinstance(function, ast.FunctionDef) and function.name == name:
            yield function


def iter_class_assignments(
    tree: ast.AST, target_name: str
) -> Iterator[tuple[ast.ClassDef, ast.Assign]]:
    """Yield class-body assignments to ``target_name`` (e.g. ``_columns``)."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for statement in node.body:
            if not isinstance(statement, ast.Assign):
                continue
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id == target_name:
                    yield node, statement


def iter_field_calls(tree: ast.AST) -> Iterator[ast.Call]:
    """Every ``fields.<Something>(...)`` call."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = dotted_name(node.func)
        if name.startswith("fields.") and name.count(".") == 1:
            yield node


def field_keyword(call: ast.Call, keyword: str) -> ast.keyword | None:
    """Return the named keyword argument of a call, if present."""
    for kwarg in call.keywords:
        if kwarg.arg == keyword:
            return kwarg
    return None


def iter_imports_from(tree: ast.AST, root_module: str) -> Iterator[ast.stmt]:
    """Yield import statements that pull from ``root_module``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(
                alias.name == root_module or alias.name.startswith(f"{root_module}.")
                for alias in node.names
            ):
                yield node
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == root_module or module.startswith(f"{root_module}."):
                yield node


def iter_base_classes(tree: ast.AST) -> Iterator[tuple[ast.ClassDef, ast.expr, str]]:
    """Yield ``(class, base_node, dotted_base_name)`` for every base class."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                yield node, base, dotted_name(base)


def model_names(tree: ast.AST) -> frozenset[str]:
    """Model technical names declared or extended by this module.

    Reads ``_name`` and ``_inherit`` string literals from class bodies, which is
    how the analyzer learns which models a security CSV may legitimately
    reference.
    """
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for statement in node.body:
            if not isinstance(statement, ast.Assign):
                continue
            names = {
                target.id
                for target in statement.targets
                if isinstance(target, ast.Name)
            }
            if not names & {"_name", "_inherit"}:
                continue
            value = statement.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.add(value.value)
            elif isinstance(value, (ast.List, ast.Tuple)):
                for element in value.elts:
                    if isinstance(element, ast.Constant) and isinstance(
                        element.value, str
                    ):
                        found.add(element.value)
    return frozenset(found)


def source_segment(source: str, node: ast.AST) -> str | None:
    """Best-effort source text for a node, for the finding snippet."""
    try:
        segment = ast.get_source_segment(source, node)
    except Exception:  # pragma: no cover - defensive
        return None
    if segment:
        return segment
    line = getattr(node, "lineno", None)
    if line is None:
        return None
    lines = source.splitlines()
    return lines[line - 1].strip() if 0 < line <= len(lines) else None


def node_span(node: ast.AST) -> tuple[int | None, int | None]:
    """``(line_start, line_end)`` for a node, tolerating missing positions."""
    return getattr(node, "lineno", None), getattr(node, "end_lineno", None) or getattr(
        node, "lineno", None
    )


# --- XML / lxml -----------------------------------------------------------------

#: Attributes whose value is a QWeb/OWL template expression, not a domain.
QWEB_OUTPUT_ATTRS = ("t-esc", "t-raw")


def iter_elements(root: etree._Element) -> Iterator[etree._Element]:
    """Every element in the tree, skipping comments and processing instructions."""
    for element in root.iter():
        if isinstance(element.tag, str):
            yield element


def iter_with_attribute(
    root: etree._Element, attribute: str
) -> Iterator[etree._Element]:
    """Every element carrying ``attribute``."""
    for element in iter_elements(root):
        if element.get(attribute) is not None:
            yield element


def iter_tagged(root: etree._Element, *tags: str) -> Iterator[etree._Element]:
    """Every element whose tag is one of ``tags``."""
    wanted = set(tags)
    for element in iter_elements(root):
        if element.tag in wanted:
            yield element


def element_snippet(element: etree._Element, *, limit: int = 400) -> str:
    """Serialise an element's opening form for a finding snippet."""
    attributes = " ".join(
        f'{name}="{value}"' for name, value in element.attrib.items()
    )
    rendered = f"<{element.tag} {attributes}>".replace("  ", " ")
    return rendered if len(rendered) <= limit else rendered[: limit - 1] + "…"


def in_view_arch(element: etree._Element) -> bool:
    """Whether an element sits inside a ``<field name="arch">`` view definition.

    Matters because ``attrs``/``states`` only need rewriting in view
    architecture, not in arbitrary data records.
    """
    for ancestor in element.iterancestors():
        if not isinstance(ancestor.tag, str):
            continue
        if ancestor.tag == "field" and ancestor.get("name") == "arch":
            return True
        if ancestor.tag == "template":
            return True
    return False


def line_of(element: etree._Element) -> int | None:
    """Source line of an element, when lxml recorded one."""
    return getattr(element, "sourceline", None)
