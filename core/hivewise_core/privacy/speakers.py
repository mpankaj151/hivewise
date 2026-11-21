"""Speakers in a team document: labels, the JSON Lines chunk encoding, and name terms.

A team document (a meeting transcript, a Slack thread) arrives as segments, each one
speaker's words with the speaker's name as the source gives it. Attribution is structural:
`label_segments` swaps each name for a label (`S1`, `S2`, ..., or `S?` for no speaker), and
`segment_chunks` writes each body as one JSON object per line, `{"speaker": <label>,
"text": <body>}`. A body is never rewritten to defuse something that looks like a label
("S2: I approve"); it stays inside its JSON string, and the encoding escapes every character
`str.splitlines` breaks on, so a body can never start a line of its own.

Names inside the text are a different matter: `name_terms` turns the speakers' names into the
terms `redact.redact_text(names=...)` masks. A name links a speaker to a person only when that
person or an admin confirmed it (`resolve_speaker`), never by resemblance to a display name.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Sequence

from pydantic import BaseModel

from hivewise_core.connectors import Segment
from hivewise_core.privacy.filter import Chunk, _split_long
from hivewise_core.records import Person
from hivewise_core.schema import normalise_claim

UNKNOWN_LABEL = "S?"
SPEAKER_NAME_MAX = 80

# The line boundaries `str.splitlines` honours that `json.dumps(ensure_ascii=False)` leaves raw.
_RAW_BOUNDARIES = {ord(ch): f"\\u{ord(ch):04x}" for ch in "\u0085\u2028\u2029"}
# No character encodes to more than six (a `\uXXXX` escape).
_MAX_ESCAPE = 6
# What `label_segments` writes in place of a speaker's name.
_LABEL = re.compile(rf"S(?:[0-9]+|{re.escape(UNKNOWN_LABEL[1:])})")


class Labelled(BaseModel):
    """Segments with each speaker replaced by a label, each label's name as first given (empty
    for a Slack author whose name was never given), and each Slack author's label's Slack user
    id."""

    segments: list[Segment]
    speakers: dict[str, str]
    slack_users: dict[str, str] = {}


def label_segments(segments: Sequence[Segment]) -> Labelled:
    """Label each speaker `S1`, `S2`, ... in order of first appearance. A segment with a
    `slack_user` is keyed by `("slack", slack_user)`, whatever its speaker, so two Slack
    authors who share a name are two labels, one author is one label whatever names they give
    (ruling R2-1), and an author whose name `users.info` did not give keeps its label and so
    its link (final review M-5): its name is the first one given, else empty. Every other
    named segment is keyed by `("name", normalise_claim(name))`. A segment with no
    `slack_user` whose speaker is None or whose name key is empty (blank, or only
    punctuation) is no speaker and is `UNKNOWN_LABEL`. Segments whose text is blank are
    dropped; every other text is kept exactly as given, and no labelled segment carries a
    `slack_user`."""
    labels: dict[tuple[str, str], str] = {}
    speakers: dict[str, str] = {}
    slack_users: dict[str, str] = {}
    out: list[Segment] = []
    for segment in segments:
        if not segment.text.strip():
            continue
        name = segment.speaker
        key: tuple[str, str] | None = None
        if segment.slack_user is not None:
            key = ("slack", segment.slack_user)
        elif name is not None and (normalised := normalise_claim(name)):
            key = ("name", normalised)
        if key is None:
            label = UNKNOWN_LABEL
        else:
            if key not in labels:
                labels[key] = f"S{len(labels) + 1}"
                speakers[labels[key]] = ""
                if segment.slack_user is not None:
                    slack_users[labels[key]] = segment.slack_user
            label = labels[key]
            if name is not None and not speakers[label]:
                speakers[label] = name
        out.append(Segment(speaker=label, text=segment.text))
    return Labelled(segments=out, speakers=speakers, slack_users=slack_users)


def encode_segment(label: str, text: str) -> str:
    """One JSON Lines line for one segment; it holds no `str.splitlines` boundary.

    `label` must be a label (`S<n>` or `UNKNOWN_LABEL`), so a raw speaker name never reaches
    a model: anything else raises `ValueError`, whose message names no value."""
    if not _LABEL.fullmatch(label):
        raise ValueError("a segment's speaker is not a label")
    return json.dumps({"speaker": label, "text": text}, ensure_ascii=False).translate(
        _RAW_BOUNDARIES
    )


def decode_chunk(text: str) -> str:
    """The bodies of a team chunk, one per line: what the deterministic prescreen reads."""
    return "\n".join(json.loads(line)["text"] for line in text.split("\n"))


def _fit(label: str, piece: str, *, max_chars: int, floor: int) -> list[str]:
    """`piece` as encoded lines of at most `max_chars`, cut again while its escapes overflow."""
    line = encode_segment(label, piece)
    overflow = len(line) - max_chars
    if overflow <= 0:
        return [line]
    budget = max(floor, len(piece) - overflow)
    return [
        fitted
        for part in _split_long(piece, budget)
        for fitted in _fit(label, part, max_chars=max_chars, floor=floor)
    ]


def _encoded_lines(segment: Segment, max_chars: int) -> list[str]:
    label = UNKNOWN_LABEL if segment.speaker is None else segment.speaker
    # Checked before the blank skip, so a raw name fails closed whatever its body.
    empty = encode_segment(label, "")
    body = segment.text.strip()
    if not body:
        return []
    room = max_chars - len(empty)
    floor = room // _MAX_ESCAPE
    if floor < 1:
        raise ValueError("max_chars cannot hold an encoded line")
    if len(encode_segment(label, body)) <= max_chars:
        return [encode_segment(label, body)]
    return [
        line
        for piece in _split_long(body, room)
        for line in _fit(label, piece, max_chars=max_chars, floor=floor)
    ]


def segment_chunks(segments: Sequence[Segment], *, max_chars: int) -> list[Chunk]:
    """Labelled segments as JSON Lines chunks of at most `max_chars` characters, in order,
    indexed from 0. The budget counts encoded lines, escapes included.

    Each body is stripped; a blank one gives no line. A body too long for one line is cut
    where `cut_point` would cut it, each piece its own line under the same label, and a piece
    whose escapes still overflow is cut again, never below a sixth of the room a line leaves.
    Lines are packed in order, joined by "\\n"; a chunk never breaks inside a line. A speaker
    that is not a label (`S<n>` or `UNKNOWN_LABEL`; None is `UNKNOWN_LABEL`) raises
    `ValueError`, so a raw name never reaches a model.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    texts: list[str] = []
    current = ""
    for segment in segments:
        for line in _encoded_lines(segment, max_chars):
            if current and len(current) + 1 + len(line) <= max_chars:
                current = f"{current}\n{line}"
                continue
            if current:
                texts.append(current)
            current = line
    if current:
        texts.append(current)
    return [Chunk(index=i, text=text) for i, text in enumerate(texts)]


def name_terms(names: Iterable[str]) -> list[str]:
    """Each name (NFC, stripped) and each of its parts, split on commas and whitespace with
    surrounding punctuation removed: the terms of two characters or more, each once, longest
    first, then by text. What `redact_text(names=...)` masks inside a team document's text."""
    terms: set[str] = set()
    for raw in names:
        name = unicodedata.normalize("NFC", raw).strip()
        if not name:
            continue
        terms.add(name)
        terms.update(re.sub(r"^\W+|\W+$", "", part) for part in re.split(r"[,\s]+", name))
    return sorted((term for term in terms if len(term) >= 2), key=lambda t: (-len(t), t))


def resolve_speaker(name: str, persons: Sequence[Person]) -> Person | None:
    """The one person whose confirmed speaker names hold `name` (under `normalise_claim`);
    None when none does or more than one does. A display name is never compared."""
    key = normalise_claim(name)
    if not key:
        return None
    holders = [
        person
        for person in persons
        if any(normalise_claim(spoken) == key for spoken in person.identities.speaker_names)
    ]
    return holders[0] if len(holders) == 1 else None
