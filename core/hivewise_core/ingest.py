"""The ingest write path for approved candidates.

`write_approved` is M2a's path: the spec's tombstone check, the exact-duplicate merge (step
3) and the write (step 8). `ingest` adds the classified middle (steps 4 to 6), in solo mode
and within the candidate's own scope. It shortlists the candidate's live neighbours in rank
order and asks the `classify` role how the candidate relates to each, one pair at a time.

A `duplicate` label is terminal: the candidate merges into that neighbour and is discarded,
and no later pair is classified. Otherwise the candidate is written once, with the status
its `supersedes` pairs give it, and only a fresh write (WRITTEN) applies each pair:

- supersedes, a neighbour with the same or an earlier valid_from: the candidate supersedes
  it. The neighbour becomes superseded with valid_to the candidate's valid_from, and the
  candidate links `supersedes` to it.
- supersedes, a neighbour with a later valid_from: the neighbour supersedes the candidate.
  The candidate is written superseded with valid_to the earliest such valid_from, and the
  neighbour links `supersedes` to it. A candidate between two neighbours does both.
- contradicts: `related` links both ways and the `disagreement` flag on both; nothing is
  superseded, since a solo KB records a contradiction rather than settling it.
- refines: the candidate links `refines` to the neighbour.
- different_context: the candidate links `related` to the neighbour.
- unrelated: nothing.

Open-question matching (step 7) is deferred to M4 with `kb_ask`: no M2b path creates an
`open_question` item. A minimum similarity for the shortlist is deferred to M3's tuning on
the golden corpus, so M2b classifies up to `shortlist_k` pairs.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

from hivewise_core.classify import ClassifyLabel, ClassifyRole, classify_pair
from hivewise_core.errors import CandidateError, NotFound
from hivewise_core.records import author_keys, keyed_hash
from hivewise_core.schema import LIVE_STATUSES, Item, Kind, LinkType, Status
from hivewise_core.store import InsertOutcome, Reader, Store

DISAGREEMENT = "disagreement"

# Ingest reads back the items it acts on. It runs in solo mode, where reads are unrestricted.
_INGEST_READER = Reader(person_id="ingest", scopes=None)


class WriteOutcome(StrEnum):
    WRITTEN = "written"
    MERGED = "merged"
    BLOCKED = "blocked"
    REJECTED = "rejected"
    NOOP = "noop"


class WriteResult(BaseModel):
    id: str
    outcome: WriteOutcome
    target_id: str | None = None
    reason: str | None = None


_INSERT_OUTCOMES = {
    InsertOutcome.CREATED: WriteOutcome.WRITTEN,
    InsertOutcome.PROMOTED: WriteOutcome.WRITTEN,
    InsertOutcome.NOOP: WriteOutcome.NOOP,
    InsertOutcome.REJECTED: WriteOutcome.REJECTED,
}


def tombstoned(store: Store, item: Item) -> bool:
    """Whether a tombstone blocks this claim for this author, or for every author."""
    secret = store.get_meta().secret
    keys: list[str | None] = [*author_keys(item.core.author), None]
    return any(
        store.has_tombstone(keyed_hash(secret, item.content_hash, key)) is not None for key in keys
    )


def check_person_input(*, claim: str | None, kind: Kind | None) -> None:
    """Refuse a claim or kind a person may not give, before anything is written.

    An open_question item needs question fields that neither `kb add`, `kb_add` nor
    `kb review edit` collects.
    """
    if kind == Kind.OPEN_QUESTION:
        raise ValueError("open_question is not a kind a person can add")
    if claim is not None and not claim.strip():
        raise ValueError("claim must not be empty")


def write_approved(
    store: Store,
    items: Sequence[Item],
    *,
    actor: str,
    status: Status = Status.ACTIVE,
    valid_to: datetime | None = None,
) -> list[WriteResult]:
    """Write approved candidates in order: block tombstoned claims, merge exact duplicates.

    Every item is checked before the store is touched. A blocked or merged candidate is
    discarded, and so is one that insert rejects: a rejection is final, so the candidate never
    shows as pending write. A created item gets `status` and `valid_to`. A failure while
    writing one item propagates and leaves it, and every item after it, approved but
    unwritten, to be retried. It opens no batch (only tests call it since M2b).
    """
    _require_approved(items, "write_approved")
    return [
        _write_one(store, item, actor=actor, status=status, valid_to=valid_to) for item in items
    ]


def ingest(
    store: Store,
    items: Sequence[Item],
    *,
    actor: str,
    classifier: ClassifyRole,
    shortlist_k: int,
) -> list[WriteResult]:
    """Ingest approved candidates in order; see the module docstring.

    Every item is checked before the store is touched, and a blocked or exact-duplicate
    candidate is settled before any pair is classified. Each write group is one store batch:
    the settle (a tombstone block or an exact-duplicate merge, with its discard), a
    classified duplicate's merge and discard, and the write with every pair's act. A failure
    inside one rolls the whole group back. `BudgetExhausted` from the classify role
    propagates, as does any other failure, and leaves the candidate in flight, and every one
    after it, approved but unwritten, to be retried.
    """
    _require_approved(items, "ingest")
    return [
        _ingest_one(store, item, actor=actor, classifier=classifier, shortlist_k=shortlist_k)
        for item in items
    ]


def _require_approved(items: Sequence[Item], operation: str) -> None:
    for item in items:
        if item.status != Status.CANDIDATE or item.core.approval is None:
            raise CandidateError(f"{operation} takes approved candidates; {item.core.id} is not")


def _write_one(
    store: Store,
    item: Item,
    *,
    actor: str,
    status: Status = Status.ACTIVE,
    valid_to: datetime | None = None,
) -> WriteResult:
    settled = _settle(store, item, actor=actor)
    if settled is not None:
        return settled
    written = item.model_copy(update={"status": status, "valid_to": valid_to})
    [result] = store.insert([written], actor=actor)
    outcome = _INSERT_OUTCOMES[result.outcome]
    if outcome == WriteOutcome.REJECTED:
        store.discard_candidate(item.core.id, actor=actor)
        return WriteResult(id=item.core.id, outcome=outcome, reason=result.reason)
    return WriteResult(id=item.core.id, outcome=outcome)


def _settle(store: Store, item: Item, *, actor: str) -> WriteResult | None:
    """Block a tombstoned claim or merge an exact duplicate; None when neither applies.

    It opens no batch, and neither does `_merge`: the caller decides the transaction.
    """
    if tombstoned(store, item):
        store.discard_candidate(item.core.id, actor=actor)
        return WriteResult(id=item.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone")
    duplicates = [
        found
        for found in store.find_by_content_hash(item.content_hash, str(item.core.scope))
        if found.core.id != item.core.id
    ]
    if duplicates:
        return _merge(store, item, duplicates[0], actor=actor)
    return None


def _merge(store: Store, item: Item, target: Item, *, actor: str) -> WriteResult:
    """Merge the candidate into `target` as a source, corroborating it, and discard it."""
    author = item.core.author
    corroborator = author.person_id if author.person_id != target.core.author.person_id else None
    store.merge(
        target.core.id,
        item.core.id,
        item.core.sources,
        corroborator,
        author=author,
        content_hash=item.content_hash,
        actor=actor,
    )
    store.discard_candidate(item.core.id, actor=actor)
    return WriteResult(id=item.core.id, outcome=WriteOutcome.MERGED, target_id=target.core.id)


def _ingest_one(
    store: Store, item: Item, *, actor: str, classifier: ClassifyRole, shortlist_k: int
) -> WriteResult:
    # Each write group is one batch. The shortlist and classify calls run between them, outside
    # any batch, so a model call never runs under the write lock.
    with store.batch():
        settled = _settle(store, item, actor=actor)
    if settled is not None:
        return settled
    pairs: list[tuple[Item, ClassifyLabel]] = []
    for hit in store.neighbours(item, shortlist_k, [str(item.core.scope)]):
        neighbour = hit.item
        if neighbour.status not in LIVE_STATUSES:
            continue
        label = classify_pair(item, neighbour, role=classifier)
        if label is ClassifyLabel.DUPLICATE:
            with store.batch():
                return _merge(store, item, neighbour, actor=actor)
        pairs.append((neighbour, label))
    newer = [
        neighbour
        for neighbour, label in pairs
        if label is ClassifyLabel.SUPERSEDES and _newer(neighbour, item)
    ]
    with store.batch():
        # _write_one settles again, so a claim forgotten or written elsewhere while the pairs
        # were classified is still caught.
        if newer:
            ends = min(neighbour.core.valid_from for neighbour in newer)
            result = _write_one(store, item, actor=actor, status=Status.SUPERSEDED, valid_to=ends)
        else:
            result = _write_one(store, item, actor=actor)
        if result.outcome == WriteOutcome.WRITTEN:
            for neighbour, label in pairs:
                _act(store, item, neighbour, label, actor=actor)
    return result


def _newer(neighbour: Item, candidate: Item) -> bool:
    """Whether the neighbour starts later; on a tie the candidate counts as the newer."""
    return neighbour.core.valid_from > candidate.core.valid_from


def _act(
    store: Store, candidate: Item, neighbour: Item, label: ClassifyLabel, *, actor: str
) -> None:
    """Apply one pair's link or state change to a freshly written candidate."""
    cand_id, other_id = candidate.core.id, neighbour.core.id
    match label:
        case ClassifyLabel.SUPERSEDES if _newer(neighbour, candidate):
            store.link(other_id, LinkType.SUPERSEDES, cand_id, actor=actor)
        case ClassifyLabel.SUPERSEDES:
            store.update_state(
                other_id,
                status=Status.SUPERSEDED,
                valid_to=candidate.core.valid_from,
                audit_action="supersede",
                actor=actor,
            )
            store.link(cand_id, LinkType.SUPERSEDES, other_id, actor=actor)
        case ClassifyLabel.CONTRADICTS:
            store.link(cand_id, LinkType.RELATED, other_id, actor=actor)
            store.link(other_id, LinkType.RELATED, cand_id, actor=actor)
            _add_flag(store, cand_id, DISAGREEMENT, actor=actor)
            _add_flag(store, other_id, DISAGREEMENT, actor=actor)
        case ClassifyLabel.REFINES:
            store.link(cand_id, LinkType.REFINES, other_id, actor=actor)
        case ClassifyLabel.DIFFERENT_CONTEXT:
            store.link(cand_id, LinkType.RELATED, other_id, actor=actor)
        case _:  # unrelated; a duplicate never gets here
            pass


def _add_flag(store: Store, item_id: str, flag: str, *, actor: str) -> None:
    """Add `flag` to the item's current flags, keeping the rest; once only.

    `update_state(flags=...)` replaces the whole list, so the current one is read first.
    """
    item = store.get(item_id, _INGEST_READER)
    if item is None:
        raise NotFound(item_id)
    if flag not in item.flags:
        store.update_state(item_id, flags=[*item.flags, flag], actor=actor)
