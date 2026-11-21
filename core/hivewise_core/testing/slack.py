"""An in-memory Slack workspace for tests, answering the Web API through
`httpx.MockTransport`. No test calls Slack, and none opens a socket.

Every answer is HTTP 200 with `json.dumps(answer)` as its body, ASCII-escaped as Slack's JSON
may be, so a lone surrogate in a name or a text reaches the client as a `\\ud83d` escape.
`httpx.Response(json=...)` is not used: httpx 0.28.1 encodes it as UTF-8, which raises on a
lone surrogate.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlencode

import httpx
from pydantic import BaseModel

from hivewise_core.slack import SLACK_API, SlackClient, request_signature

_API = httpx.URL(SLACK_API)
_DEFAULT_LIMIT = 100
_MAX_LIMIT = 1000
_MAX_CONVERSATION_USERS = 8
# The most digits the fake reads as a number, as R7-3 caps Retry-After: int() raises
# past 4,300 digits, and a fake that raised would not answer as Slack does.
_MAX_DIGITS = 20
# The fields `say` computes; an `extra` of the same name never overwrites one.
_COMPUTED = frozenset({"type", "user", "text", "ts", "thread_ts"})

# The fake app's signing secret: synthetic, as every test value is.
SIGNING_SECRET = "slack-signing-secret-0000"
# What `conversations.info` shows for a channel `channel_info` leaves out: private and
# shared with no one. A test replaces a channel's entry to change or drop a flag. Read-only:
# a test copies it (`{**PRIVATE_UNSHARED, ...}`), so none changes what another's channel shows.
PRIVATE_UNSHARED: Mapping[str, Any] = MappingProxyType(
    {
        "is_private": True,
        "is_shared": False,
        "is_ext_shared": False,
        "is_org_shared": False,
        "is_pending_ext_shared": False,
    }
)
# The synthetic parts of a request Slack sends. No test ever calls a response_url.
_APP_ID = "A0APP"
_TEAM_DOMAIN = "acme-test"
_COMMAND_RESPONSE_URL = "https://hooks.slack.example/commands/T0TEST/1/synthetic"
_ACTION_RESPONSE_URL = "https://hooks.slack.example/actions/T0TEST/1/synthetic"
_TRIGGER_ID = "1000000000001.1000000000.synthetic"
_ACTION_MESSAGE_TS = "1800000000.000001"
_ACTION_BLOCK_ID = "hw_block"


class Posted(BaseModel):
    """A message `chat.postMessage` or `chat.postEphemeral` took: its conversation, its ts,
    and the form as sent."""

    channel: str
    ts: str
    params: dict[str, str]


class _Refused(Exception):
    """Slack's answer `{"ok": false, "error": word}`."""

    def __init__(self, word: str) -> None:
        super().__init__(word)
        self.word = word


def _ts_key(ts: str, word: str = "invalid_ts") -> tuple[int, int]:
    """A ts as the pair of its two integers: "1700000000.000002" is (1700000000, 2)."""
    seconds, _, fraction = ts.partition(".")
    if not _digits(seconds) or (fraction and not _digits(fraction)):
        raise _Refused(word)
    return int(seconds), int(fraction or "0")


def _digits(text: str) -> bool:
    """1 to `_MAX_DIGITS` ASCII digits, checked before any `int()`."""
    return 1 <= len(text) <= _MAX_DIGITS and text.isascii() and text.isdigit()


def _never_sleep(seconds: float) -> None:
    raise AssertionError(f"a test client slept {seconds}s unseen; pass sleep=")


