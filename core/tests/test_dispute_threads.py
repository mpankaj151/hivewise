"""Dispute threads: a group message among a dispute's current readers, closed by its ruling."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from hivewise_core.config import NotifierConfig
from hivewise_core.disputes import open_or_join
from hivewise_core.errors import RecipientUnreachable, StoreError, TransportError
from hivewise_core.ingest_context import IngestContext, retire_message
from hivewise_core.memory_store import MemoryStore
from hivewise_core.notifier import enqueue_dispute_threads, enqueue_notices
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.records import Dispute, MessageKind, MessageState, NoticeKind, OutboxMessage
from hivewise_core.schema import Author, Item, Kind, Scope, Status, new_item_id
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, FakeClock, make_dispute, make_item
from hivewise_core.testing.questions import question_context
from hivewise_core.testing.sources import graph_of, notify, team_store
from hivewise_core.testing.transport import FakeTransport, deliver
from hivewise_core.withdrawal import forget_item, retract

CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
LINKED_BOB = Author(person_id="p2", display_name="Bob", harvester_id="source:standup")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    return team_store(clock)


def inserted(store: Store, claim: str, **overrides: Any) -> Item:
    item = make_item(claim=claim, **overrides)
    store.insert([item], actor="seed")
    return item


@pytest.fixture
def A(store: MemoryStore) -> Item:
    return inserted(store, "Deploys happen on Tuesday.")


@pytest.fixture
def C(store: MemoryStore) -> Item:
    return inserted(store, "Deploys happen on Friday.", author=CAROL)


@pytest.fixture
def context(store: MemoryStore, clock: FakeClock) -> IngestContext:
    owners = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p1"])])
    return question_context(clock, graph=graph_of(store), owners=owners)


@pytest.fixture
def dispute(store: MemoryStore, A: Item, C: Item, context: IngestContext) -> Dispute:
    return open_or_join(store, A, C, context=context, actor="t")


def threads(store: Store, now: datetime) -> list[OutboxMessage]:
    return enqueue_dispute_threads(store, graph=graph_of(store), now=now, actor="t")


def hours(n: int) -> timedelta:
    return timedelta(hours=n)


def set_teams(store: Store, person_id: str, teams: list[str]) -> None:
    person = store.get_person(person_id)
    assert person is not None
    store.put_person(person.replace(teams=teams), actor="seed")


def stored(store: Store, message_id: str) -> OutboxMessage:
    message = store.get_message(message_id)
    assert message is not None
    return message


def another_dispute(store: Store, context: IngestContext, n: int) -> tuple[Dispute, Item, Item]:
    """A second pair of contradicting team:platform facts, alice's and carol's, disputed."""
    a = inserted(store, f"Deploys happen on day {n}.")
    c = inserted(store, f"Deploys never happen on day {n}.", author=CAROL)
    return open_or_join(store, a, c, context=context, actor="t"), a, c


def ruling(
    store: Store, claim: str = "Deploys happen on Tuesday, by ruling.", **overrides: Any
) -> Item:
    """Alice's ACTIVE decision in team:platform (overrides laid over it), inserted."""
    return inserted(store, claim, kind=Kind.DECISION, **overrides)


# --- opening ----------------------------------------------------------------------------------


def test_an_open_dispute_gets_one_thread_among_its_participants(
    store: MemoryStore,
    clock: FakeClock,
    A: Item,
    C: Item,
    dispute: Dispute,
) -> None:
    [message] = threads(store, T0)
    assert message.kind is MessageKind.DISPUTE_THREAD
    assert message.event == "opened"
    assert message.dispute_id == dispute.id
    assert message.recipients == ["p1", "p3"]
    assert threads(store, T0) == []

    transport = FakeTransport()
    deliver(store, transport, T0)
    [sent] = transport.sent
    assert sent.recipients == ["p1", "p3"]
    assert sent.rendered.title == f"Dispute {dispute.id} in team:platform"
    assert sent.rendered.lines == [
        f"These items contradict each other. The owner rules with kb rule {dispute.id}.",
        "Owner: p1",
        f"Item {A.core.id}: Deploys happen on Tuesday.",
        f"Item {C.core.id}: Deploys happen on Friday.",
    ]
    after = stored(store, message.id)
    assert after.conversation == "conv-1"
    assert after.included == [A.core.id, C.core.id]

    # a failed thread is not reopened
    store.put_message(after.replace(state=MessageState.FAILED), actor="t")
    assert threads(store, T0 + hours(1)) == []


