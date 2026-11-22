"""The scope-leak suite's thread path: a Slack reply shows only what everyone who can read it
can read, and a button shows a non-reader nothing.

Each test reads the team `seed_team` writes, plus four facts that all match the one question
`What is the cache TTL?`, on every adapter the `store` fixture names: memory, and Postgres
when HIVEWISE_PG_DSN is set. Every answer in the module cites every item it retrieved
(`CitesEvery`), so a missing scope filter shows as an OUTSIDE claim in the reply. A leak test
that passed on an empty answer would prove nothing, so each first shows that the person who
should see the item does. A failure here is a leak: it is fixed in the module that owns the
rule, never here. Every Slack id, token and secret here is synthetic.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx
import httpx2
import pytest
from starlette.testclient import TestClient

from hivewise_core.ingest_context import (
    INGEST_READER,
    SLACK_ANSWER,
    SLACK_DISPUTED,
    SLACK_FLAGGED,
    SLACK_SHOWN,
)
from hivewise_core.models import Completion, OfflineCompleter, Usage, data_payload
from hivewise_core.notifier import Action
from hivewise_core.schema import Item, Scope, Status
from hivewise_core.serving import Answer
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, BOB, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.questions import make_question, propose
from hivewise_core.testing.scope_leaks import CAROL, Seeded
from hivewise_core.testing.slack import (
    PRIVATE_UNSHARED,
    FakeSlack,
    Posted,
    action_body,
    command_body,
    mention_body,
)
from hivewise_core.testing.sources import addressed
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerArgs
from hivewise_server.principals import Caller
from hivewise_server.slack.replies import ASK_FORBIDDEN, NOT_FOUND, ask_value
from hivewise_server.testing import link_team, person_bearer, slack_post, with_slack
from hivewise_server.transports.slack import action_value

PLATFORM = "The cache TTL is 60 seconds."  # team:platform, by alice
PERSONAL = "The cache TTL on the laptop is 5 seconds."  # person:p1, by alice
FINANCE = "The cache TTL for the ledger is 300 seconds."  # team:finance, by bob
ORG = "The cache TTL policy is reviewed each quarter."  # org:acme, by carol
# What a team:platform thread must never hold.
OUTSIDE = (PERSONAL, FINANCE, ORG)
# What carol reads nowhere: a reply to her alone, answered from every scope she reads (a
# channel that fails the check before the answer is written), may hold ORG, never these.
NOT_CAROLS = (PERSONAL, FINANCE)
QUESTION = "What is the cache TTL?"
MENTION = f"<@U0BOT> {QUESTION}"
DISPUTED_QUESTION = "<@U0BOT> When do platform deploys happen?"
NOT_LINKED_SENT = (
    "Your Slack account is not linked to Hivewise. Open "
    "https://testserver/slack/link signed in, then type /kb link &lt;code&gt; here."
)
CHANNEL = "C0PLATFORM"
# Every audit action a Slack reply writes, one row per citation it showed.
SLACK_ACTIONS = frozenset({SLACK_ANSWER, SLACK_DISPUTED, SLACK_FLAGGED, SLACK_SHOWN})
ROOT = "p0"
EVENT_IDS = itertools.count(1)


class CitesEvery:
    """An answer model that cites every item it was given: for "ModelAnswer", the first
    citation's claim citing every id in the prompt's data block, or unknown when the block
    holds none. Any other schema goes to OfflineCompleter."""

    model_id = "cites-every"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if schema.get("title") != "ModelAnswer":
            return OfflineCompleter().complete_json(prompt, schema)
        citations = json.loads(data_payload(prompt))
        if not citations:
            data: dict[str, Any] = {"status": "unknown", "answer": None, "citation_ids": []}
        else:
            data = {
                "status": "answered",
                "answer": citations[0]["claim"],
                "citation_ids": [citation["id"] for citation in citations],
            }
        return Completion(data=data, usage=Usage())


@pytest.fixture(autouse=True)
def cites_every(ctx: ServerContext) -> None:
    """Every answer in the module cites every retrieved item (OfflineCompleter cites only
    the first), so "none of OUTSIDE" is checked over all of them."""
    ctx.answerer = CitesEvery()


def facts(store: Store) -> dict[str, Item]:
    """The four facts, each active and inserted, by name."""
    written = {
        "platform": make_item(
            claim=PLATFORM, scope=Scope(kind="team", id="platform"), author=ALICE
        ),
        "personal": make_item(claim=PERSONAL, scope=Scope(kind="person", id="p1"), author=ALICE),
        "finance": make_item(claim=FINANCE, scope=Scope(kind="team", id="finance"), author=BOB),
        "org": make_item(claim=ORG, scope=Scope(kind="org", id="acme"), author=CAROL),
    }
    store.insert(list(written.values()), actor="seed")
    return written


def ready(ctx: ServerContext, store: Store, slack: FakeSlack) -> dict[str, Item]:
    """The app on over the fake workspace, alice, bob and carol linked to U1, U2 and U3,
    the facts written, and alice, carol and the app in C0PLATFORM: every member a reader of
    team:platform."""
    with_slack(ctx, slack)
    link_team(store)
    written = facts(store)
    slack.join(CHANNEL, "U1", "U3", "U0BOT")
    return written


def mentioned(
    client: TestClient, clock: FakeClock, user: str, text: str = MENTION
) -> httpx2.Response:
    """`user` mentions the app with `text` in C0PLATFORM, signed at the clock's time, as a
    fresh event."""
    body = mention_body(
        text,
        user=user,
        channel=CHANNEL,
        ts="1700000000.000001",
        event_id=f"EvL{next(EVENT_IDS):04d}",
    )
    return slack_post(client, "/slack/events", body, at=clock.now)


def commanded(
    client: TestClient, clock: FakeClock, user: str, text: str = QUESTION
) -> httpx2.Response:
    """`user` types `/kb <text>` in C0PLATFORM, signed at the clock's time."""
    return slack_post(
        client, "/slack/commands", command_body(text, user=user, channel=CHANNEL), at=clock.now
    )


