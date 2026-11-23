"""Display cleaning for model- or source-written item text, and storable text."""

from __future__ import annotations

import unicodedata


def one_line_safe(text: str, *, limit: int | None = None) -> str:
    """``text`` as one line, safe to show in a terminal or an agent's context.

    Each format character (category Cf: bidi overrides, zero-width joiners and spaces, soft
    hyphens, the BOM) is dropped, since a bidi override can visually reorder the line. Then
    each control or whitespace character, newlines and tabs included, becomes a space; runs
    of spaces collapse to one; the ends are stripped; and the result is cut to ``limit``
    characters when given.
    """
    kept = "".join(c for c in text if unicodedata.category(c) != "Cf")
    spaced = "".join(" " if c.isspace() or unicodedata.category(c) == "Cc" else c for c in kept)
    # Splitting on the space and dropping empty parts collapses each run and strips the ends.
    line = " ".join(part for part in spaced.split(" ") if part)
    return line if limit is None else line[:limit]


# Storable text (rulings R8-1 and RF2-1): U+0000 removed and every lone surrogate replaced by
# U+FFFD, so a value always encodes as strict UTF-8. Postgres refuses U+0000 in `text` and
# `jsonb`, and neither pydantic's JSON nor psycopg encodes a lone surrogate, which `json.loads`
# makes of a `"\ud83d"` escape. A table for `str.translate`: linear, and no pattern (R7-1).
STORABLE: dict[int, str | None] = {0: None, **dict.fromkeys(range(0xD800, 0xE000), "\ufffd")}


def storable(value: str) -> str:
    """``value`` as storable text: U+0000 removed, each lone surrogate made U+FFFD."""
    return value.translate(STORABLE)


def holds_unstorable(value: object) -> bool:
    """Whether any string anywhere in a JSON-like value (dicts, lists, strings and scalars),
    a dict's keys included, differs from its `storable` form. Walked without recursion, so a
    deep value cannot exhaust the stack."""
    pending: list[object] = [value]
    while pending:
        each = pending.pop()
        if isinstance(each, str):
            if storable(each) != each:
                return True
        elif isinstance(each, dict):
            pending.extend(each.keys())
            pending.extend(each.values())
        elif isinstance(each, list | tuple):
            pending.extend(each)
    return False
