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

Step 7 for a written knowledge item (`match_questions`) asks the classify role whether it
answers each open question in its own scope and every wider and narrower one. Only an item
in the question's scope or a wider one can answer it: it is proposed, and the asker told. A
match from a narrower item is never proposed; the item is flagged `wider_conflict` and its
author asked for a wider-scoped copy (spec Open questions > Matching). `match_deferring` is
what the write paths call once their own batch has committed: a failure there never undoes
the write, and is audited `match_deferred`.

A confirmed answer closes its question (`close_question`, spec Open questions > Closing):
the question is answered and linked to the answer, and so is every open duplicate of it,
each asker told. Auto-close, off unless `[questions] auto_close_confidence` is set, closes a
question at step 7 with no confirmation.

A withdrawn answer undoes that (spec Withdrawal step 2): `reopen_question` returns a
question it closed to active with its answers link gone, and `drop_proposals` takes it out
of every proposal list. A re-check of a question (`resettle_question`) settles its
duplicate link and its expert again, as at ingest, so a question left without its
`duplicate_of` target links to the earliest survivor or is routed.

Only `match_questions` and `resettle_question` open a batch, one each, for their writes, so
neither they nor `match_deferring` are ever called inside one; every other read here runs
outside one, and `assign_expert`, `close_question`, `reopen_question` and `drop_proposals`
write inside their caller's.
"""

from __future__ import annotations

from hivewise_core.classify import ClassifyLabel, answers_question, classify_pair
from hivewise_core.errors import HivewiseError, NotFound
from hivewise_core.ingest_context import (
    INGEST_READER,
    WIDER_CONFLICT,
    IngestContext,
    add_flag,
    audit,
    audit_skipped,
    dismiss_item_notices,
    has_open_notice,
    ingestion_order,
    notice_for_item,
    notify_wider_conflict,
    post_notice,
)
from hivewise_core.owners import Routing, expert_order, route
from hivewise_core.records import NoticeKind
from hivewise_core.schema import (
    KNOWLEDGE_KINDS,
    LIVE_STATUSES,
    Item,
    Kind,
    LinkType,
    QuestionState,
    Status,
)
from hivewise_core.store import SearchQuery, Store

# The type of an open question's one source: the question itself, where it was asked.
QUESTION_SOURCE = "question"
# The `answered_by` of a question closed by auto-close, which no person confirmed.
AUTO_CLOSER = "ingest"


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


def asker_of(question: Item) -> str:
    """Who asked the open question (`question.asked_by`); `ValueError` for any other item."""
    if question.core.question is None:  # an open_question item always carries one
        raise ValueError(f"{question.core.id} is not an open question")
    return question.core.question.asked_by


def _in_person_scope(question: Item) -> bool:
    return question.core.scope.kind == "person"


def expert_order_for(store: Store, question: Item, context: IngestContext) -> list[str]:
    """`expert_order` for the question: over its topics, in its scope, with the context's
    owners and graph. Routing, review and escalation all walk this one order."""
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
    who_asked = asker_of(question)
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
    order = expert_order_for(store, question, context)
    owner = next((expert for expert in order if expert != asker_of(question)), None)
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
    order = expert_order_for(store, question, context)
    owner = next((expert for expert in order if expert != asker_of(question)), None)
    return Routing(owner=owner, skipped=_passed_over(question, order, owner, context, asker=False))


def assign_expert(
    store: Store,
    question: Item,
    expert: str | None,
    *,
    context: IngestContext,
    actor: str,
    notify: bool = True,
) -> Item:
    """Give the question to `expert` (None: to no one), inside the caller's batch; the
    question as stored.

    Its open `question_assigned` notices are dismissed, its stored state is written with
    `assigned_expert=expert` and every other field kept, and, when `notify`, `expert` gets
    one `question_assigned` notice unless they are None or its asker. A flagged candidate's
    new reviewer is given it with `notify=False`: it waits in their review queue. When
    `expert` differs from the stored one it is audited `assign_expert`, the expert as
    `related_id`: the escalation window counts from that row.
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
    if notify and expert is not None and expert != asker_of(stored):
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


