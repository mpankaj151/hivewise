"""The Slack transport: direct messages and group conversations to linked people only, text
that is literal in Slack, the two errors, deleting, buttons, and the outbox through it."""

from __future__ import annotations

import json

import httpx
import pytest

from hivewise_core.errors import RecipientUnreachable, TransportError
from hivewise_core.ingest_context import recall_for_item
from hivewise_core.memory_store import MemoryStore
from hivewise_core.notifier import Action, Delivery, Rendered, enqueue_notices, recall_due
from hivewise_core.records import Identities, MessageState, NoticeKind, Person
from hivewise_core.schema import Author, Status, new_item_id
from hivewise_core.slack import SlackClient
from hivewise_core.testing.factories import T0, FakeClock
from hivewise_core.testing.questions import make_question
from hivewise_core.testing.slack import FakeSlack
from hivewise_core.testing.sources import addressed, notify, team_store
from hivewise_core.testing.transport import deliver
from hivewise_server.transports.slack import (
    BUTTONS_PER_BLOCK,
    MAX_RECIPIENTS,
    TEXT_LIMIT,
    SlackTransport,
    action_value,
    read_action,
    slack_message,
    text_section,
)

KEY = new_item_id()
NOTE = Rendered(title="A question for you", lines=["Question 01J: Which branch deploys?"])
CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    store = team_store(clock)
    addressed(store, "p1", slack="U1")
    return store


@pytest.fixture
def fake() -> FakeSlack:
    fake = FakeSlack()
    fake.add_user("U1", "Alice Example")
    fake.add_user("U3", "Carol Example")
    return fake


@pytest.fixture
def client(fake: FakeSlack) -> SlackClient:
    return fake.client()


@pytest.fixture
def transport(client: SlackClient, store: MemoryStore) -> SlackTransport:
    return SlackTransport(client, store)


def refused(error: str) -> httpx.Response:
    """Slack's answer that it did not do what was asked: HTTP 200, `ok` false."""
    return httpx.Response(200, json={"ok": False, "error": error})


def stored_directly(store: MemoryStore, person_id: str, identities: Identities) -> None:
    """The stored person with `identities`, written past `link_slack`."""
    person = store.get_person(person_id)
    assert person is not None
    store.put_person(person.replace(identities=identities), actor="seed")


def test_the_limits_are_slacks() -> None:
    assert (TEXT_LIMIT, MAX_RECIPIENTS, BUTTONS_PER_BLOCK) == (3000, 8, 24)
    assert SlackTransport.name == "slack"


def test_a_notice_is_one_direct_message_to_its_linked_recipient(
    transport: SlackTransport, fake: FakeSlack
) -> None:
    delivery = transport.send(["p1"], NOTE, key=KEY)

    assert [m for m, _ in fake.calls] == ["conversations.open", "chat.postMessage"]
    assert fake.calls[0][1] == {"users": "U1"}
    [posted] = fake.posted
    assert posted.channel.startswith("D")
    assert delivery == Delivery(ref=f"{posted.channel}:{posted.ts}", conversation=None)
    assert posted.params["channel"] == posted.channel
    assert posted.params["text"] == "A question for you\nQuestion 01J: Which branch deploys?"
    assert (
        posted.params["mrkdwn"],
        posted.params["parse"],
        posted.params["unfurl_links"],
        posted.params["unfurl_media"],
    ) == ("false", "none", "false", "false")
    assert "blocks" not in posted.params


def test_item_text_cannot_ping_or_link(transport: SlackTransport, fake: FakeSlack) -> None:
    # Review Focus 1.
    rendered = Rendered(
        title="An item is contested",
        lines=["Item X: <!channel> see <https://evil.test|the wiki> & <@U9> *bold*"],
    )
    transport.send(["p1"], rendered, key=KEY)
    text = fake.posted[0].params["text"]
    active = "<" in text or ">" in text
    assert not active
    assert "&lt;!channel&gt;" in text
    assert "&lt;https://evil.test|the wiki&gt;" in text
    assert " &amp; " in text
    assert "&lt;@U9&gt;" in text

    long = Rendered(title="An item is contested", lines=["x" * 5000])
    transport.send(["p1"], long, key=new_item_id())
    cut = fake.posted[1].params["text"]
    assert len(cut) <= TEXT_LIMIT
    assert cut.endswith("…")


