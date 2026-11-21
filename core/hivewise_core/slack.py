"""The Slack Web API, spoken over raw httpx: one form-encoded POST per call.

The bot token goes to Slack's API host and nowhere else. The host is a constant no config
changes, the token travels only in the `Authorization` header, and no failure quotes the
token or the server's text: a `SlackError` is a method and one word.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import string
import time
from collections.abc import Callable, Generator, Iterator
from types import TracebackType
from typing import Any, Self, TypeGuard
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict

from hivewise_core.config import SlackConfig
from hivewise_core.errors import ConfigError, HivewiseError

SLACK_API = "https://slack.com/api/"

# A Web API method: "chat.postMessage", "conversations.history". Matched in full, so no
# name can add a path, a query or another host to the request. Linear: each group starts
# with the dot the class before it excludes.
SLACK_METHOD = re.compile(r"[a-z]+(\.[a-zA-Z]+)+")

# The one pattern applied to Slack's answers: its error word, else "unknown_error".
# Verified 2026-11-20: linear.
SLACK_ERROR_WORD = re.compile(r"[a-z0-9_]{1,64}")

# While a client's `waits_left` is above 0, an HTTP 429 is waited out, at most this long.
MAX_WAITS = 5
MAX_WAIT_SECONDS = 30
# The wait when Slack names none, or names one that is not 1 to 6 ASCII digits.
DEFAULT_WAIT_SECONDS = 1
_RETRY_AFTER_DIGITS = 6

# `&`, `<` and `>` as entities, and every lone surrogate as U+FFFD, so escaped text is
# literal in Slack and always encodes as UTF-8 (ruling T4-3). A table, no pattern.
_ESCAPES: dict[int, str] = {
    **{code: "\ufffd" for code in range(0xD800, 0xE000)},
    ord("&"): "&amp;",
    ord("<"): "&lt;",
    ord(">"): "&gt;",
}
_ELLIPSIS = "…"

# The workspace url `auth.test` gives, which every Slack link is built from: at most this long,
# and only RFC 3986's characters (unreserved, reserved, and `%`), so no whitespace, control
# character, lone surrogate or other non-ASCII text. Plain str checks, no pattern (R7-1).
MAX_WORKSPACE_URL = 256
_URL_CHARS = frozenset(string.ascii_letters + string.digits + "-._~:/?#[]@!$&'()*+,;=%")

type Param = str | int | bool | None


class SlackError(HivewiseError):
    """A Slack call failed. `error` is Slack's own word, `ratelimited`, `http_<status>`,
    `bad_response`, `too_many_pages`, `unknown_error`, an httpx exception's type name, or
    `UnicodeEncodeError` for a form value that is not UTF-8: never other server text, and
    never a value sent."""

    def __init__(
        self,
        method: str,
        error: str,
        *,
        status: int | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(f"slack {method}: {error}")
        self.method = method
        self.error = error
        self.status = status
        self.retry_after = retry_after


class SlackIdentity(BaseModel):
    """Who the token is: its workspace, its bot user, and the workspace's URL (ends in /)."""

    model_config = ConfigDict(frozen=True)

    team_id: str
    user_id: str
    url: str


def _form(method: str, params: dict[str, Param]) -> dict[str, str]:
    """The form Slack reads: a None left out, a bool as "true" or "false", an int as its
    decimal. A name or value that is not UTF-8 (a lone surrogate) is refused here, before
    any request, as `UnicodeEncodeError` with no cause: the error's own `.object` holds
    the whole text (ruling T4-2)."""
    form: dict[str, str] = {}
    for name, value in params.items():
        if value is None:
            continue
        text = ("true" if value else "false") if isinstance(value, bool) else str(value)
        try:
            name.encode("utf-8")
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise SlackError(method, "UnicodeEncodeError") from None
        form[name] = text
    return form


def _retry_after(header: str | None) -> int | None:
    """`Retry-After` as an int when it is 1 to 6 ASCII digits, else None (ruling R7-3). The
    length and the characters are checked before `int()`, which raises past 4,300 digits."""
    if header is None or not 1 <= len(header) <= _RETRY_AFTER_DIGITS:
        return None
    if not (header.isascii() and header.isdigit()):
        return None
    return int(header)


