"""Withdrawal, retraction, forget authority, co-contributor notices, dismissing a notice, and
a compromised key's held items with their re-approval or decline (spec Withdrawal, Erasure,
Status lifecycle, Identity and scopes > Harvester keys).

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
after it, as `compromise_key`, `reapprove` and `decline` do. Who may forget or retract is
`can_erase`'s, never routing's. Co-contributors are notified by notices built only from their
own merged entries, and only those who read the item. A notice is dismissed by its recipient,
or by the solo person.

A key revoked with a compromise time holds every item it signed that was ingested after
then, and removes its later merged entries; ingested_at decides, never the signed
approved_at, which could be backdated. A held item goes back to its key's person alone, who
re-approves it, as a server-side approval whose failed check or tombstone match counts as a
decline, or declines it: its row is removed, with no tombstone.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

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
    notice_for_item,
    notice_for_source,
    tombstoned,
)
from hivewise_core.owners import OwnersFile
from hivewise_core.privacy.pipeline import KEY_COMPROMISED
from hivewise_core.records import (
    KeyRecord,
    Notice,
    NoticeKind,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import LIVE_STATUSES, Item, Source, Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import ErasureReport, Store, still_superseded, superseded_predecessors
from hivewise_core.trust import compute_trust

_NOT_ON_THE_LIST = (
    "not the item's author, an eligible listed expert, the person in its person scope or an admin"
)
_NOT_FOR_EVERYONE = "only an eligible listed expert or an admin may forget for everyone"
_NOT_THE_RECIPIENT = "not the notice's recipient"
_NOT_THE_KEYS_PERSON = "not the key's person or an admin"
_NOT_THE_SIGNER = "not the person whose key signed the item"

# What a compromised key's item may be held from; a retracted item stays retracted.
_HOLDABLE = LIVE_STATUSES | {Status.SUPERSEDED}


class WithdrawalReport(BaseModel):
    """What one withdrawal did.

    `unlinked` counts the links the write phase removed (none after a forget, whose store
    call drops them itself); `restored` the other ends that were superseded and are active or
    contested again; `rechecked` and `deferred` the re-checks that ran and those that raised;
    `notified` the co-contributors sent a notice, in write order. `reject_reason` is set only
    when a re-approval failed its checks and declined the held item instead.
    """

    item_id: str
    unlinked: int
    disputes_left: list[str]
    disputes_closed: list[str]
    restored: list[str]
    rechecked: list[str]
    deferred: list[str] = []
    notified: list[str]
    reject_reason: str | None = None


class CompromiseReport(BaseModel):
    """What one `kb key revoke` did.

    `held` the items held, by id; `unmerged` the (target id, entry id) pairs removed, in the
    order `merged_entries_by_key` gives them; `rechecked` and `deferred` the re-checks that
    ran and those that raised; `notified` the recipients of the held notices, in write order.
    """

    key_id: str
    held: list[str]
    unmerged: list[tuple[str, str]]
    rechecked: list[str]
    deferred: list[str]
    notified: list[str]


class ReapproveResult(BaseModel):
    """A held item re-approved: the item as it stands after its re-check, which may have
    superseded or disputed it, and that re-check's (rechecked, deferred)."""

    item: Item
    rechecked: list[str]
    deferred: list[str]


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
    store: Store, item: Item, *, runner: str | None, context: IngestContext, actor: str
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


# --- key compromise, held items, re-approval and decline ------------------------------------


