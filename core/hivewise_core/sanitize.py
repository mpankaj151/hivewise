"""Display cleaning for model- or source-written item text."""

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
