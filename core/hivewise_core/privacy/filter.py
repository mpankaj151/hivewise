"""The filter and chunking: the first privacy step, run on a whole document before redaction.

`clean_text` removes what a model must never be sent and could not use: long or large
fenced blocks (file dumps, logs, pasted tool output), very long lines, base64 blobs on one
line or wrapped over several, and binary lines. It never calls a model. `chunk_text` then
cuts the cleaned text into chunks no longer than the configured size, so one oversized
document can never become one oversized prompt.

A chunk boundary never falls inside a `-----BEGIN ... -----END` block (a PEM key or
certificate) unless that block alone is longer than a chunk. Redaction runs per chunk, and
its private-key rule needs the header and the body in the same chunk to mask the body.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from itertools import groupby

from pydantic import BaseModel, ConfigDict

OMITTED = "[content omitted]"

# A fenced block with more lines than this between its fences, or more characters, is omitted.
_FENCE_LINES = 30
_FENCE_CHARS = 4000
_LINE_CHARS = 4000  # a longer line is omitted, fenced or not
# Base64 and base64url. Anchored at the start of a run, so a long line of shorter runs is
# scanned once.
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{200,}")
# A wrapped blob (76 columns for GNU base64 and MIME, 64 for PEM): this many lines in a row,
# each nothing but 40 or more base64 characters, become one OMITTED line.
_BLOB_LINE = re.compile(r"[A-Za-z0-9+/=_-]{40,}\s*")
_BLOB_RUN = 4
_BINARY_SHARE = 0.02
_BLANK_RUN = 2

# A fence of three or more backticks or tildes, then an optional info string. A backtick
# fence's info string holds no backtick, so a line of inline code is not taken as a fence.
_FENCE_OPEN = re.compile(r"[ \t]*(?:(?P<ticks>`{3,})[^`]*|(?P<tildes>~{3,}).*)")
# A BEGIN marker through the nearest END marker after it, across lines and blank lines; a
# BEGIN that is never ended is not a block, and does not swallow the next key.
_BLOCK = re.compile(r"-----BEGIN (?:(?!-----BEGIN ).)*?-----END [^-\n]*-----", re.S)
_PARAGRAPH_BREAK = re.compile(r"\n\n+")
# Greedy, so the match ends just after the last whitespace character in its range.
_UP_TO_LAST_SPACE = re.compile(r".*\s", re.S)


class Chunk(BaseModel):
    """One piece of a document, small enough for a single model prompt."""

    model_config = ConfigDict(frozen=True)

    index: int
    text: str


def _is_closing_fence(line: str, fence: str) -> bool:
    # The same character, at least as long as the opening fence, and nothing after it.
    stripped = line.strip()
    return len(stripped) >= len(fence) and stripped == fence[0] * len(stripped)


def _omit_large_fences(lines: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(lines):
        opening = _FENCE_OPEN.fullmatch(lines[i])
        if opening is None:
            out.append(lines[i])
            i += 1
            continue
        fence = opening["ticks"] or opening["tildes"]
        end = i + 1
        while end < len(lines) and not _is_closing_fence(lines[end], fence):
            end += 1
        # A fence that never closes runs to the end of the text.
        inner = lines[i + 1 : end]
        large = len(inner) > _FENCE_LINES or len("\n".join(inner)) > _FENCE_CHARS
        out.extend([OMITTED] if large else lines[i : end + 1])
        i = end + 1
    return out


def _omit_wrapped_blobs(lines: list[str]) -> list[str]:
    out: list[str] = []
    for is_blob, group in groupby(lines, key=lambda line: _BLOB_LINE.fullmatch(line) is not None):
        run = list(group)
        out.extend([OMITTED] if is_blob and len(run) >= _BLOB_RUN else run)
    return out


def _is_binary(line: str) -> bool:
    if line.isprintable():
        return False
    odd = sum(1 for c in line if not c.isprintable() and not c.isspace())
    return odd > _BINARY_SHARE * len(line)


def clean_text(text: str) -> str:
    """Text with large fenced blocks, long lines, base64 blobs and binary lines removed.

    A fenced block (``` or ~~~) with more than 30 lines or more than 4000 characters between
    its fences becomes the one line `OMITTED`; a fence that never closes runs to the end of
    the text. Four or more lines in a row that each hold nothing but 40 or more base64 or
    base64url characters (a wrapped blob) become one `OMITTED`. A line longer than 4000
    characters, or holding a run of 200 or more base64 or base64url characters, becomes
    `OMITTED`. A line where more than 2% of the characters are neither printable nor
    whitespace is dropped. Runs of more than two blank lines are cut to their first two.
    Lines are rejoined with "\\n".
    """
    out: list[str] = []
    blank = 0
    for line in _omit_wrapped_blobs(_omit_large_fences(text.splitlines())):
        if len(line) > _LINE_CHARS or _BASE64_RUN.search(line):
            line = OMITTED
        elif _is_binary(line):
            continue
        blank = blank + 1 if not line.strip() else 0
        if blank <= _BLANK_RUN:
            out.append(line)
    return "\n".join(out)


class _Blocks:
    """The BEGIN ... END blocks of a text, found by position.

    `_BLOCK.finditer` gives them sorted and disjoint, so a binary search on their starts
    finds the one holding a position without scanning them all.
    """

    def __init__(self, text: str) -> None:
        self._spans = [match.span() for match in _BLOCK.finditer(text)]
        self._starts = [begin for begin, _ in self._spans]

    def at(self, pos: int) -> tuple[int, int] | None:
        i = bisect_right(self._starts, pos) - 1
        if i >= 0 and pos < self._spans[i][1]:
            return self._spans[i]
        return None


def _paragraphs(text: str) -> list[str]:
    """Split on blank lines, except blank lines inside a BEGIN ... END block."""
    blocks = _Blocks(text)
    paragraphs: list[str] = []
    start = 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        if blocks.at(match.start()) is not None:
            continue
        paragraphs.append(text[start : match.start()])
        start = match.end()
    paragraphs.append(text[start:])
    return [paragraph.rstrip() for paragraph in paragraphs if paragraph.strip()]


def _cut(paragraph: str, start: int, limit: int, blocks: _Blocks) -> int:
    """Where the piece starting at `start` ends; it may run up to `limit`."""
    around = blocks.at(limit)
    if around is not None:
        # Never inside a block: cut before its BEGIN marker, or hard when the piece
        # already starts inside the block, which is then longer than a chunk.
        begin = around[0]
        return begin if begin > start else limit
    match = _UP_TO_LAST_SPACE.match(paragraph, start, limit + 1)
    if match is None:
        return limit
    space = match.end() - 1
    # The last whitespace may be inside a block that ends before the limit with no
    # whitespace after it: then cut right after its END marker.
    holder = blocks.at(space)
    return space if holder is None else holder[1]


def _split_long(paragraph: str, max_chars: int) -> list[str]:
    blocks = _Blocks(paragraph)
    pieces: list[str] = []
    start = 0
    while True:
        while paragraph[start].isspace():
            start += 1
        if len(paragraph) - start <= max_chars:
            pieces.append(paragraph[start:])
            return pieces
        cut = _cut(paragraph, start, start + max_chars, blocks)
        pieces.append(paragraph[start:cut].rstrip())
        start = cut


def chunk_text(text: str, *, max_chars: int) -> list[Chunk]:
    """Cut text into chunks of at most `max_chars` characters, in order, indexed from 0.

    Paragraphs (split on blank lines) are packed into a chunk, joined by one blank line,
    until the next would make it longer than `max_chars`. A paragraph longer than that is
    split at the last whitespace before the limit, or hard at the limit when there is none;
    its first piece packs like a paragraph, and so do the paragraphs after its last piece.
    Whitespace-only text gives `[]`.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    lines = [line if line.strip() else "" for line in text.splitlines()]
    texts: list[str] = []
    current = ""
    for paragraph in _paragraphs("\n".join(lines).strip("\n")):
        pieces = _split_long(paragraph, max_chars) if len(paragraph) > max_chars else [paragraph]
        for k, piece in enumerate(pieces):
            # Only a paragraph's first piece can join the chunk before it; the pieces of
            # one paragraph were cut apart because they do not fit together.
            if k == 0 and current and len(current) + 2 + len(piece) <= max_chars:
                current = f"{current}\n\n{piece}"
                continue
            if current:
                texts.append(current)
            current = piece
    if current:
        texts.append(current)
    return [Chunk(index=i, text=chunk) for i, chunk in enumerate(texts)]
