"""The document pipeline: one connector `Document` in, flagged candidate `Item`s out.

`run_document` cleans the whole text with `clean_text`, keeps at most
`max_document_chars` of it, and cuts it into chunks. The cut falls back to a whitespace,
so it never leaves a word or a secret as a prefix that redaction no longer recognises.
Each chunk then goes through `redact_text`, `screen_chunk` and `extract_chunk`, in that
order, and one `model_redact` call covers every item extracted from the document.

Deterministic before model: a chunk reaches the `screen` and `extract` roles, and its
items the `redact` role, only as the text `redact_text` returned for it. A `RedactionError`
drops that chunk, which is counted and logged, and the rest of the document continues.

A screen or extract failure, including `BudgetExhausted`, propagates unchanged, so the
harvester stops the run without moving the cursor past the document. A redact failure
never does: `model_redact` gives back the items unverified, and every candidate of the
document is flagged `redaction_unverified`.

The `log` callable gets one line per event (a truncation or a dropped chunk), naming only
the document key, a chunk index and counts, never source text, a claim or a secret.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time

from pydantic import BaseModel

from hivewise_core.connectors import Document, document_key
from hivewise_core.errors import RedactionError
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.privacy.extract import ExtractedItem, ExtractionFailure, extract_chunk
from hivewise_core.privacy.filter import Chunk, chunk_text, clean_text
from hivewise_core.privacy.redact import redact_text
from hivewise_core.privacy.redact_model import model_redact
from hivewise_core.privacy.screen import screen_chunk
from hivewise_core.schema import Author, Item, Scope, SignedCore, Source, Status, new_item_id

INJECTION_SUSPECT = "injection_suspect"
LOW_CONFIDENCE = "low_confidence"
REDACTION_UNVERIFIED = "redaction_unverified"

_ROLES = frozenset({"extract", "redact", "screen"})
_MASK = re.compile(r"\[REDACTED:[a-z0-9-]+\]")
# Greedy, so the match ends just after the last whitespace character in its range.
_UP_TO_LAST_SPACE = re.compile(r".*\s", re.S)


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
    chunk_chars: int = 6000
    low_confidence: float = 0.5
    blocklist: list[str] = []
    max_document_chars: int = 200_000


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


def _truncate(text: str, limit: int) -> str:
    """The text before its last whitespace character at or before index `limit`.

    A hard cut at `limit` only when the kept range holds no whitespace at all.
    """
    up_to_space = _UP_TO_LAST_SPACE.match(text, 0, limit + 1)
    return text[:limit] if up_to_space is None else text[: up_to_space.end() - 1]


def _only_masks(claim: str) -> bool:
    """Whether nothing but whitespace is left once every `[REDACTED:<label>]` is removed."""
    return not _MASK.sub("", claim).strip()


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
        type="session" if doc.kind in ("session_facets", "session_native") else "memory",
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

    An item whose claim is nothing but masks once redacted carries no knowledge and is
    skipped, counted in `skipped_empty`. `now` is not used in M2a.
    """
    key = document_key(doc.link)
    text = clean_text(doc.text)
    truncated = len(text) > config.max_document_chars
    if truncated:
        text = _truncate(text, config.max_document_chars)
        log(f"truncated {key} to {config.max_document_chars} characters")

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
            failures.append(outcome)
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
