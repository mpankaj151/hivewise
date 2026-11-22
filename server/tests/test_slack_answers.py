"""A slash command is answered privately, as the person the typist's Slack id is linked to:
acknowledged at once, then answered by an ephemeral message (or a direct message when Slack
refuses one), every text literal, a flagged item never quoted, and an unknown answer
offering "Ask the team". An unlinked typist is told how to link and nothing else."""

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import httpx2
import pytest
from starlette.background import BackgroundTask
from starlette.testclient import TestClient

from hivewise_core.errors import HivewiseError
from hivewise_core.models import Completion
from hivewise_core.notifier import Action
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.records import MessageKind, MessageState
from hivewise_core.serving import Answer
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.slack import SIGNING_SECRET, FakeSlack, command_body
from hivewise_core.testing.sources import RecordingCompleter, addressed
from hivewise_core.withdrawal import forget_item
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerArgs
from hivewise_server.principals import Caller
from hivewise_server.routes import slack as routes_slack
from hivewise_server.slack import answering
from hivewise_server.slack.replies import AskButton, ask_value, read_ask
from hivewise_server.testing import (
    ALICE_FACT,
    HOSTILE_FACT,
    PLATFORM_FACT,
    link_team,
    person_bearer,
    slack_facts,
    slack_post,
    with_slack,
)
from hivewise_server.transports.slack import action_value, text_section

LOOKING_SENT = "Looking in the knowledge base…"
UNKNOWN_SENT = "Nothing in the knowledge base answers this."
NOT_LINKED_SENT = (
    "Your Slack account is not linked to Hivewise. Open "
    "https://testserver/slack/link signed in, then type /kb link &lt;code&gt; here."
)
USAGE_SENT = (
    "Ask a question: /kb &lt;your question&gt;. Link your account: /kb link &lt;code&gt;, with "
    "the code from https://testserver/slack/link."
)
FAILED_SENT = "Something went wrong; nothing was changed."
MODEL_DOWN = (
    "Synthesised answers are unavailable: the answer model could not be reached. "
    "The citations are the search results for the question."
)
PLATFORM_QUESTION = "What is the cache TTL?"
USER_NOT_IN_CHANNEL = {"ok": False, "error": "user_not_in_channel"}


def asked(
    client: TestClient, clock: FakeClock, text: str, user: str, channel: str = "C0PLATFORM"
) -> httpx2.Response:
    """`text` typed after the slash command by `user` in `channel`, signed at the clock's
    time."""
    return slack_post(
        client, "/slack/commands", command_body(text, user=user, channel=channel), at=clock.now
    )


def shown(text: str) -> dict[str, Any]:
    """The JSON of `ephemeral(text)` for an already escaped `text`."""
    return {
        "response_type": "ephemeral",
        "text": text,
        "blocks": [text_section("hw:reply:text", text)],
    }


def rows(store: Store, action: str = "slack_answer") -> list[tuple[str | None, str, str | None]]:
    return [(r.item_id, r.actor, r.related_id) for r in store.query_audit() if r.action == action]


def methods(slack: FakeSlack) -> list[str]:
    return [method for method, _ in slack.calls]


def refused(word: str) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": word})


class _Down:
    """An answer model that cannot be reached."""

    model_id = "down"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        raise HivewiseError("down")


