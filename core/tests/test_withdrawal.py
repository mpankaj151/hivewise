"""Withdrawal: retracting or forgetting an item unlinks it, takes it out of its disputes and
restores and re-checks what it superseded; only someone on the erasure authority list may do
either, never the routing fallback; co-contributors are notified from their own merged entries
only, and only when they read the item; a re-check that fails is deferred, never undoing the
erasure; and a notice is dismissed only by its recipient or the solo person.

A withdrawn answer, forgotten, retracted or held, reopens every question it closed and
leaves every proposal list, its pending confirmation notices dismissed; a reopened question
whose expert left is routed again by its re-check.

A compromised key's later items are held and withdrawn and its later merged entries removed;
the key's person re-approves or declines each held item, and no one else may do either."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hivewise_core.classify import ClassifyRole
from hivewise_core.disputes import RulingOutcome, open_or_join, rule
from hivewise_core.errors import BudgetExhausted, NotAuthorised, NotFound, StoreError
from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import IngestContext, notice_for_item
from hivewise_core.matching import close_question
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage, data_payload
from hivewise_core.owners import OwnersEntry, OwnersFile, route
from hivewise_core.privacy.pipeline import KEY_COMPROMISED
from hivewise_core.questions import confirm_answer
from hivewise_core.records import (
    KeyRecord,
    MessageKind,
    MessageState,
    Notice,
    NoticeKind,
    OutboxMessage,
    Person,
    Principal,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Link,
    LinkType,
    QuestionState,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_core.testing.factories import (
    ALICE,
    ALICE_PERSON,
    BOB,
    BOB_PERSON,
    SOLO,
    T0,
    FakeClock,
    make_item,
    make_key,
)
from hivewise_core.testing.questions import Scripted, make_question, propose, question_context
from hivewise_core.trust import compute_trust
from hivewise_core.withdrawal import (
    CompromiseReport,
    ReapproveResult,
    WithdrawalReport,
    can_erase,
    compromise_key,
    decline,
    dismiss,
    forget_item,
    key_person,
    orphaned_held,
    reapprove,
    retract,
)
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema, require_dsn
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


# --- key compromise, held items, re-approval and decline ------------------------------------

DAVE = Author(person_id="p4", display_name="Dave", harvester_id="h4")
DAVE_PERSON = Person(person_id="p4", display_name="Dave", teams=["platform"], org="acme")


def _enrolled(store: Store, person_id: str = "p1", **overrides: Any) -> KeyRecord:
    """A key enrolled for the person, Alice unless told otherwise."""
    key = make_key(person_id, **overrides)
    store.put_key(key, actor="t")
    return key


def _signed(
    store: Store,
    claim: str,
    key: KeyRecord,
    *,
    status: Status = Status.ACTIVE,
    valid_to: datetime | None = None,
    **core: Any,
) -> Item:
    """An item already kept, ingested now on the store's clock, signed by `key` and approved
    by its person; by Alice in team:platform unless `core` says otherwise."""
    core.setdefault("approval", Approval(approver=key.person_id, approved_at=T0))
    item = make_item(status, claim=claim, **core).replace(
        signer_key_id=key.key_id, valid_to=valid_to
    )
    store.insert([item], actor="ingest")
    return _got(store, item.core.id)


def _compromise(
    store: Store,
    key: KeyRecord,
    since: datetime | None,
    context: IngestContext,
    *,
    by: str = "p1",
) -> CompromiseReport:
    return compromise_key(
        store,
        key.key_id,
        compromised_since=since,
        reason=None,
        person_id=by,
        context=context,
        actor=by,
    )


def _held(
    store: Store, clock: FakeClock, context: IngestContext, claim: str, key: KeyRecord, **core: Any
) -> Item:
    """An item signed by `key` and ingested now, then held by compromising the key from a
    second before; the item as stored."""
    item = _signed(store, claim, key, **core)
    _compromise(store, key, clock.now - timedelta(seconds=1), context, by=key.person_id)
    held = _got(store, item.core.id)
    assert held.status is Status.HELD
    return held


def _stones(store: Store, item: Item) -> list[Any]:
    """The tombstone, or None, under each of the item's author keys and the author-free one."""
    secret = store.get_meta().secret
    keys: list[str | None] = [*author_keys(item.core.author), None]
    return [store.has_tombstone(keyed_hash(secret, item.content_hash, k)) for k in keys]


def _rejections(store: Store, item_id: str) -> list[str]:
    return [action for action in _actions(store, item_id) if action.startswith("reject_")]


def test_compromise_holds_only_items_ingested_after_the_time(
    store: Store, clock: FakeClock
) -> None:  # Review Focus 2
    context = _context(clock)
    key = _enrolled(store)
    since = T0 + timedelta(days=1)
    # ingested_at decides, never the signed approved_at, which could be backdated: a was
    # ingested before the compromise though its approval claims a later time, and b after it
    # though its approval claims an earlier one.
    a = _signed(
        store,
        "Deploys freeze on Fridays.",
        key,
        approval=Approval(approver="p1", approved_at=T0 + timedelta(days=3)),
    )
    clock.tick(days=2)
    b = _signed(store, "Deploys never freeze.", key)
    old = _signed(
        store,
        "Deploys are on Mondays.",
        key,
        status=Status.SUPERSEDED,
        valid_to=JUNE8,
        valid_from=JUNE1,
    )
    gone = _signed(store, "Deploys skip holidays.", key, status=Status.RETRACTED)
    c = _kept(store, "Deploys freeze on holidays.")  # unsigned
    d = _kept(store, "Deploys need two approvals.")
    dispute = open_or_join(store, b, c, context=context, actor="t")
    store.link(b.core.id, LinkType.RELATED, d.core.id, actor="t")
    clock.tick(hours=1)

    report = compromise_key(
        store,
        key.key_id,
        compromised_since=since,
        reason="laptop stolen",
        person_id="p1",
        context=context,
        actor="p1",
    )

    held_ids = sorted([b.core.id, old.core.id])
    assert report == CompromiseReport(
        key_id=key.key_id,
        held=held_ids,
        unmerged=[],
        rechecked=[d.core.id],  # b's one other end: c, in its dispute, lost no link
        deferred=[],
        notified=["p1", "p1"],
    )
    for item_id in held_ids:
        held = _got(store, item_id)
        assert (held.status, held.flags, held.links) == (Status.HELD, [KEY_COMPROMISED], [])
        assert _actions(store, item_id).count("hold") == 1
    kept = _got(store, a.core.id)
    assert (kept.status, kept.flags) == (Status.ACTIVE, [])
    assert "hold" not in _actions(store, a.core.id)
    assert _got(store, gone.core.id).status is Status.RETRACTED  # retracted stays retracted
    # b is withdrawn from its dispute, which closes, and c returns to active.
    closed = store.get_dispute(dispute.id)
    assert closed is not None and (closed.closed_at, closed.ruling_id) == (clock.now, None)
    assert _got(store, c.core.id).status is Status.ACTIVE
    # The key's person gets one notice per held item, carrying its first source, never its
    # claim.
    notices = store.list_notices("p1")
    assert {n.item_id for n in notices} == set(held_ids) and len(notices) == 2
    [to_b] = [n for n in notices if n.item_id == b.core.id]
    source = b.core.sources[0]
    assert to_b == Notice(
        id=to_b.id,
        recipient="p1",
        kind=NoticeKind.HELD,
        item_id=b.core.id,
        source_link=source.link,
        excerpt=source.excerpt,
        captured_at=source.captured_at,
        created_at=clock.now,
    )
    revoked = store.get_key(key.key_id)
    assert revoked is not None
    assert (revoked.revoked_at, revoked.compromised_since, revoked.reason) == (
        clock.now,
        since,
        "laptop stolen",
    )


