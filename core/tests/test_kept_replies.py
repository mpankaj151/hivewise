"""A Slack reply the app kept is recalled when an item it cited is withdrawn (ruling R2-2).

Each kept reply already has ids-only audit rows, one per shown citation, with `related_id`
`<channel>:<ts>`. A withdrawal (forget, retract, hold or decline) turns each into one
`APP_REPLY` outbox row in `RECALL`, which the worker's `recall_due` deletes through the
transport, or lists as undeletable. An ephemeral reply, which Slack keeps for no one, writes
none. A reply recorded after the withdrawal committed is recalled by
`recall_withdrawn_citations`, which `record_answer` calls after its rows.

Every row a withdrawal retires records the scopes of what it names and of what it is about
(`named_scopes`, rulings R3-1 and R4-1), while they are still known; None when one is not.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest

from hivewise_core.errors import TransportError
from hivewise_core.ingest_context import (
    SLACK_ANSWER,
    SLACK_DISPUTED,
    SLACK_FLAGGED,
    SLACK_SHOWN,
    IngestContext,
    audit,
    recall_kept_replies,
    recall_withdrawn_citations,
    retire_message,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.notifier import recall_due
from hivewise_core.records import KeyRecord, MessageKind, MessageState, OutboxMessage
from hivewise_core.schema import Author, Item, Scope, new_item_id
from hivewise_core.store import Store
from hivewise_core.testing.factories import (
    BOB,
    SOLO,
    TEAM_PERSONS,
    FakeClock,
    make_dispute,
    make_item,
    make_key,
)
from hivewise_core.testing.questions import question_context
from hivewise_core.testing.sources import graph_of, opted_in
from hivewise_core.testing.transport import FakeTransport
from hivewise_core.withdrawal import compromise_key, decline, forget_item, retract

THREAD = "C0PLATFORM:1700000000.000100"
DIRECT = "D0ALICE:1700000001.000200"
ACME = Scope(kind="org", id="acme")
ALICES_OWN = Scope(kind="person", id="p1")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> Iterator[Store]:
    memory = MemoryStore(FakeEmbedder(dimension=64), clock=clock)
    for person in TEAM_PERSONS:
        memory.put_person(person, actor="seed")
    yield memory


@pytest.fixture
def context(store: Store, clock: FakeClock) -> IngestContext:
    return question_context(clock, graph=graph_of(store))


def kept(
    store: Store,
    claim: str,
    *,
    key: KeyRecord | None = None,
    author: Author | None = None,
    scope: Scope | None = None,
) -> Item:
    """An item already kept, ALICE's in team:platform unless told otherwise, signed by `key`
    when given (a stored key, so a compromise of it holds the item); as read back."""
    core: dict[str, object] = {"claim": claim}
    if author is not None:
        core["author"] = author
    if scope is not None:
        core["scope"] = scope
    item = make_item(**core)
    if key is not None:
        item = item.replace(signer_key_id=key.key_id)
    store.insert([item], actor="ingest")
    got = store.get(item.core.id, SOLO)
    assert got is not None
    return got


def cited(
    store: Store,
    item: Item,
    post: str | None,
    actor: str = "p1",
    action: str = SLACK_ANSWER,
    *,
    clock: FakeClock,
) -> None:
    """One audit row as `record_answer` writes it for a citation a reply showed."""
    audit(store, action=action, item_id=item.core.id, actor=actor, related_id=post, now=clock.now)


def cited_id(store: Store, item_id: str, post: str, clock: FakeClock) -> None:
    """A reply's row for an id with no row and no merged entry: a ghost."""
    audit(store, action=SLACK_ANSWER, item_id=item_id, actor="p1", related_id=post, now=clock.now)


def forget(store: Store, item: Item, context: IngestContext, person_id: str = "p1") -> None:
    forget_item(
        store,
        item.core.id,
        person_id=person_id,
        everyone=False,
        context=context,
        actor=person_id,
    )


def stored_key(store: Store) -> KeyRecord:
    key = make_key("p1")
    store.put_key(key, actor="t")
    return key


def hold(store: Store, key: KeyRecord, clock: FakeClock, context: IngestContext) -> None:
    """Compromise the key from a second before now: every item it signed since is held."""
    compromise_key(
        store,
        key.key_id,
        compromised_since=clock.now - timedelta(seconds=1),
        reason=None,
        person_id="p1",
        context=context,
        actor="p1",
    )