def test_a_dispute_with_no_eligible_owner_says_so(
    store: MemoryStore,
    clock: FakeClock,
    A: Item,
    C: Item,
) -> None:
    store.open_dispute(make_dispute([A.core.id, C.core.id], owner=None), actor="t")
    threads(store, T0)
    transport = FakeTransport()
    deliver(store, transport, T0)
    [sent] = transport.sent
    assert sent.recipients == ["p1", "p3"]
    assert sent.rendered.lines[1] == "Owner: (none eligible)"


def test_a_linked_author_who_cannot_read_the_scope_is_not_in_the_thread(
    store: MemoryStore,
    clock: FakeClock,
    A: Item,
    context: IngestContext,
) -> None:
    b = inserted(store, "Deploys happen on Monday.", author=LINKED_BOB)
    open_or_join(store, A, b, context=context, actor="t")

    [message] = threads(store, T0)
    assert "p2" not in message.recipients
    assert message.recipients == ["p1"]

    transport = FakeTransport()
    deliver(store, transport, T0)
    assert transport.sent
    assert not any("p2" in sent.recipients for sent in transport.sent)


# --- membership changes (Review Focus 1) ------------------------------------------------------


def test_a_member_who_loses_the_scope_leaves_the_thread(
    store: MemoryStore, clock: FakeClock, dispute: Dispute
) -> None:
    [first] = threads(store, T0)
    deliver(store, FakeTransport(), T0)
    set_teams(store, "p3", [])

    [second] = threads(store, T0 + hours(1))

    assert stored(store, first.id).state is MessageState.RECALL
    assert second.recipients == ["p1"]
    assert second.event == "opened"
    assert second.dispute_id == dispute.id


def test_a_pending_thread_whose_member_left_is_cancelled_and_opened_again(
    store: MemoryStore, clock: FakeClock, dispute: Dispute
) -> None:
    [first] = threads(store, T0)
    set_teams(store, "p3", [])

    [second] = threads(store, T0 + hours(1))

    assert stored(store, first.id).state is MessageState.CANCELLED
    assert second.recipients == ["p1"]
    assert second.event == "opened"


def test_an_attempted_thread_whose_member_left_is_undeletable(
    store: MemoryStore,
    clock: FakeClock,
    A: Item,
    C: Item,
    context: IngestContext,
    dispute: Dispute,
) -> None:
    [first] = threads(store, T0)
    transport = FakeTransport()
    transport.failures = [TransportError("timeout")]
    deliver(store, transport, T0)
    attempted = stored(store, first.id)
    assert attempted.state is MessageState.PENDING
    assert attempted.attempts == 1
    assert attempted.included == [A.core.id, C.core.id]
    set_teams(store, "p3", [])

    [second] = threads(store, T0 + hours(1))

    retired = stored(store, first.id)
    assert retired.state is MessageState.UNDELETABLE
    assert any(
        e.action == "message_undeletable" and e.related_id == first.id for e in store.query_audit()
    )
    assert second.recipients == ["p1"]

    forget_item(store, A.core.id, person_id="p1", everyone=False, context=context, actor="p1")
    undeletable = store.list_messages(names_item=A.core.id, states={MessageState.UNDELETABLE})
    assert undeletable == [retired]


