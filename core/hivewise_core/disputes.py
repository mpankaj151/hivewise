"""Disputes: opening, joining and leaving them, who takes part, routing them again, ruling on
them, serving their sides, and adopting an M2b store's legacy disagreement pairs (spec
Disputes and rulings, Status lifecycle, Topic owners).

A same-scope contradiction makes both items disputed and opens a dispute for the topic owner,
or joins the open one either item is in; an item is in at most one open dispute, since two
that meet merge into the earlier one. Supersession and withdrawal remove an item from its
dispute, and a dispute left with one member closes, unruled; the owner's ruling closes it
with the ruling. Serving reads a dispute's sides from its record, and only those a reader can
read and a search could return.

It imports nothing from `ingest` or `serving` (`serving` imports `ingest`, which imports this
module), only the leaf `ingest_context`, `feedback`, whose `settle_live` is the one way a
member leaving a dispute returns to active or contested, and `matching`, for a ruling's step
7. Every function writes plain store calls and opens no batch, except `rule`, which opens one
for its writes and then runs step 7, which opens its own, and `reroute_open_disputes` and
`adopt_legacy_disagreements`, which open one per dispute or pair; so none of them is ever
called inside a batch.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

from hivewise_core.errors import NotAuthorised, NotFound, RulingBlocked
from hivewise_core.feedback import settle_live
from hivewise_core.ingest_context import (
    DISAGREEMENT,
    INGEST_READER,
    KB_RULE_HARVESTER_ID,
    IngestContext,
    audit,
    audit_skipped,
    dismiss_item_notices,
    erased_person,
    servable,
    tombstoned,
)
from hivewise_core.matching import match_deferring
from hivewise_core.owners import Routing, route
from hivewise_core.privacy.redact import redact_text
from hivewise_core.records import Dispute, NoticeKind
from hivewise_core.schema import (
    EXCERPT_MAX,
    Approval,
    Author,
    Item,
    Kind,
    LinkType,
    Scope,
    SignedCore,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader, Store
from hivewise_core.trust import compute_trust


def _row(store: Store, item_id: str) -> Item:
    """The item as ingest reads it, whatever its scope; NotFound when it has no row."""
    item = store.get(item_id, INGEST_READER)
    if item is None:
        raise NotFound(item_id)
    return item


def _route(store: Store, *, topics: Iterable[str], scope: str, context: IngestContext) -> Routing:
    """What `route` finds for `topics` in `scope`; it writes nothing.

    The dispute's items are all in `scope`, so that is the one item scope an expert must read.
    """
    return route(
        topics=list(dict.fromkeys(topics)),
        scope=scope,
        item_scopes=[scope],
        owners=context.owners,
        graph=context.graph,
        store=store,
    )


def open_or_join(store: Store, a: Item, b: Item, *, context: IngestContext, actor: str) -> Dispute:
    """Record that `a` and `b`, two items in one scope, contradict; the dispute holding both.

    If either is in an open dispute the other joins it, named once. Two different open
    disputes merge into the earlier-opened one, and the later is closed with no ruling.
    Otherwise a dispute opens for the owner `route` finds on both items' topics, each skipped
    expert audited `expert_skipped`; while that owner is erased (`erased_person`, a person
    erased since `context.graph` was read), it is routed again in the graph without them,
    and the dispute opens with the owner found, who may be None and waits for
    `reroute_open_disputes`. Both items become disputed (audited `dispute`) unless
    they already are; a contested item keeps its votes. It reads the items' states from the
    store, so callers may pass them as they were before this batch's writes.
    """
    scope = str(a.core.scope)
    if str(b.core.scope) != scope:
        raise ValueError("a dispute's items share one scope")
    found: dict[str, Dispute] = {}
    for item in (a, b):
        for dispute in store.list_disputes(item_id=item.core.id, open_only=True):
            found.setdefault(dispute.id, dispute)
    now = context.now()
    if found:
        target, *later = sorted(found.values(), key=lambda d: (d.opened_at, d.id))
        for other in later:
            store.close_dispute(other.id, closed_at=now, ruling_id=None, actor=actor)
        members = [
            *target.item_ids,
            *(member for other in later for member in other.item_ids),
            a.core.id,
            b.core.id,
        ]
        joined = list(dict.fromkeys(members))
        dispute = target
        if joined != target.item_ids:
            dispute = store.update_dispute(target.id, item_ids=joined, actor=actor)
    else:
        topics = [*a.core.topics, *b.core.topics]
        routing = _route(store, topics=topics, scope=scope, context=context)
        # An owner erased since the graph was read is routed past, in the graph without
        # them; each pass removes one person, so it ends (ruling R10-1).
        while routing.owner is not None and erased_person(store, routing.owner):
            context = dataclasses.replace(context, graph=context.graph.without(routing.owner))
            routing = _route(store, topics=topics, scope=scope, context=context)
        audit_skipped(store, routing, context=context, actor=actor)
        dispute = Dispute(
            id=new_item_id(),
            scope=scope,
            item_ids=[a.core.id, b.core.id],
            owner=routing.owner,
            opened_at=now,
        )
        store.open_dispute(dispute, actor=actor)
    for item in (a, b):
        if _row(store, item.core.id).status is not Status.DISPUTED:
            store.update_state(
                item.core.id, status=Status.DISPUTED, audit_action="dispute", actor=actor
            )
    return dispute


def leave_open_disputes(
    store: Store, item_id: str, *, context: IngestContext, actor: str
) -> tuple[list[str], list[str]]:
    """Remove the item from every open dispute it is in: (left, closed), dispute ids.

    A dispute left with one member closes with no ruling, and that member, while it is still
    disputed, returns to active, or to contested if its distinct human wrong votes meet the
    threshold (spec Status lifecycle), which notifies its topic owner (`settle_live`); one
    returned to active has its open `contested` notices dismissed.
    The item's own row is never read or written: it may already be superseded, retracted,
    held or gone.
    """
    left: list[str] = []
    closed: list[str] = []
    for dispute in store.list_disputes(item_id=item_id, open_only=True):
        remaining = [member for member in dispute.item_ids if member != item_id]
        if remaining:
            store.update_dispute(dispute.id, item_ids=remaining, actor=actor)
        left.append(dispute.id)
        if len(remaining) > 1:
            continue
        store.close_dispute(dispute.id, closed_at=context.now(), ruling_id=None, actor=actor)
        closed.append(dispute.id)
        for survivor_id in remaining:
            survivor = store.get(survivor_id, INGEST_READER)
            if survivor is None or survivor.status is not Status.DISPUTED:
                continue
            settle_live(
                store, survivor, context=context, audit_action="dispute_closed", actor=actor
            )
    return left, closed


def dispute_participants(dispute: Dispute, *, store: Store, graph: ScopeGraph) -> list[str]:
    """The owner and every member's linked author, each once, who can read the dispute's scope.

    A linked author of a team item need not read its scope (the spec's note on dispute
    threads), so one who cannot is left out, as is an owner who no longer can.
    """
    people: list[str | None] = [dispute.owner]
    for member_id in dispute.item_ids:
        member = store.get(member_id, INGEST_READER)
        if member is not None:
            people.append(member.core.author.person_id)
    return [
        person
        for person in dict.fromkeys(people)
        if person is not None and graph.can_read(person, dispute.scope)
    ]


def reroute_open_disputes(store: Store, *, context: IngestContext, actor: str) -> list[Dispute]:
    """Route again every open dispute whose owner is none, unknown to the graph or no longer a
    reader of its scope; the disputes whose owner changed, as updated.

    Routing runs as when the dispute opened, over its members' topics. A dispute is updated
    only when the owner found differs from the stored one, and only then is each skipped
    expert audited `expert_skipped`, in one batch per dispute with its update: one that routes
    to no one again is neither rewritten nor reported, and a read-only command's run on an
    unchanged store appends nothing. It opens a batch, so it is never called inside one.
    """
    updated: list[Dispute] = []
    for dispute in store.list_disputes(open_only=True):
        if dispute.owner is not None and dispute.owner in context.graph.readers_of(dispute.scope):
            continue
        members = (store.get(member_id, INGEST_READER) for member_id in dispute.item_ids)
        topics = [topic for member in members if member is not None for topic in member.core.topics]
        routing = _route(store, topics=topics, scope=dispute.scope, context=context)
        owner = routing.owner
        if owner == dispute.owner:
            continue
        # The skips are audited with the update they explain, or not at all.
        with store.batch():
            audit_skipped(store, routing, context=context, actor=actor)
            rerouted = store.update_dispute(
                dispute.id, owner="clear" if owner is None else owner, actor=actor
            )
        updated.append(rerouted)
    return updated


class RulingOutcome(StrEnum):
    KEEP = "keep"
    REPLACE = "replace"
    CONTEXTS = "contexts"


class RulingResult(BaseModel):
    dispute_id: str
    ruling_id: str
    outcome: RulingOutcome
    superseded: list[str]


_RULING_BLOCKED = (
    "the ruling's claim is blocked by a tombstone in this scope: a forget --everyone or the "
    "ruler's own forget of the same claim stands"
)


def rule(
    store: Store,
    dispute_id: str,
    *,
    outcome: RulingOutcome,
    owner: str,
    claim: str | None = None,
    keep_id: str | None = None,
    context: IngestContext,
    blocklist: Sequence[str],
    actor: str,
) -> RulingResult:
    """The topic owner settles an open dispute: keep one member, replace every member with
    `claim`, or rule that they hold in different contexts, refined by `claim` (spec Disputes
    and rulings).

    It refuses, writing nothing, a dispute that is not open or names a member without a row
    (`NotFound`, naming the dispute), and a keep_id outside the dispute or an empty claim
    (`ValueError`). Anyone but the dispute's owner, and an owner who no longer reads its
    scope, gets `NotAuthorised`, audited `refused_rule` once per member: a ruling is a
    server-side approval, whose approver must read the scope now.

    The ruling is a decision item the owner wrote and approved, unsigned: the kept claim
    verbatim, or `claim` as the deterministic rules and `blocklist` redact it. Its one source
    is the ruling, captured now, so a retraction tombstone never blocks it; a forget one, for
    everyone or by the owner, does, and then nothing is written, `RulingBlocked` says why and
    every member is audited `reject_tombstone`. The ruling skips merge and classification
    and is written in one batch with its links: keep and replace supersede every member and
    dismiss its open `contested` notices, different contexts refine each and return it to
    active, its open `contested` notices dismissed, or to contested when its votes meet the
    threshold (`settle_live`, which notifies its topic owner); the dispute closes
    with the ruling. Step 7 still runs, after that batch has committed: the ruling is
    proposed to the open questions it answers (`match_deferring`), and a failure there is
    audited `match_deferred`, never raised. It opens batches, so it is never called inside
    one.
    """
    dispute = store.get_dispute(dispute_id)
    if dispute is None or dispute.closed_at is not None:
        raise NotFound(dispute_id)
    members: list[Item] = []
    for member_id in dispute.item_ids:
        member = store.get(member_id, INGEST_READER)
        if member is None:  # forgotten through store.forget, which leaves the dispute as it is
            raise NotFound(dispute_id)
        members.append(member)
    now = context.now()
    if owner != dispute.owner or not context.graph.can_read(owner, dispute.scope):
        for member_id in dispute.item_ids:
            audit(store, action="refused_rule", item_id=member_id, actor=actor, now=now)
        raise NotAuthorised("not the dispute's owner")
    if outcome is RulingOutcome.KEEP:
        kept = next((member for member in members if member.core.id == keep_id), None)
        if kept is None:
            raise ValueError("the item to keep is not in the dispute")
        text, project = kept.core.claim, kept.core.project
    else:
        if claim is None or not claim.strip():
            raise ValueError("claim must not be empty")
        text = redact_text(claim, blocklist=blocklist).text
        projects = {member.core.project for member in members}
        project = projects.pop() if len(projects) == 1 else None
    ruling = _ruling_item(
        dispute,
        members,
        text=text,
        project=project,
        owner=owner,
        store=store,
        authority=context.source_authority,
        now=now,
    )
    superseded: list[str] = []
    try:
        with store.batch():
            if tombstoned(store, ruling):
                raise RulingBlocked(_RULING_BLOCKED)
            store.insert([ruling], actor=actor)
            for member in members:
                if outcome is RulingOutcome.CONTEXTS:
                    store.link(ruling.core.id, LinkType.REFINES, member.core.id, actor=actor)
                    settle_live(store, member, context=context, audit_action="rule", actor=actor)
                    continue
                store.update_state(
                    member.core.id,
                    status=Status.SUPERSEDED,
                    valid_to=max(member.core.valid_from, now),
                    audit_action="supersede",
                    actor=actor,
                )
                store.link(ruling.core.id, LinkType.SUPERSEDES, member.core.id, actor=actor)
                # No prompt to confirm it outlives a superseded item.
                dismiss_item_notices(
                    store, member.core.id, NoticeKind.CONTESTED, now=now, actor=actor
                )
                superseded.append(member.core.id)
            store.close_dispute(dispute_id, closed_at=now, ruling_id=ruling.core.id, actor=actor)
    except RulingBlocked:
        # The batch rolled back, so the rejections are audited after it.
        for member_id in dispute.item_ids:
            audit(store, action="reject_tombstone", item_id=member_id, actor=actor, now=now)
        raise
    match_deferring(store, ruling.core.id, context=context, actor=actor)
    return RulingResult(
        dispute_id=dispute_id, ruling_id=ruling.core.id, outcome=outcome, superseded=superseded
    )


def _ruling_item(
    dispute: Dispute,
    members: Sequence[Item],
    *,
    text: str,
    project: str | None,
    owner: str,
    store: Store,
    authority: Mapping[str, float],
    now: datetime,
) -> Item:
    """The ruling's decision item: `text` on every member's topics in the dispute's scope,
    written and approved by `owner` now, active at the trust `authority` gives a ruling."""
    person = store.get_person(owner)
    core = SignedCore(
        id=new_item_id(),
        kind=Kind.DECISION,
        claim=text,
        topics=sorted({topic for member in members for topic in member.core.topics}),
        project=project,
        scope=Scope.parse(dispute.scope),
        author=Author(
            person_id=owner,
            display_name=owner if person is None else person.display_name,
            harvester_id=KB_RULE_HARVESTER_ID,
        ),
        valid_from=now,
        valid_from_explicit=True,
        sources=[
            Source(
                type="ruling",
                link=f"dispute://{dispute.id}",
                excerpt=text[:EXCERPT_MAX],
                captured_at=now,
            )
        ],
        extraction_confidence=1.0,
        approval=Approval(approver=owner, approved_at=now),
    )
    unrated = Item(core=core, status=Status.ACTIVE)
    return unrated.model_copy(update={"trust": compute_trust(unrated, [], authority=authority)})


def open_dispute_of(store: Store, item: Item) -> Dispute | None:
    """The open dispute the item is in, or None; there is at most one.

    It asks only for disputes in the item's own scope, which is every member's, so a caller
    serving a restricted reader who can read the item never asks for every scope.
    """
    found = store.list_disputes(scopes=[str(item.core.scope)], item_id=item.core.id, open_only=True)
    return found[0] if found else None


def sides_for(
    store: Store,
    item: Item,
    *,
    reader: Reader,
    scope: str | None = None,
    as_of: datetime | None = None,
) -> list[Item]:
    """The other members of the item's open dispute that `reader` can read and a search in
    `scope` as of `as_of` could return, in the dispute's order; [] when it is in none."""
    dispute = open_dispute_of(store, item)
    if dispute is None:
        return []
    sides: list[Item] = []
    for member_id in dispute.item_ids:
        if member_id == item.core.id:
            continue
        member = store.get(member_id, reader)
        if member is not None and servable(member, scope=scope, as_of=as_of):
            sides.append(member)
    return sides


