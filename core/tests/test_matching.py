"""The question write path: an approved question is verified, checked against tombstones,
compared with the open questions in its scope, written active and routed to an expert who
is never its asker; a duplicate links to the earliest it repeats and is not routed.

Step 7 for items: a written knowledge item is proposed to each open question in its own or a
narrower scope that it answers, and the asker is told once; a narrower item that answers a
question is flagged `wider_conflict` instead. A failed match leaves the item written.

Closing: a question closes with every open duplicate of it, each linked to the answer and
its asker told; auto-close, off by default, closes a question at or above its threshold.

Reopening and re-checking: a reopened question keeps no answers link, so a re-close holds
exactly one; a re-checked question links to the earliest surviving duplicate, or is routed
and gathers the later duplicates; a linked or closed one is left alone."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from hivewise_core.classify import ClassifyRole
from hivewise_core.errors import BudgetExhausted, StoreError
from hivewise_core.ingest import WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import (
    INGEST_READER,
    WIDER_CONFLICT,
    IngestContext,
    notice_for_item,
)
from hivewise_core.matching import (
    QUESTION_SOURCE,
    close_question,
    drop_proposals,
    duplicate_target,
    flagged_reviewer,
    match_questions,
    reopen_question,
    resettle_question,
    route_question,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage
from hivewise_core.owners import OwnersEntry, OwnersFile, Routing
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.questions import confirm_answer
from hivewise_core.records import AuditEvent, Notice, NoticeKind, Person
from hivewise_core.review import accept
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Kind,
    LinkType,
    QuestionState,
    Scope,
    Status,
    new_item_id,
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
from hivewise_core.testing.questions import (
    TEAM_PLATFORM,
    Scripted,
    make_question,
    propose,
    question_context,
)
from hivewise_core.withdrawal import forget_item, retract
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


# --- step 7 for items: proposals ------------------------------------------------------------

WINDOW = "When is the deploy window?"
ACME = Scope(kind="org", id="acme")
FINANCE = Scope(kind="team", id="finance")


def _asked(store: Store, clock: FakeClock, text: str = WINDOW, *, asker: Author = CAROL) -> Item:
    """`asker`'s question, ingested in team:platform with p1 its listed expert; the question
    as stored."""
    question = make_question(text, asker=asker)
    [result] = ingest(store, [question], actor="t", context=_context(clock, "p1"))
    assert result.outcome is WriteOutcome.WRITTEN
    return _got(store, question.core.id)


def _fact(claim: str, *, author: Author = ALICE, scope: Scope = TEAM_PLATFORM) -> Item:
    """A candidate fact by `author` in `scope`, approved by its author."""
    assert author.person_id is not None
    approval = Approval(approver=author.person_id, approved_at=T0)
    return make_item(Status.CANDIDATE, claim=claim, author=author, scope=scope, approval=approval)


def _ingest(
    store: Store, clock: FakeClock, item: Item, scripted: Scripted, **overrides: Any
) -> WriteResult:
    context = question_context(clock, scripted=scripted, owners=_owners("p1"), **overrides)
    [result] = ingest(store, [item], actor="t", context=context)
    return result


def _proposed(store: Store, question_id: str) -> list[str]:
    return _state(store, question_id).proposed_answers


def _answer_proposed(store: Store, recipient: str) -> list[Notice]:
    """The recipient's undismissed answer_proposed notices, in notice order."""
    return [
        notice
        for notice in store.list_notices(recipient)
        if notice.kind is NoticeKind.ANSWER_PROPOSED
    ]