def test_a_pending_thread_whose_member_left_is_cancelled_at_delivery(
    store: MemoryStore, clock: FakeClock, dispute: Dispute
) -> None:
    [first] = threads(store, T0)
    set_teams(store, "p3", [])
    transport = FakeTransport()

    report = deliver(store, transport, T0)

    assert report.cancelled == [first.id]
    assert stored(store, first.id).state is MessageState.CANCELLED
    assert transport.sent == []


# --- rulings ----------------------------------------------------------------------------------


def test_a_ruling_after_a_member_left_is_not_posted_into_the_old_thread(
    store: MemoryStore, clock: FakeClock, dispute: Dispute
) -> None:
    [opened] = threads(store, T0)
    transport = FakeTransport()
    deliver(store, transport, T0)
    assert stored(store, opened.id).conversation == "conv-1"
    set_teams(store, "p3", [])
    r = ruling(store)
    store.close_dispute(dispute.id, closed_at=T0 + hours(1), ruling_id=r.core.id, actor="t")

    assert threads(store, T0 + hours(1)) == []
    assert stored(store, opened.id).state is MessageState.RECALL
    deliver(store, transport, T0 + hours(1))
    assert len(transport.sent) == 1


def test_a_ruling_closes_the_thread_in_its_conversation(
    store: MemoryStore, clock: FakeClock, context: IngestContext, dispute: Dispute
) -> None:
    [opened] = threads(store, T0)
    transport = FakeTransport()
    deliver(store, transport, T0)
    r = ruling(store)
    store.close_dispute(dispute.id, closed_at=T0 + hours(1), ruling_id=r.core.id, actor="t")

    [closed] = threads(store, T0 + hours(1))
    assert closed.event == "closed"
    assert closed.conversation == "conv-1"
    assert closed.recipients == ["p1", "p3"]
    assert threads(store, T0 + hours(1)) == []
    deliver(store, transport, T0 + hours(1))
    last = transport.sent[-1]
    assert last.conversation == "conv-1"
    assert last.rendered.title == f"Dispute {dispute.id} is ruled"
    assert last.rendered.lines == [f"Ruling {r.core.id}: Deploys happen on Tuesday, by ruling."]
    assert stored(store, closed.id).included == [r.core.id]
    assert stored(store, closed.id).state is MessageState.SENT

    # closed with no ruling
    second, _, _ = another_dispute(store, context, 2)
    threads(store, T0 + hours(2))
    deliver(store, transport, T0 + hours(2))
    store.close_dispute(second.id, closed_at=T0 + hours(3), ruling_id=None, actor="t")
    [no_ruling] = threads(store, T0 + hours(3))
    deliver(store, transport, T0 + hours(3))
    assert transport.sent[-1].key == no_ruling.id
    assert transport.sent[-1].rendered.lines == ["Closed without a ruling."]

    # a ruling retracted while its closed message waits
    third, _, _ = another_dispute(store, context, 3)
    threads(store, T0 + hours(4))
    deliver(store, transport, T0 + hours(4))
    r3 = ruling(store, "Deploys happen on day 3, by ruling.")
    store.close_dispute(third.id, closed_at=T0 + hours(5), ruling_id=r3.core.id, actor="t")
    [waiting] = threads(store, T0 + hours(5))
    retract(store, r3.core.id, person_id="p1", context=context, actor="p1")
    count = len(transport.sent)
    report = deliver(store, transport, T0 + hours(5))
    assert len(transport.sent) == count
    assert report.cancelled == [waiting.id]
    assert stored(store, waiting.id).state is MessageState.CANCELLED
    assert threads(store, T0 + hours(6)) == []

    # an opened message still pending when its dispute closes
    fourth, _, _ = another_dispute(store, context, 4)
    [pending] = threads(store, T0 + hours(7))
    store.close_dispute(fourth.id, closed_at=T0 + hours(7), ruling_id=None, actor="t")
    report = deliver(store, transport, T0 + hours(7))
    assert report.cancelled == [pending.id]
    assert stored(store, pending.id).state is MessageState.CANCELLED
    assert threads(store, T0 + hours(8)) == []
    assert [m.id for m in store.list_messages(dispute_id=fourth.id)] == [pending.id]


