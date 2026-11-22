"""Withdrawal, retraction, forget authority, co-contributor notices, dismissing a notice, and
a compromised key's held items with their re-approval or decline (spec Withdrawal, Erasure,
Status lifecycle, Identity and scopes > Harvester keys).

An item is withdrawn when it is forgotten, retracted or held. One mechanism undoes its effects,
in two phases with a hard boundary between them:

- The write phase, `_withdraw_writes`: plain store calls and no model call, always inside its
  caller's one batch, with the caller's own change (a retraction, an erasure, a hold) as its
  `remove` step. It unlinks the item, takes it out of every open dispute, reopens each
  question it answered and takes it out of every proposal list, and restores each item it
  superseded that no other live item still supersedes. So the change is durable
  before anything is classified: an erasure never fails because the classify budget is spent.
- The re-check phase, `recheck_all`: after that batch commits and outside any batch, every
  other end of a removed link that is live is re-checked (`ingest.recheck`), each in a batch
  of its own. One that fails is deferred, audited `recheck_deferred`, and the rest go on;
  nothing queues it, so `kb harvest` or the next ingest of a neighbour reclassifies it.

`withdraw` runs both, opening the one batch itself, for `retract` and `forget_item`; callers
that need more in the write batch call `_withdraw_writes` inside their own and `recheck_all`
after it, as `compromise_key`, `reapprove` and `decline` do. Who may forget or retract is
`can_erase`'s, never routing's. Co-contributors are notified by notices built only from their
own merged entries, and only those who read the item (`post_notice`). A notice is dismissed by
its recipient, or by the solo person.

An item merged into another has no row, so `kb forget` and `kb retract` on its id erase it from
its target (spec Erasure > A merged id): its merged entries go, its claim is tombstoned under
the entry's recorded author, and the target's trust is recomputed. Nothing is withdrawn.

A key revoked with a compromise time holds every item it signed that was ingested after
then, and removes its later merged entries; ingested_at decides, never the signed
approved_at, which could be backdated. A held item goes back to its key's person alone, who
re-approves it, as a server-side approval whose failed check or tombstone match counts as a
decline, or declines it: its row is removed, with no tombstone. One whose key's person is
gone or cannot read its scope now could wait forever, so an admin who reads its scope finds
it (`orphaned_held`) and may decline it, never re-approve it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from pydantic import BaseModel

from hivewise_core.disputes import leave_open_disputes
from hivewise_core.errors import HivewiseError, NotAuthorised, NotFound, StoreError
from hivewise_core.feedback import settle_live
from hivewise_core.ingest import recheck
from hivewise_core.ingest_context import (
    INGEST_READER,
    IngestContext,
    audit,
    dismiss_item_notices,
    notice_for_item,
    notice_for_source,
    post_notice,
    recall_for_item,
    recall_kept_replies,
    tombstoned,
)
from hivewise_core.matching import drop_proposals, match_deferring, reopen_question
from hivewise_core.owners import OwnersFile
from hivewise_core.privacy.pipeline import KEY_COMPROMISED
from hivewise_core.records import (
    KeyRecord,
    Notice,
    NoticeKind,
    TombstoneKind,
    author_keys,
    forget_keys,
    keyed_hash,
)
from hivewise_core.schema import (
    LIVE_STATUSES,
    Author,
    Item,
    LinkType,
    MergedSource,
    Source,
    Status,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import (
    SEARCH_MAX,
    ErasureReport,
    Reader,
    SearchQuery,
    Store,
    still_superseded,
    superseded_predecessors,
)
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
    when a re-approval failed its checks and declined the held item instead. `tombstones` is
    set only by an erasure on a merged id, to the stones it wrote; every other path leaves 0.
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
    tombstones: int = 0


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
    deletion, whose result it never inspects. Right after it, in the same batch, every
    message naming the item is recalled (`recall_for_item`), and so is every Slack reply the
    app kept that showed it (`recall_kept_replies`), for every withdrawal: a forget, a
    retraction, a hold and a decline. Both record the item's scope as read before `remove()`
    in each row's `named_scopes`. Then the spec's steps:

    1. Unlink: every link left to or from the item is removed (`store.forget` and
       `delete_item` drop a removed row's links themselves), and the item leaves every open
       dispute it was in (`leave_open_disputes`).
    2. Questions: each question the item answered, gathered before `remove()` (the targets
       of its `answers` links, and each question whose `answered_by` link points at it), is
       reopened (`reopen_question`): an answered one returns to active, its answers links
       gone, `answered_by` and `closed_at` cleared and its open `question_answered` notices
       dismissed. That covers every duplicate that
       closed with it, since each was linked to the item too. Then the item leaves every
       active question's proposed answers, and a question left with none has its open
       `answer_proposed` notices dismissed (`drop_proposals`).
    3. Restore: each item it superseded that is still superseded but that no live item
       supersedes any more (`still_superseded`) returns to active with valid_to cleared, or
       to contested when its votes meet the threshold (`settle_live`); one `remove()`
       already returned to active (`store.forget` does, without the votes check) is
       contested the same way. One left active has its open `contested` notices dismissed.

    The ids to re-check are the other ends live after the restore; one still superseded by
    another live item, retracted, held or a candidate is skipped. They include each
    reopened question, and each active question that lost its `duplicate_of` link to a
    withdrawn question, so its re-check (`resettle_question`) links it to the earliest
    survivor or routes it.
    """
    item = _row(store, item_id)
    incoming = store.links_to(item_id)
    ends = list(
        dict.fromkeys(
            [
                *(link.to_id for link in item.links),
                *(from_id for from_id, _ in incoming),
            ]
        )
    )
    answered = sorted(
        {
            *(link.to_id for link in item.links if link.type is LinkType.ANSWERS),
            *(from_id for from_id, link_type in incoming if link_type is LinkType.ANSWERED_BY),
        }
    )
    before = {end_id: _status(store, end_id) for end_id in ends}
    predecessors = superseded_predecessors(store, item)
    result = remove()
    scope = str(item.core.scope)  # read before remove(): a forget's row is gone by now
    recall_for_item(store, item_id, now=context.now(), actor=actor, scope=scope)
    recall_kept_replies(store, item_id, now=context.now(), actor=actor, scope=scope)
    unlinked = _unlink_remaining(store, item_id, actor=actor)
    left, closed = leave_open_disputes(store, item_id, context=context, actor=actor)
    for question_id in answered:
        reopen_question(store, question_id, context=context, actor=actor)
    drop_proposals(store, item_id, context=context, actor=actor)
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
    """Return a predecessor of the withdrawn item to active or contested (`settle_live`), if
    it is due, with valid_to cleared.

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
    settle_live(store, end, context=context, actor=actor, valid_to="clear")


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

    An id with no row but a merged entry is erased from its target instead (`_erase_merged`),
    with an empty withdrawal carrying its tombstones; `NotFound` when it has neither.
    `NotAuthorised` unless `can_erase`, audited `refused_forget`. The erasure, the deletion
    of every notice naming the item (so none keeps its id, link or excerpt) and the
    co-contributor notices land in the withdrawal's one batch, before any re-check.
    """
    item = store.get(item_id, INGEST_READER)  # read before the erasure: its entries go with it
    if item is None:
        target_id, entry = _merged_entry(store, item_id)
        erasure = _erase_merged(
            store,
            item_id,
            target_id,
            entry,
            person_id=person_id,
            everyone=everyone,
            kind=TombstoneKind.FORGET,
            context=context,
            actor=actor,
        )
        return erasure, _merged_withdrawal(item_id, erasure)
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

    An id with no row but a merged entry is retracted from its target instead
    (`_erase_merged`; liveness is not checked, since every merge target is live), with an
    empty withdrawal carrying its tombstones; `NotFound` when it has neither.
    `NotAuthorised` unless `can_erase` (not for everyone), audited `refused_retract`;
    `StoreError` for an item that is not live. In the withdrawal's one batch the item
    becomes retracted, a retraction tombstone is written under each of its author keys
    (never the author-free one, so co-contributors can re-add their own copies), every
    notice naming it is deleted and its co-contributors are notified. A tombstone never
    weakens: a key that already has a forget stone keeps it.
    """
    item = store.get(item_id, INGEST_READER)
    if item is None:
        target_id, entry = _merged_entry(store, item_id)
        erasure = _erase_merged(
            store,
            item_id,
            target_id,
            entry,
            person_id=person_id,
            everyone=False,
            kind=TombstoneKind.RETRACTION,
            context=context,
            actor=actor,
        )
        return _merged_withdrawal(item_id, erasure)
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
        _retraction_tombstones(store, item_id, item.content_hash, item.core.author)
        store.delete_notices_for(item_id, actor=actor)
        return _co_contributor_notices(store, item, runner=person_id, context=context, actor=actor)

    notified, withdrawal = withdraw(store, item_id, context=context, actor=actor, remove=_remove)
    return withdrawal.model_copy(update={"notified": notified})


def _retraction_tombstones(store: Store, item_id: str, content_hash: str, author: Author) -> int:
    """A retraction tombstone for the item, at the store's time, under each of the author's
    keys at the content hash whose stone is absent or a retraction; how many were written.
    A forget stone is never replaced."""
    secret = store.get_meta().secret
    written = 0
    for key in author_keys(author):
        hashed = keyed_hash(secret, content_hash, key)
        stone = store.has_tombstone(hashed)
        if stone is None or stone.kind is TombstoneKind.RETRACTION:
            store.put_tombstone(item_id, hashed, TombstoneKind.RETRACTION)
            written += 1
    return written


def _forget_tombstones(
    store: Store, item_id: str, content_hash: str, author: Author, *, everyone: bool
) -> int:
    """A forget tombstone for the item, at the store's time, under each of the author's keys
    at the content hash, and under the author-free one when `everyone`, as `store.forget`
    writes a row's; how many were written."""
    secret = store.get_meta().secret
    keys = forget_keys(author, everyone=everyone)
    for key in keys:
        store.put_tombstone(item_id, keyed_hash(secret, content_hash, key), TombstoneKind.FORGET)
    return len(keys)


