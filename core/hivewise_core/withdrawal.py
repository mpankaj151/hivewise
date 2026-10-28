"""Withdrawal, retraction, forget authority, co-contributor notices and dismissing a notice
(spec Withdrawal, Erasure, Status lifecycle).

An item is withdrawn when it is forgotten, retracted or held. One mechanism undoes its effects,
in two phases with a hard boundary between them:

- The write phase, `_withdraw_writes`: plain store calls and no model call, always inside its
  caller's one batch, with the caller's own change (a retraction, an erasure, a hold) as its
  `remove` step. It unlinks the item, takes it out of every open dispute, and restores each
  item it superseded that no other live item still supersedes. So the change is durable
  before anything is classified: an erasure never fails because the classify budget is spent.
- The re-check phase, `recheck_all`: after that batch commits and outside any batch, every
  other end of a removed link that is live is re-checked (`ingest.recheck`), each in a batch
  of its own. One that fails is deferred, audited `recheck_deferred`, and the rest go on;
  nothing queues it, so `kb harvest` or the next ingest of a neighbour reclassifies it.

`withdraw` runs both, opening the one batch itself, for `retract` and `forget_item`; callers
that need more in the write batch call `_withdraw_writes` inside their own and `recheck_all`
after it. Who may forget or retract is `can_erase`'s, never routing's. Co-contributors are
notified by notices built only from their own merged entries, and only those who read the
item. A notice is dismissed by its recipient, or by the solo person.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from pydantic import BaseModel

from hivewise_core.disputes import leave_open_disputes
from hivewise_core.errors import HivewiseError, NotAuthorised, NotFound, StoreError
from hivewise_core.feedback import contested_by_votes, set_contested
from hivewise_core.ingest import recheck
from hivewise_core.ingest_context import (
    INGEST_READER,
    IngestContext,
    audit,
    dismiss_item_notices,
    notice_for_source,
)
from hivewise_core.owners import OwnersFile
from hivewise_core.records import Notice, NoticeKind, TombstoneKind, author_keys, keyed_hash
from hivewise_core.schema import LIVE_STATUSES, Item, Source, Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import ErasureReport, Store, still_superseded, superseded_predecessors

_NOT_ON_THE_LIST = (
    "not the item's author, an eligible listed expert, the person in its person scope or an admin"
)
_NOT_FOR_EVERYONE = "only an eligible listed expert or an admin may forget for everyone"
_NOT_THE_RECIPIENT = "not the notice's recipient"


class WithdrawalReport(BaseModel):
    """What one withdrawal did.

    `unlinked` counts the links the write phase removed (none after a forget, whose store
    call drops them itself); `restored` the other ends that were superseded and are active or
    contested again; `rechecked` and `deferred` the re-checks that ran and those that raised;
    `notified` the co-contributors sent a notice, in write order.
    """

    item_id: str
    unlinked: int
    disputes_left: list[str]
    disputes_closed: list[str]
    restored: list[str]
    rechecked: list[str]
    deferred: list[str] = []
    notified: list[str]


def _row(store: Store, item_id: str) -> Item:
    """The item as core reads it, whatever its scope; NotFound when it has no row."""
    item = store.get(item_id, INGEST_READER)
    if item is None:
        raise NotFound(item_id)
    return item


def _status(store: Store, item_id: str) -> Status | None:
    """The item's status, or None when it has no row."""
    item = store.get(item_id, INGEST_READER)
    return None if item is None else item.status