def app_replies(store: Store) -> list[OutboxMessage]:
    return store.list_messages(kind=MessageKind.APP_REPLY)


def sent_notice(clock: FakeClock, *, item_id: str | None, included: list[str]) -> OutboxMessage:
    return OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.NOTICE,
        recipients=["p1"],
        notice_id=new_item_id(),
        item_id=item_id,
        included=included,
        state=MessageState.SENT,
        created_at=clock.now,
        not_before=clock.now,
        attempts=1,
        sent_at=clock.now,
        transport_ref="fake-1",
    )


def test_a_withdrawal_recalls_each_kept_reply_once(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:
    item = kept(store, "Deploys happen on Tuesday.")
    cited(store, item, THREAD, clock=clock)
    cited(store, item, THREAD, action=SLACK_DISPUTED, clock=clock)  # the same reply
    cited(store, item, DIRECT, action=SLACK_FLAGGED, clock=clock)
    cited(store, item, None, clock=clock)  # an ephemeral reply: no message
    retract(store, item.core.id, person_id="p1", context=context, actor="p1")
    rows = store.list_messages(names_item=item.core.id, kind=MessageKind.APP_REPLY)
    assert [(m.state, m.transport_ref, m.recipients, m.sent_at, m.attempts) for m in rows] == [
        (MessageState.RECALL, f"slack:{THREAD}", ["p1"], None, 0),
        (MessageState.RECALL, f"slack:{DIRECT}", ["p1"], None, 0),
    ]
    assert recall_kept_replies(store, item.core.id, now=clock.now, actor="t") == 0  # idempotent


@pytest.mark.parametrize("outcome", ["deleted", "undeletable", "retried"])
def test_recall_due_deletes_a_kept_reply_or_lists_it(
    store: Store, clock: FakeClock, context: IngestContext, outcome: str
) -> None:
    item = kept(store, "Deploys happen on Tuesday.")
    cited(store, item, THREAD, actor="p3", clock=clock)
    forget(store, item, context)
    transport = FakeTransport()
    if outcome == "undeletable":
        transport.undeletable = True
    elif outcome == "retried":
        transport.delete_failures = [TransportError("slack:ratelimited")]
    recall_due(store, transport, now=clock.now, actor="worker")
    [row] = app_replies(store)
    if outcome == "deleted":
        assert transport.deleted == [f"slack:{THREAD}"]
        assert (row.state, row.error) == (MessageState.DELETED, None)
    elif outcome == "undeletable":
        assert transport.deleted == []
        assert (row.state, row.error) == (MessageState.UNDELETABLE, None)
    else:
        assert transport.deleted == []
        assert (row.state, row.error) == (MessageState.RECALL, "TransportError:slack:ratelimited")
    assert (row.recipients, row.transport_ref) == (["p3"], f"slack:{THREAD}")


def test_a_recall_records_the_scopes_of_what_each_message_names(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:  # ruling R3-1
    item = kept(store, "Deploys happen on Tuesday.")
    org = kept(store, "Acme deploys need a change ticket.", scope=ACME)
    cited(store, item, THREAD, clock=clock)
    both = sent_notice(clock, item_id=item.core.id, included=[item.core.id, org.core.id])
    ghost = sent_notice(clock, item_id=None, included=[item.core.id, new_item_id()])
    store.put_message(both, actor="t")
    store.put_message(ghost, actor="t")
    forget(store, item, context)
    recalled = store.get_message(both.id)
    unknown = store.get_message(ghost.id)
    [reply] = app_replies(store)
    assert recalled is not None and unknown is not None
    assert (recalled.state, unknown.state) == (MessageState.RECALL, MessageState.RECALL)
    assert recalled.named_scopes == ["org:acme", "team:platform"]
    assert reply.named_scopes == ["team:platform"]
    assert unknown.named_scopes is None  # a scope not known fails closed
    transport = FakeTransport()
    transport.undeletable = True
    recall_due(store, transport, now=clock.now, actor="worker")
    after = {m.id: m for m in store.list_messages(states={MessageState.UNDELETABLE})}
    assert set(after) == {both.id, ghost.id, reply.id}
    assert after[both.id].named_scopes == ["org:acme", "team:platform"]
    assert after[reply.id].named_scopes == ["team:platform"]
    assert after[ghost.id].named_scopes is None


def test_a_retired_message_records_the_scope_of_what_it_is_about(
    store: Store, clock: FakeClock
) -> None:  # ruling R4-1
    dispute = make_dispute(scope="team:platform")
    store.open_dispute(dispute, actor="t")
    opted_in(store)  # the standing source, "standup", in team:platform

    def sent(**fields: object) -> OutboxMessage:
        message = OutboxMessage.build(
            id=new_item_id(),
            state=MessageState.SENT,
            created_at=clock.now,
            not_before=clock.now,
            attempts=1,
            sent_at=clock.now,
            transport_ref="fake-1",
            **fields,
        )
        store.put_message(message, actor="t")
        return message

    thread = MessageKind.DISPUTE_THREAD
    queue = MessageKind.REVIEW_QUEUE
    expected = [
        (
            sent(kind=thread, recipients=["p3"], dispute_id=dispute.id, event="ruled"),
            ["team:platform"],
        ),
        (
            sent(kind=thread, recipients=["p1", "p3"], dispute_id=dispute.id, event="opened"),
            ["team:platform"],
        ),
        (sent(kind=queue, recipients=["p1"], source="standup"), ["team:platform"]),
        (sent(kind=thread, recipients=["p1"], dispute_id=new_item_id(), event="ruled"), None),
        (sent(kind=queue, recipients=["p1"], source="nowhere"), None),
        # A co-contributor notice's message: it names no item and no scoped record.
        (sent(kind=MessageKind.NOTICE, recipients=["p1"], notice_id=new_item_id()), []),
    ]
    with store.batch():
        for message, _ in expected:
            assert retire_message(store, message, now=clock.now, actor="t") is MessageState.RECALL
    written = {m.id: m.named_scopes for m in store.list_messages(states={MessageState.RECALL})}
    assert [written[message.id] for message, _ in expected] == [want for _, want in expected]


def test_a_kept_reply_records_the_scopes_of_every_item_it_cited(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:  # rulings R3-1, R4-1
    item = kept(store, "Deploys happen on Tuesday.")
    mine = kept(store, "Alice deploys from the release branch.", scope=ALICES_OWN)
    cited(store, item, DIRECT, clock=clock)
    cited(store, mine, DIRECT, clock=clock)
    forget(store, item, context)
    [row] = app_replies(store)
    assert row.included == [item.core.id, mine.core.id]
    assert row.named_scopes == ["person:p1", "team:platform"]
    forget(store, mine, context)
    assert [m.id for m in app_replies(store)] == [row.id]  # no second row
    other = kept(store, "Deploys need two approvals.")
    cited(store, other, THREAD, clock=clock)
    cited_id(store, new_item_id(), THREAD, clock)  # no row and no merged entry
    forget(store, other, context)
    [second] = [m for m in app_replies(store) if m.id != row.id]
    assert second.transport_ref == f"slack:{THREAD}"
    assert second.named_scopes is None


def test_an_item_no_reply_cited_writes_no_row(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:
    item = kept(store, "Deploys happen on Tuesday.")
    other = kept(store, "Deploys need two approvals.")
    cited(store, other, THREAD, clock=clock)
    forget(store, item, context)
    assert app_replies(store) == []
    assert recall_kept_replies(store, item.core.id, now=clock.now, actor="t") == 0


def test_a_reply_to_an_erased_asker_is_still_recalled(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:  # ruling R10-1
    bobs = kept(store, "Budgets close on Friday.", author=BOB, scope=ACME)
    cited(store, bobs, "D0ALICE:1700000002.000300", clock=clock)  # asked by p1
    store.delete_person("p1", actor="t")
    forget(store, bobs, context, person_id="p2")
    [row] = app_replies(store)
    assert (row.state, row.recipients, row.transport_ref) == (
        MessageState.RECALL,
        ["p1"],
        "slack:D0ALICE:1700000002.000300",
    )
    assert store.get(bobs.core.id, SOLO) is None


def test_a_hold_and_a_decline_recall_them_too(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:
    key = stored_key(store)
    item = kept(store, "Deploys happen on Tuesday.", key=key)
    cited(store, item, THREAD, clock=clock)
    hold(store, key, clock, context)
    [held] = app_replies(store)
    assert (held.state, held.transport_ref) == (MessageState.RECALL, f"slack:{THREAD}")
    # A reply that showed the held item with no answer, recorded after the hold.
    cited(store, item, DIRECT, actor="p3", action=SLACK_SHOWN, clock=clock)
    decline(store, item.core.id, person_id="p1", context=context, actor="p1")
    rows = app_replies(store)
    assert [(m.transport_ref, m.recipients) for m in rows] == [
        (f"slack:{THREAD}", ["p1"]),
        (f"slack:{DIRECT}", ["p3"]),
    ]
    assert rows[1].named_scopes == ["team:platform"]


@pytest.mark.parametrize("withdraw", ["forget", "retract", "compromise_key"])
def test_a_reply_recorded_after_the_withdrawal_is_recalled(
    store: Store, clock: FakeClock, context: IngestContext, withdraw: str
) -> None:
    # Ruling PF-2: a compromise holds only what a stored key signed, so the item is signed.
    key = stored_key(store)
    item = kept(store, "Deploys happen on Tuesday.", key=key)
    if withdraw == "forget":
        forget(store, item, context)
    elif withdraw == "retract":
        retract(store, item.core.id, person_id="p1", context=context, actor="p1")
    else:
        hold(store, key, clock, context)
    # Only then the reply's audit row, as record_answer writes it after the withdrawal.
    cited(store, item, THREAD, clock=clock)
    cited_scopes = {item.core.id: "team:platform"}
    assert recall_withdrawn_citations(store, cited_scopes, now=clock.now, actor="t") == 1
    [row] = store.list_messages(names_item=item.core.id, kind=MessageKind.APP_REPLY)
    assert (row.state, row.transport_ref, row.named_scopes) == (
        MessageState.RECALL,
        f"slack:{THREAD}",
        ["team:platform"],
    )
    assert recall_withdrawn_citations(store, cited_scopes, now=clock.now, actor="t") == 0


def test_a_withdrawal_between_a_replys_rows_is_widened_to_all_it_cited(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:  # ruling R3-1
    first = kept(store, "Deploys happen on Tuesday.")  # team:platform
    second = kept(store, "Acme deploys need a change ticket.", scope=ACME)
    cited(store, first, THREAD, clock=clock)  # record_answer's first row
    forget(store, first, context)  # commits before the second row
    [row] = app_replies(store)
    assert (row.included, row.named_scopes) == ([first.core.id], ["team:platform"])
    cited(store, second, THREAD, clock=clock)  # the second row
    shown = {first.core.id: "team:platform", second.core.id: "org:acme"}
    assert recall_withdrawn_citations(store, shown, now=clock.now, actor="t", post=THREAD) == 0
    [widened] = app_replies(store)
    assert widened.id == row.id and widened.state is MessageState.RECALL
    assert widened.included == [first.core.id, second.core.id]
    assert widened.named_scopes == ["org:acme", "team:platform"]
    forget(store, second, context)  # the "already holds" check now finds it
    assert [m.id for m in app_replies(store)] == [row.id]
    # A citation whose scope cannot be resolved makes the widened row fail closed.
    other = kept(store, "Deploys need two approvals.")
    cited(store, other, DIRECT, clock=clock)
    forget(store, other, context)
    cited_id(store, new_item_id(), DIRECT, clock)
    recall_withdrawn_citations(
        store, {other.core.id: "team:platform"}, now=clock.now, actor="t", post=DIRECT
    )
    [ghostly] = [m for m in app_replies(store) if m.transport_ref == f"slack:{DIRECT}"]
    assert len(ghostly.included) == 2 and ghostly.named_scopes is None


def test_a_reply_citing_only_live_items_recalls_nothing(
    store: Store, clock: FakeClock, context: IngestContext
) -> None:
    item = kept(store, "Deploys happen on Tuesday.")
    cited(store, item, THREAD, clock=clock)
    assert (
        recall_withdrawn_citations(store, {item.core.id: "team:platform"}, now=clock.now, actor="t")
        == 0
    )
    assert app_replies(store) == []
