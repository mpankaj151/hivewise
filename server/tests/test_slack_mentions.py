"""A mention of the app is answered as the person the mentioner's Slack id is linked to: in
the thread only when the channel is mapped to a scope, private and shared with no one, and
every member Slack lists is linked to a person who can read that scope, checked again right
before the reply is sent; privately otherwise. Each delivery is answered once, no bot is
answered, and a link code typed in a mention is spent at once and never asked.

A code is a secret: no assertion here takes it as an argument or compares text holding it
except as a bare boolean computed first, so no failure prints it.
"""

import itertools
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import httpx2
import pytest
from starlette.testclient import TestClient

from hivewise_core.errors import HivewiseError
from hivewise_core.models import Completion
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.records import MessageKind, MessageState, Person
from hivewise_core.schema import Scope
from hivewise_core.serving import Answer
from hivewise_core.slack import slack_escape
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock, make_item, team_graph
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.slack import PRIVATE_UNSHARED, FakeSlack, command_body, mention_body
from hivewise_core.testing.sources import RecordingCompleter, addressed
from hivewise_core.withdrawal import forget_item
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerArgs
from hivewise_server.principals import Caller
from hivewise_server.slack.answering import (
    BOT_MENTION,
    MEMBER_PAGES,
    MEMBERS_PER_PAGE,
    mention_question,
)
from hivewise_server.slack.app import SlackApp
from hivewise_server.slack.replies import (
    CODE_REFUSED,
    LINKED,
    AskButton,
    code_seen,
    mention_link,
    read_ask,
)
from hivewise_server.testing import (
    PLATFORM_FACT,
    TEST_ORIGIN,
    link_team,
    person_bearer,
    slack_code,
    slack_facts,
    slack_post,
    with_slack,
)
from hivewise_server.transports.slack import text_section

EVENT_IDS = itertools.count(1)
PLATFORM_QUESTION = "<@U0BOT> What is the cache TTL?"
UNKNOWN_SENT = "Nothing in the knowledge base answers this."
FAILED_SENT = "Something went wrong; nothing was changed."
NOT_LINKED_SENT = (
    "Your Slack account is not linked to Hivewise. Open "
    "https://testserver/slack/link signed in, then type /kb link &lt;code&gt; here."
)
USAGE_SENT = (
    "Ask a question: /kb &lt;your question&gt;. Link your account: /kb link &lt;code&gt;, with "
    "the code from https://testserver/slack/link."
)
RETRY = {"X-Slack-Retry-Num": "1", "X-Slack-Retry-Reason": "http_timeout"}


def mentioned(
    client: TestClient,
    clock: FakeClock,
    text: str,
    user: str,
    channel: str = "C0PLATFORM",
    ts: str = "1700000000.000001",
    event_id: str | None = None,
    **kw: Any,
) -> httpx2.Response:
    """`user` mentions the app with `text` in `channel`, signed at the clock's time, as a
    fresh event unless `event_id` names one."""
    __tracebackhide__ = True  # a failure here must not print a code the text holds
    body = mention_body(
        text,
        user=user,
        channel=channel,
        ts=ts,
        event_id=event_id or f"EvM{next(EVENT_IDS):04d}",
        **kw,
    )
    return slack_post(client, "/slack/events", body, at=clock.now)


def everyone(slack: FakeSlack) -> None:
    """Alice and Carol, both readers of team:platform, and the app join C0PLATFORM."""
    slack.join("C0PLATFORM", "U1", "U3", "U0BOT")


def rows(store: Store, action: str = "slack_answer") -> list[tuple[str | None, str, str | None]]:
    return [(r.item_id, r.actor, r.related_id) for r in store.query_audit() if r.action == action]


def methods(slack: FakeSlack) -> list[str]:
    return [method for method, _ in slack.calls]


def refused(word: str) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": word})


def acknowledged(response: httpx2.Response) -> bool:
    return (response.status_code, response.content) == (200, b"")


def first_line(text: str) -> str:
    return text.split("\n")[0]