def test_an_unlinked_recipient_is_unreachable_before_any_call(
    transport: SlackTransport, store: MemoryStore, fake: FakeSlack
) -> None:
    # Review Focus 4: a claimed id is no address, however real the user it names.
    stored_directly(store, "p3", Identities(slack_user_id="U3"))
    for recipients in (["p3"], ["p1", "p3"], ["nobody"]):
        with pytest.raises(RecipientUnreachable):
            transport.send(recipients, NOTE, key=KEY)
    assert fake.calls == []

    # A linked value holding two ids is no Slack user id, so no list reaches Slack.
    stored_directly(store, "p2", Identities(slack_user_id="U1,U9", slack_linked_at=T0))
    with pytest.raises(RecipientUnreachable):
        transport.send(["p2"], NOTE, key=KEY)
    assert fake.calls == []

    crowd = [f"x{n}" for n in range(MAX_RECIPIENTS + 1)]
    for n, person_id in enumerate(crowd):
        store.put_person(Person(person_id=person_id, display_name=f"Member {n}"), actor="seed")
        addressed(store, person_id, slack=f"U9{n}")
    with pytest.raises(RecipientUnreachable):
        transport.send(crowd, NOTE, key=KEY)
    with pytest.raises(RecipientUnreachable):
        transport.send([], NOTE, key=KEY)
    assert fake.calls == []


def test_a_thread_is_one_group_conversation_reused_for_its_ruling(
    transport: SlackTransport, store: MemoryStore, fake: FakeSlack
) -> None:
    addressed(store, "p3", slack="U3")
    opened = transport.send(["p1", "p3"], NOTE, key=KEY)

    assert fake.calls[0] == ("conversations.open", {"users": "U1,U3"})
    assert opened.conversation is not None
    assert opened.conversation.startswith("G")

    closed = transport.send(["p1", "p3"], NOTE, key=new_item_id(), conversation=opened.conversation)

    assert [m for m, _ in fake.calls].count("conversations.open") == 2
    assert [form for m, form in fake.calls if m == "conversations.open"] == [{"users": "U1,U3"}] * 2
    assert [p.channel for p in fake.posted] == [opened.conversation] * 2
    assert closed.conversation == opened.conversation
    assert closed.ref == f"{fake.posted[1].channel}:{fake.posted[1].ts}"


def test_a_ruling_never_reaches_a_relinked_id(
    transport: SlackTransport, store: MemoryStore, fake: FakeSlack
) -> None:
    # Review Focus 4: p3's Slack id changed since the thread opened, so the stored
    # conversation holds a Slack user who is no recipient now.
    fake.add_user("U7", "Carol New")
    addressed(store, "p3", slack="U3")
    opened = transport.send(["p1", "p3"], NOTE, key=KEY)
    addressed(store, "p3", slack="U7")
    posted_before = list(fake.posted)

    with pytest.raises(RecipientUnreachable):
        transport.send(["p1", "p3"], NOTE, key=new_item_id(), conversation=opened.conversation)

    assert fake.posted == posted_before
    assert fake.calls[-1] == ("conversations.open", {"users": "U1,U7"})


