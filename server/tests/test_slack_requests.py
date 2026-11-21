"""The Slack app's three routes: every request verified by its signature and timestamp before
anything is read, Slack's URL check and the usage text answered, the rest acknowledged; the
readers of what Slack sends; `open_slack_app`; and `person_caller`."""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

import httpx
import httpx2
import pytest
from starlette.testclient import TestClient

from hivewise_core.config import CONFIG_FILENAME, SlackConfig, default_config_toml, load_config
from hivewise_core.errors import ConfigError
from hivewise_core.slack import request_signature
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock, team_graph
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.slack import (
    SIGNING_SECRET,
    FakeSlack,
    action_body,
    command_body,
    mention_body,
    signed,
)
from hivewise_server.context import ServerContext
from hivewise_server.principals import (
    REFUSED_SLACK_SCOPE,
    Forbidden,
    Unauthenticated,
    person_caller,
)
from hivewise_server.routes import MAX_BODY_BYTES
from hivewise_server.routes.slack import background
from hivewise_server.slack.app import (
    BOT_SCOPES,
    MAX_SKEW,
    SEEN_EVENTS,
    SlackApp,
    open_slack_app,
    same_workspace,
    verified,
)
from hivewise_server.slack.payloads import (
    SLACK_CONVERSATION_ID,
    SLACK_EVENT_ID,
    SLACK_TEAM_ID,
    SLACK_TS,
    BlockAction,
    Command,
    Mention,
    UrlVerification,
    read_block_action,
    read_command,
    read_event,
)
from hivewise_server.testing import Recorded, slack_post, with_slack
from hivewise_server.transports.slack import text_section

PATHS = ("/slack/events", "/slack/commands", "/slack/interactions")
BODIES = {
    "/slack/events": mention_body(
        "<@U0BOT> hi", user="U1", channel="C0PLATFORM", ts="1700000000.000001"
    ),
    "/slack/commands": command_body("help", user="U1"),
    "/slack/interactions": action_body("v", user="U1", channel="D0A1"),
}
UNAUTHENTICATED = (401, {"error": "unauthenticated"})
# The public example on Slack's "Verifying requests" page, as core/tests/test_slack_client.py
# pins it: no secret of anyone's.
SLACK_EXAMPLE_SECRET = b"8f742231b10e8888abcd99yyyzzz85a5"
SLACK_EXAMPLE_BODY = (
    b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow&channel_id=G8PSS9T3V"
    b"&channel_name=foobar&user_id=U2CERLKJA&user_name=roadrunner&command=%2Fwebhook-collect&text="
    b"&response_url=https%3A%2F%2Fhooks.slack.com%2Fcommands%2FT1DC2JH3J%2F397700885554%2F96rGlfmibIGlgcZRskXaIFfN"
    b"&trigger_id=398738663015.47445629121.803a0bc887a14d10d2c447fce8b6703c"
)
USAGE_SENT = (
    "Ask a question: /kb &lt;your question&gt;. Link your account: /kb link &lt;code&gt;, with "
    "the code from https://testserver/slack/link."
)


def _signature(body: bytes, timestamp: str) -> str:
    return request_signature(SIGNING_SECRET.encode(), timestamp, body)


def _answer(response: httpx2.Response) -> tuple[int, Any]:
    return response.status_code, response.json()


# --- verified -----------------------------------------------------------------------------


def test_the_documented_example_verifies_inside_its_window() -> None:
    at = datetime.fromtimestamp(1531420618, tz=UTC)
    args: dict[str, Any] = dict(
        timestamp="1531420618",
        signature="v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503",
        body=SLACK_EXAMPLE_BODY,
    )
    assert verified(SLACK_EXAMPLE_SECRET, now=at, **args) is True
    assert verified(SLACK_EXAMPLE_SECRET, now=at + timedelta(seconds=301), **args) is False
    # Fullwidth digits, and a latin-1 superscript: neither raises.
    for digits in ("１５３１４２０６１８", "153142061²"):
        assert verified(SLACK_EXAMPLE_SECRET, now=at, **{**args, "timestamp": digits}) is False