def _merged_entry(store: Store, item_id: str) -> tuple[str, MergedSource]:
    """The target id and first merged entry of an id with no row; NotFound when it has none."""
    found = store.merged_entry(item_id)
    if found is None:
        raise NotFound(item_id)
    return found


def _merged_withdrawal(item_id: str, erasure: ErasureReport) -> WithdrawalReport:
    """The withdrawal of an erasure on a merged id: none ran, and it carries the stones."""
    return WithdrawalReport(
        item_id=item_id,
        unlinked=0,
        disputes_left=[],
        disputes_closed=[],
        restored=[],
        rechecked=[],
        notified=[],
        tombstones=erasure.tombstones,
    )


def _erase_merged(
    store: Store,
    item_id: str,
    target_id: str,
    entry: MergedSource,
    *,
    person_id: str,
    everyone: bool,
    kind: TombstoneKind,
    context: IngestContext,
    actor: str,
) -> ErasureReport:
    """Forget (`kind` FORGET) or retract (RETRACTION) the item merged into `target_id`, by
    its id, which has no row; `entry` is its first merged entry there. What it wrote.

    Authority is `can_erase` over the target with the entry's recorded author as its
    author: the target's scope is the entry's, since `content_hash` includes it, so a listed
    expert must read it. Anyone else gets `NotAuthorised`, audited `refused_forget` or
    `refused_retract` with the id, outside any batch. Then one batch removes the id's merged
    entries from the target, and every corroboration by the entry's author once no other
    merged entry of theirs remains there (each merge mints its own, and trust counts
    distinct persons), recomputing the target's trust from the record (`_unmerge`); writes
    its stones at the entry's content hash, under the entry author's keys and, for
    everyone, the author-free one, a retraction never replacing a forget stone; and audits
    `forget_merged` or `retract_merged` with the target as related id. Nothing is withdrawn
    (an entry has no links, dispute or answer) and no one is notified: the entry's author
    is the one erased, not a co-contributor of a removed row.
    """
    action = "forget" if kind is TombstoneKind.FORGET else "retract"
    target = _row(store, target_id)
    as_authored = target.model_copy(
        update={"core": target.core.model_copy(update={"author": entry.author})}
    )
    if not can_erase(
        store,
        as_authored,
        person_id=person_id,
        owners=context.owners,
        graph=context.graph,
        everyone=everyone,
    ):
        reason = _NOT_FOR_EVERYONE if everyone else _NOT_ON_THE_LIST
        raise _refuse(store, item_id, action=action, reason=reason, context=context, actor=actor)
    author_id = entry.author.person_id
    entry_ids = [m.entry_id for m in target.merged_sources if m.item_id == item_id]
    remaining = [m for m in target.merged_sources if m.item_id != item_id]
    if author_id is not None and all(m.author.person_id != author_id for m in remaining):
        entry_ids += [c.entry_id for c in target.corroborated_by if c.person_id == author_id]
    with store.batch():
        _unmerge(store, [(target_id, e) for e in entry_ids], context=context, actor=actor)
        if kind is TombstoneKind.FORGET:
            tombstones = _forget_tombstones(
                store, item_id, entry.content_hash, entry.author, everyone=everyone
            )
        else:
            tombstones = _retraction_tombstones(store, item_id, entry.content_hash, entry.author)
        audit(
            store,
            action=f"{action}_merged",
            item_id=item_id,
            related_id=target_id,
            actor=actor,
            now=context.now(),
        )
    return ErasureReport(
        item_id=item_id,
        removed=False,
        tombstones=tombstones,
        unlinked=0,
        restored=[],
        co_contributors=[],
    )