def legacy_disagreement_pairs(store: Store) -> list[tuple[str, str]]:
    """Every M2b disagreement pair not yet adopted, (smaller id, larger id), by ids; read-only.

    A pair is two live items in one scope, both flagged `disagreement`, each linked `related`
    to the other, neither named by any dispute, open or closed. An orphan flag, whose partner
    M2b left behind when it was superseded or forgotten, forms no pair.
    """
    flagged = {item.core.id: item for item in store.live_items_flagged(DISAGREEMENT)}

    def related(item: Item) -> set[str]:
        return {link.to_id for link in item.links if link.type is LinkType.RELATED}

    pairs = sorted(
        (one, other)
        for one, item in flagged.items()
        for other in related(item)
        if one < other
        and other in flagged
        and flagged[other].core.scope == item.core.scope
        and one in related(flagged[other])
    )
    named: dict[str, bool] = {}

    def disputed(item_id: str) -> bool:
        if item_id not in named:
            named[item_id] = bool(store.list_disputes(item_id=item_id, open_only=False))
        return named[item_id]

    return [(one, other) for one, other in pairs if not (disputed(one) or disputed(other))]


def adopt_legacy_disagreements(
    store: Store, *, context: IngestContext, actor: str
) -> list[Dispute]:
    """Adopt every legacy pair as a dispute; the disputes opened or joined, each once, as
    they stand after the last pair (spec: Solo mode after M3).

    The pairs are gathered before any write. Each is then adopted in one batch: `open_or_join`
    with the normal routing (a pair sharing an item with an earlier pair joins its dispute),
    and the `disagreement` flag removed from each of the two that still carries it, audited
    `adopt_disagreement`. A second run finds no pair and writes nothing.
    """
    pairs = legacy_disagreement_pairs(store)
    adopted: dict[str, None] = {}
    for one, other in pairs:
        with store.batch():
            # Re-read: an earlier pair's batch may have adopted one of these already.
            a, b = _row(store, one), _row(store, other)
            dispute = open_or_join(store, a, b, context=context, actor=actor)
            for item in (a, b):
                if DISAGREEMENT in item.flags:
                    store.update_state(
                        item.core.id,
                        flags=[flag for flag in item.flags if flag != DISAGREEMENT],
                        audit_action="adopt_disagreement",
                        actor=actor,
                    )
        adopted.setdefault(dispute.id)
    stored = (store.get_dispute(dispute_id) for dispute_id in adopted)
    return [dispute for dispute in stored if dispute is not None]
