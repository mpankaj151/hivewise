"""The ingest write path for approved candidates.

`write_approved` is M2a's path: the spec's tombstone check, the exact-duplicate merge (step
3) and the write (step 8). `ingest` runs the spec's steps in order, for one `IngestContext`:

- The id pre-step. An id a non-candidate row already holds is a no-op when the signed fields
  match, else an `id_conflict` rejection; an id already recorded in an item's merged sources
  is a no-op naming that item, and its candidate row is discarded. No step below runs.
- Step 1, verify and authorise. A member push (not `server_side`, and not a `kb_add`
  candidate) must be signed by an enrolled, unrevoked key whose person is the approver, and
  the signature must hold over the core. The approver must read the item's scope now, in the
  context's graph; the signed approved_at is never consulted. A `kb_add` candidate carries
  no signature: it is verified by its approval, whose approver must be a known person who
  reads the scope.
- Step 2, the tombstone check. A forget tombstone blocks the claim; a retraction tombstone
  only a copy whose every source was captured before it.
- Step 3, the exact-duplicate merge, then the classified middle (steps 4 to 6), within the
  candidate's own scope. It shortlists the candidate's live neighbours in rank order and asks
  the `classify` role how the candidate relates to each, one pair at a time.

A rejection (steps 1 and 2, and the pre-step's id conflict) is audited as
`reject_<reason>`, its candidate row is discarded, and it is reported in the result.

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
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel

from hivewise_core.classify import ClassifyLabel, classify_pair
from hivewise_core.errors import CandidateError, NotFound
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ADD_HARVESTER_ID,
    IngestContext,
    audit,
    tombstoned,
)
from hivewise_core.keys import verify_core
from hivewise_core.schema import (
    LIVE_STATUSES,
    Item,
    Kind,
    LinkType,
    Status,
    canonical_signed_json,
)
from hivewise_core.store import InsertOutcome, Store

DISAGREEMENT = "disagreement"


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


@dataclass(frozen=True)
class _Rejection:
    """A rejection decided but not yet written. `_finish` writes it, outside any batch."""

    outcome: WriteOutcome  # REJECTED, or BLOCKED for a tombstone match
    reason: str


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
    now: datetime | None = None,
) -> list[WriteResult]:
    """Write approved candidates in order: block tombstoned claims, merge exact duplicates.

    Every item is checked before the store is touched. A blocked or merged candidate is
    discarded, and so is one that insert rejects: a rejection is final, so the candidate never
    shows as pending write. A tombstone block is audited `reject_tombstone` at `now` (the
    current time by default). A created item gets `status` and `valid_to`. A failure while
    writing one item propagates and leaves it, and every item after it, approved but
    unwritten, to be retried. It runs no step-1 check and opens no batch (only tests call it
    since M2b).
    """
    _require_approved(items, "write_approved")
    when = datetime.now(UTC) if now is None else now
    return [
        _finish(
            store,
            item,
            _write_one(store, item, actor=actor, status=status, valid_to=valid_to),
            actor=actor,
            now=when,
        )
        for item in items
    ]


def ingest(
    store: Store,
    items: Sequence[Item],
    *,
    actor: str,
    context: IngestContext,
) -> list[WriteResult]:
    """Ingest approved candidates in order; see the module docstring.

    Every item is checked before the store is touched, and a rejected, blocked or
    exact-duplicate candidate is settled before any pair is classified. Each write group is
    one store batch: the pre-step, step 1 and the settle (an exact-duplicate merge, with its
    discard), a classified duplicate's merge and discard, and the write with every pair's
    act. A failure inside one rolls the whole group back. A rejection is decided inside its
    group's batch and written after the batch closes, since a batch rolls back its audit rows:
    outside any batch no rollback takes back a rejection's audit or its discard.
    `BudgetExhausted` from the classify role propagates, as does any other failure, and
    leaves the candidate in flight, and every one after it, approved but unwritten, to be
    retried. Every audit event core appends is stamped `context.now()`.
    """
    _require_approved(items, "ingest")
    return [_ingest_one(store, item, actor=actor, context=context) for item in items]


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
) -> WriteResult | _Rejection:
    """Settle the candidate, else insert it with `status` and `valid_to`.

    A tombstone block comes back as a `_Rejection` for the caller to write with `_finish`. An
    insert rejection is final here: insert audits it, and the candidate is discarded.
    """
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


def _settle(store: Store, item: Item, *, actor: str) -> WriteResult | _Rejection | None:
    """Find a tombstone block or merge an exact duplicate; None when neither applies.

    A block is returned undone, as a `_Rejection`, so its audit and discard are written
    outside the caller's batch. It opens no batch, and neither does `_merge`: the caller
    decides the transaction.
    """
    if tombstoned(store, item):
        return _Rejection(WriteOutcome.BLOCKED, "tombstone")
    duplicates = [
        found
        for found in store.find_by_content_hash(item.content_hash, str(item.core.scope))
        if found.core.id != item.core.id
    ]
    if duplicates:
        return _merge(store, item, duplicates[0], actor=actor)
    return None


def _merge(store: Store, item: Item, target: Item, *, actor: str) -> WriteResult:
    """Merge the candidate into `target` as a source, corroborating it, and discard it.

    A signed item's merged entry and corroboration record its key.
    """
    author = item.core.author
    corroborator = author.person_id if author.person_id != target.core.author.person_id else None
    store.merge(
        target.core.id,
        item.core.id,
        item.core.sources,
        corroborator,
        author=author,
        content_hash=item.content_hash,
        signer_key_id=item.signer_key_id,
        actor=actor,
    )
    store.discard_candidate(item.core.id, actor=actor)
    return WriteResult(id=item.core.id, outcome=WriteOutcome.MERGED, target_id=target.core.id)


def _known(store: Store, item: Item, *, actor: str) -> WriteResult | _Rejection | None:
    """The spec's id pre-step; None when the id is new and every step runs.

    An id a non-candidate row holds is a no-op when the signed fields match, else an
    `id_conflict` rejection (nothing to discard: the row is no candidate). An id recorded in
    an item's merged sources is a no-op naming that item, and its candidate row, when there
    is one, is discarded.
    """
    row = store.get(item.core.id, INGEST_READER)
    if row is not None and row.status is not Status.CANDIDATE:
        if canonical_signed_json(row.core) == canonical_signed_json(item.core):
            return WriteResult(id=item.core.id, outcome=WriteOutcome.NOOP)
        return _Rejection(WriteOutcome.REJECTED, "id_conflict")
    merged = store.merged_entry(item.core.id)
    if merged is None:
        return None
    if row is not None:
        store.discard_candidate(item.core.id, actor=actor)
    return WriteResult(id=item.core.id, outcome=WriteOutcome.NOOP, target_id=merged[0])


def _verify_and_authorise(store: Store, item: Item, context: IngestContext) -> str | None:
    """Step 1: the reason the item is rejected, or None when it passes."""
    core = item.core
    if core.approval is None:  # _require_approved refused it before anything was written
        raise CandidateError(f"ingest takes approved candidates; {core.id} is not")
    approver, scope = core.approval.approver, str(core.scope)
    if core.author.harvester_id == KB_ADD_HARVESTER_ID:
        # Verified by its approval: the approver is a known person who reads the scope now.
        # can_read alone would pass an unknown approver in their own person scope.
        known = approver in context.graph.readers_of(scope)
        return None if known else "approver_cannot_read_scope"
    if not context.server_side:
        problem = _signature_problem(store, item, approver)
        if problem is not None:
            return problem
    # Read now, in the context's graph; the signed approved_at could be backdated.
    return None if context.graph.can_read(approver, scope) else "approver_cannot_read_scope"


def _signature_problem(store: Store, item: Item, approver: str) -> str | None:
    """Why a member push's signature fails, or None when an enrolled, unrevoked key of the
    approver signed its core."""
    if item.signature is None or item.signer_key_id is None:
        return "unsigned"
    key = store.get_key(item.signer_key_id)
    if key is None:
        return "unknown_key"
    if key.revoked_at is not None:
        return "revoked_key"
    if key.person_id != approver:
        return "approver_not_key_person"
    if not verify_core(item.core, item.signature, key.public_key):
        return "bad_signature"
    return None


def _finish(
    store: Store, item: Item, result: WriteResult | _Rejection, *, actor: str, now: datetime
) -> WriteResult:
    """The item's result, after writing a decided rejection; called outside any batch.

    A rejection is audited `reject_<reason>` at `now`, then its candidate row, when there is
    one, is discarded: an item pushed without `put_candidate` has none, and an id conflict's
    row is no candidate. Any other result is returned as it is.
    """
    if isinstance(result, WriteResult):
        return result
    audit(store, action=f"reject_{result.reason}", item_id=item.core.id, actor=actor, now=now)
    row = store.get(item.core.id, INGEST_READER)
    if row is not None and row.status is Status.CANDIDATE:
        store.discard_candidate(item.core.id, actor=actor)
    return WriteResult(id=item.core.id, outcome=result.outcome, reason=result.reason)


def _ingest_one(store: Store, item: Item, *, actor: str, context: IngestContext) -> WriteResult:
    # Each write group is one batch. The shortlist and classify calls run between them, outside
    # any batch, so a model call never runs under the write lock. A rejection is decided in a
    # batch and written by _finish after it closes, so no rollback takes it back.
    with store.batch():
        settled = _known(store, item, actor=actor)
        if settled is None:
            reason = _verify_and_authorise(store, item, context)
            settled = (
                _settle(store, item, actor=actor)
                if reason is None
                else _Rejection(WriteOutcome.REJECTED, reason)
            )
    if settled is not None:
        return _finish(store, item, settled, actor=actor, now=context.now())
    pairs: list[tuple[Item, ClassifyLabel]] = []
    for hit in store.neighbours(item, context.shortlist_k, [str(item.core.scope)]):
        neighbour = hit.item
        if neighbour.status not in LIVE_STATUSES:
            continue
        label = classify_pair(item, neighbour, role=context.classifier)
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
    return _finish(store, item, result, actor=actor, now=context.now())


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
    item = store.get(item_id, INGEST_READER)
    if item is None:
        raise NotFound(item_id)
    if flag not in item.flags:
        store.update_state(item_id, flags=[*item.flags, flag], actor=actor)
