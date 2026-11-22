"""`kb_ask`: how a person, or a bot for its owner, opens a question (spec Open questions >
Asking; Privacy pipeline steps 3 and 4 for text that enters through a tool).

The asker must read the scope and be known there. The text, the `where` link and any given
topics are checked against their limits, deterministically redacted, checked against the
tombstones, and screened together, since each is tool input that is stored and shown. A
question none of whose given topics survives redaction takes the commonest topics of its
nearest live knowledge items in its scope and the wider ones, which every reader of the
question reads.

A flagged question is written as a candidate, never as an active item: it waits as
`injection_suspect` for its reviewer, unrouted, unmatched and unbriefed. Any other is
approved by its asker and opened through `ingest`, which deduplicates and routes it.

A proposed answer is confirmed (`confirm_answer`) by the asker at once, or by the assigned
expert once the escalation window has passed since it was proposed, and the question
closes; either may reject it instead (`reject_answer`). `questions_for` is what a person
sees of the questions they asked or are assigned, each read through their reader, and
`question_counts` counts it.

Two reader-free sweeps keep each open question with an eligible expert (spec Open questions
> Routing; Topic owners). `reroute_open_questions` routes again one whose expert is none or
can no longer read its scope, and `escalate_due` moves one left with its expert for the
escalation window (3 days by default) to the next in `expert_order`. Neither ever moves a
question to its asker, and a run on an unchanged store writes nothing. What no eligible
expert holds is listed for admins by `questions_without_expert`.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Literal, NoReturn

from pydantic import BaseModel

from hivewise_core.errors import (
    BudgetExhausted,
    NotAuthorised,
    NotFound,
    QuestionNotOpen,
    StoreError,
)
from hivewise_core.ingest import ingest
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ASK_HARVESTER_ID,
    IngestContext,
    WriteOutcome,
    audit,
    audit_skipped,
    dismiss_item_notices,
    erased_person,
    tombstoned,
)
from hivewise_core.matching import (
    QUESTION_SOURCE,
    asker_of,
    assign_expert,
    close_question,
    duplicate_target,
    expert_order_for,
    flagged_reviewer,
    route_question,
)
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.owners import Routing
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.privacy.redact import only_masks, redact_line, redact_text
from hivewise_core.privacy.screen import screen_chunk
from hivewise_core.records import NoticeKind
from hivewise_core.schema import (
    EXCERPT_MAX,
    KNOWLEDGE_KINDS,
    LIVE_STATUSES,
    Approval,
    Author,
    Item,
    Kind,
    QuestionCore,
    QuestionState,
    Scope,
    SignedCore,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.serving import _citation
from hivewise_core.store import Reader, SearchQuery, Store
from hivewise_core.wire import QuestionCounts, QuestionView

QUESTION_MAX = 500  # characters of question text, after strip(); a longer one is refused
TOPIC_MAX = 64  # characters of one given topic
TOPICS_MAX = 8  # given topics; every entry point (server, CLI, solo tool) shares the cap
WHERE_MAX = 2000  # characters of the `where` link, after strip()
TOPIC_NEIGHBOURS = 5  # the nearest live knowledge items topics are inferred from
TOPICS_INFERRED = 3  # the commonest of their topics a question takes


class AskResult(BaseModel):
    """A kb_ask result: the question's id, or None when a tombstone blocked it.

    `opened`: written active, `assigned_expert` its expert (None: no one). `duplicate`:
    written linked `duplicate_of` an earlier open question, and not routed. `queued`: flagged
    by the screen, it waits as a candidate for its reviewer.
    """

    id: str | None
    outcome: Literal["opened", "duplicate", "queued", "blocked"]
    flagged: bool
    duplicate_of: str | None = None
    assigned_expert: str | None = None


def _question(
    *,
    item_id: str,
    claim: str,
    topics: Sequence[str],
    scope: Scope,
    asker: Author,
    asked_by: str,
    link: str,
    now: datetime,
) -> Item:
    core = SignedCore(
        id=item_id,
        kind=Kind.OPEN_QUESTION,
        claim=claim,
        topics=list(topics),
        project=None,
        scope=scope,
        author=asker.model_copy(update={"harvester_id": KB_ASK_HARVESTER_ID}),
        valid_from=now,
        valid_from_explicit=False,
        sources=[
            Source(type=QUESTION_SOURCE, link=link, excerpt=claim[:EXCERPT_MAX], captured_at=now)
        ],
        extraction_confidence=1.0,
        question=QuestionCore(asked_by=asked_by, asked_at=now, origin_link=link),
    )
    return Item(core=core, status=Status.CANDIDATE)


def _inferred_topics(
    store: Store, claim: str, *, scope: Scope, reader: Reader, context: IngestContext
) -> list[str]:
    """The `TOPICS_INFERRED` commonest topics of the `TOPIC_NEIGHBOURS` live knowledge items
    nearest `claim` in `scope` and the scopes wider than it, ties by topic."""
    hits = store.search(
        SearchQuery(
            text=claim,
            kinds=set(KNOWLEDGE_KINDS),
            statuses=set(LIVE_STATUSES),
            scopes={str(scope), *context.graph.wider(str(scope))},
            k=TOPIC_NEIGHBOURS,
        ),
        reader,
    )
    counts = Counter(topic for hit in hits for topic in dict.fromkeys(hit.item.core.topics))
    ranked = sorted(counts, key=lambda topic: (-counts[topic], topic))
    return ranked[:TOPICS_INFERRED]


def kb_ask(
    store: Store,
    *,
    question: str,
    where: str,
    scope: Scope,
    topics: Sequence[str] | None,
    asker: Author,
    reader: Reader,
    screen_completer: Completer,
    screen_budget: TokenBudget,
    blocklist: Sequence[str],
    context: IngestContext,
    actor: str,
    reviewer: str | None = None,
) -> AskResult:
    """Open `question`, asked by `asker` at `where`, in `scope`; see the module docstring.

    In order:

    1. Unless `reader` reads `scope` and the asker is one of its readers in
       `context.graph`, it is audited `refused_ask`, outside any batch, and refused with
       `NotAuthorised`; nothing is redacted, screened or stored.
    2. `ValueError` for an empty or over-long question, more than `TOPICS_MAX` topics, an
       over-long topic or `where`.
    3. The question, `where` and each given topic are redacted deterministically; a topic
       that cleans to nothing, or to nothing but masks (`only_masks`), is dropped, and a
       `where` that cleans to nothing is a `ValueError`. A `RedactionError` propagates.
    4. A tombstoned question is `blocked`, before the screen sees it.
    5. `BudgetExhausted`, with no call, once `screen_budget` is spent; else the question,
       the given topics and the link are screened together. A screen outage propagates.
    6. When no given topic survives redaction (none given, an empty list, or each one
       dropped in step 3), they are inferred (`_inferred_topics`), from the redacted
       question alone.
    7. A flagged question is put as an `injection_suspect` candidate in one batch, its
       `assigned_expert` the reviewer: `reviewer` when given (a bot token's owner, or the
       solo person), else `flagged_reviewer`, run inside that batch and again, in the graph
       without them, while the reviewer it finds is erased (`erased_person`); the final
       routing's skipped experts are audited, and its reviewer may be None. No notice is
       written. An asker erased during the screen is refused by the store (`ErasedPerson`).
       Any other is approved by its asker and handed to `ingest`; an outcome other than
       written or blocked is a `StoreError`.
    """
    asked_by = asker.person_id
    if asked_by is None:
        raise ValueError("a question needs an asker")
    if not (reader.can_read(scope) and asked_by in context.graph.readers_of(str(scope))):
        audit(store, action="refused_ask", item_id=None, actor=actor, now=context.now())
        raise NotAuthorised("cannot ask in this scope")
    text = question.strip()
    if not text:
        raise ValueError("question must not be empty")
    if len(text) > QUESTION_MAX:
        raise ValueError(f"question is longer than {QUESTION_MAX} characters")
    given = list(topics or [])
    if len(given) > TOPICS_MAX:
        raise ValueError(f"at most {TOPICS_MAX} topics")
    if any(len(topic) > TOPIC_MAX for topic in given):
        raise ValueError(f"a topic is longer than {TOPIC_MAX} characters")
    if len(where.strip()) > WHERE_MAX:
        raise ValueError(f"where is longer than {WHERE_MAX} characters")

    claim = redact_text(text, blocklist=blocklist).text
    link = redact_line(where, blocklist=blocklist)
    if link is None:
        raise ValueError("where must not be empty")
    # A topic left as nothing but masks carries no meaning (ruling T5-2): it is dropped.
    cleaned = [
        topic
        for topic in (redact_line(each, blocklist=blocklist) for each in given)
        if topic is not None and not only_masks(topic)
    ]

    now = context.now()
    item_id = new_item_id()

    def built(with_topics: Sequence[str]) -> Item:
        return _question(
            item_id=item_id,
            claim=claim,
            topics=with_topics,
            scope=scope,
            asker=asker,
            asked_by=asked_by,
            link=link,
            now=now,
        )

    if tombstoned(store, built(cleaned)):
        return AskResult(id=None, outcome="blocked", flagged=False)
    if screen_budget.exhausted:
        raise BudgetExhausted("screen")
    screened = "\n".join([claim, *cleaned, link])
    flagged = screen_chunk(screened, completer=screen_completer, budget=screen_budget).flagged

    # A question none of whose given topics survives redaction routes like one asked with
    # none (ruling T5-1): with no topics, a team or org question would get no expert.
    chosen = (
        cleaned
        if cleaned
        else _inferred_topics(store, claim, scope=scope, reader=reader, context=context)
    )
    item = built(chosen)
    if flagged:
        with store.batch():
            expert = reviewer
            if reviewer is None:
                # Routed inside the batch, past any reviewer erased since the graph was
                # read, each pass in the graph without them (ruling R10-1).
                routed = context
                routing = flagged_reviewer(store, item, context=routed)
                while routing.owner is not None and erased_person(store, routing.owner):
                    routed = dataclasses.replace(routed, graph=routed.graph.without(routing.owner))
                    routing = flagged_reviewer(store, item, context=routed)
                audit_skipped(store, routing, context=context, actor=actor)
                expert = routing.owner
            store.put_candidate(
                item.model_copy(
                    update={
                        "flags": [INJECTION_SUSPECT],
                        "question_state": QuestionState(assigned_expert=expert),
                    }
                )
            )
        return AskResult(id=item_id, outcome="queued", flagged=True)

    approval = Approval(approver=asked_by, approved_at=now)
    approved = item.model_copy(update={"core": item.core.model_copy(update={"approval": approval})})
    [result] = ingest(store, [approved], actor=actor, context=context)
    if result.outcome is WriteOutcome.BLOCKED:
        return AskResult(id=None, outcome="blocked", flagged=False)
    if result.outcome is not WriteOutcome.WRITTEN:
        raise StoreError(f"question not opened: {result.reason}")
    if result.target_id is not None:
        return AskResult(
            id=result.id, outcome="duplicate", flagged=False, duplicate_of=result.target_id
        )
    stored = store.get(result.id, INGEST_READER)
    state = None if stored is None else stored.question_state
    expert = None if state is None else state.assigned_expert
    return AskResult(id=result.id, outcome="opened", flagged=False, assigned_expert=expert)


# The statuses a confirm or reject looks past the existence check for: every other status
# (a flagged candidate, an expired one) answers as an absent id.
_CONFIRMABLE = frozenset({Status.ACTIVE, Status.ANSWERED})
_NOT_ASKER_OR_EXPERT = "not the question's asker or its expert"
_UNAVAILABLE = "the proposed answer is no longer available"


def _state(question: Item) -> QuestionState:
    return question.question_state or QuestionState()


def proposed_at(store: Store, question_id: str, answer_id: str) -> datetime | None:
    """When `answer_id` was last proposed for the question: the time of the latest
    `propose_answer` audit row about the question that names it; None when there is none."""
    times = [
        event.time
        for event in store.query_audit(item_id=question_id)
        if event.action == "propose_answer" and event.related_id == answer_id
    ]
    return max(times, default=None)


def may_confirm(
    store: Store, question: Item, answer_id: str, *, person_id: str, context: IngestContext
) -> bool:
    """Whether `person_id` may confirm (or reject) `answer_id` for the question now.

    Its asker may at once. Its assigned expert may once `context.escalate_after` has passed
    since the answer was proposed (`proposed_at`), never without such a row. No one else.
    """
    core = question.core.question
    if core is not None and person_id == core.asked_by:
        return True
    if person_id != _state(question).assigned_expert:
        return False
    proposed = proposed_at(store, question.core.id, answer_id)
    return proposed is not None and context.now() - proposed >= context.escalate_after


def _refuse(
    store: Store, question_id: str, *, refusal: str, context: IngestContext, actor: str
) -> NoReturn:
    """Audit `refusal` about the question, outside any batch, then raise `NotAuthorised`."""
    audit(store, action=refusal, item_id=question_id, actor=actor, now=context.now())
    raise NotAuthorised(_NOT_ASKER_OR_EXPERT)


def _checked(
    store: Store,
    question_id: str,
    answer_id: str,
    *,
    person_id: str,
    context: IngestContext,
    actor: str,
    refusal: str,
) -> Item:
    """The question as stored, once a confirm or reject of `answer_id` by `person_id` has
    passed checks 1 to 5 of `confirm_answer`. Each refusal audited `refusal` is written
    before its raise and outside any batch."""
    question = store.get(question_id, INGEST_READER)
    if (
        question is None
        or question.core.kind is not Kind.OPEN_QUESTION
        or question.status not in _CONFIRMABLE
    ):
        raise NotFound(question_id)
    if not context.graph.can_read(person_id, str(question.core.scope)):
        _refuse(store, question_id, refusal=refusal, context=context, actor=actor)
    if question.status is not Status.ACTIVE:
        raise QuestionNotOpen("question is not open")
    proposed = answer_id in _state(question).proposed_answers
    # A proposal the person cannot read answers as one never made (ruling T7-1), so no
    # refusal tells a reader of the question that an item they cannot read was proposed.
    if not proposed or store.get(answer_id, context.graph.reader(person_id)) is None:
        raise NotFound(answer_id)
    if not may_confirm(store, question, answer_id, person_id=person_id, context=context):
        _refuse(store, question_id, refusal=refusal, context=context, actor=actor)
    return question


def _still_open(store: Store, question_id: str, answer_id: str) -> Item:
    """The question read again under the write lock: still active and still proposed the
    answer. Its refusals write no audit row, since they are inside the batch."""
    question = store.get(question_id, INGEST_READER)
    if question is None or question.status is not Status.ACTIVE:
        raise QuestionNotOpen("question is not open")
    if answer_id not in _state(question).proposed_answers:
        raise NotFound(answer_id)
    return question


def _available(
    store: Store, question: Item, answer_id: str, *, person_id: str, context: IngestContext
) -> Item:
    """The proposed answer, read through `person_id`'s reader: live, and in the question's
    scope or a wider one. Else `StoreError(_UNAVAILABLE)`, the same for an answer that has
    no row, is no longer live, or is in a scope the person cannot read, so the refusal
    tells nothing of an item they cannot read."""
    answer = store.get(answer_id, context.graph.reader(person_id))
    if answer is None or answer.status not in LIVE_STATUSES:
        raise StoreError(_UNAVAILABLE)
    answer_scope = str(answer.core.scope)
    question_scope = str(question.core.scope)
    if answer_scope != question_scope and not context.graph.is_wider(answer_scope, question_scope):
        raise StoreError(_UNAVAILABLE)
    return answer


def confirm_answer(
    store: Store,
    question_id: str,
    answer_id: str,
    *,
    person_id: str,
    context: IngestContext,
    actor: str,
) -> Item:
    """`person_id` confirms `answer_id` for the question, which closes it and every open
    duplicate of it (`close_question`); the question as closed (spec Open questions >
    Confirmation and Closing).

    For human callers only: the person's reach comes from `context.graph`, not from a
    token-bound `Reader`, so the server routes for it refuse agent and bot tokens.

    Its checks, in order, so that a stranger learns nothing:

    1. No row, a row that is not an `open_question`, or a status other than active or
       answered (a flagged candidate, an expired one): `NotFound(question_id)`, with no
       audit row, exactly as an absent id.
    2. `person_id` cannot read the question's scope: audited `refused_confirm_answer`,
       outside any batch, then `NotAuthorised`.
    3. The question is not active: `QuestionNotOpen("question is not open")`, a StoreError.
    4. `answer_id` is not among its proposals, or is one `person_id` cannot read through
       `context.graph.reader(person_id)` (one with no row included):
       `NotFound(answer_id)`, alike for each (ruling T7-1).
    5. `may_confirm` is false: audited `refused_confirm_answer`, then `NotAuthorised`.
    6. The answer is not live, or is in a scope that is neither the question's nor a wider
       one: `StoreError("the proposed answer is no longer available")`, alike for each, and
       for an answer forgotten between check 4 and the batch.

    Then one batch reads the question and the answer again, under the write lock, and
    checks `may_confirm` again: an expert rerouted, or an answer proposed again, since
    check 5 ends the batch with nothing written, and the refusal is audited, outside it,
    as check 5's is. Else the batch closes the question with the answer.
    """
    question = _checked(
        store,
        question_id,
        answer_id,
        person_id=person_id,
        context=context,
        actor=actor,
        refusal="refused_confirm_answer",
    )
    _available(store, question, answer_id, person_id=person_id, context=context)
    with store.batch():
        current = _still_open(store, question_id, answer_id)
        allowed = may_confirm(store, current, answer_id, person_id=person_id, context=context)
        if allowed:
            answer = _available(store, current, answer_id, person_id=person_id, context=context)
            close_question(
                store, current, answer, confirmer=person_id, context=context, actor=actor
            )
    if not allowed:
        _refuse(store, question_id, refusal="refused_confirm_answer", context=context, actor=actor)
    closed = store.get(question_id, INGEST_READER)
    if closed is None:  # the batch has just written it
        raise NotFound(question_id)
    return closed


def reject_answer(
    store: Store,
    question_id: str,
    answer_id: str,
    *,
    person_id: str,
    context: IngestContext,
    actor: str,
) -> Item:
    """`person_id` rejects `answer_id` as an answer to the question; the question as stored.

    For human callers only, as `confirm_answer` is: the person's reach comes from
    `context.graph`, so the server routes for it refuse agent and bot tokens.

    Checks 1 to 5 of `confirm_answer`, each refusal audited `refused_reject_answer`; a
    proposal the person cannot read answers as one never made. Then one batch reads the
    question again and checks `may_confirm` again, refused as `confirm_answer`'s re-check
    is. Else it drops the answer from `proposed_answers`, audits `proposal_rejected` (the
    question as `item_id`, the answer as `related_id`; never `reject_`, which `kb status`
    counts as an ingest rejection) and, once no proposal is left, dismisses the question's
    open `answer_proposed` notices. The question stays active.
    """
    _checked(
        store,
        question_id,
        answer_id,
        person_id=person_id,
        context=context,
        actor=actor,
        refusal="refused_reject_answer",
    )
    now = context.now()
    stored: Item | None = None
    with store.batch():
        current = _still_open(store, question_id, answer_id)
        if may_confirm(store, current, answer_id, person_id=person_id, context=context):
            state = _state(current)
            left = [each for each in state.proposed_answers if each != answer_id]
            stored = store.update_question(
                question_id, state.model_copy(update={"proposed_answers": left}), actor=actor
            )
            audit(
                store,
                action="proposal_rejected",
                item_id=question_id,
                related_id=answer_id,
                actor=actor,
                now=now,
            )
            if not left:
                dismiss_item_notices(
                    store, question_id, NoticeKind.ANSWER_PROPOSED, now=now, actor=actor
                )
    if stored is None:
        _refuse(store, question_id, refusal="refused_reject_answer", context=context, actor=actor)
    return stored


def _involves(question: Item, person_id: str) -> bool:
    """Whether `person_id` asked the question or is its assigned expert."""
    core = question.core.question
    asked = core is not None and core.asked_by == person_id
    return asked or _state(question).assigned_expert == person_id


def questions_for(
    store: Store, *, person_id: str, reader: Reader, context: IngestContext
) -> list[QuestionView]:
    """The active questions in `reader`'s scopes that `person_id` asked or is assigned, by
    id, each as `reader` sees it.

    `list_questions` takes no reader, so each listed question is read again through
    `reader`, and dropped when that read returns nothing; its citation is built from that
    read. A proposal is listed only when `reader` reads it and it is live, and is
    confirmable when `may_confirm` holds for it.
    """
    scopes = None if reader.scopes is None else sorted(reader.scopes)
    views: list[QuestionView] = []
    for listed in store.list_questions(scopes=scopes):
        if not _involves(listed, person_id):
            continue
        question = store.get(listed.core.id, reader)
        if (
            question is None
            or question.core.question is None
            or question.status is not Status.ACTIVE
            or not _involves(question, person_id)
        ):
            continue
        proposals = [
            answer
            for answer_id in _state(question).proposed_answers
            if (answer := store.get(answer_id, reader)) is not None
            and answer.status in LIVE_STATUSES
        ]
        views.append(
            QuestionView(
                question=_citation(question),
                asked_by=question.core.question.asked_by,
                assigned_expert=_state(question).assigned_expert,
                duplicate_of=duplicate_target(question),
                proposals=[_citation(answer) for answer in proposals],
                confirmable=[
                    answer.core.id
                    for answer in proposals
                    if may_confirm(
                        store, question, answer.core.id, person_id=person_id, context=context
                    )
                ],
            )
        )
    return views


def question_counts(
    store: Store, *, person_id: str, reader: Reader, context: IngestContext
) -> QuestionCounts:
    """What `questions_for` shows `person_id`, counted: the questions they asked, those they
    are the expert on and did not ask, and those with a proposal they may confirm now."""
    views = questions_for(store, person_id=person_id, reader=reader, context=context)
    return QuestionCounts(
        asked=sum(view.asked_by == person_id for view in views),
        assigned=sum(
            view.assigned_expert == person_id and view.asked_by != person_id for view in views
        ),
        proposals=sum(bool(view.confirmable) for view in views),
    )


# --- rerouting and escalation ----------------------------------------------------------------

# The statuses the reroute sweep reads: open questions, and flagged ones waiting for review.
_REROUTED = frozenset({Status.ACTIVE, Status.CANDIDATE})
# The audit actions about a question that start its escalation window again.
_WINDOW_RESTARTS = frozenset({"reopen", "assign_expert"})


def _expert_of(question: Item) -> str | None:
    return _state(question).assigned_expert


def _eligible(expert: str | None, question: Item, graph: ScopeGraph) -> bool:
    """Whether `expert` is someone who reads the question's scope now."""
    return expert is not None and expert in graph.readers_of(str(question.core.scope))


