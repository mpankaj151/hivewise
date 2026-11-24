"""The ingest write path for approved candidates.

`write_approved` is M2a's path: the spec's tombstone check, the exact-duplicate merge (step
3) and the write (step 8). `ingest` runs the spec's steps in order, for one `IngestContext`:

- The id pre-step. An id a non-candidate row already holds is a no-op when the signed fields
  match, else an `id_conflict` rejection; an id already recorded in an item's merged sources
  is a no-op naming that item, and its candidate row is discarded. No step below runs. Before
  either, an id not of `ITEM_ID_PATTERN`'s shape is an `id_shape` rejection, a question's too,
  audited naming no item.
- Step 1, verify and authorise. A member push (not `server_side`, and not a `kb_add`
  candidate) must be signed by an enrolled, unrevoked key whose person is the approver, and
  the signature must hold over the core. The approver must read the item's scope now, in the
  context's graph; the signed approved_at is never consulted. A `kb_add` candidate carries
  no signature: it is verified by its approval, whose approver must be a known person who
  reads the scope. So is a team source's candidate (`_verify_team_source`): its source must
  be opted in, in exactly the item's scope; its approver must be the source's owner or
  delegate and read the scope now; and the opt-in must still stand against the context's
  `[[sources]]` and `[models]`, checked before classify ever sees the text.
- Step 2, the tombstone check. A forget tombstone blocks the claim; a retraction tombstone
  only a copy whose every source was captured before it.
- Step 3, the exact-duplicate merge, always within the candidate's own scope. Every merge
  recomputes its target's trust (`compute_trust`), its new corroborator counted.
- Steps 4 to 6. It shortlists the candidate's live neighbours in its own scope and in every
  wider and narrower one (never an unrelated scope), in rank order, and asks the `classify`
  role how the candidate relates to each, one pair at a time.

A write in flight across an erasure (ruling R10-1): step 1 runs in the first batch only,
and the classify calls run before the later ones, so a person erased meanwhile would be
written back by them. Each batch that writes checks `_in_flight_problem` first: a member
push's signature again (a key the erasure deleted is `unknown_key`), an `erased_person`
author or approver, and `candidate_gone` for a candidate whose row was removed meanwhile
(an erasure by speaker name, an opt-out or a reviewer's discard). An open question's routed
expert who was erased is routed past, in the write batch.

A rejection (steps 1 and 2, the in-flight checks, and the pre-step's id conflict) is
audited as `reject_<reason>`, its candidate row is discarded, and it is reported in the
result. Every discard here, a merge's included, is of a candidate row only when there is
one: an item pushed to the server arrives without one.

A same-scope `duplicate` label is terminal: the candidate merges into that neighbour and is
discarded, and no later pair is classified. Otherwise the candidate is written once, with
the trust its first source's type gives it and the status its `supersedes` pairs give it,
and only a fresh write (WRITTEN) applies each pair. In the same scope:

- supersedes, a neighbour with the same or an earlier valid_from: the candidate supersedes
  it. The neighbour becomes superseded with valid_to the candidate's valid_from, leaves any
  open dispute it was in, its open `contested` notices are dismissed, and the candidate
  links `supersedes` to it.
- supersedes, a neighbour with a later valid_from: the neighbour supersedes the candidate.
  The candidate is written superseded with valid_to the earliest such valid_from, and the
  neighbour links `supersedes` to it. A candidate between two neighbours does both.
- contradicts: both items become disputed, in the open dispute either is in or in a new one
  for the topic owner (`open_or_join`); nothing is superseded, since a contradiction is
  recorded for the owner to rule on, never settled here. A candidate a `supersedes` pair
  wrote superseded opens none: a superseded item is never in a dispute.
- refines: the candidate links `refines` to the neighbour.
- different_context: the candidate links `related` to the neighbour.
- unrelated: nothing.

Across scopes only the narrower item of the pair changes, and each link it gets is stored on
it, pointing at the wider one, which every reader of the narrower one can read:

- duplicate: the narrower links `duplicate_of` to the wider, and both are kept; retrieval
  shows the wider one.
- refines: a narrower candidate links `refines` to the wider neighbour; a narrower
  neighbour links `refined_by` to the wider candidate.
- supersedes, the wider item strictly newer: the narrower is superseded and links
  `superseded_by` to the wider. A narrower candidate is written superseded, with valid_to
  the earliest such valid_from; a narrower neighbour gets valid_to the candidate's
  valid_from, leaves any open dispute it was in and has its open `contested` notices
  dismissed. A narrower neighbour never supersedes a wider candidate.
- supersedes with the narrower item newer or tied, and contradicts: the narrower gets the
  `wider_conflict` flag, and its author, when a reader of its scope, a `wider_conflict`
  notice asking for a wider-scoped copy, unless an undismissed one already waits. No dispute
  opens.
- different_context: the narrower links `related` to the wider.

Step 7 runs for a fresh write (WRITTEN) once its batch has committed
(`matching.match_deferring`): the item is proposed to each open question it answers in its
own or a narrower scope. A failure there, a spent classify budget included, is audited
`match_deferred` and the item stays written and reported `written`. A merge, block,
rejection or no-op runs no step 7, and an item written superseded answers nothing.

`recheck` re-runs steps 4 to 6 for an item that already has a row, when withdrawal restores
or unlinks it: the same shortlist and acts, except that a same-scope duplicate never merges
but links the later-ingested item `duplicate_of` the earlier one. An open question is
re-checked by `matching.resettle_question` instead, which settles its duplicate link and
its expert as step 7 does.

An approved `open_question` item is written by `_ingest_question`, which skips steps 3 to
6: a question is never merged, superseded or disputed, and never a neighbour. Step 1 checks
its approver (`_verify_question`): its asker, or, for a flagged one, its reviewer, else an
admin who is not its asker; either must read its scope. Step 2 is the tombstone check. In
step 7 it is compared with the open questions in its scope (`matching`): a duplicate links
`duplicate_of` to the earliest one and is not routed; any other is written with a fresh
question state and assigned to its expert, never its asker.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime

from hivewise_core.classify import ClassifyLabel, classify_pair
from hivewise_core.disputes import leave_open_disputes, open_or_join
from hivewise_core.errors import CandidateError, NotFound
from hivewise_core.ingest_context import (
    INGEST_READER,
    IngestContext,
    add_flag,
    audit,
    audit_skipped,
    dismiss_item_notices,
    erased_person,
    ingestion_order,
    is_kb_add,
    is_team_source,
    knowledge_holders,
    notify_wider_conflict,
    source_name,
    tombstoned,
)
from hivewise_core.ingest_context import WIDER_CONFLICT as WIDER_CONFLICT
from hivewise_core.ingest_context import WriteOutcome as WriteOutcome
from hivewise_core.ingest_context import WriteResult as WriteResult
from hivewise_core.keys import verify_core
from hivewise_core.matching import (
    assign_expert,
    find_duplicate_question,
    match_deferring,
    resettle_question,
    route_question,
)
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.records import NoticeKind
from hivewise_core.schema import (
    ITEM_ID_PATTERN,
    LIVE_STATUSES,
    Item,
    Kind,
    LinkType,
    QuestionState,
    Status,
    canonical_signed_json,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.sources import source_consent
from hivewise_core.store import InsertOutcome, Store
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY, base_trust, compute_trust

_INSERT_OUTCOMES = {
    InsertOutcome.CREATED: WriteOutcome.WRITTEN,
    InsertOutcome.PROMOTED: WriteOutcome.WRITTEN,
    InsertOutcome.NOOP: WriteOutcome.NOOP,
    InsertOutcome.REJECTED: WriteOutcome.REJECTED,
}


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
    return [
        _write_one(store, item, actor=actor, status=status, valid_to=valid_to, now=now)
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
    one store batch: the pre-step, step 1 and the settle (a rejection with its audit and
    discard, or an exact-duplicate merge with its discard), a classified duplicate's merge
    and discard, and the write with every pair's act (or, should the claim be tombstoned
    meanwhile, the rejection). A failure inside one rolls the whole group back, so a
    rejection's audit and its discard land together or not at all. `BudgetExhausted` from
    the classify role propagates, as does any other failure, and leaves the candidate in
    flight, and every one after it, approved but unwritten, to be retried; step 7 after a
    write is the exception, since the write has committed: its failure is audited
    `match_deferred` and never raised. Every audit event core appends is stamped
    `context.now()`.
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
    now: datetime | None = None,
    trust: float | None = None,
    authority: Mapping[str, float] = DEFAULT_SOURCE_AUTHORITY,
) -> WriteResult:
    """Settle the candidate, else insert it with `status`, `valid_to` and `trust` (the
    candidate's own when None); a merge recomputes its target's trust under `authority`.

    An insert rejection is final: insert audits it, and the candidate row, when there is one,
    is discarded.
    """
    settled = _settle(store, item, actor=actor, now=now, authority=authority)
    if settled is not None:
        return settled
    update: dict[str, object] = {"status": status, "valid_to": valid_to}
    if trust is not None:
        update["trust"] = trust
    written = item.model_copy(update=update)
    [result] = store.insert([written], actor=actor)
    outcome = _INSERT_OUTCOMES[result.outcome]
    if outcome == WriteOutcome.REJECTED:
        _discard_if_candidate(store, item.core.id, actor=actor)
        return WriteResult(id=item.core.id, outcome=outcome, reason=result.reason)
    return WriteResult(id=item.core.id, outcome=outcome)


def _settle(
    store: Store,
    item: Item,
    *,
    actor: str,
    now: datetime | None = None,
    authority: Mapping[str, float] = DEFAULT_SOURCE_AUTHORITY,
) -> WriteResult | None:
    """Block a tombstoned claim or merge an exact duplicate; None when neither applies.

    A tombstone match is an ingest rejection: audited `reject_tombstone` at `now`, then the
    candidate is discarded. A merge recomputes its target's trust under `authority`. It
    opens no batch, and neither does `_merge`: the caller decides the transaction.
    """
    if tombstoned(store, item):
        return _reject(store, item, WriteOutcome.BLOCKED, "tombstone", actor=actor, now=now)
    duplicates = [
        found
        for found in knowledge_holders(store, item.content_hash, str(item.core.scope))
        if found.core.id != item.core.id
    ]
    if duplicates:
        return _merge(store, item, duplicates[0], actor=actor, authority=authority)
    return None


def _merge(
    store: Store,
    item: Item,
    target: Item,
    *,
    actor: str,
    authority: Mapping[str, float] = DEFAULT_SOURCE_AUTHORITY,
) -> WriteResult:
    """Merge the candidate into `target` as a source, corroborating it, and discard its
    candidate row, when there is one (a pushed item has none on the server, so a second
    member's exact duplicate merges); then recompute the target's trust from its record, its
    new corroborator and its votes included, under `authority`.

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
    _discard_if_candidate(store, item.core.id, actor=actor)
    merged = store.get(target.core.id, INGEST_READER)
    if merged is None:
        raise NotFound(target.core.id)
    votes = store.list_votes(target.core.id)
    store.update_state(
        target.core.id, trust=compute_trust(merged, votes, authority=authority), actor=actor
    )
    return WriteResult(id=item.core.id, outcome=WriteOutcome.MERGED, target_id=target.core.id)


def _known(store: Store, item: Item, *, actor: str, now: datetime) -> WriteResult | None:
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
        return _reject(store, item, WriteOutcome.REJECTED, "id_conflict", actor=actor, now=now)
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
    if is_team_source(item):
        return _verify_team_source(store, item, context)
    if is_kb_add(item):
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


def _verify_team_source(store: Store, item: Item, context: IngestContext) -> str | None:
    """Step 1 for a team source's candidate: the reason it is rejected, or None.

    It carries no signature, whatever `context.server_side` is: its approval is its
    provenance. Its source must be opted in, in the item's scope; its approver must be the
    stored owner or delegate (a linked speaker is the author, never the reviewer) and read
    the scope now; and the opt-in must still stand against the context's `[[sources]]` and
    `[models]`. That last check runs here, before classify, so a void opt-in never sends the
    item's text to the classify role.
    """
    name = source_name(item)
    if item.core.approval is None or name is None:  # _verify_and_authorise checked both
        raise CandidateError(f"ingest takes approved candidates; {item.core.id} is not")
    approver, scope = item.core.approval.approver, str(item.core.scope)
    state = store.get_source_state(name)
    if state is None or state.opted_in_at is None:
        return "source_not_opted_in"
    if scope != state.scope:
        return "scope_not_configured"
    if approver not in (state.owner, state.delegate):
        return "approver_not_source_reviewer"
    if approver not in context.graph.readers_of(scope):
        return "approver_cannot_read_scope"
    consent = source_consent(
        store, name, configs=context.sources, models=context.models, graph=context.graph
    )
    return None if consent is None else "opt_in_not_current"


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


def _signed(item: Item, context: IngestContext) -> bool:
    """Whether step 1 checks the item's signature: a member push, not approved on the
    server, and neither a team source's nor a `kb_add` candidate."""
    return not (context.server_side or is_team_source(item) or is_kb_add(item))


def _queued(store: Store, item: Item) -> bool:
    """Whether the item's own row is a candidate now: a member push has none on the server."""
    row = store.get(item.core.id, INGEST_READER)
    return row is not None and row.status is Status.CANDIDATE


def _in_flight_problem(
    store: Store, item: Item, context: IngestContext, *, signed: bool, queued: bool
) -> str | None:
    """Why a write that passed step 1 must not land now, or None: checked first in each
    batch that writes, since an erasure may commit between step 1 and that batch.

    With `signed`, the signature again (`_signature_problem`): a key the erasure deleted is
    `unknown_key`. Then `erased_person`, when the item's author or its approver is erased.
    Then `candidate_gone`, when `queued` (the item's row was a candidate when the path's
    first batch read it) and the row is gone now: an erasure, an opt-out or a reviewer
    discarded it meanwhile. An unlinked author named by an erased person's speaker name
    carries no id to refuse, so only its gone row tells.
    """
    approval = item.core.approval
    approver = None if approval is None else approval.approver
    if signed and approver is not None:
        problem = _signature_problem(store, item, approver)
        if problem is not None:
            return problem
    if erased_person(store, item.core.author.person_id) or erased_person(store, approver):
        return "erased_person"
    if queued and store.get(item.core.id, INGEST_READER) is None:
        return "candidate_gone"
    return None


def _reject(
    store: Store,
    item: Item,
    outcome: WriteOutcome,
    reason: str,
    *,
    actor: str,
    now: datetime | None,
) -> WriteResult:
    """Reject the item: audit `reject_<reason>` at `now` (the current time when None), then
    discard its candidate row, when there is one (`_discard_if_candidate`).

    It opens no batch: inside the caller's, the audit and the discard land together or not
    at all.
    """
    when = datetime.now(UTC) if now is None else now
    audit(store, action=f"reject_{reason}", item_id=item.core.id, actor=actor, now=when)
    _discard_if_candidate(store, item.core.id, actor=actor)
    return WriteResult(id=item.core.id, outcome=outcome, reason=reason)


def _discard_if_candidate(store: Store, item_id: str, *, actor: str) -> None:
    """Discard the id's row only when it is a candidate: an item pushed without
    `put_candidate` has no row, and an id conflict's row is no candidate. It opens no
    batch."""
    row = store.get(item_id, INGEST_READER)
    if row is not None and row.status is Status.CANDIDATE:
        store.discard_candidate(item_id, actor=actor)


def _verify_question(item: Item, context: IngestContext) -> str | None:
    """Step 1 for an open question: the reason it is rejected, or None when it passes.

    No signature is checked: a question is approved on the server, or by the solo person.
    The approver must read its scope now. A flagged question's approver must be its
    reviewer, or, when it has none, an admin who is not its asker; any other question's
    must be its asker.
    """
    core = item.core
    if core.approval is None or core.question is None:  # refused before anything was written
        raise CandidateError(f"ingest takes approved questions; {core.id} is not")
    approver, asker = core.approval.approver, core.question.asked_by
    if approver not in context.graph.readers_of(str(core.scope)):
        return "approver_cannot_read_scope"
    if INJECTION_SUSPECT in item.flags:
        reviewer = None if item.question_state is None else item.question_state.assigned_expert
        if reviewer is not None:
            return None if approver == reviewer else "approver_not_reviewer"
        admin = context.graph.is_admin(approver) and approver != asker
        return None if admin else "approver_not_reviewer"
    return None if approver == asker else "approver_not_asker"


def _ingest_question(
    store: Store, item: Item, *, actor: str, context: IngestContext
) -> WriteResult:
    """Write an approved open question: the id pre-step, step 1, step 2, then step 7's
    duplicate check and routing; steps 3 to 6 never run.

    The duplicate check and routing run between two batches, so no classify call runs
    under the write lock; the tombstone check runs again in the write batch, since a forget
    may land meanwhile, and so does `_in_flight_problem`, since an erasure may. A duplicate
    links `duplicate_of` to the earliest question it repeats and is not routed; any other is
    assigned to its routed expert, each skipped expert audited. An expert erased since the
    routing is routed past, in the write batch, in the graph without them, until the expert
    is no one erased (each pass removes one person, so it ends); the question goes to that
    expert, who may be None, and waits for `reroute_open_questions`. `BudgetExhausted`
    propagates with nothing written.
    """
    with store.batch():
        now = context.now()
        queued = _queued(store, item)
        settled = _known(store, item, actor=actor, now=now)
        if settled is None:
            reason = _verify_question(item, context)
            if reason is None:
                reason = _in_flight_problem(store, item, context, signed=False, queued=queued)
            if reason is not None:
                settled = _reject(store, item, WriteOutcome.REJECTED, reason, actor=actor, now=now)
            elif tombstoned(store, item):
                settled = _reject(
                    store, item, WriteOutcome.BLOCKED, "tombstone", actor=actor, now=now
                )
    if settled is not None:
        return settled
    earlier = find_duplicate_question(store, item, context=context)
    routing = None if earlier is not None else route_question(store, item, context=context)
    with store.batch():
        now = context.now()
        problem = _in_flight_problem(store, item, context, signed=False, queued=queued)
        if problem is not None:
            return _reject(store, item, WriteOutcome.REJECTED, problem, actor=actor, now=now)
        if tombstoned(store, item):
            return _reject(store, item, WriteOutcome.BLOCKED, "tombstone", actor=actor, now=now)
        written = item.model_copy(
            update={
                "status": Status.ACTIVE,
                "trust": base_trust(item, context.source_authority),
                "question_state": QuestionState(),
            }
        )
        [inserted] = store.insert([written], actor=actor)
        outcome = _INSERT_OUTCOMES[inserted.outcome]
        if outcome is WriteOutcome.REJECTED:
            _discard_if_candidate(store, item.core.id, actor=actor)
            return WriteResult(id=item.core.id, outcome=outcome, reason=inserted.reason)
        if outcome is not WriteOutcome.WRITTEN:
            return WriteResult(id=item.core.id, outcome=outcome)
        if earlier is not None:
            store.link(item.core.id, LinkType.DUPLICATE_OF, earlier.core.id, actor=actor)
        elif routing is not None:  # always, when there is no duplicate
            routed = context
            while routing.owner is not None and erased_person(store, routing.owner):
                routed = dataclasses.replace(routed, graph=routed.graph.without(routing.owner))
                routing = route_question(store, item, context=routed)
            audit_skipped(store, routing, context=context, actor=actor)
            assign_expert(store, written, routing.owner, context=routed, actor=actor)
    target = None if earlier is None else earlier.core.id
    return WriteResult(id=item.core.id, outcome=WriteOutcome.WRITTEN, target_id=target)


def _ingest_one(store: Store, item: Item, *, actor: str, context: IngestContext) -> WriteResult:
    if re.fullmatch(ITEM_ID_PATTERN, item.core.id) is None:
        # Before the open_question dispatch, so a question is checked too. The audit row names
        # no item, as the push route's does.
        with store.batch():
            audit(store, action="reject_id_shape", item_id=None, actor=actor, now=context.now())
            _discard_if_candidate(store, item.core.id, actor=actor)
        return WriteResult(id=item.core.id, outcome=WriteOutcome.REJECTED, reason="id_shape")
    if item.core.kind is Kind.OPEN_QUESTION:
        return _ingest_question(store, item, actor=actor, context=context)
    # Each write group is one batch. The shortlist and classify calls run between them, outside
    # any batch, so a model call never runs under the write lock; each later batch checks
    # `_in_flight_problem` first, since an erasure may commit between them.
    signed = _signed(item, context)
    with store.batch():
        now = context.now()
        queued = _queued(store, item)
        settled = _known(store, item, actor=actor, now=now)
        if settled is None:
            reason = _verify_and_authorise(store, item, context)
            if reason is None:
                reason = _in_flight_problem(store, item, context, signed=signed, queued=queued)
            if reason is not None:
                settled = _reject(store, item, WriteOutcome.REJECTED, reason, actor=actor, now=now)
            else:
                settled = _settle(
                    store, item, actor=actor, now=now, authority=context.source_authority
                )
    if settled is not None:
        return settled
    pairs: list[tuple[Item, ClassifyLabel]] = []
    for neighbour, label in _classified(store, item, context):
        if label is ClassifyLabel.DUPLICATE and _same_scope(item, neighbour):
            with store.batch():
                problem = _in_flight_problem(store, item, context, signed=signed, queued=queued)
                if problem is not None:
                    return _reject(
                        store, item, WriteOutcome.REJECTED, problem, actor=actor, now=context.now()
                    )
                return _merge(
                    store, item, neighbour, actor=actor, authority=context.source_authority
                )
        pairs.append((neighbour, label))
    newer = _superseding(item, pairs, context.graph)
    trust = base_trust(item, context.source_authority)
    with store.batch():
        # _write_one settles again, so a claim forgotten or written elsewhere while the pairs
        # were classified is still caught.
        now = context.now()
        problem = _in_flight_problem(store, item, context, signed=signed, queued=queued)
        if problem is not None:
            return _reject(store, item, WriteOutcome.REJECTED, problem, actor=actor, now=now)
        if newer:
            ends = min(neighbour.core.valid_from for neighbour in newer)
            result = _write_one(
                store,
                item,
                actor=actor,
                status=Status.SUPERSEDED,
                valid_to=ends,
                now=now,
                trust=trust,
                authority=context.source_authority,
            )
        else:
            result = _write_one(
                store, item, actor=actor, now=now, trust=trust, authority=context.source_authority
            )
        if result.outcome == WriteOutcome.WRITTEN:
            for neighbour, label in pairs:
                if _same_scope(item, neighbour):
                    _act(
                        store,
                        item,
                        neighbour,
                        label,
                        actor=actor,
                        context=context,
                        superseded=bool(newer),
                    )
                else:
                    _act_across_scopes(store, item, neighbour, label, actor=actor, context=context)
    if result.outcome == WriteOutcome.WRITTEN:
        # Step 7, after the write has committed: a failure there is audited, never raised.
        match_deferring(store, item.core.id, context=context, actor=actor)
    return result


def recheck(store: Store, item: Item, *, context: IngestContext, actor: str) -> None:
    """Re-run steps 4 to 6 for an item that already has a row (spec Ingest > Re-check).

    The shortlist and the acts are `ingest`'s, with the item as the candidate, except that
    a same-scope duplicate never merges: the item ingested later (ties by id) links
    `duplicate_of` to the earlier one, and every other pair is still classified. A newer
    neighbour that supersedes the item supersedes it here, as a late-arriving older
    candidate is written superseded: valid_to the earliest such valid_from, out of any open
    dispute, its open `contested` notices dismissed, and the link its pair's scopes call
    for; its `contradicts` pairs then open no dispute. The shortlist and classify calls run
    first, outside any batch; the acts then run in one batch this opens, so it is never
    called inside one. `BudgetExhausted` and any other failure propagate before that batch
    writes anything, or roll it back.

    An open question has no neighbours: it is handed to `resettle_question`, which settles
    its duplicate link and its expert, and nothing else runs for it.
    """
    if item.core.kind is Kind.OPEN_QUESTION:
        resettle_question(store, item, context=context, actor=actor)
        return
    pairs = list(_classified(store, item, context))
    newer = _superseding(item, pairs, context.graph)
    with store.batch():
        if newer:
            ends = min(neighbour.core.valid_from for neighbour in newer)
            _supersede(store, item.core.id, valid_to=ends, context=context, actor=actor)
        for neighbour, label in pairs:
            if not _same_scope(item, neighbour):
                _act_across_scopes(store, item, neighbour, label, actor=actor, context=context)
            elif label is ClassifyLabel.DUPLICATE:
                later, earlier = sorted((item, neighbour), key=ingestion_order, reverse=True)
                store.link(later.core.id, LinkType.DUPLICATE_OF, earlier.core.id, actor=actor)
            else:
                _act(
                    store,
                    item,
                    neighbour,
                    label,
                    actor=actor,
                    context=context,
                    superseded=bool(newer),
                )


def _classified(
    store: Store, item: Item, context: IngestContext
) -> Iterator[tuple[Item, ClassifyLabel]]:
    """Each live neighbour on the item's shortlist, in rank order, with the label the
    classify role gives the pair, one call per pair as it is asked for.

    The shortlist covers the item's own scope and every wider and narrower one, never an
    unrelated scope.
    """
    scopes = context.graph.related(str(item.core.scope))
    for hit in store.neighbours(item, context.shortlist_k, scopes):
        if hit.item.status in LIVE_STATUSES:
            yield hit.item, classify_pair(item, hit.item, role=context.classifier)


def _superseding(
    item: Item, pairs: Sequence[tuple[Item, ClassifyLabel]], graph: ScopeGraph
) -> list[Item]:
    """The neighbours that supersede the item: labelled `supersedes`, and newer.

    Only a neighbour in the item's own scope or a wider one can: a wider item is never
    superseded by a narrower neighbour.
    """
    return [
        neighbour
        for neighbour, label in pairs
        if label is ClassifyLabel.SUPERSEDES
        and _newer(neighbour, item)
        and (_same_scope(item, neighbour) or _narrower(item, neighbour, graph) is item)
    ]


def _supersede(
    store: Store, item_id: str, *, valid_to: datetime, context: IngestContext, actor: str
) -> None:
    """Make a stored item superseded, ending at `valid_to`: it leaves any open dispute it was
    in, and its open `contested` notices are dismissed, since a superseded item is no longer
    its owner's to confirm."""
    store.update_state(
        item_id,
        status=Status.SUPERSEDED,
        valid_to=valid_to,
        audit_action="supersede",
        actor=actor,
    )
    leave_open_disputes(store, item_id, context=context, actor=actor)
    dismiss_item_notices(store, item_id, NoticeKind.CONTESTED, now=context.now(), actor=actor)


def _newer(neighbour: Item, candidate: Item) -> bool:
    """Whether the neighbour starts later; on a tie the candidate counts as the newer."""
    return neighbour.core.valid_from > candidate.core.valid_from


def _same_scope(candidate: Item, neighbour: Item) -> bool:
    return candidate.core.scope == neighbour.core.scope


def _narrower(candidate: Item, neighbour: Item, graph: ScopeGraph) -> Item:
    """The narrower item of a pair in two related scopes: the candidate when the neighbour's
    scope is wider than its own, else the neighbour."""
    if graph.is_wider(str(neighbour.core.scope), str(candidate.core.scope)):
        return candidate
    return neighbour


def _act(
    store: Store,
    candidate: Item,
    neighbour: Item,
    label: ClassifyLabel,
    *,
    actor: str,
    context: IngestContext,
    superseded: bool,
) -> None:
    """Apply one same-scope pair's link or state change to a freshly written candidate;
    `superseded` says the candidate was written superseded."""
    cand_id, other_id = candidate.core.id, neighbour.core.id
    match label:
        case ClassifyLabel.SUPERSEDES if _newer(neighbour, candidate):
            store.link(other_id, LinkType.SUPERSEDES, cand_id, actor=actor)
        case ClassifyLabel.SUPERSEDES:
            _supersede(
                store, other_id, valid_to=candidate.core.valid_from, context=context, actor=actor
            )
            store.link(cand_id, LinkType.SUPERSEDES, other_id, actor=actor)
        case ClassifyLabel.CONTRADICTS if not superseded:
            open_or_join(store, candidate, neighbour, context=context, actor=actor)
        case ClassifyLabel.REFINES:
            store.link(cand_id, LinkType.REFINES, other_id, actor=actor)
        case ClassifyLabel.DIFFERENT_CONTEXT:
            store.link(cand_id, LinkType.RELATED, other_id, actor=actor)
        case _:  # unrelated, or contradicts by a superseded candidate; a duplicate never gets here
            pass


def _act_across_scopes(
    store: Store,
    candidate: Item,
    neighbour: Item,
    label: ClassifyLabel,
    *,
    actor: str,
    context: IngestContext,
) -> None:
    """Apply one cross-scope pair to a freshly written candidate.

    Only the narrower item of the pair changes, and each link it gets is stored on it,
    pointing at the wider one; nothing is written to the wider item.
    """
    narrower = _narrower(candidate, neighbour, context.graph)
    wider = neighbour if narrower is candidate else candidate
    low, high = narrower.core.id, wider.core.id
    match label:
        case ClassifyLabel.DUPLICATE:
            store.link(low, LinkType.DUPLICATE_OF, high, actor=actor)
        case ClassifyLabel.REFINES if narrower is candidate:
            store.link(low, LinkType.REFINES, high, actor=actor)
        case ClassifyLabel.REFINES:  # the wider candidate refines the narrower neighbour
            store.link(low, LinkType.REFINED_BY, high, actor=actor)
        case ClassifyLabel.SUPERSEDES if wider.core.valid_from > narrower.core.valid_from:
            # A narrower candidate was written superseded already, with its valid_to.
            if narrower is neighbour:
                _supersede(
                    store, low, valid_to=candidate.core.valid_from, context=context, actor=actor
                )
            store.link(low, LinkType.SUPERSEDED_BY, high, actor=actor)
        case ClassifyLabel.SUPERSEDES | ClassifyLabel.CONTRADICTS:
            # The narrower item is newer or tied, or states another fact: it is flagged and
            # its author asked for a wider-scoped copy. No dispute opens across scopes.
            add_flag(store, low, WIDER_CONFLICT, actor=actor)
            notify_wider_conflict(store, narrower, context=context, actor=actor)
        case ClassifyLabel.DIFFERENT_CONTEXT:
            store.link(low, LinkType.RELATED, high, actor=actor)
        case _:  # unrelated
            pass