def test_a_timestamp_past_twelve_digits_is_refused_inside_the_window() -> None:
    at = datetime.fromtimestamp(1531420618, tz=UTC)
    # The same instant as thirteen digits, signed as sent: only the digit count refuses it.
    padded = "000" + "1531420618"
    signature = request_signature(SLACK_EXAMPLE_SECRET, padded, SLACK_EXAMPLE_BODY)
    assert (
        verified(
            SLACK_EXAMPLE_SECRET,
            timestamp=padded,
            signature=signature,
            body=SLACK_EXAMPLE_BODY,
            now=at,
        )
        is False
    )
    twelve = "00" + "1531420618"
    signature = request_signature(SLACK_EXAMPLE_SECRET, twelve, SLACK_EXAMPLE_BODY)
    assert (
        verified(
            SLACK_EXAMPLE_SECRET,
            timestamp=twelve,
            signature=signature,
            body=SLACK_EXAMPLE_BODY,
            now=at,
        )
        is True
    )
    assert timedelta(minutes=5) == MAX_SKEW


def _spoiled(client: TestClient, path: str, clock: FakeClock, spoil: str) -> httpx2.Response:
    """The request `spoil` names, on `path`."""
    body = BODIES[path]
    now = clock.now
    timestamp = str(int(now.timestamp()))
    match spoil:
        case "no_headers":
            return slack_post(client, path, body, at=now, signed_headers=False)
        case "body_changed":
            headers = signed(body, at=now)
            return slack_post(
                client, path, body + b"x", at=now, headers=headers, signed_headers=False
            )
        case "other_secret":
            return slack_post(client, path, body, at=now, secret="another-secret-0000")
        case "no_version":
            bare = _signature(body, timestamp).removeprefix("v0=")
            return slack_post(client, path, body, at=now, headers={"X-Slack-Signature": bare})
        case "not_ascii":
            return slack_post(
                client, path, body, at=now, headers={"X-Slack-Signature": "v0=é".encode()}
            )
        case "stale":
            return slack_post(client, path, body, at=now - timedelta(seconds=301))
        case "ahead":
            return slack_post(client, path, body, at=now + timedelta(seconds=301))
        case "fullwidth_digits":
            return slack_post(
                client, path, body, at=now, headers={"X-Slack-Request-Timestamp": "１７".encode()}
            )
        case "superscript_digit":
            return slack_post(
                client, path, body, at=now, headers={"X-Slack-Request-Timestamp": b"170000000\xb2"}
            )
        case "thirteen_digits" | "negative" | "empty_timestamp":
            stamp = {"thirteen_digits": "1700000000000", "negative": "-1", "empty_timestamp": ""}[
                spoil
            ]
            headers = {
                "X-Slack-Request-Timestamp": stamp,
                "X-Slack-Signature": _signature(body, stamp),
            }
            return slack_post(client, path, body, at=now, headers=headers)
        case "too_large":
            return slack_post(client, path, b"a" * (MAX_BODY_BYTES + 1), at=now)
    raise AssertionError(spoil)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "spoil",
    [
        "no_headers",
        "body_changed",
        "other_secret",
        "no_version",
        "not_ascii",
        "stale",
        "ahead",
        "fullwidth_digits",
        "superscript_digit",
        "thirteen_digits",
        "negative",
        "empty_timestamp",
        "too_large",
    ],
)
def test_a_request_that_does_not_verify_is_refused_on_every_route(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    path: str,
    spoil: str,
) -> None:
    with_slack(ctx, slack)
    before = len(store.query_audit())
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    response = _spoiled(client, path, clock, spoil)
    assert _answer(response) == UNAUTHENTICATED
    added = [(e.action, e.actor, e.item_id, e.related_id) for e in store.query_audit()[before:]]
    assert added == [("refused_slack_request", "anonymous", None, None)]
    assert slack.calls == []
    # One fixed line the operator can find in the log (ruling T14-1): the route, and no
    # header, body, signature or timestamp value.
    # The leak check is a bare boolean, asserted before any equality over the same text.
    stamp = str(int(clock.now.timestamp()))
    leaked = any(
        value in caplog.text
        for value in (SIGNING_SECRET, "v0=", stamp, BODIES[path].decode("latin-1")[:24])
    )
    assert not leaked
    # The test client's own request line (`httpx2`) is not the server's.
    warned = [(r.name, r.levelno, r.getMessage()) for r in caplog.records if r.name != "httpx2"]
    assert warned == [("hivewise_server", logging.WARNING, f"slack request refused ({path})")]


@pytest.mark.parametrize("seconds", [-300, 0, 300])
def test_the_window_is_five_minutes_either_way(
    client: TestClient, ctx: ServerContext, slack: FakeSlack, clock: FakeClock, seconds: int
) -> None:
    with_slack(ctx, slack)
    body = command_body("help", user="U1")
    inside = slack_post(client, "/slack/commands", body, at=clock.now + timedelta(seconds=seconds))
    assert inside.status_code == 200
    for outside in (-301, 301):
        response = slack_post(
            client, "/slack/commands", body, at=clock.now + timedelta(seconds=outside)
        )
        assert _answer(response) == UNAUTHENTICATED