def _unchanged(store: Store, question: Item) -> Item | None:
    """The question read again, inside the caller's batch: None unless its status, its
    `duplicate_of` link and its expert are as `question` holds them, so a sweep acts only on
    what it decided over."""
    current = store.get(question.core.id, INGEST_READER)
    if (
        current is None
        or current.status is not question.status
        or duplicate_target(current) != duplicate_target(question)
        or _expert_of(current) != _expert_of(question)
    ):
        return None
    return current


def _reroutable(question: Item, graph: ScopeGraph) -> bool:
    """Whether the reroute sweep has work for the question: it has no `duplicate_of` link,
    is not a flagged candidate waiting with its own asker (a bot's, whose reviewer is the
    token's owner; one in the asker's own person scope; a solo install's), and has no
    expert who still reads its scope."""
    if duplicate_target(question) is not None:
        return False
    expert = _expert_of(question)
    if question.status is Status.CANDIDATE and expert is not None and expert == asker_of(question):
        return False
    return not _eligible(expert, question, graph)


def reroute_open_questions(store: Store, *, context: IngestContext, actor: str) -> list[Item]:
    """Route again every open or flagged question whose expert is none or can no longer read
    its scope (spec Topic owners: an expert who becomes ineligible, `owners.toml` reloading,
    scope membership changing); the questions rewritten, as stored.

    The sweep is reader-free: every `ACTIVE` and `CANDIDATE` question with no `duplicate_of`
    link. An active one is routed through `route_question`, a flagged candidate through
    `flagged_reviewer`, so in a team or org scope neither goes to its own asker. A flagged
    candidate whose reviewer is its asker is left alone: a bot's waits for the bot token's
    owner, who alone approves it, and when that owner can no longer read the scope ingest
    refuses their approval (`approver_cannot_read_scope`) and the candidate expires unapproved.

    A question is rewritten only when the routed expert differs from the stored one, in one
    batch per question that reads it again and acts only if its status, link and expert are
    unchanged: each skipped expert audited `expert_skipped`, then `assign_expert`, which
    notifies the new expert of an active question and never a flagged candidate's reviewer,
    whose candidate waits in their review queue. A run on an unchanged store appends nothing.
    It opens batches, so it is never called inside one.
    """
    rerouted: list[Item] = []
    for question in store.list_questions(scopes=None, statuses=_REROUTED):
        if not _reroutable(question, context.graph):
            continue
        active = question.status is Status.ACTIVE
        routes = route_question if active else flagged_reviewer
        routing = routes(store, question, context=context)
        if routing.owner == _expert_of(question):
            continue
        with store.batch():
            current = _unchanged(store, question)
            if current is None:
                continue
            audit_skipped(store, routing, context=context, actor=actor)
            stored = assign_expert(
                store, current, routing.owner, context=context, actor=actor, notify=active
            )
        rerouted.append(stored)
    return rerouted