def _withdraw_writes[T](
    store: Store,
    item_id: str,
    *,
    context: IngestContext,
    actor: str,
    remove: Callable[[], T],
) -> tuple[T, WithdrawalReport, list[str]]:
    """The write phase: `remove()`'s result, the report (`rechecked` and `notified` empty)
    and the ids to re-check, in id order.

    It never opens a batch and is always called inside its caller's. First it gathers the
    item's links both ways, each other end's status and the items it superseded
    (`superseded_predecessors`), then calls `remove()`, the caller's status change or
    deletion, whose result it never inspects. Then the spec's steps:

    1. Unlink: every link left to or from the item is removed (`store.forget` and
       `delete_item` drop a removed row's links themselves), and the item leaves every open
       dispute it was in (`leave_open_disputes`).
    2. Questions: reopening a question whose confirmed answer was the item, and taking it
       out of proposed answers, is M4's, with `kb_ask`; until then it does nothing.
    3. Restore: each item it superseded that is still superseded but that no live item
       supersedes any more (`still_superseded`) returns to active with valid_to cleared, or
       to contested when its votes meet the threshold (`set_contested`); one `remove()`
       already returned to active (`store.forget` does, without the votes check) is
       contested the same way. One left active has its open `contested` notices dismissed.

    The ids to re-check are the other ends live after the restore; one still superseded by
    another live item, retracted, held or a candidate is skipped.
    """
    item = _row(store, item_id)
    ends = list(
        dict.fromkeys(
            [
                *(link.to_id for link in item.links),
                *(from_id for from_id, _ in store.links_to(item_id)),
            ]
        )
    )
    before = {end_id: _status(store, end_id) for end_id in ends}
    predecessors = superseded_predecessors(store, item)
    result = remove()
    unlinked = _unlink_remaining(store, item_id, actor=actor)
    left, closed = leave_open_disputes(store, item_id, context=context, actor=actor)
    for end_id in predecessors:
        _restore(store, end_id, was=before.get(end_id), context=context, actor=actor)
    after = {end_id: _status(store, end_id) for end_id in ends}
    restored = [
        end_id
        for end_id in ends
        if before[end_id] is Status.SUPERSEDED
        and after[end_id] in (Status.ACTIVE, Status.CONTESTED)
    ]
    report = WithdrawalReport(
        item_id=item_id,
        unlinked=unlinked,
        disputes_left=left,
        disputes_closed=closed,
        restored=restored,
        rechecked=[],
        notified=[],
    )
    return result, report, sorted(end_id for end_id in ends if after[end_id] in LIVE_STATUSES)


def _unlink_remaining(store: Store, item_id: str, *, actor: str) -> int:
    """Remove every link still stored to or from the item; how many went."""
    unlinked = 0
    current = store.get(item_id, INGEST_READER)
    if current is not None:
        for link in current.links:
            store.unlink(item_id, link.type, link.to_id, actor=actor)
            unlinked += 1
    for from_id, link_type in store.links_to(item_id):
        store.unlink(from_id, link_type, item_id, actor=actor)
        unlinked += 1
    return unlinked


def _restore(
    store: Store, end_id: str, *, was: Status | None, context: IngestContext, actor: str
) -> None:
    """Return a predecessor of the withdrawn item to active or contested, if it is due.

    Due when it is still superseded but no live item supersedes it now, or when `remove()`
    already returned it to active; otherwise it is left as it is.
    """
    end = store.get(end_id, INGEST_READER)
    if end is None:
        return
    restorable = end.status is Status.SUPERSEDED and not still_superseded(store, end_id)
    restored_by_remove = was is Status.SUPERSEDED and end.status is Status.ACTIVE
    if not (restorable or restored_by_remove):
        return
    if contested_by_votes(store, end_id, context=context):
        set_contested(store, end, context=context, actor=actor, valid_to="clear")
        return
    if restorable:
        store.update_state(end_id, status=Status.ACTIVE, valid_to="clear", actor=actor)
    # An active item is no one's to confirm: a notice from before it was superseded goes.
    dismiss_item_notices(store, end_id, NoticeKind.CONTESTED, now=context.now(), actor=actor)


def recheck_all(
    store: Store, item_ids: Sequence[str], *, context: IngestContext, actor: str
) -> tuple[list[str], list[str]]:
    """The re-check phase: (rechecked, deferred), ids in the order given.

    Runs after the write phase's batch has committed and outside any batch. Each id is read
    again and skipped when it is no longer live (an earlier re-check may have superseded
    it), else re-checked in a batch `recheck` opens. A `HivewiseError` from one re-check,
    `BudgetExhausted` included, is audited `recheck_deferred` with the item id and nothing
    else, and the rest go on.
    """
    rechecked: list[str] = []
    deferred: list[str] = []
    for item_id in item_ids:
        item = store.get(item_id, INGEST_READER)
        if item is None or item.status not in LIVE_STATUSES:
            continue
        try:
            recheck(store, item, context=context, actor=actor)
        except HivewiseError:
            audit(store, action="recheck_deferred", item_id=item_id, actor=actor, now=context.now())
            deferred.append(item_id)
        else:
            rechecked.append(item_id)
    return rechecked, deferred