def _proposed_answers(question: Item) -> list[str]:
    state = question.question_state
    return [] if state is None else state.proposed_answers


def _matchable(question: Item, item_id: str) -> bool:
    """Whether the question, read again, can still take the item as a proposal: active, not
    a duplicate, and not already proposed the item."""
    return (
        question.status is Status.ACTIVE
        and duplicate_target(question) is None
        and item_id not in _proposed_answers(question)
    )


def _propose(
    store: Store, question: Item, item: Item, *, context: IngestContext, actor: str
) -> None:
    """Append the item to the question's `proposed_answers`, audited `propose_answer`, and
    tell its asker by one `answer_proposed` notice, unless one about the question already
    waits for them or they wrote the item. Inside the caller's batch."""
    question_id = question.core.id
    state = question.question_state or QuestionState()
    proposed = [*state.proposed_answers, item.core.id]
    store.update_question(
        question_id, state.model_copy(update={"proposed_answers": proposed}), actor=actor
    )
    now = context.now()
    audit(
        store,
        action="propose_answer",
        item_id=question_id,
        related_id=item.core.id,
        actor=actor,
        now=now,
    )
    asker = asker_of(question)
    if asker == item.core.author.person_id or has_open_notice(
        store, question_id, NoticeKind.ANSWER_PROPOSED, recipient=asker
    ):
        return
    notice = notice_for_item(question, kind=NoticeKind.ANSWER_PROPOSED, recipient=asker, now=now)
    post_notice(store, notice, graph=context.graph, scope=str(question.core.scope), actor=actor)


def _open_duplicates(store: Store, question_id: str) -> list[Item]:
    """The active open questions that link `duplicate_of` the question, by id."""
    duplicates = [
        duplicate
        for from_id, link_type in store.links_to(question_id)
        if link_type is LinkType.DUPLICATE_OF
        and (duplicate := store.get(from_id, INGEST_READER)) is not None
        and duplicate.core.kind is Kind.OPEN_QUESTION
        and duplicate.status is Status.ACTIVE
    ]
    return sorted(duplicates, key=lambda duplicate: duplicate.core.id)


def _close_one(
    store: Store,
    question: Item,
    answer: Item,
    *,
    confirmer: str,
    context: IngestContext,
    actor: str,
) -> None:
    question_id = question.core.id
    answer_id = answer.core.id
    scope = str(question.core.scope)
    if str(answer.core.scope) == scope:
        store.link(answer_id, LinkType.ANSWERS, question_id, actor=actor)
    else:  # wider: the link is stored with the question, the narrower end
        store.link(question_id, LinkType.ANSWERED_BY, answer_id, actor=actor)
    answered = store.update_state(
        question_id, status=Status.ANSWERED, audit_action="answer", actor=actor
    )
    now = context.now()
    state = answered.question_state or QuestionState()
    closed = state.model_copy(
        update={"answered_by": confirmer, "closed_at": now, "proposed_answers": []}
    )
    store.update_question(question_id, closed, actor=actor)
    for kind in (NoticeKind.ANSWER_PROPOSED, NoticeKind.QUESTION_ASSIGNED):
        dismiss_item_notices(store, question_id, kind, now=now, actor=actor)
    asker = asker_of(question)
    answered_waits = has_open_notice(
        store, question_id, NoticeKind.QUESTION_ANSWERED, recipient=asker
    )
    if asker != confirmer and not answered_waits:
        notice = notice_for_item(
            question, kind=NoticeKind.QUESTION_ANSWERED, recipient=asker, now=now
        )
        post_notice(store, notice, graph=context.graph, scope=scope, actor=actor)