def test_a_matching_item_is_proposed_to_the_asker(store: Store, clock: FakeClock) -> None:
    question = _asked(store, clock)
    qid = question.core.id
    fact = _fact("The deploy window is Tuesday.")

    result = _ingest(store, clock, fact, Scripted(answers={(WINDOW, fact.core.claim): 0.9}))

    assert result == WriteResult(id=fact.core.id, outcome=WriteOutcome.WRITTEN)
    assert _proposed(store, qid) == [fact.core.id]
    got = _got(store, qid)
    assert got.status is Status.ACTIVE
    assert got.links == []  # proposed, never linked answered_by
    [notice] = _answer_proposed(store, "p3")
    assert notice.item_id == qid
    [row] = _rows(store, "propose_answer")
    assert (row.item_id, row.related_id) == (qid, fact.core.id)

    # A second matching fact is proposed too; the asker still has one notice waiting.
    second = _fact("The deploy window opens at nine.")
    _ingest(store, clock, second, Scripted(answers={(WINDOW, second.core.claim): 0.8}))
    assert _proposed(store, qid) == [fact.core.id, second.core.id]
    assert [n.item_id for n in _answer_proposed(store, "p3")] == [qid]
    assert [row.related_id for row in _rows(store, "propose_answer")] == [
        fact.core.id,
        second.core.id,
    ]

    # A fact the script does not match is asked about and leaves the question as it was.
    before = _got(store, qid)
    scripted = Scripted()
    _ingest(store, clock, _fact("The deploy window closes at noon."), scripted)
    assert "QuestionMatch" in scripted.calls
    assert _got(store, qid) == before

    # No open question in a related scope: no question-match call at all.
    scripted = Scripted()
    elsewhere = _fact("The deploy window for finance is Monday.", author=BOB, scope=FINANCE)
    assert _ingest(store, clock, elsewhere, scripted).outcome is WriteOutcome.WRITTEN
    assert "QuestionMatch" not in scripted.calls

    # The asker wrote the answer: it is proposed, and no notice about it goes to the asker.
    signoff = _asked(store, clock, "Who signs off a release?")
    own = _fact("The release manager signs off a release.", author=CAROL)
    _ingest(store, clock, own, Scripted(answers={(signoff.core.claim, own.core.claim): 0.9}))
    assert _proposed(store, signoff.core.id) == [own.core.id]
    assert [n.item_id for n in _answer_proposed(store, "p3")] == [qid]


def test_only_the_same_or_a_wider_scope_can_answer(store: Store, clock: FakeClock) -> None:
    question = _asked(store, clock)
    qid = question.core.id

    # Wider: an org:acme fact answers a team:platform question.
    wider = _fact("Across acme the deploy window is Tuesday.", scope=ACME)
    _ingest(store, clock, wider, Scripted(answers={(WINDOW, wider.core.claim): 0.9}))
    assert _proposed(store, qid) == [wider.core.id]

    # Narrower: alice's own person scope never answers it. Her fact is flagged and she is
    # asked for a wider-scoped copy.
    before = _got(store, qid)
    narrower = _fact("My deploy window is Wednesday.", scope=PERSON_P1)
    _ingest(store, clock, narrower, Scripted(answers={(WINDOW, narrower.core.claim): 0.9}))
    assert _got(store, qid) == before
    assert _got(store, narrower.core.id).flags == [WIDER_CONFLICT]
    [notice] = [n for n in store.list_notices("p1") if n.kind is NoticeKind.WIDER_CONFLICT]
    assert notice.item_id == narrower.core.id
    assert [row.related_id for row in _rows(store, "propose_answer")] == [wider.core.id]

    # Unrelated: a team:finance fact is never asked about a team:platform question.
    finance = _fact("The finance deploy window is Monday.", author=BOB, scope=FINANCE)
    scripted = Scripted(answers={(WINDOW, finance.core.claim): 0.9})
    _ingest(store, clock, finance, scripted)
    assert "QuestionMatch" not in scripted.calls
    assert _got(store, qid) == before
    assert _got(store, finance.core.id).flags == []


def test_duplicates_and_flagged_questions_are_never_matched(store: Store, clock: FakeClock) -> None:
    question = _asked(store, clock)
    duplicate = _asked(store, clock, asker=ALICE)  # the same text: it links duplicate_of
    assert duplicate_target(duplicate) == question.core.id
    flagged_text = "Who owns the deploy window?"
    flagged = make_question(
        flagged_text,
        asker=CAROL,
        approved=False,
        flags=[INJECTION_SUSPECT],
        question_state=QuestionState(assigned_expert="p1"),
    )
    store.put_candidate(flagged)
    candidate = _got(store, flagged.core.id)
    fact = _fact("The deploy window is Tuesday.")
    answers = {(WINDOW, fact.core.claim): 0.9, (flagged_text, fact.core.claim): 0.9}
    scripted = Scripted(answers=answers)

    _ingest(store, clock, fact, scripted)

    assert scripted.calls.count("QuestionMatch") == 1
    assert _proposed(store, question.core.id) == [fact.core.id]
    assert _proposed(store, duplicate.core.id) == []
    assert _got(store, flagged.core.id) == candidate


