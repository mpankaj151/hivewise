"""The document pipeline: one connector `Document` in, flagged candidate `Item`s out.

`run_document` cleans the whole text with `clean_text`, keeps at most
`max_document_chars` of it, and cuts it into chunks. Truncation and chunking cut where
`filter.cut_point` does (ruling R21): at a line break, else a whitespace, but never between
the space-separated groups of a card, phone or IBAN number nor inside a BEGIN ... END
block; only text with no such cut point is cut hard at the limit, which can split a token.
Each chunk then goes through `redact_text`, `screen_chunk` and `extract_chunk`, in that
order, and `model_redact` covers the items extracted from the document.

`run_team_document` takes a team document (a meeting or a message thread), which arrives as
segments, each one speaker's words. Its speakers are labelled (`S1`, `S2`, ..., `S?`), and
each body is cleaned, name-masked and redacted (`redact_text(names=...)`, every rule) before
it is encoded as one JSON line, `{"speaker": <label>, "text": <body>}`, so no rule ever sees
escaped text. Chunks break only between lines. From the screen on, both paths share
`_extract_chunks`: a team chunk is screened as other people's speech, with the prescreen
over its decoded bodies, and each item's speaker label becomes the candidate's author. No
speaker's name reaches a model: the names of the speakers, the participants and every
stored person are masked inside the text, and the prompts name participants by label.

Deterministic before model: a chunk reaches the `screen` and `extract` roles, and its
items the `redact` role, only as the text `redact_text` returned for it. A `RedactionError`
drops that chunk (or, in a team document, that segment), which is counted and logged, and
the rest of the document continues.

Budgets are checked between documents, never inside one (ruling R40): `run_document`
raises `BudgetExhausted` before it starts when the screen or extract budget is already
spent, and otherwise records every call's spend and runs the document to completion, so a
run overspends by at most one document and a document larger than a whole budget still
gets through. A screen or extract failure propagates unchanged, so the harvester stops the
run without moving the cursor past the document. A redact failure never does:
`model_redact` gives back the items unverified, and every candidate of the document is
flagged `redaction_unverified`.

The `log` callable gets one line per event (a truncation or a dropped chunk or segment),
naming only the document key, an index and counts, never source text, a claim or a secret.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time

from pydantic import BaseModel, Field

from hivewise_core.connectors import Document, Segment, document_key
from hivewise_core.errors import BudgetExhausted, RedactionError
from hivewise_core.identities import person_for_slack_user
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.privacy import bounds
from hivewise_core.privacy.bounds import DocumentTooLarge
from hivewise_core.privacy.extract import ExtractedItem, ExtractionFailure, extract_chunk
from hivewise_core.privacy.filter import Chunk, chunk_text, clean_text, cut_point
from hivewise_core.privacy.redact import only_masks, redact_text
from hivewise_core.privacy.redact_model import model_redact
from hivewise_core.privacy.screen import screen_chunk
from hivewise_core.privacy.speakers import (
    SPEAKER_NAME_MAX,
    decode_chunk,
    label_segments,
    name_terms,
    resolve_speaker,
    segment_chunks,
)
from hivewise_core.records import Person
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Author, Item, Scope, SignedCore, Source, Status, new_item_id

INJECTION_SUSPECT = "injection_suspect"
LOW_CONFIDENCE = "low_confidence"
REDACTION_UNVERIFIED = "redaction_unverified"
# The flags run_document sets on a candidate before review, the one managed field a member's
# own pipeline fills: a member push may carry these and no other (spec Item schema).
PIPELINE_FLAGS = frozenset({INJECTION_SUSPECT, LOW_CONFIDENCE, REDACTION_UNVERIFIED})
# The source types a member's own machine writes: a harvested session or agent-memory
# document (build_candidate) and a claim added by hand (kb add, kb serve's kb_add). A member
# push may carry no other, since each type starts an item at its own authority (trust.py).
SESSION_SOURCE = "session"
MEMORY_SOURCE = "memory"
MANUAL_SOURCE = "manual"
MEMBER_SOURCE_TYPES = frozenset({SESSION_SOURCE, MEMORY_SOURCE, MANUAL_SOURCE})
# The source types a team source's candidates carry: the team document's own kind.
MEETING_SOURCE = "meeting"
SLACK_SOURCE = "slack"
TEAM_SOURCE_TYPES = frozenset({MEETING_SOURCE, SLACK_SOURCE})
# M3 sets it on items ingested from a key after its reported compromise time. Nothing writes
# it yet; kb_brief excludes it.
KEY_COMPROMISED = "key_compromised"

_ROLES = frozenset({"extract", "redact", "screen"})
# Storable text (rulings R8-1 and RF2-1): U+0000 removed and every lone surrogate replaced by
# U+FFFD, so a value always encodes as strict UTF-8. Postgres refuses U+0000 in `text` and
# `jsonb`, and neither pydantic's JSON nor psycopg encodes a lone surrogate, which `json.loads`
# makes of a `"\ud83d"` escape. A table for `str.translate`: linear, and no pattern (R7-1).
_STORABLE: dict[int, str | None] = {0: None, **dict.fromkeys(range(0xD800, 0xE000), "\ufffd")}
# The roles whose spent budget stops a run, in the order a chunk meets them. A spent
# redact budget only leaves candidates unverified.
_STOPPING_ROLES = ("screen", "extract")
_SESSION_KINDS = ("session_facets", "session_native")


@dataclass
class Roles:
    """The completer and the token budget for each model role of one harvest run."""

    extract: Completer
    redact: Completer
    screen: Completer
    budgets: dict[str, TokenBudget]  # keys "extract", "redact", "screen"

    def __post_init__(self) -> None:
        if set(self.budgets) != _ROLES:
            raise ValueError("budgets must have exactly the keys extract, redact, screen")


class PipelineConfig(BaseModel):
    chunk_chars: int = Field(default=6000, ge=500)  # HarvestConfig's floor
    low_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    blocklist: list[str] = []
    max_document_chars: int = Field(default=200_000, ge=1)


class DocumentResult(BaseModel):
    link: str
    candidates: list[Item]
    failures: list[ExtractionFailure]
    dropped_chunks: int
    flagged_chunks: int
    redactions: dict[str, int]
    redaction_verified: bool
    truncated: bool = False
    skipped_empty: int = 0


def _redacted_or_none(
    value: str, blocklist: Sequence[str], names: Sequence[str] = ()
) -> str | None:
    try:
        return redact_text(value, blocklist=blocklist, names=names).text
    except RedactionError:
        return None  # fail closed: a value that cannot be redacted is not sent


def _with_redacted_metadata(
    doc: Document, blocklist: Sequence[str], names: Sequence[str] = ()
) -> Document:
    """`doc` as prompts and candidates see it: its project and each participant passed
    through `redact_text` (with `names`, a team document's name terms), and a value whose
    redaction fails dropped (R42).

    The link is left alone: it is local data, stored as the candidate's source, and the
    extract prompt sends only its document key.
    """
    project = None if doc.project is None else _redacted_or_none(doc.project, blocklist, names)
    participants = [
        kept
        for name in doc.participants
        if (kept := _redacted_or_none(name, blocklist, names)) is not None
    ]
    return doc.model_copy(update={"project": project, "participants": participants})


def build_candidate(
    extracted: ExtractedItem,
    *,
    doc: Document,
    scope: Scope,
    author: Author,
    flags: Sequence[str],
    excerpts: bool = True,
) -> Item:
    """An unapproved candidate for one extracted item, sourced to the document it came from.

    A date the item states becomes midnight UTC that day, marked explicit; without one the
    item is valid from when the document was captured. The source's type is `session` for a
    harvested session, `memory` for an agent-memory document, and otherwise the document's
    kind (`meeting`, `slack`). With `excerpts` false the source carries no excerpt.
    """
    if extracted.valid_from is None:
        valid_from, explicit = doc.captured_at, False
    else:
        valid_from, explicit = datetime.combine(extracted.valid_from, time.min, tzinfo=UTC), True
    if doc.kind in _SESSION_KINDS:
        source_type = SESSION_SOURCE
    elif doc.kind == "memory":
        source_type = MEMORY_SOURCE
    else:
        source_type = doc.kind
    source = Source(
        type=source_type,
        link=doc.link,
        excerpt=extracted.excerpt if excerpts else None,
        captured_at=doc.captured_at,
    )
    core = SignedCore(
        id=new_item_id(),
        kind=extracted.kind,
        claim=extracted.claim,
        topics=list(extracted.topics),
        project=extracted.project or doc.project,
        scope=scope,
        author=author,
        valid_from=valid_from,
        valid_from_explicit=explicit,
        sources=[source],
        extraction_confidence=extracted.confidence,
        approval=None,
    )
    return Item(core=core, status=Status.CANDIDATE, flags=sorted(set(flags)))


def _storable(value: str) -> str:
    return value.translate(_STORABLE)


def _storable_document(doc: Document) -> Document:
    """`doc` with every segment's text and speaker, and every other string that is stored or
    reaches a prompt (its connector, link, project, scope hint, every metadata key and value,
    every participant), made storable text (rulings R8-1, RF2-1 and RF2-2). A speaker of None
    stays None; a segment's `slack_user` is unchanged."""
    segments = [
        segment.model_copy(
            update={
                "text": _storable(segment.text),
                "speaker": None if segment.speaker is None else _storable(segment.speaker),
            }
        )
        for segment in doc.segments
    ]
    return doc.model_copy(
        update={
            "segments": segments,
            "connector": _storable(doc.connector),
            "link": _storable(doc.link),
            "project": None if doc.project is None else _storable(doc.project),
            "scope_hint": None if doc.scope_hint is None else _storable(doc.scope_hint),
            "metadata": {_storable(k): _storable(v) for k, v in doc.metadata.items()},
            "participants": [_storable(name) for name in doc.participants],
        }
    )


def _check_bounds(doc: Document) -> None:
    """Refuse a team document past a bound (ruling RF3-1), before any name mask is built.

    Linear: the segments are counted with `len`, the distinct speakers (exact strings; None
    is not counted) in a set, stopping at the first past the bound, and the name terms are
    those of the document's own names, every speaker and participant (ruling RF3-4: the stored
    persons' names are masked too, but not counted). Every name a connector hands over is at
    most `SPEAKER_NAME_MAX` characters (ruling RF4-1), so `name_terms` costs little here.
    """
    if len(doc.segments) > bounds.MAX_SEGMENTS:
        raise DocumentTooLarge("too many segments")
    speakers: set[str] = set()
    for segment in doc.segments:
        if segment.speaker is not None and segment.speaker not in speakers:
            speakers.add(segment.speaker)
            if len(speakers) > bounds.MAX_SPEAKERS:
                raise DocumentTooLarge("too many speakers")
    if len(name_terms([*speakers, *doc.participants])) > bounds.MAX_NAME_TERMS:
        raise DocumentTooLarge("too many name terms")


def _check_budgets(roles: Roles) -> None:
    for role in _STOPPING_ROLES:
        if roles.budgets[role].exhausted:
            raise BudgetExhausted(role)


@dataclass
class _Extracted:
    candidates: list[Item]
    failures: list[ExtractionFailure]
    flagged_chunks: int
    redaction_verified: bool
    skipped_empty: int


def _extract_chunks(
    doc: Document,
    chunks: Iterable[Chunk],
    *,
    roles: Roles,
    config: PipelineConfig,
    scope: Scope,
    author_for: Callable[[ExtractedItem], Author],
    attributed: bool,
    excerpts: bool,
) -> _Extracted:
    """Screen and extract each already-redacted chunk, in order, then model-redact the
    items and build the candidates. `chunks` is consumed lazily, one chunk at a time.

    With `attributed` each chunk is a team chunk: the screen prompt is the team one, the
    prescreen reads the chunk's decoded bodies, and the extract role answers with a speaker
    label per item. Each candidate's author is `author_for(item)`. An item whose claim is
    nothing but masks once redacted carries no knowledge and is skipped (`skipped_empty`).
    """
    flagged = 0
    failures: list[ExtractionFailure] = []
    extracted: list[ExtractedItem] = []
    suspect: list[bool] = []  # parallel to `extracted`: was the item's chunk flagged?
    for chunk in chunks:
        verdict = screen_chunk(
            chunk.text,
            completer=roles.screen,
            budget=roles.budgets["screen"],
            attributed=attributed,
            prescreen_text=decode_chunk(chunk.text) if attributed else None,
        )
        if verdict.flagged:
            flagged += 1
        outcome = extract_chunk(
            doc,
            chunk,
            completer=roles.extract,
            budget=roles.budgets["extract"],
            attributed=attributed,
        )
        if isinstance(outcome, ExtractionFailure):
            # Keep the screen's verdict, so a reviewer still sees a suspect chunk as one.
            failures.append(outcome.model_copy(update={"flagged": verdict.flagged}))
            continue
        extracted += outcome.items
        suspect += [verdict.flagged] * len(outcome.items)

    # model_redact keeps order and count, so item i out came from item i in.
    redacted = model_redact(extracted, completer=roles.redact, budget=roles.budgets["redact"])
    candidates: list[Item] = []
    skipped = 0
    for item, injection_suspect in zip(redacted.items, suspect, strict=True):
        if only_masks(item.claim):
            skipped += 1
            continue
        flags: list[str] = []
        if injection_suspect:
            flags.append(INJECTION_SUSPECT)
        if item.confidence < config.low_confidence:
            flags.append(LOW_CONFIDENCE)
        if not redacted.verified:
            flags.append(REDACTION_UNVERIFIED)
        candidates.append(
            build_candidate(
                item,
                doc=doc,
                scope=scope,
                author=author_for(item),
                flags=flags,
                excerpts=excerpts,
            )
        )
    return _Extracted(
        candidates=candidates,
        failures=failures,
        flagged_chunks=flagged,
        redaction_verified=redacted.verified,
        skipped_empty=skipped,
    )


def run_document(
    doc: Document,
    *,
    roles: Roles,
    config: PipelineConfig,
    scope: Scope,
    author: Author,
    now: datetime,
    log: Callable[[str], None] = lambda _: None,
) -> DocumentResult:
    """Turn one document into flagged candidates; see the module docstring for the order.

    Raises `BudgetExhausted` before any work when the screen or extract budget is already
    spent; once started, the document runs to completion whatever it costs (R40). The
    document's project and participants are redacted once, before any prompt is built, and
    the candidates carry the redacted project (R42). An item whose claim is nothing but
    masks once redacted carries no knowledge and is skipped, counted in `skipped_empty`.
    A document with segments is refused (`ValueError`): it goes through
    `run_team_document`. `now` is not used in M2a.
    """
    if doc.segments:
        raise ValueError("a document with segments goes through run_team_document")
    _check_budgets(roles)
    doc = _with_redacted_metadata(doc, config.blocklist)
    key = document_key(doc.link)
    text = clean_text(doc.text)
    truncated = len(text) > config.max_document_chars
    if truncated:
        text = text[: cut_point(text, config.max_document_chars)]
        log(f"truncated {key} to {len(text)} characters")

    redactions: Counter[str] = Counter()
    dropped = 0

    def redacted_chunks() -> Iterator[Chunk]:
        # A generator, so each chunk is redacted just before it is screened.
        nonlocal dropped
        for raw in chunk_text(text, max_chars=config.chunk_chars):
            try:
                redaction = redact_text(raw.text, blocklist=config.blocklist)
            except RedactionError:
                dropped += 1
                log(f"dropped chunk {raw.index} of {key}: redaction failed")
                continue
            redactions.update(redaction.counts)
            yield Chunk(index=raw.index, text=redaction.text)

    extracted = _extract_chunks(
        doc,
        redacted_chunks(),
        roles=roles,
        config=config,
        scope=scope,
        author_for=lambda _: author,
        attributed=False,
        excerpts=True,
    )
    return DocumentResult(
        link=doc.link,
        candidates=extracted.candidates,
        failures=extracted.failures,
        dropped_chunks=dropped,
        flagged_chunks=extracted.flagged_chunks,
        redactions=dict(redactions),
        redaction_verified=extracted.redaction_verified,
        truncated=truncated,
        skipped_empty=extracted.skipped_empty,
    )


def run_team_document(
    doc: Document,
    *,
    roles: Roles,
    config: PipelineConfig,
    scope: Scope,
    harvester_id: str,
    fallback_name: str,
    persons: Sequence[Person],
    now: datetime,
    excerpts: bool = True,
    log: Callable[[str], None] = lambda _: None,
) -> DocumentResult:
    """Turn one team document into flagged candidates, each authored by its speaker.

    Refuses a document without segments (`ValueError`), then raises `BudgetExhausted`
    before any work when the screen or extract budget is spent, as `run_document` does.

    Then, before anything reads the document's text or names, the document is made storable
    text (rulings R8-1 and RF2-1): in every segment's text and speaker, and in every other
    string that is stored or reaches a prompt (RF2-2), U+0000 is removed and every lone
    surrogate replaced by U+FFFD, and every term the name mask is given is cleaned the same
    way, so the mask compares cleaned text with cleaned terms. This one point covers every
    connector; no connector strips either itself. A segment left blank is dropped when it is
    labelled, as a blank one is.

    Then the bounds (ruling RF3-1), on the cleaned document and before any name mask is built
    or any `redact_text` call: `DocumentTooLarge("too many segments")` past
    `bounds.MAX_SEGMENTS` segments, `"too many speakers"` past `bounds.MAX_SPEAKERS` distinct
    speakers (None not counted), and `"too many name terms"` when the name terms of the
    document's own names (its speakers and participants) pass `bounds.MAX_NAME_TERMS`. The
    stored persons' names are masked but not counted (RF3-4). The counts are linear.

    Each speaker is labelled; the name terms are every raw speaker name as given (a speaker
    whose every segment is blank included), the labelled speakers, the document's
    participants, and every stored person's display name and confirmed speaker names,
    whether or not they speak. Each body is cleaned, cut at `max_document_chars` (every later
    segment left out), and redacted with those names before it is encoded; a segment whose
    redaction fails is dropped and reaches no model. The prompts name participants by label.

    A candidate's author is the person its item's speaker label is linked to, else that
    speaker's name as given, unlinked. A Slack author's label (one in `labelled.slack_users`)
    is linked only through a linked Slack id (`person_for_slack_user`), never by its name,
    which its owner can edit (ruling R2-1); every other label through a confirmed speaker name
    (`resolve_speaker`). A Slack author's name is still masked in the text, as every speaker's
    is. An item with no label, or a label the document does not hold, is unattributed and
    named `fallback_name`. Every author carries `harvester_id`. `now` is not used yet.
    """
    if not doc.segments:
        raise ValueError("a team document needs segments")
    _check_budgets(roles)
    # Nothing after this reads the document as given: only its storable copy.
    doc = _storable_document(doc)
    _check_bounds(doc)
    labelled = label_segments(doc.segments)
    linked = {
        label: (
            person_for_slack_user(persons, labelled.slack_users[label])
            if label in labelled.slack_users
            else resolve_speaker(name, persons)
        )
        for label, name in labelled.speakers.items()
    }
    names = name_terms(
        [
            *(segment.speaker for segment in doc.segments if segment.speaker is not None),
            *labelled.speakers.values(),
            *doc.participants,
            *(
                _storable(term)
                for person in persons
                for term in (person.display_name, *person.identities.speaker_names)
            ),
        ]
    )

    key = document_key(doc.link)
    redactions: Counter[str] = Counter()
    dropped = 0
    truncated = False
    kept = 0  # characters of the bodies kept so far, before redaction
    segments: list[Segment] = []
    # `i` counts the labelled segments, so blank source segments are not counted.
    for i, segment in enumerate(labelled.segments):
        body = clean_text(segment.text).strip()
        if not body:
            continue
        room = config.max_document_chars - kept
        if len(body) > room:
            body = body[: cut_point(body, room)]
            truncated = True
        kept += len(body)
        if truncated:
            log(f"truncated {key} to {kept} characters")
        try:
            redaction = redact_text(body, blocklist=config.blocklist, names=names)
        except RedactionError:
            dropped += 1
            log(f"dropped segment {i} of {key}: redaction failed")
        else:
            redactions.update(redaction.counts)
            segments.append(Segment(speaker=segment.speaker, text=redaction.text))
        if truncated:
            break
    chunks = segment_chunks(segments, max_chars=config.chunk_chars)
    team_doc = _with_redacted_metadata(
        doc.model_copy(
            update={"text": "", "segments": [], "participants": list(labelled.speakers)}
        ),
        config.blocklist,
        names=names,
    )

    def author_for(item: ExtractedItem) -> Author:
        label = getattr(item, "speaker", None)
        if label is not None and label in labelled.speakers:
            person = linked[label]
            if person is not None:
                return Author(
                    person_id=person.person_id,
                    display_name=person.display_name,
                    harvester_id=harvester_id,
                )
            name = one_line_safe(labelled.speakers[label], limit=SPEAKER_NAME_MAX)
            return Author(
                person_id=None, display_name=name or fallback_name, harvester_id=harvester_id
            )
        return Author(person_id=None, display_name=fallback_name, harvester_id=harvester_id)

    extracted = _extract_chunks(
        team_doc,
        chunks,
        roles=roles,
        config=config,
        scope=scope,
        author_for=author_for,
        attributed=True,
        excerpts=excerpts,
    )
    return DocumentResult(
        link=doc.link,
        candidates=extracted.candidates,
        failures=extracted.failures,
        dropped_chunks=dropped,
        flagged_chunks=extracted.flagged_chunks,
        redactions=dict(redactions),
        redaction_verified=extracted.redaction_verified,
        truncated=truncated,
        skipped_empty=extracted.skipped_empty,
    )