def close_question(
    store: Store,
    question: Item,
    answer: Item,
    *,
    confirmer: str,
    context: IngestContext,
    actor: str,
) -> list[str]:
    """Close the question with `answer`, confirmed by `confirmer` (a person, or
    `AUTO_CLOSER`), and every active question that links `duplicate_of` it, inside the
    caller's batch; the ids closed, the question's first and then its duplicates' by id.

    For each: the answers link, from the answer when it is in the question's scope, else
    `answered_by` from the question to the wider answer, so nothing is written to the
    wider item; the question `answered`, audited `answer`, its state's `answered_by` the
    confirmer, `closed_at` now and `proposed_answers` emptied, the rest kept; its open
    `answer_proposed` and `question_assigned` notices dismissed; and one
    `question_answered` notice to its asker, unless the asker is the confirmer or an open
    one about the question already waits for them.

    The caller has checked the question is active and the answer live; an answer in a
    narrower or unrelated scope is a `ValueError`, before anything is written.
    """
    question_scope = str(question.core.scope)
    answer_scope = str(answer.core.scope)
    if answer_scope != question_scope and not context.graph.is_wider(answer_scope, question_scope):
        raise ValueError("an answer must be in the question's scope or a wider one")
    closing = [question, *_open_duplicates(store, question.core.id)]
    for each in closing:
        _close_one(store, each, answer, confirmer=confirmer, context=context, actor=actor)
    return [each.core.id for each in closing]


def reopen_question(store: Store, question_id: str, *, context: IngestContext, actor: str) -> bool:
    """Undo a close, inside the caller's batch: whether the question was reopened (spec
    Withdrawal step 2; Status lifecycle `answered -> active`).

    Only an `answered` open question is reopened; any other row, or none, is left alone.
    Every link a close writes goes, so a later close never stacks a second one: each
    `answers` link to the question and each `answered_by` link from it. The question
    returns to active, audited `reopen`, its state's `answered_by` and `closed_at` cleared
    and the rest kept, and its open `question_answered` notices are dismissed, since it is
    answered no longer; a later close sends one afresh. No notice is written: its asker sees
    it open again in `kb questions`.
    """
    question = store.get(question_id, INGEST_READER)
    if (
        question is None
        or question.core.kind is not Kind.OPEN_QUESTION
        or question.status is not Status.ANSWERED
    ):
        return False
    for link in question.links:
        if link.type is LinkType.ANSWERED_BY:
            store.unlink(question_id, LinkType.ANSWERED_BY, link.to_id, actor=actor)
    for from_id, link_type in store.links_to(question_id):
        if link_type is LinkType.ANSWERS:
            store.unlink(from_id, LinkType.ANSWERS, question_id, actor=actor)
    reopened = store.update_state(
        question_id, status=Status.ACTIVE, audit_action="reopen", actor=actor
    )
    state = reopened.question_state or QuestionState()
    store.update_question(
        question_id,
        state.model_copy(update={"answered_by": None, "closed_at": None}),
        actor=actor,
    )
    dismiss_item_notices(
        store, question_id, NoticeKind.QUESTION_ANSWERED, now=context.now(), actor=actor
    )
    return True


def drop_proposals(store: Store, item_id: str, *, context: IngestContext, actor: str) -> list[str]:
    """Take a withdrawn item out of every active question's `proposed_answers`, inside the
    caller's batch; the ids of the questions changed, in id order.

    A reader-free core sweep (`list_questions(scopes=None)`), so a proposal made under an
    older scope graph, to an asker who has since left the item's scope, is still found. A
    question left with no proposal has its open `answer_proposed` notices dismissed: the
    confirmation it asked for is cancelled.
    """
    now = context.now()
    changed: list[str] = []
    for question in store.list_questions(scopes=None):
        state = question.question_state
        if state is None or item_id not in state.proposed_answers:
            continue
        question_id = question.core.id
        left = [each for each in state.proposed_answers if each != item_id]
        store.update_question(
            question_id, state.model_copy(update={"proposed_answers": left}), actor=actor
        )
        if not left:
            dismiss_item_notices(
                store, question_id, NoticeKind.ANSWER_PROPOSED, now=now, actor=actor
            )
        changed.append(question_id)
    return changed


def _unsettled(question: Item) -> bool:
    """Whether a re-check has work for the question: an active open question with no
    `duplicate_of` link."""
    return (
        question.core.kind is Kind.OPEN_QUESTION
        and question.status is Status.ACTIVE
        and duplicate_target(question) is None
    )


