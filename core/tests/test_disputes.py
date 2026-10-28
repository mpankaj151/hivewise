"""Disputes: a same-scope contradiction opens or joins one for the topic owner, leaving one
closes a pair, its participants are readers only, routing runs again for an ineligible owner,
and an M2b store's legacy disagreement pairs are adopted once."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import pytest

from hivewise_core.classify import ClassifyRole
from hivewise_core.disputes import (
    adopt_legacy_disagreements,
    dispute_participants,
    leave_open_disputes,
    legacy_disagreement_pairs,
    open_or_join,
    reroute_open_disputes,
)
from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import DISAGREEMENT, IngestContext
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.records import Person, Principal
from hivewise_core.schema import Author, Item, LinkType, Scope, Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_core.testing.factories import (
    ALICE_HUMAN,
    ALICE_PERSON,
    BOB,
    BOB_HUMAN,
    BOB_PERSON,
    SOLO,
    FakeClock,
    agent_for,
    make_dispute,
    make_item,
)
from hivewise_sqlite.store import SqliteStore

CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
CAROL_PERSON = Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme")
CAROL_HUMAN = Principal(id="p3", person_id="p3", kind="human")
DAVE = Author(person_id="p4", display_name="Dave", harvester_id="h4")  # a person in no team
ME = Author(person_id="solo", display_name="Me", harvester_id="kb-cli")
ME_PERSON = Person(person_id="solo", display_name="Me", admin=True)
SOLO_SCOPE = Scope(kind="person", id="solo")
PLATFORM = "team:platform"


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


class _Labels:
    """A classify completer that answers `label` to every pair."""

    model_id = "labels"

    def __init__(self, label: str) -> None:
        self._label = label

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        return Completion(data={"label": self._label}, usage=Usage())


def _context(
    clock: FakeClock,
    *,
    persons: Sequence[Person] = (ALICE_PERSON, CAROL_PERSON),
    owners: OwnersFile | None = None,
    threshold: int = 3,
) -> IngestContext:
    """A server-side context (these tests pin disputes, not step 1) that calls every pair
    `contradicts`, over `persons`, on the store's clock."""
    return IngestContext(
        classifier=ClassifyRole(_Labels("contradicts"), TokenBudget("classify", None)),
        shortlist_k=10,
        graph=ScopeGraph.from_persons(persons),
        owners=OwnersFile.empty() if owners is None else owners,
        server_side=True,
        contested_threshold=threshold,
        now=clock,
    )


def _kept(
    store: Store,
    claim: str,
    *,
    status: Status = Status.ACTIVE,
    flags: Sequence[str] = (),
    **core: Any,
) -> Item:
    """An item already kept, with `status` and `flags`."""
    item = make_item(status, claim=claim, **core).model_copy(update={"flags": list(flags)})
    store.insert([item], actor="ingest")
    return item


def _ingested(store: Store, context: IngestContext, claim: str, **core: Any) -> Item:
    """A candidate approved by p1 and ingested in `context`; the item as written."""
    candidate = make_item(Status.CANDIDATE, claim=claim, **core)
    store.put_candidate(candidate)
    approved = store.approve(candidate.core.id, "p1")
    [result] = ingest(store, [approved], actor="t", context=context)
    assert result.outcome is WriteOutcome.WRITTEN
    return _got(store, candidate.core.id)


def _got(store: Store, item_id: str) -> Item:
    got = store.get(item_id, SOLO)
    assert got is not None
    return got


def _actions(store: Store, item_id: str) -> list[str]:
    return [event.action for event in store.query_audit(item_id=item_id)]


def _skipped(store: Store) -> list[str | None]:
    return [e.related_id for e in store.query_audit() if e.action == "expert_skipped"]


def _ids(*items: Item) -> list[str]:
    return sorted(item.core.id for item in items)


# --- opening and joining -------------------------------------------------------------------