def answers_seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple[frozenset[str] | None, Any]]:
    """`handlers.answer` wrapped to record each call's reader scopes, and its args."""
    seen: list[tuple[frozenset[str] | None, Any]] = []
    real = handlers.answer

    def recording(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
        seen.append((caller.reader.scopes, args))
        return real(ctx, caller, args)

    monkeypatch.setattr(handlers, "answer", recording)
    return seen


def slack_app(ctx: ServerContext) -> SlackApp:
    assert ctx.slack is not None
    return ctx.slack


def _ready(ctx: ServerContext, store: Store, slack: FakeSlack) -> dict[str, Any]:
    with_slack(ctx, slack)
    link_team(store)
    facts = slack_facts(store)
    everyone(slack)
    return facts


def _in_thread(slack: FakeSlack) -> bool:
    """Whether exactly one message was posted, into a C0PLATFORM thread, holding the
    platform fact."""
    if len(slack.posted) != 1:
        return False
    [reply] = slack.posted
    return (reply.channel, first_line(reply.params["text"])) == (
        "C0PLATFORM",
        PLATFORM_FACT,
    ) and "thread_ts" in reply.params


def test_a_mention_where_every_member_reads_the_scope_is_answered_in_the_thread(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    facts = _ready(ctx, store, slack)
    response = mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert acknowledged(response)
    [reply] = slack.posted
    assert (reply.channel, reply.params["thread_ts"]) == ("C0PLATFORM", "1700000000.000001")
    assert first_line(reply.params["text"]) == PLATFORM_FACT and slack.ephemeral == []
    assert (reply.params["mrkdwn"], reply.params["parse"]) == ("false", "none")
    assert (reply.params["unfurl_links"], reply.params["unfurl_media"]) == ("false", "false")
    blocks = json.loads(reply.params["blocks"])
    assert blocks == [text_section("hw:reply:text", reply.params["text"])]
    assert blocks[0]["text"]["type"] == "plain_text"
    assert rows(store) == [(facts["platform"].core.id, "p3", f"C0PLATFORM:{reply.ts}")]
    # A mention inside a thread is answered in that thread.
    mentioned(
        client,
        clock,
        PLATFORM_QUESTION,
        "U3",
        ts="1700000000.000002",
        thread_ts="1700000000.000000",
    )
    assert slack.posted[-1].params["thread_ts"] == "1700000000.000000"
    assert len(slack.posted) == 2 and slack.ephemeral == []


def test_the_thread_answer_comes_from_a_call_scoped_to_the_channel(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ready(ctx, store, slack)
    seen = answers_seen(monkeypatch)
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert [(scopes, args.scope) for scopes, args in seen] == [
        (frozenset({"team:platform"}), "team:platform")
    ]
    seen.clear()
    mentioned(client, clock, PLATFORM_QUESTION, "U3", channel="C0RANDOM")
    assert [(scopes, args.scope) for scopes, args in seen] == [
        (team_graph().reader("p3").scopes, None)
    ]


def test_a_mention_in_an_unmapped_channel_is_answered_privately(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    _ready(ctx, store, slack)
    slack.join("C0RANDOM", "U3", "U0BOT")
    response = mentioned(client, clock, PLATFORM_QUESTION, "U3", channel="C0RANDOM")
    assert acknowledged(response)
    [reply] = slack.ephemeral
    assert (reply.channel, reply.params["user"]) == ("C0RANDOM", "U3")
    assert first_line(reply.params["text"]) == PLATFORM_FACT
    assert slack.posted == []
    # An unmapped channel is never looked at.
    assert "conversations.members" not in methods(slack)
    assert "conversations.info" not in methods(slack)


def _claim(client: TestClient, issuer: FakeIssuer, person_id: str, slack_user_id: str) -> None:
    patched = client.patch(
        f"/v1/persons/{person_id}",
        json={"slack_user_id": slack_user_id},
        headers=person_bearer(issuer, person_id),
    )
    assert patched.status_code == 200, patched.text


@pytest.mark.parametrize(
    "member", ["unlinked", "claimed_only", "reader_of_another_team", "in_no_team", "another_bot"]
)
def test_one_member_who_may_not_read_the_scope_makes_the_reply_private(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    issuer: FakeIssuer,
    member: str,
) -> None:
    _ready(ctx, store, slack)
    if member == "unlinked":
        joined = "U9"
    elif member == "claimed_only":
        # A reader of team:platform whose id is a claim only, so only the link rule makes
        # the reply private: root clears alice's link, then she claims U1 again herself.
        cleared = client.patch(
            "/v1/persons/p1", json={"slack_user_id": None}, headers=person_bearer(issuer, "p0")
        )
        assert cleared.status_code == 200, cleared.text
        _claim(client, issuer, "p1", "U1")
        joined = "U1"
    elif member == "reader_of_another_team":
        joined = "U2"
    elif member == "in_no_team":
        addressed(store, "p4", slack="U4")
        joined = "U4"
    else:
        slack.add_user("U8", "Some Workflow", is_bot=True)
        joined = "U8"
    slack.join("C0PLATFORM", joined)
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.ephemeral
    assert (reply.channel, reply.params["user"]) == ("C0PLATFORM", "U3")
    assert first_line(reply.params["text"]) == PLATFORM_FACT
    assert slack.posted == []
    # The rule is checked at every reply: with that member gone, the thread is answered.
    slack.members["C0PLATFORM"].remove(joined)
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert _in_thread(slack) and len(slack.ephemeral) == 1


def test_a_mentioner_who_may_not_read_the_scope_is_answered_from_their_own(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bob (team:finance) is not listed, so every listed member reads team:platform; he
    # still never gets its scoped answer, and is answered privately from what he reads.
    _ready(ctx, store, slack)
    seen = answers_seen(monkeypatch)
    before = len(store.query_audit())
    mentioned(client, clock, PLATFORM_QUESTION, "U2")
    assert [(scopes, args.scope) for scopes, args in seen] == [
        (team_graph().reader("p2").scopes, None)
    ]
    # Not in Slack's member list, so no ephemeral reaches him: a direct message does.
    [reply] = slack.posted
    assert reply.channel.startswith("D") and slack.conversations[reply.channel] == ["U2"]
    assert reply.params["text"] == UNKNOWN_SENT and slack.ephemeral == []
    leaked = PLATFORM_FACT in reply.params["text"] or PLATFORM_FACT in reply.params["blocks"]
    assert not leaked
    assert [r.action for r in store.query_audit()[before:]] == []


def test_members_that_cannot_be_listed_make_the_reply_private(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    _ready(ctx, store, slack)
    slack.fail["conversations.members"] = [refused("fetch_members_failed")]
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert (len(slack.ephemeral), slack.posted) == (1, [])
    # 1,001 ids, each a linked reader of team:platform or the app: too many to list.
    slack.members["C0PLATFORM"] = ["U1", "U3"] * 500 + ["U0BOT"]
    slack.calls.clear()
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert (len(slack.ephemeral), slack.posted) == (2, [])
    listed = [form for method, form in slack.calls if method == "conversations.members"]
    assert len(listed) == MEMBER_PAGES == 5
    assert {form["limit"] for form in listed} == {str(MEMBERS_PER_PAGE)} == {"200"}
    # Exactly 1,000 is listed whole.
    slack.members["C0PLATFORM"] = ["U1", "U3"] * 499 + ["U3", "U0BOT"]
    assert len(slack.members["C0PLATFORM"]) == 1000
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert _in_thread(slack) and len(slack.ephemeral) == 2


def test_a_malformed_member_list_makes_the_reply_private(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    _ready(ctx, store, slack)
    slack.fail["conversations.members"] = [
        httpx.Response(200, json={"ok": True, "members": {"U1": True}})
    ]
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert (len(slack.ephemeral), slack.posted) == (1, [])
    slack.fail["conversations.members"] = [httpx.ConnectTimeout("x")]
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert (len(slack.ephemeral), slack.posted) == (2, [])


def _private_flags_absent() -> dict[str, Any]:
    return {k: v for k, v in PRIVATE_UNSHARED.items() if k != "is_private"}


@pytest.mark.parametrize(
    "sharing",
    [
        "is_shared",
        "is_ext_shared",
        "is_org_shared",
        "is_pending_ext_shared",
        "flags_absent",
        "info_fails",
        "public",
        "private_absent",
        "private_truthy",
        "flag_falsy",
        "sharing_absent",
        "info_not_an_object",
    ],
)
def test_a_shared_channel_is_never_answered_in_the_thread(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    sharing: str,
) -> None:
    _ready(ctx, store, slack)
    if sharing == "info_fails":
        slack.fail["conversations.info"] = [refused("channel_not_found")]
    elif sharing == "info_not_an_object":
        slack.fail["conversations.info"] = [
            httpx.Response(200, json={"ok": True, "channel": "C0PLATFORM"})
        ]
    elif sharing == "flags_absent":
        slack.channel_info["C0PLATFORM"] = {}
    elif sharing == "public":
        slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_private": False}
    elif sharing == "private_absent":
        slack.channel_info["C0PLATFORM"] = _private_flags_absent()
    elif sharing == "private_truthy":
        slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_private": 1}
    elif sharing == "sharing_absent":
        slack.channel_info["C0PLATFORM"] = {"is_private": True}
    elif sharing == "flag_falsy":
        slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_shared": 0}
    else:
        slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, sharing: True}
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.ephemeral
    assert (reply.channel, reply.params["user"]) == ("C0PLATFORM", "U3")
    assert slack.posted == []
    slack.channel_info["C0PLATFORM"] = dict(PRIVATE_UNSHARED)
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert _in_thread(slack) and len(slack.ephemeral) == 1


def test_an_unknown_scoped_answer_is_private_and_asks_in_that_scope(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    _ready(ctx, store, slack)
    mentioned(client, clock, "<@U0BOT> Who owns the billing dashboards?", "U3")
    [reply] = slack.ephemeral
    assert (reply.params["user"], reply.params["text"]) == ("U3", UNKNOWN_SENT)
    assert slack.posted == []
    blocks = json.loads(reply.params["blocks"])
    [button] = blocks[1]["elements"]
    assert read_ask(button["value"]) == AskButton(
        question="Who owns the billing dashboards?", scope="team:platform"
    )
    assert rows(store) == []


def test_a_member_who_joins_while_the_answer_is_written_makes_it_private(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts = _ready(ctx, store, slack)
    real = handlers.answer

    def joining(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
        answer = real(ctx, caller, args)
        slack.join("C0PLATFORM", "U9")
        return answer

    monkeypatch.setattr(handlers, "answer", joining)
    slack.calls.clear()
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.ephemeral
    assert (reply.params["user"], first_line(reply.params["text"])) == ("U3", PLATFORM_FACT)
    assert slack.posted == []
    assert methods(slack).count("conversations.members") == 2
    assert methods(slack).count("conversations.info") == 2
    # The scoped answer was given privately: audited, kept by no one.
    assert rows(store) == [(facts["platform"].core.id, "p3", None)]


def test_a_thread_reply_posted_across_a_forget_is_recalled(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts = _ready(ctx, store, slack)
    fact = facts["platform"]
    real = handlers.answer

    def forgetting(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
        # The forget commits after the answer was read and before record_answer's rows.
        answer = real(ctx, caller, args)
        forget_item(
            store,
            fact.core.id,
            person_id="p1",
            everyone=False,
            context=ctx.ingest_context(),
            actor="p1",
        )
        return answer

    monkeypatch.setattr(handlers, "answer", forgetting)
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.posted
    [row] = store.list_messages(kind=MessageKind.APP_REPLY)
    assert (row.state, row.item_id, row.transport_ref, row.recipients) == (
        MessageState.RECALL,
        fact.core.id,
        f"slack:C0PLATFORM:{reply.ts}",
        ["p3"],
    )
    assert row.named_scopes == ["team:platform"]


class _Down:
    """An answer model that cannot be reached."""

    model_id = "down"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        raise HivewiseError("down")


def test_a_mention_that_showed_claims_without_an_answer_is_recallable(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    # The channel is thread-ready, so answer_mention's own unrecorded branch runs.
    fact = _ready(ctx, store, slack)["platform"]
    ctx.answerer = _Down()  # "unavailable", its citations kept
    slack.fail["chat.postEphemeral"] = [refused("user_not_in_channel")]
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    direct = slack.posted[-1]
    assert rows(store, "slack_shown") == [(fact.core.id, "p3", f"{direct.channel}:{direct.ts}")]
    assert rows(store) == []


def test_a_channel_shared_while_the_answer_is_written_makes_it_private(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ready(ctx, store, slack)
    real = handlers.answer

    def sharing(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
        answer = real(ctx, caller, args)
        slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_ext_shared": True}
        return answer

    monkeypatch.setattr(handlers, "answer", sharing)
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert (len(slack.ephemeral), slack.posted) == (1, [])


def test_a_thread_reply_slack_refuses_is_sent_privately(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    facts = _ready(ctx, store, slack)
    slack.fail["chat.postMessage"] = [refused("is_archived")]
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.ephemeral
    assert (reply.params["user"], first_line(reply.params["text"])) == ("U3", PLATFORM_FACT)
    assert slack.posted == []
    warned = [
        r.levelno for r in caplog.records if r.getMessage() == "slack chat.postMessage: is_archived"
    ]
    assert warned == [logging.WARNING]
    assert rows(store) == [(facts["platform"].core.id, "p3", None)]


def test_the_same_event_delivered_twice_is_answered_once(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    _ready(ctx, store, slack)
    args: dict[str, Any] = dict(user="U3", channel="C0PLATFORM", ts="1700000000.000001")
    body = mention_body(PLATFORM_QUESTION, event_id="Ev0001", **args)
    first = slack_post(client, "/slack/events", body, at=clock.now)
    again = slack_post(client, "/slack/events", body, at=clock.now, headers=RETRY)
    assert acknowledged(first) and acknowledged(again)
    assert len(slack.posted) == 1
    other = mention_body(PLATFORM_QUESTION, event_id="Ev0002", **args)
    fresh = slack_post(client, "/slack/events", other, at=clock.now, headers=RETRY)
    assert acknowledged(fresh)
    assert len(slack.posted) == 2


def test_another_workspaces_mention_is_acknowledged_and_ignored(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    _ready(ctx, store, slack)
    slack.calls.clear()
    response = mentioned(client, clock, PLATFORM_QUESTION, "U3", event_id="Ev0003", team="T0OTHER")
    assert acknowledged(response)
    assert slack.calls == []
    # Its event id was not spent: the same id from this workspace is answered.
    mentioned(client, clock, PLATFORM_QUESTION, "U3", event_id="Ev0003")
    assert len(slack.posted) == 1


def test_a_mention_job_that_raises_is_reported_as_failed(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO)
    _ready(ctx, store, slack)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(handlers, "answer", broken)
    response = mentioned(client, clock, PLATFORM_QUESTION, "U3")
    assert acknowledged(response)
    [reply] = slack.ephemeral
    assert (reply.channel, reply.params["user"]) == ("C0PLATFORM", "U3")
    assert reply.params["text"] == FAILED_SENT
    assert json.loads(reply.params["blocks"]) == [text_section("hw:reply:text", FAILED_SENT)]
    assert slack.posted == []
    logged = [
        r.levelno for r in caplog.records if r.getMessage() == "slack job failed: RuntimeError"
    ]
    assert logged == [logging.ERROR]
    assert rows(store) == []


def test_the_app_answers_no_bot_and_never_itself(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    _ready(ctx, store, slack)
    slack.calls.clear()
    for response in (
        mentioned(client, clock, PLATFORM_QUESTION, "U3", bot_id="B0BOT"),
        mentioned(client, clock, PLATFORM_QUESTION, "U3", subtype="bot_message"),
        mentioned(client, clock, PLATFORM_QUESTION, "U0BOT"),
    ):
        assert acknowledged(response)
    spoken = [m for m in methods(slack) if m.startswith(("chat.", "conversations."))]
    assert spoken == []
    assert slack.posted == slack.ephemeral == []


def test_the_mention_is_stripped_and_other_mentions_masked(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert mention_question(
        "<@U0BOT> who is <@U3|carol> &amp; <@U0BOT|hivewise>?", bot_user="U0BOT"
    ) == ("who is [REDACTED:name] & ?")
    # Another app's mention is masked as any user's is.
    assert mention_question("<@U0BOT> ask <@U0OTHER>", bot_user="U0BOT") == "ask [REDACTED:name]"
    _ready(ctx, store, slack)
    seen = answers_seen(monkeypatch)
    mentioned(client, clock, "<@U0BOT>   who is <@U3>?", "U3")
    assert [args.question for _, args in seen] == ["who is [REDACTED:name]?"]
    seen.clear()
    mentioned(client, clock, "<@U0BOT>", "U3")
    assert seen == []
    assert slack.ephemeral[-1].params["text"] == USAGE_SENT
    # Linear on hostile input (ruling R7-1).
    assert BOT_MENTION.sub("", "<@" * 50_000) == "<@" * 50_000
    assert mention_question("<@U" * 50_000, bot_user="U0BOT").startswith("<@U")


def test_a_mention_holding_nul_or_too_long_is_refused_privately(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ready(ctx, store, slack)
    seen = answers_seen(monkeypatch)
    mentioned(client, clock, "<@U0BOT> a\x00b", "U3")
    assert slack.ephemeral[-1].params["text"] == "That text cannot be used."
    mentioned(client, clock, "<@U0BOT> " + "q" * 501, "U3")
    assert slack.ephemeral[-1].params["text"] == "Ask in at most 500 characters."
    mentioned(client, clock, "<@U0BOT> HELP me", "U3")
    assert slack.ephemeral[-1].params["text"] == USAGE_SENT
    assert seen == [] and slack.posted == []
    mentioned(client, clock, "<@U0BOT> " + "q" * 500, "U3")
    assert len(seen) == 1


def test_an_unlinked_mentioner_is_told_how_to_link_and_nothing_else(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ready(ctx, store, slack)
    slack.join("C0PLATFORM", "U9")
    seen = answers_seen(monkeypatch)
    before = len(store.query_audit())
    mentioned(client, clock, PLATFORM_QUESTION, "U9")
    [reply] = slack.ephemeral
    assert (reply.params["user"], reply.params["text"]) == ("U9", NOT_LINKED_SENT)
    assert seen == [] and slack.posted == []
    assert "conversations.members" not in methods(slack)
    assert len(store.query_audit()) == before


def test_a_flagged_thread_answer_is_audited_as_flagged(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    everyone(slack)
    item = make_item(
        claim="The deploy freeze starts at 16:00.", scope=Scope(kind="team", id="platform")
    ).replace(flags=[INJECTION_SUSPECT])
    store.insert([item], actor="seed")
    mentioned(client, clock, "<@U0BOT> When does the deploy freeze start?", "U3")
    [reply] = slack.posted
    assert first_line(reply.params["text"]) == (
        "The answer rests on a flagged item; read it with kb search."
    )
    assert rows(store, "slack_flagged") == [(item.core.id, "p3", f"C0PLATFORM:{reply.ts}")]
    assert rows(store) == []


class _Counting:
    """Counts `handlers.answer` calls without running one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        real = handlers.answer

        def counted(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
            self.calls += 1
            return real(ctx, caller, args)

        monkeypatch.setattr(handlers, "answer", counted)


def test_a_link_code_in_a_mention_is_spent_at_once(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    with_slack(ctx, slack)
    spy = RecordingCompleter(ctx.answerer)
    ctx.answerer = spy
    counted = _Counting(monkeypatch)
    link_team(store)  # carol's U3 linked at T0
    clock.tick(minutes=1)  # so the code does not seal the instant it is redeemed at
    warning = code_seen(ctx, slack_app(ctx))

    def last_private(user: str) -> str:
        reply = slack.ephemeral[-1]
        assert reply.params["user"] == user
        text: str = reply.params["text"]
        return text

    def link_rows() -> list[str]:
        return [r.actor for r in store.query_audit() if r.action == "link_slack"]

    signed_in("sub-p3")
    carol_code = slack_code(client)
    before = link_rows()
    mentioned(client, clock, "<@U0BOT> link " + carol_code, "U3")
    assert last_private("U3") == slack_escape(LINKED.format(person_id="p3") + " " + warning)
    assert link_rows() == [*before, "p3"]
    # Spent: U9 typing it with /kb link is refused, and carol keeps U3.
    typed = slack_post(
        client, "/slack/commands", command_body("link " + carol_code, user="U9"), at=clock.now
    )
    assert typed.json()["text"] == slack_escape(CODE_REFUSED.format(url=TEST_ORIGIN))
    carol = store.get_person("p3")
    assert carol is not None and carol.identities.slack_user_id == "U3"

    # Dave has no Slack id: a code is spent before the not-linked check.
    signed_in("sub-p4")
    dave_code = slack_code(client)
    mentioned(client, clock, "<@U0BOT> link " + dave_code, "U4")
    assert last_private("U4") == slack_escape(LINKED.format(person_id="p4") + " " + warning)
    dave = store.get_person("p4")
    assert dave is not None and dave.identities.slack_user_id == "U4"

    # No code: told how to link, nothing redeemed or audited.
    audited = len(store.query_audit())
    mentioned(client, clock, "<@U0BOT> link", "U3")
    assert last_private("U3") == slack_escape(mention_link(ctx, slack_app(ctx)))
    assert len(store.query_audit()) == audited

    clock.tick(minutes=1)
    signed_in("sub-p1")
    alice_code = slack_code(client)
    mentioned(client, clock, "<@U0BOT> Link " + alice_code, "U1")
    assert last_private("U1") == slack_escape(LINKED.format(person_id="p1") + " " + warning)
    assert counted.calls == 0 and slack.posted == []

    codes = [carol_code, dave_code, alice_code]
    secrets = [*codes, *(half for code in codes for half in code.split("."))]
    texts = [*spy.prompts, caplog.text]
    texts += [repr(row) for row in store.query_audit()]
    texts += [json.dumps(form) for _, form in slack.calls]
    leaked = any(secret in text for secret in secrets for text in texts)
    halved = all(len(code.split(".")) == 2 for code in codes)
    assert halved
    assert not leaked

    mentioned(client, clock, "<@U0BOT> help", "U3")
    assert last_private("U3") == USAGE_SENT
    assert counted.calls == 0


@pytest.mark.parametrize(
    "typed",
    [
        "<@U0BOT> link {code} please",
        "<@U0BOT> here is my code {code}",
        "<@U0BOT> is ({code}). mine?",
        "<@U0BOT> \x00 {code}",
        "<@U0BOT> {code}" + " too long" * 60,
        # Final re-review G-1: a dead code or code-shaped word first, Slack italics, a hyphen,
        # a format character the cleaned text drops, and the app's mention glued on.
        "<@U0BOT> link {old} did not work, so {code}",
        "<@U0BOT> old abc." + "0" * 64 + " new {code}",
        "<@U0BOT> my code is _{code}_",
        "<@U0BOT> link -{code}",
        "<@U0BOT> code\u200b{code}",
        "hi<@U0BOT>{code}",
    ],
)
def test_a_code_anywhere_in_a_mention_is_spent_at_once_and_never_asked(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    typed: str,
) -> None:
    # Ruling T8-2, final review C-1: a code the channel saw, in any position, is spent for
    # the mentioner at once, so no channel member can take over its person with it.
    caplog.set_level(logging.DEBUG)
    with_slack(ctx, slack)
    spy = RecordingCompleter(ctx.answerer)
    ctx.answerer = spy
    counted = _Counting(monkeypatch)
    link_team(store)  # alice's U1 linked at T0
    everyone(slack)
    clock.tick(minutes=1)  # so the code does not seal the instant it is redeemed at
    signed_in("sub-p1")
    old = slack_code(client)
    clock.tick(minutes=11)  # `old` is expired, and still a code's shape
    code = slack_code(client)
    seen = len(store.query_audit())
    mentioned(client, clock, typed.format(code=code, old=old), "U1")
    [reply] = slack.ephemeral
    spent = reply.params["user"] == "U1" and reply.params["text"] == slack_escape(
        LINKED.format(person_id="p1") + " " + code_seen(ctx, slack_app(ctx))
    )
    assert spent
    # Bare booleans: a failure here must not print a form that may hold the code.
    never_asked = slack.posted == [] and counted.calls == 0 and spy.prompts == []
    assert never_asked
    actions = [r.action for r in store.query_audit()[seen:]]
    assert actions.count("link_slack") == 1
    assert set(actions) <= {"put_person", "link_slack", "refused_link_slack"}
    # U9, who saw it in the channel, types it privately: refused, and alice keeps U1.
    taken = slack_post(
        client, "/slack/commands", command_body("link " + code, user="U9"), at=clock.now
    )
    refused_text = taken.json()["text"] == slack_escape(CODE_REFUSED.format(url=TEST_ORIGIN))
    assert refused_text
    alice = store.get_person("p1")
    assert alice is not None and alice.identities.slack_user_id == "U1"
    assert alice.identities.slack_linked_at == clock.now
    held = any(p.identities.slack_user_id == "U9" for p in store.list_persons())
    assert not held

    secrets = [code, *code.split("."), old, *old.split(".")]
    texts = [*spy.prompts, caplog.text, taken.content.decode()]
    texts += [repr(row) for row in store.query_audit()]
    texts += [json.dumps(form) for _, form in slack.calls]
    leaked = any(secret in text for secret in secrets for text in texts)
    halved = len(code.split(".")) == 2 and len(old.split(".")) == 2
    assert halved
    assert not leaked


@pytest.mark.parametrize("first_of", ["alice", "carol"])
def test_two_live_codes_in_one_mention_are_both_spent(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    first_of: str,
) -> None:
    # Final re-review G-1: every code in the text is redeemed, not only the first, so none
    # stays live where the channel read it. With `first_of` carol, carol's live code comes
    # first and is `taken` for U1 (ruling R2-3), so alice's own code after it is spent only
    # when it is redeemed too.
    caplog.set_level(logging.DEBUG)
    with_slack(ctx, slack)
    spy = RecordingCompleter(ctx.answerer)
    ctx.answerer = spy
    counted = _Counting(monkeypatch)
    link_team(store)
    everyone(slack)
    clock.tick(minutes=1)
    signed_in("sub-p3" if first_of == "carol" else "sub-p1")
    first = slack_code(client)
    clock.tick(minutes=1)
    signed_in("sub-p1")
    second = slack_code(client)
    distinct = first != second
    assert distinct
    mentioned(client, clock, f"<@U0BOT> {first} or maybe {second}", "U1")
    [reply] = slack.ephemeral
    spent = reply.params["text"] == slack_escape(
        LINKED.format(person_id="p1") + " " + code_seen(ctx, slack_app(ctx))
    )
    assert spent
    never_asked = slack.posted == [] and counted.calls == 0 and spy.prompts == []
    assert never_asked
    for code in (first, second) if first_of == "alice" else (second,):
        typed = slack_post(
            client, "/slack/commands", command_body("link " + code, user="U9"), at=clock.now
        )
        refused_text = typed.json()["text"] == slack_escape(CODE_REFUSED.format(url=TEST_ORIGIN))
        assert refused_text
    alice = store.get_person("p1")
    assert alice is not None and alice.identities.slack_user_id == "U1"
    held = any(p.identities.slack_user_id == "U9" for p in store.list_persons())
    assert not held
    secrets = [first, second, *first.split("."), *second.split(".")]
    texts = [*spy.prompts, caplog.text, *(repr(row) for row in store.query_audit())]
    texts += [json.dumps(form) for _, form in slack.calls]
    leaked = any(secret in text for secret in secrets for text in texts)
    assert not leaked


def test_member_pages_bound_the_listed_channel() -> None:
    assert (MEMBER_PAGES, MEMBERS_PER_PAGE) == (5, 200)
    assert BOT_MENTION.pattern == r"<@([UW][A-Z0-9]{1,20})(?:\|[^<>|]*)?>"
