"""The notifier's outbox: messages from notices and review queues, rendered through the reader.

A message row holds ids only. `enqueue_notices` gives each notice its recipient may see now
(ruling T13-1) one message, and an open `answer_proposed` notice one more, at most once a day,
while its question holds a proposal its asker surely does not hold yet.
`enqueue_dispute_threads` keeps one group thread per open dispute among its current
participants, opened again when they change, and posts its ruling into that thread; a
ruling the thread cannot take (its post refused as unreachable) goes once to each
participant alone.
`enqueue_review_queues` tells each person who reviews a source (its stored state and current
config both name them, and they read its scope) that its queue waits, at most once a day.

`render` builds a message's text from the store as it is when the message is sent, through
its recipient's reader, or answers None when the message must not be sent. It never places
the text of an item flagged `injection_suspect` or `key_compromised`, and every line it
places goes through `one_line_safe`.

`deliver_due` sends what is due through a `Transport`: rate-limited per recipient, rendered
against membership read for each message, its attempt recorded before the transport is
called, retried with backoff, and never written back over a state the server set meanwhile.
`apply_action` is what a message's button does for the person who pressed it.
`recall_due` deletes, through the transport, what a withdrawal recalled
(`ingest_context.recall_for_item`), and lists what it cannot delete as UNDELETABLE.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from hivewise_core import review
from hivewise_core.config import NotifierConfig, SourceConfig
from hivewise_core.disputes import dispute_participants
from hivewise_core.errors import (
    RecipientUnreachable,
    TransportError,
    failure_reason,
    failure_type,
)
from hivewise_core.ingest_context import (
    INGEST_READER,
    IngestContext,
    audit,
    notice_visible,
    retire_message,
    source_harvester_id,
    visible_notices,
)
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT, KEY_COMPROMISED
from hivewise_core.questions import confirm_answer, reject_answer
from hivewise_core.records import (
    Dispute,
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

logger = logging.getLogger(__name__)

UNSENDABLE_FLAGS = frozenset({INJECTION_SUSPECT, KEY_COMPROMISED})

# A later proposal on an open answer_proposed notice is announced at most this often.
PROPOSAL_RESEND_AFTER = timedelta(hours=24)

# The `error` of a message failed unsent because its stored attempts reached `max_attempts`.
MAX_ATTEMPTS_ERROR = "MaxAttempts"
# The `error` of a recalled message, attempted more than once, whose one ref was deleted: an
# earlier attempt may have delivered a copy with no ref, so it is listed UNDELETABLE.
RESENT_COPY_ERROR = "ResentCopy"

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
    kept undeletable after a confirmed send.

    An UNDELETABLE row whose `error` is `RESENT_COPY_ERROR` is not held: its referenced copy
    was deleted, and the copy an earlier attempt may have delivered only may have arrived.
    """
    return message.state is MessageState.SENT or (
        message.state is MessageState.UNDELETABLE
        and message.sent_at is not None
        and message.error != RESENT_COPY_ERROR
    )