def test_slack_refusals_map_to_the_two_errors(transport: SlackTransport, fake: FakeSlack) -> None:
    # Review Focus 5: unreachable only when Slack said nothing was posted.
    for error in [
        "user_not_found",
        "user_disabled",
        "user_not_visible",
        "invalid_user_combination",
        "too_many_users",
        "not_enough_users",
    ]:
        fake.fail["conversations.open"] = [refused(error)]
        with pytest.raises(RecipientUnreachable):
            transport.send(["p1"], NOTE, key=KEY)
        assert fake.posted == []
    for error in ["channel_not_found", "is_archived", "not_in_channel"]:
        fake.fail["chat.postMessage"] = [refused(error)]
        with pytest.raises(RecipientUnreachable):
            transport.send(["p1"], NOTE, key=KEY)
    assert fake.posted == []

    errors: list[TransportError] = []
    failures: list[tuple[str, httpx.Response | Exception]] = [
        ("chat.postMessage", httpx.Response(429, headers={"Retry-After": "5"})),
        ("chat.postMessage", refused("internal_error")),
        ("chat.postMessage", refused("invalid_auth")),
        ("chat.postMessage", httpx.ReadTimeout("boom-detail")),
        ("chat.postMessage", httpx.Response(502)),
        ("conversations.open", httpx.Response(429)),
        ("conversations.open", refused("internal_error")),
    ]
    for method, failure in failures:
        fake.fail[method] = [failure]
        with pytest.raises(TransportError) as raised:
            transport.send(["p1"], NOTE, key=KEY)
        assert type(raised.value) is not RecipientUnreachable
        errors.append(raised.value)

    told = any(fake.token in str(e) or "boom-detail" in str(e) for e in errors)
    assert not told
    assert [str(e) for e in errors] == [
        "slack:ratelimited",
        "slack:internal_error",
        "slack:invalid_auth",
        "slack:ReadTimeout",
        "slack:http_502",
        "slack:ratelimited",
        "slack:internal_error",
    ]
    assert fake.posted == []


def test_a_rate_limit_is_a_retry_and_never_waited_out(store: MemoryStore, fake: FakeSlack) -> None:
    # Review Focus 5: no transport waits. The outbox's backoff retries a rate limit.
    slept: list[float] = []
    transport = SlackTransport(fake.client(sleep=slept.append), store)
    for method in ["chat.postMessage", "conversations.open"]:
        fake.fail[method] = [httpx.Response(429, headers={"Retry-After": "5"})]
        with pytest.raises(TransportError) as raised:
            transport.send(["p1"], NOTE, key=KEY)
        assert type(raised.value) is not RecipientUnreachable
        assert str(raised.value) == "slack:ratelimited"
    assert slept == []
    assert [m for m, _ in fake.calls].count("chat.postMessage") == 1
    assert fake.posted == []


def test_a_post_whose_answer_is_unreadable_is_a_retry_not_unreachable(
    transport: SlackTransport, fake: FakeSlack
) -> None:
    # The message may have been posted, so it is never written unreachable.
    fake.fail["chat.postMessage"] = [httpx.Response(200, json={"ok": True, "channel": "D1"})]
    with pytest.raises(TransportError) as raised:
        transport.send(["p1"], NOTE, key=KEY)
    assert type(raised.value) is not RecipientUnreachable

    fake.fail["conversations.open"] = [httpx.Response(200, json={"ok": True, "channel": {}})]
    with pytest.raises(TransportError) as raised:
        transport.send(["p1"], NOTE, key=KEY)
    assert type(raised.value) is not RecipientUnreachable


def test_delete_says_whether_the_message_is_gone(
    transport: SlackTransport, fake: FakeSlack
) -> None:
    delivery = transport.send(["p1"], NOTE, key=KEY)
    [posted] = fake.posted

    assert transport.delete(delivery.ref) is True
    assert fake.deleted == [(posted.channel, posted.ts)]
    assert fake.calls[-1] == ("chat.delete", {"channel": posted.channel, "ts": posted.ts})
    assert transport.delete(delivery.ref) is True  # message_not_found: it is gone

    # A refusal that never passes is undeletable at once, for the erasure report: one call,
    # never retried.
    for error in [
        "cant_delete_message",
        "channel_not_found",
        "invalid_channel_id",
        "compliance_exports_prevent_deletion",
        "is_archived",
    ]:
        fake.fail["chat.delete"] = [refused(error)]
        before = len(fake.calls)
        assert transport.delete(delivery.ref) is False
        assert [m for m, _ in fake.calls[before:]] == ["chat.delete"]

    for failure in [httpx.Response(429), refused("internal_error")]:
        fake.fail["chat.delete"] = [failure]
        with pytest.raises(TransportError) as raised:
            transport.delete(delivery.ref)
        assert type(raised.value) is not RecipientUnreachable

    calls = len(fake.calls)
    for ref in ["nope", ":1800000000.000001", "D1:"]:
        assert transport.delete(ref) is False
    assert len(fake.calls) == calls