def test_a_flagged_ruling_is_not_quoted(
    store: MemoryStore, clock: FakeClock, dispute: Dispute
) -> None:
    threads(store, T0)
    transport = FakeTransport()
    deliver(store, transport, T0)
    r = ruling(store)
    store.update_state(r.core.id, flags=["key_compromised"], actor="t")
    store.close_dispute(dispute.id, closed_at=T0 + hours(1), ruling_id=r.core.id, actor="t")
    [closed] = threads(store, T0 + hours(1))
    deliver(store, transport, T0 + hours(1))
    assert transport.sent[-1].rendered.lines == [
        f"Ruling {r.core.id}: flagged; its text is not sent."
    ]
    assert stored(store, closed.id).included == []


@pytest.mark.parametrize("withheld", ["unreadable", "superseded"])
def test_a_ruling_not_every_recipient_may_read_is_named_by_id(
    store: MemoryStore, clock: FakeClock, dispute: Dispute, withheld: str
) -> None:
    threads(store, T0)
    transport = FakeTransport()
    deliver(store, transport, T0)
    if withheld == "unreadable":  # in alice's own scope: carol cannot read it
        r = ruling(store, "Alice alone reads this ruling.", scope=Scope(kind="person", id="p1"))
    else:
        r = ruling(store)
        store.update_state(r.core.id, status=Status.SUPERSEDED, actor="t")
    store.close_dispute(dispute.id, closed_at=T0 + hours(1), ruling_id=r.core.id, actor="t")
    [closed] = threads(store, T0 + hours(1))
    deliver(store, transport, T0 + hours(1))
    assert transport.sent[-1].key == closed.id
    assert transport.sent[-1].rendered.lines == [f"Ruling {r.core.id}"]
    assert stored(store, closed.id).included == []


def test_a_closed_message_whose_recipients_left_is_not_sent_and_the_ruling_is_resent(
    store: MemoryStore, clock: FakeClock, dispute: Dispute
) -> None:
    [opened] = threads(store, T0)
    transport = FakeTransport()
    deliver(store, transport, T0)
    store.close_dispute(dispute.id, closed_at=T0 + hours(1), ruling_id=None, actor="t")
    [closed] = threads(store, T0 + hours(1))
    set_teams(store, "p3", [])
    report = deliver(store, transport, T0 + hours(1))
    assert report.cancelled == [closed.id]
    assert len(transport.sent) == 1

    # The thread the departed member still holds is recalled, and the ruling goes to each
    # current participant alone instead (ruling T4-1), once.
    [ruled] = threads(store, T0 + hours(2))
    assert stored(store, opened.id).state is MessageState.RECALL
    assert (ruled.event, ruled.recipients, ruled.conversation) == ("ruled", ["p1"], None)
    deliver(store, transport, T0 + hours(2))
    assert stored(store, ruled.id).state is MessageState.SENT
    sent = transport.sent[-1]
    assert (sent.recipients, sent.rendered.lines) == (["p1"], ["Closed without a ruling."])
    assert threads(store, T0 + hours(3)) == []


# --- the rate limit and flags -----------------------------------------------------------------