def _notice_due(store: Store, notice: Notice, *, reader: Reader, now: datetime) -> bool:
    """Whether the notice, visible to its recipient reading as `reader`, needs a message now.

    A notice no message names does. So does one, of any kind, whose messages were all
    cancelled, the latest created at least `PROPOSAL_RESEND_AFTER` ago (ruling T10-1): its
    recipient never saw it, and it is visible to them again. Of the rest, only an
    `answer_proposed` notice does, when none of its messages is pending, a day has passed
    since the latest was sent (or created, when never sent), and its question holds a
    proposal whose claim a message would place and which no message the recipient surely
    holds included (`_surely_held`). A resent message whose recall deleted its one ref
    (`RESENT_COPY_ERROR`) is not surely held, so the proposals that survive its recall are
    announced again, as after a DELETED one.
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


# --- dispute threads ---------------------------------------------------------------------------

# The states in which an `opened` message is a dispute's current thread.
_CURRENT_THREAD_STATES = frozenset({MessageState.PENDING, MessageState.SENT, MessageState.FAILED})


def _opened_thread(dispute: Dispute, members: list[str], now: datetime) -> OutboxMessage:
    return OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.DISPUTE_THREAD,
        recipients=members,
        dispute_id=dispute.id,
        event="opened",
        created_at=now,
        not_before=now,
    )


def _keep_thread(
    store: Store, dispute_id: str, *, graph: ScopeGraph, now: datetime, actor: str
) -> OutboxMessage | None:
    """Inside the caller's batch: open the open dispute's thread among its participants, or
    retire a thread whose members changed and open it again; the message created, if any."""
    dispute = store.get_dispute(dispute_id)
    if dispute is None or dispute.closed_at is not None:
        return None
    members = dispute_participants(dispute, store=store, graph=graph)
    current = [
        message
        for message in store.list_messages(dispute_id=dispute.id, states=_CURRENT_THREAD_STATES)
        if message.event == "opened"
    ]
    if current:
        latest = current[-1]
        if set(latest.recipients) == set(members):
            return None  # a FAILED thread among the same members is not opened again
        retire_message(store, latest, now=now, actor=actor)
    if not members:
        return None
    opened = _opened_thread(dispute, members, now)
    store.put_message(opened, actor=actor)
    return opened


def _close_action(
    store: Store, opened: OutboxMessage, *, graph: ScopeGraph
) -> Literal["close", "retire", "resend", "retire_resend"] | None:
    """What a SENT `opened` thread needs once its dispute is closed, read without writing:
    "close" (a `closed` message among the same members), "retire" (its members changed, so
    the thread is recalled), "resend" (the ruling to each participant alone),
    "retire_resend" (both, in that order), or None.

    A dispute whose `closed` message was SENT is settled. One with a `closed` message in
    another state (pending, cancelled, failed or recalled) gets none again, but its thread is
    still retired when its members change, so no one who left keeps it. The ruling is
    resent, once (never while the dispute has a `ruled` message in any state), when a
    `closed` message FAILED with `RecipientUnreachable` (a member's Slack link was lost or
    changed, so the thread's conversation cannot be posted to); and, when the members have
    changed, also when one was CANCELLED, never sent (ruling T4-1). A `ruled` message goes
    to one current participant alone and is rendered again when it is sent, so no one who
    left gets it. With the members unchanged, a CANCELLED `closed` message (its ruling
    withdrawn, or its thread no longer the SENT one) is not resent.
    """
    if opened.state is not MessageState.SENT or opened.event != "opened":
        return None
    dispute = None if opened.dispute_id is None else store.get_dispute(opened.dispute_id)
    if dispute is None or dispute.closed_at is None:
        return None
    messages = store.list_messages(dispute_id=dispute.id)
    closed = [m for m in messages if m.event == "closed"]
    if any(m.state is MessageState.SENT for m in closed):
        return None
    changed = set(dispute_participants(dispute, store=store, graph=graph)) != set(opened.recipients)
    if not closed:
        # A changed conversation still holds a member who may no longer read the ruling.
        return "retire" if changed else "close"
    unreachable = any(
        m.state is MessageState.FAILED and failure_type(m.error) == "RecipientUnreachable"
        for m in closed
    )
    cancelled = any(m.state is MessageState.CANCELLED for m in closed)
    once = not any(m.event == "ruled" for m in messages)
    if changed:
        return "retire_resend" if once and (unreachable or cancelled) else "retire"
    if unreachable and once:
        return "resend"
    return None


def _ruled(dispute: Dispute, members: Sequence[str], now: datetime) -> list[OutboxMessage]:
    """The dispute's ruling as one message to each member alone, in no conversation."""
    return [
        OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.DISPUTE_THREAD,
            recipients=[member],
            dispute_id=dispute.id,
            event="ruled",
            conversation=None,
            created_at=now,
            not_before=now,
        )
        for member in members
    ]


def _close_thread(
    store: Store, opened_id: str, *, graph: ScopeGraph, now: datetime, actor: str
) -> list[OutboxMessage]:
    """Inside the caller's batch: `_close_action` on the message as stored now, carried out;
    the messages created: none, the one `closed` message, or on "resend" and
    "retire_resend" one `ruled` message per current participant. The thread is retired only
    on "retire" and "retire_resend", before any `ruled` message is made."""
    opened = store.get_message(opened_id)
    if opened is None or opened.dispute_id is None:
        return []
    action = _close_action(store, opened, graph=graph)
    if action in ("retire", "retire_resend"):
        retire_message(store, opened, now=now, actor=actor)
    if action in ("resend", "retire_resend"):
        dispute = store.get_dispute(opened.dispute_id)
        if dispute is None:
            return []
        ruled = _ruled(dispute, dispute_participants(dispute, store=store, graph=graph), now)
        for message in ruled:
            store.put_message(message, actor=actor)
        return ruled
    if action != "close":
        return []
    closed = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.DISPUTE_THREAD,
        recipients=opened.recipients,
        dispute_id=opened.dispute_id,
        event="closed",
        conversation=opened.conversation,
        created_at=now,
        not_before=now,
    )
    store.put_message(closed, actor=actor)
    return [closed]