def test_buttons_are_built_only_when_enabled() -> None:
    q, a = new_item_id(), new_item_id()
    confirm = Action(kind="confirm_answer", question_id=q, answer_id=a, label="Confirm")
    reject = Action(kind="reject_answer", question_id=q, answer_id=a, label="Not an answer")
    rendered = Rendered(
        title="A proposed answer to your question",
        lines=["Proposed answer: deploys run from main."],
        actions=[confirm, reject],
    )

    assert "blocks" not in slack_message(rendered, key=KEY, buttons=False)
    assert "blocks" not in slack_message(NOTE, key=KEY, buttons=True)

    message = slack_message(rendered, key=KEY, buttons=True)
    blocks = json.loads(message["blocks"])
    assert [b["type"] for b in blocks] == ["section", "actions"]
    assert blocks[0]["block_id"] == f"hw:{KEY}:text"
    assert blocks[0] == text_section(f"hw:{KEY}:text", message["text"])
    assert blocks[1]["block_id"] == f"hw:{KEY}:a0"
    elements = blocks[1]["elements"]
    assert [e["action_id"] for e in elements] == ["hw_confirm_answer_0", "hw_reject_answer_1"]
    assert [read_action(e["value"]) for e in elements] == [confirm, reject]
    assert elements[0]["style"] == "primary"
    assert "style" not in elements[1]
    assert elements[0]["text"] == {"type": "plain_text", "text": f"Confirm ({a[-6:]})"}
    assert elements[1]["text"]["text"] == f"Not an answer ({a[-6:]})"
    assert action_value(confirm) == json.dumps(
        {"k": "confirm_answer", "q": q, "a": a}, separators=(",", ":")
    )

    many = rendered.model_copy(update={"actions": [confirm] * 30})
    blocks = json.loads(slack_message(many, key=KEY, buttons=True)["blocks"])
    assert [(b["type"], len(b.get("elements", []))) for b in blocks] == [
        ("section", 0),
        ("actions", 24),
        ("actions", 6),
    ]
    assert [b["block_id"] for b in blocks] == [f"hw:{KEY}:text", f"hw:{KEY}:a0", f"hw:{KEY}:a1"]
    assert blocks[2]["elements"][0]["action_id"] == "hw_confirm_answer_24"

    for value in [
        "",
        "x",
        "[]",
        "null",
        '{"k":"drop_table","q":"Q","a":"A"}',
        '{"k":"confirm_answer","q":"../x","a":"A"}',
        json.dumps({"k": "confirm_answer", "q": q, "a": a.lower()}),
        json.dumps({"k": "confirm_answer", "q": q, "a": a, "x": "1"}),
        json.dumps({"k": "confirm_answer", "q": q}),
        json.dumps({"k": "confirm_answer", "q": 1, "a": a}),
        json.dumps({"k": "confirm_answer", "q": q, "a": a + "\n"}),
        action_value(confirm)[:-1],
    ]:
        assert read_action(value) is None


def test_button_text_is_plain_text() -> None:
    question, answer = new_item_id(), new_item_id()
    rendered = Rendered(
        title="A proposed answer to your question",
        lines=["Answer 01J: *deploy* on _Tuesday_ <!channel> ~now~ `x` & more"],
        actions=[
            Action(kind="confirm_answer", question_id=question, answer_id=answer, label="Confirm")
        ],
    )
    message = slack_message(rendered, key=KEY, buttons=True)
    [section, actions] = json.loads(message["blocks"])
    assert section == text_section(f"hw:{KEY}:text", message["text"])
    assert section["text"]["type"] == "plain_text" and section["text"]["emoji"] is False
    assert "verbatim" not in section["text"]
    assert "&lt;!channel&gt;" in section["text"]["text"] and "&amp;" in section["text"]["text"]
    assert "*deploy*" in section["text"]["text"]  # literal: a plain_text object renders no markup
    assert (message["mrkdwn"], message["parse"]) == ("false", "none")


