"""Deterministic transforms. No AI, no guessing.

Each fix rewrites every occurrence of its pattern in one file and reports what it
declined. Declining is a first-class outcome: a fix that cannot make a faithful
edit must say so and leave the code alone, so the finding becomes needs-review
rather than a silent half-migration.

XML fixes use the quote-aware scanner in :mod:`app.kb.xmltext` and apply string
edits, so formatting survives and diffs stay reviewable. Python fixes are
line-based for the same reason.
"""

from __future__ import annotations

import ast
import re

from lxml import etree

from app.kb import xmltext as xt
from app.kb.domain import (
    DomainTranslationError,
    combine_invisible,
    parse_attrs_literal,
    states_to_invisible,
    translate_domain,
)
from app.kb.rules import AnalysisContext, FixResult

#: The only attrs keys that become expression attributes in Odoo 17.
_ATTRS_MODIFIERS = ("invisible", "readonly", "required", "column_invisible")


def _unescape(value: str) -> str:
    """Decode the entities the scanner leaves raw, so literal_eval can parse."""
    return (
        value.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .replace("&amp;", "&")
    )


# --- XML: attrs and states -------------------------------------------------------


def fix_attrs_to_python(source: str, _context: AnalysisContext) -> FixResult:
    """Replace ``attrs="{...}"`` with Python expression attributes."""
    edits: list[xt.Edit] = []
    declined: list[str] = []
    applied = 0

    for tag in xt.iter_start_tags(source):
        attribute = tag.attribute("attrs")
        if attribute is None:
            continue
        try:
            attrs = parse_attrs_literal(_unescape(attribute.value))
        except DomainTranslationError as exc:
            declined.append(f"<{tag.name}>: {exc}")
            continue

        unknown = [key for key in attrs if key not in _ATTRS_MODIFIERS]
        if unknown:
            declined.append(
                f"<{tag.name}>: attrs key(s) {', '.join(sorted(unknown))} have no "
                "expression-attribute equivalent"
            )
            continue

        rendered: list[str] = []
        failed = False
        for key in _ATTRS_MODIFIERS:
            if key not in attrs:
                continue
            try:
                expression = translate_domain(attrs[key])
            except DomainTranslationError as exc:
                declined.append(f"<{tag.name}> {key}: {exc}")
                failed = True
                break
            existing = tag.attribute(key)
            if existing is not None:
                # The element already carries the modifier; either condition
                # firing must still fire, so combine rather than overwrite.
                try:
                    expression = combine_invisible(
                        _unescape(existing.value), expression
                    )
                except DomainTranslationError as exc:  # pragma: no cover
                    declined.append(f"<{tag.name}> {key}: {exc}")
                    failed = True
                    break
                edits.append(xt.remove_attribute(source, existing))
            rendered.append(xt.render_attribute(key, expression, attribute.quote))

        if failed:
            continue
        if not rendered:
            declined.append(f"<{tag.name}>: attrs is empty")
            continue

        edits.append(xt.replace_attribute(attribute, " ".join(rendered)))
        applied += 1

    return FixResult(xt.apply_edits(source, edits), applied, declined)


def fix_states_to_invisible(source: str, _context: AnalysisContext) -> FixResult:
    """Fold ``states="a,b"`` into an ``invisible`` expression."""
    edits: list[xt.Edit] = []
    declined: list[str] = []
    applied = 0

    for tag in xt.iter_start_tags(source):
        attribute = tag.attribute("states")
        if attribute is None:
            continue
        if tag.name not in {"field", "button", "page", "group", "div"}:
            declined.append(
                f"<{tag.name}>: states= on this element is not a view modifier"
            )
            continue
        try:
            expression = states_to_invisible(attribute.value.split(","))
        except DomainTranslationError as exc:
            declined.append(f"<{tag.name}>: {exc}")
            continue

        existing = tag.attribute("invisible")
        if existing is None:
            edits.append(
                xt.replace_attribute(
                    attribute,
                    xt.render_attribute("invisible", expression, attribute.quote),
                )
            )
        else:
            combined = combine_invisible(_unescape(existing.value), expression)
            edits.append(xt.set_attribute_value(existing, combined))
            edits.append(xt.remove_attribute(source, attribute))
        applied += 1

    return FixResult(xt.apply_edits(source, edits), applied, declined)


# --- XML: QWeb output directives -------------------------------------------------


