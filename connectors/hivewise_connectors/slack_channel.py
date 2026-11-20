"""The Slack connector: one channel, read as one document per UTC channel-day.

A channel-day is harvested once, `SETTLE` after it ends: its top-level messages
(`conversations.history`) and every reply of each thread it starts (`conversations.replies`,
whatever day the reply was said), ordered by thread and then by time. A reply added after the
harvest is not read. The cursor names the last day fully read.

- **Speech only as segments.** Each kept message is one `Segment`: its author's name as
  `users.info` gives it (never a person id), its text as people read it (`slack_plain`), and its
  author's Slack id, by which alone core links it to a person (ruling R2-1).
- **No name written into the text** (ruling RF1-1). A user mention is `[REDACTED:name]`, a user
  group `@group`, a channel `#channel`, every `|label` discarded; every name an author or a
  mentioned user has is a participant, so the name rule masks it wherever else it is typed.
- **A bot's words are never harvested.** A message with a `bot_id`, a `subtype` other than
  `thread_broadcast` or `file_share`, no `user`, the app's own user or a user whose `is_bot` is
  true is dropped.
- **Names enter bounded** (ruling RF4-1): every name field is cut to `SPEAKER_NAME_MAX`
  characters where it is read, before it is cached, a speaker or a participant.
- **A day is harvested whole or not at all** (rulings RF3-1, RF5-2 and RF6-1). Every read of a
  day is buffered and its document built only once all of them finish. A day past a bound
  (`bounds.MAX_SEGMENTS` kept messages, `bounds.MAX_SPEAKERS` author names,
  `MAX_THREADS_PER_DAY` replies requests, `MAX_USERS_PER_DAY` distinct users, or a history or
  thread read whose `MAX_PAGES`-th page still reports more) raises `DocumentTooLarge` before the
  request or lookup past it; the day gives no document, is counted in `FetchResult.ignored`,
  is logged by the type alone, and still moves the cursor.
- **One guard per message** (ruling R9-2): any `Exception` one message raises, but a Slack
  error, a `ConnectorError` or a `DocumentTooLarge`, skips that message alone, counted and
  logged by its type.
- **Rate limits are waited out, per run** (ruling RF5-1). Each harvest run (the fetches that
  share one `now`) may wait out `MAX_WAITS` HTTP 429 answers. A Slack failure after a day was
  built returns the days built, and the next fetch of that run, from their cursor, raises it
  with no Slack call; with none built it raises at once. Either is `ConnectorError` naming the
  method and Slack's word.

Every stage is O(n) in time and memory, n bounded by `bounds.MAX_SEGMENTS` kept messages and
Slack's own message size (ruling RF4-1). The only patterns are the three module constants
below, used as their comments say (ruling R7-1).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx

from hivewise_core.config import SlackConfig, SourceConfig
from hivewise_core.connectors import Document, FetchResult, Segment
from hivewise_core.errors import ConfigError, ConnectorError
from hivewise_core.privacy import bounds
from hivewise_core.privacy.bounds import DocumentTooLarge
from hivewise_core.privacy.redact import mask
from hivewise_core.privacy.speakers import SPEAKER_NAME_MAX
from hivewise_core.slack import MAX_WAITS, SlackClient, SlackError, SlackIdentity, open_slack

__all__ = [
    "BACKFILL_MAX",
    "CHANNEL_ID",
    "MAX_EMPTY_DAYS",
    "MAX_PAGES",
    "MAX_THREADS_PER_DAY",
    "MAX_USERS_PER_DAY",
    "MENTION_ID",
    "PAGE",
    "SETTLE",
    "SLACK_TOKEN",
    "SlackChannelConnector",
    "build_slack",
    "slack_plain",
]

logger = logging.getLogger(__name__)

# Every one is read as a module global when a day is read, so a test may patch it.
SETTLE = timedelta(hours=1)
MAX_EMPTY_DAYS = 31  # days one fetch reads at most
PAGE = 200  # messages asked for per history or replies page
MAX_PAGES = 50  # pages per history read, and per thread's replies read
BACKFILL_MAX = 90
MAX_THREADS_PER_DAY = 50  # conversations.replies requests per day, every page one
MAX_USERS_PER_DAY = 100  # distinct authors and mentioned users per day

# A Slack markup token. Used only as `SLACK_TOKEN.sub(<a function of the match>, text)`: a
# token holds no `<`, so each start stops at the next `<`. Verified 2026-11-20: linear.
SLACK_TOKEN = re.compile(r"<([^<>]*)>")
# A channel id, used only as `.fullmatch` (a `$` would let a trailing newline through).
# Verified 2026-11-20: linear.
CHANNEL_ID = re.compile(r"[CG][A-Z0-9]{2,20}")
# A user id in a mention's target, used only as `.fullmatch`. Verified 2026-11-20: linear.
MENTION_ID = re.compile(r"[UW][A-Z0-9]{1,20}")

_KEPT_SUBTYPES = frozenset({"thread_broadcast", "file_share"})
_NOT_VISIBLE = frozenset({"user_not_found", "user_not_visible"})
_OPTIONS = frozenset({"channel", "backfill_days", "token_env"})
_BACKFILL_DIGITS = 3
_DAY = timedelta(days=1)
_DAY_SECONDS = 86_400

type _TsKey = tuple[int, int]


def _plain_token(match: re.Match[str]) -> str:
    target, _, label = match.group(1).partition("|")
    if target.startswith("@"):
        return mask("name")
    if target.startswith("#"):
        return "#channel"
    if target.startswith("!"):
        word = target[1:].partition("^")[0]
        if word == "subteam":
            return "@group"
        return label if label else f"@{word}"
    if label and label != target:
        return f"{label} ({target})"
    return target


def slack_plain(text: str) -> str:
    """A message's text as people read it, with no name written into it (ruling RF1-1).

    A user mention (`<@U…>`, `<@U…|label>`) is `[REDACTED:name]`, a channel (`<#C…>`,
    `<#C…|name>`) `#channel` and a user group (`<!subteam^…>`) `@group`, each label discarded;
    any other `<!word>` or `<!word^…>` is its label when it has one, else `@word`; any other
    token is `label (target)` when it has a label that differs from its target, else its
    target. Then `&lt;`, `&gt;` and `&amp;` are unescaped, in that order."""
    plain = SLACK_TOKEN.sub(_plain_token, text)
    return plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _mentioned(text: str) -> list[str]:
    """The user ids a message's raw text mentions, each once in order: the targets, `@`
    stripped and before any `|`, that `MENTION_ID` matches in full. Any other target is no
    user and asks nothing."""
    found: dict[str, None] = {}

    def collect(match: re.Match[str]) -> str:
        target = match.group(1).partition("|")[0]
        if target.startswith("@") and MENTION_ID.fullmatch(target[1:]) is not None:
            found[target[1:]] = None
        return ""

    SLACK_TOKEN.sub(collect, text)
    return list(found)


def _cut(value: object) -> str:
    """A name field as it enters (ruling RF4-1): stripped and cut to `SPEAKER_NAME_MAX`; a
    value that is not a string is empty."""
    return value.strip()[:SPEAKER_NAME_MAX] if isinstance(value, str) else ""


@dataclass(frozen=True)
class _User:
    """What one `users.info` answer gives: the name, whether it is a bot, and the three name
    fields `participants` reads, each cut, the empty left out."""

    name: str | None
    is_bot: bool
    names: tuple[str, ...]


_UNSEEN = _User(name=None, is_bot=False, names=())


def _read_user(answer: dict[str, Any]) -> _User:
    user = answer.get("user")
    if not isinstance(user, dict):
        raise SlackError("users.info", "bad_response")
    profile = user.get("profile")
    profile = profile if isinstance(profile, dict) else {}
    fields = (
        _cut(user.get("real_name")),
        _cut(profile.get("real_name")),
        _cut(profile.get("display_name")),
    )
    names = tuple(field for field in fields if field)
    return _User(name=names[0] if names else None, is_bot=user.get("is_bot") is True, names=names)


def _ts_key(ts: object) -> _TsKey:
    """A ts as its two integers, "1790845200.000001" as (1790845200, 1), split with
    `str.split`. Anything else raises `ValueError`, which the message's guard catches."""
    if not isinstance(ts, str):
        raise ValueError("a ts is not a string")
    seconds, fraction = ts.split(".")
    for part in (seconds, fraction):
        if not (part.isascii() and part.isdigit()):
            raise ValueError("a ts is not two decimals")
    return int(seconds), int(fraction)