def test_thread_messages_are_not_rate_limited_and_flagged_members_are_not_quoted(
    store: MemoryStore,
    clock: FakeClock,
    A: Item,
    C: Item,
    dispute: Dispute,
) -> None:
    settings = NotifierConfig(max_per_recipient=1)
    notify(store, A, NoticeKind.CONTESTED, "p1")
    [notice_message] = enqueue_notices(store, now=T0, actor="t")
    transport = FakeTransport()
    assert deliver(store, transport, T0, settings).sent == [notice_message.id]

    [thread] = threads(store, T0)
    store.update_state(C.core.id, flags=["injection_suspect"], actor="t")
    report = deliver(store, transport, T0, settings)

    assert report.sent == [thread.id]
    assert report.rate_limited == []
    lines = transport.sent[-1].rendered.lines
    assert lines[3] == f"Item {C.core.id}: flagged; read it with kb disputes."
    assert lines[2] == f"Item {A.core.id}: Deploys happen on Tuesday."
    assert stored(store, thread.id).included == [A.core.id]


def test_a_closed_message_whose_thread_was_recalled_is_not_sent(
    store: MemoryStore, clock: FakeClock, dispute: Dispute
) -> None:
    [opened] = threads(store, T0)
    transport = FakeTransport()
    deliver(store, transport, T0)
    store.close_dispute(dispute.id, closed_at=T0 + hours(1), ruling_id=None, actor="t")
    [closed] = threads(store, T0 + hours(1))
    # a recall of the thread committed before the closed message is delivered
    with store.batch():
        retire_message(store, stored(store, opened.id), now=T0 + hours(1), actor="server")

    report = deliver(store, transport, T0 + hours(1))

    assert report.cancelled == [closed.id]
    assert stored(store, closed.id).state is MessageState.CANCELLED
    assert len(transport.sent) == 1


# --- a ruling its thread cannot take (M4c-1 final review M-6) ---------------------------------


def ruled_thread(
    store: Store,
    dispute: Dispute,
    transport: FakeTransport,
    clock: FakeClock,
    claim: str = "Deploys happen on Tuesday, by ruling.",
) -> Item:
    """The dispute's thread enqueued and delivered through `transport`, then ruled an hour
    later by Alice's decision `claim`, and its `closed` message created; the ruling."""
    [opened] = threads(store, clock.now)
    deliver(store, transport, clock.now)
    assert stored(store, opened.id).state is MessageState.SENT
    r = ruling(store, claim)
    store.close_dispute(dispute.id, closed_at=clock.tick(hours=1), ruling_id=r.core.id, actor="t")
    [closed] = threads(store, clock.now)
    assert closed.event == "closed"
    return r


def closed_of(store: Store, dispute: Dispute) -> OutboxMessage:
    [closed] = [m for m in store.list_messages(dispute_id=dispute.id) if m.event == "closed"]
    return closed


def test_a_ruling_the_thread_cannot_take_goes_to_each_participant(
    store: MemoryStore, dispute: Dispute, clock: FakeClock
) -> None:
    transport = FakeTransport()
    r = ruled_thread(store, dispute, transport, clock)
    transport.failures.append(RecipientUnreachable("slack:no_address"))
    assert deliver(store, transport, clock.tick(minutes=1)).failed  # the closed message
    made = threads(store, clock.tick(minutes=1))
    assert sorted(m.recipients[0] for m in made) == ["p1", "p3"]
    assert all(len(m.recipients) == 1 for m in made)
    assert all(
        (m.event, m.conversation, m.kind) == ("ruled", None, MessageKind.DISPUTE_THREAD)
        for m in made
    )
    assert all(m.dispute_id == dispute.id and m.not_before == clock.now for m in made)
    deliver(store, transport, clock.tick(minutes=1))
    ruled = transport.sent[-2:]
    assert sorted(s.recipients[0] for s in ruled) == ["p1", "p3"]
    assert all(
        s.conversation is None and s.rendered.title == f"Dispute {dispute.id} is ruled"
        for s in ruled
    )
    assert all(s.rendered.lines == [f"Ruling {r.core.id}: {r.core.claim}"] for s in ruled)
    assert all(stored(store, m.id).state is MessageState.SENT for m in made)
    assert all(stored(store, m.id).included == [r.core.id] for m in made)
    # the old thread is left as it is, not retired
    [opened] = [m for m in store.list_messages(dispute_id=dispute.id) if m.event == "opened"]
    assert opened.state is MessageState.SENT
    assert threads(store, clock.tick(minutes=1)) == []  # once: no second ruled message