def enqueue_dispute_threads(
    store: Store, *, graph: ScopeGraph, now: datetime, actor: str
) -> list[OutboxMessage]:
    """Keep each open dispute's thread among its current participants
    (`dispute_participants`: the owner and members' linked authors who read its scope), and
    post each closed dispute's ruling into its sent thread; the messages created. One batch
    per dispute, each reading its state again.

    An open dispute with no current thread (an `opened` message PENDING, SENT or FAILED)
    gets one when it has a member. A current thread whose recipients differ from the members
    is retired (`retire_message`) and opened again among them, when there is one; a FAILED
    thread among the same members is left, so an unreachable recipient is not retried on
    every tick. A SENT `opened` message whose dispute is closed and has no `closed` message
    in any state gets one in its conversation, unless its members changed: then it is
    retired and none is created. Its thread is retired too when its members change after a
    `closed` message that was never sent. When the `closed` message FAILED with
    `RecipientUnreachable`, or the members changed and it was CANCELLED, the ruling is sent
    once to each current participant alone (`ruled` messages, in no conversation), all in
    the same batch: the thread is left as it is when its members are unchanged, and retired
    first when they changed (ruling T4-1). Only a thread that needs one of these opens a
    batch, which reads it again.
    """
    created: list[OutboxMessage] = []
    for dispute in store.list_disputes(open_only=True):
        with store.batch():
            made = _keep_thread(store, dispute.id, graph=graph, now=now, actor=actor)
        if made is not None:
            created.append(made)
    sent_threads = [
        message
        for message in store.list_messages(
            states={MessageState.SENT}, kind=MessageKind.DISPUTE_THREAD
        )
        if message.event == "opened"
    ]
    for opened in sent_threads:
        if _close_action(store, opened, graph=graph) is None:
            continue
        with store.batch():
            closing = _close_thread(store, opened.id, graph=graph, now=now, actor=actor)
        created.extend(closing)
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


def _readable_by_all(store: Store, item_id: str, readers: Sequence[Reader]) -> Item | None:
    """The item, when it is live and every reader can read it; else None."""
    found = None
    for reader in readers:
        found = _live(store, item_id, reader)
        if found is None:
            return None
    return found


def _thread_opened(dispute: Dispute, readers: Sequence[Reader], store: Store) -> Rendered:
    owner = dispute.owner if dispute.owner is not None else "(none eligible)"
    lines = [
        f"These items contradict each other. The owner rules with kb rule {dispute.id}.",
        f"Owner: {owner}",
    ]
    included: list[str] = []
    for member_id in dispute.item_ids:
        member = _readable_by_all(store, member_id, readers)
        if member is None:
            lines.append(f"Item {member_id}")
        elif _unsendable(member):
            lines.append(f"Item {member_id}: flagged; read it with kb disputes.")
        else:
            lines.append(f"Item {member_id}: {member.core.claim}")
            included.append(member_id)
    return Rendered(
        title=one_line_safe(f"Dispute {dispute.id} in {dispute.scope}"),
        lines=_safe(lines),
        included=included,
    )


def _thread_closed(
    store: Store, message: OutboxMessage, dispute: Dispute, readers: Sequence[Reader]
) -> Rendered | None:
    # Matched by conversation: a dispute has at most one SENT `opened` message (a thread
    # whose members change is retired before another is opened), and its `closed` message
    # copies that thread's conversation when it is created.
    opened = [
        each
        for each in store.list_messages(dispute_id=dispute.id, states={MessageState.SENT})
        if each.event == "opened" and each.conversation == message.conversation
    ]
    if not any(set(each.recipients) == set(message.recipients) for each in opened):
        return None
    return _ruling_rendered(store, dispute, readers)


