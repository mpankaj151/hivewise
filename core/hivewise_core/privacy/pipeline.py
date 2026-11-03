"""The document pipeline: one connector `Document` in, flagged candidate `Item`s out.

`run_document` cleans the whole text with `clean_text`, keeps at most
`max_document_chars` of it, and cuts it into chunks. Truncation and chunking cut where
`filter.cut_point` does (ruling R21): at a line break, else a whitespace, but never between
the space-separated groups of a card, phone or IBAN number nor inside a BEGIN ... END
block; only text with no such cut point is cut hard at the limit, which can split a token.
Each chunk then goes through `redact_text`, `screen_chunk` and `extract_chunk`, in that
order, and `model_redact` covers the items extracted from the document.

Deterministic before model: a chunk reaches the `screen` and `extract` roles, and its
items the `redact` role, only as the text `redact_text` returned for it. A `RedactionError`
drops that chunk, which is counted and logged, and the rest of the document continues.

Budgets are checked between documents, never inside one (ruling R40): `run_document`
raises `BudgetExhausted` before it starts when the screen or extract budget is already
spent, and otherwise records every call's spend and runs the document to completion, so a
run overspends by at most one document and a document larger than a whole budget still
gets through. A screen or extract failure propagates unchanged, so the harvester stops the
run without moving the cursor past the document. A redact failure never does:
`model_redact` gives back the items unverified, and every candidate of the document is
flagged `redaction_unverified`.

The `log` callable gets one line per event (a truncation or a dropped chunk), naming only
the document key, a chunk index and counts, never source text, a claim or a secret.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time

from pydantic import BaseModel, Field

from hivewise_core.connectors import Document, document_key
from hivewise_core.errors import BudgetExhausted, RedactionError
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.privacy.extract import ExtractedItem, ExtractionFailure, extract_chunk
from hivewise_core.privacy.filter import Chunk, chunk_text, clean_text, cut_point
from hivewise_core.privacy.redact import MASK_PATTERN, redact_text
from hivewise_core.privacy.redact_model import model_redact
from hivewise_core.privacy.screen import screen_chunk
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
# M3 sets it on items ingested from a key after its reported compromise time. Nothing writes
# it yet; kb_brief excludes it.
KEY_COMPROMISED = "key_compromised"

_ROLES = frozenset({"extract", "redact", "screen"})
# The roles whose spent budget stops a run, in the order a chunk meets them. A spent
# redact budget only leaves candidates unverified.
_STOPPING_ROLES = ("screen", "extract")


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


def _only_masks(claim: str) -> bool:
    """Whether nothing but whitespace is left once every `[REDACTED:<label>]` is removed."""
    return not MASK_PATTERN.sub("", claim).strip()


def _redacted_or_none(value: str, blocklist: Sequence[str]) -> str | None:
    try:
        return redact_text(value, blocklist=blocklist).text
    except RedactionError:
        return None  # fail closed: a value that cannot be redacted is not sent


def _with_redacted_metadata(doc: Document, blocklist: Sequence[str]) -> Document:
    """`doc` as prompts and candidates see it: its project and each participant passed
    through `redact_text`, and a value whose redaction fails dropped (R42).

    The link is left alone: it is local data, stored as the candidate's source, and the
    extract prompt sends only its document key.
    """
    project = None if doc.project is None else _redacted_or_none(doc.project, blocklist)
    participants = [
        kept
        for name in doc.participants
        if (kept := _redacted_or_none(name, blocklist)) is not None
    ]
    return doc.model_copy(update={"project": project, "participants": participants})


def build_candidate(
    extracted: ExtractedItem,
    *,
    doc: Document,
    scope: Scope,
    author: Author,
    flags: Sequence[str],
) -> Item:
    """An unapproved candidate for one extracted item, sourced to the document it came from.

    A date the item states becomes midnight UTC that day, marked explicit; without one the
    item is valid from when the document was captured.
    """
    if extracted.valid_from is None:
        valid_from, explicit = doc.captured_at, False
    else:
        valid_from, explicit = datetime.combine(extracted.valid_from, time.min, tzinfo=UTC), True
    source = Source(
        type=SESSION_SOURCE if doc.kind in ("session_facets", "session_native") else MEMORY_SOURCE,
        link=doc.link,
        excerpt=extracted.excerpt,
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
    `now` is not used in M2a.
    """
    for role in _STOPPING_ROLES:
        if roles.budgets[role].exhausted:
            raise BudgetExhausted(role)
    doc = _with_redacted_metadata(doc, config.blocklist)
    key = document_key(doc.link)
    text = clean_text(doc.text)
    truncated = len(text) > config.max_document_chars
    if truncated:
        text = text[: cut_point(text, config.max_document_chars)]
        log(f"truncated {key} to {len(text)} characters")

    redactions: Counter[str] = Counter()
    dropped = flagged = 0
    failures: list[ExtractionFailure] = []
    extracted: list[ExtractedItem] = []
    suspect: list[bool] = []  # parallel to `extracted`: was the item's chunk flagged?
    for raw in chunk_text(text, max_chars=config.chunk_chars):
        try:
            redaction = redact_text(raw.text, blocklist=config.blocklist)
        except RedactionError:
            dropped += 1
            log(f"dropped chunk {raw.index} of {key}: redaction failed")
            continue
        redactions.update(redaction.counts)
        chunk = Chunk(index=raw.index, text=redaction.text)
        verdict = screen_chunk(chunk.text, completer=roles.screen, budget=roles.budgets["screen"])
        if verdict.flagged:
            flagged += 1
        outcome = extract_chunk(
            doc, chunk, completer=roles.extract, budget=roles.budgets["extract"]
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
        if _only_masks(item.claim):
            skipped += 1
            continue
        flags: list[str] = []
        if injection_suspect:
            flags.append(INJECTION_SUSPECT)
        if item.confidence < config.low_confidence:
            flags.append(LOW_CONFIDENCE)
        if not redacted.verified:
            flags.append(REDACTION_UNVERIFIED)
        candidates.append(build_candidate(item, doc=doc, scope=scope, author=author, flags=flags))

    return DocumentResult(
        link=doc.link,
        candidates=candidates,
        failures=failures,
        dropped_chunks=dropped,
        flagged_chunks=flagged,
        redactions=dict(redactions),
        redaction_verified=redacted.verified,
        truncated=truncated,
        skipped_empty=skipped,
    )