def test_a_member_who_leaves_after_the_ruling_failed_still_gets_it_resent(
    store: MemoryStore, dispute: Dispute, clock: FakeClock
) -> None:
    # Ruling T4-1: the members change after the closed message failed unreachable. The
    # thread is retired, then the ruling goes to each current participant alone, once.
    transport = FakeTransport()
    r = ruled_thread(store, dispute, transport, clock)
    transport.failures.append(RecipientUnreachable("slack:no_address"))
    assert deliver(store, transport, clock.tick(minutes=1)).failed  # the closed message
    set_teams(store, "p3", [])
    [opened] = [m for m in store.list_messages(dispute_id=dispute.id) if m.event == "opened"]

    made = threads(store, clock.tick(minutes=1))

    assert stored(store, opened.id).state is MessageState.RECALL
    assert [(m.event, m.recipients, m.conversation) for m in made] == [("ruled", ["p1"], None)]
    deliver(store, transport, clock.tick(minutes=1))
    sent = transport.sent[-1]
    assert (sent.recipients, sent.rendered.lines) == (
        ["p1"],
        [f"Ruling {r.core.id}: {r.core.claim}"],
    )
    assert threads(store, clock.tick(minutes=1)) == []  # once
    assert threads(store, clock.tick(hours=48)) == []


def test_a_ruling_is_resent_once_whatever_happens_to_its_messages(
    store: MemoryStore, dispute: Dispute, clock: FakeClock
) -> None:
    transport = FakeTransport()
    ruled_thread(store, dispute, transport, clock)
    transport.failures.append(RecipientUnreachable("slack:conversation_changed"))
    deliver(store, transport, clock.tick(minutes=1))
    made = threads(store, clock.tick(minutes=1))
    assert len(made) == 2
    transport.failures += [RecipientUnreachable("slack:no_address")] * 2
    report = deliver(store, transport, clock.tick(minutes=1))
    assert sorted(report.failed) == sorted(m.id for m in made)
    assert threads(store, clock.tick(minutes=1)) == []
    assert threads(store, clock.tick(hours=48)) == []


def test_a_ruling_that_only_failed_for_now_is_not_resent(
    store: MemoryStore, dispute: Dispute, clock: FakeClock
) -> None:
    transport = FakeTransport()
    ruled_thread(store, dispute, transport, clock)
    closed = closed_of(store, dispute)
    transport.failures.append(TransportError("slack:ratelimited"))
    report = deliver(store, transport, clock.tick(minutes=1))
    assert report.retried == [closed.id]
    after = stored(store, closed.id)
    assert (after.state, after.error) == (MessageState.PENDING, "TransportError:slack:ratelimited")
    assert threads(store, clock.tick(minutes=1)) == []


@pytest.mark.parametrize("error", ["TransportError:slack:missing_scope", "MaxAttempts", None])
def test_a_closed_message_failed_for_another_reason_is_not_resent(
    store: MemoryStore, dispute: Dispute, clock: FakeClock, error: str | None
) -> None:
    transport = FakeTransport()
    ruled_thread(store, dispute, transport, clock)
    closed = closed_of(store, dispute)
    store.put_message(closed.replace(state=MessageState.FAILED, error=error), actor="t")
    assert threads(store, clock.tick(minutes=1)) == []