def _next_cursor(answer: dict[str, Any]) -> str | None:
    meta = answer.get("response_metadata")
    cursor = meta.get("next_cursor") if isinstance(meta, dict) else None
    return cursor if isinstance(cursor, str) and cursor else None


def _day_cursor(day: date) -> str:
    return json.dumps({"day": day.isoformat()})


def _read_cursor(cursor: str) -> date:
    try:
        loaded = json.loads(cursor)
        text = loaded["day"]
        if not isinstance(text, str):
            raise ValueError("not a day")
        day = date.fromisoformat(text)
        if day.isoformat() != text:
            raise ValueError("not a day")
    except Exception:
        raise ConnectorError("slack:cursor") from None
    return day


@dataclass
class _Kept:
    group: _TsKey
    key: _TsKey
    ts: str
    at: datetime
    segment: Segment


class _DayRead:
    """One channel-day's reads, buffered: its document is built only once every read ends."""

    def __init__(
        self, connector: SlackChannelConnector, day: date, identity: SlackIdentity
    ) -> None:
        self.connector = connector
        self.day = day
        self.identity = identity
        self.start = int(datetime.combine(day, time(), UTC).timestamp())
        self.seen: set[str] = set()
        self.threads: list[tuple[str, _TsKey]] = []
        self.users: set[str] = set()
        self.speakers: set[str] = set()
        self.kept: list[_Kept] = []
        self.participants: dict[str, None] = {}
        self.replies = 0
        self.ignored = 0

    @property
    def channel(self) -> str:
        return self.connector.channel

    def read(self, now: datetime) -> Document | None:
        """The day's document, or None when it keeps no message. Raises `SlackError` and
        `DocumentTooLarge`; either leaves nothing of the day built."""
        history = self._pages(
            "conversations.history",
            oldest=f"{self.start}.000000",
            latest=f"{self.start + _DAY_SECONDS - 1}.999999",
            inclusive=True,
        )
        for message in history:
            self._guarded(message, None)
        for ts, group in self.threads:
            for message in self._pages("conversations.replies", count=self._count_reply, ts=ts):
                self._guarded(message, group)
        if not self.kept:
            return None
        first = min(self.kept, key=lambda kept: kept.key)
        latest = max(kept.at for kept in self.kept)
        ordered = sorted(self.kept, key=lambda kept: (kept.group, kept.key))
        return Document(
            connector="slack",
            link=f"{self.identity.url}archives/{self.channel}/p{first.ts.replace('.', '')}",
            kind="slack",
            text="",
            segments=[kept.segment for kept in ordered],
            participants=list(self.participants),
            captured_at=min(latest, now),
            started_at=datetime.combine(self.day, time(), UTC),
            metadata={"channel": self.channel, "day": self.day.isoformat()},
        )

    def _pages(
        self, method: str, *, count: Callable[[], None] | None = None, **params: str | bool
    ) -> Iterator[dict[str, Any]]:
        """Each message of a paged read, through `client.call`, for at most `MAX_PAGES` pages.

        A `MAX_PAGES`-th page that still reports more is `DocumentTooLarge("too many
        messages")`, raised before its messages are taken or any further request is made
        (ruling RF6-1); an earlier page that reports more with no cursor to follow is
        `bad_response`, as `SlackClient.pages` has it. `count` runs before each request."""
        max_pages, page_size = MAX_PAGES, PAGE
        cursor: str | None = None
        for page in range(1, max_pages + 1):
            if count is not None:
                count()
            answer = self.connector.client.call(
                method, channel=self.channel, limit=page_size, cursor=cursor, **params
            )
            items = answer.get("messages")
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise SlackError(method, "bad_response")
            cursor = _next_cursor(answer)
            more = cursor is not None or answer.get("has_more") is True
            if page == max_pages and more:
                raise DocumentTooLarge("too many messages")
            yield from items
            if cursor is None:
                if more:
                    raise SlackError(method, "bad_response")
                return

    def _count_reply(self) -> None:
        if self.replies >= MAX_THREADS_PER_DAY:
            raise DocumentTooLarge("too many threads")
        self.replies += 1

    def _count_user(self, user: str) -> None:
        if user in self.users:
            return
        if len(self.users) >= MAX_USERS_PER_DAY:
            raise DocumentTooLarge("too many users")
        self.users.add(user)

    def _guarded(self, message: dict[str, Any], group: _TsKey | None) -> None:
        """One message's own steps in one guard (ruling R9-2): a Slack error, a connector
        error and a bound propagate; anything else skips this message alone."""
        try:
            self._take(message, group)
        except (SlackError, ConnectorError, DocumentTooLarge):
            raise
        except Exception as exc:
            self.ignored += 1
            logger.warning("slack %s: a message was skipped, %s", self.channel, type(exc).__name__)

    def _take(self, message: dict[str, Any], group: _TsKey | None) -> None:
        """Take one message once, by its ts; `group` is its thread's key for a reply, None for
        a message of the history."""
        ts = message.get("ts")
        if not isinstance(ts, str):
            raise ValueError("a ts is not a string")
        if ts in self.seen:
            return
        self.seen.add(ts)
        key = _ts_key(ts)
        at = datetime.fromtimestamp(key[0], UTC)
        if group is None:
            thread_ts = message.get("thread_ts")
            if thread_ts == ts and message.get("reply_count", 0) > 0:
                self.threads.append((ts, key))
            group = key if thread_ts is None or thread_ts == ts else _ts_key(thread_ts)
        subtype = message.get("subtype")
        user = message.get("user")
        text = message.get("text")
        if (
            message.get("type") != "message"
            or (subtype is not None and subtype not in _KEPT_SUBTYPES)
            or "bot_id" in message
            or not isinstance(user, str)
            or not user
            or user == self.identity.user_id
            or not isinstance(text, str)
            or not text.strip()
        ):
            return
        self._count_user(user)
        author = self.connector.user(user)
        if author.is_bot:
            return
        plain = slack_plain(text)
        mentioned = _mentioned(text)
        # Kept: the day's bounds, counted as each message is kept (ruling RF3-1).
        if len(self.kept) >= bounds.MAX_SEGMENTS:
            raise DocumentTooLarge("too many segments")
        if author.name is not None and author.name not in self.speakers:
            if len(self.speakers) >= bounds.MAX_SPEAKERS:
                raise DocumentTooLarge("too many speakers")
            self.speakers.add(author.name)
        for mention in mentioned:
            self._count_user(mention)
        looked_up = [self.connector.user(mention) for mention in mentioned]
        segment = Segment(speaker=author.name, text=plain, slack_user=user)
        self.kept.append(_Kept(group=group, key=key, ts=ts, at=at, segment=segment))
        for found in (author, *looked_up):
            for name in found.names:
                self.participants[name] = None