def test_a_held_item_its_keys_person_cannot_read_is_held_without_a_notice(
    store: Store, clock: FakeClock
) -> None:
    # Alice's key signed an item in team:finance, which she cannot read: a notice names only
    # items its recipient reads, so the item is held and only counted.
    context = _context(clock)
    key = _enrolled(store)
    item = _signed(store, "Invoices close on the 5th.", key, scope=Scope(kind="team", id="finance"))
    clock.tick(hours=1)

    report = _compromise(store, key, T0 - timedelta(days=1), context)

    assert (report.held, report.notified) == ([item.core.id], [])
    assert _got(store, item.core.id).status is Status.HELD
    assert store.notices_for(item.core.id) == []


def test_holding_a_contested_item_dismisses_its_contested_notice(
    store: Store, clock: FakeClock
) -> None:
    # A held item is no longer contested: its owner has nothing left to confirm.
    context = _context(clock)
    key = _enrolled(store)
    item = _signed(store, "Deploys freeze on Fridays.", key, status=Status.CONTESTED)
    contested = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p3", now=T0)
    store.put_notice(contested, actor="t")
    clock.tick(hours=1)

    report = _compromise(store, key, T0 - timedelta(days=1), context)

    assert report.held == [item.core.id]
    assert _got(store, item.core.id).status is Status.HELD
    assert store.list_notices("p3") == []
    assert store.get_notice(contested.id) == contested.replace(dismissed_at=clock.now)


def test_a_hold_dismisses_the_items_wider_conflict_and_contested_notices(
    store: Store, clock: FakeClock
) -> None:
    # A held item is not served: a prompt to share a wider copy of it is as stale as a
    # contest of it. Another item's prompt to the same person stays open.
    context = _context(clock)
    key = _enrolled(store)
    item = _signed(store, "Deploys freeze on Fridays.", key, status=Status.CONTESTED)
    other = _kept(store, "Deploys need two approvals.")  # unsigned: never held
    wider = notice_for_item(item, kind=NoticeKind.WIDER_CONFLICT, recipient="p1", now=T0)
    contested = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p3", now=T0)
    elsewhere = notice_for_item(other, kind=NoticeKind.WIDER_CONFLICT, recipient="p1", now=T0)
    for notice in (wider, contested, elsewhere):
        store.put_notice(notice, actor="t")
    clock.tick(hours=1)

    report = _compromise(store, key, T0 - timedelta(days=1), context)

    assert report.held == [item.core.id]
    for notice in (wider, contested):
        assert store.get_notice(notice.id) == notice.replace(dismissed_at=clock.now)
    assert store.get_notice(elsewhere.id) == elsewhere
    open_to_alice = store.list_notices("p1")
    assert len(open_to_alice) == 2 and {(n.kind, n.item_id) for n in open_to_alice} == {
        (NoticeKind.HELD, item.core.id),
        (NoticeKind.WIDER_CONFLICT, other.core.id),
    }
    assert store.list_notices("p3") == []


def test_compromise_key_needs_the_keys_person_or_an_admin(store: Store, clock: FakeClock) -> None:
    context = _context(clock, persons=(*PERSONS, EVE_PERSON))
    key = _enrolled(store)
    item = _signed(store, "Deploys freeze on Fridays.", key)
    clock.tick(hours=1)

    with pytest.raises(NotAuthorised, match="^not the key's person or an admin$"):
        _compromise(store, key, T0 - timedelta(days=1), context, by="p3")  # Carol, no admin
    assert [e.action for e in store.query_audit(item_id=key.key_id)] == ["refused_revoke"]
    assert store.get_key(key.key_id) == key
    assert _got(store, item.core.id).status is Status.ACTIVE
    with pytest.raises(NotFound):
        _compromise(store, make_key("p1", key_id="k-unknown"), None, context)

    # An admin may revoke it; without a compromise time it is only revoked.
    report = _compromise(store, key, None, context, by="p5")

    assert report == CompromiseReport(
        key_id=key.key_id, held=[], unmerged=[], rechecked=[], deferred=[], notified=[]
    )
    revoked = store.get_key(key.key_id)
    assert revoked is not None and (revoked.revoked_at, revoked.compromised_since) == (
        clock.now,
        None,
    )
    assert _got(store, item.core.id).status is Status.ACTIVE