def withdraw[T](
    store: Store,
    item_id: str,
    *,
    context: IngestContext,
    actor: str,
    remove: Callable[[], T],
) -> tuple[T, WithdrawalReport]:
    """Withdraw the item: `remove()` and the write phase in one batch, so the change is
    durable before any model call, then the re-checks after it; `remove()`'s result and the
    report. It opens the batch, so it is never called inside one."""
    with store.batch():
        result, report, ids = _withdraw_writes(
            store, item_id, context=context, actor=actor, remove=remove
        )
    rechecked, deferred = recheck_all(store, ids, context=context, actor=actor)
    return result, report.model_copy(update={"rechecked": rechecked, "deferred": deferred})


def can_erase(
    store: Store,
    item: Item,
    *,
    person_id: str,
    owners: OwnersFile,
    graph: ScopeGraph,
    everyone: bool,
) -> bool:
    """Whether the person may forget or retract the item (spec Erasure > Who may erase).

    An expert `owners` lists for its topics counts only when eligible, that is, able to read
    its scope (spec Topic owners). `everyone` needs such an expert or an admin. Otherwise the
    item's author, such an expert, the person in a person scope (the scope's own person, or
    its sole reader, as the solo install's `[solo] scope` may be), or an admin. It consults
    `owners` and `graph` only, never `route`, whose fallback grants no erasure authority, so
    `store` is not read.
    """
    scope = str(item.core.scope)
    eligible = person_id in owners.experts_for(item.core.topics) and graph.can_read(
        person_id, scope
    )
    if eligible or graph.is_admin(person_id):
        return True
    if everyone:
        return False
    if item.core.author.person_id == person_id:
        return True
    return item.core.scope.kind == "person" and (
        scope == f"person:{person_id}" or graph.readers_of(scope) == {person_id}
    )


def _refuse(
    store: Store, item_id: str, *, action: str, reason: str, context: IngestContext, actor: str
) -> NotAuthorised:
    """Audit `refused_<action>` for the item, outside any batch so it stands; the error to
    raise."""
    audit(store, action=f"refused_{action}", item_id=item_id, actor=actor, now=context.now())
    return NotAuthorised(reason)


def forget_item(
    store: Store,
    item_id: str,
    *,
    person_id: str,
    everyone: bool,
    context: IngestContext,
    actor: str,
) -> tuple[ErasureReport, WithdrawalReport]:
    """Erase the item (`kb forget <id>`, `--everyone` when `everyone`) and withdraw it.

    `NotFound` for an absent item; `NotAuthorised` unless `can_erase`, audited
    `refused_forget`. The erasure, the deletion of every notice naming the item (so none
    keeps its id, link or excerpt) and the co-contributor notices land in the withdrawal's
    one batch, before any re-check.
    """
    item = _row(store, item_id)  # read before the erasure: its merged entries go with it
    if not can_erase(
        store,
        item,
        person_id=person_id,
        owners=context.owners,
        graph=context.graph,
        everyone=everyone,
    ):
        reason = _NOT_FOR_EVERYONE if everyone else _NOT_ON_THE_LIST
        raise _refuse(store, item_id, action="forget", reason=reason, context=context, actor=actor)

    def _remove() -> tuple[ErasureReport, list[str]]:
        erasure = store.forget(item_id, actor=actor, everyone=everyone)
        store.delete_notices_for(item_id, actor=actor)
        notified = _co_contributor_notices(
            store, item, runner=person_id, context=context, actor=actor
        )
        return erasure, notified

    (erasure, notified), withdrawal = withdraw(
        store, item_id, context=context, actor=actor, remove=_remove
    )
    return erasure, withdrawal.model_copy(update={"notified": notified})