class SlackChannelConnector:
    """One Slack channel, served as one document per closed UTC day.

    `__init__` makes no Slack call: `identity()` is first asked inside `fetch_since`.
    """

    name = "slack"

    def __init__(self, client: SlackClient, channel: str, *, backfill_days: int = 0) -> None:
        self.client = client
        self.channel = channel
        self.backfill_days = backfill_days
        self._run: datetime | None = None
        # Each user's `users.info` answer, kept for one harvest run.
        self._users: dict[str, _User] = {}
        # A Slack failure met after a day was built: (the error, the cursor, the run's now).
        self._failed: tuple[str, str, datetime] | None = None

    def user(self, user_id: str) -> _User:
        """`users.info` of one user, asked once per run; `user_not_found` and
        `user_not_visible` give no name, and that answer is kept the same way."""
        found = self._users.get(user_id)
        if found is None:
            try:
                found = _read_user(self.client.call("users.info", user=user_id))
            except SlackError as exc:
                if exc.error not in _NOT_VISIBLE:
                    raise
                found = _UNSEEN
            self._users[user_id] = found
        return found

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        """Read the days after `cursor`'s, in order, until `limit` documents are held,
        `MAX_EMPTY_DAYS` days are read, or the latest closed day is passed; `next_cursor`
        names the last day read. A fetch with a new `now` starts a run: the client's waits
        are reset to `MAX_WAITS` and the users' answers forgotten."""
        if self._run != now:
            self.client.waits_left = MAX_WAITS
            self._users.clear()
            self._run = now
        last = None if cursor is None else _read_cursor(cursor)
        if self._failed is not None:
            error, failed_cursor, failed_now = self._failed
            if failed_cursor == cursor and failed_now == now:
                raise ConnectorError(error)
            self._failed = None
        latest = (now - SETTLE).astimezone(UTC).date() - _DAY
        day = latest - timedelta(days=self.backfill_days) if last is None else last + _DAY
        if day > latest:
            return FetchResult(documents=[], next_cursor=cursor)
        documents: list[Document] = []
        ignored = 0
        read = 0
        try:
            identity = self.client.identity()
            while day <= latest and read < MAX_EMPTY_DAYS and len(documents) < limit:
                day_read = _DayRead(self, day, identity)
                try:
                    document = day_read.read(now)
                except DocumentTooLarge:
                    logger.warning(
                        "slack %s: a day was skipped, %s", self.channel, "DocumentTooLarge"
                    )
                    ignored += 1
                else:
                    # A day skipped whole counts once, its skipped messages with it.
                    ignored += day_read.ignored
                    if document is not None:
                        documents.append(document)
                last = day
                read += 1
                day += _DAY
        except SlackError as exc:
            error = f"slack:{exc.method}:{exc.error}"
            if not documents or last is None:
                raise ConnectorError(error) from None
            # The days built are kept; the run's next fetch from their cursor stops it.
            next_cursor = _day_cursor(last)
            self._failed = (error, next_cursor, now)
            return FetchResult(documents=documents, next_cursor=next_cursor, ignored=ignored)
        return FetchResult(
            documents=documents,
            next_cursor=cursor if last is None else _day_cursor(last),
            ignored=ignored,
        )