def test_the_transport_sends_buttons_only_when_enabled(
    client: SlackClient, store: MemoryStore, fake: FakeSlack
) -> None:
    q, a = new_item_id(), new_item_id()
    confirm = Action(kind="confirm_answer", question_id=q, answer_id=a, label="Confirm")
    rendered = Rendered(title="A proposed answer", lines=["Proposed."], actions=[confirm])

    SlackTransport(client, store).send(["p1"], rendered, key=KEY)
    SlackTransport(client, store, buttons=True).send(["p1"], rendered, key=KEY)

    assert "blocks" not in fake.posted[0].params
    assert "blocks" in fake.posted[1].params


def test_the_outbox_delivers_and_recalls_through_slack(
    transport: SlackTransport, store: MemoryStore, fake: FakeSlack
) -> None:
    question = make_question("Which branch deploys on Fridays?", asker=CAROL, status=Status.ACTIVE)
    store.insert([question], actor="seed")
    notice = notify(store, question, NoticeKind.QUESTION_ASSIGNED, "p1")
    enqueue_notices(store, now=T0, actor="t")

    report = deliver(store, transport, T0)

    [message] = store.list_messages(notice_id=notice.id)
    [posted] = fake.posted
    assert report.sent == [message.id]
    assert message.state is MessageState.SENT
    assert message.transport_ref == f"{posted.channel}:{posted.ts}"
    assert "Which branch deploys on Fridays?" in posted.params["text"]

    with store.batch():
        recall_for_item(store, question.core.id, now=T0, actor="t")
    recall_due(store, transport, now=T0, actor="t")

    recalled = store.get_message(message.id)
    assert recalled is not None
    assert recalled.state is MessageState.DELETED
    assert fake.deleted == [(posted.channel, posted.ts)]


def test_a_recipient_who_lost_the_scope_gets_no_slack_message(
    transport: SlackTransport, store: MemoryStore, fake: FakeSlack
) -> None:
    question = make_question("Which branch deploys on Fridays?", asker=CAROL, status=Status.ACTIVE)
    store.insert([question], actor="seed")
    notice = notify(store, question, NoticeKind.QUESTION_ASSIGNED, "p1")
    enqueue_notices(store, now=T0, actor="t")
    alice = store.get_person("p1")
    assert alice is not None
    store.put_person(alice.replace(teams=[]), actor="seed")

    report = deliver(store, transport, T0)

    [message] = store.list_messages(notice_id=notice.id)
    assert fake.calls == []
    assert report.cancelled == [message.id]


def test_no_other_exception_leaves_the_slack_transport(
    transport: SlackTransport, fake: FakeSlack
) -> None:
    # Ruling T9-4: only RecipientUnreachable and TransportError leave the transport, each
    # carrying no other exception.
    errors: list[TransportError] = []
    for method in ("conversations.open", "chat.postMessage", "chat.delete"):
        for failure in (
            RuntimeError("secret-detail"),
            UnicodeEncodeError("ascii", "secret-detail", 0, 1, "secret-detail"),
        ):
            fake.fail[method] = [failure]
            with pytest.raises(TransportError) as raised:
                if method == "chat.delete":
                    transport.delete("D0TEST:1700000000.000100")
                else:
                    transport.send(["p1"], NOTE, key=KEY)
            assert type(raised.value) is TransportError
            chained = raised.value.__cause__ is not None or raised.value.__context__ is not None
            assert not chained
            assert str(raised.value) == f"slack:{type(failure).__name__}"
            errors.append(raised.value)
    told = any("secret-detail" in f"{e!s} {e!r}" for e in errors)
    assert not told

    # A mapped Slack refusal carries no other exception either.
    fake.fail["chat.postMessage"] = [refused("internal_error")]
    with pytest.raises(TransportError) as raised:
        transport.send(["p1"], NOTE, key=KEY)
    assert raised.value.__context__ is None and raised.value.__cause__ is None