def test_a_slash_command_is_answered_privately_as_the_linked_person(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    platform_fact = slack_facts(store)["platform"]
    slack.join("C0PLATFORM", "U1", "U3", "U0BOT")
    response = asked(client, clock, PLATFORM_QUESTION, "U3")
    assert (response.status_code, response.json()) == (200, shown(LOOKING_SENT))
    [reply] = slack.ephemeral
    assert (reply.channel, reply.params["user"]) == ("C0PLATFORM", "U3")
    assert (reply.params["mrkdwn"], reply.params["parse"]) == ("false", "none")
    assert json.loads(reply.params["blocks"]) == [
        text_section("hw:reply:text", reply.params["text"])
    ]
    lines = reply.params["text"].split("\n")
    assert lines[0] == PLATFORM_FACT and lines[1] == "Sources:"
    assert lines[2] == f"[1] {PLATFORM_FACT} (session, {T0:%Y-%m-%d}, {platform_fact.core.id})"
    assert slack.posted == []
    # An ephemeral reply is kept by Slack for no one else: no related id.
    assert rows(store) == [(platform_fact.core.id, "p3", None)]


def test_the_answer_is_what_the_asker_alone_can_read(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    question = "What does the scratch bucket hold?"
    asked(client, clock, question, "U1")
    asked(client, clock, question, "U3")
    alices, carols = slack.ephemeral
    assert alices.params["user"] == "U1"
    assert alices.params["text"].split("\n")[0] == ALICE_FACT
    assert carols.params["user"] == "U3"
    assert carols.params["text"] == UNKNOWN_SENT
    leaked = ALICE_FACT in carols.params["text"] or ALICE_FACT in carols.params["blocks"]
    assert not leaked


def test_an_unlinked_slack_user_is_told_how_to_link_and_nothing_else(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    issuer: FakeIssuer,
) -> None:
    link_team(store)
    slack_facts(store)
    # Dave claims U4 himself: a claim, never a link.
    patched = client.patch(
        "/v1/persons/p4", json={"slack_user_id": "U4"}, headers=person_bearer(issuer, "p4")
    )
    assert patched.status_code == 200, patched.text
    with_slack(ctx, slack)
    spy = RecordingCompleter(ctx.answerer)
    ctx.answerer = spy
    before = len(store.query_audit())
    for user in ("U9", "U4"):
        response = asked(client, clock, PLATFORM_QUESTION, user)
        assert (response.status_code, response.json()) == (200, shown(NOT_LINKED_SENT))
    assert slack.calls == []
    assert spy.prompts == []
    assert len(store.query_audit()) == before


def test_unknown_offers_ask_the_team(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    asked(client, clock, "Who owns the billing dashboards?", "U3")
    [reply] = slack.ephemeral
    assert reply.params["text"] == UNKNOWN_SENT
    blocks = json.loads(reply.params["blocks"])
    assert blocks[0] == text_section("hw:reply:text", reply.params["text"])
    assert (blocks[1]["type"], blocks[1]["block_id"]) == ("actions", "hw:ask:a0")
    [button] = blocks[1]["elements"]
    assert button["type"] == "button"
    assert button["action_id"] == "hw_ask"
    assert button["text"] == {"type": "plain_text", "text": "Ask the team"}
    assert read_ask(button["value"]) == AskButton(
        question="Who owns the billing dashboards?", scope=None
    )
    assert len(blocks) == 2
    assert rows(store) == []


@pytest.mark.parametrize("relink", ["to_bob", "cleared"])
def test_a_command_is_answered_as_whoever_the_id_is_linked_to_when_it_runs(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    issuer: FakeIssuer,
    monkeypatch: pytest.MonkeyPatch,
    relink: str,
) -> None:
    # Ruling T7-2: the job resolves the typist's Slack id itself, as a button press does,
    # so a link changed after the acknowledgement is the one that answers.
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    slack.join("C0PLATFORM", "U1", "U2", "U3", "U0BOT")
    held: list[Callable[[], None]] = []

    def hold(job: Callable[[], None]) -> BackgroundTask:
        held.append(job)
        return BackgroundTask(lambda: None)

    monkeypatch.setattr(routes_slack, "background", hold)
    callers: list[str | None] = []
    real = handlers.answer

    def recording(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
        callers.append(caller.person_id)
        return real(ctx, caller, args)

    monkeypatch.setattr(handlers, "answer", recording)
    response = asked(client, clock, PLATFORM_QUESTION, "U3")
    assert (response.status_code, response.json()) == (200, shown(LOOKING_SENT))
    assert (slack.calls, callers) == ([], [])
    cleared = client.patch(
        "/v1/persons/p3", json={"slack_user_id": None}, headers=person_bearer(issuer, "p0")
    )
    assert cleared.status_code == 200, cleared.text
    if relink == "to_bob":
        addressed(store, "p2", slack="U3")  # Bob (team:finance) now holds U3
    [job] = held
    job()
    [reply] = slack.ephemeral
    assert reply.params["user"] == "U3"
    if relink == "to_bob":
        assert callers == ["p2"]
        assert reply.params["text"] == UNKNOWN_SENT
    else:
        assert callers == []
        assert reply.params["text"] == NOT_LINKED_SENT
    leaked = PLATFORM_FACT in reply.params["text"] or PLATFORM_FACT in reply.params["blocks"]
    assert not leaked
    assert rows(store) == []


def _literal(params: dict[str, str]) -> None:
    text = params["text"]
    assert "&lt;!channel&gt;" in text and "*bold*" in text
    assert "&lt;https://evil.test|the wiki&gt;" in text and "&amp;" in text
    assert "<" not in text
    assert (params["mrkdwn"], params["parse"]) == ("false", "none")
    assert json.loads(params["blocks"])[0]["text"]["type"] == "plain_text"


def test_item_text_is_literal_in_a_reply(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    asked(client, clock, "Who is on the pager rota?", "U3")
    [reply] = slack.ephemeral
    assert reply.params["text"].split("\n")[0] == HOSTILE_FACT.replace("&", "&amp;").replace(
        "<", "&lt;"
    ).replace(">", "&gt;")
    _literal(reply.params)
    slack.fail["chat.postEphemeral"] = [refused("user_not_in_channel")]
    asked(client, clock, "Who is on the pager rota?", "U3")
    [direct] = slack.posted
    assert direct.channel.startswith("D")
    _literal(direct.params)
    assert (direct.params["unfurl_links"], direct.params["unfurl_media"]) == ("false", "false")


@pytest.mark.parametrize("flag", [INJECTION_SUSPECT, "key_compromised"])
def test_an_answer_resting_on_a_flagged_item_never_quotes_it(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    flag: str,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    item = make_item(claim="The deploy freeze starts at 16:00.").replace(flags=[flag])
    store.insert([item], actor="seed")
    asked(client, clock, "When does the deploy freeze start?", "U3")
    [reply] = slack.ephemeral
    quoted = "deploy freeze starts" in reply.params["text"] or (
        "deploy freeze starts" in reply.params["blocks"]
    )
    assert not quoted
    lines = reply.params["text"].split("\n")
    assert lines[0] == "The answer rests on a flagged item; read it with kb search."
    assert lines[1] == "Sources:"
    assert lines[2] == f"[1] flagged; find it with kb search. ({item.core.id})"
    # A reply whose answer was replaced is no cited answer: audited slack_flagged, never
    # slack_answer, with the same ids (ruling T7-1).
    assert rows(store, "slack_flagged") == [(item.core.id, "p3", None)]
    assert rows(store) == []


def test_a_question_too_long_or_holding_nul_is_refused_at_once(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    too_long = asked(client, clock, "q" * 501, "U3")
    assert (too_long.status_code, too_long.json()) == (200, shown("Ask in at most 500 characters."))
    nul = asked(client, clock, "a\x00b", "U3")
    assert (nul.status_code, nul.json()) == (200, shown("That text cannot be used."))
    invisible = asked(client, clock, chr(0x200B), "U3")
    assert (invisible.status_code, invisible.json()) == (200, shown(USAGE_SENT))
    # `help` is a command for a linked typist too, compared casefolded: never a question.
    helped = asked(client, clock, "HELP me find the cache TTL", "U3")
    assert (helped.status_code, helped.json()) == (200, shown(USAGE_SENT))
    assert slack.calls == []
    assert slack.ephemeral == []
    longest = asked(client, clock, "q" * 500, "U3")
    assert (longest.status_code, longest.json()) == (200, shown(LOOKING_SENT))
    [reply] = slack.ephemeral
    assert reply.params["user"] == "U3"


def test_ephemeral_falls_back_to_a_direct_message(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    with_slack(ctx, slack)
    link_team(store)
    platform_fact = slack_facts(store)["platform"]
    slack.fail["chat.postEphemeral"] = [refused("user_not_in_channel")]
    asked(client, clock, PLATFORM_QUESTION, "U3")
    # The refusal is logged by its method and Slack's word alone, before the fallback.
    warned = [
        (r.name, r.levelno, r.getMessage()) for r in caplog.records if r.name == "hivewise_server"
    ]
    assert warned == [
        ("hivewise_server", logging.WARNING, "slack chat.postEphemeral: user_not_in_channel")
    ]
    assert methods(slack) == ["chat.postEphemeral", "conversations.open", "chat.postMessage"]
    assert slack.calls[1][1] == {"users": "U3"}
    [conversation] = [c for c, users in slack.conversations.items() if users == ["U3"]]
    direct = slack.posted[-1]
    assert direct.channel == conversation
    assert direct.params["text"].split("\n")[0] == PLATFORM_FACT
    assert slack.ephemeral == []
    assert rows(store) == [(platform_fact.core.id, "p3", f"{direct.channel}:{direct.ts}")]
    # A command typed in a direct message is answered there, with no ephemeral tried, and
    # audited with the direct message's `<channel>:<ts>` as its related id.
    slack.calls.clear()
    asked(client, clock, PLATFORM_QUESTION, "U3", channel="D0A1")
    assert methods(slack) == ["conversations.open", "chat.postMessage"]
    again = slack.posted[-1]
    assert again.channel == conversation
    assert rows(store)[-1] == (platform_fact.core.id, "p3", f"{conversation}:{again.ts}")
    assert len(rows(store)) == 2


def test_a_reply_that_showed_claims_without_an_answer_is_recallable(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    platform_fact = slack_facts(store)["platform"]
    ctx.answerer = _Down()
    asked(client, clock, PLATFORM_QUESTION, "U3", channel="D0A1")
    direct = slack.posted[-1]
    assert rows(store, "slack_shown") == [
        (platform_fact.core.id, "p3", f"{direct.channel}:{direct.ts}")
    ]
    assert rows(store) == []  # the pilot still counts slack_answer only
    forget_item(
        store,
        platform_fact.core.id,
        person_id="p1",
        everyone=False,
        context=ctx.ingest_context(),
        actor="p1",
    )
    [row] = store.list_messages(kind=MessageKind.APP_REPLY)
    assert (row.state, row.item_id, row.transport_ref) == (
        MessageState.RECALL,
        platform_fact.core.id,
        f"slack:{direct.channel}:{direct.ts}",
    )


def test_a_kept_reply_hands_its_post_and_citations_to_the_recall(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # record_answer passes the reply's post, so a row a withdrawal wrote between two of its
    # audit rows is widened to every citation the reply showed.
    with_slack(ctx, slack)
    link_team(store)
    platform_fact = slack_facts(store)["platform"]
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real = answering.recall_withdrawn_citations

    def spying(*args: Any, **kwargs: Any) -> int:
        seen.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(answering, "recall_withdrawn_citations", spying)
    asked(client, clock, PLATFORM_QUESTION, "U3", channel="D0A1")
    direct = slack.posted[-1]
    post = f"{direct.channel}:{direct.ts}"
    assert rows(store) == [(platform_fact.core.id, "p3", post)]
    [(args, kwargs)] = seen
    assert args[1:] == ({platform_fact.core.id: "team:platform"},)
    assert kwargs["post"] == post
    assert kwargs["actor"] == "p3"


def test_an_ephemeral_reply_without_an_answer_writes_no_row(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    ctx.answerer = _Down()
    asked(client, clock, PLATFORM_QUESTION, "U3")
    assert len(slack.ephemeral) == 1
    assert rows(store, "slack_shown") == []


@pytest.mark.parametrize(
    ("method", "answer"),
    [
        ("conversations.open", {"ok": True}),
        ("conversations.open", {"ok": True, "channel": {"id": 7}}),
        ("chat.postMessage", {"ok": True, "channel": "D0X"}),
        ("chat.postMessage", {"ok": True, "ts": "1700000000.000001"}),
    ],
)
def test_a_direct_message_slack_answers_oddly_is_lost_and_logged(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    method: str,
    answer: dict[str, Any],
) -> None:
    # `_direct`'s answers in a shape Slack never sends: nothing is recorded as kept, nothing
    # is audited, and one fixed line names the method.
    caplog.set_level(logging.INFO)
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    slack.fail[method] = [httpx.Response(200, json=answer)]
    response = asked(client, clock, PLATFORM_QUESTION, "U3", channel="D0A1")
    assert (response.status_code, response.json()) == (200, shown(LOOKING_SENT))
    assert rows(store) == []
    warned = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "hivewise_server"]
    assert warned == [(logging.WARNING, f"slack {method}: bad_response")]
    failed = any("slack job failed" in r.getMessage() for r in caplog.records)
    assert not failed


def test_a_slack_outage_after_the_acknowledgement_loses_only_the_reply(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    slack.fail["chat.postEphemeral"] = [httpx.ConnectTimeout("x")]
    slack.fail["conversations.open"] = [httpx.ConnectTimeout("x")]
    response = asked(client, clock, PLATFORM_QUESTION, "U3")
    assert (response.status_code, response.json()) == (200, shown(LOOKING_SENT))
    assert slack.ephemeral == slack.posted == []
    assert rows(store) == []
    warned = [
        r for r in caplog.records if r.getMessage() == "slack conversations.open: ConnectTimeout"
    ]
    assert [r.levelno for r in warned] == [logging.WARNING]
    failed = any("slack job failed" in r.getMessage() for r in caplog.records)
    assert not failed
    leaked = FakeSlack.token in caplog.text or SIGNING_SECRET in caplog.text
    assert not leaked
    asked(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.ephemeral
    assert reply.params["text"].split("\n")[0] == PLATFORM_FACT
    assert len(rows(store)) == 1


def test_a_job_that_raises_is_reported_as_failed(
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
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(handlers, "answer", broken)
    response = asked(client, clock, PLATFORM_QUESTION, "U3")
    assert (response.status_code, response.json()) == (200, shown(LOOKING_SENT))
    [reply] = slack.ephemeral
    assert (reply.channel, reply.params["user"]) == ("C0PLATFORM", "U3")
    assert reply.params["text"] == FAILED_SENT
    assert json.loads(reply.params["blocks"]) == [text_section("hw:reply:text", FAILED_SENT)]
    logged = [
        r.levelno for r in caplog.records if r.getMessage() == "slack job failed: RuntimeError"
    ]
    assert logged == [logging.ERROR]
    assert rows(store) == []


def test_a_model_outage_is_reported_not_raised(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    platform_fact = slack_facts(store)["platform"]
    ctx.answerer = _Down()
    asked(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.ephemeral
    lines = reply.params["text"].split("\n")
    assert lines[0] == MODEL_DOWN
    assert lines[1] == "Sources:"
    assert f"[1] {PLATFORM_FACT} (session, {T0:%Y-%m-%d}, {platform_fact.core.id})" in lines
    assert rows(store) == []


def test_a_disputed_reply_is_audited_as_disputed(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    link_team(store)
    asked(client, clock, "When do platform deploys happen?", "U3")
    [reply] = slack.ephemeral
    lines = reply.params["text"].split("\n")
    disputed = {item.core.id for item in seeded.members["platform"]}
    cited = [line for line in lines[2:] if line.startswith("[")]
    assert len(cited) == len(disputed)
    assert rows(store) == []
    shown_ids = [item_id for item_id, _, _ in rows(store, "slack_disputed")]
    assert set(shown_ids) == disputed and len(shown_ids) == len(disputed)
    assert {(actor, related) for _, actor, related in rows(store, "slack_disputed")} == {
        ("p3", None)
    }


def test_ask_values_round_trip_and_nothing_else_reads(question: str = "Who owns it?") -> None:
    assert read_ask(ask_value(question, "team:platform")) == AskButton(
        question=question, scope="team:platform"
    )
    assert read_ask(ask_value(question, None)) == AskButton(question=question, scope=None)
    widest = "team:" + "x" * 91
    assert len(widest) == 96
    read = read_ask(ask_value(question, widest))
    assert read is not None and read.scope == widest
    action = Action(
        kind="confirm_answer",
        question_id="01JABCDEFGHJKMNPQRSTVWXYZ0",
        answer_id="01JABCDEFGHJKMNPQRSTVWXYZ1",
        label="Confirm",
    )
    for value in (
        "",
        "[]",
        "not json",
        '{"k":"ask","t":""}',
        json.dumps({"k": "ask", "t": "", "s": ""}),
        json.dumps({"k": "ask", "t": "x" * 501, "s": ""}),
        json.dumps({"k": "ask", "t": question, "s": "x" * 97}),
        json.dumps({"k": "ask", "t": question, "s": "", "x": ""}),
        json.dumps({"k": "other", "t": question, "s": ""}),
        json.dumps({"k": "ask", "t": 1, "s": ""}),
        json.dumps({"k": "ask", "t": question, "s": None}),
        action_value(action),
    ):
        assert read_ask(value) is None, value
    assert read_ask(json.dumps({"k": "ask", "t": "x" * 500, "s": ""})) is not None
    assert len(ask_value('"' * 500, widest)) <= 2000
    assert ask_value("é", None) == '{"k":"ask","t":"é","s":""}'