def test_a_failed_match_leaves_the_item_written_and_reported(
    store: Store, clock: FakeClock
) -> None:
    qid = _asked(store, clock).core.id

    # A classify outage during step 7.
    fact = _fact("The deploy window is Tuesday.")
    result = _ingest(store, clock, fact, Scripted(fail=StoreError))
    assert result == WriteResult(id=fact.core.id, outcome=WriteOutcome.WRITTEN)
    assert _got(store, fact.core.id).status is Status.ACTIVE
    assert [row.item_id for row in _rows(store, "match_deferred")] == [fact.core.id]
    assert _proposed(store, qid) == []
    assert _answer_proposed(store, "p3") == []

    # Step 5 spends the budget on the one knowledge neighbour, so step 7 makes no call.
    scripted = Scripted(usage=Usage(prompt_tokens=5))
    spent = ClassifyRole(scripted, TokenBudget("classify", 1))
    later = _fact("The deploy window moved to Thursday.")
    result = _ingest(store, clock, later, scripted, classifier=spent)
    assert result == WriteResult(id=later.core.id, outcome=WriteOutcome.WRITTEN)
    assert scripted.calls == ["Classification"]
    assert [row.item_id for row in _rows(store, "match_deferred")] == [
        fact.core.id,
        later.core.id,
    ]
    assert _proposed(store, qid) == []

    # Through review.accept: written, and the run does not stop on step 7's budget. Step 5
    # now classifies two neighbours, which spend the budget between them.
    queued = make_item(Status.CANDIDATE, claim="The deploy window is all of Friday.")
    store.put_candidate(queued)
    scripted = Scripted(usage=Usage(prompt_tokens=5))
    context = question_context(
        clock,
        scripted=scripted,
        owners=_owners("p1"),
        classifier=ClassifyRole(scripted, TokenBudget("classify", 10)),
    )
    report = accept(
        store,
        [queued.core.id],
        reviewer="p1",
        approver="p1",
        actor="p1",
        include_flagged=False,
        context=context,
    )
    assert report.written == [WriteResult(id=queued.core.id, outcome=WriteOutcome.WRITTEN)]
    assert report.stopped is None
    assert scripted.calls == ["Classification", "Classification"]
    assert _rows(store, "match_deferred")[-1].item_id == queued.core.id
    assert _proposed(store, qid) == []


def test_superseded_and_merged_writes_are_not_matched(store: Store, clock: FakeClock) -> None:
    qid = _asked(store, clock).core.id
    claim = "The deploy window is Tuesday."
    old = make_item(Status.SUPERSEDED, claim=claim)
    store.insert([old], actor="t")
    scripted = Scripted(answers={(WINDOW, claim): 0.9})
    context = question_context(clock, scripted=scripted, owners=_owners("p1"))

    assert match_questions(store, _got(store, old.core.id), context=context, actor="t") == []
    assert "QuestionMatch" not in scripted.calls
    assert _proposed(store, qid) == []

    # The first live copy is proposed; an exact duplicate merges into it and is not matched.
    first = _fact(claim)
    _ingest(store, clock, first, Scripted(answers={(WINDOW, claim): 0.9}))
    assert _proposed(store, qid) == [first.core.id]
    scripted = Scripted(answers={(WINDOW, claim): 0.9})
    result = _ingest(store, clock, _fact(claim, author=CAROL), scripted)
    assert result.outcome is WriteOutcome.MERGED
    assert "QuestionMatch" not in scripted.calls
    assert _proposed(store, qid) == [first.core.id]


class _Superseding(Scripted):
    """`Scripted`, except that every `Classification` pair is labelled `supersedes`."""

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if schema.get("title") == "Classification":
            self.calls.append("Classification")
            return Completion(data={"label": "supersedes"}, usage=Usage())
        return super().complete_json(prompt, schema)