def test_compromise_unmerges_the_keys_later_entries_and_recomputes_trust(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    key = _enrolled(store)
    bobs = _enrolled(store, "p2", key_id="k-bob")
    early = _kept(store, "Deploys need two approvals.", author=CAROL)
    later = _kept(store, "Deploys freeze on Fridays.", author=CAROL)

    def merged(target: Item, author: Author, corroborator: str, signer: KeyRecord) -> list[str]:
        source = Source(
            type="session",
            link=f"https://example.test/{corroborator}",
            excerpt=f"{author.display_name} said so",
            captured_at=clock.now,
        )
        entries = store.merge(
            target.core.id,
            new_item_id(),
            [source],
            corroborator,
            author=author,
            content_hash=target.content_hash,
            signer_key_id=signer.key_id,
            actor="t",
        )
        current = _got(store, target.core.id)  # as ingest's merge, the trust is recomputed
        trust = compute_trust(current, [], authority=context.source_authority)
        store.update_state(target.core.id, trust=trust, actor="t")
        return entries

    kept_entries = merged(early, ALICE, "p1", key)  # before the compromise
    clock.tick(days=2)
    removed = merged(later, ALICE, "p1", key)
    bob_entries = merged(later, BOB, "p2", bobs)
    assert _got(store, later.core.id).trust == 0.7  # 0.5 and two corroborating people
    clock.tick(hours=1)

    report = _compromise(store, key, T0 + timedelta(days=1), context)

    # Merged sources first, then corroborations, each in merge order.
    assert report == CompromiseReport(
        key_id=key.key_id,
        held=[],
        unmerged=[(later.core.id, removed[0]), (later.core.id, removed[1])],
        rechecked=[],
        deferred=[],
        notified=[],
    )
    after = _got(store, later.core.id)
    assert [m.entry_id for m in after.merged_sources] == [bob_entries[0]]
    assert [c.entry_id for c in after.corroborated_by] == [bob_entries[1]]
    assert (after.status, after.trust) == (Status.ACTIVE, 0.6)
    assert "unmerge" in _actions(store, later.core.id)
    untouched = _got(store, early.core.id)
    assert [m.entry_id for m in untouched.merged_sources] == [kept_entries[0]]
    assert [c.entry_id for c in untouched.corroborated_by] == [kept_entries[1]]
    assert untouched.trust == 0.6
    assert "unmerge" not in _actions(store, early.core.id)


def test_a_second_compromise_never_re_holds_a_reapproved_item(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    key = _enrolled(store)
    a = _signed(store, "Deploys freeze on Fridays.", key)
    clock.tick(days=2)
    b = _signed(store, "Deploys never freeze.", key)
    clock.tick(hours=1)
    first = _compromise(store, key, T0 + timedelta(days=1), context)
    assert first.held == [b.core.id]
    result = reapprove(store, b.core.id, person_id="p1", context=context, actor="p1")
    assert isinstance(result, ReapproveResult) and result.item.status is Status.ACTIVE
    clock.tick(hours=1)

    # A corrected, earlier compromise time reaches a, never b: b's re-approval is its new
    # provenance.
    second = _compromise(store, key, T0 - timedelta(hours=1), context)

    assert second.held == [a.core.id]
    assert _got(store, a.core.id).status is Status.HELD
    again = _got(store, b.core.id)
    assert (again.status, again.flags) == (Status.ACTIVE, [])
    assert _actions(store, b.core.id).count("hold") == 1
    stored = store.get_key(key.key_id)
    assert stored is not None and stored.compromised_since == T0 - timedelta(hours=1)
    # A later time given afterwards never moves the stored one, and holds nothing new.
    assert _compromise(store, key, T0 + timedelta(days=1), context).held == []
    stored = store.get_key(key.key_id)
    assert stored is not None and stored.compromised_since == T0 - timedelta(hours=1)


def test_a_rerun_after_a_failed_hold_holds_from_the_earliest_compromise_time(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A compromised key's items must never stay live: once the revocation has stored the
    # earliest compromise time, a rerun holds from it, even when given a later one.
    context = _context(clock)
    key = _enrolled(store)
    clock.tick(hours=12)
    between = _signed(store, "Deploys freeze on Fridays.", key)  # after T0, before T0 + 1d
    clock.tick(days=1)
    later = _signed(store, "Deploys never freeze.", key)
    clock.tick(hours=1)
    real = store.update_state
    failed: list[bool] = []

    def fails_once(*args: Any, **kwargs: Any) -> Item:
        if not failed:
            failed.append(True)
            raise StoreError("update_state failed: OperationalError")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "update_state", fails_once)
    with pytest.raises(StoreError):
        _compromise(store, key, T0, context)
    # The revocation stands; the hold batch rolled back whole.
    revoked = store.get_key(key.key_id)
    assert revoked is not None and (revoked.revoked_at, revoked.compromised_since) == (
        clock.now,
        T0,
    )
    assert {_got(store, i.core.id).status for i in (between, later)} == {Status.ACTIVE}
    assert store.list_notices("p1") == []

    report = _compromise(store, key, T0 + timedelta(days=1), context)

    assert report.held == sorted([between.core.id, later.core.id])
    for item in (between, later):
        assert _got(store, item.core.id).status is Status.HELD
    stored = store.get_key(key.key_id)
    assert stored is not None and stored.compromised_since == T0


def test_reapprove_needs_the_keys_person_clears_the_flag_and_rechecks(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    key = _enrolled(store)
    held = _held(store, clock, context, "Deploys freeze on Fridays.", key)
    clock.tick(hours=1)

    # Carol reads the scope but signed nothing: she may neither re-approve nor decline it.
    with pytest.raises(NotAuthorised):
        reapprove(store, held.core.id, person_id="p3", context=context, actor="p3")
    with pytest.raises(NotAuthorised):
        decline(store, held.core.id, person_id="p3", context=context, actor="p3")
    actions = _actions(store, held.core.id)
    assert (actions.count("refused_reapprove"), actions.count("refused_decline")) == (1, 1)
    assert _got(store, held.core.id) == held

    result = reapprove(store, held.core.id, person_id="p1", context=context, actor="p1")

    assert isinstance(result, ReapproveResult)
    assert (result.rechecked, result.deferred) == ([held.core.id], [])
    assert result.item == _got(store, held.core.id)
    assert (result.item.status, result.item.flags, result.item.valid_to) == (
        Status.ACTIVE,
        [],
        None,
    )
    assert _actions(store, held.core.id).count("reapprove") == 1
    # The HELD notice was dismissed in the re-approval's batch, and is kept, dismissed.
    assert [n for n in store.list_notices("p1") if n.kind is NoticeKind.HELD] == []
    [notice] = store.notices_for(held.core.id)
    assert (notice.kind, notice.dismissed_at) == (NoticeKind.HELD, clock.now)
    with pytest.raises(StoreError, match=f"^not held: {held.core.id}$"):
        reapprove(store, held.core.id, person_id="p1", context=context, actor="p1")

    # The status is the one after the re-check: a newer live neighbour supersedes this one.
    older = _held(store, clock, context, "Deploys are on Mondays.", key, valid_from=JUNE1)
    newer = _kept(store, "Deploys moved to Tuesdays.", valid_from=JUNE8)
    superseding = _context(clock, completer=_Classifier("supersedes"))

    after = reapprove(store, older.core.id, person_id="p1", context=superseding, actor="p1")

    assert isinstance(after, ReapproveResult)
    assert (after.rechecked, after.deferred) == ([older.core.id], [])
    assert (after.item.status, after.item.valid_to) == (Status.SUPERSEDED, JUNE8)
    assert after.item == _got(store, older.core.id)
    assert Link(type=LinkType.SUPERSEDES, to_id=older.core.id) in _got(store, newer.core.id).links


def test_reapprove_by_the_keys_person_who_lost_the_scope_declines(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    key = _enrolled(store)
    held = _held(store, clock, context, "Deploys freeze on Fridays.", key)
    clock.tick(hours=1)
    # Alice has left team:platform since her item was held.
    moved = _context(
        clock, persons=(ALICE_PERSON.replace(teams=["finance"]), BOB_PERSON, CAROL_PERSON)
    )

    report = reapprove(store, held.core.id, person_id="p1", context=moved, actor="p1")

    assert isinstance(report, WithdrawalReport)
    assert report.reject_reason == "approver_cannot_read_scope"
    assert store.get(held.core.id, SOLO) is None
    assert _no_tombstone(store, held)
    assert store.notices_for(held.core.id) == []  # its HELD notice went with the row
    actions = _actions(store, held.core.id)
    assert "delete_item" in actions
    assert "refused_reapprove" not in actions and "reapprove" not in actions
    assert _rejections(store, held.core.id) == ["reject_approver_cannot_read_scope"]


def test_a_tombstoned_held_item_is_declined_on_reapprove_and_leaves_no_tombstone(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    key = _enrolled(store)
    held = _held(store, clock, context, "Deploys freeze on Fridays.", key)
    secret = store.get_meta().secret
    name_key = keyed_hash(secret, held.content_hash, "name:alice")
    store.put_tombstone(new_item_id(), name_key, TombstoneKind.FORGET)
    before = _stones(store, held)
    clock.tick(hours=1)

    report = reapprove(store, held.core.id, person_id="p1", context=context, actor="p1")

    assert isinstance(report, WithdrawalReport) and report.reject_reason == "tombstone"
    assert store.get(held.core.id, SOLO) is None
    # No new stone: the forget stone stands as it was, and no other key has one.
    assert _stones(store, held) == before
    assert sum(stone is not None for stone in before) == 1
    assert _rejections(store, held.core.id) == ["reject_tombstone"]
    assert "reapprove" not in _actions(store, held.core.id)


def test_a_reapproved_item_is_matched_against_open_questions(
    store: Store, clock: FakeClock
) -> None:
    window = "When is the deploy window?"
    claim = "The deploy window is Tuesday."
    context = question_context(clock, scripted=Scripted(answers={(window, claim): 0.9}))
    key = _enrolled(store)
    held = _held(store, clock, context, claim, key)
    clock.tick(hours=1)
    # Carol asks while the answer is held: nothing can be proposed yet.
    question = make_question(window, asker=CAROL)
    [asked] = ingest(store, [question], actor="t", context=context)
    assert asked.outcome is WriteOutcome.WRITTEN
    clock.tick(hours=1)

    result = reapprove(store, held.core.id, person_id="p1", context=context, actor="p1")

    assert isinstance(result, ReapproveResult) and result.item.status is Status.ACTIVE
    state = _got(store, question.core.id).question_state
    assert state is not None and state.proposed_answers == [held.core.id]


def test_decline_removes_the_row_without_a_tombstone_and_notifies_co_contributors(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock, persons=(*PERSONS, DAVE_PERSON))
    key = _enrolled(store)
    # Carol wrote it, Alice approved and signed it; Dave and Bob merged copies of their own,
    # and Bob reads only team:finance.
    item = _signed(store, "Deploys freeze on Fridays.", key, author=CAROL)
    sources: dict[str, Source] = {}
    for author, corroborator in ((DAVE, "p4"), (BOB, "p2")):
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
    _compromise(store, key, clock.now - timedelta(seconds=1), context)
    [held_notice] = store.list_notices("p1")
    clock.tick(hours=1)

    report = decline(store, item.core.id, person_id="p1", context=context, actor="p1")

    # Its hold already unlinked it, so the decline has nothing left to unlink or re-check.
    assert report == WithdrawalReport(
        item_id=item.core.id,
        unlinked=0,
        disputes_left=[],
        disputes_closed=[],
        restored=[],
        rechecked=[],
        deferred=[],
        notified=["p4"],
    )
    assert report.reject_reason is None
    assert store.get(item.core.id, SOLO) is None
    assert _no_tombstone(store, item)
    assert "delete_item" in _actions(store, item.core.id)
    [to_dave] = store.list_notices("p4")
    assert to_dave == Notice(
        id=to_dave.id,
        recipient="p4",
        kind=NoticeKind.CO_CONTRIBUTOR,
        item_id=None,
        source_link=sources["dave"].link,
        excerpt=sources["dave"].excerpt,
        captured_at=sources["dave"].captured_at,
        created_at=clock.now,
    )
    # Bob cannot read the item, Carol wrote it, and Alice declined it herself.
    for person_id in ("p1", "p2", "p3"):
        assert store.list_notices(person_id) == []
    # The HELD notice went with the row.
    assert store.get_notice(held_notice.id) is None
    assert store.list_notices("p1", include_dismissed=True) == []


def test_a_non_reader_is_refused_before_the_held_check(
    store: Store, clock: FakeClock
) -> None:  # Scope split: no status oracle
    context = _context(clock)
    key = _enrolled(store)
    item = _signed(store, "Deploys freeze on Fridays.", key)  # active, in team:platform
    before = _got(store, item.core.id)

    # Bob cannot read team:platform: each refusal is NotAuthorised, never the StoreError
    # that would tell him the item is not held.
    with pytest.raises(NotAuthorised) as on_reapprove:
        reapprove(store, item.core.id, person_id="p2", context=context, actor="p2")
    with pytest.raises(NotAuthorised) as on_decline:
        decline(store, item.core.id, person_id="p2", context=context, actor="p2")

    actions = _actions(store, item.core.id)
    assert (actions.count("refused_reapprove"), actions.count("refused_decline")) == (1, 1)
    assert _got(store, item.core.id) == before
    # A held item gets the same answer, so the refusal says nothing of its status.
    held = _held(store, clock, context, "Deploys never freeze.", key)
    with pytest.raises(NotAuthorised) as on_held:
        reapprove(store, held.core.id, person_id="p2", context=context, actor="p2")
    assert str(on_reapprove.value) == str(on_decline.value) == str(on_held.value)
    assert _got(store, held.core.id) == held


def test_decline_refuses_an_item_that_is_not_held(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    key = _enrolled(store)
    item = _signed(store, "Deploys freeze on Fridays.", key)
    other = _kept(store, "Deploys need two approvals.")
    store.link(item.core.id, LinkType.RELATED, other.core.id, actor="t")
    store.record_vote(item.core.id, VOTERS[0], "wrong", actor="t")
    notice = notice_for_item(item, kind=NoticeKind.WIDER_CONFLICT, recipient="p1", now=T0)
    store.put_notice(notice, actor="t")

    def snapshot() -> tuple[Any, ...]:
        return (
            _got(store, item.core.id),
            store.links_to(other.core.id),
            store.list_votes(item.core.id),
            store.notices_for(item.core.id),
            store.query_audit(item_id=item.core.id),
        )

    before = snapshot()
    clock.tick(hours=1)

    with pytest.raises(StoreError, match=f"^not held: {item.core.id}$"):
        decline(store, item.core.id, person_id="p1", context=context, actor="p1")

    assert snapshot() == before  # no write and no audit event
    assert not {"delete_item", "refused_decline"} & set(_actions(store, item.core.id))
    with pytest.raises(NotFound):
        reapprove(store, new_item_id(), person_id="p1", context=context, actor="p1")
    with pytest.raises(NotFound):
        decline(store, new_item_id(), person_id="p1", context=context, actor="p1")


# --- held items no reader can settle: an admin's to find and decline -------------------------

ROOT_PERSON = Person(
    person_id="p0", display_name="Root", teams=["platform"], org="acme", admin=True
)  # an admin who reads team:platform
BOB_ON_PLATFORM = BOB_PERSON.replace(teams=["platform"])


def _orphaned_by_bob(store: Store, clock: FakeClock) -> tuple[Item, ScopeGraph, IngestContext]:
    """Bob, then in team:platform, signs a team:platform item; his key is revoked compromised
    since before it, so it is held; then Bob moves out of team:platform. The held item, the
    graph after the move and a context over it (Eve, an admin in no team, included)."""
    before = _context(clock, persons=(ALICE_PERSON, BOB_ON_PLATFORM, CAROL_PERSON, ROOT_PERSON))
    bobs = _enrolled(store, "p2", key_id="k-bob")
    held = _held(store, clock, before, "Deploys freeze on Fridays.", bobs, author=BOB)
    clock.tick(hours=1)
    after = _context(
        clock, persons=(ALICE_PERSON, BOB_PERSON, CAROL_PERSON, ROOT_PERSON, EVE_PERSON)
    )
    return held, after.graph, after


def test_orphaned_held_lists_held_items_whose_key_person_cannot_read_them(
    store: Store, clock: FakeClock
) -> None:
    orphan, graph, context = _orphaned_by_bob(store, clock)
    # Alice's own held item: she still reads team:platform, so it is hers to settle.
    alices = _enrolled(store, "p1", key_id="k-alice")
    settled_by_alice = _held(store, clock, context, "Deploys need two approvals.", alices)
    # A held item whose key record is gone (never stored here) has no key's person at all.
    gone = make_key("p3", key_id="k-gone")
    keyless = _signed(store, "Releases are tagged.", gone, status=Status.HELD)

    expected = sorted([orphan.core.id, keyless.core.id])
    as_root = orphaned_held(store, graph=graph, reader=graph.reader("p0"))
    assert [item.core.id for item in as_root] == expected
    # The listing is not the admin gate (the CLI's and the route's is): any reader of the
    # scope gets the same list.
    as_alice = orphaned_held(store, graph=graph, reader=graph.reader("p1"))
    assert [item.core.id for item in as_alice] == expected
    assert settled_by_alice.core.id not in expected
    # Bob, now in team:finance only, reads none of them.
    assert orphaned_held(store, graph=graph, reader=graph.reader("p2")) == []
    assert key_person(store, orphan) == "p2"
    assert key_person(store, settled_by_alice) == "p1"
    assert key_person(store, keyless) is None


def test_an_admin_declines_an_orphaned_held_item_but_not_one_its_key_person_reads(
    store: Store, clock: FakeClock
) -> None:
    orphan, _, context = _orphaned_by_bob(store, clock)
    alices = _enrolled(store, "p1", key_id="k-alice")
    alices_held = _held(store, clock, context, "Deploys need two approvals.", alices)
    orphan_id = orphan.core.id

    # Every refusal runs first, since the decline removes the row. Re-approval stays the
    # key's person's: root may not re-approve the orphaned item.
    with pytest.raises(NotAuthorised):
        reapprove(store, orphan_id, person_id="p0", context=context, actor="p0")
    assert _got(store, orphan_id).status is Status.HELD
    assert _actions(store, orphan_id).count("refused_reapprove") == 1
    # An admin who cannot read the scope is refused, as any non-reader is.
    with pytest.raises(NotAuthorised):
        decline(store, orphan_id, person_id="p5", context=context, actor="p5")
    assert _got(store, orphan_id).status is Status.HELD
    # A reader of the scope who is no admin is refused too.
    with pytest.raises(NotAuthorised):
        decline(store, orphan_id, person_id="p3", context=context, actor="p3")
    assert _got(store, orphan_id).status is Status.HELD
    assert _actions(store, orphan_id).count("refused_decline") == 2
    # A held item whose key's person still reads its scope is that person's alone.
    with pytest.raises(NotAuthorised):
        decline(store, alices_held.core.id, person_id="p0", context=context, actor="p0")
    assert _got(store, alices_held.core.id).status is Status.HELD
    assert _actions(store, alices_held.core.id).count("refused_decline") == 1
    clock.tick(hours=1)

    report = decline(store, orphan_id, person_id="p0", context=context, actor="p0")

    assert isinstance(report, WithdrawalReport) and report.reject_reason is None
    assert store.get(orphan_id, SOLO) is None
    assert all(stone is None for stone in _stones(store, orphan))
    deleted = [
        (event.actor, event.item_id)
        for event in store.query_audit(item_id=orphan_id)
        if event.action == "delete_item"
    ]
    assert deleted == [("p0", orphan_id)]
    assert "decline" not in _actions(store, orphan_id)
    assert _got(store, alices_held.core.id).status is Status.HELD


def test_an_admin_declining_an_orphan_they_co_contributed_to_is_not_notified(
    store: Store, clock: FakeClock
) -> None:
    # The runner is never notified of their own action, whoever's key signed the item.
    orphan, _, context = _orphaned_by_bob(store, clock)
    root = Author(person_id="p0", display_name="Root", harvester_id="h0")
    for author, corroborator in ((root, "p0"), (CAROL, "p3")):
        name = author.display_name.lower()
        source = Source(
            type="session",
            link=f"https://example.test/{name}",
            excerpt=f"{name} said so",
            captured_at=T0,
        )
        store.merge(
            orphan.core.id,
            new_item_id(),
            [source],
            corroborator,
            author=author,
            content_hash=orphan.content_hash,
            actor="t",
        )
    clock.tick(hours=1)

    report = decline(store, orphan.core.id, person_id="p0", context=context, actor="p0")

    assert report.notified == ["p3"]
    assert store.list_notices("p0") == []
    assert [notice.kind for notice in store.list_notices("p3")] == [NoticeKind.CO_CONTRIBUTOR]


# --- step 2: the questions a withdrawn answer leaves ------------------------------------------

WINDOW = "When is the deploy window?"
PERSON_P3 = Scope(kind="person", id="p3")
ERIN_PERSON = Person(person_id="p5", display_name="Erin", teams=["platform"], org="acme")


def _question_context(
    clock: FakeClock,
    *,
    persons: Sequence[Person] = PERSONS,
    owners: OwnersFile | None = None,
) -> IngestContext:
    """A question context over `persons`, classifying with a fresh `Scripted`."""
    return question_context(clock, graph=ScopeGraph.from_persons(persons), owners=owners)


def _asked(store: Store, context: IngestContext, text: str, *, asker: Author = CAROL) -> Item:
    """`asker`'s question in team:platform, ingested; the question as stored."""
    question = make_question(text, asker=asker)
    [result] = ingest(store, [question], actor="t", context=context)
    assert result.outcome is WriteOutcome.WRITTEN
    return _got(store, question.core.id)


def _closed_by(store: Store, context: IngestContext, question: Item, answer: Item) -> None:
    """Propose `answer` for the question and have its asker, Carol, confirm it."""
    propose(store, question.core.id, answer.core.id, now=context.now())
    confirm_answer(
        store, question.core.id, answer.core.id, person_id="p3", context=context, actor="p3"
    )


def _awaiting(store: Store, question: Item) -> None:
    """An undismissed answer_proposed notice about the question, to its asker, Carol."""
    notice = notice_for_item(
        question, kind=NoticeKind.ANSWER_PROPOSED, recipient="p3", now=T0 + timedelta(hours=1)
    )
    store.put_notice(notice, actor="t")


def _open_notices(store: Store, item_id: str, kind: NoticeKind) -> list[Notice]:
    return [
        notice
        for notice in store.notices_for(item_id)
        if notice.kind is kind and notice.dismissed_at is None
    ]


def _links(item: Item) -> list[tuple[LinkType, str]]:
    return [(link.type, link.to_id) for link in item.links]


def _state(store: Store, item_id: str) -> QuestionState:
    state = _got(store, item_id).question_state
    assert state is not None
    return state


def test_withdrawing_an_answer_reopens_its_questions_and_drops_its_proposals(
    store: Store, clock: FakeClock
) -> None:  # Review Focus 3
    context = _question_context(clock)
    fact = _kept(store, "The deploy window is Tuesday.")
    question = _asked(store, context, WINDOW)
    qid = question.core.id
    duplicate = _asked(store, context, WINDOW, asker=ALICE)  # the same text: a duplicate
    did = duplicate.core.id
    assert _links(duplicate) == [(LinkType.DUPLICATE_OF, qid)]
    _closed_by(store, context, question, fact)
    assert {_got(store, qid).status, _got(store, did).status} == {Status.ANSWERED}
    # A second open question with the fact among its proposals, its asker told.
    logs = _asked(store, context, "Where do deploy logs go?")
    propose(store, logs.core.id, fact.core.id, now=clock.now)
    _awaiting(store, logs)
    # Carol's own question, with the fact proposed while she was in platform.
    own = make_question(
        "Who reads the deploy logs?",
        asker=CAROL,
        scope=PERSON_P3,
        status=Status.ACTIVE,
        question_state=QuestionState(proposed_answers=[fact.core.id]),
    )
    store.insert([own], actor="t")
    _awaiting(store, own)
    clock.tick(hours=1)

    # Carol has left platform by the time Alice forgets the fact.
    left = (ALICE_PERSON, BOB_PERSON, CAROL_PERSON.model_copy(update={"teams": []}))
    forget_item(
        store,
        fact.core.id,
        person_id="p1",
        everyone=False,
        context=_question_context(clock, persons=left),
        actor="p1",
    )

    reopened = _got(store, qid)
    assert reopened.status is Status.ACTIVE
    state = _state(store, qid)
    assert (state.answered_by, state.closed_at) == (None, None)
    assert reopened.links == []
    assert store.links_to(qid) == [(did, LinkType.DUPLICATE_OF)]  # no answers link is left
    assert _got(store, did).status is Status.ACTIVE
    assert _links(_got(store, did)) == [(LinkType.DUPLICATE_OF, qid)]
    duplicate_state = _state(store, did)
    assert (duplicate_state.assigned_expert, duplicate_state.answered_by) == (None, None)
    for each in (logs, own):
        assert _state(store, each.core.id).proposed_answers == []
        assert _open_notices(store, each.core.id, NoticeKind.ANSWER_PROPOSED) == []
    reopens = [event.item_id for event in store.query_audit() if event.action == "reopen"]
    assert sorted(reopens) == sorted([qid, did])
    with pytest.raises(NotFound) as raised:
        confirm_answer(
            store, logs.core.id, fact.core.id, person_id="p3", context=context, actor="p3"
        )
    assert str(raised.value) == fact.core.id


def _closed_by_expert(store: Store, context: IngestContext, question_id: str, answer: Item) -> None:
    """Close the question with `answer`, confirmed by Alice, its expert: not its asker, so
    its asker, Carol, is told."""
    with store.batch():
        close_question(
            store, _got(store, question_id), answer, confirmer="p1", context=context, actor="p1"
        )


def test_a_reclosed_question_leaves_its_asker_one_open_question_answered_notice(
    store: Store, clock: FakeClock
) -> None:  # the M4b notifier relies on this
    context = _question_context(clock)
    question = _asked(store, context, WINDOW)
    qid = question.core.id
    first = _kept(store, "The deploy window is Tuesday.")
    _closed_by_expert(store, context, qid, first)
    [told] = _open_notices(store, qid, NoticeKind.QUESTION_ANSWERED)
    assert told.recipient == "p3"
    clock.tick(hours=1)

    # Withdrawn: the question reopens, and the notice saying it is answered is dismissed.
    forget_item(store, first.core.id, person_id="p1", everyone=False, context=context, actor="p1")
    assert _got(store, qid).status is Status.ACTIVE
    assert _open_notices(store, qid, NoticeKind.QUESTION_ANSWERED) == []
    dismissed = [n for n in store.notices_for(qid) if n.kind is NoticeKind.QUESTION_ANSWERED]
    assert [(n.id, n.dismissed_at) for n in dismissed] == [(told.id, clock.now)]
    clock.tick(hours=1)

    # Closed again: exactly one open question_answered notice, the new close's.
    second = _kept(store, "The deploy window moved to Wednesday.")
    _closed_by_expert(store, context, qid, second)
    [again] = _open_notices(store, qid, NoticeKind.QUESTION_ANSWERED)
    assert again.recipient == "p3" and again.id != told.id


def test_a_close_sends_no_second_question_answered_notice_while_one_waits(
    store: Store, clock: FakeClock
) -> None:
    context = _question_context(clock)
    question = _asked(store, context, WINDOW)
    qid = question.core.id
    # One left open by a reopen before reopening dismissed it (an M4a store's).
    stale = notice_for_item(
        question, kind=NoticeKind.QUESTION_ANSWERED, recipient="p3", now=clock.now
    )
    store.put_notice(stale, actor="t")
    clock.tick(hours=1)

    _closed_by_expert(store, context, qid, _kept(store, "The deploy window is Tuesday."))

    assert [n.id for n in _open_notices(store, qid, NoticeKind.QUESTION_ANSWERED)] == [stale.id]
    # The positive control: with none waiting, a close tells the asker.
    other = _asked(store, context, "Where do deploy logs go?")
    _closed_by_expert(store, context, other.core.id, _kept(store, "Deploy logs go to S3."))
    assert len(_open_notices(store, other.core.id, NoticeKind.QUESTION_ANSWERED)) == 1


def test_a_retracted_and_a_held_answer_reopen_alike(store: Store, clock: FakeClock) -> None:
    context = _question_context(clock)
    fact = _kept(store, "The deploy window is Tuesday.")
    question = _asked(store, context, WINDOW)
    _closed_by(store, context, question, fact)

    retract(store, fact.core.id, person_id="p1", context=context, actor="p1")

    assert _got(store, question.core.id).status is Status.ACTIVE
    assert store.links_to(question.core.id) == []

    key = _enrolled(store)
    clock.tick(hours=1)
    signed = _signed(store, "The release manager signs off a release.", key)
    since = clock.now - timedelta(seconds=1)
    release = _asked(store, context, "Who signs off a release?")
    _closed_by(store, context, release, signed)
    assert _got(store, release.core.id).status is Status.ANSWERED

    _compromise(store, key, since, context)

    assert _got(store, signed.core.id).status is Status.HELD
    assert _got(store, release.core.id).status is Status.ACTIVE
    assert store.links_to(release.core.id) == []
    assert _state(store, release.core.id).answered_by is None


def test_a_wider_answer_withdrawn_reopens_the_narrower_question(
    store: Store, clock: FakeClock
) -> None:
    context = _question_context(clock)
    wider = _kept(store, "Across acme the deploy window is Tuesday.", scope=ACME)
    question = _asked(store, context, WINDOW)
    qid = question.core.id
    _closed_by(store, context, question, wider)
    assert _links(_got(store, qid)) == [(LinkType.ANSWERED_BY, wider.core.id)]

    retract(store, wider.core.id, person_id="p1", context=context, actor="p1")

    reopened = _got(store, qid)
    assert reopened.status is Status.ACTIVE
    assert reopened.links == []
    assert _state(store, qid).closed_at is None


def test_a_reopened_question_is_routed_again_when_its_expert_left(
    store: Store, clock: FakeClock
) -> None:
    store.put_person(ERIN_PERSON, actor="t")
    owners = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p5", "p1"])])
    context = _question_context(clock, persons=(*PERSONS, ERIN_PERSON), owners=owners)
    fact = _kept(store, "The deploy window is Tuesday.")
    question = _asked(store, context, WINDOW)
    qid = question.core.id
    assert _state(store, qid).assigned_expert == "p5"
    _closed_by(store, context, question, fact)
    clock.tick(hours=1)

    # Erin is gone from the graph when Alice forgets the answer.
    without_erin = _question_context(clock, owners=owners)
    _, report = forget_item(
        store, fact.core.id, person_id="p1", everyone=False, context=without_erin, actor="p1"
    )

    assert report.rechecked == [qid]
    assert _state(store, qid).assigned_expert == "p1"
    assigned = [
        notice.item_id
        for notice in store.list_notices("p1")
        if notice.kind is NoticeKind.QUESTION_ASSIGNED
    ]
    assert assigned == [qid]


# --- a withdrawn item's messages (M4b Task 13) ------------------------------------------------


def _message(**fields: Any) -> OutboxMessage:
    """A NOTICE message to p3 created at T0, with `fields` laid over it."""
    base: dict[str, Any] = {
        "id": new_item_id(),
        "kind": MessageKind.NOTICE,
        "recipients": ["p3"],
        "notice_id": new_item_id(),
        "created_at": T0,
        "not_before": T0,
    }
    return OutboxMessage.build(**(base | fields))


def _put(store: Store, **fields: Any) -> OutboxMessage:
    message = _message(**fields)
    store.put_message(message, actor="t")
    return message


def _message_state(store: Store, message: OutboxMessage) -> MessageState:
    stored = store.get_message(message.id)
    assert stored is not None
    return stored.state


def _naming(store: Store, item_id: str) -> dict[str, OutboxMessage]:
    """Five messages about the item, one per state a recall treats differently."""
    sent = MessageState.SENT
    return {
        "sent": _put(
            store, item_id=item_id, state=sent, attempts=1, sent_at=T0, transport_ref="fake-1"
        ),
        "pending": _put(store, item_id=item_id),
        "thread": _put(
            store,
            kind=MessageKind.DISPUTE_THREAD,
            notice_id=None,
            dispute_id=new_item_id(),
            event="opened",
            recipients=["p1", "p3"],
            state=sent,
            attempts=1,
            sent_at=T0,
            transport_ref="fake-2",
            included=[item_id],
        ),
        "failed": _put(
            store,
            state=MessageState.FAILED,
            attempts=8,
            error="TransportError",
            included=[item_id],
        ),
        "unreachable": _put(
            store,
            state=MessageState.FAILED,
            attempts=1,
            error="RecipientUnreachable",
            included=[item_id],
        ),
        # unreachable on attempt 2, after an attempt that may have delivered it (T13-1)
        "unreachable_later": _put(
            store,
            state=MessageState.FAILED,
            attempts=2,
            error="RecipientUnreachable",
            included=[item_id],
        ),
    }


@pytest.fixture(params=["memory", "sqlite", "postgres"])
def recall_store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    """A store of each adapter for the recall test, Postgres included (skipped without
    HIVEWISE_PG_DSN): `recall_for_item` reads the outbox inside the batch that wrote it."""
    embedder = FakeEmbedder(dimension=64)
    if request.param == "memory":
        yield MemoryStore(embedder, clock=clock)
        return
    if request.param == "sqlite":
        sqlite = SqliteStore(":memory:", embedder, clock=clock)
        yield sqlite
        sqlite.close()
        return
    with fresh_schema(require_dsn()) as dsn:
        pg = PgStore(dsn, embedder, clock=clock)
        try:
            yield pg
        finally:
            pg.close()


def test_withdrawing_an_item_recalls_its_messages(recall_store: Store, clock: FakeClock) -> None:
    store = recall_store
    context = _context(clock)
    x = _kept(store, "Deploys happen on Tuesday.")
    messages = _naming(store, x.core.id)
    other = _put(
        store,
        item_id=new_item_id(),
        state=MessageState.SENT,
        attempts=1,
        sent_at=T0,
        transport_ref="fake-3",
    )

    forget_item(store, x.core.id, person_id="p1", everyone=False, context=context, actor="p1")

    assert _message_state(store, messages["sent"]) is MessageState.RECALL
    assert _message_state(store, messages["pending"]) is MessageState.CANCELLED
    assert _message_state(store, messages["thread"]) is MessageState.RECALL
    assert _message_state(store, other) is MessageState.SENT
    assert _message_state(store, messages["failed"]) is MessageState.UNDELETABLE
    undeletable = messages["failed"].id
    assert any(
        e.action == "message_undeletable" and e.related_id == undeletable
        for e in store.query_audit()
    )
    assert _message_state(store, messages["unreachable"]) is MessageState.FAILED
    assert _message_state(store, messages["unreachable_later"]) is MessageState.UNDELETABLE
    recalled = store.get_message(messages["sent"].id)
    assert recalled is not None
    assert recalled.transport_ref == "fake-1"

    # a retraction recalls the same way
    y = _kept(store, "Deploys never happen on Friday.")
    sent_y = _put(
        store, item_id=y.core.id, state=MessageState.SENT, attempts=1, sent_at=T0, transport_ref="r"
    )
    retract(store, y.core.id, person_id="p1", context=context, actor="p1")
    assert _message_state(store, sent_y) is MessageState.RECALL

    # and so does a hold
    key = _enrolled(store)
    z = _signed(store, "Deploys freeze on holidays.", key)
    sent_z = _put(
        store, item_id=z.core.id, state=MessageState.SENT, attempts=1, sent_at=T0, transport_ref="h"
    )
    clock.tick(seconds=1)
    _compromise(store, key, clock.now - timedelta(seconds=2), context)
    held = store.get(z.core.id, SOLO)
    assert held is not None
    assert held.status is Status.HELD
    assert _message_state(store, sent_z) is MessageState.RECALL

    # and so does a decline of a held item
    w = _held(store, clock, context, "Deploys pause at night.", key)
    sent_w = _put(
        store, item_id=w.core.id, state=MessageState.SENT, attempts=1, sent_at=T0, transport_ref="d"
    )
    decline(store, w.core.id, person_id="p1", context=context, actor="p1")
    assert store.get(w.core.id, SOLO) is None
    assert _message_state(store, sent_w) is MessageState.RECALL
