"""The chain: transports tried in the configured order, the next only for a recipient the one
before cannot reach; every ref and conversation prefixed with its transport's name, and that
prefix stripped again before the transport itself sees a delete or a reply."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from hivewise_core.config import EmailConfig
from hivewise_core.disputes import open_or_join
from hivewise_core.errors import RecipientUnreachable, TransportError
from hivewise_core.ingest_context import recall_for_item
from hivewise_core.memory_store import MemoryStore
from hivewise_core.notifier import (
    Delivery,
    Rendered,
    enqueue_dispute_threads,
    enqueue_notices,
    recall_due,
)
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.records import Dispute, MessageState, NoticeKind, OutboxMessage
from hivewise_core.schema import Author, Item, Status, new_item_id
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, FakeClock, make_item
from hivewise_core.testing.questions import make_question, question_context
from hivewise_core.testing.slack import FakeSlack
from hivewise_core.testing.sources import addressed, graph_of, notify, team_store
from hivewise_core.testing.transport import FakeTransport, deliver
from hivewise_server.testing import FakeSmtp
from hivewise_server.transports.chain import ChainTransport
from hivewise_server.transports.email import EmailTransport
from hivewise_server.transports.slack import SlackTransport

K, K2, K3 = new_item_id(), new_item_id(), new_item_id()
NOTE = Rendered(title="A question for you", lines=["Question 01J: Which branch deploys?"])
CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
DOMAIN = "kb.example.test"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    return team_store(clock)


@pytest.fixture
def first() -> FakeTransport:
    transport = FakeTransport()
    transport.name = "slack"
    return transport


@pytest.fixture
def second() -> FakeTransport:
    transport = FakeTransport()
    transport.name = "email"
    return transport


@pytest.fixture
def chain(first: FakeTransport, second: FakeTransport) -> ChainTransport:
    return ChainTransport([first, second])


@pytest.fixture
def fake() -> FakeSlack:
    fake = FakeSlack()
    fake.add_user("U1", "Alice Example")
    fake.add_user("U3", "Carol Example")
    return fake


def inserted(store: Store, claim: str, **overrides: Any) -> Item:
    item = make_item(claim=claim, **overrides)
    store.insert([item], actor="seed")
    return item


def disputed(store: MemoryStore, clock: FakeClock) -> Dispute:
    """A dispute between alice's fact and carol's, alice the topic's owner, opened as
    core/tests/test_dispute_threads.py's `dispute` fixture opens it."""
    a = inserted(store, "Deploys happen on Tuesday.")
    c = inserted(store, "Deploys happen on Friday.", author=CAROL)
    owners = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p1"])])
    context = question_context(clock, graph=graph_of(store), owners=owners)
    return open_or_join(store, a, c, context=context, actor="t")


def thread_messages(store: Store, dispute: Dispute, event: str) -> list[OutboxMessage]:
    return [m for m in store.list_messages(dispute_id=dispute.id) if m.event == event]


def open_and_close(store: MemoryStore, clock: FakeClock, chain: ChainTransport) -> Dispute:
    """A dispute's thread opened and delivered at T0, then closed and its closing message
    delivered an hour later, through `chain`."""
    dispute = disputed(store, clock)
    enqueue_dispute_threads(store, graph=graph_of(store), now=T0, actor="t")
    deliver(store, chain, T0)
    later = T0 + timedelta(hours=1)
    store.close_dispute(dispute.id, closed_at=later, ruling_id=None, actor="t")
    enqueue_dispute_threads(store, graph=graph_of(store), now=later, actor="t")
    deliver(store, chain, later)
    return dispute


def test_the_next_transport_is_tried_only_for_an_unreachable_recipient(
    chain: ChainTransport, first: FakeTransport, second: FakeTransport
) -> None:
    assert chain.name == "chain"
    assert chain.send(["p1"], NOTE, key=K) == Delivery(ref="slack:fake-1", conversation=None)
    assert second.sent == []

    first.failures = [RecipientUnreachable("x")]
    assert chain.send(["p1"], NOTE, key=K2) == Delivery(ref="email:fake-1", conversation=None)

    # The message may have arrived: no other transport is tried.
    first.failures = [TransportError("x")]
    with pytest.raises(TransportError) as info:
        chain.send(["p1"], NOTE, key=K3)
    assert not isinstance(info.value, RecipientUnreachable)
    assert len(second.sent) == 1

    first.failures = [RecipientUnreachable("x")]
    second.failures = [RecipientUnreachable("y")]
    with pytest.raises(RecipientUnreachable, match="y"):
        chain.send(["p1"], NOTE, key=new_item_id())


def test_a_conversation_stays_with_its_transport(
    chain: ChainTransport, first: FakeTransport, second: FakeTransport
) -> None:
    opened = chain.send(["p1", "p3"], NOTE, key=K)
    assert opened == Delivery(ref="slack:fake-1", conversation="slack:conv-1")

    # A ruling never moves to another transport.
    first.failures = [RecipientUnreachable("x")]
    with pytest.raises(RecipientUnreachable):
        chain.send(["p1", "p3"], NOTE, key=K2, conversation=opened.conversation)
    assert second.sent == []

    # The transport is handed its own conversation, its prefix stripped.
    reply = chain.send(["p1", "p3"], NOTE, key=K2, conversation=opened.conversation)
    assert first.sent[-1].conversation == "conv-1"
    assert reply == Delivery(ref="slack:fake-2", conversation="slack:conv-1")

    # A conversation naming no configured transport reaches none.
    for conversation in ("sms:x", "nocolon", ":x"):
        with pytest.raises(TransportError, match="chain:unknown_transport") as info:
            chain.send(["p1", "p3"], NOTE, key=K3, conversation=conversation)
        assert not isinstance(info.value, RecipientUnreachable)
    assert (len(first.sent), len(second.sent)) == (2, 0)


