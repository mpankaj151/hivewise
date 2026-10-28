"""Disputes: opening, joining and leaving them, who takes part, routing them again, serving
their sides, and adopting an M2b store's legacy disagreement pairs (spec Disputes and rulings,
Status lifecycle, Topic owners).

A same-scope contradiction makes both items disputed and opens a dispute for the topic owner,
or joins the open one either item is in; an item is in at most one open dispute, since two
that meet merge into the earlier one. Supersession and withdrawal remove an item from its
dispute, and a dispute left with one member closes, unruled. Serving reads a dispute's sides
from its record, and only those a reader can read and a search could return.

It imports nothing from `ingest` or `serving` (`serving` imports `ingest`, which imports this
module), only the leaf `ingest_context`. Every function writes plain store calls and opens no
batch, except `adopt_legacy_disagreements`, which opens one per pair and so is never called
inside a batch.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from hivewise_core.errors import NotFound
from hivewise_core.ingest_context import (
    DISAGREEMENT,
    INGEST_READER,
    IngestContext,
    audit,
    servable,
)
from hivewise_core.owners import route
from hivewise_core.records import Dispute
from hivewise_core.schema import Item, LinkType, Status, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader, Store


def _row(store: Store, item_id: str) -> Item:
    """The item as ingest reads it, whatever its scope; NotFound when it has no row."""
    item = store.get(item_id, INGEST_READER)
    if item is None:
        raise NotFound(item_id)
    return item


def _routed_owner(
    store: Store,
    *,
    topics: Iterable[str],
    scope: str,
    context: IngestContext,
    actor: str,
) -> str | None:
    """The owner `route` finds for `topics` in `scope`, auditing each expert it skipped.

    The dispute's items are all in `scope`, so that is the one item scope an expert must read.
    """
    routing = route(
        topics=list(dict.fromkeys(topics)),
        scope=scope,
        item_scopes=[scope],
        owners=context.owners,
        graph=context.graph,
        store=store,
    )
    for expert in routing.skipped:
        audit(
            store,
            action="expert_skipped",
            item_id=None,
            related_id=expert,
            actor=actor,
            now=context.now(),
        )
    return routing.owner


def open_or_join(store: Store, a: Item, b: Item, *, context: IngestContext, actor: str) -> Dispute:
    """Record that `a` and `b`, two items in one scope, contradict; the dispute holding both.

    If either is in an open dispute the other joins it, named once. Two different open
    disputes merge into the earlier-opened one, and the later is closed with no ruling.
    Otherwise a dispute opens for the owner `route` finds on both items' topics, each skipped
    expert audited `expert_skipped`. Both items become disputed (audited `dispute`) unless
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
        owner = _routed_owner(
            store,
            topics=[*a.core.topics, *b.core.topics],
            scope=scope,
            context=context,
            actor=actor,
        )
        dispute = Dispute(
            id=new_item_id(),
            scope=scope,
            item_ids=[a.core.id, b.core.id],
            owner=owner,
            opened_at=now,
        )
        store.open_dispute(dispute, actor=actor)
    for item in (a, b):
        if _row(store, item.core.id).status is not Status.DISPUTED:
            store.update_state(
                item.core.id, status=Status.DISPUTED, audit_action="dispute", actor=actor
            )
    return dispute


def _contested_by_votes(store: Store, item_id: str, *, context: IngestContext) -> bool:
    """Whether the distinct people among the item's human "wrong" votes reach the threshold.

    Agent votes never count.
    """
    people = {
        vote.principal.person_id
        for vote in store.list_votes(item_id)
        if vote.value == "wrong"
        and vote.principal.kind == "human"
        and vote.principal.person_id is not None
    }
    return len(people) >= context.contested_threshold


def leave_open_disputes(
    store: Store, item_id: str, *, context: IngestContext, actor: str
) -> tuple[list[str], list[str]]:
    """Remove the item from every open dispute it is in: (left, closed), dispute ids.

    A dispute left with one member closes with no ruling, and that member, while it is still
    disputed, returns to active, or to contested if its distinct human wrong votes meet the
    threshold (spec Status lifecycle). The item's own row is never read or written: it may
    already be superseded, retracted, held or gone.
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
            contested = _contested_by_votes(store, survivor_id, context=context)
            store.update_state(
                survivor_id,
                status=Status.CONTESTED if contested else Status.ACTIVE,
                audit_action="dispute_closed",
                actor=actor,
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

    Routing runs as when the dispute opened, over its members' topics, each skipped expert
    audited `expert_skipped`. A dispute is updated only when the owner found differs from
    the stored one, so one that routes to no one again is neither rewritten nor reported.
    """
    updated: list[Dispute] = []
    for dispute in store.list_disputes(open_only=True):
        if dispute.owner is not None and dispute.owner in context.graph.readers_of(dispute.scope):
            continue
        members = (store.get(member_id, INGEST_READER) for member_id in dispute.item_ids)
        topics = [topic for member in members if member is not None for topic in member.core.topics]
        owner = _routed_owner(
            store, topics=topics, scope=dispute.scope, context=context, actor=actor
        )
        if owner == dispute.owner:
            continue
        updated.append(
            store.update_dispute(dispute.id, owner="clear" if owner is None else owner, actor=actor)
        )
    return updated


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
