"""Meeting notes and transcripts as speaker segments: pure functions over text and bytes.

A meeting file names its speakers by its own marks. A `.vtt` cue names one in a voice tag
(`<v Name>`) or as `Name: ` at its start. A `.md` or `.docx` line names one as `Name: text`,
`**Name:** text` or `**Name**: text`, after an optional list marker and time stamp, where `Name`
is one to five words, the first starting with an upper-case letter, and not a heading label
of `NOT_SPEAKERS` (`Decision:`, `Action items:`, `Notes:`, ...): such a line is unattributed
text, kept whole, so that its word is neither a speaker nor masked (final review I-1). A later
line of the same block stays with that speaker; any other text is unattributed.

Every input is untrusted, so every stage is O(n) in time and memory (controller ruling RF4-1).
Each pattern is a module constant used only as its comment says (ruling R7-1), checked on a
hostile input by `test_every_pattern_meets_its_hostile_input`; everything else is a `str`
method. A segment is built once, from a list of pieces, when it closes: a continued segment is
appended to, never rebuilt. The parsers stop at the first segment or speaker past a bound of
`hivewise_core.privacy.bounds` (ruling RF3-1). A `.docx` is read from one member, with a bounded
number of bytes, tags and attributes, and refused when it declares a DTD or an entity.
"""

from __future__ import annotations

import html
import io
import re
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import cast
from xml.etree.ElementTree import Element, XMLPullParser

from hivewise_connectors.agent_memory import strip_frontmatter
from hivewise_core.connectors import Segment
from hivewise_core.errors import HivewiseError
from hivewise_core.privacy import bounds
from hivewise_core.privacy.bounds import DocumentTooLarge
from hivewise_core.privacy.speakers import SPEAKER_NAME_MAX

MAX_XML_BYTES = 32 * 1024 * 1024
# The most `<` and the most `=` the decoded `word/document.xml` may hold (ruling RF4-1). Every
# element needs a `<` and every attribute (a namespace declaration among them) an `=`, so the
# two bound the parse's memory, which `MAX_XML_BYTES` alone does not.
MAX_XML_TAGS = 1_000_000
MAX_XML_ATTRIBUTES = 500_000

# `.match(payload)`: a cue's voice tag, its name in group 1. A class part holds no `.`, and the
# name holds no `<` or `>`, so no two quantifiers overlap.
VOICE_TAG = re.compile(r"<v(?:\.[^\s.<>]+)*[ \t]([^<>]*)>")
# `.sub("", payload)`: a tag holds no `<`, so each start stops at the next `<`.
VTT_TAG = re.compile(r"<[^<>]*>")
# `.fullmatch(name)`, only after the length check: one to five words.
SPEAKER_NAME = re.compile(r"[^\W\d_][\w.'’\-]*(?: [\w.'’\-]+){0,4}")
# `.match(line)`, each in turn; the turn patterns then see the line from `match.end()`.
LIST_MARKER = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+")
TIME_STAMP = re.compile(r"\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s+")
# `.fullmatch(line, pos)` on a line that holds no `\n`, tried in this order.
BOLD_COLON_TURN = re.compile(r"\*\*(?P<name>[^*:\n]{1,80}):\*\*\s+(?P<text>\S.*)")
BOLD_TURN = re.compile(r"\*\*(?P<name>[^*:\n]{1,80})\*\*:\s+(?P<text>\S.*)")
PLAIN_TURN = re.compile(r"(?P<name>[^:\n]{1,80}):\s+(?P<text>\S.*)")
_TURNS = (BOLD_COLON_TURN, BOLD_TURN, PLAIN_TURN)

# The labels of meeting notes' headings, case-folded with single spaces: a turn-shaped line
# whose name is one of them is unattributed text, never a speaker and never a mask term.
NOT_SPEAKERS = frozenset(
    {
        "a", "action", "action item", "action items", "actions", "agenda", "attendees",
        "background", "blockers", "context", "date", "decision", "decisions", "follow up",
        "follow ups", "follow-up", "follow-ups", "followup", "followups", "location",
        "next step", "next steps", "note", "notes", "notes and actions", "outcome", "outcomes",
        "owner", "owners", "participants", "proposal", "proposals", "q", "question",
        "questions", "risk", "risks", "status", "summary", "time", "title", "to do", "to-do",
        "todo", "todos", "topic", "topics", "update", "updates",
    }
)  # fmt: skip

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_PARAGRAPH = _W + "p"
_TEXT = _W + "t"
_TAB = _W + "tab"
_BREAKS = (_W + "br", _W + "cr")
_FEED_CHARS = 65_536


class MeetingParseError(HivewiseError):
    """A meeting file that cannot be read. The message is one of `"not a WebVTT file"`,
    `"not a docx file"`, `"docx refused"` or `"unsupported file type"`, never the file's text."""


def is_heading_label(name: str) -> bool:
    """`name`, case-folded with its spaces collapsed, is one of `NOT_SPEAKERS`."""
    return " ".join(name.casefold().split()) in NOT_SPEAKERS