def _co_contributor_notices(
    store: Store, item: Item, *, runner: str | None, context: IngestContext, actor: str
) -> list[str]:
    """Notify the item's co-contributors; the recipients, in write order.

    One `co_contributor` notice per merged entry whose author is linked, built from that
    entry's own source (link, excerpt, captured_at) and naming no item, so it never carries
    the item's claim; and one, with no source, per corroborator without a merged entry. A
    self-restatement by the item's author is no co-contribution, and the person who runs
    the command is not notified of their own action. Each goes only to a person who reads
    the item's scope (`post_notice`). Called only inside a batch.
    """
    scope = str(item.core.scope)
    excluded = {item.core.author.person_id, runner}
    now = context.now()
    recipients: list[str] = []

    def notify(person_id: str, source: Source | None) -> None:
        if person_id in excluded:
            return
        notice = notice_for_source(
            source, kind=NoticeKind.CO_CONTRIBUTOR, recipient=person_id, item_id=None, now=now
        )
        if post_notice(store, notice, graph=context.graph, scope=scope, actor=actor):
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
    reader: Reader | None = None,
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

    `reader` is whom the report is for. Given one (the server's answer to a remote caller),
    the report names only items it can read: `held`, `rechecked` and `deferred` are filtered
    to them, `unmerged` to the pairs whose target it can read, and `notified` lists only the
    notices about the held items it keeps, so nothing about an item it cannot read appears,
    not even as a count. None reports everything done, as `kb key revoke` prints it.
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
    # Each held item's notice recipient, by held id, so a report for a reader keeps only
    # the notices about the items it keeps.
    notice_to: dict[str, str] = {}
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
                notice_to[item.core.id] = recipient
        unmerged = store.merged_entries_by_key(key_id, ingested_after=since)
        _unmerge(store, unmerged, context=context, actor=actor)
    rechecked, deferred = recheck_all(store, sorted(to_recheck), context=context, actor=actor)
    if reader is not None:

        def readable(item_id: str) -> bool:
            return store.get(item_id, reader) is not None

        held = [item_id for item_id in held if readable(item_id)]
        unmerged = [(target, entry) for target, entry in unmerged if readable(target)]
        rechecked = [item_id for item_id in rechecked if readable(item_id)]
        deferred = [item_id for item_id in deferred if readable(item_id)]
    return CompromiseReport(
        key_id=key_id,
        held=held,
        unmerged=unmerged,
        rechecked=rechecked,
        deferred=deferred,
        notified=[notice_to[item_id] for item_id in held if item_id in notice_to],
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
    longer contested and no longer served, so its open `contested` notices are dismissed,
    and its open `wider_conflict` ones too, since a prompt to share a wider copy of an item
    not served is stale. Its key's person gets a `held` notice only when they can read its
    scope (`post_notice`), since a notice names only items its recipient reads; otherwise
    it stays held and is only counted.
    """
    item_id = item.core.id

    def _remove() -> str | None:
        flags = item.flags if KEY_COMPROMISED in item.flags else [*item.flags, KEY_COMPROMISED]
        store.update_state(
            item_id, status=Status.HELD, flags=flags, audit_action="hold", actor=actor
        )
        dismiss_item_notices(store, item_id, NoticeKind.CONTESTED, now=context.now(), actor=actor)
        dismiss_item_notices(
            store, item_id, NoticeKind.WIDER_CONFLICT, now=context.now(), actor=actor
        )
        notice = notice_for_item(
            item, kind=NoticeKind.HELD, recipient=key.person_id, now=context.now()
        )
        scope = str(item.core.scope)
        if not post_notice(store, notice, graph=context.graph, scope=scope, actor=actor):
            return None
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


def key_person(store: Store, item: Item) -> str | None:
    """The person whose key signed the item; None when it is unsigned or its key is gone."""
    key = None if item.signer_key_id is None else store.get_key(item.signer_key_id)
    return None if key is None else key.person_id


def _orphaned(store: Store, item: Item, *, graph: ScopeGraph) -> bool:
    """Whether no key's person can settle the held item: it has none, or that person cannot
    read its scope now, so their re-approval would fail its read check."""
    person = key_person(store, item)
    return person is None or not graph.can_read(person, str(item.core.scope))


def orphaned_held(store: Store, *, graph: ScopeGraph, reader: Reader) -> list[Item]:
    """The held items `reader` can read that no key's person can settle, by id: those whose
    `key_person` is None or cannot read the item's scope in `graph`.

    It is only the listing. Who may act on it, an admin who reads the scope, is the caller's
    gate to apply (the CLI's and the route's) and `decline`'s to enforce.
    """
    hits = store.search(SearchQuery(statuses={Status.HELD}, k=SEARCH_MAX), reader)
    orphans = [hit.item for hit in hits if _orphaned(store, hit.item, graph=graph)]
    return sorted(orphans, key=lambda item: item.core.id)


def _check_signer(
    store: Store,
    item: Item,
    *,
    person_id: str,
    action: str,
    context: IngestContext,
    actor: str,
    admin_orphan: bool = False,
) -> None:
    """Pass only the held item's key's person, in an order that reveals nothing.

    One who cannot read the item's scope is refused before its status is looked at, so the
    refusal says nothing of it; except the key's person of a held item, whose failed check
    spec Withdrawal counts as a decline. Then the item must be held (`StoreError`, before
    any audit or write), and the runner its key's person. With `admin_orphan` (decline's,
    never reapprove's) an admin who reads the scope also passes for a held item no key's
    person can settle (`_orphaned`). Each refusal is `NotAuthorised`, audited
    `refused_<action>`.
    """
    item_id = item.core.id
    signer = key_person(store, item) if item.status is Status.HELD else None
    reads = context.graph.can_read(person_id, str(item.core.scope))
    if not reads and person_id != signer:
        raise _refuse(
            store, item_id, action=action, reason=_NOT_THE_SIGNER, context=context, actor=actor
        )
    if item.status is not Status.HELD:
        raise StoreError(f"not held: {item_id}")
    if person_id == signer:
        return
    if (
        admin_orphan
        and reads
        and context.graph.is_admin(person_id)
        and _orphaned(store, item, graph=context.graph)
    ):
        return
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
    threshold (`settle_live`), with valid_to cleared and key_compromised removed, audited
    `reapprove` (its new provenance), and dismisses its held notices. After it commits the
    item is re-checked, then step 7 runs for it (`match_deferring`: a failure there is
    audited `match_deferred`, never raised), and the result carries it as it then stands.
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
        # The re-approver passed _check_signer without admin_orphan: the key's person.
        declined = _decline(store, item_id, runner=person_id, context=context, actor=actor)
        return declined.model_copy(update={"reject_reason": problem})
    flags = [flag for flag in item.flags if flag != KEY_COMPROMISED]
    with store.batch():
        settle_live(
            store,
            item,
            context=context,
            actor=actor,
            audit_action="reapprove",
            valid_to="clear",
            flags=flags,
        )
        dismiss_item_notices(store, item_id, NoticeKind.HELD, now=context.now(), actor=actor)
    rechecked, deferred = recheck_all(store, [item_id], context=context, actor=actor)
    match_deferring(store, item_id, context=context, actor=actor)
    return ReapproveResult(item=_row(store, item_id), rechecked=rechecked, deferred=deferred)


def decline(
    store: Store, item_id: str, *, person_id: str, context: IngestContext, actor: str
) -> WithdrawalReport:
    """The held item's key's person declines it (`kb review decline`): it is withdrawn and
    its row removed, with no tombstone, since the key's person is its approver and not
    always its author. An admin who reads its scope may decline it too when no key's person
    can settle it (`orphaned_held`); re-approval stays the key's person's alone.

    `NotFound` for an absent item; `_check_signer` refuses anyone else, audited
    `refused_decline`, and an item that is not held is a `StoreError`: the only way from
    held to removed is this, and every other erasure goes through `can_erase`.
    """
    item = _row(store, item_id)
    _check_signer(
        store,
        item,
        person_id=person_id,
        action="decline",
        context=context,
        actor=actor,
        admin_orphan=True,
    )
    return _decline(store, item_id, runner=person_id, context=context, actor=actor)


def _decline(
    store: Store, item_id: str, *, runner: str, context: IngestContext, actor: str
) -> WithdrawalReport:
    """Decline the held item for `runner`, the person who declined it: its write phase in
    one batch, then its re-checks."""
    with store.batch():
        report, ids = _decline_writes(store, item_id, runner=runner, context=context, actor=actor)
    rechecked, deferred = recheck_all(store, ids, context=context, actor=actor)
    return report.model_copy(update={"rechecked": rechecked, "deferred": deferred})


def _decline_writes(
    store: Store, item_id: str, *, runner: str, context: IngestContext, actor: str
) -> tuple[WithdrawalReport, list[str]]:
    """The decline's write phase: the report, its co-contributors notified, and the ids to
    re-check. Called only inside a batch.

    The item's row goes with its links, merged entries and votes (`delete_item`), and with
    every notice naming it, its held notice included; then each co-contributor who reads it
    is notified from their own merged entry, `runner`, who declined it (the key's person, or
    an admin declining an item no key's person can settle), aside.
    """
    item = _row(store, item_id)  # read before the deletion: its merged entries go with it

    def _remove() -> list[str]:
        store.delete_item(item_id, actor=actor)
        store.delete_notices_for(item_id, actor=actor)
        return _co_contributor_notices(store, item, runner=runner, context=context, actor=actor)

    notified, report, ids = _withdraw_writes(
        store, item_id, context=context, actor=actor, remove=_remove
    )
    return report.model_copy(update={"notified": notified}), ids