def _rename_attribute_fix(old: str, new: str):
    """Build a fix that renames one attribute wherever it appears."""

    def fix(source: str, _context: AnalysisContext) -> FixResult:
        edits: list[xt.Edit] = []
        applied = 0
        for tag in xt.iter_start_tags(source):
            attribute = tag.attribute(old)
            if attribute is None:
                continue
            if tag.has(new):
                continue  # both present: leave it, the author must decide
            edits.append(xt.rename_attribute(attribute, new))
            applied += 1
        return FixResult(xt.apply_edits(source, edits), applied)

    return fix


fix_t_esc_to_t_out = _rename_attribute_fix("t-esc", "t-out")
fix_t_raw_to_t_out = _rename_attribute_fix("t-raw", "t-out")


# --- XML: the tree -> list rename ------------------------------------------------


def fix_tree_to_list(source: str, _context: AnalysisContext) -> FixResult:
    """Rename ``<tree>`` elements (and their close tags) to ``<list>``."""
    edits: list[xt.Edit] = []
    applied = 0
    for tag in xt.iter_start_tags(source):
        if tag.name != "tree":
            continue
        edits.append(xt.rename_tag(source, tag, "list"))
        applied += 1
    if applied:
        edits.extend(xt.close_tag_edits(source, "tree", "list"))
    return FixResult(xt.apply_edits(source, edits), applied)


#: Matches a `tree` element-name step in an xpath, not a substring of a name.
_XPATH_TREE_STEP = re.compile(r"(?<![\w.-])tree(?![\w.-])")


def fix_tree_in_xpath(source: str, _context: AnalysisContext) -> FixResult:
    """Rewrite ``tree`` element steps inside xpath expressions."""
    edits: list[xt.Edit] = []
    declined: list[str] = []
    applied = 0

    for tag in xt.iter_start_tags(source):
        if tag.name != "xpath":
            continue
        attribute = tag.attribute("expr")
        if attribute is None:
            continue
        expression = attribute.value
        # Only touch steps, never a predicate value such as [@name='tree'].
        without_predicates = re.sub(r"\[[^\]]*\]", lambda m: " " * len(m.group(0)), expression)
        spans = [m.span() for m in _XPATH_TREE_STEP.finditer(without_predicates)]
        if not spans:
            declined.append(
                f"xpath {expression!r}: 'tree' appears only inside a predicate"
            )
            continue
        rewritten = list(expression)
        for start, end in reversed(spans):
            rewritten[start:end] = "list"
        # The value came from the source already entity-encoded, and only an
        # element-name step changed, so re-escaping would double-encode it.
        edits.append(
            xt.set_attribute_value(attribute, "".join(rewritten), escape=False)
        )
        applied += 1

    return FixResult(xt.apply_edits(source, edits), applied, declined)


def _element_text_fix(tag_name: str, attribute_name: str, attribute_value: str):
    """Build a fix that rewrites the *text* of a matching element."""

    def fix(source: str, _context: AnalysisContext) -> FixResult:
        edits: list[xt.Edit] = []
        applied = 0
        for tag in xt.iter_start_tags(source):
            if tag.name != tag_name or tag.self_closing:
                continue
            named = tag.attribute(attribute_name)
            if named is None or named.value != attribute_value:
                continue
            close = source.find(f"</{tag_name}", tag.end)
            if close == -1:
                continue
            text = source[tag.end : close]
            modes = [m.strip() for m in text.split(",")]
            if "tree" not in modes:
                continue
            replacement = ",".join("list" if m == "tree" else m for m in modes)
            edits.append(xt.Edit(tag.end, close, replacement))
            applied += 1
        return FixResult(xt.apply_edits(source, edits), applied)

    return fix


fix_view_mode_tree_to_list = _element_text_fix("field", "name", "view_mode")


def fix_tree_view_ref_key(source: str, _context: AnalysisContext) -> FixResult:
    """Rename the ``tree_view_ref`` context key to ``list_view_ref``."""
    pattern = re.compile(r"(?<![\w.])tree_view_ref(?![\w.])")
    count = len(pattern.findall(source))
    if not count:
        return FixResult(source, 0)
    return FixResult(pattern.sub("list_view_ref", source), count)


