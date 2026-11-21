"""The Slack Web API client and the fake workspace it is tested against. No test opens a
socket: every request is answered by `FakeSlack.handler` through `httpx.MockTransport`."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from pydantic import ValidationError

from hivewise_core import slack
from hivewise_core.config import SlackConfig
from hivewise_core.errors import ConfigError
from hivewise_core.slack import (
    MAX_WAIT_SECONDS,
    MAX_WAITS,
    SlackClient,
    SlackError,
    SlackIdentity,
    open_slack,
    slack_escape,
)
from hivewise_core.testing.slack import FakeSlack, Posted

T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


def _raises(client: SlackClient, method: str, **params: Any) -> SlackError:
    with pytest.raises(SlackError) as info:
        client.call(method, **params)
    return info.value


def test_a_call_is_a_form_post_with_the_token_only_in_its_header() -> None:
    fake = FakeSlack()
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return fake.handler(request)

    http = httpx.Client(transport=httpx.MockTransport(record))
    client = SlackClient(fake.token, client=http)
    error = _raises(
        client, "chat.postMessage", channel="C1", text="a & b", unfurl_links=False, thread_ts=None
    )
    [request] = seen
    # Every check of the token is a boolean, asserted before any equality over the same text.
    told = fake.token in str(error) or fake.token in error.error
    carried = fake.token in str(request.url) or fake.token.encode() in request.content
    shown = fake.token in repr(client) or fake.token in str(vars(client))
    left_on_caller = "authorization" in http.headers
    is_bearer = request.headers["authorization"] == "Bearer xoxb-test-0000"
    assert not told
    assert not carried
    assert not shown
    assert not left_on_caller
    assert is_bearer
    assert error.error == "channel_not_found"
    assert str(request.url) == "https://slack.com/api/chat.postMessage"
    assert request.method == "POST"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert dict(parse_qsl(request.content.decode())) == {
        "channel": "C1",
        "text": "a & b",
        "unfurl_links": "false",
    }
    assert fake.calls == [
        ("chat.postMessage", {"channel": "C1", "text": "a & b", "unfurl_links": "false"})
    ]
    assert repr(client) == "SlackClient()"


def test_a_redirect_is_never_followed_to_another_host() -> None:  # fix round 2
    fake = FakeSlack()
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "slack.com":
            return httpx.Response(302, headers={"Location": "https://evil.test/api/auth.test"})
        return httpx.Response(200, json={"ok": True, "team_id": "T", "user_id": "U"})

    http = httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True)
    client = SlackClient(fake.token, client=http)
    error = _raises(client, "auth.test")
    hosts = [request.url.host for request in seen]
    assert hosts == ["slack.com"]
    assert (error.method, error.error, error.status) == ("auth.test", "http_302", 302)


def test_two_clients_on_one_http_client_each_send_their_own_token() -> None:  # Minor 2
    fake = FakeSlack()
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return fake.handler(request)

    http = httpx.Client(transport=httpx.MockTransport(record))
    ours = SlackClient(fake.token, client=http)
    other = SlackClient("xoxb-other-0000", client=http)
    assert ours.call("auth.test")["user_id"] == "U0BOT"
    error = _raises(other, "auth.test")
    assert ours.call("auth.test")["user_id"] == "U0BOT"
    auth = vars(ours)["_auth"]
    shown = any(
        token in text
        for token in (fake.token, "xoxb-other-0000")
        for text in (repr(ours), repr(other), repr(auth), str(vars(ours)), str(vars(other)))
    )
    left_on_caller = "authorization" in http.headers
    sent = [request.headers["authorization"] for request in seen]
    in_order = sent == [f"Bearer {fake.token}", "Bearer xoxb-other-0000", f"Bearer {fake.token}"]
    assert not shown
    assert not left_on_caller
    assert in_order
    assert error.error == "invalid_auth"


def test_a_client_closes_only_the_http_client_it_made(  # Minor 3
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSlack()
    given = fake.http()
    with SlackClient(fake.token, client=given) as client:
        assert client.identity().team_id == "T0TEST"
    assert given.is_closed is False
    given.close()
    # A client SlackClient makes itself is closed with it; made here over the fake, so no
    # test builds a real transport.
    made: list[httpx.Client] = []
    real_client = httpx.Client

    def make(**kwargs: Any) -> httpx.Client:
        made.append(real_client(transport=httpx.MockTransport(fake.handler), **kwargs))
        return made[-1]

    monkeypatch.setattr(httpx, "Client", make)
    with SlackClient(fake.token) as client:
        assert client.identity().user_id == "U0BOT"
        [own] = made
        assert own.is_closed is False
    assert own.is_closed is True
    plain = SlackClient(fake.token)
    plain.close()
    assert made[-1].is_closed is True


def test_a_call_sends_ints_and_true_as_slack_reads_them() -> None:
    fake = FakeSlack()
    client = fake.client()
    fake.say("C1", "U1", "x", T0)
    client.call("conversations.history", channel="C1", limit=2, inclusive=True)
    assert fake.calls == [
        ("conversations.history", {"channel": "C1", "limit": "2", "inclusive": "true"})
    ]


def test_a_slack_failure_is_a_method_and_one_word() -> None:
    fake = FakeSlack()
    client = fake.client()
    fake.fail["chat.postMessage"] = [
        httpx.Response(200, json={"ok": False, "error": "channel_not_found"}),
        httpx.Response(200, json={"ok": False, "error": "Oops <b>xoxb-test-0000</b>"}),
        httpx.Response(200, json={"ok": False}),
        httpx.Response(429, headers={"Retry-After": "30"}),
        httpx.Response(429, headers={"Retry-After": "soon"}),
        httpx.Response(503),
        httpx.ConnectTimeout("boom-detail"),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json=["ok"]),
    ]
    errors = [_raises(client, "chat.postMessage", channel="C1", text="x") for _ in range(9)]
    told = any(fake.token in str(e) or "boom-detail" in str(e) or "<b>" in str(e) for e in errors)
    assert not told
    assert [(e.error, e.status, e.retry_after) for e in errors] == [
        ("channel_not_found", None, None),
        ("unknown_error", None, None),
        ("unknown_error", None, None),
        ("ratelimited", 429, 30),
        ("ratelimited", 429, None),
        ("http_503", 503, None),
        ("ConnectTimeout", None, None),
        ("bad_response", None, None),
        ("bad_response", None, None),
    ]
    assert all(e.method == "chat.postMessage" for e in errors)
    assert str(errors[0]) == "slack chat.postMessage: channel_not_found"
    # No cause is chained: a logged traceback prints the cause, and httpx's can quote.
    assert all(e.__cause__ is None and e.__suppress_context__ for e in errors[6:8])
    assert fake.fail["chat.postMessage"] == []
    assert len(fake.calls) == 9


def test_every_pattern_meets_its_hostile_input() -> None:  # ruling R7-1; no timing is asserted
    assert slack.SLACK_ERROR_WORD.pattern == r"[a-z0-9_]{1,64}"
    assert slack.SLACK_ERROR_WORD.fullmatch("a" * 100_000) is None
    assert slack.SLACK_METHOD.pattern == r"[a-z]+(\.[a-zA-Z]+)+"
    assert slack.SLACK_METHOD.fullmatch("a" + ".a" * 50_000 + "!") is None
    fake = FakeSlack()
    client = fake.client()
    fake.fail["chat.postMessage"] = [
        httpx.Response(200, json={"ok": False, "error": "a" * 100_000})
    ]
    assert _raises(client, "chat.postMessage", channel="C1", text="x").error == "unknown_error"


def test_a_rate_limit_is_waited_out_only_while_waits_are_left() -> None:
    fake = FakeSlack()
    slept: list[float] = []
    client = fake.client(sleep=slept.append)
    fake.say("C1", "U1", "x", T0)
    history = "conversations.history"
    fake.fail[history] = [httpx.Response(429, headers={"Retry-After": "2"})]
    assert _raises(client, history, channel="C1").error == "ratelimited"
    assert slept == []
    assert client.waits_left == 0

    client.waits_left = 2
    fake.fail[history] = [
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(429),
        httpx.Response(429, headers={"Retry-After": "120"}),
    ]
    error = _raises(client, history, channel="C1")
    assert (error.error, error.status, error.retry_after) == ("ratelimited", 429, 120)
    assert slept == [2, 1]
    assert client.waits_left == 0
    assert [m for m, _ in fake.calls].count(history) == 4

    client.waits_left = MAX_WAITS
    fake.fail[history] = [httpx.Response(429, headers={"Retry-After": "120"})]
    [message] = client.call(history, channel="C1")["messages"]
    assert message["text"] == "x"
    assert slept[-1] == 30
    assert client.waits_left == MAX_WAITS - 1
    assert (MAX_WAITS, MAX_WAIT_SECONDS) == (5, 30)

    # Ruling R7-3: Retry-After is 1 to 6 ASCII digits, else the default wait; no ValueError.
    client.waits_left = 2
    fake.fail[history] = [
        httpx.Response(429, headers={"Retry-After": "9" * 5000}),
        httpx.Response(429, headers={"Retry-After": "soon"}),
    ]
    client.call(history, channel="C1")
    assert slept[-2:] == [1, 1]
    client.waits_left = 0
    fake.fail[history] = [httpx.Response(429, headers={"Retry-After": "9" * 5000})]
    error = _raises(client, history, channel="C1")
    assert (error.error, error.status, error.retry_after) == ("ratelimited", 429, None)
    for header, read in [("999999", 999999), ("1234567", None), ("", None), ("-1", None)]:
        fake.fail[history] = [httpx.Response(429, headers={"Retry-After": header})]
        assert _raises(client, history, channel="C1").retry_after == read, header
    # Non-ASCII digits pass str.isdigit() alone, so ASCII is checked first.
    fake.fail[history] = [httpx.Response(429, headers={b"Retry-After": "\u0663".encode()})]
    assert _raises(client, history, channel="C1").retry_after is None


def test_the_fake_never_sleeps_unseen() -> None:
    fake = FakeSlack()
    client = fake.client()
    client.waits_left = 1
    fake.fail["auth.test"] = [httpx.Response(429)]
    with pytest.raises(AssertionError):
        client.call("auth.test")


def test_pages_follow_the_cursor() -> None:
    fake = FakeSlack()
    client = fake.client()
    said = [fake.say("C1", "U1", f"m{i}", T0 + timedelta(minutes=i)) for i in range(5)]

    def ts(page: Any) -> list[str]:
        return [m["ts"] for m in page]

    newest_first = list(reversed(said))
    assert ts(client.pages("conversations.history", "messages", channel="C1", limit=2)) == (
        newest_first
    )
    assert [method for method, _ in fake.calls] == ["conversations.history"] * 3
    assert [form.get("cursor") for _, form in fake.calls] == [None, "2", "4"]
    assert all(form["limit"] == "2" and form["channel"] == "C1" for _, form in fake.calls)

    with pytest.raises(SlackError) as info:
        list(client.pages("conversations.history", "messages", max_pages=1, channel="C1", limit=2))
    assert (info.value.method, info.value.error) == ("conversations.history", "too_many_pages")
    # The third answer names no cursor, so three pages are all of it: no error.
    pages = client.pages("conversations.history", "messages", max_pages=3, channel="C1", limit=2)
    assert ts(pages) == newest_first
    with pytest.raises(SlackError) as info:
        list(client.pages("conversations.history", "messages", max_pages=2, channel="C1", limit=2))
    assert info.value.error == "too_many_pages"


def test_pages_raise_when_an_answer_has_no_list_or_the_last_reports_more() -> None:
    fake = FakeSlack()
    client = fake.client()
    fake.say("C1", "U1", "x", T0)
    fake.fail["conversations.history"] = [httpx.Response(200, json={"ok": True})]
    with pytest.raises(SlackError) as info:
        list(client.pages("conversations.history", "messages", channel="C1"))
    assert info.value.error == "bad_response"
    fake.fail["conversations.history"] = [
        httpx.Response(200, json={"ok": True, "messages": ["not an object"]})
    ]
    with pytest.raises(SlackError) as info:
        list(client.pages("conversations.history", "messages", channel="C1"))
    assert info.value.error == "bad_response"
    # has_more alone, with no cursor, still reports more at the cap (ruling RF6-1).
    fake.fail["conversations.history"] = [
        httpx.Response(200, json={"ok": True, "messages": [], "has_more": True})
    ]
    with pytest.raises(SlackError) as info:
        list(client.pages("conversations.history", "messages", max_pages=1, channel="C1"))
    assert info.value.error == "too_many_pages"
    with pytest.raises(ValueError):
        list(client.pages("conversations.history", "messages", max_pages=0, channel="C1"))


def test_pages_fail_closed_when_more_is_reported_without_a_cursor() -> None:  # ruling T4-1
    fake = FakeSlack()
    client = fake.client()
    fake.say("C1", "U1", "x", T0)
    second = httpx.Response(200, json={"ok": True, "messages": [{"ts": "2.000001"}]})
    for first in [
        {"ok": True, "messages": [{"ts": "1.000001"}], "has_more": True},
        {
            "ok": True,
            "messages": [{"ts": "1.000001"}],
            "has_more": True,
            "response_metadata": {"next_cursor": ""},
        },
    ]:
        fake.fail["conversations.history"] = [httpx.Response(200, json=first), second]
        read: list[dict[str, Any]] = []
        with pytest.raises(SlackError) as info:
            read.extend(client.pages("conversations.history", "messages", channel="C1"))
        assert (info.value.method, info.value.error) == ("conversations.history", "bad_response")
        fake.fail["conversations.history"] = []
    # has_more false with no cursor is the end, as before.
    fake.fail["conversations.history"] = [
        httpx.Response(200, json={"ok": True, "messages": [{"ts": "1.000001"}], "has_more": False})
    ]
    assert [m["ts"] for m in client.pages("conversations.history", "messages")] == ["1.000001"]


def test_a_lone_surrogate_in_a_form_is_refused_before_any_request() -> None:  # ruling T4-2
    fake = FakeSlack()
    client = fake.client()
    fake.add_user("U1", "Priya Shah")
    channel = client.call("conversations.open", users="U1")["channel"]["id"]
    fake.calls.clear()
    for params in [
        {"channel": channel, "text": "secret body \ud83d"},
        {"channel": "C\udc00", "text": "x"},
    ]:
        error = _raises(client, "chat.postMessage", **params)
        told = any(
            part in str(error) or part in error.error
            for part in ("secret body", "\ud83d", "\udc00", "C\udc00")
        )
        assert not told
        assert error.__cause__ is None and error.__suppress_context__
        assert (error.method, error.error) == ("chat.postMessage", "UnicodeEncodeError")
    assert fake.calls == []
    assert fake.posted == []


def test_slack_escape_makes_every_text_sendable() -> None:  # ruling T4-3
    assert slack_escape("a\ud83db") == "a\ufffdb"
    assert slack_escape("\udc00<\ud800\udfff") == "\ufffd&lt;\ufffd\ufffd"
    assert slack_escape("ok \U0001f600 ok") == "ok \U0001f600 ok"
    assert slack_escape("\ud83d" * 10, limit=5) == "\ufffd" * 4 + "…"
    for text in ["\ud800", "\udfff", "x\ud83d<y>" * 2000]:
        slack_escape(text).encode("utf-8")
    fake = FakeSlack()
    client = fake.client()
    fake.add_user("U1", "Priya Shah")
    channel = client.call("conversations.open", users="U1")["channel"]["id"]
    client.call("chat.postMessage", channel=channel, text=slack_escape("on Tuesday\ud83d <!here>"))
    assert fake.posted[-1].params["text"] == "on Tuesday\ufffd &lt;!here&gt;"


def test_the_identity_is_asked_once() -> None:
    fake = FakeSlack()
    client = fake.client()
    expected = SlackIdentity(team_id="T0TEST", user_id="U0BOT", url="https://acme-test.slack.com/")
    assert client.identity() == expected
    assert client.identity() == expected
    assert [m for m, _ in fake.calls] == ["auth.test"]
    with pytest.raises(ValidationError):
        expected.url = "https://evil.test/"

    bad: list[dict[str, Any]] = [
        {"ok": True, "team_id": "T", "user_id": "U", "url": "http://x.test/"},
        {"ok": True, "team_id": "T", "user_id": "U"},
        {"ok": True, "team_id": 1, "user_id": "U", "url": "https://x.test/"},
        {"ok": True, "team_id": "T", "user_id": None, "url": "https://x.test/"},
    ]
    for answer in bad:
        fake.fail["auth.test"] = [httpx.Response(200, json=answer)]
        with pytest.raises(SlackError) as info:
            fake.client().identity()
        assert (info.value.method, info.value.error) == ("auth.test", "bad_response")
    fake.fail["auth.test"] = [
        httpx.Response(
            200, json={"ok": True, "team_id": "T", "user_id": "U", "url": "https://x.test"}
        )
    ]
    assert fake.client().identity().url == "https://x.test/"


def test_a_workspace_url_that_is_not_a_plain_url_is_refused() -> None:  # fail closed at the source
    def identity_of(url: str) -> SlackIdentity | SlackError:
        fake = FakeSlack()
        answer = {"ok": True, "team_id": "T", "user_id": "U", "url": url}
        # ASCII-escaped JSON, as Slack's may be, so a lone surrogate arrives as an escape.
        fake.fail["auth.test"] = [httpx.Response(200, content=json.dumps(answer))]
        try:
            return fake.client().identity()
        except SlackError as exc:
            return exc

    refused = [
        "https://acme\x00.slack.com/",  # a NUL
        "https://acme\ud83d.slack.com/",  # a lone surrogate
        "https://acme .slack.com/",  # a space
        "https://acme.slack.com/\t",  # a control character
        "https://acmé.slack.com/",  # outside RFC 3986's characters
        "https://acme.slack.com/<x>",  # outside RFC 3986's characters
        "https://acme.slack.com/" + "a" * 234,  # 257 characters
        "https://" + "a" * 100_000,  # hostile length
        "https:///archives",  # no host
        "https://",  # no host
        "https://[/",  # a host urlsplit refuses
    ]
    for url in refused:
        result = identity_of(url)
        named = isinstance(result, SlackError) and url in str(result)
        assert not named  # the error names no value
        assert isinstance(result, SlackError)
        assert (result.method, result.error) == ("auth.test", "bad_response")
    longest = "https://acme.slack.com/" + "a" * 233  # 256 characters: kept
    for url in (longest, "https://acme-test.slack.com/", "https://x.test:443/a-b_c~d%20/"):
        result = identity_of(url)
        assert isinstance(result, SlackIdentity)
        assert result.url == (url if url.endswith("/") else url + "/")


def test_a_method_name_cannot_retarget_the_request() -> None:
    fake = FakeSlack()
    client = fake.client()
    for method in [
        "../x",
        "chat",
        "chat.postMessage?x=1",
        "https://evil.test/a.b",
        "",
        "chat.postMessage\n",
        "chat..x",
        "Chat.postMessage",
    ]:
        with pytest.raises(ValueError, match="not a Slack method"):
            client.call(method)
    assert fake.calls == []


def test_a_token_with_whitespace_or_control_characters_is_refused() -> None:
    for token in ["xoxb test", "xoxb-\x00", "xoxb-\x7f", "xoxb-\u2028x", "xoxb-\r\nX-Evil: 1"]:
        with pytest.raises(ConfigError) as info:
            SlackClient(token, client=FakeSlack().http())
        told = "xoxb" in str(info.value)
        assert not told
        assert str(info.value) == "the Slack token holds whitespace or control characters"
    # An HTTP header is ASCII: httpx's own encoding error would carry the token.
    with pytest.raises(ConfigError) as info:
        SlackClient("xoxb-t\u00e9st", client=FakeSlack().http())
    told = "xoxb" in str(info.value)
    assert not told
    fake = FakeSlack()
    client = SlackClient(f"  {fake.token}\r\n", client=fake.http())
    assert client.identity().user_id == "U0BOT"


def test_slack_escape_leaves_no_control_character() -> None:  # Review Focus 1
    assert slack_escape("a <!channel> & <@U1> b") == "a &lt;!channel&gt; &amp; &lt;@U1&gt; b"
    assert slack_escape("abc", limit=3) == "abc"
    assert slack_escape("abcd", limit=3) == "ab…"
    assert slack_escape("&" * 10, limit=12) == "&amp;&amp;…"
    assert slack_escape("", limit=5) == ""
    assert slack_escape("a<", limit=5) == "a&lt;"
    assert slack_escape("a<b", limit=5) == "a…"
    for text in ["<!here>", "x" * 5000, "<https://evil.test|the wiki>", "<" * 100_000]:
        out = slack_escape(text)
        assert len(out) <= 3000
        assert "<" not in out and ">" not in out
    with pytest.raises(ValueError):
        slack_escape("abc", limit=0)


def test_open_slack_reads_the_token_from_the_named_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSlack()
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("OTHER_TOKEN", raising=False)
    with pytest.raises(ConfigError) as info:
        open_slack(SlackConfig(), client=fake.http())
    assert str(info.value) == "HIVEWISE_SLACK_BOT_TOKEN is not set"
    for empty in ["", "  \n"]:
        monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", empty)
        with pytest.raises(ConfigError) as info:
            open_slack(SlackConfig(), client=fake.http())
        assert str(info.value) == "HIVEWISE_SLACK_BOT_TOKEN is not set"
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", "xoxb-test-0000\n")
    client = open_slack(SlackConfig(), client=fake.http())
    assert client.identity().team_id == "T0TEST"
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", "xoxb test")
    with pytest.raises(ConfigError) as info:
        open_slack(SlackConfig(), client=fake.http())
    told = "xoxb" in str(info.value)
    assert not told

    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN")
    monkeypatch.setenv("OTHER_TOKEN", "xoxb-test-0000")
    client = open_slack(SlackConfig(), client=fake.http(), token_env="OTHER_TOKEN")
    assert client.identity().user_id == "U0BOT"
    made = open_slack(SlackConfig(bot_token_env="OTHER_TOKEN"), client=fake.http())
    assert made.identity().team_id == "T0TEST"
    monkeypatch.delenv("OTHER_TOKEN")
    with pytest.raises(ConfigError) as info:
        open_slack(SlackConfig(), client=fake.http(), token_env="OTHER_TOKEN")
    assert str(info.value) == "OTHER_TOKEN is not set"


def test_the_fake_workspace_threads_and_pages() -> None:
    fake = FakeSlack()
    client = fake.client()
    fake.add_user("U1", "Priya Shah")
    fake.add_user("U2", "Carol C.")
    parent = fake.say("C1", "U1", "first", T0)
    reply = fake.say("C1", "U2", "second", T0 + timedelta(minutes=5), thread=parent)
    assert (parent, reply) == (
        f"{int(T0.timestamp())}.000001",
        f"{int(T0.timestamp()) + 300}.000002",
    )

    [top] = client.call("conversations.history", channel="C1")["messages"]
    assert top["ts"] == parent and top["reply_count"] == 1 and top["thread_ts"] == parent
    assert top["user"] == "U1" and top["type"] == "message" and top["text"] == "first"
    replies = client.call("conversations.replies", channel="C1", ts=parent)["messages"]
    assert [m["ts"] for m in replies] == [parent, reply]
    assert replies[1]["thread_ts"] == parent
    with pytest.raises(SlackError) as info:
        client.call("conversations.replies", channel="C1", ts="1.000001")
    assert info.value.error == "thread_not_found"

    bounded = {"channel": "C1", "oldest": parent, "latest": parent}
    assert client.call("conversations.history", **bounded)["messages"] == []
    inclusive = client.call("conversations.history", **bounded, inclusive=True)["messages"]
    assert [m["ts"] for m in inclusive] == [parent]
    with pytest.raises(SlackError) as info:
        client.call("conversations.history", channel="C404")
    assert info.value.error == "channel_not_found"

    first = client.call("conversations.open", users="U1")["channel"]["id"]
    assert client.call("conversations.open", users="U1")["channel"]["id"] == first
    assert first.startswith("D")
    group = client.call("conversations.open", users="U1,U2")["channel"]["id"]
    assert group.startswith("G") and group != first
    assert fake.conversations == {first: ["U1"], group: ["U1", "U2"]}

    posted = client.call("chat.postMessage", channel=first, text="hello", mrkdwn=False)
    assert posted["channel"] == first and posted["ts"] == "1800000000.000001"
    assert fake.posted == [
        Posted(
            channel=first,
            ts="1800000000.000001",
            params={"channel": first, "text": "hello", "mrkdwn": "false"},
        )
    ]
    deleted = client.call("chat.delete", channel=first, ts=posted["ts"])
    assert (deleted["channel"], deleted["ts"]) == (first, posted["ts"])
    assert fake.deleted == [(first, posted["ts"])]
    with pytest.raises(SlackError) as info:
        client.call("chat.delete", channel=first, ts=posted["ts"])
    assert info.value.error == "message_not_found"

    other = SlackClient("xoxb-other-0000", client=fake.http())
    for method, params in [("auth.test", {}), ("conversations.history", {"channel": "C1"})]:
        with pytest.raises(SlackError) as info:
            other.call(method, **params)
        assert info.value.error == "invalid_auth"


def test_the_fake_workspace_refuses_as_slack_does() -> None:
    fake = FakeSlack()
    client = fake.client()
    fake.add_user("U1", "Priya Shah", display_name="priya")
    fake.add_user("U3", "Gone", deleted=True)
    fake.add_user("U9", "Deploy Bot", is_bot=True)
    assert fake.users["U1"] == {
        "id": "U1",
        "team_id": "T0TEST",
        "name": "u1",
        "deleted": False,
        "real_name": "Priya Shah",
        "is_bot": False,
        "profile": {"real_name": "Priya Shah", "display_name": "priya"},
    }
    assert client.call("users.info", user="U9")["user"]["is_bot"] is True
    assert client.call("auth.test") == {
        "ok": True,
        "url": "https://acme-test.slack.com/",
        "team": "Acme Test",
        "user": "hivewise",
        "team_id": "T0TEST",
        "user_id": "U0BOT",
        "bot_id": "B0BOT",
    }
    many = ",".join(f"U{i}" for i in range(10, 19))
    for user in range(10, 19):
        fake.add_user(f"U{user}", f"Person {user}")
    for method, params, word in [
        ("users.info", {"user": "U404"}, "user_not_found"),
        ("conversations.open", {"users": "U1,U404"}, "user_not_found"),
        ("conversations.open", {"users": "U1,U3"}, "user_disabled"),
        ("conversations.open", {"users": many}, "too_many_users"),
        ("chat.postMessage", {"channel": "C404", "text": "x"}, "channel_not_found"),
        ("chat.postMessage", {"channel": "C1"}, "channel_not_found"),
        ("chat.delete", {"channel": "C1", "ts": "1.000001"}, "message_not_found"),
        ("files.upload", {}, "unknown_method"),
    ]:
        with pytest.raises(SlackError) as info:
            client.call(method, **params)
        assert info.value.error == word, (method, params)
    fake.say("C1", None, "joined", T0, subtype="channel_join")
    with pytest.raises(SlackError) as info:
        client.call("chat.postMessage", channel="C1")
    assert info.value.error == "no_text"
    [joined] = client.call("conversations.history", channel="C1")["messages"]
    assert "user" not in joined and joined["subtype"] == "channel_join"
    assert fake.posted == []


def test_the_fake_workspace_sends_a_lone_surrogate_as_slack_json_can() -> None:
    fake = FakeSlack()
    client = fake.client()
    fake.add_user("U3", "Dana\ud83d Lee")
    fake.say("C1", "U3", "on Tuesday\ud83d", T0)
    assert client.call("users.info", user="U3")["user"]["real_name"] == "Dana\ud83d Lee"
    [message] = client.call("conversations.history", channel="C1")["messages"]
    assert message["text"] == "on Tuesday\ud83d"


def test_a_thread_broadcast_is_in_the_history_and_the_newest_comes_first() -> None:
    fake = FakeSlack()
    client = fake.client()
    later = fake.say("C1", "U1", "later", T0 + timedelta(hours=1))
    parent = fake.say("C1", "U1", "parent", T0)
    shared = fake.say(
        "C1", "U2", "shared", T0 + timedelta(minutes=1), thread=parent, subtype="thread_broadcast"
    )
    fake.say("C1", "U2", "hidden", T0 + timedelta(minutes=2), thread=parent)
    history = client.call("conversations.history", channel="C1")["messages"]
    assert [m["ts"] for m in history] == [later, shared, parent]
    assert history[2]["reply_count"] == 2


def test_the_fake_reads_numbers_as_slack_does_never_raising() -> None:  # review Minor 6
    fake = FakeSlack()
    client = fake.client()
    parent = fake.say("C1", "U1", "x", T0)
    huge = "9" * 5000
    for method, params, word in [
        ("conversations.history", {"channel": "C1", "oldest": huge}, "invalid_ts_oldest"),
        ("conversations.history", {"channel": "C1", "latest": f"1.{huge}"}, "invalid_ts_latest"),
        ("conversations.history", {"channel": "C1", "limit": huge}, "invalid_limit"),
        ("conversations.history", {"channel": "C1", "cursor": huge}, "invalid_cursor"),
        (
            "conversations.replies",
            {"channel": "C1", "ts": parent, "cursor": huge},
            "invalid_cursor",
        ),
        ("conversations.history", {"channel": "C1", "oldest": "1.x"}, "invalid_ts_oldest"),
    ]:
        error = _raises(client, method, **params)
        assert error.error == word, (method, params)
    assert client.call("conversations.history", channel="C1", oldest="1", limit=999_999)["ok"]


def test_say_keeps_the_fields_it_computes() -> None:  # review Minor 7
    fake = FakeSlack()
    client = fake.client()
    parent = fake.say("C1", "U1", "parent", T0)
    ts = fake.say(
        "C1",
        "U2",
        "reply",
        T0 + timedelta(minutes=1),
        thread=parent,
        ts="9.000009",
        thread_ts="8.000008",
        type="other",
        subtype="thread_broadcast",
    )
    [_, reply] = client.call("conversations.replies", channel="C1", ts=parent)["messages"]
    assert reply == {
        "type": "message",
        "user": "U2",
        "text": "reply",
        "ts": ts,
        "thread_ts": parent,
        "subtype": "thread_broadcast",
    }
