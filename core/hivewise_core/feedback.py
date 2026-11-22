"""Feedback: votes, recomputed trust, contested items and the topic owner's confirmation
(spec Serving > `kb_feedback`, Status lifecycle, Data flows > Feedback, Privacy pipeline).

One vote per principal per item, and each vote recomputes the item's trust from the record
(`compute_trust`). Once the distinct people among an item's human "wrong" votes reach the
configured threshold, an active item becomes contested and its topic owner is notified.
`set_contested` is the one way any path makes an item contested, each exactly when
`contested_by_votes` holds, and `settle_live` the one way an item leaving a dispute, a
supersession or a hold returns to active or contested; an item it returns to active has its
open `contested` notices dismissed. Agent votes move trust and never count toward the
threshold.
The topic owner confirms a contested item back to active, with its votes reset.

A feedback note is text that enters through a tool: it is redacted, cut to `NOTE_MAX`
characters and screened, and never embedded or classified. A flagged note is stored with
its vote as `injection_suspect`, shown only in review and `kb status`, and the vote counts.

It imports nothing from `ingest`, `disputes` or `serving`, so `disputes` imports it at
module top without a cycle.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel

from hivewise_core.errors import BudgetExhausted, NotAuthorised, NotFound, StoreError
from hivewise_core.ingest_context import (
    INGEST_READER,
    IngestContext,
    audit,
    audit_skipped,
    dismiss_item_notices,
    erased_person,
    has_open_notice,
    notice_for_item,
    post_notice,
)
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.owners import OwnersFile, Routing, route
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.privacy.redact import redact_text
from hivewise_core.privacy.screen import screen_chunk
from hivewise_core.records import NoticeKind, Principal, Vote
from hivewise_core.schema import LIVE_STATUSES, Item, Kind, Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import SEARCH_MAX, Reader, SearchQuery, Store
from hivewise_core.trust import compute_trust

NOTE_MAX = 500  # the most characters of a feedback note kept, after redaction


class FeedbackResult(BaseModel):
    """A kb_feedback result: the item's trust and status after the vote, whether it is now
    contested, and whether the vote's note was flagged as injection_suspect."""

    item_id: str
    trust: float
    status: Status
    contested: bool
    flagged: bool


def _row(store: Store, item_id: str) -> Item:
    """The item as core reads it, whatever its scope; NotFound when it has no row."""
    item = store.get(item_id, INGEST_READER)
    if item is None:
        raise NotFound(item_id)
    return item


def _routing(store: Store, item: Item, context: IngestContext) -> Routing:
    """The topic owner `route` finds for the item, over its topics in its own scope."""
    scope = str(item.core.scope)
    return route(
        topics=item.core.topics,
        scope=scope,
        item_scopes=[scope],
        owners=context.owners,
        graph=context.graph,
        store=store,
    )


def contested_by_votes(store: Store, item_id: str, *, context: IngestContext) -> bool:
    """Whether the distinct people among the item's human "wrong" votes reach the context's
    contested threshold. Agent votes never count."""
    people = {
        vote.principal.person_id
        for vote in store.list_votes(item_id)
        if vote.value == "wrong"
        and vote.principal.kind == "human"
        and vote.principal.person_id is not None
    }
    return len(people) >= context.contested_threshold


def set_contested(
    store: Store,
    item: Item,
    *,
    context: IngestContext,
    actor: str,
    audit_action: str = "contest",
    valid_to: Literal["clear"] | None = None,
    flags: Sequence[str] | None = None,
) -> None:
    """Make the item contested, audited `audit_action`, and notify its topic owner
    (`notify_contested_owner`).

    The one way an item becomes contested: each caller calls it exactly when
    `contested_by_votes` holds. `valid_to` and `flags`, when given, are written in the same
    `update_state`. The owner is the one `route` finds for the item's topics in its scope,
    always a reader of it, and each expert routing skipped is audited `expert_skipped`. The
    owner gets a `contested` notice unless an undismissed one about the item already waits
    for them, so an owner who changed since an earlier contest is notified afresh; with no
    owner, none is written. It opens no batch: every caller is inside one.
    """
    store.update_state(
        item.core.id,
        status=Status.CONTESTED,
        valid_to=valid_to,
        flags=flags,
        audit_action=audit_action,
        actor=actor,
    )
    notify_contested_owner(store, item, context=context, actor=actor)


def notify_contested_owner(store: Store, item: Item, *, context: IngestContext, actor: str) -> None:
    """Tell the contested item's topic owner, as `set_contested` does.

    The owner is the one `route` finds for the item's topics in its scope, and each expert
    routing skipped is audited `expert_skipped`. An owner erased since the graph was read is
    routed past, in the graph without them (ruling R10-1). No notice is written with no
    owner, or when an undismissed `contested` notice about the item already waits for the
    owner. It opens no batch.
    """
    routing = _routing(store, item, context)
    # Each pass removes one person, so it ends.
    while routing.owner is not None and erased_person(store, routing.owner):
        context = dataclasses.replace(context, graph=context.graph.without(routing.owner))
        routing = _routing(store, item, context)
    audit_skipped(store, routing, context=context, actor=actor)
    owner = routing.owner
    if owner is None or has_open_notice(store, item.core.id, NoticeKind.CONTESTED, recipient=owner):
        return
    notice = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient=owner, now=context.now())
    post_notice(store, notice, graph=context.graph, scope=str(item.core.scope), actor=actor)


