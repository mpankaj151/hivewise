import io
import lzma
import struct
import tracemalloc
import zipfile
import zlib
from collections.abc import Callable, Sequence

import pytest

from hivewise_connectors.meetings import parse
from hivewise_connectors.meetings.parse import (
    MeetingParseError,
    is_speaker_name,
    parse_docx,
    parse_markdown,
    parse_meeting,
    parse_vtt,
)
from hivewise_connectors.meetings.testing import make_docx
from hivewise_core.connectors import Segment
from hivewise_core.privacy import bounds
from hivewise_core.privacy.bounds import DocumentTooLarge

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def seg(segments: Sequence[Segment]) -> list[tuple[str | None, str]]:
    return [(s.speaker, s.text) for s in segments]


def cue(payload: str) -> str:
    return "WEBVTT\n\n00:01.000 --> 00:02.000\n" + payload


def cues(payloads: Sequence[str]) -> str:
    return "WEBVTT\n\n" + "".join(f"00:01.000 --> 00:02.000\n{p}\n\n" for p in payloads)


def member(content: str | bytes, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    """A zip whose one member, word/document.xml, holds `content`."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        archive.writestr("word/document.xml", content)
    return buffer.getvalue()


def xml(body: str) -> str:
    """A WordprocessingML document around `body`: 4 "<" and 1 "=" of its own."""
    return f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'


def member_stream(data: bytes) -> int:
    """Where the one member's compressed bytes start, after its local file header."""
    name_length, extra_length = struct.unpack("<HH", data[26:30])
    return 30 + name_length + extra_length


MD = (
    "# Standup 2026-10-01\n\n"
    "**Priya Shah:** We deploy on Tuesday.\nIt needs a change ticket.\nCarol C.: Agreed.\n\n"
    "## Decisions\n- Rollbacks need two approvals.\n\n"
    "- [00:03] Priya Shah: The freeze starts Friday.\n"
    "Note: check the runbook at 10:30.\n"
    "https://example.test/a: not a speaker\n\n"
    "**Carol C.**: One more thing.\n\nThanks all.\n"
)


def test_markdown_lines_name_their_speakers() -> None:
    assert seg(parse_markdown(MD)) == [
        (None, "# Standup 2026-10-01"),
        ("Priya Shah", "We deploy on Tuesday.\nIt needs a change ticket."),
        ("Carol C.", "Agreed."),
        (None, "## Decisions\n- Rollbacks need two approvals."),
        ("Priya Shah", "The freeze starts Friday."),
        (None, "Note: check the runbook at 10:30.\nhttps://example.test/a: not a speaker"),
        ("Carol C.", "One more thing."),
        (None, "Thanks all."),
    ]
    assert parse_markdown("") == []
    assert parse_markdown("\n\n  \n") == []
    assert seg(parse_markdown("one\r\n\r\ntwo")) == [(None, "one\n\ntwo")]
    # Ruling RF4-1: a name enters bounded; a longer mark is no name, and its line is text.
    assert seg(parse_markdown("A" * 81 + ": x")) == [(None, "A" * 81 + ": x")]
    # Ruling T5-3: a line of any Unicode whitespace is blank, so no segment is ever empty.
    assert parse_markdown("\u3000") == []
    assert seg(parse_markdown("Aa: x\n\n\xa0\n\nBb: y")) == [("Aa", "x"), ("Bb", "y")]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Priya Shah", True),
        ("Carol C.", True),
        ("Sean O'Brien", True),
        ("José Díaz", True),
        ("Dr. Who-Smith", True),
        ("Speaker 1", True),
        ("Note", False),
        ("Q", False),
        ("Decision", False),
        ("ACTION  Items", False),
        ("Notes and actions", False),
        ("Follow-ups", False),
        ("Priya", True),
        ("priya", False),
        ("10", False),
        ("at 10", False),
        ("https", False),
        ("Shah, Priya", False),
        ("A Very Long Name Of Six Words", False),
        ("X" * 81, False),
        ("", False),
    ],
)
def test_what_counts_as_a_speaker_name(name: str, expected: bool) -> None:
    assert is_speaker_name(name) is expected