def retract(
    store: Store, item_id: str, *, person_id: str, context: IngestContext, actor: str
) -> WithdrawalReport:
    """Retract a live item (`kb retract <id>`) and withdraw it.

    `NotFound` for an absent item; `NotAuthorised` unless `can_erase` (not for everyone),
    audited `refused_retract`; `StoreError` for an item that is not live. In the
    withdrawal's one batch the item becomes retracted, a retraction tombstone is written
    under each of its author keys (never the author-free one, so co-contributors can re-add
    their own copies), every notice naming it is deleted and its co-contributors are
    notified. A tombstone never weakens: a key that already has a forget stone keeps it.
    """
    item = _row(store, item_id)
    if not can_erase(
        store, item, person_id=person_id, owners=context.owners, graph=context.graph, everyone=False
    ):
        raise _refuse(
            store, item_id, action="retract", reason=_NOT_ON_THE_LIST, context=context, actor=actor
        )
    if item.status not in LIVE_STATUSES:
        raise StoreError(f"retract takes a live item; {item_id} is {item.status.value}")

    def _remove() -> list[str]:
        store.update_state(item_id, status=Status.RETRACTED, audit_action="retract", actor=actor)
        _retraction_tombstones(store, item)
        store.delete_notices_for(item_id, actor=actor)
        return _co_contributor_notices(store, item, runner=person_id, context=context, actor=actor)

    notified, withdrawal = withdraw(store, item_id, context=context, actor=actor, remove=_remove)
    return withdrawal.model_copy(update={"notified": notified})


def _retraction_tombstones(store: Store, item: Item) -> None:
    """A retraction tombstone, at the store's time, under each of the item's author keys
    whose stone is absent or a retraction; a forget stone is never replaced."""
    secret = store.get_meta().secret
    for key in author_keys(item.core.author):
        hashed = keyed_hash(secret, item.content_hash, key)
        stone = store.has_tombstone(hashed)
        if stone is None or stone.kind is TombstoneKind.RETRACTION:
            store.put_tombstone(item.core.id, hashed, TombstoneKind.RETRACTION)


def _co_contributor_notices(
    store: Store, item: Item, *, runner: str, context: IngestContext, actor: str
) -> list[str]:
    """Notify the item's co-contributors; the recipients, in write order.

    One `co_contributor` notice per merged entry whose author is linked, built from that
    entry's own source (link, excerpt, captured_at) and naming no item, so it never carries
    the item's claim; and one, with no source, per corroborator without a merged entry. A
    self-restatement by the item's author is no co-contribution, and the person who runs
    the command is not notified of their own action. Each goes only to a person who reads
    the item's scope. Called only inside a batch.
    """
    scope = str(item.core.scope)
    excluded = {item.core.author.person_id, runner}
    now = context.now()
    recipients: list[str] = []

    def notify(person_id: str, source: Source | None) -> None:
        if person_id in excluded or not context.graph.can_read(person_id, scope):
            return
        notice = notice_for_source(
            source, kind=NoticeKind.CO_CONTRIBUTOR, recipient=person_id, item_id=None, now=now
        )
        store.put_notice(notice, actor=actor)
        recipients.append(person_id)

    for entry in item.merged_sources:
        if entry.author.person_id is not None:
            notify(entry.author.person_id, entry.source)
    with_entry = {entry.author.person_id for entry in item.merged_sources}
    for person_id in dict.fromkeys(c.person_id for c in item.corroborated_by):
        if person_id not in with_entry:
            notify(person_id, None)
    return recipients


def dismiss(
    store: Store, notice_id: str, *, person_id: str, context: IngestContext, actor: str
) -> Notice:
    """Dismiss a notice, now; the notice as stored.

    `NotFound` when no notice has the id. Only its recipient may dismiss it, or the solo
    person, who is the admin; anyone else gets `NotAuthorised`, audited `refused_dismiss`
    with the notice id. Checked here rather than in the CLI, since the server calls it too.
    """
    notice = store.get_notice(notice_id)
    if notice is None:
        raise NotFound(notice_id)
    if notice.recipient != person_id and not context.graph.is_admin(person_id):
        raise _refuse(
            store,
            notice_id,
            action="dismiss",
            reason=_NOT_THE_RECIPIENT,
            context=context,
            actor=actor,
        )
    return store.dismiss_notice(notice_id, dismissed_at=context.now(), actor=actor)