@pytest.mark.parametrize("case", ["left", "flagged", "retracted"])
def test_a_ruled_message_goes_only_to_a_reader_of_the_ruling(
    store: MemoryStore, dispute: Dispute, clock: FakeClock, context: IngestContext, case: str
) -> None:
    transport = FakeTransport()
    r = ruled_thread(store, dispute, transport, clock)
    transport.failures.append(RecipientUnreachable("slack:no_address"))
    deliver(store, transport, clock.tick(minutes=1))
    made = threads(store, clock.tick(minutes=1))
    by_recipient = {m.recipients[0]: m for m in made}
    assert sorted(by_recipient) == ["p1", "p3"]
    count = len(transport.sent)

    if case == "left":
        set_teams(store, "p3", [])
        report = deliver(store, transport, clock.tick(minutes=1))
        assert report.cancelled == [by_recipient["p3"].id]
        assert report.sent == [by_recipient["p1"].id]
        assert stored(store, by_recipient["p3"].id).state is MessageState.CANCELLED
        [sent] = transport.sent[count:]
        assert sent.recipients == ["p1"]
        assert sent.rendered.lines == [f"Ruling {r.core.id}: {r.core.claim}"]
    elif case == "flagged":
        store.update_state(r.core.id, flags=["injection_suspect"], actor="t")
        report = deliver(store, transport, clock.tick(minutes=1))
        assert sorted(report.sent) == sorted(m.id for m in made)
        sent_lines = [s.rendered.lines for s in transport.sent[count:]]
        assert sent_lines == [[f"Ruling {r.core.id}: flagged; its text is not sent."]] * 2
        assert all(stored(store, m.id).included == [] for m in made)
    else:
        retract(store, r.core.id, person_id="p1", context=context, actor="p1")
        report = deliver(store, transport, clock.tick(minutes=1))
        assert sorted(report.cancelled) == sorted(m.id for m in made)
        assert transport.sent[count:] == []
    # whatever became of them, no second ruled message is made
    assert not any(m.event == "ruled" for m in threads(store, clock.tick(minutes=1)))


def test_a_ruled_message_of_an_open_dispute_or_to_a_stranger_is_not_sent(
    store: MemoryStore, dispute: Dispute, clock: FakeClock
) -> None:
    transport = FakeTransport()
    threads(store, T0)
    deliver(store, transport, T0)
    for recipient in ("p1", "p2"):
        store.put_message(
            OutboxMessage.build(
                id=new_item_id(),
                kind=MessageKind.DISPUTE_THREAD,
                recipients=[recipient],
                dispute_id=dispute.id,
                event="ruled",
                created_at=T0,
                not_before=T0,
            ),
            actor="t",
        )
    report = deliver(store, transport, T0)  # p1's: the dispute is open; p2's: no participant
    assert len(report.cancelled) == 2
    assert len(transport.sent) == 1


def test_a_ruled_message_goes_to_one_person() -> None:
    with pytest.raises(StoreError):
        OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.DISPUTE_THREAD,
            recipients=["p1", "p3"],
            dispute_id=new_item_id(),
            event="ruled",
            created_at=T0,
            not_before=T0,
        )


def test_a_single_member_thread_is_resent_once(
    store: MemoryStore, clock: FakeClock, context: IngestContext
) -> None:
    a = inserted(store, "Deploys happen on Wednesday.")
    b = inserted(store, "Deploys happen on Monday.", author=LINKED_BOB)
    dispute = open_or_join(store, a, b, context=context, actor="t")
    transport = FakeTransport()
    r = ruled_thread(store, dispute, transport, clock)
    closed = closed_of(store, dispute)
    assert (closed.recipients, closed.conversation) == (["p1"], None)
    transport.failures.append(RecipientUnreachable("slack:no_address"))
    assert deliver(store, transport, clock.tick(minutes=1)).failed == [closed.id]

    [resent] = threads(store, clock.tick(minutes=1))
    assert (resent.event, resent.recipients, resent.conversation) == ("ruled", ["p1"], None)
    assert threads(store, clock.tick(minutes=1)) == []
    deliver(store, transport, clock.now)
    last = transport.sent[-1]
    assert (last.key, last.recipients, last.conversation) == (resent.id, ["p1"], None)
    assert last.rendered.lines == [f"Ruling {r.core.id}: {r.core.claim}"]