def fix_openerp_xml_root(source: str, _context: AnalysisContext) -> FixResult:
    """Rename an ``<openerp>`` document root to ``<odoo>``."""
    for tag in xt.iter_start_tags(source):
        if tag.name != "openerp":
            continue
        edits = [xt.rename_tag(source, tag, "odoo")]
        edits.extend(xt.close_tag_edits(source, "openerp", "odoo"))
        return FixResult(xt.apply_edits(source, edits), 1)
    return FixResult(source, 0)


# --- Python: decorators ----------------------------------------------------------


def _decorator_lines(source: str, names: frozenset[str]) -> list[int]:
    """1-based line numbers of decorators in ``names``, via the AST."""
    from app.kb import detectors as d

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines: list[int] = []
    for _function, decorator, _name in d.iter_decorated(tree, names):
        line = getattr(decorator, "lineno", None)
        if line:
            lines.append(line)
    return sorted(set(lines))


def _drop_decorator_fix(names: frozenset[str]):
    """Build a fix that deletes whole decorator lines."""

    def fix(source: str, _context: AnalysisContext) -> FixResult:
        targets = _decorator_lines(source, names)
        if not targets:
            return FixResult(source, 0)
        lines = source.splitlines(keepends=True)
        for line_number in reversed(targets):
            index = line_number - 1
            if 0 <= index < len(lines):
                del lines[index]
        return FixResult("".join(lines), len(targets))

    return fix


fix_drop_api_multi = _drop_decorator_fix(frozenset({"api.multi"}))
fix_drop_api_model_cr = _drop_decorator_fix(
    frozenset({"api.model_cr", "api.model_cr_context"})
)


def fix_api_one(source: str, _context: AnalysisContext) -> FixResult:
    """Remove ``@api.one`` and insert ``self.ensure_one()`` in the body.

    ``@api.one`` bound ``self`` to a single record and returned a scalar. Deleting
    it alone would silently change behaviour for a multi-record recordset, so the
    guard preserves the original contract. Callers that relied on the
    scalar-per-record return still need checking, which is why the rule is
    ``always_review``.
    """
    from app.kb import detectors as d

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return FixResult(source, 0)

    lines = source.splitlines(keepends=True)
    declined: list[str] = []
    plans: list[tuple[int, int, str]] = []  # (decorator_line, insert_line, indent)

    for function, decorator, _name in d.iter_decorated(
        tree, frozenset({"api.one"})
    ):
        decorator_line = getattr(decorator, "lineno", None)
        if not decorator_line or not function.body:
            continue
        first = function.body[0]
        insert_line = getattr(first, "lineno", None)
        if not insert_line:
            continue
        body_text = lines[insert_line - 1] if insert_line - 1 < len(lines) else ""
        indent = body_text[: len(body_text) - len(body_text.lstrip())]
        if "ensure_one" in body_text:
            declined.append(f"{function.name}(): already calls ensure_one()")
            plans.append((decorator_line, -1, indent))
            continue
        # A docstring must stay first, so insert after it.
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            end = getattr(first, "end_lineno", insert_line)
            insert_line = end + 1
        plans.append((decorator_line, insert_line, indent))

    if not plans:
        return FixResult(source, 0)

    # Apply from the bottom so earlier line numbers stay valid.
    for decorator_line, insert_line, indent in sorted(plans, reverse=True):
        if insert_line > 0:
            lines.insert(insert_line - 1, f"{indent}self.ensure_one()\n")
        index = decorator_line - 1
        if 0 <= index < len(lines):
            del lines[index]

    return FixResult("".join(lines), len(plans), declined)


# --- Python: imports, kwargs, manifest -------------------------------------------

_OPENERP_IMPORT = re.compile(r"(?<![\w.])openerp(?![\w])")


def fix_openerp_import(source: str, _context: AnalysisContext) -> FixResult:
    """Rewrite ``openerp`` to ``odoo`` on import lines only."""
    lines = source.splitlines(keepends=True)
    applied = 0
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if not (stripped.startswith("import ") or stripped.startswith("from ")):
            continue
        rewritten, count = _OPENERP_IMPORT.subn("odoo", line)
        if count:
            lines[index] = rewritten
            applied += count
    return FixResult("".join(lines), applied)


#: `size=<int>` plus any trailing comma and space.
_SIZE_KWARG = re.compile(r"\bsize\s*=\s*\d+\s*,?\s*")