def settle_live(
    store: Store,
    item: Item,
    *,
    context: IngestContext,
    actor: str,
    audit_action: str | None = None,
    valid_to: Literal["clear"] | None = None,
    flags: Sequence[str] | None = None,
) -> None:
    """Return an item leaving a dispute, a supersession or a hold to active, or to contested
    when `contested_by_votes` holds: the one place that rule is written.

    Contested goes through `set_contested`, which notifies the topic owner. Active is written
    with `valid_to` and `flags` in one `update_state`, unless the item is active already (a
    predecessor `store.forget` restored), and then every undismissed `contested` notice
    about it is dismissed, whoever it went to: an active item is no one's to confirm.
    `audit_action` audits the write either way; without one, a contest is audited `contest`
    and a return to active `update_state`. It opens no batch: every caller is inside one.
    """
    if contested_by_votes(store, item.core.id, context=context):
        set_contested(
            store,
            item,
            context=context,
            actor=actor,
            audit_action=audit_action or "contest",
            valid_to=valid_to,
            flags=flags,
        )
        return
    if item.status is not Status.ACTIVE:
        store.update_state(
            item.core.id,
            status=Status.ACTIVE,
            valid_to=valid_to,
            flags=flags,
            audit_action=audit_action or "update_state",
            actor=actor,
        )
    dismiss_item_notices(store, item.core.id, NoticeKind.CONTESTED, now=context.now(), actor=actor)


# The principal-id prefixes a token's principal carries, before its token id.
_TOKEN_PRINCIPALS = ("agent:", "bot:")


def _gone(store: Store, principal: Principal) -> bool:
    """Whether the principal may no longer vote: its person is erased (`erased_person`), or
    its id is `agent:<token id>` or `bot:<token id>` of a stored token since revoked."""
    if erased_person(store, principal.person_id):
        return True
    for prefix in _TOKEN_PRINCIPALS:
        if principal.id.startswith(prefix):
            token = store.get_token(principal.id.removeprefix(prefix))
            return token is not None and token.revoked_at is not None
    return False


def _live(item: Item) -> Item:
    """The item, if it is live; StoreError naming its status otherwise."""
    if item.status not in LIVE_STATUSES:
        raise StoreError(f"feedback takes a live item; {item.core.id} is {item.status.value}")
    return item


def _screened(
    note: str | None,
    *,
    completer: Completer,
    budget: TokenBudget,
    blocklist: Sequence[str],
) -> tuple[str | None, bool]:
    """The note as it is stored, redacted then cut to NOTE_MAX, and whether the screen
    flagged it; (None, False) for no note. BudgetExhausted, with no call, once the budget
    is spent."""
    if note is None:
        return None, False
    text = redact_text(note, blocklist=blocklist).text[:NOTE_MAX]
    if budget.exhausted:
        raise BudgetExhausted("screen")
    return text, screen_chunk(text, completer=completer, budget=budget).flagged


def kb_feedback(
    store: Store,
    *,
    item_id: str,
    principal: Principal,
    value: Literal["helpful", "wrong"],
    note: str | None = None,
    reader: Reader,
    screen_completer: Completer,
    screen_budget: TokenBudget,
    blocklist: Sequence[str],
    context: IngestContext,
    actor: str,
) -> FeedbackResult:
    """Record `principal`'s vote on the item, replacing its earlier one, and recompute the
    item's trust from the record.

    An item `reader` cannot read raises `NotFound`, as an absent one does, so the refusal
    reveals nothing; one that exists is audited `refused_feedback` first. So does a
    candidate in a scope the reader reads: a review queue is its reviewer's alone, and no
    vote may tell a co-member that an id waits in one. So does an open question, whatever
    its status: votes never make a question contested, and it leaves the open set only by
    closing or by withdrawal. A readable item that is not live
    (superseded, held, retracted) raises `StoreError` before any write. A note is redacted,
    cut to NOTE_MAX and screened before any write and outside any batch, since the screen
    may be a model call; a flagged note is stored with its vote as injection_suspect, and
    the vote still counts. The vote, the trust and, for a human's "wrong" vote that brings
    an active item's distinct human "wrong" votes to the threshold, the contest and its
    notice are then written in one batch. A principal gone during the screen call (its
    person erased, or its token revoked: `_gone`, read in that batch) writes nothing: it is
    audited `refused_feedback` after the batch and answered `NotFound`, as an unreadable
    item is.
    """
    item = store.get(item_id, reader)
    if item is None or item.status is Status.CANDIDATE or item.core.kind is Kind.OPEN_QUESTION:
        unrestricted = Reader(person_id=actor, scopes=None)
        if item is not None or store.get(item_id, unrestricted) is not None:
            # Before the raise and outside any batch, so the refusal's audit stands.
            audit(store, action="refused_feedback", item_id=item_id, actor=actor, now=context.now())
        raise NotFound(item_id)
    _live(item)
    stored_note, flagged = _screened(
        note, completer=screen_completer, budget=screen_budget, blocklist=blocklist
    )
    with store.batch():
        # Read again under the write lock: the item may have changed during the screen call.
        current = _live(_row(store, item_id))
        # A voter erased, or a token revoked, during the screen call writes nothing.
        refused = _gone(store, principal)
        if not refused:
            store.record_vote(
                item_id,
                principal,
                value,
                stored_note,
                flags=[INJECTION_SUSPECT] if flagged else [],
                actor=actor,
            )
            votes = store.list_votes(item_id)
            updated = store.update_state(
                item_id,
                trust=compute_trust(current, votes, authority=context.source_authority),
                actor=actor,
            )
            if (
                value == "wrong"
                and principal.kind == "human"
                and updated.status is Status.ACTIVE
                and contested_by_votes(store, item_id, context=context)
            ):
                set_contested(store, updated, context=context, actor=actor)
                updated = _row(store, item_id)
    if refused:
        # Outside any batch, so the refusal's audit stands; answered as an unreadable item.
        audit(store, action="refused_feedback", item_id=item_id, actor=actor, now=context.now())
        raise NotFound(item_id)
    return FeedbackResult(
        item_id=item_id,
        trust=updated.trust,
        status=updated.status,
        contested=updated.status is Status.CONTESTED,
        flagged=flagged,
    )


