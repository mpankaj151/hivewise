"""The question write path: an approved question is verified, checked against tombstones,
compared with the open questions in its scope, written active and routed to an expert who
is never its asker; a duplicate links to the earliest it repeats and is not routed."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hivewise_core.classify import ClassifyRole
from hivewise_core.errors import BudgetExhausted
from hivewise_core.ingest import WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import INGEST_READER, IngestContext
from hivewise_core.matching import (
    QUESTION_SOURCE,
    duplicate_target,
    flagged_reviewer,
    route_question,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder, TokenBudget
from hivewise_core.owners import OwnersEntry, OwnersFile, Routing
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.records import AuditEvent, NoticeKind, Person
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Kind,
    LinkType,
    QuestionState,
    Scope,
    Status,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_core.testing.factories import (
    ALICE,
    BOB,
    T0,
    TEAM_PERSONS,
    FakeClock,
    make_item,
)
from hivewise_core.testing.questions import Scripted, make_question, question_context
from hivewise_sqlite.store import SqliteStore

CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
# An admin who reads team:platform, beside the team's people.
ERIN = Author(person_id="p5", display_name="Erin", harvester_id="h5")
ERIN_PERSON = Person(
    person_id="p5", display_name="Erin", teams=["platform"], org="acme", admin=True
)
PERSON_P1 = Scope(kind="person", id="p1")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    embedder = FakeEmbedder(dimension=64)
    made: Store
    if request.param == "memory":
        made = MemoryStore(embedder, clock=clock)
    else:
        made = SqliteStore(":memory:", embedder, clock=clock)
    for person in TEAM_PERSONS:
        made.put_person(person, actor="test")
    yield made
    made.close()


def _owners(*experts: str) -> OwnersFile:
    return OwnersFile(entries=[OwnersEntry(topic="deploys", experts=list(experts))])


def _context(clock: FakeClock, *experts: str, scripted: Scripted | None = None) -> IngestContext:
    return question_context(clock, scripted=scripted, owners=_owners(*experts))


def _got(store: Store, item_id: str) -> Item:
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    return item


def _rows(store: Store, action: str) -> list[AuditEvent]:
    return [event for event in store.query_audit() if event.action == action]


def _skipped(store: Store) -> list[str | None]:
    return [event.related_id for event in _rows(store, "expert_skipped")]


def _assigned_to(store: Store, recipient: str) -> list[str | None]:
    """The item ids of the recipient's question_assigned notices, in notice order."""
    return [
        notice.item_id
        for notice in store.list_notices(recipient)
        if notice.kind is NoticeKind.QUESTION_ASSIGNED
    ]


def _carol_fact(store: Store) -> None:
    """Carol's one active fact on "deploys" in team:platform: she is the topic's top author."""
    store.insert(
        [make_item(Status.ACTIVE, author=CAROL, claim="Deploys run on Tuesdays.")], actor="ingest"
    )


def _approved_by(question: Item, approver: str) -> Item:
    approval = Approval(approver=approver, approved_at=T0)
    return question.model_copy(
        update={"core": question.core.model_copy(update={"approval": approval})}
    )


def _state(store: Store, item_id: str) -> QuestionState:
    state = _got(store, item_id).question_state
    assert state is not None
    return state


def test_an_approved_question_is_written_active_and_routed(store: Store, clock: FakeClock) -> None:
    scripted = Scripted()
    question = make_question(asker=ALICE)

    [result] = ingest(
        store, [question], actor="t", context=_context(clock, "p3", scripted=scripted)
    )

    assert result == WriteResult(id=question.core.id, outcome=WriteOutcome.WRITTEN)
    assert result.target_id is None
    got = _got(store, question.core.id)
    assert (got.status, got.core.kind, got.trust) == (Status.ACTIVE, Kind.OPEN_QUESTION, 0.5)
    assert got.ingested_at is not None
    assert got.core.sources[0].type == QUESTION_SOURCE
    assert got.question_state == QuestionState(assigned_expert="p3")
    [notice] = store.list_notices("p3")
    assert (notice.kind, notice.item_id, notice.excerpt) == (
        NoticeKind.QUESTION_ASSIGNED,
        question.core.id,
        "When is the deploy window?",
    )
    assert store.list_notices("p1") == []  # the asker is told nothing
    assert "Classification" not in scripted.calls  # no other question exists
    assert duplicate_target(got) is None