def test_same_scope_contradiction_disputes_both_and_routes_to_the_owner(
    store: Store, clock: FakeClock
) -> None:
    # Carol wrote both, so the top-author fallback would name her: only the owners file
    # makes p1 the owner. Two people read team:platform, so there is no sole reader either.
    owners = OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=["p1"])])
    context = _context(clock, owners=owners)
    older = _kept(store, "Deploys freeze on Fridays.", author=CAROL)
    newer = _ingested(store, context, "Deploys never freeze.", author=CAROL)

    [dispute] = store.list_disputes()
    assert (dispute.scope, dispute.owner) == (PLATFORM, "p1")
    assert (dispute.opened_at, dispute.closed_at, dispute.ruling_id) == (clock.now, None, None)
    assert sorted(dispute.item_ids) == _ids(older, newer)
    for item_id in dispute.item_ids:
        got = _got(store, item_id)
        assert got.status is Status.DISPUTED and DISAGREEMENT not in got.flags
        assert got.links == []  # the M2b related-both-ways links are gone too
        assert _actions(store, item_id).count("dispute") == 1
    assert _skipped(store) == []  # a routing that skips no one audits nothing


def test_routing_audits_each_skipped_expert_once(store: Store, clock: FakeClock) -> None:
    # Bob reads only finance and p9 is no one the graph knows: both are skipped, in order.
    owners = OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=["p2", "p9", "p1"])])
    context = _context(clock, persons=(ALICE_PERSON, BOB_PERSON, CAROL_PERSON), owners=owners)
    _kept(store, "Deploys freeze on Fridays.", author=CAROL)
    _ingested(store, context, "Deploys never freeze.", author=CAROL)

    [dispute] = store.list_disputes()
    assert dispute.owner == "p1"
    events = [e for e in store.query_audit() if e.action == "expert_skipped"]
    assert [(e.related_id, e.item_id, e.actor, e.time) for e in events] == [
        ("p2", None, "t", clock.now),
        ("p9", None, "t", clock.now),
    ]