def fix_field_size_kwarg(source: str, _context: AnalysisContext) -> FixResult:
    """Strip the removed ``size=`` keyword from field declarations."""
    from app.kb import detectors as d

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return FixResult(source, 0)

    edits: list[xt.Edit] = []
    applied = 0
    line_offsets = _line_offsets(source)

    for call in d.iter_field_calls(tree):
        keyword = d.field_keyword(call, "size")
        if keyword is None:
            continue
        start = _offset(line_offsets, call.lineno, call.col_offset)
        end_line = getattr(call, "end_lineno", call.lineno)
        end_col = getattr(call, "end_col_offset", None)
        end = (
            _offset(line_offsets, end_line, end_col)
            if end_col is not None
            else len(source)
        )
        segment = source[start:end]
        rewritten, count = _SIZE_KWARG.subn("", segment, count=1)
        if not count:
            continue
        # Tidy a dangling comma left before the closing paren.
        rewritten = re.sub(r",\s*\)", ")", rewritten)
        edits.append(xt.Edit(start, end, rewritten))
        applied += 1

    return FixResult(xt.apply_edits(source, edits), applied)


def _line_offsets(source: str) -> list[int]:
    """Byte offset of the start of each 1-based line."""
    offsets = [0]
    for line in source.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    return offsets


def _offset(offsets: list[int], line: int, column: int) -> int:
    return offsets[line - 1] + column


_VERSION_ENTRY = re.compile(
    r"""(?P<prefix>["']version["']\s*:\s*)(?P<quote>["'])(?P<value>[^"']*)(?P=quote)"""
)


def fix_manifest_version(source: str, context: AnalysisContext) -> FixResult:
    """Rewrite the manifest version's series prefix to the migration target."""
    match = _VERSION_ENTRY.search(source)
    if match is None:
        return FixResult(source, 0, ["no version entry to rewrite"])

    current = match.group("value").strip()
    parts = current.split(".")
    if len(parts) == 5:
        replacement = f"{context.target_version}.{'.'.join(parts[2:])}"
    elif len(parts) in (2, 3) and all(p.isdigit() for p in parts):
        # A bare "1.0.0" gains the series prefix; pad to the 3-part module part.
        module_part = ".".join(parts + ["0"] * (3 - len(parts)))
        replacement = f"{context.target_version}.{module_part}"
    else:
        return FixResult(
            source, 0, [f"version {current!r} is not a recognised Odoo version string"]
        )

    if replacement == current:
        return FixResult(source, 0)
    start = match.start("value")
    end = match.end("value")
    return FixResult(source[:start] + replacement + source[end:], 1)


#: Manifest keys the fix is willing to delete outright.
_DELETABLE_KEYS = (
    "active",
    "qweb",
    "js",
    "css",
    "web",
    "certificate",
    "complexity",
)


