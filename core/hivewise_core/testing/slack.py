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
from collections.abc import Callable
from datetime import datetime
from typing import Any, ClassVar
from urllib.parse import parse_qsl

import httpx
from pydantic import BaseModel

from hivewise_core.slack import SLACK_API, SlackClient

_API = httpx.URL(SLACK_API)
_DEFAULT_LIMIT = 100
_MAX_LIMIT = 1000
_MAX_CONVERSATION_USERS = 8
# The most digits the fake reads as a number, as R7-3 caps Retry-After: int() raises
# past 4,300 digits, and a fake that raised would not answer as Slack does.
_MAX_DIGITS = 20
# The fields `say` computes; an `extra` of the same name never overwrites one.
_COMPUTED = frozenset({"type", "user", "text", "ts", "thread_ts"})


class Posted(BaseModel):
    """A message `chat.postMessage` took: its conversation, its ts, and the form as sent."""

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
    """One workspace: its users, its channels' messages, the conversations opened, and what
    was posted and deleted. `calls` records the method and form of every request, in order,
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
        self.posted: list[Posted] = []
        self.deleted: list[tuple[str, str]] = []
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.fail: dict[str, list[httpx.Response | Exception]] = {}
        self._said = 0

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

    def _post(self, form: dict[str, str]) -> dict[str, Any]:
        channel = form.get("channel", "")
        if channel not in self.conversations and channel not in self.channels:
            raise _Refused("channel_not_found")
        if not form.get("text"):
            raise _Refused("no_text")
        ts = f"1800000000.{len(self.posted) + 1:06d}"
        self.posted.append(Posted(channel=channel, ts=ts, params=form))
        return {"channel": channel, "ts": ts}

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
        "chat.postMessage": _post,
        "chat.delete": _delete,
    }


def _page(key: str, items: list[dict[str, Any]], form: dict[str, str]) -> dict[str, Any]:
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
