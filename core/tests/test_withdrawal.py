"""Withdrawal: retracting or forgetting an item unlinks it, takes it out of its disputes and
restores and re-checks what it superseded; only someone on the erasure authority list may do
either, never the routing fallback; co-contributors are notified from their own merged entries
only, and only when they read the item; a re-check that fails is deferred, never undoing the
erasure; and a notice is dismissed only by its recipient or the solo person."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from hivewise_core.classify import ClassifyRole
from hivewise_core.disputes import RulingOutcome, open_or_join, rule
from hivewise_core.errors import BudgetExhausted, NotAuthorised, NotFound, StoreError
from hivewise_core.ingest_context import IngestContext, notice_for_item
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage, data_payload
from hivewise_core.owners import OwnersEntry, OwnersFile, route
from hivewise_core.records import (
    Notice,
    NoticeKind,
    Person,
    Principal,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import Author, Item, Link, LinkType, Scope, Source, Status, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_core.testing.factories import (
    ALICE,
    ALICE_PERSON,
    BOB_PERSON,
    SOLO,
    T0,
    FakeClock,
    make_item,
)
from hivewise_core.withdrawal import (
    WithdrawalReport,
    can_erase,
    dismiss,
    forget_item,
    retract,
)
from hivewise_sqlite.store import SqliteStore

CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
CAROL_PERSON = Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme")
EVE_PERSON = Person(person_id="p5", display_name="Eve", admin=True)  # an admin in no team
ME_PERSON = Person(person_id="solo", display_name="Me", admin=True)  # the solo person
PERSONS = (ALICE_PERSON, BOB_PERSON, CAROL_PERSON)  # Bob (p2) reads only team:finance
ACME = Scope(kind="org", id="acme")  # wider than team:platform
JUNE1 = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
JUNE8 = datetime(2026, 6, 8, 9, 0, tzinfo=UTC)
JUNE15 = datetime(2026, 6, 15, 9, 0, tzinfo=UTC)
VOTERS = tuple(Principal(id=p, person_id=p, kind="human") for p in ("p1", "p3", "p4"))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    embedder = FakeEmbedder(dimension=64)
    if request.param == "memory":
        yield MemoryStore(embedder, clock=clock)
        return
    sqlite = SqliteStore(":memory:", embedder, clock=clock)
    yield sqlite
    sqlite.close()


class _Classifier:
    """A classify completer that answers `label` to every pair and records each pair's claims
    as (new, existing). With `fail_first`, the first call raises BudgetExhausted instead."""

    model_id = "recording"

    def __init__(self, label: str = "unrelated", *, fail_first: bool = False) -> None:
        self._label = label
        self._fail_first = fail_first
        self.pairs: list[tuple[str, str]] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        sides = json.loads(data_payload(prompt))
        self.pairs.append((sides["new"]["claim"], sides["existing"]["claim"]))
        if self._fail_first and len(self.pairs) == 1:
            raise BudgetExhausted("classify")
        return Completion(data={"label": self._label}, usage=Usage())


def _owners(*experts: str) -> OwnersFile:
    return OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=list(experts))])


def _context(
    clock: FakeClock,
    *,
    completer: _Classifier | None = None,
    persons: Sequence[Person] = PERSONS,
    owners: OwnersFile | None = None,
    extra: dict[str, list[str]] | None = None,
) -> IngestContext:
    """A context over `persons` on the store's clock; re-checks label every pair unrelated
    unless `completer` says otherwise."""
    return IngestContext(
        classifier=ClassifyRole(
            _Classifier() if completer is None else completer, TokenBudget("classify", None)
        ),
        shortlist_k=10,
        graph=ScopeGraph.from_persons(persons, extra=extra),
        owners=OwnersFile.empty() if owners is None else owners,
        now=clock,
    )


def _kept(
    store: Store,
    claim: str,
    *,
    status: Status = Status.ACTIVE,
    valid_to: datetime | None = None,
    **core: Any,
) -> Item:
    """An item already kept, by Alice in team:platform unless `core` says otherwise."""
    item = make_item(status, claim=claim, **core).model_copy(update={"valid_to": valid_to})
    store.insert([item], actor="ingest")
    return _got(store, item.core.id)


def _got(store: Store, item_id: str) -> Item:
    got = store.get(item_id, SOLO)
    assert got is not None
    return got


def _actions(store: Store, item_id: str) -> list[str]:
    return [event.action for event in store.query_audit(item_id=item_id)]


def _ids(count: int) -> list[str]:
    """Fresh item ids in ascending order, so a test can name the order re-checks run in."""
    return sorted(new_item_id() for _ in range(count))


def _no_tombstone(store: Store, item: Item) -> bool:
    secret = store.get_meta().secret
    keys: list[str | None] = [*author_keys(item.core.author), None]
    return all(store.has_tombstone(keyed_hash(secret, item.content_hash, k)) is None for k in keys)


# --- unlink, leave disputes, restore and re-check ---------------------------------------------


def test_retract_unlinks_leaves_the_dispute_and_the_survivor_returns_to_active(
    store: Store, clock: FakeClock
) -> None:
    completer = _Classifier()
    context = _context(clock, completer=completer)
    a = _kept(store, "Deploys freeze on Fridays.")
    b = _kept(store, "Deploys never freeze.")
    dispute = open_or_join(store, a, b, context=context, actor="t")
    store.link(a.core.id, LinkType.RELATED, b.core.id, actor="t")
    store.link(b.core.id, LinkType.REFINES, a.core.id, actor="t")
    clock.tick(hours=1)

    report = retract(store, a.core.id, person_id="p1", context=context, actor="p1")

    retracted = _got(store, a.core.id)
    assert (retracted.status, retracted.links) == (Status.RETRACTED, [])
    survivor = _got(store, b.core.id)
    assert (survivor.status, survivor.links) == (Status.ACTIVE, [])
    closed = store.get_dispute(dispute.id)
    assert closed is not None and (closed.closed_at, closed.ruling_id) == (clock.now, None)
    # b lost both links, so it is re-checked; a, retracted, is no neighbour of it any more.
    assert report == WithdrawalReport(
        item_id=a.core.id,
        unlinked=2,
        disputes_left=[dispute.id],
        disputes_closed=[dispute.id],
        restored=[],
        rechecked=[b.core.id],
        deferred=[],
        notified=[],
    )
    assert completer.pairs == []
    assert "retract" in _actions(store, a.core.id)


def test_withdrawn_superseder_restores_and_rechecks_its_predecessor(
    store: Store, clock: FakeClock
) -> None:
    # A chain a <- b <- c: b superseded a, c superseded b. Withdrawing b, its middle, restores a
    # and re-checks it, and its re-check against c, the newer head, re-links the chain. b is
    # superseded, so not live: it is withdrawn by forgetting it, as retraction takes only a
    # live item.
    completer = _Classifier("supersedes")
    context = _context(clock, completer=completer)
    a_id, b_id, c_id = _ids(3)
    a = _kept(
        store,
        "Deploys are on Mondays.",
        id=a_id,
        valid_from=JUNE1,
        status=Status.SUPERSEDED,
        valid_to=JUNE8,
    )
    _kept(
        store,
        "Deploys moved to Tuesdays.",
        id=b_id,
        valid_from=JUNE8,
        status=Status.SUPERSEDED,
        valid_to=JUNE15,
    )
    c = _kept(store, "Deploys moved to Wednesdays.", id=c_id, valid_from=JUNE15)
    store.link(b_id, LinkType.SUPERSEDES, a_id, actor="t")
    store.link(c_id, LinkType.SUPERSEDES, b_id, actor="t")

    erasure, report = forget_item(
        store, b_id, person_id="p1", everyone=False, context=context, actor="p1"
    )

    assert store.get(b_id, SOLO) is None
    predecessor = _got(store, a_id)
    assert (predecessor.status, predecessor.valid_to) == (Status.SUPERSEDED, JUNE15)
    head = _got(store, c_id)
    assert (head.status, head.links) == (
        Status.ACTIVE,
        [Link(type=LinkType.SUPERSEDES, to_id=a_id)],
    )
    # a returned to active first, then its re-check superseded it; c, re-checked after it,
    # has no live neighbour left to classify.
    assert erasure.restored == [a_id]
    assert (report.restored, report.rechecked, report.deferred) == ([a_id], [a_id, c_id], [])
    assert completer.pairs == [(a.core.claim, c.core.claim)]
    assert _actions(store, a_id)[-1] == "supersede"


def test_withdrawing_a_ruling_reopens_a_dispute_when_the_items_still_contradict(
    store: Store, clock: FakeClock
) -> None:
    completer = _Classifier("contradicts")
    context = _context(clock, completer=completer, owners=_owners("p1"))
    a_id, b_id = _ids(2)
    a = _kept(store, "Deploys freeze on Fridays.", id=a_id, topics=["deploy"])
    b = _kept(store, "Deploys never freeze.", id=b_id, topics=["deploy"])
    ruled_dispute = open_or_join(store, a, b, context=context, actor="t")
    clock.tick(hours=1)
    ruling = rule(
        store,
        ruled_dispute.id,
        outcome=RulingOutcome.REPLACE,
        owner="p1",
        claim="Deploys freeze on Fridays in December.",
        context=context,
        blocklist=(),
        actor="p1",
    )
    assert {_got(store, i).status for i in (a_id, b_id)} == {Status.SUPERSEDED}
    clock.tick(hours=1)

    report = retract(store, ruling.ruling_id, person_id="p1", context=context, actor="p1")

    assert _got(store, ruling.ruling_id).status is Status.RETRACTED
    assert sorted(report.restored) == [a_id, b_id] and report.rechecked == [a_id, b_id]
    for item_id in (a_id, b_id):
        member = _got(store, item_id)
        assert (member.status, member.valid_to) == (Status.DISPUTED, None)
    [reopened] = store.list_disputes(open_only=True)
    assert reopened.id != ruled_dispute.id
    assert (sorted(reopened.item_ids), reopened.owner) == ([a_id, b_id], "p1")
    # The ruled dispute stays closed with its ruling: the record of what was decided stands.
    settled = store.get_dispute(ruled_dispute.id)
    assert settled is not None and settled.ruling_id == ruling.ruling_id


@pytest.mark.parametrize("other", ["same_scope", "wider"])
@pytest.mark.parametrize("how", ["retract", "forget"])
def test_an_end_still_superseded_by_another_live_item_is_not_rechecked(
    store: Store, clock: FakeClock, other: str, how: str
) -> None:
    # Every pair is called contradicts, so a re-check of a against d would dispute them.
    completer = _Classifier("contradicts")
    context = _context(clock, completer=completer)
    a = _kept(
        store,
        "Deploys are on Mondays.",
        valid_from=JUNE1,
        status=Status.SUPERSEDED,
        valid_to=JUNE8,
    )
    b = _kept(store, "Deploys moved to Tuesdays.", valid_from=JUNE8)
    store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="t")
    if other == "same_scope":
        d = _kept(store, "Deploys are on Tuesdays now.", valid_from=JUNE8)
        store.link(d.core.id, LinkType.SUPERSEDES, a.core.id, actor="t")
    else:  # a wider item superseded a too, stored on a, the narrower end
        d = _kept(store, "Every team deploys on Tuesdays.", scope=ACME, valid_from=JUNE8)
        store.link(a.core.id, LinkType.SUPERSEDED_BY, d.core.id, actor="t")

    if how == "retract":
        report = retract(store, b.core.id, person_id="p1", context=context, actor="p1")
    else:
        _, report = forget_item(
            store, b.core.id, person_id="p1", everyone=False, context=context, actor="p1"
        )

    kept = _got(store, a.core.id)
    assert (kept.status, kept.valid_to) == (Status.SUPERSEDED, JUNE8)
    assert a.core.id not in report.restored and a.core.id not in report.rechecked
    assert completer.pairs == []  # a was b's only other end, so nothing was classified
    assert store.list_disputes(open_only=False) == []
    assert _got(store, d.core.id).status is Status.ACTIVE


def test_a_deferred_recheck_leaves_the_erasure_durable_and_continues(
    store: Store, clock: FakeClock
) -> None:
    completer = _Classifier(fail_first=True)
    context = _context(clock, completer=completer)
    a = _kept(store, "Deploys freeze on Fridays.")
    claims = ("Deploys need two approvals.", "Deploys run at noon.", "Deploys skip holidays.")
    first, second, third = (
        _kept(store, claim, id=end_id) for claim, end_id in zip(claims, _ids(3), strict=True)
    )
    store.link(a.core.id, LinkType.RELATED, first.core.id, actor="t")
    store.link(second.core.id, LinkType.REFINES, a.core.id, actor="t")
    store.link(a.core.id, LinkType.RELATED, third.core.id, actor="t")

    erasure, report = forget_item(
        store, a.core.id, person_id="p1", everyone=False, context=context, actor="p1"
    )

    assert store.get(a.core.id, SOLO) is None
    secret = store.get_meta().secret
    stone = store.has_tombstone(keyed_hash(secret, a.content_hash, "person:p1"))
    assert stone is not None and stone.kind is TombstoneKind.FORGET
    assert "forget" in _actions(store, a.core.id)
    # store.forget dropped the links itself, so the write phase had none left to unlink.
    assert (erasure.unlinked, report.unlinked) == (3, 0)
    # The first re-check (id order) hit the spent budget and was deferred; the others ran.
    assert report.deferred == [first.core.id]
    assert report.rechecked == [second.core.id, third.core.id]
    assert completer.pairs[0][0] == first.core.claim
    assert {new for new, _ in completer.pairs[1:]} == {second.core.claim, third.core.claim}
    assert _actions(store, first.core.id).count("recheck_deferred") == 1
    for end in (second, third):
        assert "recheck_deferred" not in _actions(store, end.core.id)
    assert {_got(store, end.core.id).status for end in (first, second, third)} == {Status.ACTIVE}


def test_a_restored_item_left_active_has_its_open_contested_notice_dismissed(
    store: Store, clock: FakeClock
) -> None:
    # A notice left from when a was contested would ask its owner to confirm an active item.
    context = _context(clock)
    a = _kept(
        store,
        "Deploys are on Mondays.",
        valid_from=JUNE1,
        status=Status.SUPERSEDED,
        valid_to=JUNE8,
    )
    b = _kept(store, "Deploys moved to Tuesdays.", valid_from=JUNE8)
    store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="t")
    stale = notice_for_item(a, kind=NoticeKind.CONTESTED, recipient="p1", now=clock.now)
    store.put_notice(stale, actor="t")
    clock.tick(hours=1)

    report = retract(store, b.core.id, person_id="p1", context=context, actor="p1")

    restored = _got(store, a.core.id)
    assert (restored.status, restored.valid_to) == (Status.ACTIVE, None)
    assert report.restored == [a.core.id] and report.rechecked == [a.core.id]
    assert store.list_notices("p1") == []
    assert store.get_notice(stale.id) == stale.replace(dismissed_at=clock.now)


def test_forget_restores_a_predecessor_contested_when_its_votes_meet_the_threshold(
    store: Store, clock: FakeClock
) -> None:
    # store.forget restores a predecessor to active itself; the withdrawal then contests it.
    context = _context(clock, owners=_owners("p1"))
    a = _kept(
        store,
        "Deploys are on Mondays.",
        valid_from=JUNE1,
        status=Status.SUPERSEDED,
        valid_to=JUNE8,
        topics=["deploy"],
    )
    b = _kept(store, "Deploys moved to Tuesdays.", valid_from=JUNE8, topics=["deploy"])
    store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="t")
    for voter in VOTERS:
        store.record_vote(a.core.id, voter, "wrong", actor="t")

    erasure, report = forget_item(
        store, b.core.id, person_id="p1", everyone=False, context=context, actor="p1"
    )

    assert erasure.restored == [a.core.id] and report.restored == [a.core.id]
    contested = _got(store, a.core.id)
    assert (contested.status, contested.valid_to) == (Status.CONTESTED, None)
    [notice] = store.list_notices("p1")
    assert (notice.kind, notice.item_id) == (NoticeKind.CONTESTED, a.core.id)


def test_retract_refuses_an_item_that_is_not_live(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    a = _kept(
        store,
        "Deploys are on Mondays.",
        valid_from=JUNE1,
        status=Status.SUPERSEDED,
        valid_to=JUNE8,
    )
    with pytest.raises(StoreError, match="superseded"):
        retract(store, a.core.id, person_id="p1", context=context, actor="p1")
    assert _got(store, a.core.id).status is Status.SUPERSEDED
    assert _no_tombstone(store, a)
    with pytest.raises(NotFound):
        retract(store, new_item_id(), person_id="p1", context=context, actor="p1")


# --- tombstones -------------------------------------------------------------------------------


def test_retraction_tombstones_carry_only_the_author_keys(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    a = _kept(store, "Deploys freeze on Fridays.")
    clock.tick(hours=1)
    retract(store, a.core.id, person_id="p1", context=context, actor="p1")
    secret = store.get_meta().secret
    assert author_keys(a.core.author) == ["person:p1", "name:alice"]
    for key in author_keys(a.core.author):
        stone = store.has_tombstone(keyed_hash(secret, a.content_hash, key))
        assert stone is not None
        assert (stone.item_id, stone.kind, stone.time) == (
            a.core.id,
            TombstoneKind.RETRACTION,
            clock.now,
        )
    assert store.has_tombstone(keyed_hash(secret, a.content_hash, None)) is None


def test_retract_never_downgrades_a_forget_tombstone(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    a = _kept(store, "Deploys freeze on Fridays.")
    secret = store.get_meta().secret
    person_key = keyed_hash(secret, a.content_hash, f"person:{a.core.author.person_id}")
    forgot = store.put_tombstone(new_item_id(), person_key, TombstoneKind.FORGET)
    clock.tick(hours=1)

    retract(store, a.core.id, person_id="p1", context=context, actor="p1")

    assert store.has_tombstone(person_key) == forgot  # kind, time and item id unchanged
    name_stone = store.has_tombstone(keyed_hash(secret, a.content_hash, "name:alice"))
    assert name_stone is not None
    assert (name_stone.kind, name_stone.time) == (TombstoneKind.RETRACTION, clock.now)


# --- authority --------------------------------------------------------------------------------


def test_forget_and_retract_need_authority_and_the_routing_fallback_grants_none(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)  # no listed experts
    target = _kept(store, "Deploys freeze on Fridays.", topics=["deploy"])
    for claim in ("Deploys need two approvals.", "Deploys run at noon."):
        _kept(store, claim, topics=["deploy"], author=CAROL)
    # Carol authors most of team:platform's deploy items, so routing falls back to her.
    fallback = route(
        topics=["deploy"],
        scope="team:platform",
        item_scopes=["team:platform"],
        owners=context.owners,
        graph=context.graph,
        store=store,
    )
    assert fallback.owner == "p3"

    with pytest.raises(NotAuthorised):
        retract(store, target.core.id, person_id="p3", context=context, actor="p3")
    with pytest.raises(NotAuthorised):
        forget_item(
            store, target.core.id, person_id="p3", everyone=False, context=context, actor="p3"
        )
    # The author may forget the item, but not for everyone.
    with pytest.raises(NotAuthorised):
        forget_item(
            store, target.core.id, person_id="p1", everyone=True, context=context, actor="p1"
        )
    actions = _actions(store, target.core.id)
    assert (actions.count("refused_retract"), actions.count("refused_forget")) == (1, 2)
    assert _got(store, target.core.id).status is Status.ACTIVE
    assert _no_tombstone(store, target)

    retract(store, target.core.id, person_id="p1", context=context, actor="p1")
    assert _got(store, target.core.id).status is Status.RETRACTED


def test_can_erase_follows_the_authority_list(store: Store, clock: FakeClock) -> None:
    # Bob (p2) is listed but reads only team:finance; Carol (p3) is listed and reads the scope.
    context = _context(clock, persons=(*PERSONS, EVE_PERSON), owners=_owners("p2", "p3"))
    team_item = make_item(claim="Deploys freeze on Fridays.", topics=["deploy"])  # Alice's

    def erases(item: Item, person_id: str, everyone: bool, graph: ScopeGraph) -> bool:
        return can_erase(
            store, item, person_id=person_id, owners=context.owners, graph=graph, everyone=everyone
        )

    graph = context.graph
    table = {
        ("p1", False): True,  # the author
        ("p1", True): False,  # an author is no listed expert
        ("p2", False): False,  # a listed expert who cannot read the scope
        ("p2", True): False,
        ("p3", False): True,  # an eligible listed expert
        ("p3", True): True,
        ("p5", False): True,  # an admin
        ("p5", True): True,
        ("p9", False): False,  # anyone else
    }
    for (person_id, everyone), allowed in table.items():
        assert erases(team_item, person_id, everyone, graph) is allowed, (person_id, everyone)

    # The person in a person scope, even for an item another author wrote, but not for everyone.
    carols = make_item(claim="My deploy notes.", scope=Scope(kind="person", id="p3"), topics=[])
    assert erases(carols, "p3", False, graph) and not erases(carols, "p3", True, graph)
    assert not erases(carols, "p2", False, graph)
    # A person scope whose sole reader was granted it (the solo install's [solo] scope), for
    # an item another author wrote; with a second reader granted it, neither is that person.
    solo_scope = Scope(kind="person", id="solo")
    solos = make_item(claim="Solo notes.", scope=solo_scope, topics=[])  # Alice's
    granted = ScopeGraph.from_persons(PERSONS, extra={"p3": [str(solo_scope)]})
    assert erases(solos, "p3", False, granted) and not erases(solos, "p2", False, granted)
    shared = ScopeGraph.from_persons(
        PERSONS, extra={"p2": [str(solo_scope)], "p3": [str(solo_scope)]}
    )
    assert not erases(solos, "p3", False, shared)


def test_a_listed_expert_who_cannot_read_the_scope_may_neither_retract_nor_forget_for_everyone(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock, persons=(ALICE_PERSON, BOB_PERSON), owners=_owners("p2"))
    item = _kept(store, "Deploys freeze on Fridays.", topics=["deploy"])
    with pytest.raises(NotAuthorised):
        retract(store, item.core.id, person_id="p2", context=context, actor="p2")
    with pytest.raises(NotAuthorised):
        forget_item(store, item.core.id, person_id="p2", everyone=True, context=context, actor="p2")
    actions = _actions(store, item.core.id)
    assert "refused_retract" in actions and "refused_forget" in actions
    assert _got(store, item.core.id).status is Status.ACTIVE
    assert _no_tombstone(store, item)


# --- co-contributor notices --------------------------------------------------------------------


@pytest.mark.parametrize("how", ["retract", "forget"])
def test_co_contributor_notices_carry_only_their_own_entry_and_go_only_to_readers(
    store: Store, clock: FakeClock, how: str
) -> None:
    bob = Author(person_id="p2", display_name="Bob", harvester_id="h2")
    dave = Author(person_id="p4", display_name="Dave", harvester_id="h4")
    eve = Author(person_id="p5", display_name="Eve", harvester_id="h5")
    persons = (
        ALICE_PERSON,
        Person(person_id="p2", display_name="Bob", teams=["platform"], org="acme"),
        Person(person_id="p3", display_name="Carol", teams=["finance"], org="acme"),
        Person(person_id="p4", display_name="Dave", teams=["platform"], org="acme"),
        Person(person_id="p5", display_name="Eve", teams=["platform"], org="acme", admin=True),
    )
    context = _context(clock, persons=persons)
    item = _kept(store, "Deploys freeze on Fridays.")
    sources: dict[str, Source] = {}
    for author, corroborator in ((bob, "p2"), (CAROL, "p3"), (ALICE, None), (eve, "p5")):
        name = author.display_name.lower()
        sources[name] = Source(
            type="session",
            link=f"https://example.test/{name}",
            excerpt=f"{name} said so",
            captured_at=T0,
        )
        store.merge(
            item.core.id,
            new_item_id(),
            [sources[name]],
            corroborator,
            author=author,
            content_hash=item.content_hash,
            actor="t",
        )
    # Dave corroborates with no merged entry of his own.
    store.merge(
        item.core.id,
        new_item_id(),
        [],
        "p4",
        author=dave,
        content_hash=item.content_hash,
        actor="t",
    )
    clock.tick(hours=1)

    # Eve, an admin, runs it. Bob and Dave read the scope and Carol does not; Alice's own
    # restatement and Eve's own entry are no co-contributions to notify anyone of.
    if how == "retract":
        report = retract(store, item.core.id, person_id="p5", context=context, actor="p5")
    else:
        erasure, report = forget_item(
            store, item.core.id, person_id="p5", everyone=False, context=context, actor="p5"
        )
        assert erasure.co_contributors == ["p2", "p3", "p4", "p5"]

    assert report.notified == ["p2", "p4"]
    [to_bob] = store.list_notices("p2")
    assert to_bob == Notice(
        id=to_bob.id,
        recipient="p2",
        kind=NoticeKind.CO_CONTRIBUTOR,
        item_id=None,
        source_link=sources["bob"].link,
        excerpt=sources["bob"].excerpt,
        captured_at=sources["bob"].captured_at,
        created_at=clock.now,
    )
    [to_dave] = store.list_notices("p4")
    assert (to_dave.kind, to_dave.item_id, to_dave.created_at) == (
        NoticeKind.CO_CONTRIBUTOR,
        None,
        clock.now,
    )
    assert (to_dave.source_link, to_dave.excerpt, to_dave.captured_at) == (None, None, None)
    for notice in (to_bob, to_dave):
        assert item.core.claim not in notice.model_dump_json()
    for person_id in ("p1", "p3", "p5"):
        assert store.list_notices(person_id) == []


def test_forget_deletes_every_notice_naming_the_item(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    a = _kept(store, "Deploys freeze on Fridays.")
    for kind, recipient in ((NoticeKind.WIDER_CONFLICT, "p1"), (NoticeKind.CONTESTED, "p3")):
        store.put_notice(notice_for_item(a, kind=kind, recipient=recipient, now=T0), actor="t")
    forget_item(store, a.core.id, person_id="p1", everyone=False, context=context, actor="p1")
    assert store.notices_for(a.core.id) == []
    for person_id in ("p1", "p3"):
        assert store.list_notices(person_id, include_dismissed=True) == []


# --- dismissing a notice ----------------------------------------------------------------------


def test_only_the_recipient_or_the_solo_person_may_dismiss_a_notice(
    store: Store, clock: FakeClock
) -> None:
    ctx = _context(clock, persons=(*PERSONS, ME_PERSON))
    item = _kept(store, "Deploys freeze on Fridays.")
    notice = notice_for_item(item, kind=NoticeKind.WIDER_CONFLICT, recipient="p2", now=T0)
    store.put_notice(notice, actor="t")
    clock.tick(hours=1)
    now = clock.now

    with pytest.raises(NotAuthorised):
        dismiss(store, notice.id, person_id="p3", context=ctx, actor="p3")  # p3 is no admin
    assert store.list_notices("p2") == [notice]
    assert any(e.action == "refused_dismiss" for e in store.query_audit(item_id=notice.id))
    assert dismiss(store, notice.id, person_id="p2", context=ctx, actor="p2").dismissed_at == now
    assert store.list_notices("p2") == []
    # The solo person is the admin, and may dismiss a notice addressed to anyone.
    other = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p3", now=T0)
    store.put_notice(other, actor="t")
    assert dismiss(store, other.id, person_id="solo", context=ctx, actor="solo").dismissed_at == now
    with pytest.raises(NotFound):
        dismiss(store, "01NOSUCHNOTICE0000000000AA", person_id="p2", context=ctx, actor="p2")
