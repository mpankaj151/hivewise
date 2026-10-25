"""The filter and chunking: the first privacy step, run on a whole document before redaction.

`clean_text` removes what a model must never be sent and could not use: long fenced blocks
(file dumps, logs, pasted output), lines holding a base64 blob, and binary lines. It works
line by line and never calls a model. `chunk_text` then cuts the cleaned text into chunks
no longer than the configured size, so one oversized document can never become one
oversized prompt.

A chunk boundary never falls inside a `-----BEGIN ... -----END` block (a PEM key or
certificate) unless that block alone is longer than a chunk. Redaction runs per chunk, and
its private-key rule needs the header and the body in the same chunk to mask the body.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict

OMITTED = "[content omitted]"

_FENCE_LINES = 30  # a fenced block with more lines than this between its fences is omitted
# Anchored at the start of a run, so a long line of shorter runs is scanned once.
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/=]{200,}")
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


def _omit_long_fences(lines: list[str]) -> list[str]:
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
        block = lines[i : end + 1]
        inner = end - i - 1
        out.extend([OMITTED] if inner > _FENCE_LINES else block)
        i = end + 1
    return out


def _is_binary(line: str) -> bool:
    if line.isprintable():
        return False
    odd = sum(1 for c in line if not c.isprintable() and not c.isspace())
    return odd > _BINARY_SHARE * len(line)


def clean_text(text: str) -> str:
    """Text with long fenced blocks, base64 lines and binary lines removed.

    A fenced block (``` or ~~~) with more than 30 lines between its fences becomes the one
    line `OMITTED`; a fence that never closes runs to the end of the text. A line holding a
    run of 200 or more base64 characters becomes `OMITTED`. A line where more than 2% of the
    characters are neither printable nor whitespace is dropped. Runs of more than two blank
    lines are cut to their first two. Lines are rejoined with "\\n".
    """
    out: list[str] = []
    blank = 0
    for line in _omit_long_fences(text.splitlines()):
        if _BASE64_RUN.search(line):
            line = OMITTED
        elif _is_binary(line):
            continue
        blank = blank + 1 if not line.strip() else 0
        if blank <= _BLANK_RUN:
            out.append(line)
    return "\n".join(out)


def _paragraphs(text: str) -> list[str]:
    """Split on blank lines, except blank lines inside a BEGIN ... END block."""
    blocks = [match.span() for match in _BLOCK.finditer(text)]
    paragraphs: list[str] = []
    start = 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        if any(begin <= match.start() < end for begin, end in blocks):
            continue
        paragraphs.append(text[start : match.start()])
        start = match.end()
    paragraphs.append(text[start:])
    return [paragraph.rstrip() for paragraph in paragraphs if paragraph.strip()]


def _cut(paragraph: str, start: int, limit: int, blocks: list[tuple[int, int]]) -> int:
    """Where the piece starting at `start` ends; it may run up to `limit`."""
    for begin, end in blocks:
        if begin <= limit < end:
            # Never inside a block: cut before its BEGIN marker, or hard when the piece
            # already starts inside the block, which is then longer than a chunk.
            return begin if begin > start else limit
    match = _UP_TO_LAST_SPACE.match(paragraph, start, limit + 1)
    if match is None:
        return limit
    space = match.end() - 1
    for begin, end in blocks:
        if begin <= space < end:
            # The last whitespace is inside a block that ends before the limit, with no
            # whitespace after it: cut right after its END marker.
            return end
    return space


def _split_long(paragraph: str, max_chars: int) -> list[str]:
    blocks = [match.span() for match in _BLOCK.finditer(paragraph)]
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