def next_cursor(answer: dict[str, Any]) -> str | None:
    meta = answer.get("response_metadata")
    cursor = meta.get("next_cursor") if isinstance(meta, dict) else None
    return cursor if isinstance(cursor, str) and cursor else None


def request_signature(secret: bytes, timestamp: str, body: bytes) -> str:
    """Slack's `v0` signature of a request: `v0=` and the hex HMAC-SHA256, under the
    signing secret, of `v0:<timestamp>:<the raw body>`. Compare it with
    `hmac.compare_digest`, never `==`. A timestamp that is not ASCII is a ValueError that
    names no value."""
    if not timestamp.isascii():
        raise ValueError("timestamp is not ASCII")
    basestring = b"v0:" + timestamp.encode("ascii") + b":" + body
    return "v0=" + hmac.new(secret, basestring, hashlib.sha256).hexdigest()


class _BearerAuth(httpx.Auth):
    """The token as one request's `Authorization` header. It is set per request, never
    on the caller's client, so it reaches only the requests this client sends to Slack;
    its repr holds no token."""

    def __init__(self, token: str) -> None:
        self._header = f"Bearer {token}"

    def __repr__(self) -> str:
        return "_BearerAuth()"

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        request.headers["Authorization"] = self._header
        yield request


def _no_space_or_control(token: str) -> bool:
    return not any(c.isspace() or not c.isprintable() for c in token)