def test_a_conversation_of_a_transport_no_longer_configured_reaches_no_other(
    second: FakeTransport,
) -> None:
    only_email = ChainTransport([second])
    with pytest.raises(TransportError, match="chain:unknown_transport"):
        only_email.send(["p1", "p3"], NOTE, key=K, conversation="slack:conv-1")
    assert second.sent == []
    assert only_email.delete("slack:fake-1") is False


def test_delete_goes_to_the_transport_that_sent(
    chain: ChainTransport, first: FakeTransport, second: FakeTransport
) -> None:
    assert chain.delete("slack:fake-1") is True
    assert first.deleted == ["fake-1"]
    assert chain.delete("email:fake-9") is True
    assert second.deleted == ["fake-9"]
    # Only the first colon splits: a Slack ref is `<channel>:<ts>`.
    assert chain.delete("slack:D1:1800000000.000001") is True
    assert first.deleted == ["fake-1", "D1:1800000000.000001"]
    assert chain.delete("sms:1") is False
    assert chain.delete("nocolon") is False
    assert (first.deleted, second.deleted) == (["fake-1", "D1:1800000000.000001"], ["fake-9"])

    with pytest.raises(ValueError):
        ChainTransport([])
    with pytest.raises(ValueError):
        ChainTransport([first, first])


def test_a_dispute_thread_runs_in_one_slack_conversation_through_the_outbox(
    store: MemoryStore, clock: FakeClock, fake: FakeSlack
) -> None:
    addressed(store, "p1", slack="U1")
    addressed(store, "p3", slack="U3")
    chain = ChainTransport([SlackTransport(fake.client(), store)])

    dispute = open_and_close(store, clock, chain)

    [opened] = thread_messages(store, dispute, "opened")
    assert opened.state is MessageState.SENT
    channel = fake.posted[0].channel
    assert channel.startswith("G")
    assert opened.conversation == "slack:" + channel
    assert opened.transport_ref == f"slack:{channel}:{fake.posted[0].ts}"
    [closed] = thread_messages(store, dispute, "closed")
    assert closed.state is MessageState.SENT
    assert closed.conversation == opened.conversation
    assert [p.channel for p in fake.posted] == [channel, channel]
    opens = [form for method, form in fake.calls if method == "conversations.open"]
    assert opens == [{"users": "U1,U3"}, {"users": "U1,U3"}]


def test_a_dispute_thread_falls_to_email_and_its_ruling_replies_in_that_thread(
    store: MemoryStore, clock: FakeClock, fake: FakeSlack
) -> None:
    # No Slack id linked: Slack cannot reach them, email can.
    addressed(store, "p1", email="alice@example.test")
    addressed(store, "p3", email="carol@example.test")
    smtp = FakeSmtp()
    config = EmailConfig(host="smtp.example.test", sender="kb@example.test")
    email = EmailTransport(config, store, domain=DOMAIN, connect=smtp.connect, clock=clock)
    chain = ChainTransport([SlackTransport(fake.client(), store), email])

    dispute = open_and_close(store, clock, chain)

    assert fake.calls == [] and fake.posted == []
    [opened] = thread_messages(store, dispute, "opened")
    [closed] = thread_messages(store, dispute, "closed")
    assert (opened.state, closed.state) == (MessageState.SENT, MessageState.SENT)
    first_id = str(smtp.sent[0][2]["Message-ID"])
    assert first_id == f"<{opened.id}@{DOMAIN}>"
    assert opened.transport_ref == opened.conversation == "email:" + first_id
    assert closed.conversation == opened.conversation
    assert closed.transport_ref == f"email:<{closed.id}@{DOMAIN}>"
    reply = smtp.sent[1][2]
    assert reply["In-Reply-To"] == first_id == reply["References"]


def test_a_recall_deletes_the_slack_message_through_the_chain(
    store: MemoryStore, fake: FakeSlack
) -> None:
    addressed(store, "p1", slack="U1")
    chain = ChainTransport([SlackTransport(fake.client(), store)])
    question = make_question("Which branch deploys on Fridays?", asker=CAROL, status=Status.ACTIVE)
    store.insert([question], actor="seed")
    notice = notify(store, question, NoticeKind.QUESTION_ASSIGNED, "p1")
    enqueue_notices(store, now=T0, actor="t")
    deliver(store, chain, T0)
    [message] = store.list_messages(notice_id=notice.id)
    [posted] = fake.posted
    assert message.state is MessageState.SENT
    assert message.transport_ref == f"slack:{posted.channel}:{posted.ts}"

    with store.batch():
        recall_for_item(store, question.core.id, now=T0, actor="t")
    recall_due(store, chain, now=T0, actor="t")

    recalled = store.get_message(message.id)
    assert recalled is not None
    assert recalled.state is MessageState.DELETED
    assert fake.deleted == [(posted.channel, posted.ts)]