class FakeSlack:
    """One workspace: its users, its channels' messages, members and flags, the
    conversations opened, and what was posted (to a channel, or ephemerally to one member)
    and deleted. `calls` records the method and form of every request, in order,
    never its header. `fail[method]` entries are answered (a response) or raised (an
    exception) once each, in turn, after the call is recorded."""

    token: ClassVar[str] = "xoxb-test-0000"
    team_id: ClassVar[str] = "T0TEST"
    bot_user_id: ClassVar[str] = "U0BOT"
    url: ClassVar[str] = "https://acme-test.slack.com/"

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.channels: dict[str, list[dict[str, Any]]] = {}
        self.conversations: dict[str, list[str]] = {}
        # A channel's members, as `conversations.members` lists them. A channel with none
        # set takes any post, as before members were kept.
        self.members: dict[str, list[str]] = {}
        # A channel's flags as `conversations.info` shows them; a channel left out is
        # PRIVATE_UNSHARED.
        self.channel_info: dict[str, dict[str, Any]] = {}
        self.posted: list[Posted] = []
        self.ephemeral: list[Posted] = []
        self.deleted: list[tuple[str, str]] = []
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.fail: dict[str, list[httpx.Response | Exception]] = {}
        self._said = 0

    def join(self, channel: str, *users: str) -> None:
        """`users` join `channel`, which is created when new; each is listed once."""
        self.channels.setdefault(channel, [])
        members = self.members.setdefault(channel, [])
        for user in users:
            if user not in members:
                members.append(user)

    def add_user(
        self,
        user_id: str,
        real_name: str,
        *,
        display_name: str = "",
        is_bot: bool = False,
        deleted: bool = False,
    ) -> None:
        self.users[user_id] = {
            "id": user_id,
            "team_id": self.team_id,
            "name": user_id.lower(),
            "deleted": deleted,
            "real_name": real_name,
            "is_bot": is_bot,
            "profile": {"real_name": real_name, "display_name": display_name},
        }

    def say(
        self,
        channel: str,
        user: str | None,
        text: str,
        at: datetime,
        *,
        thread: str | None = None,
        **extra: Any,
    ) -> str:
        """A message in `channel` (created when new) at `at`, a reply in `thread` when
        given; its ts, whose fraction counts the workspace's messages from 1."""
        self._said += 1
        ts = f"{int(at.timestamp())}.{self._said:06d}"
        message: dict[str, Any] = {"type": "message"}
        if user is not None:
            message["user"] = user
        message |= {"text": text, "ts": ts}
        message |= {key: value for key, value in extra.items() if key not in _COMPUTED}
        messages = self.channels.setdefault(channel, [])
        if thread is not None:
            message["thread_ts"] = thread
            for parent in messages:
                if parent["ts"] == thread:
                    parent["thread_ts"] = thread
                    parent["reply_count"] = parent.get("reply_count", 0) + 1
        messages.append(message)
        return ts

    def http(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def client(self, *, sleep: Callable[[float], None] | None = None) -> SlackClient:
        """A client of this workspace. Without `sleep`, a wait raises AssertionError, so no
        test ever sleeps unseen."""
        return SlackClient(self.token, client=self.http(), sleep=sleep or _never_sleep)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host) != (_API.scheme, _API.host) or not url.path.startswith(_API.path):
            raise AssertionError("a request off Slack's API host")
        method = url.path.removeprefix(_API.path)
        form = dict(parse_qsl(request.content.decode("utf-8"), keep_blank_values=True))
        self.calls.append((method, form))
        queue = self.fail.get(method)
        if queue:
            failure = queue.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return _json({"ok": False, "error": "invalid_auth"})
        answer = self._METHODS.get(method)
        if answer is None:
            return _json({"ok": False, "error": "unknown_method"})
        try:
            return _json({"ok": True, **answer(self, form)})
        except _Refused as refused:
            return _json({"ok": False, "error": refused.word})

    def _auth_test(self, form: dict[str, str]) -> dict[str, Any]:
        return {
            "url": self.url,
            "team": "Acme Test",
            "user": "hivewise",
            "team_id": self.team_id,
            "user_id": self.bot_user_id,
            "bot_id": "B0BOT",
        }

    def _users_info(self, form: dict[str, str]) -> dict[str, Any]:
        user = self.users.get(form.get("user", ""))
        if user is None:
            raise _Refused("user_not_found")
        return {"user": user}

    def _history(self, form: dict[str, str]) -> dict[str, Any]:
        messages = self.channels.get(form.get("channel", ""))
        if messages is None:
            raise _Refused("channel_not_found")
        inclusive = form.get("inclusive") == "true"
        oldest = _ts_key(form["oldest"], "invalid_ts_oldest") if "oldest" in form else None
        latest = _ts_key(form["latest"], "invalid_ts_latest") if "latest" in form else None

        def within(key: tuple[int, int]) -> bool:
            if oldest is not None and (key < oldest or (key == oldest and not inclusive)):
                return False
            return latest is None or key < latest or (key == latest and inclusive)

        top = [
            m
            for m in messages
            if (
                "thread_ts" not in m
                or m["thread_ts"] == m["ts"]
                or m.get("subtype") == "thread_broadcast"
            )
            and within(_ts_key(m["ts"]))
        ]
        top.sort(key=lambda m: _ts_key(m["ts"]), reverse=True)
        return _page("messages", top, form)

    def _replies(self, form: dict[str, str]) -> dict[str, Any]:
        messages = self.channels.get(form.get("channel", ""))
        if messages is None:
            raise _Refused("channel_not_found")
        ts = form.get("ts", "")
        thread = [m for m in messages if ts in (m["ts"], m.get("thread_ts"))]
        if not thread:
            raise _Refused("thread_not_found")
        thread.sort(key=lambda m: _ts_key(m["ts"]))
        return _page("messages", thread, form)

    def _open(self, form: dict[str, str]) -> dict[str, Any]:
        """The conversation of the listed users: "D" (one user) or "G" (several), then the
        first 8 hex characters of the SHA-256 of the `users` string, upper-cased so the id
        has Slack's own shape (`[A-Z0-9]`, as every Slack id pattern in Hivewise expects;
        approved in review, Minor 5). The same `users` string opens the same id again."""
        users = form.get("users", "")
        ids = users.split(",")
        for user_id in ids:
            if user_id not in self.users:
                raise _Refused("user_not_found")
        if any(self.users[user_id]["deleted"] for user_id in ids):
            raise _Refused("user_disabled")
        if len(ids) > _MAX_CONVERSATION_USERS:
            raise _Refused("too_many_users")
        digest = hashlib.sha256(users.encode("utf-8")).hexdigest()[:8].upper()
        conversation = ("D" if len(ids) == 1 else "G") + digest
        self.conversations[conversation] = ids
        return {"channel": {"id": conversation}}

    def _known(self, form: dict[str, str]) -> str:
        """The form's channel when it is a channel or an opened conversation."""
        channel = form.get("channel", "")
        if channel not in self.conversations and channel not in self.channels:
            raise _Refused("channel_not_found")
        return channel

    def _post(self, form: dict[str, str]) -> dict[str, Any]:
        channel = self._known(form)
        members = self.members.get(channel)
        if members is not None and self.bot_user_id not in members:
            raise _Refused("not_in_channel")
        if not form.get("text"):
            raise _Refused("no_text")
        ts = f"1800000000.{len(self.posted) + 1:06d}"
        self.posted.append(Posted(channel=channel, ts=ts, params=form))
        return {"channel": channel, "ts": ts}

    def _post_ephemeral(self, form: dict[str, str]) -> dict[str, Any]:
        channel = self._known(form)
        user = form.get("user", "")
        members = self.members.get(channel)
        listed = self.conversations.get(channel)
        if (members is not None and user not in members) or (
            listed is not None and user not in listed
        ):
            raise _Refused("user_not_in_channel")
        if not form.get("text"):
            raise _Refused("no_text")
        ts = f"1800000001.{len(self.ephemeral) + 1:06d}"
        self.ephemeral.append(Posted(channel=channel, ts=ts, params=form))
        return {"message_ts": ts}

    def _members(self, form: dict[str, str]) -> dict[str, Any]:
        channel = form.get("channel", "")
        if channel not in self.channels:
            raise _Refused("channel_not_found")
        return _page("members", self.members.get(channel, []), form)

    def _info(self, form: dict[str, str]) -> dict[str, Any]:
        channel = self._known(form)
        return {"channel": {"id": channel, **self.channel_info.get(channel, PRIVATE_UNSHARED)}}

    def _delete(self, form: dict[str, str]) -> dict[str, Any]:
        channel, ts = form.get("channel", ""), form.get("ts", "")
        posted = any(p.channel == channel and p.ts == ts for p in self.posted)
        if not posted or (channel, ts) in self.deleted:
            raise _Refused("message_not_found")
        self.deleted.append((channel, ts))
        return {"channel": channel, "ts": ts}

    _METHODS: ClassVar[dict[str, Callable[[FakeSlack, dict[str, str]], dict[str, Any]]]] = {
        "auth.test": _auth_test,
        "users.info": _users_info,
        "conversations.history": _history,
        "conversations.replies": _replies,
        "conversations.open": _open,
        "conversations.members": _members,
        "conversations.info": _info,
        "chat.postMessage": _post,
        "chat.postEphemeral": _post_ephemeral,
        "chat.delete": _delete,
    }