def _window_start(store: Store, question: Item) -> datetime | None:
    """When the question's current wait with its expert began: the latest of its
    escalations, its `ingested_at`, and its latest `reopen` or `assign_expert` audit row."""
    times = [*_state(question).escalations]
    if question.ingested_at is not None:
        times.append(question.ingested_at)
    times.extend(
        event.time
        for event in store.query_audit(item_id=question.core.id)
        if event.action in _WINDOW_RESTARTS
    )
    return max(times, default=None)


def _next_expert(order: Sequence[str], current: str, asker: str) -> str | None:
    """The first entry of `order` after `current` that is not the asker; None when there is
    no such entry.

    `current` always reads the scope here (`escalate_due` leaves an ineligible expert to
    `reroute_open_questions`, ruling T9-1). When it is still not in `order`, because
    `owners.toml` no longer lists it or it is no longer the scope's fallback, the next is
    the first entry of `order` that is not the asker: no sweep moves an eligible expert
    otherwise."""
    later = order[order.index(current) + 1 :] if current in order else order
    return next((expert for expert in later if expert != asker), None)


def _escalation_skipped(
    listed: Sequence[str], order: Sequence[str], current: str, following: str, asker: str
) -> list[str]:
    """The listed experts after `current` (from the first when `current` is not listed) and
    before `following` that `order` left out as unable to read the scope, or that are the
    asker: those the escalation passes over, in file order. `current` reads the scope, so it
    is listed only when it is in `order`, and never among those passed over."""
    start = listed.index(current) + 1 if current in listed else 0
    skipped: list[str] = []
    for expert in listed[start:]:
        if expert == following:
            break
        if expert == asker or expert not in order:
            skipped.append(expert)
    return skipped