def test_a_third_contradicting_item_joins_the_open_dispute(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    first = _kept(store, "The cache TTL is 60 seconds.")
    second = _ingested(store, context, "The cache TTL is 300 seconds.")
    [opened] = store.list_disputes()
    clock.tick(hours=1)

    # The third contradicts both: it joins the one open dispute, and is named in it once.
    third = _ingested(store, context, "The cache TTL is 90 seconds.")
    [joined] = store.list_disputes(open_only=False)
    assert (joined.id, joined.owner, joined.opened_at) == (
        opened.id,
        opened.owner,
        opened.opened_at,
    )
    assert sorted(joined.item_ids) == _ids(first, second, third)
    assert len(joined.item_ids) == 3 and joined.closed_at is None
    assert {_got(store, i).status for i in joined.item_ids} == {Status.DISPUTED}
    # The members already disputed are not marked again.
    marked = [_actions(store, i.core.id).count("dispute") for i in (first, second, third)]
    assert marked == [1, 1, 1]


def test_an_item_contradicting_two_open_disputes_merges_them_into_the_earlier(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    a1, a2 = _kept(store, "The cache TTL is 60 seconds."), _kept(store, "The TTL is 300 s.")
    b1, b2 = _kept(store, "Staging is EU-only."), _kept(store, "Staging is US-only.")
    earlier = open_or_join(store, a1, a2, context=context, actor="t")
    clock.tick(hours=1)
    later = open_or_join(store, b1, b2, context=context, actor="t")
    clock.tick(hours=1)

    merged = open_or_join(store, a2, b1, context=context, actor="t")
    assert merged.id == earlier.id and merged == store.get_dispute(earlier.id)
    assert merged.item_ids == [a1.core.id, a2.core.id, b1.core.id, b2.core.id]
    assert merged.closed_at is None
    closed = store.get_dispute(later.id)
    assert closed is not None and (closed.closed_at, closed.ruling_id) == (clock.now, None)
    assert [d.id for d in store.list_disputes()] == [earlier.id]
    assert {_got(store, i.core.id).status for i in (a1, a2, b1, b2)} == {Status.DISPUTED}


def test_open_or_join_refuses_items_in_two_scopes(store: Store, clock: FakeClock) -> None:
    team = _kept(store, "The cache TTL is 60 seconds.")
    mine = _kept(store, "The cache TTL is 300 seconds.", scope=Scope(kind="person", id="p1"))
    with pytest.raises(ValueError, match="one scope"):
        open_or_join(store, team, mine, context=_context(clock), actor="t")
    assert store.list_disputes(open_only=False) == []
    assert _got(store, team.core.id).status is Status.ACTIVE


def test_a_contested_item_keeps_its_votes_when_disputed(store: Store, clock: FakeClock) -> None:
    contested = _kept(store, "The cache TTL is 60 seconds.", status=Status.CONTESTED)
    for principal in (ALICE_HUMAN, BOB_HUMAN, CAROL_HUMAN):
        store.record_vote(contested.core.id, principal, "wrong", actor="t")
    votes = store.list_votes(contested.core.id)

    newer = _ingested(store, _context(clock), "The cache TTL is 300 seconds.")
    got = _got(store, contested.core.id)
    assert got.status is Status.DISPUTED and store.list_votes(contested.core.id) == votes
    [dispute] = store.list_disputes()
    assert sorted(dispute.item_ids) == _ids(contested, newer)


# --- leaving ----------------------------------------------------------------------------------


def _disputed(store: Store, context: IngestContext, *claims: str) -> list[Item]:
    """Live items, one per claim, all in one open dispute."""
    items = [_kept(store, claim) for claim in claims]
    for other in items[1:]:
        open_or_join(store, items[0], other, context=context, actor="t")
    return items


def test_leaving_a_dispute_of_three_keeps_it_open(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    a, b, c = _disputed(store, context, "TTL is 60 s.", "TTL is 300 s.", "TTL is 90 s.")
    [dispute] = store.list_disputes()

    assert leave_open_disputes(store, a.core.id, context=context, actor="t") == ([dispute.id], [])
    kept = store.get_dispute(dispute.id)
    assert kept is not None and kept.closed_at is None
    assert kept.item_ids == [b.core.id, c.core.id]
    assert {_got(store, i.core.id).status for i in (b, c)} == {Status.DISPUTED}
    # An item in no open dispute leaves nothing.
    assert leave_open_disputes(store, a.core.id, context=context, actor="t") == ([], [])


@pytest.mark.parametrize(
    ("voters", "returns_to"),
    [
        ([ALICE_HUMAN, BOB_HUMAN, CAROL_HUMAN], Status.CONTESTED),
        # Agent votes, and a second vote by one person's agent, never count toward it.
        ([ALICE_HUMAN, BOB_HUMAN, agent_for("p3"), agent_for("p1")], Status.ACTIVE),
    ],
    ids=["three-humans", "two-humans-and-agents"],
)
def test_leaving_a_pair_closes_it_and_returns_the_survivor(
    store: Store, clock: FakeClock, voters: list[Principal], returns_to: Status
) -> None:
    context = _context(clock)
    a, b = _disputed(store, context, "TTL is 60 s.", "TTL is 300 s.")
    for principal in voters:
        store.record_vote(b.core.id, principal, "wrong", actor="t")
    [dispute] = store.list_disputes()
    clock.tick(hours=1)

    assert leave_open_disputes(store, a.core.id, context=context, actor="t") == (
        [dispute.id],
        [dispute.id],
    )
    closed = store.get_dispute(dispute.id)
    assert closed is not None and closed.item_ids == [b.core.id]
    assert (closed.closed_at, closed.ruling_id) == (clock.now, None)
    assert _got(store, b.core.id).status is returns_to
    assert store.list_disputes() == []


# --- participants and routing again ------------------------------------------------------


def test_dispute_participants_drop_an_author_who_cannot_read_the_scope(store: Store) -> None:
    graph = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, CAROL_PERSON])
    carols = _kept(store, "The cache TTL is 60 seconds.", author=CAROL)  # p3 reads the team
    # A linked author of a team item need not read its scope: Dave reads no team, and Bob
    # reads finance only.
    daves = _kept(store, "The cache TTL is 300 seconds.", author=DAVE)
    bobs = _kept(store, "The cache TTL is 90 seconds.", author=BOB)
    unlinked = _kept(
        store,
        "The cache TTL is 30 seconds.",
        author=Author(person_id=None, display_name="Bot", harvester_id="h9"),
    )
    members = [carols.core.id, daves.core.id, bobs.core.id, unlinked.core.id]
    dispute = make_dispute(members, owner="p1")

    assert dispute_participants(dispute, store=store, graph=graph) == ["p1", "p3"]
    # An owner who cannot read the scope is dropped as well, and an owner who also wrote a
    # member is named once.
    for owner, participants in (("p2", ["p3"]), (None, ["p3"]), ("p3", ["p3"])):
        changed = dispute.replace(owner=owner)
        assert dispute_participants(changed, store=store, graph=graph) == participants


def test_reroute_replaces_an_owner_who_lost_read_access(store: Store, clock: FakeClock) -> None:
    a, b = (_kept(store, claim, author=CAROL) for claim in ("TTL is 60 s.", "TTL is 300 s."))
    dispute = make_dispute([a.core.id, b.core.id], owner="p3")  # Carol, then on the team
    store.open_dispute(dispute, actor="t")
    # Carol moves to finance: Alice is now the only reader of team:platform.
    moved = CAROL_PERSON.replace(teams=["finance"])
    context = _context(clock, persons=(ALICE_PERSON, BOB_PERSON, moved))

    [updated] = reroute_open_disputes(store, context=context, actor="t")
    assert (updated.id, updated.owner, updated.item_ids) == (dispute.id, "p1", dispute.item_ids)
    assert store.get_dispute(dispute.id) == updated
    # Every owner is eligible now, so a second run updates and audits nothing.
    events = len(store.query_audit())
    assert reroute_open_disputes(store, context=context, actor="t") == []
    assert len(store.query_audit()) == events


def test_reroute_runs_only_for_an_owner_missing_unknown_or_unable_to_read(
    store: Store, clock: FakeClock
) -> None:
    owners = OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=["p2", "p1"])])
    context = _context(clock, persons=(ALICE_PERSON, BOB_PERSON), owners=owners)
    deploys = _kept(store, "Deploys freeze on Fridays.")
    finance = _kept(
        store, "Invoices close on the 5th.", scope=Scope(kind="team", id="finance"), author=BOB
    )

    def opened(scope: str, owner: str | None, item_ids: Sequence[str]) -> str:
        # Opened a minute apart, so list_disputes orders them as they are opened here.
        when = clock.tick(minutes=1)
        dispute = make_dispute(list(item_ids), scope=scope, owner=owner, opened_at=when)
        store.open_dispute(dispute, actor="t")
        return dispute.id

    ghost = opened(PLATFORM, "ghost", [deploys.core.id])  # no person "ghost"
    unowned = opened("team:finance", None, [finance.core.id])
    eligible = opened(PLATFORM, "p1", [deploys.core.id])
    nobody = opened("team:design", "p1", ["01J0000000000000000000NONE"])  # no one reads it
    # A person scope with no reader routes to no one again, so it is not rewritten.
    stranger = opened("person:p9", None, ["01J0000000000000000000NONE"])
    closed = opened(PLATFORM, "ghost", [deploys.core.id])
    store.close_dispute(closed, closed_at=clock.now, ruling_id=None, actor="t")

    updated = reroute_open_disputes(store, context=context, actor="t")
    assert [(d.id, d.owner) for d in updated] == [(ghost, "p1"), (unowned, "p2"), (nobody, None)]
    for dispute_id, owner in ((eligible, "p1"), (stranger, None), (closed, "ghost")):
        stored = store.get_dispute(dispute_id)
        assert stored is not None and stored.owner == owner
    # Bob, the first listed expert for deploys, cannot read team:platform: skipped and logged
    # for the one rerouted dispute on that topic.
    assert _skipped(store) == ["p2"]