@pytest.mark.parametrize("path", PATHS)
def test_with_the_app_off_every_route_is_not_found(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    clock: FakeClock,
    path: str,
) -> None:
    assert ctx.slack is None
    before = len(store.query_audit())
    response = slack_post(client, path, BODIES[path], at=clock.now)
    assert _answer(response) == (404, {"error": "not found"})
    assert len(store.query_audit()) == before


def test_url_verification_echoes_the_challenge_only_when_signed(
    client: TestClient, ctx: ServerContext, slack: FakeSlack, clock: FakeClock
) -> None:
    with_slack(ctx, slack)
    challenge = "c-3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7tYXAYM8P"
    body = json.dumps({"token": "t", "challenge": challenge, "type": "url_verification"}).encode()
    response = slack_post(client, "/slack/events", body, at=clock.now)
    assert _answer(response) == (200, {"challenge": challenge})
    refused = slack_post(client, "/slack/events", body, at=clock.now, secret="another-secret-0000")
    assert _answer(refused) == UNAUTHENTICATED
    assert slack.calls == []


def test_a_command_with_no_question_shows_how_to_use_it(
    client: TestClient, ctx: ServerContext, slack: FakeSlack, clock: FakeClock
) -> None:
    with_slack(ctx, slack)
    for text in ("", "help", "  help  "):
        response = slack_post(
            client, "/slack/commands", command_body(text, user="U1"), at=clock.now
        )
        assert _answer(response) == (
            200,
            {
                "response_type": "ephemeral",
                "text": USAGE_SENT,
                "blocks": [text_section("hw:reply:text", USAGE_SENT)],
            },
        )
    other = slack_post(
        client, "/slack/commands", command_body("help", user="U1", team="T0OTHER"), at=clock.now
    )
    assert (other.status_code, other.content) == (200, b"")
    assert slack.calls == []


@pytest.mark.parametrize("path", PATHS)
def test_a_signed_body_that_is_not_what_slack_sends_is_acknowledged_and_ignored(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    clock: FakeClock,
    path: str,
) -> None:
    with_slack(ctx, slack)
    before = len(store.query_audit())
    deep = b"[" * 40 + b"]" * 40
    for body in (
        b"",
        b"\xff\xfe",
        b"[]",
        b'{"type": "event_callback"}',
        b"payload=%7B",
        b"payload=[]",
        deep,
        b"user_id=U1",
    ):
        response = slack_post(client, path, body, at=clock.now)
        assert (response.status_code, response.content) == (200, b""), body
    assert len(store.query_audit()) == before
    assert slack.calls == []


# --- the readers ------------------------------------------------------------------------


def _form_with(body: bytes, **fields: str) -> bytes:
    form = {name: values[-1] for name, values in parse_qs(body.decode()).items()}
    return urlencode(form | fields).encode()


def _payload_with(body: bytes, **fields: Any) -> bytes:
    [payload] = parse_qs(body.decode())["payload"]
    return urlencode({"payload": json.dumps(json.loads(payload) | fields)}).encode()