def test_a_question_is_never_routed_to_its_asker(store: Store, clock: FakeClock) -> None:
    # The asker is the one listed expert: passed over, logged, and no one else is eligible.
    alone = make_question(asker=ALICE)
    [result] = ingest(store, [alone], actor="t", context=_context(clock, "p1"))
    assert result.outcome is WriteOutcome.WRITTEN
    assert _state(store, alone.core.id).assigned_expert is None
    assert store.list_notices("p1") == []
    assert _skipped(store) == ["p1"]
    assert _rows(store, "assign_expert") == []

    # The next listed expert takes it.
    hotfix = make_question("Who approves a hotfix?", asker=ALICE)
    [result] = ingest(store, [hotfix], actor="t", context=_context(clock, "p1", "p3"))
    assert result == WriteResult(id=hotfix.core.id, outcome=WriteOutcome.WRITTEN)
    assert _state(store, hotfix.core.id).assigned_expert == "p3"
    assert _assigned_to(store, "p3") == [hotfix.core.id]
    assert store.list_notices("p1") == []
    assert _skipped(store) == ["p1", "p1"]
    [assigned] = _rows(store, "assign_expert")
    assert (assigned.item_id, assigned.related_id) == (hotfix.core.id, "p3")

    # After the listed experts, the scope's fallback: the top author on the topic.
    _carol_fact(store)
    notes = make_question("Where do release notes go?", asker=ALICE)
    ingest(store, [notes], actor="t", context=_context(clock, "p1"))
    assert _state(store, notes.core.id).assigned_expert == "p3"
    assert _assigned_to(store, "p3") == [hotfix.core.id, notes.core.id]
    assert _skipped(store) == ["p1", "p1", "p1"]

    # The asker's own person scope: no expert, no notice, nothing skipped.
    own = make_question(asker=ALICE, scope=PERSON_P1)
    [result] = ingest(store, [own], actor="t", context=_context(clock, "p1"))
    assert result.outcome is WriteOutcome.WRITTEN
    assert _state(store, own.core.id).assigned_expert is None
    assert store.list_notices("p1") == []
    assert _skipped(store) == ["p1", "p1", "p1"]


def test_a_question_with_no_eligible_expert_is_written_unassigned(
    store: Store, clock: FakeClock
) -> None:
    # Three readers of org:acme, no listed expert and no author on the topic.
    question = make_question(asker=ALICE, scope=Scope(kind="org", id="acme"), topics=("nothing",))

    [result] = ingest(store, [question], actor="t", context=_context(clock))

    assert result == WriteResult(id=question.core.id, outcome=WriteOutcome.WRITTEN)
    assert _state(store, question.core.id).assigned_expert is None
    assert [store.list_notices(p) for p in ("p1", "p2", "p3")] == [[], [], []]