def test_a_late_older_item_written_superseded_is_not_matched(
    store: Store, clock: FakeClock
) -> None:
    qid = _asked(store, clock).core.id
    newer = make_item(Status.ACTIVE, claim="The deploy window moved to Thursday.")
    newer = newer.model_copy(
        update={"core": newer.core.model_copy(update={"valid_from": T0 + timedelta(days=7)})}
    )
    store.insert([newer], actor="t")
    older = _fact("The deploy window is Tuesday.")  # valid from T0, a week before
    scripted = _Superseding(answers={(WINDOW, older.core.claim): 0.9})

    result = _ingest(store, clock, older, scripted)

    assert result == WriteResult(id=older.core.id, outcome=WriteOutcome.WRITTEN)
    assert _got(store, older.core.id).status is Status.SUPERSEDED
    assert scripted.calls == ["Classification"]  # no QuestionMatch call
    assert _proposed(store, qid) == []
    assert _answer_proposed(store, "p3") == []
    assert _rows(store, "propose_answer") == []


class _ConcurrentRun(Scripted):
    """`Scripted`, except that before it answers a `QuestionMatch` call it proposes the
    item for the question through `propose`, as a run racing this one would."""

    def __init__(
        self, store: Store, question_id: str, item_id: str, clock: FakeClock, **script: Any
    ) -> None:
        super().__init__(**script)
        self._race = (store, question_id, item_id, clock)

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if schema.get("title") == "QuestionMatch":
            store, question_id, item_id, clock = self._race
            propose(store, question_id, item_id, now=clock.now)
        return super().complete_json(prompt, schema)


def test_a_question_proposed_meanwhile_is_not_proposed_again(
    store: Store, clock: FakeClock
) -> None:
    qid = _asked(store, clock).core.id
    fact = _fact("The deploy window is Tuesday.")
    scripted = _ConcurrentRun(
        store, qid, fact.core.id, clock, answers={(WINDOW, fact.core.claim): 0.9}
    )

    result = _ingest(store, clock, fact, scripted)

    assert result == WriteResult(id=fact.core.id, outcome=WriteOutcome.WRITTEN)
    assert scripted.calls.count("QuestionMatch") == 1
    assert _proposed(store, qid) == [fact.core.id]
    assert len(_rows(store, "propose_answer")) == 1