def is_speaker_name(name: str) -> bool:
    """One to five words of at most `SPEAKER_NAME_MAX` characters, the first starting with an
    upper-case letter, and no heading label."""
    name = name.strip()
    if not 1 <= len(name) <= SPEAKER_NAME_MAX:
        return False
    if SPEAKER_NAME.fullmatch(name) is None or not name[0].isupper():
        return False
    return not is_heading_label(name)


class _Assembly:
    """Segments in order, each built once from its list of pieces when it closes, under the
    bounds: a segment is counted when it is opened, a speaker when it is first met."""

    def __init__(self) -> None:
        self.segments: list[Segment] = []
        self.speaker: str | None = None
        self._pieces: list[str] | None = None
        self._speakers: set[str] = set()

    @property
    def is_open(self) -> bool:
        return self._pieces is not None

    def open(self, speaker: str | None, text: str) -> None:
        self.close()
        if speaker is not None and speaker not in self._speakers:
            self._speakers.add(speaker)
            if len(self._speakers) > bounds.MAX_SPEAKERS:
                raise DocumentTooLarge("too many speakers")
        if len(self.segments) + 1 > bounds.MAX_SEGMENTS:
            raise DocumentTooLarge("too many segments")
        self.speaker = speaker
        self._pieces = [text]

    def extend(self, separator: str, text: str) -> None:
        if self._pieces is None:  # every caller extends only an open segment
            raise RuntimeError("no open segment to extend")
        self._pieces.append(separator)
        self._pieces.append(text)

    def close(self) -> None:
        if self._pieces is not None:
            self.segments.append(Segment(speaker=self.speaker, text="".join(self._pieces)))
            self._pieces = None


_HEADING = "heading"  # what `_turn` answers for a line headed by a label of `NOT_SPEAKERS`


def _turn(line: str) -> tuple[str, str] | str | None:
    """The speaker and text of a line that starts a turn, `_HEADING` for a turn-shaped line
    whose name is a heading label, else None."""
    pos = 0
    marker = LIST_MARKER.match(line)
    if marker is not None:
        pos = marker.end()
    stamp = TIME_STAMP.match(line, pos)
    if stamp is not None:
        pos = stamp.end()
    for pattern in _TURNS:
        match = pattern.fullmatch(line, pos)
        if match is None:
            continue
        if is_heading_label(match["name"]):
            return _HEADING
        if is_speaker_name(match["name"]):
            return match["name"].strip(), match["text"].strip()
    return None


def _is_blank(line: str) -> bool:
    """A line of whitespace only, any Unicode whitespace (ruling T5-3), so that no segment is
    ever empty."""
    return not line.strip()


class _Blocks:
    """Reads lines by the block rules `parse_markdown` and `parse_docx` share."""

    def __init__(self) -> None:
        self.assembly = _Assembly()
        self._in_block = False

    def line(self, line: str) -> None:
        if _is_blank(line):
            self.end_block()
            return
        turn = _turn(line)
        if turn == _HEADING and not (self.assembly.is_open and self.assembly.speaker is None):
            self.assembly.open(None, line.strip())  # a heading ends a speaker's turn
        elif isinstance(turn, tuple):
            self.assembly.open(*turn)
        elif self._in_block:
            self.assembly.extend("\n", line.strip())
        elif self.assembly.is_open:  # an unattributed segment carried from the block before
            self.assembly.extend("\n\n", line.strip())
        else:
            self.assembly.open(None, line.strip())
        self._in_block = True

    def end_block(self) -> None:
        """A block's open segment ends with it; an unattributed one stays open, so that an
        unattributed one opened right after it is that one continued."""
        if self.assembly.is_open and self.assembly.speaker is not None:
            self.assembly.close()
        self._in_block = False

    def lines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.line(line)

    def paragraph(self, text: str) -> None:
        """A paragraph's text, read as a block of its own."""
        if text:
            self.lines(_normalise(text).split("\n"))
        self.end_block()

    def finish(self) -> list[Segment]:
        self.end_block()
        self.assembly.close()
        return self.assembly.segments


