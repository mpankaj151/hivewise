"""The member CLI's remote mode: the signed-in session it keeps, and the one client every
remote command reaches `[team] server_url` through.

A member in remote mode (a `[team] server_url`, and a store that is not the team's Postgres)
runs the team's commands against `kb server` over HTTP, as the person in person: `kb login`
trades a code the person's signed-in browser shows, and the verifier only this machine
holds, for a session sealed exactly as the browser's. The session is sent only as the
`hw_session` cookie, with the Origin the server named, to the server it was saved for, and
only over https or to this machine (`secure_server`).

`<dir>/session.json` and `<dir>/login.json` are written owner-only, and their secret fields
(the session and the verifier) are never shown: not in a repr, an exception or a line. Every
failure is a RemoteError whose message is a fixed word, the server's error word, a status or
an exception type, never a value.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import urllib.parse
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from hivewise_core.config import Config
from hivewise_core.wire import TombstonePage
from hivewise_harvester.harvest import _write_atomically, load_status, save_status
from hivewise_harvester.push import drop_tombstoned
from hivewise_harvester.solo import Solo

# The signed-in session, and the sign-in in progress, in the install's directory.
SESSION_FILE = "session.json"
LOGIN_FILE = "login.json"
# How long `kb login --code` may follow the `kb login` that printed the link.
LOGIN_WAIT = timedelta(minutes=10)
# Seconds each remote request may take, per phase (connect, write, read).
REMOTE_TIMEOUT = 30.0
# Seconds each phase of the session-start hook's request may take.
HOOK_TIMEOUT = 5.0
# The session cookie the server reads.
_SESSION_COOKIE = "hw_session"
# Where the first tombstone sync asks from: every stone the server holds.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class CliSession(BaseModel):
    """The session `kb login` saved: the server and person it is for, the Origin its writes
    carry, its expiry as the server stated it, and the sealed session itself."""

    server_url: str
    person_id: str
    origin: str
    expires_at: AwareDatetime
    session: str = Field(repr=False)


class PendingLogin(BaseModel):
    """The sign-in `kb login` started: the server, when, and the PKCE verifier whose
    challenge the link named."""

    server_url: str
    created_at: AwareDatetime
    verifier: str = Field(repr=False)


class CliToken(BaseModel):
    """POST /auth/cli/token's answer."""

    session: str = Field(repr=False)
    expires_at: AwareDatetime
    person_id: str
    origin: str