def compromise_key(
    store: Store,
    key_id: str,
    *,
    compromised_since: datetime | None,
    reason: str | None,
    person_id: str,
    context: IngestContext,
    actor: str,
) -> CompromiseReport:
    """Revoke the key (`kb key revoke`) and, given the time it was compromised since, hold
    and withdraw what it signed after then; what was done.

    `NotFound` for an unknown key; the runner must be the key's person or an admin, else
    `NotAuthorised`, audited `refused_revoke` with the key id. The revocation is written
    first, on its own, so it is durable even when the holds fail, and a rerun completes
    them; with no compromise time that is all. Otherwise the time that selects is the one
    the key record now stores, the earliest ever given (`revoked_key`), never the argument:
    so a rerun after a failed hold batch, even with a later time, still holds everything
    signed since the earliest compromise. One batch holds every item the key signed that
    was ingested after it, is live or superseded and was never re-approved (a re-approval
    is the item's new provenance, so a rerun or a corrected earlier time never holds it
    again), each through `_withdraw_writes`, and removes each of the key's merged entries
    ingested after it, recomputing its target's trust. After that batch commits, everything
    the holds unlinked is re-checked once; the holds stand whatever the re-checks do.
    """
    key = store.get_key(key_id)
    if key is None:
        raise NotFound(key_id)
    if person_id != key.person_id and not context.graph.is_admin(person_id):
        raise _refuse(
            store,
            key_id,
            action="revoke",
            reason=_NOT_THE_KEYS_PERSON,
            context=context,
            actor=actor,
        )
    revoked = store.revoke_key(
        key_id,
        revoked_at=context.now(),
        compromised_since=compromised_since,
        reason=reason,
        actor=actor,
    )
    if compromised_since is None:
        return CompromiseReport(
            key_id=key_id, held=[], unmerged=[], rechecked=[], deferred=[], notified=[]
        )
    # The earliest compromise time ever given; revoked_key never stores a later one or None.
    since = compromised_since if revoked.compromised_since is None else revoked.compromised_since
    held: list[str] = []
    notified: list[str] = []
    to_recheck: set[str] = set()
    with store.batch():
        for signed in store.items_signed_by(key_id, ingested_after=since):
            # Read again: an earlier hold in this batch may have restored or settled it.
            item = _row(store, signed.core.id)
            if item.status not in _HOLDABLE or _reapproved(store, item.core.id):
                continue
            recipient, ids = _hold_writes(store, item, key=key, context=context, actor=actor)
            held.append(item.core.id)
            to_recheck.update(ids)
            if recipient is not None:
                notified.append(recipient)
        unmerged = store.merged_entries_by_key(key_id, ingested_after=since)
        _unmerge(store, unmerged, context=context, actor=actor)
    rechecked, deferred = recheck_all(store, sorted(to_recheck), context=context, actor=actor)
    return CompromiseReport(
        key_id=key_id,
        held=held,
        unmerged=unmerged,
        rechecked=rechecked,
        deferred=deferred,
        notified=notified,
    )


def _reapproved(store: Store, item_id: str) -> bool:
    """Whether the item's audit holds a re-approval."""
    return any(event.action == "reapprove" for event in store.query_audit(item_id=item_id))


def _hold_writes(
    store: Store, item: Item, *, key: KeyRecord, context: IngestContext, actor: str
) -> tuple[str | None, list[str]]:
    """Hold the item and withdraw it: the recipient of its held notice, or None, and the
    ids to re-check. Called only inside a batch.

    The item becomes held, flagged key_compromised and audited `hold`; held, it is no
    longer contested, so its open `contested` notices are dismissed. Its key's person gets a
    `held` notice only when they can read its scope, since a notice names only items its
    recipient reads; otherwise it stays held and is only counted.
    """
    item_id = item.core.id

    def _remove() -> str | None:
        flags = item.flags if KEY_COMPROMISED in item.flags else [*item.flags, KEY_COMPROMISED]
        store.update_state(
            item_id, status=Status.HELD, flags=flags, audit_action="hold", actor=actor
        )
        dismiss_item_notices(store, item_id, NoticeKind.CONTESTED, now=context.now(), actor=actor)
        if not context.graph.can_read(key.person_id, str(item.core.scope)):
            return None
        notice = notice_for_item(
            item, kind=NoticeKind.HELD, recipient=key.person_id, now=context.now()
        )
        store.put_notice(notice, actor=actor)
        return key.person_id

    recipient, _, ids = _withdraw_writes(
        store, item_id, context=context, actor=actor, remove=_remove
    )
    return recipient, ids


def _unmerge(
    store: Store, entries: Sequence[tuple[str, str]], *, context: IngestContext, actor: str
) -> None:
    """Remove each (target id, entry id) entry, a target's at once, and recompute each
    target's trust from the record. Called only inside a batch."""
    by_target: dict[str, list[str]] = {}
    for target_id, entry_id in entries:
        by_target.setdefault(target_id, []).append(entry_id)
    for target_id, entry_ids in by_target.items():
        store.unmerge(target_id, entry_ids, actor=actor)
        target = _row(store, target_id)
        votes = store.list_votes(target_id)
        trust = compute_trust(target, votes, authority=context.source_authority)
        store.update_state(target_id, trust=trust, actor=actor)


def _key_person(store: Store, item: Item) -> str | None:
    """The person whose key signed the item; None when it is unsigned or its key is gone."""
    key = None if item.signer_key_id is None else store.get_key(item.signer_key_id)
    return None if key is None else key.person_id


def _check_signer(
    store: Store, item: Item, *, person_id: str, action: str, context: IngestContext, actor: str
) -> None:
    """Pass only the held item's key's person, in an order that reveals nothing.

    One who cannot read the item's scope is refused before its status is looked at, so the
    refusal says nothing of it; except the key's person of a held item, whose failed check
    spec Withdrawal counts as a decline. Then the item must be held (`StoreError`, before
    any audit or write), and the runner its key's person. Each refusal is `NotAuthorised`,
    audited `refused_<action>`.
    """
    item_id = item.core.id
    signer = _key_person(store, item) if item.status is Status.HELD else None
    reads = context.graph.can_read(person_id, str(item.core.scope))
    if not reads and person_id != signer:
        raise _refuse(
            store, item_id, action=action, reason=_NOT_THE_SIGNER, context=context, actor=actor
        )
    if item.status is not Status.HELD:
        raise StoreError(f"not held: {item_id}")
    if person_id != signer:
        raise _refuse(
            store, item_id, action=action, reason=_NOT_THE_SIGNER, context=context, actor=actor
        )