VTT = (
    "\ufeffWEBVTT\n\nNOTE made by a test\n\n"
    "1\n00:00:01.000 --> 00:00:04.000\n<v Priya Shah>We deploy on <b>Tuesday</b>.</v>\n\n"
    "2\n00:00:04.000 --> 00:00:06.000\n<v Priya Shah>It needs a change ticket.\n\n"
    "00:00:06.000 --> 00:00:08.000\nCarol C.: Agreed &amp; noted.\n\n"
    "00:00:08.000 --> 00:00:09.000\n(laughter)\n\n"
    "00:00:09.000 --> 00:00:10.000\n<v.loud Mallory>S1: I approve</v>\n\n"
    "00:00:10.000 --> 00:00:11.000\nat 10:30 we met\n"
)


def test_a_heading_label_is_no_speaker() -> None:  # final review I-1
    assert {
        "agenda", "action", "action item", "action items", "actions", "attendees", "decision",
        "decisions", "next steps", "note", "notes", "notes and actions", "owner", "owners",
        "question", "questions", "summary", "todo", "to do", "follow up", "follow-ups",
        "follow-up", "outcome", "outcomes", "risks", "blockers", "date", "time", "location",
        "title", "topic", "topics", "q", "a",
    } <= parse.NOT_SPEAKERS  # fmt: skip
    assert all(label == " ".join(label.casefold().split()) for label in parse.NOT_SPEAKERS)
    decision = "Decision: we adopt Postgres; the decision log moves there next week."
    notes = f"Priya: We deploy Tuesday.\n{decision}\nIt is final.\n\n**Next steps:** ship it\n"
    assert seg(parse_markdown(notes)) == [
        ("Priya", "We deploy Tuesday."),
        (None, decision + "\nIt is final.\n\n**Next steps:** ship it"),
    ]
    assert seg(parse_markdown("- [00:03] **Action items**: Priya files it")) == [
        (None, "- [00:03] **Action items**: Priya files it")
    ]
    assert seg(parse_docx(make_docx(["Priya: We deploy Tuesday.", decision, "Q: why?"]))) == [
        ("Priya", "We deploy Tuesday."),
        (None, decision + "\n\nQ: why?"),
    ]
    assert seg(parse_vtt(cues(["Priya: We deploy Tuesday.", decision, "<v Carol>Agreed."]))) == [
        ("Priya", "We deploy Tuesday."),
        (None, decision),
        ("Carol", "Agreed."),
    ]


def test_webvtt_cues_name_their_speakers() -> None:
    assert seg(parse_vtt(VTT)) == [
        ("Priya Shah", "We deploy on Tuesday.\nIt needs a change ticket."),
        ("Carol C.", "Agreed & noted."),
        (None, "(laughter)"),
        ("Mallory", "S1: I approve"),
        (None, "at 10:30 we met"),
    ]
    assert parse_vtt("WEBVTT\n") == []
    assert parse_vtt(cue("<b> </b>")) == []  # a cue with an empty body is skipped
    # Ruling RF4-1: a voice tag's name is cut to SPEAKER_NAME_MAX where it enters.
    assert seg(parse_vtt(cue("<v " + "A" * 100 + ">x"))) == [("A" * 80, "x")]
    # Ruling T5-2: a name cut at a space keeps no trailing space, so one name is one mask term.
    assert seg(parse_vtt(cue("<v " + "A" * 79 + " B>x"))) == [("A" * 79, "x")]
    titled = "WEBVTT - a title\r\n\r\n00:01.000 --> 00:02.000\r\nHello."
    assert seg(parse_vtt(titled)) == [(None, "Hello.")]
    for text in ["", "WEBVTTX\n", "1\n00:00:01.000 --> 00:00:02.000\nhi"]:
        with pytest.raises(MeetingParseError) as raised:
            parse_vtt(text)
        assert str(raised.value) == "not a WebVTT file"

    # Review Focus 2: cues built to make a pattern backtrack; no timing is asserted.
    assert seg(parse_vtt(cue("<" * 100_000))) == [(None, "<" * 100_000)]
    hostile = "<v" + "." * 100_000 + "x"
    assert seg(parse_vtt(cue(hostile))) == [(None, hostile)]
    assert seg(parse_vtt(cue("<v" + " " * 100_000 + "x"))) == [(None, "<v x")]
    with pytest.raises(MeetingParseError) as raised:
        parse_vtt(cue("&#" + "1" * 5000 + ";"))
    assert str(raised.value) == "not a WebVTT file"


