"""Disputes: a same-scope contradiction opens or joins one for the topic owner, leaving one
closes a pair, its participants are readers only, routing runs again for an ineligible owner,
an M2b store's legacy disagreement pairs are adopted once, and the owner rules on one."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Any

import pytest

from hivewise_core.classify import ClassifyRole
from hivewise_core.disputes import (
    RulingOutcome,
    RulingResult,
    adopt_legacy_disagreements,
    dispute_participants,
    leave_open_disputes,
    legacy_disagreement_pairs,
    open_or_join,
    reroute_open_disputes,
    rule,
)
from hivewise_core.errors import NotAuthorised, NotFound, RulingBlocked, StoreError
from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import (
    DISAGREEMENT,
    KB_RULE_HARVESTER_ID,
    IngestContext,
    is_kb_add,
    is_kb_rule,
    notice_for_item,
    tombstoned,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.records import (
    Dispute,
    NoticeKind,
    Person,
    Principal,
    TombstoneKind,
    keyed_hash,
)
from hivewise_core.schema import (
    EXCERPT_MAX,
    Approval,
    Author,
    Item,
    Kind,
    LinkType,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import SEARCH_MAX, SearchQuery, Store
from hivewise_core.testing.factories import (
    ALICE,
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
from hivewise_core.testing.questions import Scripted, make_question, question_context
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY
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


def test_reroute_audits_a_skipped_expert_only_when_the_owner_changes(
    store: Store, clock: FakeClock
) -> None:
    # Bob, the one listed expert, reads only finance; two people read team:platform, and Dave,
    # who wrote every member, reads it not, so there is no top author: routing finds no one.
    owners = OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=["p2"])])
    context = _context(clock, persons=(ALICE_PERSON, BOB_PERSON, CAROL_PERSON), owners=owners)
    a, b, c, d = (
        _kept(store, claim, author=DAVE)
        for claim in ("Deploys freeze.", "Deploys never freeze.", "Builds are slow.", "Builds fly.")
    )
    ownerless = make_dispute([a.core.id, b.core.id], owner=None)
    store.open_dispute(ownerless, actor="t")
    events = len(store.query_audit())

    # Routing to no one again is not applied, so a read-only run appends nothing, every time.
    for _ in range(2):
        assert reroute_open_disputes(store, context=context, actor="t") == []
        assert len(store.query_audit()) == events
    assert store.get_dispute(ownerless.id) == ownerless

    # An owner no one knows is replaced, by no one: applied, so the skip is audited with it.
    gone = make_dispute([c.core.id, d.core.id], owner="ghost", opened_at=clock.tick(minutes=1))
    store.open_dispute(gone, actor="t")
    [updated] = reroute_open_disputes(store, context=context, actor="t")
    assert (updated.id, updated.owner) == (gone.id, None)
    assert _skipped(store) == ["p2"]


def test_reroute_writes_each_disputes_skip_audits_and_update_in_one_batch(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bob (p2), the first listed expert for deploys, reads only finance: routing skips him.
    owners = OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=["p2", "p1"])])
    context = _context(clock, persons=(ALICE_PERSON, BOB_PERSON), owners=owners)
    a, b = (
        _kept(store, claim, topics=["deploy"])
        for claim in ("Deploys freeze on Fridays.", "Deploys never freeze.")
    )
    ghost = make_dispute([a.core.id, b.core.id], owner="ghost")  # no person "ghost"
    store.open_dispute(ghost, actor="t")
    events = store.query_audit()
    real = store.update_dispute

    def fails(*args: Any, **kwargs: Any) -> Dispute:
        raise StoreError("update_dispute failed: OperationalError")

    monkeypatch.setattr(store, "update_dispute", fails)
    with pytest.raises(StoreError):
        reroute_open_disputes(store, context=context, actor="t")
    # The update failed, so no skip is audited for a routing that was never applied.
    assert store.query_audit() == events and _skipped(store) == []
    assert store.get_dispute(ghost.id) == ghost

    monkeypatch.setattr(store, "update_dispute", real)
    [updated] = reroute_open_disputes(store, context=context, actor="t")
    assert (updated.id, updated.owner) == (ghost.id, "p1")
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


# --- rulings ---------------------------------------------------------------------------------


def _open(store: Store, context: IngestContext, *items: Item) -> Dispute:
    """One open dispute over `items`, in their order; the dispute as stored."""
    dispute = open_or_join(store, items[0], items[1], context=context, actor="t")
    for other in items[2:]:
        dispute = open_or_join(store, items[0], other, context=context, actor="t")
    return dispute


def _rule(
    store: Store,
    dispute: Dispute,
    outcome: RulingOutcome,
    *,
    context: IngestContext,
    owner: str = "p1",
    **given: Any,
) -> RulingResult:
    return rule(
        store,
        dispute.id,
        outcome=outcome,
        owner=owner,
        context=context,
        blocklist=(),
        actor=owner,
        **given,
    )


def _decisions(store: Store) -> list[Item]:
    """Every servable decision item, in any scope."""
    hits = store.search(SearchQuery(kinds={Kind.DECISION}, k=SEARCH_MAX), SOLO)
    return [hit.item for hit in hits]


def _links(item: Item) -> set[tuple[LinkType, str]]:
    return {(link.type, link.to_id) for link in item.links}


def test_rule_keep_writes_the_kept_claim_verbatim_and_supersedes_every_member(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    store.put_person(ALICE_PERSON, actor="t")
    kept = _kept(store, "The cache TTL is 60 seconds.", topics=["ttl", "cache"], project="ledger")
    other = _kept(store, "The cache TTL is 300 seconds.", topics=["cache"], project="billing")
    dispute = _open(store, context, kept, other)
    assert dispute.owner == "p1"
    now = clock.tick(hours=1)

    result = _rule(store, dispute, RulingOutcome.KEEP, context=context, keep_id=kept.core.id)
    ruling = _got(store, result.ruling_id)
    assert result == RulingResult(
        dispute_id=dispute.id,
        ruling_id=ruling.core.id,
        outcome=RulingOutcome.KEEP,
        superseded=[kept.core.id, other.core.id],
    )
    core = ruling.core
    # The kept item's claim and project; every member's topics; the dispute's scope.
    assert (core.kind, core.claim, core.topics, core.project, core.scope) == (
        Kind.DECISION,
        kept.core.claim,
        ["cache", "ttl"],
        "ledger",
        kept.core.scope,
    )
    assert core.author == Author(
        person_id="p1", display_name="Alice", harvester_id=KB_RULE_HARVESTER_ID
    )
    assert is_kb_rule(ruling) and not is_kb_add(ruling)
    assert (core.valid_from, core.valid_from_explicit, core.extraction_confidence) == (
        now,
        True,
        1.0,
    )
    # Its one source is the ruling: none of the kept item's sources is copied.
    assert core.sources == [
        Source(
            type="ruling",
            link=f"dispute://{dispute.id}",
            excerpt=kept.core.claim[:EXCERPT_MAX],
            captured_at=now,
        )
    ]
    assert core.approval == Approval(approver="p1", approved_at=now)
    assert (ruling.status, ruling.trust, ruling.signature, ruling.signer_key_id) == (
        Status.ACTIVE,
        0.9,
        None,
        None,
    )
    assert _links(ruling) == {
        (LinkType.SUPERSEDES, kept.core.id),
        (LinkType.SUPERSEDES, other.core.id),
    }
    for member in (kept, other):
        got = _got(store, member.core.id)
        assert (got.status, got.valid_to) == (Status.SUPERSEDED, now)
        assert _actions(store, member.core.id).count("supersede") == 1
    chain = [(e.kind, e.item_id) for e in store.history(kept.core.id, SOLO) if e.kind != "audit"]
    assert chain == [("superseded_by", ruling.core.id)]
    closed = store.get_dispute(dispute.id)
    assert closed is not None and (closed.closed_at, closed.ruling_id) == (now, ruling.core.id)
    assert store.list_disputes() == []


def test_rule_replace_and_contexts(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    # No Person record for p1: the ruling's author is named by the owner's id.
    a = _kept(store, "Deploys freeze on Fridays.", topics=["deploys"], project="ledger")
    b = _kept(store, "Deploys never freeze.", topics=["release"], project="ledger")
    replaced = _open(store, context, a, b)
    now = clock.tick(hours=1)
    claim = "Deploys freeze on Fridays; page ops@example.com to deploy anyway. " * 5
    redacted = claim.replace("ops@example.com", "[REDACTED:email]")
    assert len(redacted) > EXCERPT_MAX

    result = _rule(store, replaced, RulingOutcome.REPLACE, context=context, claim=claim)
    assert (result.outcome, result.superseded) == (
        RulingOutcome.REPLACE,
        [a.core.id, b.core.id],
    )
    ruling = _got(store, result.ruling_id)
    assert ruling.core.claim == redacted and "ops@example.com" not in ruling.core.claim
    assert ruling.core.sources == [
        Source(
            type="ruling",
            link=f"dispute://{replaced.id}",
            excerpt=redacted[:EXCERPT_MAX],
            captured_at=now,
        )
    ]
    # Every member shares the ledger project, so the ruling does too.
    assert (ruling.core.topics, ruling.core.project) == (["deploys", "release"], "ledger")
    assert ruling.core.author == Author(
        person_id="p1", display_name="p1", harvester_id=KB_RULE_HARVESTER_ID
    )
    assert _links(ruling) == {(LinkType.SUPERSEDES, a.core.id), (LinkType.SUPERSEDES, b.core.id)}
    for member in (a, b):
        got = _got(store, member.core.id)
        assert (got.status, got.valid_to) == (Status.SUPERSEDED, now)

    # Different contexts: every member stays, refined by the ruling, and returns to active,
    # or to contested when three distinct humans voted it wrong (an agent's vote never counts).
    eu = _kept(store, "Staging is EU-only.", project="infra")
    us = _kept(store, "Staging is US-only.", project="web")
    asia = _kept(store, "Staging is in Asia.", project="infra")
    for principal in (ALICE_HUMAN, BOB_HUMAN, CAROL_HUMAN):
        store.record_vote(us.core.id, principal, "wrong", actor="t")
    for principal in (ALICE_HUMAN, BOB_HUMAN, agent_for("p3")):
        store.record_vote(asia.core.id, principal, "wrong", actor="t")
    split = _open(store, context, eu, us, asia)
    now = clock.tick(hours=1)

    result = _rule(store, split, RulingOutcome.CONTEXTS, context=context, claim="Staging varies.")
    assert (result.dispute_id, result.outcome, result.superseded) == (
        split.id,
        RulingOutcome.CONTEXTS,
        [],
    )
    ruling = _got(store, result.ruling_id)
    assert (ruling.core.claim, ruling.core.project) == ("Staging varies.", None)
    assert ruling.core.sources[0].excerpt == "Staging varies."
    assert _links(ruling) == {(LinkType.REFINES, i.core.id) for i in (eu, us, asia)}
    for member, status in ((eu, Status.ACTIVE), (us, Status.CONTESTED), (asia, Status.ACTIVE)):
        got = _got(store, member.core.id)
        assert (got.status, got.valid_to) == (status, None)
        assert _actions(store, member.core.id).count("rule") == 1
    closed = store.get_dispute(split.id)
    assert closed is not None and (closed.closed_at, closed.ruling_id) == (now, ruling.core.id)
    assert store.list_disputes() == []


def test_rule_accepts_only_the_current_owner(store: Store, clock: FakeClock) -> None:
    context = _context(clock, persons=(ALICE_PERSON, BOB_PERSON, CAROL_PERSON))
    a = _kept(store, "The cache TTL is 60 seconds.")
    b = _kept(store, "The cache TTL is 300 seconds.")
    d = _open(store, context, a, b)
    assert d.owner == "p1"
    now = clock.tick(hours=1)

    with pytest.raises(NotAuthorised, match="^not the dispute's owner$"):
        rule(
            store,
            d.id,
            outcome=RulingOutcome.KEEP,
            owner="p2",
            keep_id=a.core.id,
            context=context,
            blocklist=(),
            actor="p2",
        )
    assert any(e.action == "refused_rule" for e in store.query_audit(item_id=a.core.id))
    # Carol reads the scope, and is still not the owner.
    with pytest.raises(NotAuthorised):
        _rule(store, d, RulingOutcome.REPLACE, context=context, owner="p3", claim="TTL is 90 s.")
    # A ruling is an approval, whose approver must read the scope now: once Alice moves to
    # finance, the stored owner is refused too.
    moved = _context(clock, persons=(ALICE_PERSON.replace(teams=["finance"]), CAROL_PERSON))
    with pytest.raises(NotAuthorised):
        _rule(store, d, RulingOutcome.KEEP, context=moved, keep_id=a.core.id)

    for member in (a, b):
        events = store.query_audit(item_id=member.core.id)
        refusals = [(e.actor, e.time) for e in events if e.action == "refused_rule"]
        assert refusals == [("p2", now), ("p3", now), ("p1", now)]
        assert _got(store, member.core.id).status is Status.DISPUTED
    assert store.list_disputes() == [d] and _decisions(store) == []


def test_ruling_blocked_by_an_everyone_tombstone_says_why(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    a = _kept(store, "The cache TTL is 60 seconds.")
    b = _kept(store, "The cache TTL is 300 seconds.")
    d = _open(store, context, a, b)
    # Carol's copy of the claim to keep, written through store.insert (ingest would merge it),
    # forgotten for everyone.
    z = make_item(claim=a.core.claim, scope=Scope.parse(d.scope), author=CAROL)
    store.insert([z], actor="t")
    store.forget(z.core.id, actor="t", everyone=True)
    now = clock.tick(hours=1)

    with pytest.raises(RulingBlocked) as blocked:
        _rule(store, d, RulingOutcome.KEEP, context=context, keep_id=a.core.id)
    assert str(blocked.value) == (
        "the ruling's claim is blocked by a tombstone in this scope: a forget --everyone or "
        "the ruler's own forget of the same claim stands"
    )
    assert _decisions(store) == []
    assert store.get_dispute(d.id) == d  # still open, unruled
    for member in (a, b):
        assert _got(store, member.core.id).status is Status.DISPUTED
        events = store.query_audit(item_id=member.core.id)
        assert [e.action for e in events].count("reject_tombstone") == 1
        [rejected] = [e for e in events if e.action == "reject_tombstone"]
        assert (rejected.actor, rejected.time) == ("p1", now)


def test_only_the_rulers_own_forget_or_an_everyone_forget_blocks_a_ruling(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)

    def forgotten_copy(claim: str, author: Author) -> None:
        copy = make_item(claim=claim, author=author)
        store.insert([copy], actor="t")
        store.forget(copy.core.id, actor="t")

    a, b = _kept(store, "Deploys freeze on Fridays."), _kept(store, "Deploys never freeze.")
    others = _open(store, context, a, b)
    forgotten_copy(a.core.claim, CAROL)  # Carol's own forget binds only Carol
    result = _rule(store, others, RulingOutcome.KEEP, context=context, keep_id=a.core.id)
    assert _got(store, result.ruling_id).core.claim == a.core.claim

    c, d = _kept(store, "Builds take 5 minutes."), _kept(store, "Builds take an hour.")
    own = _open(store, context, c, d)
    forgotten_copy("Builds take 10 minutes.", ALICE)  # the ruler forgot this claim herself
    with pytest.raises(RulingBlocked):
        _rule(store, own, RulingOutcome.REPLACE, context=context, claim="Builds take 10 minutes.")
    assert store.get_dispute(own.id) == own


def test_rule_with_a_member_without_a_row_raises_not_found_and_writes_nothing(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    a = _kept(store, "The cache TTL is 60 seconds.")
    b = _kept(store, "The cache TTL is 300 seconds.")
    d = _open(store, context, a, b)
    store.forget(b.core.id, actor="t")  # directly, so the dispute still names it
    events = len(store.query_audit())

    with pytest.raises(NotFound) as missing:
        _rule(store, d, RulingOutcome.KEEP, context=context, keep_id=a.core.id)
    assert str(missing.value) == d.id
    assert len(store.query_audit()) == events
    assert _decisions(store) == []
    assert store.get_dispute(d.id) == d
    assert _got(store, a.core.id).status is Status.DISPUTED


def test_rule_needs_an_open_dispute_a_member_to_keep_and_a_claim(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    a = _kept(store, "The cache TTL is 60 seconds.")
    b = _kept(store, "The cache TTL is 300 seconds.")
    d = _open(store, context, a, b)
    outsider = _kept(store, "Staging is EU-only.")
    events = len(store.query_audit())

    with pytest.raises(ValueError, match="^the item to keep is not in the dispute$"):
        _rule(store, d, RulingOutcome.KEEP, context=context, keep_id=outsider.core.id)
    with pytest.raises(ValueError, match="not in the dispute"):
        _rule(store, d, RulingOutcome.KEEP, context=context)
    for outcome in (RulingOutcome.REPLACE, RulingOutcome.CONTEXTS):
        for claim in (None, "", "  "):
            with pytest.raises(ValueError, match="^claim must not be empty$"):
                _rule(store, d, outcome, context=context, claim=claim)
    unknown = make_dispute()
    with pytest.raises(NotFound):
        _rule(store, unknown, RulingOutcome.KEEP, context=context, keep_id=a.core.id)
    assert len(store.query_audit()) == events
    assert store.get_dispute(d.id) == d and _decisions(store) == []

    # A closed dispute is not found either, so a ruling is never rewritten.
    store.close_dispute(d.id, closed_at=clock.now, ruling_id=None, actor="t")
    with pytest.raises(NotFound):
        _rule(store, d, RulingOutcome.KEEP, context=context, keep_id=a.core.id)
    assert _decisions(store) == []


def test_a_retraction_tombstone_never_blocks_a_fresh_ruling(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    a = _kept(store, "The cache TTL is 60 seconds.")
    b = _kept(store, "The cache TTL is 300 seconds.")
    d = _open(store, context, a, b)
    clock.tick(hours=1)
    # The claim to keep is retracted after the dispute opened, for every author and the ruler.
    secret = store.get_meta().secret
    for key in (None, "person:p1"):
        stone = keyed_hash(secret, a.content_hash, key)
        store.put_tombstone(new_item_id(), stone, TombstoneKind.RETRACTION)
    # The retraction blocks a copy whose every source was captured before it...
    assert tombstoned(store, a)
    now = clock.tick(hours=1)

    # ...and never the ruling, whose one source is captured now.
    result = _rule(store, d, RulingOutcome.KEEP, context=context, keep_id=a.core.id)
    ruling = _got(store, result.ruling_id)
    assert (ruling.status, ruling.core.claim) == (Status.ACTIVE, a.core.claim)
    assert ruling.core.sources[0].captured_at == now and not tombstoned(store, ruling)
    closed = store.get_dispute(d.id)
    assert closed is not None and closed.ruling_id == ruling.core.id
    assert "reject_tombstone" not in _actions(store, a.core.id)


def test_a_future_dated_member_gets_valid_to_equal_to_its_valid_from(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    later = clock.now + timedelta(days=30)
    a = _kept(store, "The cache TTL is 60 seconds.")
    b = _kept(store, "The cache TTL is 300 seconds.", valid_from=later, valid_from_explicit=True)
    d = _open(store, context, a, b)
    now = clock.tick(hours=1)

    result = _rule(store, d, RulingOutcome.REPLACE, context=context, claim="The TTL is 120 s.")
    assert result.superseded == [a.core.id, b.core.id]
    # valid_to never precedes valid_from: a member not yet valid ends as it starts.
    for member, ends in ((a, now), (b, later)):
        got = _got(store, member.core.id)
        assert (got.status, got.valid_to) == (Status.SUPERSEDED, ends)


@pytest.mark.parametrize("outcome", [RulingOutcome.KEEP, RulingOutcome.REPLACE])
def test_a_ruling_that_supersedes_a_contested_member_dismisses_its_contested_prompt(
    store: Store, clock: FakeClock, outcome: RulingOutcome
) -> None:
    context = _context(clock)
    contested = _kept(store, "The cache TTL is 60 seconds.", status=Status.CONTESTED)
    other = _kept(store, "The cache TTL is 300 seconds.")
    prompt = notice_for_item(contested, kind=NoticeKind.CONTESTED, recipient="p1", now=clock.now)
    wider = notice_for_item(
        contested, kind=NoticeKind.WIDER_CONFLICT, recipient="p1", now=clock.now
    )
    for notice in (prompt, wider):
        store.put_notice(notice, actor="t")
    dispute = _open(store, context, contested, other)
    now = clock.tick(hours=1)

    given: dict[str, Any] = (
        {"keep_id": other.core.id}
        if outcome is RulingOutcome.KEEP
        else {"claim": "The cache TTL is 120 seconds."}
    )
    _rule(store, dispute, outcome, context=context, **given)
    assert _got(store, contested.core.id).status is Status.SUPERSEDED
    # No prompt is left to confirm a superseded item; only that kind is dismissed.
    assert store.get_notice(prompt.id) == prompt.replace(dismissed_at=now)
    assert store.get_notice(wider.id) == wider
    assert [n.kind for n in store.list_notices("p1")] == [NoticeKind.WIDER_CONFLICT]


def test_ruling_trust_follows_the_configured_ruling_authority(
    store: Store, clock: FakeClock
) -> None:
    default = _context(clock)
    configured = dataclasses.replace(
        default, source_authority={**DEFAULT_SOURCE_AUTHORITY, "ruling": 0.8}
    )
    for n, (context, trust) in enumerate(((default, 0.9), (configured, 0.8))):
        a = _kept(store, f"Region {n} is EU-only.")
        b = _kept(store, f"Region {n} is US-only.")
        d = _open(store, context, a, b)
        result = _rule(store, d, RulingOutcome.CONTEXTS, context=context, claim=f"Region {n}.")
        assert _got(store, result.ruling_id).trust == trust


def test_a_ruling_is_matched_against_open_questions(store: Store, clock: FakeClock) -> None:
    window = "When is the deploy window?"
    claim = "The deploy window is Tuesday."
    context = question_context(clock, scripted=Scripted(answers={(window, claim): 0.9}))
    a = _kept(store, "Deploys freeze on Fridays.")
    b = _kept(store, "Deploys never freeze.")
    dispute = _open(store, context, a, b)
    assert dispute.owner == "p1"
    question = make_question(window, asker=CAROL)
    [asked] = ingest(store, [question], actor="t", context=context)
    assert asked.outcome is WriteOutcome.WRITTEN
    clock.tick(hours=1)

    result = _rule(store, dispute, RulingOutcome.REPLACE, context=context, claim=claim)

    state = _got(store, question.core.id).question_state
    assert state is not None and state.proposed_answers == [result.ruling_id]