def pressed(
    client: TestClient, clock: FakeClock, value: str, user: str, channel: str = "D0LEAKS"
) -> httpx2.Response:
    """`user` presses a button whose value is `value` on a message in `channel`."""
    return slack_post(
        client, "/slack/interactions", action_body(value, user=user, channel=channel), at=clock.now
    )


def _shown(posts: list[Posted]) -> str:
    return "\n".join(post.params["text"] + "\n" + post.params.get("blocks", "") for post in posts)


def in_channel(slack: FakeSlack) -> list[Posted]:
    """Every message posted in C0PLATFORM, which everyone in it reads."""
    return [post for post in slack.posted if post.channel == CHANNEL]


def channel_text(slack: FakeSlack) -> str:
    """The text and blocks of every message posted in C0PLATFORM, joined."""
    return _shown(in_channel(slack))


def private_to(slack: FakeSlack, user: str) -> list[Posted]:
    """Every message shown to `user` alone: an ephemeral one, or one posted to the
    conversation of `user` by themself."""
    ephemerals = [post for post in slack.ephemeral if post.params["user"] == user]
    direct = [post for post in slack.posted if slack.conversations.get(post.channel) == [user]]
    return ephemerals + direct


def private_text(slack: FakeSlack, user: str) -> str:
    """The text and blocks of every message shown to `user` alone, joined."""
    return _shown(private_to(slack, user))


def holds_any(text: str, claims: tuple[str, ...]) -> bool:
    return any(claim in text for claim in claims)


def rows(store: Store, action: str) -> list[tuple[str | None, str, str | None]]:
    return [(r.item_id, r.actor, r.related_id) for r in store.query_audit() if r.action == action]


def refused(word: str) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": word})


def acknowledged(response: httpx2.Response) -> bool:
    return (response.status_code, response.content) == (200, b"")


def _only_carol_sees_platform(slack: FakeSlack, never: tuple[str, ...] = OUTSIDE) -> None:
    """Nothing was posted in C0PLATFORM, and carol was shown the platform fact privately and
    none of `never`."""
    assert channel_text(slack) == ""
    private = private_text(slack, "U3")
    assert PLATFORM in private
    leaked = holds_any(private, never)
    assert not leaked


