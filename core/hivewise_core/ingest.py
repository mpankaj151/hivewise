"""The ingest write path for approved candidates.

M2a runs the spec's tombstone check, the exact-duplicate merge (step 3) and the write
(step 8). Shortlist, classification, actions and open-question matching (steps 4 to 7)
arrive in M2b.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum

from pydantic import BaseModel

from hivewise_core.errors import CandidateError
from hivewise_core.records import author_keys, keyed_hash
from hivewise_core.schema import Item, Status
from hivewise_core.store import InsertOutcome, Store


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


def write_approved(store: Store, items: Sequence[Item], *, actor: str) -> list[WriteResult]:
    """Write approved candidates in order: block tombstoned claims, merge exact duplicates.

    Every item is checked before the store is touched. A blocked or merged candidate is
    discarded, and so is one that insert rejects: a rejection is final, so the candidate never
    shows as pending write. A failure while writing one item propagates and leaves it, and
    every item after it, approved but unwritten, to be retried.
    """
    for item in items:
        if item.status != Status.CANDIDATE or item.core.approval is None:
            raise CandidateError(f"write_approved takes approved candidates; {item.core.id} is not")
    return [_write_one(store, item, actor=actor) for item in items]


def _write_one(store: Store, item: Item, *, actor: str) -> WriteResult:
    item_id = item.core.id
    if tombstoned(store, item):
        store.discard_candidate(item_id, actor=actor)
        return WriteResult(id=item_id, outcome=WriteOutcome.BLOCKED, reason="tombstone")
    duplicates = [
        found
        for found in store.find_by_content_hash(item.content_hash, str(item.core.scope))
        if found.core.id != item_id
    ]
    if duplicates:
        target = duplicates[0]
        author = item.core.author
        corroborator = (
            author.person_id if author.person_id != target.core.author.person_id else None
        )
        store.merge(
            target.core.id,
            item_id,
            item.core.sources,
            corroborator,
            author=author,
            content_hash=item.content_hash,
            actor=actor,
        )
        store.discard_candidate(item_id, actor=actor)
        return WriteResult(id=item_id, outcome=WriteOutcome.MERGED, target_id=target.core.id)
    [result] = store.insert([item.model_copy(update={"status": Status.ACTIVE})], actor=actor)
    outcome = _INSERT_OUTCOMES[result.outcome]
    if outcome == WriteOutcome.REJECTED:
        store.discard_candidate(item_id, actor=actor)
        return WriteResult(id=item_id, outcome=outcome, reason=result.reason)
    return WriteResult(id=item_id, outcome=outcome)