# --- legacy disagreement pairs ---------------------------------------------------------------


def _legacy(store: Store, claim: str, **core: Any) -> Item:
    """An M2b side of a disagreement: active and flagged, in the solo scope by default."""
    fields: dict[str, Any] = {"scope": SOLO_SCOPE, "author": ME, **core}
    return _kept(store, claim, flags=[DISAGREEMENT, "low_confidence"], **fields)


def _related(store: Store, a: Item, b: Item, *, both_ways: bool = True) -> None:
    store.link(a.core.id, LinkType.RELATED, b.core.id, actor="t")
    if both_ways:
        store.link(b.core.id, LinkType.RELATED, a.core.id, actor="t")


def test_legacy_pairs_skip_an_orphan_flag(store: Store, clock: FakeClock) -> None:
    a, b = _legacy(store, "The cache TTL is 60 seconds."), _legacy(store, "The TTL is 300 s.")
    # Its partner was superseded or forgotten, which M2b leaves on the survivor.
    orphan = _legacy(store, "Staging is EU-only.")
    _related(store, a, b)
    pair = (min(a.core.id, b.core.id), max(a.core.id, b.core.id))
    assert legacy_disagreement_pairs(store) == [pair]

    context = _context(clock, persons=(ME_PERSON,))
    [dispute] = adopt_legacy_disagreements(store, context=context, actor="solo")
    assert (dispute.scope, dispute.owner, sorted(dispute.item_ids)) == (
        "person:solo",
        "solo",
        list(pair),
    )
    assert store.list_disputes() == [dispute]
    for item in (a, b):
        got = _got(store, item.core.id)
        assert got.status is Status.DISPUTED and got.flags == ["low_confidence"]
        assert _actions(store, item.core.id).count("adopt_disagreement") == 1
    left = _got(store, orphan.core.id)
    assert (left.status, left.flags) == (Status.ACTIVE, [DISAGREEMENT, "low_confidence"])
    assert legacy_disagreement_pairs(store) == []

    # Adoption is idempotent: a second run finds no pair and writes nothing.
    events = len(store.query_audit())
    assert adopt_legacy_disagreements(store, context=context, actor="solo") == []
    assert len(store.query_audit()) == events