def _ruling_rendered(store: Store, dispute: Dispute, readers: Sequence[Reader]) -> Rendered | None:
    """The closed dispute's ruling, as a `closed` or a `ruled` message carries it: None
    when the ruling is retracted or held; by id only when not every reader reads it live,
    or when it is flagged; else its claim. With no ruling, that it closed without one."""
    title = one_line_safe(f"Dispute {dispute.id} is ruled")
    ruling_id = dispute.ruling_id
    if ruling_id is None:
        return Rendered(title=title, lines=["Closed without a ruling."])
    stored = store.get(ruling_id, INGEST_READER)
    if stored is not None and stored.status in _RECALLED_STATUSES:
        return None  # withdrawn before delivery: never sent
    ruling = _readable_by_all(store, ruling_id, readers)
    if ruling is None:
        return Rendered(title=title, lines=_safe([f"Ruling {ruling_id}"]))
    if _unsendable(ruling):
        return Rendered(
            title=title, lines=_safe([f"Ruling {ruling_id}: flagged; its text is not sent."])
        )
    return Rendered(
        title=title,
        lines=_safe([f"Ruling {ruling_id}: {ruling.core.claim}"]),
        included=[ruling_id],
    )


def _render_thread(store: Store, message: OutboxMessage, graph: ScopeGraph) -> Rendered | None:
    dispute = None if message.dispute_id is None else store.get_dispute(message.dispute_id)
    if dispute is None:
        return None
    members = set(dispute_participants(dispute, store=store, graph=graph))
    if not set(message.recipients) <= members:
        return None
    readers = [graph.reader(recipient) for recipient in message.recipients]
    if message.event == "opened":
        if dispute.closed_at is not None:
            return None
        return _thread_opened(dispute, readers, store)
    if message.event == "closed":
        return _thread_closed(store, message, dispute, readers)
    if message.event == "ruled":
        if dispute.closed_at is None or len(message.recipients) != 1:
            return None
        return _ruling_rendered(store, dispute, readers)
    return None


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
    documents and their unapproved candidates, and carries no candidate's text.

    A dispute thread renders None when the dispute has no row or a recipient is not among
    its participants now. An `opened` one is None once the dispute is closed; it lists each
    member, quoting a claim only when every recipient reads it and it is unflagged. A
    `closed` one is None unless the SENT `opened` message of its conversation has the same
    recipients, and when its ruling is retracted or held. It quotes a live, unflagged ruling
    every recipient reads; a flagged one by id only, saying its text is not sent; any other
    by id alone; and with no ruling, says the dispute closed without one. A `ruled` one is
    None unless the dispute is closed and its one recipient is a participant now; it carries
    the ruling as a `closed` one does, with no thread to match.
    """
    if message.kind is MessageKind.NOTICE:
        return _render_notice(store, message, graph)
    if message.kind is MessageKind.REVIEW_QUEUE:
        return _render_review_queue(store, message, configs, graph, public_url)
    if message.kind is MessageKind.DISPUTE_THREAD:
        return _render_thread(store, message, graph)
    return None


# --- delivery ---------------------------------------------------------------------------------

# An item a sent message carried that has since been retracted or held calls the message back.
_RECALLED_STATUSES = frozenset({Status.RETRACTED, Status.HELD})

# The states step 5 may write a just-sent message over: in flight, or retired while in flight.
_RECALLABLE_IN_FLIGHT = frozenset({MessageState.PENDING, MessageState.UNDELETABLE})


class Delivery(BaseModel):
    ref: str  # the transport's own id of the sent message
    conversation: str | None = None


class Transport(Protocol):
    """Sends a rendered message to person ids, each mapped to the transport's own address.

    `key` is the message's id: a transport that can deduplicate sends one message per key.
    `send` raises `RecipientUnreachable` for a person it has no address for, and only when
    no recipient received anything; if any recipient may have received the message, it
    raises plain `TransportError`, a failure worth another try, so the message stays on the
    erasure report's side (ruling T13-1). `delete` says whether the message is gone.
    """

    name: str

    def send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None = None,
    ) -> Delivery: ...

    def delete(self, ref: str) -> bool: ...


def retry_delay(settings: NotifierConfig, attempts: int) -> timedelta:
    """How long after its `attempts`-th attempt a failed send waits: `retry_minutes`,
    doubling per attempt, at most 24 hours. The exponent is capped before the product, so no
    attempt number overflows a timedelta."""
    first = timedelta(minutes=settings.retry_minutes)
    factor: float = 2.0 ** min(attempts - 1, 20)
    return min(first * factor, timedelta(hours=24))


class DeliveryReport(BaseModel):
    sent: list[str] = Field(default_factory=list)
    cancelled: list[str] = Field(default_factory=list)
    rate_limited: list[str] = Field(default_factory=list)
    retried: list[str] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)


def _pending(store: Store, message_id: str) -> OutboxMessage | None:
    """The stored message when it is still PENDING; None when the server has since set
    another state (or the row is gone), so the caller writes nothing."""
    current = store.get_message(message_id)
    return current if current is not None and current.state is MessageState.PENDING else None


def _rate_limited_until(
    store: Store, message: OutboxMessage, *, settings: NotifierConfig, now: datetime
) -> datetime | None:
    """When the message's recipient may next be sent a direct message, if they are at their
    limit now; None when they are not, or the message is a dispute thread."""
    if message.kind is MessageKind.DISPUTE_THREAD:
        return None
    window = timedelta(hours=settings.window_hours)
    start = now - window
    [recipient] = message.recipients
    recent = [
        sent.sent_at
        for sent in store.list_messages(recipient=recipient, sent_since=start)
        if sent.kind is not MessageKind.DISPUTE_THREAD
        and sent.sent_at is not None
        and sent.sent_at > start
    ]
    if len(recent) < settings.max_per_recipient:
        return None
    return min(recent) + window


def _write_failed(
    store: Store, current: OutboxMessage, error: str, *, now: datetime, actor: str
) -> None:
    """Inside the caller's batch, on the stored copy it has just read: write it FAILED with
    `error`, audited `message_failed`."""
    store.put_message(current.replace(state=MessageState.FAILED, error=error), actor=actor)
    audit(
        store,
        action="message_failed",
        item_id=current.item_id,
        related_id=current.id,
        actor=actor,
        now=now,
    )


def _fail(store: Store, message: OutboxMessage, error: str, *, now: datetime, actor: str) -> bool:
    """Write the message FAILED with `error`, audited `message_failed`, when it is still
    pending; whether it was."""
    with store.batch():
        current = _pending(store, message.id)
        if current is not None:
            _write_failed(store, current, error, now=now, actor=actor)
    return current is not None


def _deliver_one(
    store: Store,
    transport: Transport,
    message: OutboxMessage,
    report: DeliveryReport,
    *,
    settings: NotifierConfig,
    configs: Sequence[SourceConfig],
    public_url: str,
    now: datetime,
    actor: str,
) -> None:
    # 1. The rate limit, read again for each message.
    until = _rate_limited_until(store, message, settings=settings, now=now)
    if until is not None:
        with store.batch():
            current = _pending(store, message.id)
            if current is not None:
                store.put_message(current.replace(not_before=until), actor=actor)
        if current is not None:
            report.rate_limited.append(message.id)
        return

    # 2. Render against membership as it is now, read for this message. A render that raises
    # leaves the message as it is, logged by type, and stops no later message.
    graph = ScopeGraph.from_persons(store.list_persons())
    try:
        rendered = render(store, message, configs=configs, graph=graph, public_url=public_url)
    except Exception as exc:
        logger.warning("message %s not rendered: %s", message.id, type(exc).__name__)
        return
    if rendered is None:
        with store.batch():
            current = _pending(store, message.id)
            if current is not None:
                retire_message(store, current, now=now, actor=actor)
        if current is not None:
            report.cancelled.append(message.id)
        return

    # 3. Record the attempt, with every item it may carry, before the transport is called.
    # A row whose attempts differ from this run's listing was attempted by another run since
    # (ruling T14-1): that run sends it, so this one writes and sends nothing. A row already
    # at max_attempts (each earlier send followed by a crash before its write) is failed
    # unsent, so no crash makes it sent for ever.
    exhausted = False
    with store.batch():
        current = _pending(store, message.id)
        if current is not None and current.attempts != message.attempts:
            current = None
        if current is not None and current.attempts >= settings.max_attempts:
            exhausted = True
            _write_failed(store, current, MAX_ATTEMPTS_ERROR, now=now, actor=actor)
            current = None
        if current is not None:
            attempts = current.attempts + 1
            included = [
                *current.included,
                *(i for i in dict.fromkeys(rendered.included) if i not in current.included),
            ]
            attempted = current.replace(
                attempts=attempts,
                not_before=now + retry_delay(settings, attempts),
                included=included,
            )
            store.put_message(attempted, actor=actor)
    if exhausted:
        report.failed.append(message.id)
    if current is None:
        return  # recalled, attempted meanwhile or exhausted: nothing attempted, nothing sent

    # 4. Send, outside any batch.
    try:
        delivery = transport.send(
            attempted.recipients,
            rendered,
            key=attempted.id,
            conversation=attempted.conversation,
        )
    # Each error is the failure's type and its fixed word (final review I-2).
    except RecipientUnreachable as exc:
        if _fail(store, attempted, failure_reason(exc), now=now, actor=actor):
            report.failed.append(message.id)
        return
    except TransportError as exc:
        if attempted.attempts >= settings.max_attempts:
            if _fail(store, attempted, failure_reason(exc), now=now, actor=actor):
                report.failed.append(message.id)
            return
        with store.batch():
            current = _pending(store, message.id)
            if current is not None:
                store.put_message(current.replace(error=failure_reason(exc)), actor=actor)
        if current is not None:
            report.retried.append(message.id)
        return

    # 5. Sent: SENT while nothing withdrew it meanwhile, else RECALL so it is deleted. A
    # row already SENT, RECALL or DELETED (ruling T11-1) is left as stored: no overlapping
    # run may make a delivered message deleted, or a deleted one undeletable.
    with store.batch():
        current = store.get_message(message.id)
        if current is None or current.state not in _RECALLABLE_IN_FLIGHT:
            return
        carried = [store.get(item_id, INGEST_READER) for item_id in rendered.included]
        intact = all(item is not None and item.status not in _RECALLED_STATUSES for item in carried)
        delivered = {
            "sent_at": now,
            "transport_ref": delivery.ref,
            "conversation": delivery.conversation,
            "included": attempted.included,
        }
        if current.state is MessageState.PENDING and intact:
            store.put_message(
                current.replace(state=MessageState.SENT, error=None, **delivered), actor=actor
            )
            audit(
                store,
                action="message_sent",
                item_id=current.item_id,
                related_id=current.id,
                actor=actor,
                now=now,
            )
            sent = True
        else:
            store.put_message(current.replace(state=MessageState.RECALL, **delivered), actor=actor)
            sent = False
    (report.sent if sent else report.cancelled).append(message.id)


def deliver_due(
    store: Store,
    transport: Transport,
    *,
    settings: NotifierConfig,
    configs: Sequence[SourceConfig],
    public_url: str,
    now: datetime,
    actor: str,
) -> DeliveryReport:
    """Send each PENDING message whose `not_before` has come, oldest first; what became of
    each. It opens batches and calls the transport, so it is never called inside a batch.

    1. A NOTICE or REVIEW_QUEUE to a recipient already sent `max_per_recipient` direct
       messages in the window waits until the earliest of them leaves it.
    2. It is rendered against membership read for it now; a message that renders None is
       retired (`retire_message`). A render that raises leaves the message as it is, logged
       by its id and the exception's type, and the run goes on to the next message.
    3. The attempt is recorded, with every item it may carry in `included` and the next try
       in `not_before`, before the transport is called. A message whose stored `attempts`
       differ from those listed was attempted by another run meanwhile, and is neither
       written nor sent (ruling T14-1), so two overlapping runs send it once. One whose
       stored `attempts` already reach `max_attempts` (every earlier send followed by a
       crash before its outcome was written) is written FAILED with `MAX_ATTEMPTS_ERROR`,
       audited `message_failed`, and neither attempted nor sent.
    4. The transport is called outside any batch, with the message's id as its key.
       `RecipientUnreachable` fails it at once; another `TransportError` leaves it pending
       for a retry, until `max_attempts` fails it, each with `error` its `failure_reason`
       (its type and fixed word); any other exception propagates.
    5. It is written SENT, unless a recall, forget, retraction or hold was committed while it
       was rendered or sent: then RECALL, so `recall_due` deletes it. A row another run has
       already written SENT, RECALL or DELETED is left as stored (ruling T11-1).

    Each write reads the message again in its own batch and changes nothing when its stored
    state is no longer PENDING (step 5 aside), so no copy read earlier is written back over a
    state the server set.
    """
    report = DeliveryReport()
    due = [
        message
        for message in store.list_messages(states={MessageState.PENDING})
        if message.not_before <= now
    ]
    for message in due:
        _deliver_one(
            store,
            transport,
            message,
            report,
            settings=settings,
            configs=configs,
            public_url=public_url,
            now=now,
            actor=actor,
        )
    return report


def apply_action(
    store: Store, action: Action, *, person_id: str, context: IngestContext, actor: str
) -> Item:
    """What a message's button does for `person_id`, whom the caller has authenticated: the
    core function's own, with every check its own. The question as stored."""
    act = confirm_answer if action.kind == "confirm_answer" else reject_answer
    return act(
        store,
        action.question_id,
        action.answer_id,
        person_id=person_id,
        context=context,
        actor=actor,
    )