def escalate_due(store: Store, *, context: IngestContext, actor: str) -> list[Item]:
    """Move every open question left with its expert for `context.escalate_after` (3 days by
    default) to the next expert (spec Open questions > Routing); the questions escalated,
    as stored.

    The sweep is reader-free, over the `ACTIVE` questions with no `duplicate_of` link and an
    assigned expert who still reads their scope: an expert who cannot is
    `reroute_open_questions`' to replace, and is never escalated from (ruling T9-1), so the
    case has one audit trail whichever sweep runs first. One is due once
    `context.escalate_after` has passed since its window began (`_window_start`), so a
    reopened, rerouted or resettled question waits the full window again under its current
    expert. The next expert is the entry of `expert_order_for` after the current one that
    is not its asker (`_next_expert`). With none, nothing is written: the question stays
    with its expert, every run alike, and no one is notified again.

    Otherwise one batch per question reads it again and acts only if its status, link and
    expert are unchanged: its `escalations` gain now; each listed expert passed over
    (`_escalation_skipped`) is audited `expert_skipped`; it is assigned the next expert
    (`assign_expert`, which moves the `question_assigned` notice); and it is audited
    `escalate`, the next expert as `related_id`. It opens batches, so it is never called
    inside one.
    """
    escalated: list[Item] = []
    for question in store.list_questions(scopes=None):
        current_expert = _expert_of(question)
        if (
            current_expert is None
            or duplicate_target(question) is not None
            or not _eligible(current_expert, question, context.graph)
        ):
            continue
        now = context.now()
        started = _window_start(store, question)
        if started is None or now - started < context.escalate_after:
            continue
        order = expert_order_for(store, question, context)
        asker = asker_of(question)
        following = _next_expert(order, current_expert, asker)
        if following is None:
            continue
        listed = context.owners.experts_for(question.core.topics)
        skipped = _escalation_skipped(listed, order, current_expert, following, asker)
        question_id = question.core.id
        with store.batch():
            current = _unchanged(store, question)
            if current is None:
                continue
            state = _state(current)
            store.update_question(
                question_id,
                state.model_copy(update={"escalations": [*state.escalations, now]}),
                actor=actor,
            )
            audit_skipped(
                store, Routing(owner=following, skipped=skipped), context=context, actor=actor
            )
            stored = assign_expert(store, current, following, context=context, actor=actor)
            audit(
                store,
                action="escalate",
                item_id=question_id,
                related_id=following,
                actor=actor,
                now=now,
            )
        escalated.append(stored)
    return escalated