def fix_manifest_removed_keys(source: str, _context: AnalysisContext) -> FixResult:
    """Delete removed manifest keys that carry no replacement.

    ``init_xml``, ``update_xml`` and ``demo_xml`` are deliberately *not* deleted:
    their values must be merged into ``data`` / ``demo``, and dropping them would
    lose files from the module. Those are left for review.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return FixResult(source, 0)

    dict_node = None
    for node in reversed(tree.body):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Dict):
            dict_node = node.value
            break
    if dict_node is None:
        return FixResult(source, 0, ["manifest is not a dict literal"])

    offsets = _line_offsets(source)
    edits: list[xt.Edit] = []
    declined: list[str] = []
    applied = 0

    for key_node, value_node in zip(dict_node.keys, dict_node.values):
        if not (
            isinstance(key_node, ast.Constant) and isinstance(key_node.value, str)
        ):
            continue
        key = key_node.value
        if key in ("init_xml", "update_xml", "demo_xml"):
            declined.append(
                f"{key!r} holds file paths that must be merged into 'data'/'demo'"
            )
            continue
        if key not in _DELETABLE_KEYS:
            continue

        start = _offset(offsets, key_node.lineno, key_node.col_offset)
        end = _offset(
            offsets,
            getattr(value_node, "end_lineno", key_node.lineno),
            getattr(value_node, "end_col_offset", key_node.col_offset),
        )
        # Absorb a trailing comma and the rest of the line's whitespace.
        while end < len(source) and source[end] in " \t":
            end += 1
        if end < len(source) and source[end] == ",":
            end += 1
        while end < len(source) and source[end] in " \t":
            end += 1
        if end < len(source) and source[end] == "\n":
            end += 1
        # And the indentation that preceded the key.
        while start > 0 and source[start - 1] in " \t":
            start -= 1
        edits.append(xt.Edit(start, end, ""))
        applied += 1

    return FixResult(xt.apply_edits(source, edits), applied, declined)


def _matching_close(source: str, tag: xt.StartTag) -> tuple[int, int] | None:
    """Span of the ``</name>`` closing ``tag``, respecting nesting.

    Returns ``None`` when the document is too malformed to pair them, so the
    caller can decline rather than delete the wrong tag.
    """
    name = tag.name
    opens = [
        t.start
        for t in xt.iter_start_tags(source)
        if t.name == name and not t.self_closing
    ]
    closes = [m.span() for m in re.finditer(rf"</{re.escape(name)}\s*>", source)]

    depth = 0
    events = [(pos, 1, None) for pos in opens] + [
        (span[0], -1, span) for span in closes
    ]
    started = False
    for position, delta, span in sorted(events, key=lambda e: e[0]):
        if position == tag.start:
            started = True
            depth = 1
            continue
        if not started:
            continue
        depth += delta
        if depth == 0:
            return span
    return None


def fix_search_group_by_unwrap(source: str, context: AnalysisContext) -> FixResult:
    """Unwrap a search view's ``Group By`` ``<group>``, hoisting its filters.

    Odoo 19's view schema tightened ``<group>`` inside ``<search>``: it rejects
    both ``expand`` and ``string``, and expects ``<field>`` children. The
    familiar wrapper::

        <group expand="0" string="Group By">
            <filter name="by_state" context="{'group_by': 'state'}"/>
        </group>

    is therefore invalid three ways over, and RelaxNG refuses the whole view --
    which aborts the install. In 19 the group-by filters belong directly in the
    search view, so the wrapper is removed and its children kept as they are.

    Only groups whose children are all ``filter`` or ``separator`` are touched.
    A ``<group>`` holding fields is genuine layout -- in a form view especially --
    and unwrapping it would silently change the UI, so those are declined.
    """
    declined: list[str] = []
    edits: list[xt.Edit] = []
    applied = 0

    try:
        root = etree.fromstring(
            source.encode("utf-8"),
            parser=etree.XMLParser(resolve_entities=False, no_network=True),
        )
    except etree.XMLSyntaxError as exc:
        return FixResult(source, 0, [f"could not parse the view: {exc}"])

    # Line numbers of the group elements that genuinely need unwrapping.
    targets: set[int] = set()
    for search in root.iter():
        if etree.QName(search).localname != "search":
            continue
        for group in search.iter():
            if group is search or etree.QName(group).localname != "group":
                continue
            children = [
                etree.QName(child).localname
                for child in group
                if isinstance(child.tag, str)
            ]
            if not children:
                continue
            if set(children) <= {"filter", "separator"}:
                targets.add(group.sourceline)
            else:
                declined.append(
                    f"line {group.sourceline}: <group> holds {sorted(set(children))}, "
                    f"not only group-by filters -- unwrapping could change the "
                    f"layout, so it needs a human"
                )

    if not targets:
        return FixResult(source, 0, declined)

    for tag in xt.iter_start_tags(source):
        if tag.name != "group" or tag.self_closing:
            continue
        line = source.count("\n", 0, tag.start) + 1
        if line not in targets:
            continue
        close = _matching_close(source, tag)
        if close is None:
            declined.append(
                f"line {line}: could not pair the <group> with its closing tag"
            )
            continue
        # Absorb each tag's own line, so unwrapping leaves no blank lines behind.
        edits.append(xt.Edit(*_line_span(source, tag.start, tag.end), ""))
        edits.append(xt.Edit(*_line_span(source, close[0], close[1]), ""))
        applied += 1

    if not applied:
        return FixResult(source, 0, declined)
    return FixResult(xt.apply_edits(source, edits), applied, declined)


def _line_span(source: str, start: int, end: int) -> tuple[int, int]:
    """Widen ``start``/``end`` to swallow the whole line when it holds nothing else."""
    line_start = source.rfind("\n", 0, start) + 1
    line_end = source.find("\n", end)
    line_end = len(source) if line_end == -1 else line_end + 1
    only_tag = not source[line_start:start].strip() and not source[end:line_end].strip()
    return (line_start, line_end) if only_tag else (start, end)