def _page(key: str, items: list[Any], form: dict[str, str]) -> dict[str, Any]:
    """`limit` of `items` (default 100) from the offset `cursor` names (none is 0), with
    `has_more` and the next offset as `response_metadata.next_cursor` ("" at the end)."""
    limit_text, cursor = form.get("limit", str(_DEFAULT_LIMIT)), form.get("cursor", "0")
    if not _digits(limit_text):
        raise _Refused("invalid_limit")
    if not _digits(cursor):
        raise _Refused("invalid_cursor")
    limit = max(1, min(int(limit_text), _MAX_LIMIT))
    start = int(cursor)
    end = start + limit
    has_more = end < len(items)
    return {
        key: items[start:end],
        "has_more": has_more,
        "response_metadata": {"next_cursor": str(end) if has_more else ""},
    }


def _json(answer: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200, content=json.dumps(answer), headers={"Content-Type": "application/json"}
    )


def signed(body: bytes, *, at: datetime, secret: str = SIGNING_SECRET) -> dict[str, str]:
    """The two headers Slack signs `body` with at `at`, under `secret`."""
    timestamp = str(int(at.timestamp()))
    return {
        "X-Slack-Request-Timestamp": timestamp,
        "X-Slack-Signature": request_signature(secret.encode("utf-8"), timestamp, body),
    }