def _without_expert(question: Item, graph: ScopeGraph) -> bool:
    """Whether the question belongs on the admins' list: active, outside a person scope,
    with no `duplicate_of` link, and with no expert who reads its scope."""
    return (
        question.status is Status.ACTIVE
        and question.core.scope.kind != "person"
        and duplicate_target(question) is None
        and not _eligible(_expert_of(question), question, graph)
    )


def questions_without_expert(store: Store, *, graph: ScopeGraph, reader: Reader) -> list[Item]:
    """The open questions in `reader`'s scopes that no eligible expert holds, by id, as
    `reader` reads them: what `kb status` shows admins (spec Topic owners: "If no one is
    eligible, the dispute or question appears in `kb status` for admins who can read the
    scope").

    Active, with no `duplicate_of` link, and an expert who is none or does not read the
    scope. A question in a person scope is never listed: it is its asker's own, with no
    admin fallback. `list_questions` takes no reader, so each is read again through
    `reader` and dropped when that read returns nothing. It writes nothing.
    """
    scopes = None if reader.scopes is None else sorted(reader.scopes)
    found: list[Item] = []
    for listed in store.list_questions(scopes=scopes):
        if not _without_expert(listed, graph):
            continue
        question = store.get(listed.core.id, reader)
        if question is not None and _without_expert(question, graph):
            found.append(question)
    return found
