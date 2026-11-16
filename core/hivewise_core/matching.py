"""Open questions at ingest: duplicates, routing and assignment (spec Ingest step 7; Open
questions > Routing; Topic owners).

A new question is compared with the open questions in its scope. An exact match (the same
content hash) is a duplicate with no model call; otherwise the `classify` role labels each
shortlisted pair, and only `duplicate` acts. A duplicate links `duplicate_of` to the
earliest question it repeats and is neither routed nor matched while that link stands, so
a question that already links `duplicate_of` is never compared.

A question is never routed to its asker (D7: a named expert is asked). In a team or org
scope it goes to the first entry of `expert_order` who is not the asker, else to no one; in
the asker's own person scope it has no expert, since no one else reads it.

Nothing here opens a batch: the reads run outside one, and `assign_expert` writes inside
its caller's.
"""

from __future__ import annotations

from hivewise_core.classify import ClassifyLabel, classify_pair
from hivewise_core.errors import NotFound
from hivewise_core.ingest_context import (
    INGEST_READER,
    IngestContext,
    audit,
    dismiss_item_notices,
    ingestion_order,
    notice_for_item,
    post_notice,
)
from hivewise_core.owners import Routing, expert_order, route
from hivewise_core.records import NoticeKind
from hivewise_core.schema import Item, Kind, LinkType, QuestionState, Status
from hivewise_core.store import SearchQuery, Store

# The type of an open question's one source: the question itself, where it was asked.
QUESTION_SOURCE = "question"


def duplicate_target(item: Item) -> str | None:
    """The id the item links `duplicate_of` to, or None."""
    return next((link.to_id for link in item.links if link.type is LinkType.DUPLICATE_OF), None)


def find_duplicate_question(store: Store, question: Item, *, context: IngestContext) -> Item | None:
    """The open question in `question`'s scope that it duplicates, or None.

    Only another `ACTIVE` question with no `duplicate_of` link is considered. An exact
    match (the same content hash) needs no model call: the earliest ingested, ties by id.
    Else the open questions `store.search` shortlists for its text, at most
    `context.shortlist_k`, are labelled one pair at a time by the classify role, and of
    those labelled `duplicate` the earliest ingested is returned. It writes nothing and
    opens no batch; `BudgetExhausted` propagates.
    """
    scope = str(question.core.scope)

    def comparable(other: Item) -> bool:
        return (
            other.core.id != question.core.id
            and other.core.kind is Kind.OPEN_QUESTION
            and other.status is Status.ACTIVE
            and duplicate_target(other) is None
        )

    exact = [
        other
        for other in store.find_by_content_hash(question.content_hash, scope)
        if comparable(other)
    ]
    if exact:
        return min(exact, key=ingestion_order)
    shortlist = store.search(
        SearchQuery(
            text=question.core.claim,
            kinds={Kind.OPEN_QUESTION},
            statuses={Status.ACTIVE},
            scopes={scope},
            k=context.shortlist_k,
        ),
        INGEST_READER,
    )
    duplicates = [
        hit.item
        for hit in shortlist
        if comparable(hit.item)
        and classify_pair(question, hit.item, role=context.classifier) is ClassifyLabel.DUPLICATE
    ]
    return min(duplicates, key=ingestion_order, default=None)


def _asker(question: Item) -> str:
    if question.core.question is None:  # an open_question item always carries one
        raise ValueError(f"{question.core.id} is not an open question")
    return question.core.question.asked_by


def _in_person_scope(question: Item) -> bool:
    return question.core.scope.kind == "person"


def _order(store: Store, question: Item, context: IngestContext) -> list[str]:
    scope = str(question.core.scope)
    return expert_order(
        topics=question.core.topics,
        scope=scope,
        item_scopes=[scope],
        owners=context.owners,
        graph=context.graph,
        store=store,
    )


def _passed_over(
    question: Item, order: list[str], owner: str | None, context: IngestContext, *, asker: bool
) -> list[str]:
    """The listed experts before `owner` (all of them when `owner` is not listed) that
    `order` left out as unable to read the scope, and, when `asker`, the asker too."""
    who_asked = _asker(question)
    passed: list[str] = []
    for expert in context.owners.experts_for(question.core.topics):
        if expert == owner:
            break
        if expert == who_asked:
            if asker:
                passed.append(expert)
        elif expert not in order:
            passed.append(expert)
    return passed


def route_question(store: Store, question: Item, *, context: IngestContext) -> Routing:
    """The expert an open question goes to, never its asker, and the listed experts passed
    over: those who cannot read its scope, and the asker.

    In a person scope, no one and nothing skipped: it is the asker's own scope, read by no
    one else, so there is no expert, no notice and no admin fallback. In every team or org
    scope, the first entry of `expert_order` over its topics and scope that is not the
    asker, else None. It writes nothing.
    """
    if _in_person_scope(question):
        return Routing(owner=None, skipped=[])
    order = _order(store, question, context)
    owner = next((expert for expert in order if expert != _asker(question)), None)
    return Routing(owner=owner, skipped=_passed_over(question, order, owner, context, asker=True))


def flagged_reviewer(store: Store, question: Item, *, context: IngestContext) -> Routing:
    """Who reviews a person's flagged question, and the listed experts passed over because
    they cannot read its scope, for the caller to log through `audit_skipped`.

    In a person scope, `route`'s owner, nothing skipped: in the asker's own scope the asker
    is its only reader, so they review it. In every team or org scope, the first entry of
    `expert_order` that is not the asker, else None: the asker never reviews their own
    flagged question there, whatever role they hold, and with no other reviewer it waits.
    The asker is never among the skipped. It writes nothing.
    """
    scope = str(question.core.scope)
    if _in_person_scope(question):
        owner = route(
            topics=question.core.topics,
            scope=scope,
            item_scopes=[scope],
            owners=context.owners,
            graph=context.graph,
            store=store,
        ).owner
        return Routing(owner=owner, skipped=[])
    order = _order(store, question, context)
    owner = next((expert for expert in order if expert != _asker(question)), None)
    return Routing(owner=owner, skipped=_passed_over(question, order, owner, context, asker=False))


def assign_expert(
    store: Store, question: Item, expert: str | None, *, context: IngestContext, actor: str
) -> Item:
    """Give the question to `expert` (None: to no one), inside the caller's batch; the
    question as stored.

    Its open `question_assigned` notices are dismissed, its stored state is written with
    `assigned_expert=expert` and every other field kept, and `expert` gets one
    `question_assigned` notice unless they are None or its asker. When `expert` differs
    from the stored one it is audited `assign_expert`, the expert as `related_id`: the
    escalation window counts from that row.
    """
    question_id = question.core.id
    stored = store.get(question_id, INGEST_READER)
    if stored is None:
        raise NotFound(question_id)
    now = context.now()
    dismiss_item_notices(store, question_id, NoticeKind.QUESTION_ASSIGNED, now=now, actor=actor)
    state = stored.question_state or QuestionState()
    assigned = store.update_question(
        question_id, state.model_copy(update={"assigned_expert": expert}), actor=actor
    )
    if expert is not None and expert != _asker(stored):
        notice = notice_for_item(
            assigned, kind=NoticeKind.QUESTION_ASSIGNED, recipient=expert, now=now
        )
        post_notice(store, notice, graph=context.graph, scope=str(stored.core.scope), actor=actor)
    if expert != state.assigned_expert:
        audit(
            store,
            action="assign_expert",
            item_id=question_id,
            related_id=expert,
            actor=actor,
            now=now,
        )
    return assigned