def test_a_failure_inside_the_batch_proposes_nothing(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = _asked(store, clock).core.id
    owner = _asked(store, clock, "Who owns the deploy window?").core.id
    fact = _fact("The deploy window is Tuesday, and the release team owns it.")
    answers = {
        (WINDOW, fact.core.claim): 0.9,
        ("Who owns the deploy window?", fact.core.claim): 0.9,
    }
    # The second question's write in step 7's batch fails, after the first's has been made.
    update_question = store.update_question
    writes: list[str] = []

    def failing_second(item_id: str, state: QuestionState, *, actor: str) -> Item:
        writes.append(item_id)
        if len(writes) == 2:
            raise StoreError("scripted")
        return update_question(item_id, state, actor=actor)

    monkeypatch.setattr(store, "update_question", failing_second)

    result = _ingest(store, clock, fact, Scripted(answers=answers))

    assert result == WriteResult(id=fact.core.id, outcome=WriteOutcome.WRITTEN)
    assert sorted(writes) == sorted([window, owner])
    assert _proposed(store, window) == [] and _proposed(store, owner) == []
    assert _answer_proposed(store, "p3") == []
    assert _rows(store, "propose_answer") == []
    assert [row.item_id for row in _rows(store, "match_deferred")] == [fact.core.id]
    assert _got(store, fact.core.id).status is Status.ACTIVE


# --- closing ---------------------------------------------------------------------------------


def _answered_notices(store: Store, recipient: str) -> list[str | None]:
    """The item ids of the recipient's undismissed question_answered notices."""
    return [
        notice.item_id
        for notice in store.list_notices(recipient)
        if notice.kind is NoticeKind.QUESTION_ANSWERED
    ]


def _links(item: Item) -> list[tuple[LinkType, str]]:
    return [(link.type, link.to_id) for link in item.links]


def test_duplicates_close_with_the_question_they_duplicate(
    store: Store, clock: FakeClock
) -> None:  # Review Focus 5
    question = _asked(store, clock)
    qid = question.core.id
    duplicate = _asked(store, clock, asker=ALICE)  # the same text: it links duplicate_of
    did = duplicate.core.id
    assert duplicate_target(duplicate) == qid
    # A question answered already, linked to the same one, is left as it is.
    answered = make_question("When does the deploy window open?", asker=CAROL)
    store.insert([answered.model_copy(update={"status": Status.ANSWERED})], actor="t")
    store.link(answered.core.id, LinkType.DUPLICATE_OF, qid, actor="t")
    untouched = _got(store, answered.core.id)
    fact = _fact("The deploy window is Tuesday.")
    _ingest(store, clock, fact, Scripted(answers={(WINDOW, fact.core.claim): 0.9}))
    clock.tick(hours=1)

    with store.batch():
        closed = close_question(
            store,
            _got(store, qid),
            _got(store, fact.core.id),
            confirmer="p3",
            context=_context(clock, "p1"),
            actor="p3",
        )

    assert closed == [qid, did]
    got = _got(store, did)
    assert got.status is Status.ANSWERED
    assert got.question_state is not None
    assert (got.question_state.answered_by, got.question_state.closed_at) == ("p3", clock.now)
    assert sorted(_links(_got(store, fact.core.id))) == sorted(
        [(LinkType.ANSWERS, qid), (LinkType.ANSWERS, did)]
    )
    assert _got(store, qid).status is Status.ANSWERED
    # Alice asked the duplicate: she is told it is answered. Carol confirmed hers.
    assert _answered_notices(store, "p1") == [did]
    assert _answered_notices(store, "p3") == []
    assert [row.item_id for row in _rows(store, "answer")] == [qid, did]
    assert _got(store, answered.core.id) == untouched


def test_a_duplicate_closed_by_a_wider_answer_links_from_itself(
    store: Store, clock: FakeClock
) -> None:  # Review Focus 5
    question = _asked(store, clock)
    qid = question.core.id
    duplicate = _asked(store, clock, asker=ALICE)
    did = duplicate.core.id
    assert duplicate_target(duplicate) == qid
    wider = _fact("Across acme the deploy window is Tuesday.", scope=ACME)
    _ingest(store, clock, wider, Scripted(answers={(WINDOW, wider.core.claim): 0.9}))
    assert _proposed(store, qid) == [wider.core.id]

    with store.batch():
        closed = close_question(
            store,
            _got(store, qid),
            _got(store, wider.core.id),
            confirmer="p3",
            context=_context(clock, "p1"),
            actor="p3",
        )

    assert closed == [qid, did]
    assert _links(_got(store, qid)) == [(LinkType.ANSWERED_BY, wider.core.id)]
    assert sorted(_links(_got(store, did))) == sorted(
        [(LinkType.DUPLICATE_OF, qid), (LinkType.ANSWERED_BY, wider.core.id)]
    )
    assert _got(store, wider.core.id).links == []  # nothing is written to the wider item
    assert _got(store, did).status is Status.ANSWERED


def test_auto_close_closes_at_or_above_the_threshold_and_is_off_by_default(
    store: Store, clock: FakeClock
) -> None:
    question = _asked(store, clock)
    qid = question.core.id

    # Off by default: even a certain match is only proposed.
    certain = _fact("The deploy window is Tuesday.")
    _ingest(store, clock, certain, Scripted(answers={(WINDOW, certain.core.claim): 1.0}))
    assert _got(store, qid).status is Status.ACTIVE
    assert _proposed(store, qid) == [certain.core.id]

    # Set at 0.9: a 0.89 match is proposed.
    near = _fact("The deploy window opens at nine.")
    scripted = Scripted(answers={(WINDOW, near.core.claim): 0.89})
    _ingest(store, clock, near, scripted, auto_close_confidence=0.9)
    assert _got(store, qid).status is Status.ACTIVE
    assert _proposed(store, qid) == [certain.core.id, near.core.id]

    # A 0.9 match closes it with no confirmation, its id still returned, and the asker told.
    exact = make_item(Status.ACTIVE, claim="The deploy window is Tuesday from nine to noon.")
    store.insert([exact], actor="t")
    scripted = Scripted(answers={(WINDOW, exact.core.claim): 0.9})
    context = question_context(
        clock, scripted=scripted, owners=_owners("p1"), auto_close_confidence=0.9
    )
    assert match_questions(store, exact, context=context, actor="t") == [qid]

    closed = _got(store, qid)
    assert closed.status is Status.ANSWERED
    assert closed.question_state is not None
    assert closed.question_state.answered_by == "ingest"
    assert closed.question_state.proposed_answers == []
    assert (LinkType.ANSWERS, qid) in _links(_got(store, exact.core.id))
    assert _answered_notices(store, "p3") == [qid]
    assert _answer_proposed(store, "p3") == []


# --- reopening and re-checking ---------------------------------------------------------------

DAY = "Which day do we deploy?"
DEPLOY_DAY = "Which deploy day is it?"


def _opened(store: Store, context: IngestContext, text: str, *, asker: Author) -> Item:
    """`asker`'s question in team:platform, ingested; the question as stored."""
    question = make_question(text, asker=asker)
    [result] = ingest(store, [question], actor="t", context=context)
    assert result.outcome is WriteOutcome.WRITTEN
    return _got(store, question.core.id)


def _kept(store: Store, claim: str, *, scope: Scope = TEAM_PLATFORM) -> Item:
    """Alice's active fact, already kept; the fact as stored."""
    fact = make_item(Status.ACTIVE, claim=claim, scope=scope)
    store.insert([fact], actor="ingest")
    return _got(store, fact.core.id)


def _confirmed(store: Store, context: IngestContext, question: Item, answer: Item) -> None:
    """Propose `answer` for the question and have Carol, its asker, confirm it."""
    propose(store, question.core.id, answer.core.id, now=context.now())
    confirm_answer(
        store, question.core.id, answer.core.id, person_id="p3", context=context, actor="p3"
    )


def _answers_links(store: Store, question_id: str) -> list[tuple[str, LinkType]]:
    """Every answers link to the question, and every answered_by link from it, as (the
    answer's id, the type)."""
    to_it = [
        (from_id, link_type)
        for from_id, link_type in store.links_to(question_id)
        if link_type is LinkType.ANSWERS
    ]
    from_it = [
        (link.to_id, link.type)
        for link in _got(store, question_id).links
        if link.type is LinkType.ANSWERED_BY
    ]
    return [*to_it, *from_it]


def _three(
    store: Store, clock: FakeClock, first: str, second: str, third: str
) -> tuple[Item, Item, Item, IngestContext]:
    """Alice's question `first`, then Carol's `second` and Alice's `third` a minute apart,
    each linked duplicate_of the first, the two later ones scripted as duplicates of each
    other too; the three as stored, and their context (p1 the listed expert)."""
    scripted = Scripted(duplicates=[(second, first), (third, first), (second, third)])
    context = _context(clock, "p1", scripted=scripted)
    question = _opened(store, context, first, asker=ALICE)
    clock.tick(minutes=1)
    one = _opened(store, context, second, asker=CAROL)
    clock.tick(minutes=1)
    two = _opened(store, context, third, asker=ALICE)
    assert duplicate_target(one) == duplicate_target(two) == question.core.id
    return question, one, two, context


def test_forgetting_a_question_relinks_its_surviving_duplicates_to_the_earliest(
    store: Store, clock: FakeClock
) -> None:
    question, d1, d2, context = _three(store, clock, WINDOW, DAY, DEPLOY_DAY)

    _, report = forget_item(
        store, question.core.id, person_id="p1", everyone=False, context=context, actor="p1"
    )

    assert sorted(report.rechecked) == sorted([d1.core.id, d2.core.id])
    assert _got(store, d1.core.id).links == []
    assert _state(store, d1.core.id).assigned_expert == "p1"
    assert _assigned_to(store, "p1") == [d1.core.id]
    assert _links(_got(store, d2.core.id)) == [(LinkType.DUPLICATE_OF, d1.core.id)]
    assert _state(store, d2.core.id).assigned_expert is None

    # The same outcome when the later duplicate is re-checked first.
    hotfix, e1, e2, context = _three(
        store,
        clock,
        "Who approves a hotfix?",
        "Who signs off on a hotfix?",
        "Who signs a hotfix off?",
    )
    store.forget(hotfix.core.id, actor="p1")
    for each in (e2, e1):
        resettle_question(store, _got(store, each.core.id), context=context, actor="p1")

    assert _got(store, e1.core.id).links == []
    assert _state(store, e1.core.id).assigned_expert == "p1"
    assert _assigned_to(store, "p1") == [d1.core.id, e1.core.id]
    assert _links(_got(store, e2.core.id)) == [(LinkType.DUPLICATE_OF, e1.core.id)]
    assert _state(store, e2.core.id).assigned_expert is None


def test_a_reopened_question_gathers_a_later_questions_duplicates(
    store: Store, clock: FakeClock
) -> None:
    scripted = Scripted(duplicates=[(WINDOW, DAY), (DEPLOY_DAY, DAY)])
    context = _context(clock, "p1", "p3", scripted=scripted)
    a = _opened(store, context, WINDOW, asker=CAROL)
    fact = _kept(store, "The deploy window is Tuesday.")
    _confirmed(store, context, a, fact)
    clock.tick(minutes=1)
    # Asked while A is answered, so no duplicate of it: routed to p3, past its asker p1.
    b = _opened(store, context, DAY, asker=ALICE)
    assert b.links == []
    assert _state(store, b.core.id).assigned_expert == "p3"
    clock.tick(minutes=1)
    c = _opened(store, context, DEPLOY_DAY, asker=CAROL)
    assert duplicate_target(c) == b.core.id
    stale = _kept(store, "Deploys happen weekly.")
    propose(store, b.core.id, stale.core.id, now=clock.now)
    notice = notice_for_item(b, kind=NoticeKind.ANSWER_PROPOSED, recipient="p1", now=clock.now)
    store.put_notice(notice, actor="t")
    clock.tick(hours=1)

    forget_item(store, fact.core.id, person_id="p1", everyone=False, context=context, actor="p1")

    assert _got(store, a.core.id).status is Status.ACTIVE
    assert _state(store, a.core.id).assigned_expert == "p1"
    assert _got(store, a.core.id).links == []
    assert _links(_got(store, b.core.id)) == [(LinkType.DUPLICATE_OF, a.core.id)]
    b_state = _state(store, b.core.id)
    assert (b_state.assigned_expert, b_state.proposed_answers) == (None, [])
    assert _answer_proposed(store, "p1") == []
    assert _assigned_to(store, "p3") == []
    assert _links(_got(store, c.core.id)) == [(LinkType.DUPLICATE_OF, a.core.id)]
    assert store.links_to(b.core.id) == []
    # A's kept expert is asked again, though they withdrew its answer (ruling T8-1); its
    # asker, Carol, is told nothing.
    assert _assigned_to(store, "p1") == [a.core.id]
    assert [n for n in store.list_notices("p3") if n.item_id == a.core.id] == []
    # A second re-check adds no notice.
    resettle_question(store, _got(store, a.core.id), context=context, actor="t")
    assert _assigned_to(store, "p1") == [a.core.id]

    # A new answer, confirmed by A's asker, closes all three, each with one answers link.
    answer = _kept(store, "The deploy window is Tuesday at nine.")
    _confirmed(store, context, _got(store, a.core.id), answer)

    for each in (a, b, c):
        assert _got(store, each.core.id).status is Status.ANSWERED
        assert _answers_links(store, each.core.id) == [(answer.core.id, LinkType.ANSWERS)]


@pytest.mark.parametrize("first", ["wider", "same"])
def test_a_reclosed_question_holds_one_answers_link_of_the_right_direction(
    store: Store, clock: FakeClock, first: str
) -> None:
    context = _context(clock, "p1")
    question = _opened(store, context, WINDOW, asker=CAROL)
    qid = question.core.id
    duplicate = _opened(store, context, WINDOW, asker=ALICE)  # the same text: a duplicate
    did = duplicate.core.id
    wider = _kept(store, "Across acme the deploy window is Tuesday.", scope=ACME)
    same = _kept(store, "The deploy window is Tuesday.")
    # Closed with one answer, which is retracted, then closed again with the other.
    expected = {wider.core.id: LinkType.ANSWERED_BY, same.core.id: LinkType.ANSWERS}
    order = [wider, same] if first == "wider" else [same, wider]
    withdrawn, final = order
    _confirmed(store, context, question, withdrawn)
    for each in (qid, did):
        assert _answers_links(store, each) == [(withdrawn.core.id, expected[withdrawn.core.id])]

    retract(store, withdrawn.core.id, person_id="p1", context=context, actor="p1")

    for each in (qid, did):
        assert _got(store, each).status is Status.ACTIVE
        assert _answers_links(store, each) == []
    assert _links(_got(store, did)) == [(LinkType.DUPLICATE_OF, qid)]

    _confirmed(store, context, _got(store, qid), final)

    for each in (qid, did):
        assert _got(store, each).status is Status.ANSWERED
        assert _answers_links(store, each) == [(final.core.id, expected[final.core.id])]
    if final is wider:  # nothing is written to the wider item
        assert _got(store, wider.core.id).links == []


def test_resettle_leaves_a_linked_or_closed_question_alone(store: Store, clock: FakeClock) -> None:
    scripted = Scripted()
    context = _context(clock, "p1", scripted=scripted)
    _opened(store, context, WINDOW, asker=CAROL)
    linked = _opened(store, context, WINDOW, asker=ALICE)  # the same text: a duplicate
    assert duplicate_target(linked) is not None
    answered = make_question("Who signs off a release?", asker=CAROL, status=Status.ANSWERED)
    store.insert([answered], actor="t")
    calls = len(scripted.calls)
    rows = len(store.query_audit())

    for each in (linked, answered):
        resettle_question(store, _got(store, each.core.id), context=context, actor="t")

    assert len(store.query_audit()) == rows
    assert len(scripted.calls) == calls


def test_rechecking_an_unrouted_question_writes_nothing(store: Store, clock: FakeClock) -> None:
    # Alice is the one listed expert and the asker: passed over, so no one is routed.
    context = _context(clock, "p1")
    question = _opened(store, context, WINDOW, asker=ALICE)
    assert _state(store, question.core.id).assigned_expert is None
    assert _skipped(store) == ["p1"]

    for _ in range(3):
        rows = len(store.query_audit())
        resettle_question(store, _got(store, question.core.id), context=context, actor="t")
        added = store.query_audit()[rows:]
        assert [e.action for e in added if e.action in ("update_question", "expert_skipped")] == []

    assert _skipped(store) == ["p1"]
    assert store.list_notices("p1") == []


def test_reopen_and_drop_proposals_touch_only_the_questions_they_concern(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock, "p1")
    fact = _kept(store, "The deploy window is Tuesday.")
    other = _kept(store, "The deploy window opens at nine.")
    active = _opened(store, context, WINDOW, asker=CAROL)
    rows = len(store.query_audit())
    with store.batch():
        for absent_or_open in (new_item_id(), fact.core.id, active.core.id):
            assert reopen_question(store, absent_or_open, context=context, actor="t") is False
    assert len(store.query_audit()) == rows

    # Two proposals, one of them the fact: the other stays, and so does the notice.
    both = _opened(store, context, "Who signs off a release?", asker=CAROL)
    for proposal in (fact, other):
        propose(store, both.core.id, proposal.core.id, now=clock.now)
    # Bob's question in finance, which no one in platform reads: the sweep finds it too.
    finance = make_question(
        "When does finance deploy?",
        asker=BOB,
        scope=FINANCE,
        status=Status.ACTIVE,
        question_state=QuestionState(proposed_answers=[fact.core.id]),
    )
    store.insert([finance], actor="t")
    for question, asker in ((both, "p3"), (finance, "p2")):
        notice = notice_for_item(
            question, kind=NoticeKind.ANSWER_PROPOSED, recipient=asker, now=clock.now
        )
        store.put_notice(notice, actor="t")

    with store.batch():
        changed = drop_proposals(store, fact.core.id, context=context, actor="t")

    assert changed == sorted([both.core.id, finance.core.id])
    assert _proposed(store, both.core.id) == [other.core.id]
    assert [n.item_id for n in _answer_proposed(store, "p3")] == [both.core.id]
    assert _proposed(store, finance.core.id) == []
    assert _answer_proposed(store, "p2") == []
    assert _proposed(store, active.core.id) == []