def build_slack(
    config: SourceConfig, *, slack: SlackConfig | None = None, client: httpx.Client | None = None
) -> SlackChannelConnector:
    """A Slack connector for `config`: `options["channel"]` a channel id, `backfill_days` 0 to
    `BACKFILL_MAX` as 1 to 3 ASCII digits (ruling R7-3: checked before `int()`), and
    `token_env` the variable holding the token when the server's `[slack] bot_token_env` is
    not the one. Any other option is refused. Makes no Slack call."""
    options = config.options
    channel = options.get("channel")
    if channel is None or CHANNEL_ID.fullmatch(channel) is None:
        raise ConnectorError("slack:channel")
    days = options.get("backfill_days", "0")
    if not (1 <= len(days) <= _BACKFILL_DIGITS and days.isascii() and days.isdigit()):
        raise ConnectorError("slack:backfill_days")
    if int(days) > BACKFILL_MAX:
        raise ConnectorError("slack:backfill_days")
    if not set(options) <= _OPTIONS:
        raise ConnectorError("slack:option")
    try:
        opened = open_slack(
            slack or SlackConfig(), client=client, token_env=options.get("token_env")
        )
    except ConfigError as exc:
        # The message names the variable, never a value.
        raise ConnectorError(str(exc)) from None
    return SlackChannelConnector(opened, channel, backfill_days=int(days))