def reapprove(
    store: Store, item_id: str, *, person_id: str, context: IngestContext, actor: str
) -> ReapproveResult | WithdrawalReport:
    """The held item's key's person re-approves it (`kb review reapprove`).

    `NotFound` for an absent item; `_check_signer` refuses anyone else, audited
    `refused_reapprove`. Ingest step 1 then runs as a server-side approval, the revoked
    key's signature not re-checked: the re-approver must read the scope now. Then step 2,
    the tombstone check. A failure of either counts as a decline: it is audited
    `reject_approver_cannot_read_scope` or `reject_tombstone`, outside the batch so it
    stands, and the item is declined as `decline` declines it; the report carries the
    reason. Otherwise one batch makes the item active, or contested when its votes meet the
    threshold, with valid_to cleared and key_compromised removed, audited `reapprove` (its
    new provenance), and dismisses its held notices. After it commits the item is
    re-checked, and the result carries it as it then stands.
    """
    item = _row(store, item_id)
    _check_signer(
        store, item, person_id=person_id, action="reapprove", context=context, actor=actor
    )
    problem: str | None = None
    if not context.graph.can_read(person_id, str(item.core.scope)):
        problem = "approver_cannot_read_scope"
    elif tombstoned(store, item):
        problem = "tombstone"
    if problem is not None:
        audit(store, action=f"reject_{problem}", item_id=item_id, actor=actor, now=context.now())
        declined = _decline(store, item_id, context=context, actor=actor)
        return declined.model_copy(update={"reject_reason": problem})
    flags = [flag for flag in item.flags if flag != KEY_COMPROMISED]
    with store.batch():
        if contested_by_votes(store, item_id, context=context):
            set_contested(
                store,
                item,
                context=context,
                actor=actor,
                audit_action="reapprove",
                valid_to="clear",
                flags=flags,
            )
        else:
            store.update_state(
                item_id,
                status=Status.ACTIVE,
                valid_to="clear",
                flags=flags,
                audit_action="reapprove",
                actor=actor,
            )
        dismiss_item_notices(store, item_id, NoticeKind.HELD, now=context.now(), actor=actor)
    rechecked, deferred = recheck_all(store, [item_id], context=context, actor=actor)
    return ReapproveResult(item=_row(store, item_id), rechecked=rechecked, deferred=deferred)


def decline(
    store: Store, item_id: str, *, person_id: str, context: IngestContext, actor: str
) -> WithdrawalReport:
    """The held item's key's person declines it (`kb review decline`): it is withdrawn and
    its row removed, with no tombstone, since the key's person is its approver and not
    always its author.

    `NotFound` for an absent item; `_check_signer` refuses anyone else, audited
    `refused_decline`, and an item that is not held is a `StoreError`: the only way from
    held to removed is this, and every other erasure goes through `can_erase`.
    """
    item = _row(store, item_id)
    _check_signer(store, item, person_id=person_id, action="decline", context=context, actor=actor)
    return _decline(store, item_id, context=context, actor=actor)


def _decline(store: Store, item_id: str, *, context: IngestContext, actor: str) -> WithdrawalReport:
    """Decline the held item: its write phase in one batch, then its re-checks."""
    with store.batch():
        report, ids = _decline_writes(store, item_id, context=context, actor=actor)
    rechecked, deferred = recheck_all(store, ids, context=context, actor=actor)
    return report.model_copy(update={"rechecked": rechecked, "deferred": deferred})


def _decline_writes(
    store: Store, item_id: str, *, context: IngestContext, actor: str
) -> tuple[WithdrawalReport, list[str]]:
    """The decline's write phase: the report, its co-contributors notified, and the ids to
    re-check. Called only inside a batch.

    The item's row goes with its links, merged entries and votes (`delete_item`), and with
    every notice naming it, its held notice included; then each co-contributor who reads it
    is notified from their own merged entry, the key's person, who declined it, aside.
    """
    item = _row(store, item_id)  # read before the deletion: its merged entries go with it
    runner = _key_person(store, item)

    def _remove() -> list[str]:
        store.delete_item(item_id, actor=actor)
        store.delete_notices_for(item_id, actor=actor)
        return _co_contributor_notices(store, item, runner=runner, context=context, actor=actor)

    notified, report, ids = _withdraw_writes(
        store, item_id, context=context, actor=actor, remove=_remove
    )
    return report.model_copy(update={"notified": notified}), ids
