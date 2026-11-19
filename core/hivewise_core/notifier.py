"""The notifier's outbox: messages from notices and review queues, rendered through the reader.

A message row holds ids only. `enqueue_notices` gives each notice its recipient may see now
(ruling T13-1) one message, and an open `answer_proposed` notice one more, at most once a day,
while its question holds a proposal its asker surely does not hold yet.
`enqueue_review_queues` tells each person who reviews a source (its stored state and current
config both name them, and they read its scope) that its queue waits, at most once a day.

`render` builds a message's text from the store as it is when the message is sent, through
its recipient's reader, or answers None when the message must not be sent. It never places
the text of an item flagged `injection_suspect` or `key_compromised`, and every line it
places goes through `one_line_safe`. Nothing here sends: Task 11's delivery does.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from hivewise_core import review
from hivewise_core.config import SourceConfig
from hivewise_core.ingest_context import notice_visible, source_harvester_id, visible_notices
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT, KEY_COMPROMISED
from hivewise_core.records import (
    MessageKind,
    MessageState,
    Notice,
    NoticeKind,
    OutboxMessage,
    SourceState,
)
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import LIVE_STATUSES, Item, LinkType, Status, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.sources import reviews_candidate, sources_reviewed_by
from hivewise_core.store import Reader, Store

UNSENDABLE_FLAGS = frozenset({INJECTION_SUSPECT, KEY_COMPROMISED})

# A later proposal on an open answer_proposed notice is announced at most this often.
PROPOSAL_RESEND_AFTER = timedelta(hours=24)

_QUESTION_FLAGGED = "flagged; read it with kb questions list."
_ANSWER_FLAGGED = "flagged; find it with kb search."


class Action(BaseModel):
    kind: Literal["confirm_answer", "reject_answer"]
    question_id: str
    answer_id: str
    label: str


class Rendered(BaseModel):
    title: str
    lines: list[str]
    actions: list[Action] = Field(default_factory=list)
    # The ids of the items whose claim or excerpt the lines carry.
    included: list[str] = Field(default_factory=list)


def _unsendable(item: Item) -> bool:
    return not UNSENDABLE_FLAGS.isdisjoint(item.flags)


def _live(store: Store, item_id: str, reader: Reader) -> Item | None:
    """The item as `reader` reads it now, when it has a row in `LIVE_STATUSES`."""
    item = store.get(item_id, reader)
    return item if item is not None and item.status in LIVE_STATUSES else None


def _listed_proposals(store: Store, question: Item, reader: Reader) -> list[tuple[Item, bool]]:
    """Each proposal of the question a message lists, with whether its claim is placed.

    Each id of `proposed_answers`, once, re-read through `reader`: one with no row or not
    live is left out; one whose flags meet `UNSENDABLE_FLAGS` is listed with its text never
    placed. The one rule both `render` and `enqueue_notices`' resend check use.
    """
    state = question.question_state
    ids = [] if state is None else state.proposed_answers
    listed = []
    for answer_id in dict.fromkeys(ids):
        answer = _live(store, answer_id, reader)
        if answer is not None:
            listed.append((answer, not _unsendable(answer)))
    return listed


# --- enqueue ----------------------------------------------------------------------------------


def _surely_held(message: OutboxMessage) -> bool:
    """Whether the recipient surely still holds what the message carried: it was sent, or
    kept undeletable after a confirmed send."""
    return message.state is MessageState.SENT or (
        message.state is MessageState.UNDELETABLE and message.sent_at is not None
    )


def _notice_due(store: Store, notice: Notice, *, reader: Reader, now: datetime) -> bool:
    """Whether the notice, visible to its recipient reading as `reader`, needs a message now.

    A notice no message names does. So does one, of any kind, whose messages were all
    cancelled, the latest created at least `PROPOSAL_RESEND_AFTER` ago (ruling T10-1): its
    recipient never saw it, and it is visible to them again. Of the rest, only an
    `answer_proposed` notice does, when none of its messages is pending, a day has passed
    since the latest was sent (or created, when never sent), and its question holds a
    proposal whose claim a message would place and which no message the recipient surely
    holds included.
    """
    messages = store.list_messages(notice_id=notice.id)
    if not messages:
        return True
    latest = max(messages, key=lambda message: (message.created_at, message.id))
    if all(message.state is MessageState.CANCELLED for message in messages):
        return now >= latest.created_at + PROPOSAL_RESEND_AFTER
    if notice.kind is not NoticeKind.ANSWER_PROPOSED or notice.item_id is None:
        return False
    if any(message.state is MessageState.PENDING for message in messages):
        return False
    last = latest.sent_at if latest.sent_at is not None else latest.created_at
    if now < last + PROPOSAL_RESEND_AFTER:
        return False
    question = store.get(notice.item_id, reader)
    if question is None:
        return False
    held = {
        item_id for message in messages if _surely_held(message) for item_id in message.included
    }
    return any(
        placed and answer.core.id not in held
        for answer, placed in _listed_proposals(store, question, reader)
    )


def enqueue_notices(store: Store, *, now: datetime, actor: str) -> list[OutboxMessage]:
    """Give each notice its recipient may see now (`visible_notices`, ruling T13-1) a
    message, when `_notice_due` says it needs one; the messages created, in person and then
    notice order.

    `_notice_due` is read first outside any batch, so a notice that is not due opens none;
    a due one is checked again inside its own batch, which writes its message.

    A notice its recipient cannot see now gets no message, so none is cancelled for it; a
    later run announces it once they read its item again.
    """
    persons = store.list_persons()
    graph = ScopeGraph.from_persons(persons)
    created = []
    for person in persons:
        reader = graph.reader(person.person_id)
        for notice in visible_notices(store, person.person_id, reader=reader):
            if not _notice_due(store, notice, reader=reader, now=now):
                continue
            message = OutboxMessage.build(
                id=new_item_id(),
                kind=MessageKind.NOTICE,
                recipients=[notice.recipient],
                notice_id=notice.id,
                item_id=notice.item_id,
                created_at=now,
                not_before=now,
            )
            with store.batch():
                due = _notice_due(store, notice, reader=reader, now=now)
                if due:
                    store.put_message(message, actor=actor)
            if due:
                created.append(message)
    return created


def _waiting(store: Store, state: SourceState, reader: Reader) -> list[review.QueueDocument]:
    """The documents of the source's queue, in its opted-in scope and read through `reader`,
    that hold an unapproved candidate."""
    documents = review.queue(
        store,
        reviewer=None,
        harvester_ids=[source_harvester_id(state.name)],
        reader=reader,
        only=lambda item: reviews_candidate(item, [state]),
    )
    return [
        document
        for document in documents
        if any(item.core.approval is None for item in document.items)
    ]


def _queued_recently(store: Store, recipient: str, source: str, *, since: datetime) -> bool:
    return any(
        message.kind is MessageKind.REVIEW_QUEUE and message.created_at > since
        for message in store.list_messages(recipient=recipient, source=source)
    )


def enqueue_review_queues(
    store: Store,
    *,
    configs: Sequence[SourceConfig],
    graph: ScopeGraph,
    now: datetime,
    actor: str,
    every: timedelta = timedelta(hours=24),
) -> list[OutboxMessage]:
    """Tell each person who reviews an opted-in source (`sources_reviewed_by`) that its
    queue holds a document with an unapproved candidate, unless a review-queue message for
    them and the source was created after `now - every`, in any state; each message in its
    own batch. The messages created, in source and then person order."""
    persons = [person.person_id for person in store.list_persons()]
    reviewed = {
        person_id: {
            state.name: state
            for state in sources_reviewed_by(store, person_id, configs=configs, graph=graph)
        }
        for person_id in persons
    }
    created = []
    for stored in store.list_source_states():
        if stored.opted_in_at is None:
            continue
        for person_id in persons:
            state = reviewed[person_id].get(stored.name)
            if state is None or not _waiting(store, state, graph.reader(person_id)):
                continue
            message = OutboxMessage.build(
                id=new_item_id(),
                kind=MessageKind.REVIEW_QUEUE,
                recipients=[person_id],
                source=state.name,
                created_at=now,
                not_before=now,
            )
            with store.batch():
                due = not _queued_recently(store, person_id, state.name, since=now - every)
                if due:
                    store.put_message(message, actor=actor)
            if due:
                created.append(message)
    return created


# --- render -----------------------------------------------------------------------------------


def _safe(lines: Sequence[str]) -> list[str]:
    return [one_line_safe(line) for line in lines]


def _question_line(question: Item, included: list[str]) -> str:
    if _unsendable(question):
        return f"Question {question.core.id}: {_QUESTION_FLAGGED}"
    included.append(question.core.id)
    return f"Question {question.core.id}: {question.core.claim}"


def _render_proposals(
    store: Store, question: Item, recipient: str, reader: Reader
) -> Rendered | None:
    listed = _listed_proposals(store, question, reader)
    if not listed:
        return None
    included: list[str] = []
    lines = [_question_line(question, included)]
    asked_by = None if question.core.question is None else question.core.question.asked_by
    actions = []
    question_id = question.core.id
    for answer, placed in listed:
        answer_id = answer.core.id
        if not placed:
            lines.append(f"Proposed {answer_id}: {_QUESTION_FLAGGED}")
            continue
        lines.append(f"Proposed {answer_id}: {answer.core.claim}")
        included.append(answer_id)
        if recipient == asked_by:
            actions += [
                Action(
                    kind="confirm_answer",
                    question_id=question_id,
                    answer_id=answer_id,
                    label="Confirm",
                ),
                Action(
                    kind="reject_answer",
                    question_id=question_id,
                    answer_id=answer_id,
                    label="Not an answer",
                ),
            ]
    lines.append(f"Confirm with kb questions confirm {question_id} <answer id>.")
    return Rendered(
        title="A proposed answer to your question",
        lines=_safe(lines),
        actions=actions,
        included=included,
    )


def _render_answered(store: Store, question: Item, reader: Reader) -> Rendered | None:
    if question.status is not Status.ANSWERED:
        return None  # reopened while the message waited: never announced as answered
    question_id = question.core.id
    linked = [
        from_id for from_id, type in store.links_to(question_id) if type is LinkType.ANSWERS
    ] + [link.to_id for link in question.links if link.type is LinkType.ANSWERED_BY]
    included: list[str] = []
    lines = [_question_line(question, included)]
    answer_lines = []
    for answer_id in dict.fromkeys(linked):
        answer = _live(store, answer_id, reader)
        if answer is None:
            continue
        if _unsendable(answer):
            answer_lines.append(f"Answer {answer_id}: {_ANSWER_FLAGGED}")
        else:
            answer_lines.append(f"Answer {answer_id}: {answer.core.claim}")
            included.append(answer_id)
    lines += answer_lines or ["Its answer is in the knowledge base: ask again to see it cited."]
    return Rendered(title="Your question was answered", lines=_safe(lines), included=included)


def _render_item_notice(notice: Notice, item: Item) -> Rendered:
    """A `wider_conflict`, `held` or `contested` notice about the item. A held notice
    carries no excerpt; the other two carry it second, unless the item is flagged."""
    item_id = item.core.id
    if notice.kind is NoticeKind.HELD:
        return Rendered(
            title="An item signed by your revoked key is held",
            lines=_safe(
                [f"Item {item_id} is held until you re-approve or decline it: kb review held."]
            ),
        )
    placed = notice.excerpt is not None and not _unsendable(item)
    excerpt = [f"Excerpt: {notice.excerpt}"] if placed else []
    if notice.kind is NoticeKind.WIDER_CONFLICT:
        title = "A wider-scoped copy is needed"
        lines = [
            f"Item {item_id} conflicts with an item in a wider scope.",
            *excerpt,
            "If it should hold there too, add a wider-scoped copy.",
        ]
    else:
        title = "An item is contested"
        lines = [
            f"Item {item_id} was voted wrong.",
            *excerpt,
            f"Confirm it with kb confirm {item_id}, or retract it.",
        ]
    return Rendered(title=title, lines=_safe(lines), included=[item_id] if placed else [])


def _render_notice(store: Store, message: OutboxMessage, graph: ScopeGraph) -> Rendered | None:
    notice = None if message.notice_id is None else store.get_notice(message.notice_id)
    if notice is None or notice.dismissed_at is not None:
        return None
    recipient = notice.recipient
    if message.recipients != [recipient] or store.get_person(recipient) is None:
        return None
    reader = graph.reader(recipient)
    if not notice_visible(store, notice, reader=reader):
        return None
    if notice.kind is NoticeKind.CO_CONTRIBUTOR:
        # It names no item, so its excerpt cannot be checked for flags: never sent.
        return Rendered(
            title="An item you contributed to was removed",
            lines=[
                "An item that held your contribution was removed.",
                "You can add your own copy again.",
            ],
        )
    item = None if notice.item_id is None else store.get(notice.item_id, reader)
    if item is None:
        return None
    if notice.kind is NoticeKind.QUESTION_ASSIGNED:
        included: list[str] = []
        lines = [
            _question_line(item, included),
            "Answer it by adding what you know: kb add, or kb_add from your agent.",
        ]
        return Rendered(title="A question for you", lines=_safe(lines), included=included)
    if notice.kind is NoticeKind.ANSWER_PROPOSED:
        return _render_proposals(store, item, recipient, reader)
    if notice.kind is NoticeKind.QUESTION_ANSWERED:
        return _render_answered(store, item, reader)
    return _render_item_notice(notice, item)


def _render_review_queue(
    store: Store,
    message: OutboxMessage,
    configs: Sequence[SourceConfig],
    graph: ScopeGraph,
    public_url: str,
) -> Rendered | None:
    [recipient] = message.recipients
    state = next(
        (
            each
            for each in sources_reviewed_by(store, recipient, configs=configs, graph=graph)
            if each.name == message.source
        ),
        None,
    )
    if state is None:
        return None
    documents = _waiting(store, state, graph.reader(recipient))
    if not documents:
        return None
    waiting = [
        (item, item.core.id in document.flagged)
        for document in documents
        for item in document.items
        if item.core.approval is None
    ]
    flagged = sum(1 for _, is_flagged in waiting if is_flagged)
    lines = [
        f"{len(documents)} documents ({len(waiting)} candidates, {flagged} flagged) "
        f"from {state.name} wait for your review.",
        f"Review them at {public_url}/review",
    ]
    return Rendered(title=one_line_safe(f"Review is waiting for {state.name}"), lines=_safe(lines))


def render(
    store: Store,
    message: OutboxMessage,
    *,
    configs: Sequence[SourceConfig],
    graph: ScopeGraph,
    public_url: str,
) -> Rendered | None:
    """The message's text from the store as it is now, read through its recipient's reader,
    or None when it must not be sent. It writes nothing.

    A notice renders None when it has no row, is dismissed, its recipient is no stored
    person (or is not the message's one recipient), or `notice_visible` fails for them; a
    `question_answered` one also when its question is not answered now, and an
    `answer_proposed` one when no proposal is left to list. A review-queue message renders
    None unless its recipient still reviews the source (`sources_reviewed_by` over
    `configs`) and its queue holds a document with an unapproved candidate; it counts those
    documents and their unapproved candidates, and carries no candidate's text. A dispute
    thread renders None until Task 12 renders it.
    """
    if message.kind is MessageKind.NOTICE:
        return _render_notice(store, message, graph)
    if message.kind is MessageKind.REVIEW_QUEUE:
        return _render_review_queue(store, message, configs, graph, public_url)
    return None