def command_body(
    text: str,
    *,
    user: str,
    channel: str = "C0PLATFORM",
    team: str = FakeSlack.team_id,
    command: str = "/kb",
) -> bytes:
    """The URL-encoded form Slack posts for a slash command."""
    return urlencode(
        {
            "team_id": team,
            "team_domain": _TEAM_DOMAIN,
            "channel_id": channel,
            "user_id": user,
            "command": command,
            "text": text,
            "api_app_id": _APP_ID,
            "response_url": _COMMAND_RESPONSE_URL,
            "trigger_id": _TRIGGER_ID,
        }
    ).encode("ascii")


def mention_body(
    text: str,
    *,
    user: str,
    channel: str,
    ts: str,
    thread_ts: str | None = None,
    event_id: str = "Ev0001",
    team: str = FakeSlack.team_id,
    **event: Any,
) -> bytes:
    """The Events API body Slack posts for an `app_mention`; `event`'s extras are laid
    over the event's own fields."""
    mention: dict[str, Any] = {
        "type": "app_mention",
        "user": user,
        "text": text,
        "ts": ts,
        "channel": channel,
        "event_ts": ts,
    }
    if thread_ts is not None:
        mention["thread_ts"] = thread_ts
    mention |= event
    seconds, _, _ = ts.partition(".")
    envelope = {
        "type": "event_callback",
        "team_id": team,
        "api_app_id": _APP_ID,
        "event": mention,
        "event_id": event_id,
        "event_time": int(seconds) if _digits(seconds) else 0,
    }
    return json.dumps(envelope).encode("utf-8")


def action_body(
    value: str,
    *,
    user: str,
    channel: str,
    team: str = FakeSlack.team_id,
    action_id: str = "hw_0",
) -> bytes:
    """The URL-encoded form Slack posts when a button is pressed: one `payload` field,
    a `block_actions` JSON."""
    payload = {
        "type": "block_actions",
        "user": {"id": user, "team_id": team},
        "team": {"id": team, "domain": _TEAM_DOMAIN},
        "api_app_id": _APP_ID,
        "container": {
            "type": "message",
            "message_ts": _ACTION_MESSAGE_TS,
            "channel_id": channel,
            "is_ephemeral": False,
        },
        "channel": {"id": channel},
        "response_url": _ACTION_RESPONSE_URL,
        "trigger_id": _TRIGGER_ID,
        "actions": [
            {
                "type": "button",
                "action_id": action_id,
                "block_id": _ACTION_BLOCK_ID,
                "value": value,
            }
        ],
    }
    return urlencode({"payload": json.dumps(payload)}).encode("ascii")
