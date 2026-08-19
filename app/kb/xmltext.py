"""Quote-aware XML start-tag scanner for formatting-preserving edits.

Rewriting a view by re-serialising an ``lxml`` tree reformats the whole file, so
every migration would produce an unreviewable diff. Instead the transformer finds
what to change with a real parser and *applies* the change as a surgical string
edit, leaving indentation, attribute order and comments exactly as the author
wrote them.

A regex cannot do the finding, because Odoo attribute values legitimately contain
``>``::

    attrs="{'invisible': [('amount', '>', 100)]}"

so the scanner tracks quote state rather than looking for the next ``>``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]*")
_WS = " \t\r\n"


@dataclass(frozen=True)
class Attribute:
    """One attribute inside a start tag, with its source span."""

    name: str
    quote: str
    #: Raw value exactly as written, XML entities not decoded.
    value: str
    #: Index of the first character of the attribute name.
    start: int
    #: Index just past the closing quote.
    end: int

    @property
    def value_start(self) -> int:
        """Index of the first character inside the quotes."""
        return self.end - len(self.value) - 1


@dataclass
class StartTag:
    """A start tag (or self-closing tag) and its attributes."""

    name: str
    start: int
    end: int
    self_closing: bool
    attributes: list[Attribute] = field(default_factory=list)

    def attribute(self, name: str) -> Attribute | None:
        """Return the named attribute, or ``None``."""
        for attribute in self.attributes:
            if attribute.name == name:
                return attribute
        return None

    def has(self, name: str) -> bool:
        """Whether the tag carries the named attribute."""
        return self.attribute(name) is not None


@dataclass(frozen=True)
class Edit:
    """A replacement of ``source[start:end]``."""

    start: int
    end: int
    replacement: str


def apply_edits(source: str, edits: list[Edit]) -> str:
    """Apply non-overlapping edits, rightmost first so offsets stay valid."""
    if not edits:
        return source
    ordered = sorted(edits, key=lambda e: e.start, reverse=True)
    previous_start = len(source) + 1
    out = source
    for edit in ordered:
        if edit.end > previous_start:
            raise ValueError("overlapping edits are not supported")
        out = out[: edit.start] + edit.replacement + out[edit.end :]
        previous_start = edit.start
    return out


def _skip_to(source: str, index: int, terminator: str) -> int:
    found = source.find(terminator, index)
    return len(source) if found == -1 else found + len(terminator)


def iter_start_tags(source: str) -> Iterator[StartTag]:
    """Yield every start tag in ``source``, skipping comments, PIs and CDATA.

    Comments matter: a commented-out ``attrs=`` must not be rewritten, and the
    demo fixture has exactly that in its explanatory header.
    """
    index = 0
    length = len(source)
    while index < length:
        index = source.find("<", index)
        if index == -1:
            return

        if source.startswith("<!--", index):
            index = _skip_to(source, index, "-->")
            continue
        if source.startswith("<?", index):
            index = _skip_to(source, index, "?>")
            continue
        if source.startswith("<![CDATA[", index):
            index = _skip_to(source, index, "]]>")
            continue
        if source.startswith("<!", index):
            index = _skip_to(source, index, ">")
            continue
        if source.startswith("</", index):
            index = _skip_to(source, index, ">")
            continue

        match = _NAME.match(source, index + 1)
        if match is None:
            index += 1
            continue

        tag = _parse_tag(source, index, match)
        if tag is None:
            index += 1
            continue
        yield tag
        index = tag.end


def _parse_tag(source: str, start: int, name_match: re.Match[str]) -> StartTag | None:
    """Parse one start tag beginning at ``start``. ``None`` if malformed."""
    cursor = name_match.end()
    attributes: list[Attribute] = []
    length = len(source)

    while cursor < length:
        while cursor < length and source[cursor] in _WS:
            cursor += 1
        if cursor >= length:
            return None

        char = source[cursor]
        if char == ">":
            return StartTag(
                name=name_match.group(0),
                start=start,
                end=cursor + 1,
                self_closing=False,
                attributes=attributes,
            )
        if char == "/":
            if cursor + 1 < length and source[cursor + 1] == ">":
                return StartTag(
                    name=name_match.group(0),
                    start=start,
                    end=cursor + 2,
                    self_closing=True,
                    attributes=attributes,
                )
            return None

        attribute_name = _NAME.match(source, cursor)
        if attribute_name is None:
            return None
        after_name = attribute_name.end()
        while after_name < length and source[after_name] in _WS:
            after_name += 1
        if after_name >= length or source[after_name] != "=":
            # A valueless attribute is not legal XML; bail rather than guess.
            return None
        after_equals = after_name + 1
        while after_equals < length and source[after_equals] in _WS:
            after_equals += 1
        if after_equals >= length or source[after_equals] not in "\"'":
            return None

        quote = source[after_equals]
        value_start = after_equals + 1
        value_end = source.find(quote, value_start)
        if value_end == -1:
            return None

        attributes.append(
            Attribute(
                name=attribute_name.group(0),
                quote=quote,
                value=source[value_start:value_end],
                start=attribute_name.start(),
                end=value_end + 1,
            )
        )
        cursor = value_end + 1

    return None


# --- edit builders ---------------------------------------------------------------


def rename_attribute(attribute: Attribute, new_name: str) -> Edit:
    """Rename an attribute, leaving its value and quoting untouched."""
    return Edit(attribute.start, attribute.start + len(attribute.name), new_name)


def escape_attribute_value(value: str, quote: str = '"') -> str:
    """Escape a raw string for use inside an XML attribute value.

    ``&`` and ``<`` are *mandatory* escapes -- a translated domain such as
    ``amount <= 100`` is not valid XML written literally. ``>`` is escaped by
    convention. ``&`` must go first or the other replacements get double-escaped.
    """
    escaped = (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    return escaped.replace('"', "&quot;") if quote == '"' else escaped.replace(
        "'", "&apos;"
    )


def set_attribute_value(
    attribute: Attribute, new_value: str, *, escape: bool = True
) -> Edit:
    """Replace an attribute's value, keeping its original quote character.

    ``new_value`` is raw text by default and gets escaped; pass
    ``escape=False`` when the caller has already produced entity-safe text.
    """
    rendered = (
        escape_attribute_value(new_value, attribute.quote) if escape else new_value
    )
    return Edit(attribute.value_start, attribute.end - 1, rendered)


def replace_attribute(attribute: Attribute, replacement: str) -> Edit:
    """Replace the whole ``name="value"`` span with arbitrary text."""
    return Edit(attribute.start, attribute.end, replacement)


def remove_attribute(source: str, attribute: Attribute) -> Edit:
    """Delete an attribute, absorbing the whitespace that preceded it.

    Absorbing the *leading* whitespace rather than the trailing keeps the tag
    tidy in both positions: mid-tag the following separator remains, and at the
    end of the tag no stray space is left before ``/>``.
    """
    start = attribute.start
    while start > 0 and source[start - 1] in _WS:
        start -= 1
    return Edit(start, attribute.end, "")


def render_attribute(name: str, value: str, quote: str = '"') -> str:
    """Render ``name="value"`` from a raw value, escaping it for XML."""
    return f"{name}={quote}{escape_attribute_value(value, quote)}{quote}"


def rename_tag(source: str, tag: StartTag, new_name: str) -> Edit:
    """Rename a start tag's element name."""
    name_start = tag.start + 1
    return Edit(name_start, name_start + len(tag.name), new_name)


def close_tag_edits(source: str, old_name: str, new_name: str) -> list[Edit]:
    """Edits renaming every ``</old_name>`` to ``</new_name>``."""
    pattern = re.compile(rf"</\s*{re.escape(old_name)}\s*>")
    return [
        Edit(match.start(), match.end(), f"</{new_name}>")
        for match in pattern.finditer(source)
    ]