def _link_duplicate(
    store: Store, later: Item, earlier: Item, *, context: IngestContext, actor: str
) -> None:
    """Link `later` duplicate_of `earlier`, inside the caller's batch. A duplicate is neither
    routed nor matched while its link stands, so `later` loses its expert and that notice,
    its proposals and its open `answer_proposed` notices; each question linked duplicate_of
    `later` is moved to `earlier`, so no duplicate is left on a chain."""
    later_id, earlier_id = later.core.id, earlier.core.id
    store.link(later_id, LinkType.DUPLICATE_OF, earlier_id, actor=actor)
    unassigned = assign_expert(store, later, None, context=context, actor=actor)
    state = unassigned.question_state or QuestionState()
    store.update_question(later_id, state.model_copy(update={"proposed_answers": []}), actor=actor)
    dismiss_item_notices(
        store, later_id, NoticeKind.ANSWER_PROPOSED, now=context.now(), actor=actor
    )
    for from_id, link_type in store.links_to(later_id):
        if link_type is LinkType.DUPLICATE_OF:
            store.unlink(from_id, LinkType.DUPLICATE_OF, later_id, actor=actor)
            store.link(from_id, LinkType.DUPLICATE_OF, earlier_id, actor=actor)


def _keep_or_route(
    store: Store, question: Item, routing: Routing, *, context: IngestContext, actor: str
) -> None:
    """Keep the question's assigned expert while they still read its scope; otherwise apply
    `routing`, each skipped expert audited. Inside the caller's batch.

    A kept expert who holds no open `question_assigned` notice about it, as after a close
    dismissed theirs, and is not its asker, is sent one (ruling T8-1), even when they
    withdrew its answer: the question waits for them again. It is posted here, never
    through `assign_expert`, which would dismiss and repost it on every re-check. When the
    routed expert is the one already assigned (no one, for an unrouted question), nothing
    is written or audited, so a repeated re-check writes nothing.
    """
    state = question.question_state or QuestionState()
    expert = state.assigned_expert
    question_id = question.core.id
    scope = str(question.core.scope)
    if expert is not None and context.graph.can_read(expert, scope):
        if expert != asker_of(question) and not has_open_notice(
            store, question_id, NoticeKind.QUESTION_ASSIGNED, recipient=expert
        ):
            notice = notice_for_item(
                question, kind=NoticeKind.QUESTION_ASSIGNED, recipient=expert, now=context.now()
            )
            post_notice(store, notice, graph=context.graph, scope=scope, actor=actor)
        return
    if routing.owner == expert:
        return
    audit_skipped(store, routing, context=context, actor=actor)
    assign_expert(store, question, routing.owner, context=context, actor=actor)


def resettle_question(store: Store, question: Item, *, context: IngestContext, actor: str) -> None:
    """What a re-check does for an open question (spec Ingest > Re-check): settle its
    duplicate link and its expert, as a new question's are settled at ingest.

    Nothing runs unless it is active with no `duplicate_of` link: a duplicate waits on the
    question it links to, and a closed question is not routed. Outside any batch it finds a
    duplicate (`find_duplicate_question`, the classify role's calls among it) and computes
    its routing (`route_question`); then one batch this opens reads both again, so it is
    never called inside one, and acts on what still holds:

    - No duplicate: it keeps an assigned expert who still reads its scope, who is sent a
      `question_assigned` notice when they hold none; else it is assigned the routed one,
      each skipped expert audited, unless that is who it has already (no one included),
      when nothing is written.
    - A duplicate ingested earlier (`ingestion_order`): the question links `duplicate_of`
      it and is unassigned.
    - A duplicate ingested later: that one links `duplicate_of` the question and is
      unassigned, and the question is then settled as with no duplicate.

    The newly linked question also loses its proposals and its open `answer_proposed`
    notices, and every question linked `duplicate_of` it moves to the earlier one.
    `BudgetExhausted` and any other failure propagate before the batch writes anything.
    """
    if not _unsettled(question):
        return
    found = find_duplicate_question(store, question, context=context)
    routing = route_question(store, question, context=context)
    with store.batch():
        current = store.get(question.core.id, INGEST_READER)
        if current is None or not _unsettled(current):
            return
        duplicate = None if found is None else store.get(found.core.id, INGEST_READER)
        if duplicate is not None and not _unsettled(duplicate):
            duplicate = None
        if duplicate is not None and ingestion_order(duplicate) < ingestion_order(current):
            _link_duplicate(store, current, duplicate, context=context, actor=actor)
            return
        if duplicate is not None:
            _link_duplicate(store, duplicate, current, context=context, actor=actor)
        _keep_or_route(store, current, routing, context=context, actor=actor)