class RemoteError(Exception):
    """A remote call that did not answer as expected. `str(exc)` is `code`: a fixed word
    (`not_signed_in`, `other_server`, `other_person`, `insecure_server`, `unauthenticated`,
    `bad_response`), the server's error word, `HTTP <status>`, or a transport exception's
    type name. `status` is the HTTP status when the server answered; `detail` is the
    server's detail text."""

    def __init__(self, code: str, *, status: int | None = None, detail: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def remote_mode(config: Config) -> bool:
    """Whether the team's commands go to `[team] server_url`: a member's install names one,
    and its store is not the team's own Postgres store, which an operator runs on."""
    return config.team.server_url is not None and config.store.adapter != "postgres"


def secure_server(server_url: str) -> bool:
    """Whether a session may be sent to `server_url`: an `https` URL with a host, or an
    `http` one whose host is this machine (`localhost`, or a loopback address: 127.0.0.0/8,
    ::1). Anything else is False, a URL `urlsplit` refuses included.

    Only the scheme and host are read, never the port, so a port httpx cannot parse is left
    to httpx (`InvalidURL`)."""
    try:
        parts = urllib.parse.urlsplit(server_url)
        host = parts.hostname
    except ValueError:  # an unclosed IPv6 bracket, say
        return False
    if not host:
        return False
    if parts.scheme == "https":
        return True
    if parts.scheme != "http":
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:  # a name, not an address
        return False


def challenge_for(verifier: str) -> str:
    """The PKCE S256 challenge of `verifier` (RFC 7636): the unpadded base64url of its
    SHA-256."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _load[M: BaseModel](path: Path, cls: type[M]) -> M | None:
    """`path` as `cls`, or None for no file or one that does not load. No pydantic error
    escapes: its message quotes the input."""
    try:
        return cls.model_validate_json(path.read_bytes())
    except (OSError, ValueError):  # ValidationError is a ValueError
        return None


def load_session(directory: Path) -> CliSession | None:
    """The saved session, or None for no session.json or a malformed one."""
    return _load(directory / SESSION_FILE, CliSession)


def save_session(directory: Path, session: CliSession) -> None:
    """Write session.json, owner-only, replacing any."""
    _write_atomically(directory / SESSION_FILE, session.model_dump_json())


def forget_session(directory: Path) -> bool:
    """Remove session.json; whether there was one."""
    return _unlink(directory / SESSION_FILE)


def load_pending(directory: Path) -> PendingLogin | None:
    """The sign-in in progress, or None for no login.json or a malformed one."""
    return _load(directory / LOGIN_FILE, PendingLogin)


def save_pending(directory: Path, pending: PendingLogin) -> None:
    """Write login.json, owner-only, replacing any."""
    _write_atomically(directory / LOGIN_FILE, pending.model_dump_json())


def forget_pending(directory: Path) -> bool:
    """Remove login.json; whether there was one."""
    return _unlink(directory / LOGIN_FILE)


def _unlink(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def segment(value: str) -> str:
    """`value` as one path segment: every reserved character percent-encoded, so a "/" or a
    "?" in a caller's argument never retargets the request. "." and ".." are not found,
    before any request, since httpx would remove them as dot segments."""
    if value in (".", ".."):
        raise RemoteError("not found", status=404)
    return urllib.parse.quote(value, safe="")


def model[M: BaseModel](data: Any, cls: type[M]) -> M:
    """`data` as `cls`; RemoteError `bad_response` when it does not validate, with no cause,
    since pydantic's message quotes the input."""
    try:
        return cls.model_validate(data)
    except ValidationError:
        raise RemoteError("bad_response") from None


def models[M: BaseModel](data: Any, cls: type[M]) -> list[M]:
    """`data` as a list of `cls`; RemoteError `bad_response` unless it is a list whose every
    entry validates."""
    if not isinstance(data, list):
        raise RemoteError("bad_response")
    return [model(each, cls) for each in data]


def answer(response: httpx.Response) -> Any:
    """A response's JSON: the `data` envelope's content when the body is an object holding
    one, else the body.

    A non-2xx answer is RemoteError with its status: `unauthenticated` for a 401, else the
    body's `error` when that is non-empty text, else `HTTP <status>`, with the body's
    `detail` when that is text. A 2xx body that is not JSON is `bad_response`.
    """
    status = response.status_code
    try:
        body = response.json()
    except ValueError:  # not JSON, or not UTF-8
        body = None
    if not 200 <= status < 300:
        if status == 401:
            raise RemoteError("unauthenticated", status=status)
        if not isinstance(body, dict):
            raise RemoteError(f"HTTP {status}", status=status)
        error, detail = body.get("error"), body.get("detail")
        code = error if isinstance(error, str) and error else f"HTTP {status}"
        raise RemoteError(code, status=status, detail=detail if isinstance(detail, str) else None)
    if body is None and response.content.strip() != b"null":
        raise RemoteError("bad_response")
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def send(client: httpx.Client, method: str, url: str, **kwargs: Any) -> Any:
    """`client.request(method, url, **kwargs)`'s answer (`answer`). A transport failure, or a
    URL httpx cannot parse, is RemoteError naming the exception's type."""
    try:
        response = client.request(method, url, **kwargs)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise RemoteError(type(exc).__name__) from None
    return answer(response)


def _check_path(path: str) -> None:
    """Refuse, before any request, a path that does not start with "/": joined to the server
    URL, `@evil.test/x` would name another host, and `v1/x` would extend the server's own."""
    if not path.startswith("/"):
        raise ValueError("a remote path starts with /")


class Remote:
    """The server a session is for, reached through `client` as that session's person."""

    def __init__(self, *, server_url: str, session: CliSession, client: httpx.Client) -> None:
        self.server_url = server_url
        self._session = session
        self._client = client

    def _headers(self) -> dict[str, str]:
        return {
            "Cookie": f"{_SESSION_COOKIE}={self._session.session}",
            "Origin": self._session.origin,
        }

    def get(self, path: str, *, params: Mapping[str, str] | None = None) -> Any:
        """GET `path` (each caller-given segment through `segment`) with `params`."""
        _check_path(path)
        return send(
            self._client,
            "GET",
            self.server_url + path,
            params=params,
            json=None,
            headers=self._headers(),
        )

    def post(self, path: str, body: Mapping[str, Any]) -> Any:
        """POST `body` as JSON to `path` (each caller-given segment through `segment`)."""
        _check_path(path)
        return send(
            self._client,
            "POST",
            self.server_url + path,
            params=None,
            json=body,
            headers={**self._headers(), "Content-Type": "application/json"},
        )


def usable_session(solo: Solo) -> CliSession:
    """The saved session remote commands send: the one saved for `[team] server_url` (its
    trailing "/" stripped) and the `[solo]` person. Otherwise RemoteError, checked in this
    order: `not_signed_in` without a session, `other_server` for one saved for another
    server URL, `other_person` for one saved for anyone but the `[solo]` person. The CLI
    never judges expiry: the server's clock does, and answers 401."""
    server_url = (solo.config.team.server_url or "").rstrip("/")
    session = load_session(solo.directory)
    if session is None:
        raise RemoteError("not_signed_in")
    if session.server_url != server_url:
        raise RemoteError("other_server")
    if session.person_id != solo.person_id:
        raise RemoteError("other_person")
    return session


@contextmanager
def open_remote(solo: Solo, *, timeout: float = REMOTE_TIMEOUT) -> Iterator[Remote]:
    """The client for `[team] server_url` as the saved session's person.

    Refused before any client is built: first `usable_session`'s refusals, so an install
    that never signed in still answers `not_signed_in`; then `insecure_server` for a server
    the session may not be sent to (`secure_server`).
    """
    server_url = (solo.config.team.server_url or "").rstrip("/")
    session = usable_session(solo)
    if not secure_server(server_url):
        raise RemoteError("insecure_server")
    with httpx.Client(timeout=timeout) as client:
        yield Remote(server_url=server_url, session=session, client=client)


def sync_tombstones(solo: Solo, remote: Remote) -> int:
    """Remove this machine's copies of the items forgotten or retracted on the team server
    since the last sync (spec Erasure: member-local queues and caches); how many went
    (`push.drop_tombstoned`).

    It asks GET /v1/tombstones from harvest-status.json's `tombstones_until` (every stone,
    before the first sync), `since` as a query parameter so its offset's "+" is encoded,
    and saves the page's `until` for the next sync on the status as the file is after the
    removal, which pruned its returned-for-review ids.
    """
    since = load_status(solo.directory).tombstones_until or _EPOCH
    page = model(remote.get("/v1/tombstones", params={"since": since.isoformat()}), TombstonePage)
    removed = drop_tombstoned(solo, {entry.item_id for entry in page.tombstones})
    status = load_status(solo.directory)
    status.tombstones_until = page.until
    save_status(solo.directory, status)
    return removed