def test_legacy_pairs_need_one_scope_links_both_ways_and_no_dispute(
    store: Store, clock: FakeClock
) -> None:
    one_way = [_legacy(store, "Deploys freeze."), _legacy(store, "Deploys never freeze.")]
    _related(store, *one_way, both_ways=False)
    across = [
        _legacy(store, "Retention is 30 days."),
        _legacy(store, "Retention is 90 days.", scope=Scope(kind="team", id="platform")),
    ]
    _related(store, *across)
    named = [_legacy(store, "Builds take 5 minutes."), _legacy(store, "Builds take an hour.")]
    _related(store, *named)
    recorded = make_dispute([named[0].core.id, "01J0000000000000000000NONE"], scope="person:solo")
    store.open_dispute(recorded, actor="t")
    store.close_dispute(recorded.id, closed_at=clock.now, ruling_id=None, actor="t")
    gone = [_legacy(store, "CI runs nightly."), _legacy(store, "CI runs hourly.")]
    _related(store, *gone)
    store.update_state(gone[0].core.id, status=Status.SUPERSEDED, actor="t")
    assert legacy_disagreement_pairs(store) == []

    # Three sides linked to one another: three pairs, adopted as one dispute of three.
    trio = [_legacy(store, f"The on-call rota is {n} weeks.") for n in ("one", "two", "three")]
    for i, one in enumerate(trio):
        for other in trio[i + 1 :]:
            _related(store, one, other)
    ids = sorted(item.core.id for item in trio)
    assert legacy_disagreement_pairs(store) == [
        (ids[0], ids[1]),
        (ids[0], ids[2]),
        (ids[1], ids[2]),
    ]
    context = _context(clock, persons=(ME_PERSON,))
    [dispute] = adopt_legacy_disagreements(store, context=context, actor="solo")
    assert sorted(dispute.item_ids) == ids and dispute.owner == "solo"
    assert [_actions(store, i).count("adopt_disagreement") for i in ids] == [1, 1, 1]