def test_a_thread_reply_holds_only_the_mapped_scopes_items(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    written = ready(ctx, store, slack)
    # Alice's own answer reaches beyond team:platform: the question does find OUTSIDE.
    commanded(client, clock, "U1")
    [own] = private_to(slack, "U1")
    sources = own.params["text"].split("Sources:\n")[1]
    reaches = holds_any(sources, OUTSIDE)
    assert reaches
    assert in_channel(slack) == []

    assert acknowledged(mentioned(client, clock, "U1"))
    [reply] = in_channel(slack)
    assert PLATFORM in channel_text(slack) and "thread_ts" in reply.params
    leaked = any(claim in channel_text(slack) for claim in OUTSIDE)
    assert not leaked
    assert json.loads(reply.params["blocks"])[0]["text"]["type"] == "plain_text"
    post = f"{CHANNEL}:{reply.ts}"
    thread = [
        (row.action, row.item_id, row.actor)
        for row in store.query_audit()
        if row.action in SLACK_ACTIONS and row.related_id == post
    ]
    assert thread == [(SLACK_ANSWER, written["platform"].core.id, "p1")]


@pytest.mark.parametrize("extra", ["bob_in_finance", "unlinked", "claimed_only", "dave_in_no_team"])
def test_a_channel_holding_one_non_reader_gets_nothing_posted(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    issuer: FakeIssuer,
    extra: str,
) -> None:
    ready(ctx, store, slack)
    if extra == "bob_in_finance":
        joined = "U2"
    elif extra == "unlinked":
        joined = "U9"
    elif extra == "claimed_only":
        # A reader of team:platform whose id is a claim only: root clears alice's link, then
        # alice claims U1 again herself, which never proves it. U1 stays in the channel.
        cleared = client.patch(
            "/v1/persons/p1", json={"slack_user_id": None}, headers=person_bearer(issuer, ROOT)
        )
        assert cleared.status_code == 200, cleared.text
        claimed = client.patch(
            "/v1/persons/p1", json={"slack_user_id": "U1"}, headers=person_bearer(issuer, "p1")
        )
        assert claimed.status_code == 200, claimed.text
        joined = "U1"
    else:
        addressed(store, "p4", slack="U4")
        joined = "U4"
    slack.join(CHANNEL, joined)
    mentioned(client, clock, "U3")
    _only_carol_sees_platform(slack, never=NOT_CAROLS)
    assert slack.ephemeral and all(post.params["user"] == "U3" for post in slack.ephemeral)


def test_a_shared_mapped_channel_gets_nothing_posted(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    ready(ctx, store, slack)
    slack.channel_info[CHANNEL] = {**PRIVATE_UNSHARED, "is_ext_shared": True}
    mentioned(client, clock, "U3")
    _only_carol_sees_platform(slack, never=NOT_CAROLS)


def test_a_public_mapped_channel_gets_nothing_posted(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    ready(ctx, store, slack)
    slack.channel_info[CHANNEL] = {**PRIVATE_UNSHARED, "is_private": False}
    mentioned(client, clock, "U3")
    _only_carol_sees_platform(slack, never=NOT_CAROLS)


def test_an_asker_outside_the_scope_is_answered_from_their_own_scopes(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    ready(ctx, store, slack)
    slack.join(CHANNEL, "U2")
    mentioned(client, clock, "U2")
    assert channel_text(slack) == ""
    private = private_text(slack, "U2")
    assert holds_any(private, (FINANCE, ORG))
    leaked = holds_any(private, (PLATFORM, PERSONAL))
    assert not leaked


def test_a_relinked_id_reads_as_its_new_person(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    issuer: FakeIssuer,
) -> None:
    ready(ctx, store, slack)
    mentioned(client, clock, "U1")
    [thread] = in_channel(slack)
    assert PLATFORM in channel_text(slack) and "thread_ts" in thread.params
    root = person_bearer(issuer, ROOT)
    cleared = client.patch("/v1/persons/p1", json={"slack_user_id": None}, headers=root)
    assert cleared.status_code == 200, cleared.text
    relinked = client.patch("/v1/persons/p2", json={"slack_user_id": "U1"}, headers=root)
    assert relinked.status_code == 200, relinked.text

    mentioned(client, clock, "U1")
    assert in_channel(slack) == [thread]
    private = private_text(slack, "U1")
    assert FINANCE in private
    leaked = holds_any(private, (PLATFORM, PERSONAL))
    assert not leaked


def test_an_unlinked_asker_receives_no_item_text(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    ready(ctx, store, slack)
    slack.join(CHANNEL, "U9")
    # Carol, a reader, typing the same question does see the platform fact.
    commanded(client, clock, "U3")
    assert PLATFORM in private_text(slack, "U3")

    mentioned(client, clock, "U9")
    command = commanded(client, clock, "U9")
    received = [post.params["text"] for post in private_to(slack, "U9")]
    received.append(command.json()["text"])
    assert received == [NOT_LINKED_SENT, NOT_LINKED_SENT]
    leaked = any(
        claim in private_text(slack, "U9") or claim in command.text
        for claim in (PLATFORM, *OUTSIDE)
    )
    assert not leaked
    assert channel_text(slack) == ""


def test_a_disputed_answer_in_a_thread_cites_only_the_scopes_sides(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    ready(ctx, store, slack)
    before = len(store.query_audit())
    mentioned(client, clock, "U3", DISPUTED_QUESTION)
    [reply] = in_channel(slack)
    assert "thread_ts" in reply.params
    shown = channel_text(slack)
    assert all(item.core.claim in shown for item in seeded.members["platform"])
    leaked = any(item.core.claim in shown for item in seeded.members["finance"])
    assert not leaked
    written = store.query_audit()[before:]
    assert {row.action for row in written} == {SLACK_DISPUTED}
    assert {(row.item_id, row.actor, row.related_id) for row in written} == {
        (item.core.id, "p3", f"{CHANNEL}:{reply.ts}") for item in seeded.members["platform"]
    }
    assert rows(store, SLACK_ANSWER) == []


def test_a_non_reader_who_joins_while_the_answer_is_written_sees_nothing(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(ctx, store, slack)
    real = handlers.answer

    def joining(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
        answer = real(ctx, caller, args)
        slack.join(CHANNEL, "U2")  # bob, team:finance
        return answer

    monkeypatch.setattr(handlers, "answer", joining)
    mentioned(client, clock, "U3")
    _only_carol_sees_platform(slack)


def test_a_scoped_answer_slack_would_not_thread_goes_to_the_asker_alone(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    ready(ctx, store, slack)
    slack.fail["chat.postMessage"] = [refused("is_archived")]
    mentioned(client, clock, "U3")
    _only_carol_sees_platform(slack)


def _stored(store: Store, item_id: str) -> Item:
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    return item


def _platform_questions(store: Store) -> list[str]:
    asked = store.list_questions(scopes=frozenset({"team:platform"}), statuses=frozenset(Status))
    return sorted(question.core.id for question in asked)


def test_a_button_shows_a_non_reader_nothing(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    written = ready(ctx, store, slack)
    question = make_question(asker=CAROL, status=Status.ACTIVE)
    store.insert([question], actor="seed")
    answer = written["platform"]
    propose(store, question.core.id, answer.core.id, now=clock.now)
    before = _stored(store, question.core.id)
    asked_before = _platform_questions(store)
    assert asked_before == [question.core.id]

    for kind in ("confirm_answer", "reject_answer"):
        value = action_value(
            Action(kind=kind, question_id=question.core.id, answer_id=answer.core.id, label="x")
        )
        assert acknowledged(pressed(client, clock, value, "U2"))
    private = private_text(slack, "U2")
    assert [post.params["text"] for post in private_to(slack, "U2")] == [NOT_FOUND, NOT_FOUND]
    leaked = question.core.claim in private or PLATFORM in private
    assert not leaked
    after = _stored(store, question.core.id)
    assert after.status is before.status is Status.ACTIVE
    assert after.question_state is not None and before.question_state is not None
    assert after.question_state.proposed_answers == [answer.core.id]
    assert after.question_state.answered_by is None
    # Bob's presses were refusals, audited as such; nothing else names him on the question.
    acted = [r.action for r in store.query_audit(item_id=question.core.id) if r.actor == "p2"]
    assert acted == ["refused_confirm_answer", "refused_reject_answer"]

    assert acknowledged(pressed(client, clock, ask_value(QUESTION, "team:platform"), "U2"))
    assert _platform_questions(store) == asked_before
    said = [post.params["text"] for post in private_to(slack, "U2")]
    assert said == [NOT_FOUND, NOT_FOUND, ASK_FORBIDDEN]
    leaked = PLATFORM in private_text(slack, "U2")
    assert not leaked

    # The same buttons act for carol, who asked and reads the scope.
    assert acknowledged(pressed(client, clock, ask_value(QUESTION, "team:platform"), "U3"))
    assert len(_platform_questions(store)) == 2
    confirm = action_value(
        Action(
            kind="confirm_answer",
            question_id=question.core.id,
            answer_id=answer.core.id,
            label="x",
        )
    )
    assert acknowledged(pressed(client, clock, confirm, "U3"))
    assert _stored(store, question.core.id).status is Status.ANSWERED