class SlackClient:
    """The Web API for one bot token. `waits_left` is how many HTTP 429 answers it may wait
    out before one raises; 0, the default, raises at once. Only the Slack connector sets
    it; a transport never waits.

    `close()`, or leaving a `with` block, closes the httpx client only when this client
    made it; a client passed in is its caller's to close.
    """

    def __init__(
        self,
        token: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        token = token.strip()
        if not _no_space_or_control(token):
            raise ConfigError("the Slack token holds whitespace or control characters")
        if not token.isascii():
            # An HTTP header is ASCII; httpx's encoding error would carry the token.
            raise ConfigError("the Slack token is not ASCII")
        # The token is kept only inside the auth that sets each request's header: never a
        # plain attribute, a URL, a form field, or a header on the caller's client.
        self._auth = _BearerAuth(token)
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client()
        self._timeout = timeout
        self._sleep = sleep
        self._identity: SlackIdentity | None = None
        self.waits_left = 0

    def __repr__(self) -> str:
        return "SlackClient()"

    def close(self) -> None:
        """Close the httpx client when this client made it."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def call(self, method: str, **params: Param) -> dict[str, Any]:
        """One POST of `params` to `method`, and its answer when Slack says `ok`.

        An HTTP 429 is waited out while `waits_left` is above 0, and the same request sent
        again; any other failure raises `SlackError`.
        """
        if SLACK_METHOD.fullmatch(method) is None:
            raise ValueError("not a Slack method")
        form = _form(method, params)
        while True:
            try:
                # Never a redirect, whatever the client was built with: a 3xx is a failure
                # below, so no other host's answer is ever taken as Slack's.
                response = self._client.post(
                    SLACK_API + method,
                    data=form,
                    auth=self._auth,
                    timeout=self._timeout,
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                # Only the type, and no chained cause: httpx messages can quote the request.
                raise SlackError(method, type(exc).__name__) from None
            status = response.status_code
            if status == 429:
                retry_after = _retry_after(response.headers.get("Retry-After"))
                if self.waits_left > 0:
                    self.waits_left -= 1
                    wait = DEFAULT_WAIT_SECONDS if retry_after is None else retry_after
                    self._sleep(min(wait, MAX_WAIT_SECONDS))
                    continue
                raise SlackError(method, "ratelimited", status=429, retry_after=retry_after)
            if not 200 <= status <= 299:
                raise SlackError(method, f"http_{status}", status=status)
            return _answer(method, response)

    def pages(
        self, method: str, key: str, *, max_pages: int = 50, **params: Param
    ) -> Iterator[dict[str, Any]]:
        """Each element of each answer's `key` list, following `response_metadata`'s
        `next_cursor` for at most `max_pages` calls. When the last allowed answer still
        reports more, `too_many_pages` is raised; an earlier answer that reports more
        (`has_more`) with no cursor to follow is `bad_response`. A read never ends
        silently with data left (rulings RF6-1 and T4-1)."""
        return self._paged(method, key, _a_dict, max_pages, params)

    def strings(
        self, method: str, key: str, *, max_pages: int = 50, **params: Param
    ) -> Iterator[str]:
        """As `pages`, for an answer whose `key` is a list of strings (ids): any other
        element is `bad_response`, and the same `too_many_pages` rule holds."""
        return self._paged(method, key, _a_str, max_pages, params)

    def _paged[T](
        self,
        method: str,
        key: str,
        element: Callable[[object], TypeGuard[T]],
        max_pages: int,
        params: dict[str, Param],
    ) -> Iterator[T]:
        """The one pager behind `pages` and `strings`: each answer's `key` must be a list
        whose every element passes `element`."""
        if max_pages < 1:
            raise ValueError("max_pages must be at least 1")
        cursor: str | None = None
        for page in range(1, max_pages + 1):
            answer = self.call(method, **{**params, "cursor": cursor})
            items = answer.get(key)
            if not isinstance(items, list) or not all(element(i) for i in items):
                raise SlackError(method, "bad_response")
            yield from items
            cursor = next_cursor(answer)
            has_more = answer.get("has_more") is True
            if page == max_pages and (cursor is not None or has_more):
                raise SlackError(method, "too_many_pages")
            if cursor is None:
                if has_more:
                    raise SlackError(method, "bad_response")
                return

    def identity(self) -> SlackIdentity:
        """`auth.test`, asked once per client and kept. A url that is not a plain `https://`
        url with a host (`_workspace_url`) is `bad_response`, naming no value."""
        if self._identity is None:
            answer = self.call("auth.test")
            team_id, user_id, url = (answer.get(k) for k in ("team_id", "user_id", "url"))
            if not (
                isinstance(team_id, str)
                and isinstance(user_id, str)
                and isinstance(url, str)
                and _workspace_url(url)
            ):
                raise SlackError("auth.test", "bad_response")
            if not url.endswith("/"):
                url += "/"
            self._identity = SlackIdentity(team_id=team_id, user_id=user_id, url=url)
        return self._identity


def _a_dict(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def _a_str(value: object) -> TypeGuard[str]:
    return isinstance(value, str)


def _workspace_url(url: str) -> bool:
    """Whether `url` is fit to build stored links from: `https://`, at most
    `MAX_WORKSPACE_URL` characters (checked first, so the rest is bounded), only RFC 3986's
    characters, and a host."""
    if len(url) > MAX_WORKSPACE_URL or not url.startswith("https://"):
        return False
    if not all(char in _URL_CHARS for char in url):
        return False
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    return bool(host)


def _answer(method: str, response: httpx.Response) -> dict[str, Any]:
    """A 2xx answer's JSON object when its `ok` is true; else Slack's error word."""
    try:
        body = response.json()
    except (ValueError, RecursionError):
        # No cause chained: a decode error can quote the body.
        raise SlackError(method, "bad_response") from None
    if not isinstance(body, dict):
        raise SlackError(method, "bad_response")
    if body.get("ok") is not True:
        error = body.get("error")
        word = error if isinstance(error, str) and SLACK_ERROR_WORD.fullmatch(error) else None
        raise SlackError(method, word or "unknown_error")
    return body


def open_slack(
    config: SlackConfig, *, client: httpx.Client | None = None, token_env: str | None = None
) -> SlackClient:
    """The client for the token in `token_env`, or in `config.bot_token_env` when that is
    None. An unset or empty variable is a ConfigError naming the variable, never a value."""
    name = config.bot_token_env if token_env is None else token_env
    token = os.environ.get(name)
    if not token or not token.strip():
        raise ConfigError(f"{name} is not set")
    return SlackClient(token, client=client)


def slack_escape(text: str, *, limit: int = 3000) -> str:
    """`text` with `&`, `<` and `>` escaped, so it is literal in Slack: no ping, mention or
    link; and every lone surrogate replaced with U+FFFD, so it is always sendable. Past
    `limit` characters, the longest prefix of whole escaped characters that fits in
    `limit - 1`, then `…`: never longer than `limit`, never an entity cut in two."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    escaped = text.translate(_ESCAPES)
    if len(escaped) <= limit:
        return escaped
    budget = limit - 1
    used = 0
    end = 0
    for char in text:
        size = len(char.translate(_ESCAPES))
        if used + size > budget:
            break
        used += size
        end += 1
    return text[:end].translate(_ESCAPES) + _ELLIPSIS