def test_a_duplicate_question_links_to_the_earliest_and_is_not_routed(
    store: Store, clock: FakeClock
) -> None:
    first = make_question("When is the deploy window?", asker=ALICE)
    ingest(store, [first], actor="t", context=_context(clock, "p3"))
    assert _assigned_to(store, "p3") == [first.core.id]
    clock.tick(minutes=1)

    # An exact resend: a new id, the same text up to case and trailing punctuation.
    scripted = Scripted()
    resend = make_question("WHEN IS THE DEPLOY WINDOW", asker=ALICE)
    [result] = ingest(store, [resend], actor="t", context=_context(clock, "p3", scripted=scripted))
    assert result == WriteResult(
        id=resend.core.id, outcome=WriteOutcome.WRITTEN, target_id=first.core.id
    )
    got = _got(store, resend.core.id)
    assert [(link.type, link.to_id) for link in got.links] == [
        (LinkType.DUPLICATE_OF, first.core.id)
    ]
    assert duplicate_target(got) == first.core.id
    assert got.status is Status.ACTIVE
    assert _state(store, resend.core.id).assigned_expert is None
    assert _assigned_to(store, "p3") == [first.core.id]  # no new notice
    assert "Classification" not in scripted.calls  # an exact match needs no model

    # A paraphrase the classify role calls a duplicate links to the first too.
    paraphrase = make_question("Which day do we deploy?", asker=CAROL)
    scripted = Scripted(duplicates=[("Which day do we deploy?", "When is the deploy window?")])
    [result] = ingest(
        store, [paraphrase], actor="t", context=_context(clock, "p3", scripted=scripted)
    )
    assert result.target_id == first.core.id
    assert duplicate_target(_got(store, paraphrase.core.id)) == first.core.id
    assert _assigned_to(store, "p3") == [first.core.id]

    # A linked question is never compared, so a duplicate of the paraphrase alone is new.
    third = make_question("Which deploy day is it?", asker=ALICE)
    scripted = Scripted(duplicates=[("Which deploy day is it?", "Which day do we deploy?")])
    [result] = ingest(store, [third], actor="t", context=_context(clock, "p3", scripted=scripted))
    assert result == WriteResult(id=third.core.id, outcome=WriteOutcome.WRITTEN)
    assert _got(store, third.core.id).links == []
    assert _state(store, third.core.id).assigned_expert == "p3"
    assert _assigned_to(store, "p3") == [first.core.id, third.core.id]

    # The same text in another scope is no duplicate; bob, finance's only reader, asked it.
    finance = make_question(asker=BOB, scope=Scope(kind="team", id="finance"))
    [result] = ingest(store, [finance], actor="t", context=_context(clock, "p3"))
    assert result == WriteResult(id=finance.core.id, outcome=WriteOutcome.WRITTEN)
    assert _got(store, finance.core.id).links == []
    assert _state(store, finance.core.id).assigned_expert is None


def test_step_one_refuses_a_question_its_approver_may_not_approve(
    store: Store, clock: FakeClock
) -> None:
    graph = ScopeGraph.from_persons([*TEAM_PERSONS, ERIN_PERSON])
    context = question_context(clock, graph=graph, owners=_owners("p3"))
    flagged = [INJECTION_SUSPECT]
    reviewed = QuestionState(assigned_expert="p3")
    refused = [
        (_approved_by(make_question(asker=ALICE), "p2"), "approver_cannot_read_scope"),
        (_approved_by(make_question(asker=ALICE), "p3"), "approver_not_asker"),
        (
            make_question(asker=ALICE, flags=flagged, question_state=reviewed),
            "approver_not_reviewer",
        ),
        (make_question(asker=ERIN, flags=flagged), "approver_not_reviewer"),
    ]
    for question, reason in refused:
        [result] = ingest(store, [question], actor="t", context=context)
        assert result == WriteResult(
            id=question.core.id, outcome=WriteOutcome.REJECTED, reason=reason
        )
        actions = [row.action for row in store.query_audit(item_id=question.core.id)]
        assert actions == [f"reject_{reason}"]
        assert store.get(question.core.id, INGEST_READER) is None

    # Its reviewer approves a flagged question; it is written active, flags kept, and routed
    # afresh (p5 is now listed first).
    rerouted = question_context(clock, graph=graph, owners=_owners("p5", "p3"))
    approved = _approved_by(
        make_question(asker=ALICE, flags=flagged, question_state=reviewed), "p3"
    )
    [result] = ingest(store, [approved], actor="t", context=rerouted)
    assert result == WriteResult(id=approved.core.id, outcome=WriteOutcome.WRITTEN)
    got = _got(store, approved.core.id)
    assert (got.status, got.flags) == (Status.ACTIVE, [INJECTION_SUSPECT])
    assert got.question_state == QuestionState(assigned_expert="p5")
    assert _assigned_to(store, "p5") == [approved.core.id]

    # With no reviewer, an admin who reads the scope and did not ask it approves it.
    unreviewed = _approved_by(
        make_question("Who approves a hotfix?", asker=ALICE, flags=flagged), "p5"
    )
    [result] = ingest(store, [unreviewed], actor="t", context=context)
    assert result == WriteResult(id=unreviewed.core.id, outcome=WriteOutcome.WRITTEN)