_NOT_OWNER = "not the item's topic owner"


def confirm(
    store: Store, item_id: str, *, person_id: str, context: IngestContext, actor: str
) -> Item:
    """The topic owner confirms a contested item: it returns to active, its votes reset;
    the item as written.

    `NotFound` for an absent item. A person who cannot read the item's scope gets
    `NotAuthorised` before its status is looked at, so they learn nothing of it; a reader
    who is not the owner `route` finds for its topics in its scope gets it too; each is
    audited `refused_confirm`, before the raise and outside any batch. An item that is not
    contested raises `StoreError`. One batch then clears the votes, writes the item active
    at the trust it has with none (audited `confirm`) and dismisses every undismissed
    `contested` notice about it, whoever it went to: a failure leaves the item contested
    with its votes and its notice, and a later contest notifies afresh.
    """
    item = _row(store, item_id)
    scope = str(item.core.scope)
    now = context.now()
    if not context.graph.can_read(person_id, scope):
        audit(store, action="refused_confirm", item_id=item_id, actor=actor, now=now)
        raise NotAuthorised(_NOT_OWNER)
    if item.status is not Status.CONTESTED:
        raise StoreError(f"confirm takes a contested item; {item_id} is {item.status.value}")
    if person_id != _routing(store, item, context).owner:
        audit(store, action="refused_confirm", item_id=item_id, actor=actor, now=now)
        raise NotAuthorised(_NOT_OWNER)
    with store.batch():
        store.clear_votes(item_id, actor=actor)
        confirmed = store.update_state(
            item_id,
            status=Status.ACTIVE,
            trust=compute_trust(item, [], authority=context.source_authority),
            audit_action="confirm",
            actor=actor,
        )
        dismiss_item_notices(store, item_id, NoticeKind.CONTESTED, now=now, actor=actor)
    return confirmed


def unlisted_contested(
    store: Store, *, owners: OwnersFile, graph: ScopeGraph, reader: Reader
) -> list[Item]:
    """The contested items in the reader's scopes with no eligible listed expert, by id.

    An expert `owners` lists for an item's topics is eligible when they can read its scope
    (spec Topic owners). A fallback owner from routing can only confirm, so these are the
    items `kb status` shows an admin, who can retract them (spec Data flows > Feedback).
    """
    scopes = None if reader.scopes is None else set(reader.scopes)
    query = SearchQuery(scopes=scopes, statuses={Status.CONTESTED}, k=SEARCH_MAX)
    unlisted = [
        hit.item
        for hit in store.search(query, reader)
        if not any(
            graph.can_read(expert, str(hit.item.core.scope))
            for expert in owners.experts_for(hit.item.core.topics)
        )
    ]
    return sorted(unlisted, key=lambda item: item.core.id)


def flagged_notes(store: Store, *, reader: Reader) -> list[tuple[Item, Vote]]:
    """Every vote whose note was flagged injection_suspect, on a live item the reader can
    read, with its item, by item id and then principal id.

    A flagged note is shown only in review and `kb status` (spec Privacy pipeline), so the
    store's `flagged_votes` reads every one, with no cap like a search's k.
    """
    scopes = None if reader.scopes is None else sorted(reader.scopes)
    items: dict[str, Item | None] = {}
    found: list[tuple[Item, Vote]] = []
    for vote in store.flagged_votes(scopes):
        if vote.item_id not in items:
            items[vote.item_id] = store.get(vote.item_id, reader)
        item = items[vote.item_id]
        if item is not None:
            found.append((item, vote))
    return found