def match_questions(store: Store, item: Item, *, context: IngestContext, actor: str) -> list[str]:
    """Ingest step 7 for one stored knowledge item: the ids of the open questions it was
    proposed for or closed, in id order.

    Nothing runs, and `[]` is returned, unless the item's kind is a knowledge kind and its
    status live: an item written superseded answers nothing. The shortlist is the active
    open questions `store.search` finds for its claim in its own scope and every wider and
    narrower one, at most `context.shortlist_k`, less each that links `duplicate_of` or
    already lists the item; flagged questions are candidates, so never among them. The
    classify role is asked about each, outside any batch, and those it says the item
    answers are acted on in one batch this opens, each read again and skipped unless it is
    still active, unlinked and without the item:

    - In the item's scope, or one the item's is wider than: the item is proposed
      (`proposed_answers`, audited `propose_answer`), and the asker gets one
      `answer_proposed` notice unless one about the question already waits for them or they
      wrote the item. The question stays active and unanswered. Auto-close: when
      `context.auto_close_confidence` is set and the match's confidence is at least it,
      the question is closed instead (`close_question`, confirmed by `AUTO_CLOSER`), with
      its duplicates, and its asker told.
    - In a scope wider than the item's: nothing is written to the question. The item is
      flagged `wider_conflict` and its author asked for a wider-scoped copy.

    `BudgetExhausted` and any other failure propagate, before the batch writes anything or
    rolling it back, so nothing is half-proposed.
    """
    if item.core.kind not in KNOWLEDGE_KINDS or item.status not in LIVE_STATUSES:
        return []
    item_id = item.core.id
    item_scope = str(item.core.scope)
    shortlist = store.search(
        SearchQuery(
            text=item.core.claim,
            kinds={Kind.OPEN_QUESTION},
            statuses={Status.ACTIVE},
            scopes=set(context.graph.related(item_scope)),
            k=context.shortlist_k,
        ),
        INGEST_READER,
    )
    matches: list[tuple[Item, float]] = []
    for hit in shortlist:
        if duplicate_target(hit.item) is not None or item_id in _proposed_answers(hit.item):
            continue
        match = answers_question(hit.item, item, role=context.classifier)
        if match.answers:
            matches.append((hit.item, match.confidence))
    if not matches:
        return []
    threshold = context.auto_close_confidence
    acted: list[str] = []
    with store.batch():
        for shortlisted, confidence in matches:
            question = store.get(shortlisted.core.id, INGEST_READER)
            if question is None or not _matchable(question, item_id):
                continue
            question_scope = str(question.core.scope)
            if question_scope == item_scope or context.graph.is_wider(item_scope, question_scope):
                if threshold is not None and confidence >= threshold:
                    close_question(
                        store, question, item, confirmer=AUTO_CLOSER, context=context, actor=actor
                    )
                else:
                    _propose(store, question, item, context=context, actor=actor)
                acted.append(question.core.id)
            else:
                add_flag(store, item_id, WIDER_CONFLICT, actor=actor)
                notify_wider_conflict(store, item, context=context, actor=actor)
    return sorted(acted)


def match_deferring(store: Store, item_id: str, *, context: IngestContext, actor: str) -> list[str]:
    """Step 7 for a stored item, as the write paths run it once their own batch has
    committed: `match_questions` for the item read now, `[]` when it has no row.

    A `HivewiseError`, `BudgetExhausted` or a classify outage included, is audited
    `match_deferred` with the item's id, outside any batch, and gives `[]`: the item stays
    written and its write is reported as it was. Nothing queues the match again.
    """
    try:
        item = store.get(item_id, INGEST_READER)
        if item is None:
            return []
        return match_questions(store, item, context=context, actor=actor)
    except HivewiseError:
        audit(store, action="match_deferred", item_id=item_id, actor=actor, now=context.now())
        return []