def _normalise(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_markdown(text: str) -> list[Segment]:
    """Meeting notes as segments: each turn a speaker's, other text unattributed."""
    blocks = _Blocks()
    blocks.lines(_normalise(text).split("\n"))
    return blocks.finish()


def _unescape(text: str) -> str:
    try:
        return html.unescape(text)
    except ValueError:  # a decimal reference too long for `int`
        raise MeetingParseError("not a WebVTT file") from None


def _cue(block: list[str]) -> tuple[str | None, str] | None:
    """A cue's speaker and body (empty when it says nothing), or None for a block that is not a
    cue."""
    if "-->" in block[0]:
        payload_lines = block[1:]
    elif len(block) > 1 and "-->" in block[1]:
        payload_lines = block[2:]
    else:
        return None
    payload = "\n".join(line.strip() for line in payload_lines)
    speaker: str | None = None
    voice = VOICE_TAG.match(payload)
    if voice is not None:
        # Cut, then stripped again, so that a name cut at a space is one mask term (T5-2).
        name = " ".join(_unescape(voice[1]).split())[:SPEAKER_NAME_MAX].rstrip()
        if name:
            speaker = name
    text = VTT_TAG.sub("", payload)
    if speaker is None:
        first, newline, rest = text.partition("\n")
        turn = PLAIN_TURN.fullmatch(first)
        if turn is not None and is_speaker_name(turn["name"]):
            speaker = turn["name"].strip()
            text = turn["text"] + newline + rest
    lines = (" ".join(line.split()) for line in _unescape(text).split("\n"))
    return speaker, "\n".join(line for line in lines if line)


def _blocks(lines: list[str]) -> Iterable[list[str]]:
    """Maximal runs of lines none of which is blank."""
    block: list[str] = []
    for line in lines:
        if _is_blank(line):
            if block:
                yield block
                block = []
        else:
            block.append(line)
    if block:
        yield block


def parse_vtt(text: str) -> list[Segment]:
    """A WebVTT transcript as segments: consecutive cues of one speaker are one segment."""
    lines = _normalise(text.removeprefix("\ufeff")).split("\n")
    header = lines[0]
    if header != "WEBVTT" and not header.startswith(("WEBVTT ", "WEBVTT\t")):
        raise MeetingParseError("not a WebVTT file")
    assembly = _Assembly()
    blocks = iter(_blocks(lines))
    next(blocks)  # the header's own block
    for block in blocks:
        cue = _cue(block)
        if cue is None or not cue[1]:
            continue
        speaker, body = cue
        if assembly.is_open and assembly.speaker == speaker:
            assembly.extend("\n", body)
        else:
            assembly.open(speaker, body)
    assembly.close()
    return assembly.segments


# OOXML (ECMA-376 Part 2) allows a part only stored or deflated. zipfile gives an inflater the
# most it may return, but decompresses a bzip2 or LZMA member whole before cutting it to the
# bytes asked for, so a member of a few KB could allocate gigabytes (ruling T5-1).
_DOCX_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)


def _read_document_xml(data: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.compress_type not in _DOCX_COMPRESSION:
            raise MeetingParseError("not a docx file")
        with archive.open(info) as member:
            return member.read(MAX_XML_BYTES + 1)


def _refused(text: str) -> bool:
    return (
        "\x00" in text
        or "<!DOCTYPE" in text
        or "<!ENTITY" in text
        or text.count("<") > MAX_XML_TAGS
        or text.count("=") > MAX_XML_ATTRIBUTES
    )


def _read_paragraphs(text: str, blocks: _Blocks) -> None:
    """Parse `text` in one pass, giving each outermost `w:p`'s text to `blocks` as a block."""
    parser: XMLPullParser[Element] = XMLPullParser(events=("start", "end"))
    depth = 0  # how many `w:p` are open
    pieces: list[str] = []

    def walk() -> None:
        nonlocal depth, pieces
        # With only start and end events, every event is the pair of its name and an element.
        events = cast(Iterator[tuple[str, Element]], parser.read_events())
        for event, element in events:
            tag = element.tag
            if event == "start":
                if tag == _PARAGRAPH:
                    if depth == 0:
                        pieces = []
                    depth += 1
                continue
            if depth:
                if tag == _TEXT:
                    pieces.append(element.text or "")
                elif tag == _TAB:
                    pieces.append("\t")
                elif tag in _BREAKS:
                    pieces.append("\n")
                elif tag == _PARAGRAPH:
                    depth -= 1
                    if depth == 0:
                        blocks.paragraph("".join(pieces))
            element.clear()

    for start in range(0, len(text), _FEED_CHARS):
        parser.feed(text[start : start + _FEED_CHARS])
        walk()
    parser.close()
    walk()


def parse_docx(data: bytes) -> list[Segment]:
    """A Word document's paragraphs, each a block, read by `parse_markdown`'s rules."""
    try:
        raw = _read_document_xml(data)
    except MeetingParseError:
        raise
    except Exception:  # whatever the zip or its compression raises (ruling R7-2)
        raise MeetingParseError("not a docx file") from None
    if len(raw) > MAX_XML_BYTES:
        raise MeetingParseError("docx refused")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise MeetingParseError("docx refused") from None
    if _refused(text):
        raise MeetingParseError("docx refused")
    blocks = _Blocks()
    try:
        _read_paragraphs(text, blocks)
    except (MeetingParseError, DocumentTooLarge):
        raise
    except Exception:
        raise MeetingParseError("not a docx file") from None
    return blocks.finish()


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").removeprefix("\ufeff")


def parse_meeting(name: str, data: bytes) -> list[Segment]:
    """A meeting file's segments, read by its suffix: `.vtt`, `.md` or `.docx`."""
    suffix = Path(name).suffix.lower()
    if suffix == ".vtt":
        return parse_vtt(_decode(data))
    if suffix == ".md":
        return parse_markdown(strip_frontmatter(_decode(data)))
    if suffix == ".docx":
        return parse_docx(data)
    raise MeetingParseError("unsupported file type")