def test_the_readers_take_only_what_slack_sends() -> None:
    form = command_body("a b", user="U1")
    assert read_command(form) == Command(
        team_id="T0TEST", user_id="U1", channel_id="C0PLATFORM", text="a b"
    )
    assert read_command(_form_with(form, text="")) == Command(
        team_id="T0TEST", user_id="U1", channel_id="C0PLATFORM", text=""
    )
    for fields in (
        {"user_id": "U1\n"},
        {"user_id": "u1"},
        {"user_id": "U1,U2"},
        {"channel_id": "X1"},
    ):
        assert read_command(_form_with(form, **fields)) is None, fields

    mention = dict(user="U1", channel="C0PLATFORM", ts="1700000000.000001")
    assert read_event(
        mention_body("<@U0BOT> hi", thread_ts="1700000000.000000", **mention)
    ) == Mention(
        event_id="Ev0001",
        team_id="T0TEST",
        user="U1",
        channel="C0PLATFORM",
        ts="1700000000.000001",
        thread_ts="1700000000.000000",
        text="<@U0BOT> hi",
    )
    assert read_event(mention_body("<@U0BOT> hi", **mention)) == Mention(
        event_id="Ev0001",
        team_id="T0TEST",
        user="U1",
        channel="C0PLATFORM",
        ts="1700000000.000001",
        thread_ts=None,
        text="<@U0BOT> hi",
    )
    for spoilt in (
        mention_body("hi", bot_id="B1", **mention),
        mention_body("hi", subtype="bot_message", **mention),
        mention_body("hi", **{**mention, "channel": "D0A1"}),
        mention_body("hi", **{**mention, "ts": "1700000000"}),
        mention_body("hi", event_id="Ev 1", **mention),
        mention_body("hi", type="message", **mention),
    ):
        assert read_event(spoilt) is None, spoilt

    action = action_body("v", user="U3", channel="D0A1")
    assert read_block_action(action) == BlockAction(
        team_id="T0TEST", user="U3", channel="D0A1", value="v"
    )
    assert read_block_action(action_body("v" * 2000, user="U3", channel="D0A1")) is not None
    assert read_block_action(action_body("v" * 2001, user="U3", channel="D0A1")) is None
    assert read_block_action(_payload_with(action, actions=[])) is None
    assert read_block_action(_payload_with(action, type="view_submission")) is None

    # Hostile inputs (ruling R7-1): each pattern fails at once on 100,000 characters.
    for pattern, text in (
        (SLACK_CONVERSATION_ID, "C" + "A" * 100_000),
        (SLACK_TEAM_ID, "T" + "A" * 100_000),
        (SLACK_TS, "1" * 100_000 + "."),
        (SLACK_EVENT_ID, "A" * 100_000 + "-"),
    ):
        assert re.fullmatch(pattern, text) is None
    assert read_command(_form_with(form, channel_id="C" + "A" * 100_000)) is None
    assert read_event(mention_body("hi", **{**mention, "ts": "1" * 100_000 + "."})) is None


def test_a_url_verification_needs_a_short_challenge() -> None:
    def body(challenge: object) -> bytes:
        return json.dumps({"type": "url_verification", "challenge": challenge}).encode()

    assert read_event(body("c")) == UrlVerification(challenge="c")
    assert read_event(body("c" * 256)) == UrlVerification(challenge="c" * 256)
    for challenge in ("", "c" * 257, 7, None):
        assert read_event(body(challenge)) is None


# --- the app ------------------------------------------------------------------------------


def _config(tmp_path: Path, *, public_url: str, slack: str | None) -> Any:
    toml = default_config_toml() + f'\n[server]\npublic_url = "{public_url}"\n'
    if slack is not None:
        toml += f"\n[slack]\n{slack}\n"
    (tmp_path / CONFIG_FILENAME).write_text(toml)
    return load_config(tmp_path)


def test_open_slack_app_reads_its_secrets_from_the_named_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HIVEWISE_SLACK_SIGNING_SECRET", raising=False)
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    https = "https://kb.example.test"
    assert open_slack_app(_config(tmp_path, public_url=https, slack=None)) is None
    assert open_slack_app(_config(tmp_path, public_url=https, slack="app = false")) is None

    plain = _config(tmp_path, public_url="http://kb.example.test", slack="app = true")
    with pytest.raises(ConfigError) as raised:
        open_slack_app(plain)
    assert str(raised.value) == "[server] public_url must be https for the Slack app"

    config = _config(tmp_path, public_url=https, slack="app = true")
    for unset in (None, "  "):
        if unset is not None:
            monkeypatch.setenv("HIVEWISE_SLACK_SIGNING_SECRET", unset)
        with pytest.raises(ConfigError) as raised:
            open_slack_app(config)
        assert str(raised.value) == "HIVEWISE_SLACK_SIGNING_SECRET is not set"

    # The secret is checked before the token: with the secret set and no token, the token's
    # variable is named.
    monkeypatch.setenv("HIVEWISE_SLACK_SIGNING_SECRET", SIGNING_SECRET)
    with pytest.raises(ConfigError) as raised:
        open_slack_app(config)
    assert str(raised.value) == "HIVEWISE_SLACK_BOT_TOKEN is not set"

    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    app = open_slack_app(config, client=FakeSlack().http())
    assert isinstance(app, SlackApp)
    leaked = any(value in repr(app) for value in (SIGNING_SECRET, FakeSlack.token))
    assert not leaked
    secret_kept = app.signing_secret == SIGNING_SECRET.encode()
    assert secret_kept
    assert app.client.identity().team_id == FakeSlack.team_id
    app.close()