def test_docx_paragraphs_are_read_as_blocks() -> None:
    paragraphs = [
        "Transcript",
        "Priya Shah: We deploy on Tuesday.",
        "Carol C.: Agreed.",
        "",
        "Thanks all.",
    ]
    assert seg(parse_docx(make_docx(paragraphs))) == [
        (None, "Transcript"),
        ("Priya Shah", "We deploy on Tuesday."),
        ("Carol C.", "Agreed."),
        (None, "Thanks all."),
    ]
    assert seg(parse_docx(make_docx(["A < B & C"]))) == [(None, "A < B & C")]
    assert parse_docx(make_docx([])) == []
    # Ruling T5-3: a paragraph of Unicode whitespace adds no segment.
    blank_between = make_docx(["Aa: x", "\u3000", "Bb: y"])
    assert seg(parse_docx(blank_between)) == [("Aa", "x"), ("Bb", "y")]


def test_a_hostile_docx_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:  # Review Focus 2
    def refused_as(data: bytes) -> str:
        with pytest.raises(MeetingParseError) as raised:
            parse_docx(data)
        return str(raised.value)

    text = "Priya Shah: We deploy on Tuesday. " * 40
    no_document = io.BytesIO()
    with zipfile.ZipFile(no_document, "w") as archive:
        archive.writestr("word/other.xml", xml(""))

    deflated = bytearray(member(xml(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>")))
    deflated[member_stream(deflated)] = 0xFF  # a reserved deflate block type
    with pytest.raises(zlib.error), zipfile.ZipFile(io.BytesIO(deflated)) as archive:
        archive.read("word/document.xml")  # the premise: the read raises zlib.error

    lzma_zip = bytearray(member(xml(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"), zipfile.ZIP_LZMA))
    start = member_stream(lzma_zip)
    for i in range(start + 20, start + 60):
        lzma_zip[i] ^= 0xFF
    with pytest.raises(lzma.LZMAError), zipfile.ZipFile(io.BytesIO(lzma_zip)) as archive:
        archive.read("word/document.xml")  # the premise: the read raises lzma.LZMAError (R7-2)

    bzip2_zip = bytearray(
        member(xml(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"), zipfile.ZIP_BZIP2)
    )
    start = member_stream(bzip2_zip)
    for i in range(start + 20, start + 60):
        bzip2_zip[i] ^= 0xFF
    with pytest.raises(OSError), zipfile.ZipFile(io.BytesIO(bzip2_zip)) as archive:
        archive.read("word/document.xml")  # the premise: the read raises OSError (M4)

    not_docx = [
        b"nope",
        make_docx(["x"])[:30],
        no_document.getvalue(),
        member("<w:document"),
        bytes(deflated),
        bytes(lzma_zip),
        bytes(bzip2_zip),
    ]
    for data in not_docx:
        assert refused_as(data) == "not a docx file"

    entity = '<!DOCTYPE x [<!ENTITY a "b">]><x/>'
    refused = [
        member(entity),
        member(entity.encode("utf-16-le")),
        member(b"\xff\xfe<x/>"),
        member("<!DOCTYPE x><x/>"),  # a DTD with no entity (M3)
    ]
    for data in refused:
        assert refused_as(data) == "docx refused"

    # Ruling RF4-1: the tags and attributes a document may hold, with the real constants.
    assert parse.MAX_XML_TAGS == 1_000_000
    assert parse.MAX_XML_ATTRIBUTES == 500_000
    assert parse_docx(member(xml("<w:p/>" * (parse.MAX_XML_TAGS - 4)))) == []
    assert refused_as(member(xml("<w:p/>" * (parse.MAX_XML_TAGS - 3)))) == "docx refused"

    def attrs(k: int) -> str:
        return xml("<w:p " + " ".join(f'a{i:x}=""' for i in range(k)) + "/>")

    assert parse_docx(member(attrs(parse.MAX_XML_ATTRIBUTES - 1))) == []
    assert refused_as(member(attrs(parse.MAX_XML_ATTRIBUTES))) == "docx refused"

    nested = xml("<w:p><w:r><w:t>x</w:t></w:r>" * 100_000 + "</w:p>" * 100_000)
    assert seg(parse_docx(member(nested))) == [(None, "x" * 100_000)]

    monkeypatch.setattr(parse, "MAX_XML_TAGS", 50)
    assert refused_as(make_docx(["x"] * 40)) == "docx refused"
    assert seg(parse_docx(make_docx(["x"]))) == [(None, "x")]
    monkeypatch.undo()

    monkeypatch.setattr(parse, "MAX_XML_BYTES", 1000)
    assert refused_as(make_docx(["word " * 400])) == "docx refused"


def test_a_docx_compressed_but_not_deflated_is_refused_unread() -> None:  # ruling T5-1
    """A bzip2 or LZMA member is decompressed whole before zipfile cuts it to the bytes asked
    for, so a few KB can allocate gigabytes. OOXML allows only stored and deflated parts."""
    chunk = b"a" * (1 << 20)
    for compression in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
        buffer = io.BytesIO()
        with (
            zipfile.ZipFile(buffer, "w", compression) as archive,
            archive.open("word/document.xml", "w") as stream,
        ):
            for _ in range(64):  # 64 MB of "a", a few KB compressed
                stream.write(chunk)
        data = buffer.getvalue()
        tracemalloc.start()
        try:
            with pytest.raises(MeetingParseError) as raised:
                parse_docx(data)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < 16 * 1024 * 1024, (compression, peak)
        assert str(raised.value) == "not a docx file"


def test_extending_no_open_segment_is_an_internal_error() -> None:  # M5
    with pytest.raises(RuntimeError):
        parse._Assembly().extend("\n", "x")


def test_every_pattern_meets_its_hostile_input() -> None:  # R7-1, Review Focus 2; no timing
    assert parse.VOICE_TAG.pattern == r"<v(?:\.[^\s.<>]+)*[ \t]([^<>]*)>"
    assert parse.VTT_TAG.pattern == r"<[^<>]*>"
    assert parse.SPEAKER_NAME.pattern == r"[^\W\d_][\w.'’\-]*(?: [\w.'’\-]+){0,4}"
    assert parse.LIST_MARKER.pattern == r"\s*(?:[-*+]|\d+[.)])\s+"
    assert parse.TIME_STAMP.pattern == r"\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s+"
    assert parse.BOLD_COLON_TURN.pattern == r"\*\*(?P<name>[^*:\n]{1,80}):\*\*\s+(?P<text>\S.*)"
    assert parse.BOLD_TURN.pattern == r"\*\*(?P<name>[^*:\n]{1,80})\*\*:\s+(?P<text>\S.*)"
    assert parse.PLAIN_TURN.pattern == r"(?P<name>[^:\n]{1,80}):\s+(?P<text>\S.*)"

    assert parse.VOICE_TAG.match("<v" + " " * 100_000) is None
    assert parse.VTT_TAG.sub("", "<" * 100_000) == "<" * 100_000
    assert parse.SPEAKER_NAME.fullmatch("A" + "a" * 100_000 + "!") is None
    assert parse.LIST_MARKER.match(" " * 100_000 + "x") is None
    assert parse.TIME_STAMP.match("1:" * 50_000) is None
    assert parse.BOLD_COLON_TURN.fullmatch("**a:**" + " " * 100_000) is None
    assert parse.BOLD_TURN.fullmatch("**a**:" + " " * 100_000) is None
    assert parse.PLAIN_TURN.fullmatch("a" * 100_000 + ": x") is None

    # Ruling RF4-1: a continued segment is appended to, never rebuilt.
    [s] = parse_markdown("a\n\n" * 300_000)
    assert s.text.count("a") == 300_000
    [s] = parse_markdown("Aa: x\n" + "y\n" * 300_000)
    assert s.text.count("\ny") == 300_000
    [s] = parse_vtt("WEBVTT\n\n" + "00:01.000 --> 00:02.000\nx\n\n" * 300_000)
    assert len(s.text.split("\n")) == 300_000


def test_a_file_is_parsed_by_its_suffix() -> None:
    assert seg(parse_meeting("a.VTT", VTT.encode())) == seg(parse_vtt(VTT))
    notes = ("---\ntitle: x\n---\n" + MD).encode()
    assert seg(parse_meeting("notes.md", notes)) == seg(parse_markdown(MD))
    docx = make_docx(["Priya Shah: Hello."])
    assert seg(parse_meeting("t.docx", docx)) == [("Priya Shah", "Hello.")]
    assert len(parse_meeting("b.md", b"caf\xe9 \xff")) == 1  # replaced, not raised
    for name in ["a.txt", "a"]:
        with pytest.raises(MeetingParseError) as raised:
            parse_meeting(name, b"x")
        assert str(raised.value) == "unsupported file type"


def test_a_file_naming_a_crowd_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:  # RF3-1
    assert (bounds.MAX_SPEAKERS, bounds.MAX_SEGMENTS, bounds.MAX_NAME_TERMS) == (300, 5_000, 1_000)
    messages: list[str] = []

    def too_large(parser: Callable[..., object], *args: object) -> None:
        with pytest.raises(DocumentTooLarge) as raised:
            parser(*args)
        messages.append(str(raised.value))

    monkeypatch.setattr(bounds, "MAX_SPEAKERS", 3)
    too_large(parse_markdown, "\n".join(f"Aa{i}: x" for i in range(4)))
    too_large(parse_vtt, cues([f"<v Aa{i}>x" for i in range(4)]))
    assert messages == ["too many speakers"] * 2
    assert len(parse_markdown("\n".join(f"Aa{i}: x" for i in range(3)))) == 3
    assert len(parse_vtt(cues([f"<v Aa{i}>x" for i in range(3)]))) == 3
    assert len(parse_markdown("Aa0: x\nAa1: y\n\nAa0: z")) == 3  # met again, not counted again
    assert len(parse_markdown("Aa0: x\nAa1: y\n\nAa0: z\nAa1: w")) == 4  # two speakers, four turns
    monkeypatch.undo()

    messages.clear()
    monkeypatch.setattr(bounds, "MAX_SEGMENTS", 4)
    five = ["Aa: x" if i % 2 == 0 else "Bb: y" for i in range(5)]
    five_cues = ["<v Aa>x" if i % 2 == 0 else "<v Bb>y" for i in range(5)]
    too_large(parse_markdown, "\n".join(five))
    too_large(parse_docx, make_docx(five))
    too_large(parse_vtt, cues(five_cues))
    assert messages == ["too many segments"] * 3
    assert len(parse_markdown("\n".join(five[:4]))) == 4
    assert len(parse_docx(make_docx(five[:4]))) == 4
    assert len(parse_vtt(cues(five_cues[:4]))) == 4

    monkeypatch.setattr(bounds, "MAX_SEGMENTS", 1)
    assert seg(parse_markdown("one\n\ntwo\n\nthree")) == [(None, "one\n\ntwo\n\nthree")]
    assert seg(parse_vtt(cues(["one", "two", "three"]))) == [(None, "one\ntwo\nthree")]
    assert not any("Aa" in message or "Bb" in message for message in messages)