def _settle_recall(
    store: Store,
    message_id: str,
    state: MessageState | None,
    *,
    error: str | None = None,
    now: datetime,
    actor: str,
) -> bool:
    """In one batch that reads the message again: while it is still RECALL, write `state`
    (DELETED or UNDELETABLE, audited `message_deleted` or `message_undeletable`) with
    `error` (None by default), or, with `state` None, only its `error`, and nothing when it
    already holds that `error`, so a delete that keeps failing writes no row per run.
    Whether it was written."""
    with store.batch():
        current = store.get_message(message_id)
        if current is None or current.state is not MessageState.RECALL:
            return False
        if state is None:
            if current.error == error:
                return False
            store.put_message(current.replace(error=error), actor=actor)
            return True
        store.put_message(current.replace(state=state, error=error), actor=actor)
        action = "message_deleted" if state is MessageState.DELETED else "message_undeletable"
        audit(
            store,
            action=action,
            item_id=current.item_id,
            related_id=current.id,
            actor=actor,
            now=now,
        )
    return True


def recall_due(store: Store, transport: Transport, *, now: datetime, actor: str) -> list[str]:
    """Delete each RECALL message through the transport, oldest first, outside any batch;
    the ids settled as DELETED or UNDELETABLE. Rows are kept, ids only.

    One with no `transport_ref` holds nothing to delete by and makes no transport call: it
    is written UNDELETABLE when it has a `sent_at`, since it was delivered, failing closed
    (ruling T13-2), and DELETED when it was never delivered, unless it was attempted more
    than once: an earlier attempt may have delivered a copy, so it is written UNDELETABLE
    with `error` `RESENT_COPY_ERROR`, never DELETED. Else `transport.delete(ref)`:
    True writes DELETED, audited `message_deleted`; False writes UNDELETABLE, audited
    `message_undeletable`, for the erasure report; a `TransportError` leaves it RECALL with
    `error` its `failure_reason`, for the next run. A settled row's `error` is cleared, but for one
    case: a message attempted more than once is never DELETED, since an earlier attempt that
    raised `TransportError` may have delivered a copy that has no ref. Its ref is still
    deleted, and it is written UNDELETABLE: with `error` `RESENT_COPY_ERROR` when the delete
    answers True (`_surely_held` then leaves it out), with none when it answers False. Each write
    reads the message again and changes nothing once it is no longer RECALL, so an
    overlapping run may send a second delete for a row already settled but never writes
    over it.
    """
    settled: list[str] = []
    for message in store.list_messages(states={MessageState.RECALL}):
        ref = message.transport_ref
        error: str | None = None
        if ref is None:
            delivered = message.sent_at is not None
            outcome = MessageState.UNDELETABLE if delivered else MessageState.DELETED
            if not delivered and message.attempts > 1:
                # An earlier attempt may have delivered a copy with no ref.
                outcome, error = MessageState.UNDELETABLE, RESENT_COPY_ERROR
        else:
            try:
                gone = transport.delete(ref)
            except TransportError as exc:
                _settle_recall(
                    store, message.id, None, error=failure_reason(exc), now=now, actor=actor
                )
                continue
            outcome = MessageState.DELETED if gone else MessageState.UNDELETABLE
            if gone and message.attempts > 1:
                outcome, error = MessageState.UNDELETABLE, RESENT_COPY_ERROR
        if _settle_recall(store, message.id, outcome, error=error, now=now, actor=actor):
            settled.append(message.id)
    return settled