def test_an_event_is_a_first_delivery_once() -> None:
    app = SlackApp(client=FakeSlack().client(), config=SlackConfig(app=True), signing_secret=b"s")
    assert app.first_delivery("Ev1") is True
    assert app.first_delivery("Ev1") is False
    for n in range(SEEN_EVENTS):
        assert app.first_delivery(f"EvN{n}") is True
    # Ev1 is now older than the last SEEN_EVENTS ids, so it is forgotten; the newest are kept.
    assert app.first_delivery("Ev1") is True
    assert app.first_delivery(f"EvN{SEEN_EVENTS - 1}") is False


def test_same_workspace_answers_false_when_slack_fails(caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeSlack()
    app = SlackApp(client=fake.client(), config=SlackConfig(app=True), signing_secret=b"s")
    fake.fail["auth.test"] = [httpx.Response(500)]
    with caplog.at_level(logging.WARNING, logger="hivewise_server"):
        assert same_workspace(app, FakeSlack.team_id) is False
    assert "slack auth.test: http_500" in caplog.text
    assert same_workspace(app, FakeSlack.team_id) is True
    assert same_workspace(app, "T0OTHER") is False


def test_the_bot_scopes_are_sorted_and_unique() -> None:
    assert list(BOT_SCOPES) == sorted(set(BOT_SCOPES))
    assert "chat:write" in BOT_SCOPES and "commands" in BOT_SCOPES


def test_a_background_job_that_raises_is_logged_by_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ran: list[bool] = []

    def job() -> None:
        ran.append(True)

    def failing() -> None:
        raise RuntimeError("a message with xoxb-test-0000 in it")

    asyncio.run(background(job)())
    with caplog.at_level(logging.ERROR, logger="hivewise_server"):
        asyncio.run(background(failing)())
    assert ran == [True]
    assert "slack job failed: RuntimeError" in caplog.text
    leaked = "xoxb" in caplog.text
    assert not leaked


# --- person_caller ----------------------------------------------------------------------


def test_a_person_caller_is_the_person_and_never_an_admin(
    ctx: ServerContext, seeded: Seeded
) -> None:
    root = person_caller(ctx, "p0")
    assert root.is_human and root.person_id == "p0" and root.admin is False
    assert root.actor == "p0" and root.token is None and root.on_behalf_of is None
    assert root.reader.scopes == team_graph().reader("p0").scopes
    alice = person_caller(ctx, "p1")
    assert alice.reader.scopes == team_graph().reader("p1").scopes
    scoped = person_caller(ctx, "p1", only_scope="team:platform")
    assert scoped.reader.scopes == frozenset({"team:platform"})
    assert scoped.reader.person_id == "p1"
    with pytest.raises(Forbidden) as forbidden:
        person_caller(ctx, "p2", only_scope="team:platform")
    assert forbidden.value.reason == "forbidden_scope"
    with pytest.raises(Unauthenticated):
        person_caller(ctx, "nobody")


def test_a_person_caller_refused_a_scope_is_audited_first(
    ctx: ServerContext, store: Store, seeded: Seeded
) -> None:
    assert REFUSED_SLACK_SCOPE == "refused_slack_scope"
    person_caller(ctx, "p1")  # the preamble's sweeps run once, on this fixed clock
    before = len(store.query_audit())
    person_caller(ctx, "p1", only_scope="team:platform")
    person_caller(ctx, "p2")
    assert store.query_audit()[before:] == []
    with pytest.raises(Forbidden) as forbidden:
        person_caller(ctx, "p2", only_scope="team:platform")
    assert forbidden.value.reason == "forbidden_scope"
    added = [
        (e.action, e.actor, e.on_behalf_of, e.item_id, e.related_id)
        for e in store.query_audit()[before:]
    ]
    assert added == [("refused_slack_scope", "p2", None, None, None)]


# --- secrets ------------------------------------------------------------------------------


def test_no_secret_reaches_a_log_or_an_answer(
    client: TestClient,
    ctx: ServerContext,
    slack: FakeSlack,
    clock: FakeClock,
    recorded: Recorded,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with_slack(ctx, slack)
    caplog.set_level(logging.DEBUG)
    for path in PATHS:
        refused = slack_post(client, path, BODIES[path], at=clock.now, secret="another-0000")
        assert refused.status_code == 401
        accepted = slack_post(client, path, BODIES[path], at=clock.now)
        assert accepted.status_code == 200
    bodies = [body.decode("latin-1") for body in recorded.bodies]
    assert bodies
    leaked = any(
        secret in text
        for secret in (SIGNING_SECRET, FakeSlack.token)
        for text in (caplog.text, *bodies)
    )
    assert not leaked