def test_a_flagged_questions_reviewer_is_never_its_asker(store: Store, clock: FakeClock) -> None:
    question = make_question(asker=ALICE, flags=[INJECTION_SUSPECT], status=Status.CANDIDATE)

    def reviewer(*experts: str, item: Item = question) -> Routing:
        return flagged_reviewer(store, item, context=_context(clock, *experts))

    # Only routing logs the passed-over asker.
    assert reviewer("p1", "p3") == Routing(owner="p3", skipped=[])
    routed = route_question(store, question, context=_context(clock, "p1", "p3"))
    assert routed == Routing(owner="p3", skipped=["p1"])
    # p2 reads only team:finance.
    assert reviewer("p2", "p1", "p3") == Routing(owner="p3", skipped=["p2"])
    # With no other eligible reviewer, it waits.
    assert reviewer("p1") == Routing(owner=None, skipped=[])
    _carol_fact(store)
    assert reviewer("p1") == Routing(owner="p3", skipped=[])
    # In the asker's own person scope the asker is its only reader, and reviews it.
    own = make_question(asker=ALICE, scope=PERSON_P1, flags=[INJECTION_SUSPECT])
    assert reviewer("p3", item=own) == Routing(owner="p1", skipped=[])


def test_a_tombstoned_question_is_blocked(store: Store, clock: FakeClock) -> None:
    context = _context(clock, "p3")
    asked = make_question(asker=ALICE)
    ingest(store, [asked], actor="t", context=context)
    store.forget(asked.core.id, actor="t")

    again = make_question(asker=ALICE)
    [result] = ingest(store, [again], actor="t", context=context)

    assert result == WriteResult(id=again.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone")
    assert store.get(again.core.id, INGEST_READER) is None
    assert [row.item_id for row in _rows(store, "reject_tombstone")] == [again.core.id]
    # The stone is per author.
    carol = make_question(asker=CAROL)
    [result] = ingest(store, [carol], actor="t", context=context)
    assert result.outcome is WriteOutcome.WRITTEN


def test_a_resent_question_id_is_a_no_op(store: Store, clock: FakeClock) -> None:
    context = _context(clock, "p3")
    question = make_question(asker=ALICE)

    ingest(store, [question], actor="t", context=context)
    [again] = ingest(store, [question], actor="t", context=context)

    assert again == WriteResult(id=question.core.id, outcome=WriteOutcome.NOOP)
    assert [q.core.id for q in store.list_questions(scopes=None)] == [question.core.id]
    assert _assigned_to(store, "p3") == [question.core.id]


def test_a_spent_classify_budget_writes_nothing(store: Store, clock: FakeClock) -> None:
    window = make_question("When is the deploy window?", asker=ALICE)
    ingest(store, [window], actor="t", context=_context(clock, "p3"))
    spent = question_context(
        clock,
        owners=_owners("p3"),
        classifier=ClassifyRole(Scripted(), TokenBudget("classify", 0)),
    )
    # Shared words, so the search shortlists the first; another hash, so no exact match.
    freeze = make_question("When is the deploy freeze?", asker=ALICE)

    with pytest.raises(BudgetExhausted):
        ingest(store, [freeze], actor="t", context=spent)

    assert store.get(freeze.core.id, INGEST_READER) is None
    assert [q.core.id for q in store.list_questions(scopes=None)] == [window.core.id]
