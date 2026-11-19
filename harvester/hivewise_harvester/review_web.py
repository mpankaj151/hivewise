"""The local review page, `kb review web` (spec Architecture > Review: "CLI plus a small local
web page"): a second front end over the functions `kb review` already calls (`local_queue`,
`local_accept`, `local_reject`), so nothing it does is new authority.

It is a standard-library HTTP server on 127.0.0.1, single-threaded, so the store is used from
the thread that opened it. Every path lives under `/r/<token>/`, a token `secrets` drew when
the server started, which only the URL the terminal prints holds; the same token is the
forms' `csrf` field. There is no cookie. A request naming another host (DNS rebinding) or
another token answers as the page's refusals below say, and none reaches the store. Its
HTML is core's `render_review_page`, the one the server's `/review` draws. No log line is
written, since a request's path holds the token; an exception from the store or a model
role names only its type, through `notify`.
"""

from __future__ import annotations

import contextlib
import errno
import hmac
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlencode

from pydantic import BaseModel

from hivewise_core.errors import HivewiseError
from hivewise_core.review_page import PAGE_CSP, accepted_code, render_review_page
from hivewise_harvester.cli.review_cmd import local_accept, local_queue, local_reject
from hivewise_harvester.solo import Solo

# The largest form body the page reads.
FORM_MAX = 64 * 1024
# The page runs nothing, loads nothing, posts only to itself (core's `PAGE_CSP`, as the
# server's review page), is never framed, kept or sniffed. Never `no-referrer`: under it a
# browser sends `Origin: null` on the page's own form POSTs, which `respond` refuses.
# `same-origin` keeps the page's origin on its own POSTs and sends no referrer, so no token,
# to any other origin.
PAGE_HEADERS: dict[str, str] = {
    "Content-Security-Policy": PAGE_CSP,
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}
_HTML = "text/html; charset=utf-8"
_TEXT = "text/plain; charset=utf-8"


class PortUnavailable(HivewiseError):
    """`serve` could not listen on the port asked for; the message names the port and, for
    any reason but the port being taken, the error's type."""


class PageResponse(BaseModel):
    """One answer of the page: its status, its headers and its text body."""

    status: int
    headers: dict[str, str]
    body: str


@dataclass(frozen=True)
class PageState:
    """What one `serve` run answers to: its path token and the host it was bound to, such
    as `127.0.0.1:53124`."""

    token: str = field(repr=False)
    host: str


def page_url(state: PageState) -> str:
    """The page's URL, which `serve` prints."""
    return f"http://{state.host}/r/{state.token}/"


def _answer(
    status: int, body: str, *, content_type: str = _TEXT, location: str | None = None
) -> PageResponse:
    headers = {**PAGE_HEADERS, "Content-Type": content_type}
    if location is not None:
        headers["Location"] = location
    return PageResponse(status=status, headers=headers, body=body)


def _same(given: str, token: str) -> bool:
    """Whether `given` is `token`, compared in constant time as UTF-8 bytes (a `str` holding
    a non-ASCII character makes `compare_digest` raise)."""
    return hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8"))


def _form(body: bytes) -> dict[str, str]:
    """A URL-encoded form's fields, the last value of a field posted twice; bytes that are
    not UTF-8 become replacement characters, which no token or id holds."""
    fields = parse_qs(body.decode("utf-8", errors="replace"), errors="replace")
    return {name: values[-1] for name, values in fields.items()}


def _done(state: PageState, code: str) -> PageResponse:
    """303 to the page, showing `code`'s text."""
    location = f"/r/{state.token}/?" + urlencode({"done": code})
    return _answer(303, "see other", location=location)


def _page(solo: Solo, state: PageState, query: str, notify: Callable[[str], None]) -> PageResponse:
    done = parse_qs(query).get("done")
    try:
        documents = local_queue(solo)
    except Exception as exc:  # the store's own errors and any other: the type alone
        notify(type(exc).__name__)
        return _answer(500, "error")
    page = render_review_page(
        documents,
        csrf=state.token,
        base=f"/r/{state.token}",
        heading="Review",
        done=None if done is None else done[-1],
    )
    return _answer(200, page, content_type=_HTML)


def _act(
    solo: Solo, state: PageState, action: str, form: dict[str, str], notify: Callable[[str], None]
) -> str:
    """The `done` code of an accept or a reject; `stopped` for any exception, whose type
    alone goes to `notify`."""
    try:
        if action == "accept":
            report = local_accept(
                solo,
                [form.get("document", "")],
                include_flagged="include_flagged" in form,
                notify=notify,
            )
            return "stopped" if report is None else accepted_code(report)
        rejected = local_reject(solo, [form.get("item", "")])
    except Exception as exc:  # a classify outage, a StoreError or any other: the type alone
        notify(type(exc).__name__)
        return "stopped"
    return "rejected" if rejected else "not_found"


def respond(
    solo: Solo,
    state: PageState,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    notify: Callable[[str], None],
) -> PageResponse:
    """The page's answer to one request; `headers`' names are lower case. The first that
    applies: another host, 403; a path outside `/r/<token>/`, 404, the same for every such
    path; a method other than GET or POST, 405; the page, 200 (500 when the queue cannot be
    read); an accept or a reject POST, refused 403 from another origin or without the token
    as its `csrf` field and 413 over `FORM_MAX`, else run and answered 303 back to the page;
    any other path under the token, 404."""
    if headers.get("host") != state.host:
        return _answer(403, "forbidden")
    route, _, query = path.partition("?")
    token, slash, rest = route.removeprefix("/r/").partition("/")
    if not route.startswith("/r/") or not slash or not _same(token, state.token):
        return _answer(404, "not found")
    if method not in ("GET", "POST"):
        return _answer(405, "method not allowed")
    if method == "GET" and rest == "":
        return _page(solo, state, query, notify)
    if method == "POST" and rest in ("accept", "reject"):
        origin = headers.get("origin")
        if origin is not None and origin != f"http://{state.host}":
            return _answer(403, "forbidden")
        if len(body) > FORM_MAX:
            return _answer(413, "too large")
        form = _form(body)
        if not _same(form.get("csrf", ""), state.token):
            return _answer(403, "forbidden")
        return _done(state, _act(solo, state, rest, form, notify))
    return _answer(404, "not found")


@dataclass(frozen=True)
class _Binding:
    solo: Solo
    state: PageState
    notify: Callable[[str], None]


class ReviewHandler(BaseHTTPRequestHandler):
    """Answers each request through `respond`, as `handler_for` binds it. Every answer, the
    standard library's own errors included, carries `PAGE_HEADERS`, and none echoes the
    request. A connection that sends nothing is closed after `timeout` seconds, so it holds
    the single thread no longer; each connection closes after its answer (HTTP/1.0).

    `default_request_version` is HTTP/1.0, not the library's HTTP/0.9: `parse_request` assumes
    it before it reads the request line's version, and under HTTP/0.9 the library writes no
    status line and no header, so a malformed line's 400, a 505 and an HTTP/0.9 request
    would be answered without `PAGE_HEADERS`. A connection the client resets or abandons
    mid-answer ends quietly, with no traceback on the terminal."""

    timeout = 5
    protocol_version = "HTTP/1.0"
    default_request_version = "HTTP/1.0"
    binding: ClassVar[_Binding]

    def handle(self) -> None:
        try:
            super().handle()
        except ConnectionError:  # a reset, an abort or a broken pipe: nothing to answer
            self.close_connection = True

    def _write(self, page: PageResponse) -> None:
        data = page.body.encode("utf-8")
        self.send_response(page.status)
        for name, value in page.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _respond(self, body: bytes) -> None:
        binding = self.binding
        headers = {name.lower(): value for name, value in self.headers.items()}
        self._write(
            respond(
                binding.solo,
                binding.state,
                method=self.command,
                path=self.path,
                headers=headers,
                body=body,
                notify=binding.notify,
            )
        )

    def do_GET(self) -> None:
        self._respond(b"")

    def do_POST(self) -> None:
        length = (self.headers.get("Content-Length") or "").strip()
        if not (length.isascii() and length.isdecimal()):
            self.close_connection = True
            self._write(_answer(411, "length required"))
            return
        if int(length) > FORM_MAX:
            self.close_connection = True
            self._write(_answer(413, "too large"))
            return
        self._respond(self.rfile.read(int(length)))

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """The library's own errors (400, 414, 501), with `PAGE_HEADERS` and a fixed body:
        never `message` or `explain`, which would echo the request line and its token."""
        self.close_connection = True
        self._write(_answer(code, HTTPStatus(code).phrase.lower()))

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing: a request's path holds the token. `log_error` comes here too."""


def handler_for(solo: Solo, state: PageState, notify: Callable[[str], None]) -> type[ReviewHandler]:
    """A `ReviewHandler` class answering for `solo` at `state`, with `notify` for the
    exception types it reports."""

    class Bound(ReviewHandler):
        binding = _Binding(solo=solo, state=state, notify=notify)

    return Bound


def serve(
    solo: Solo,
    *,
    port: int = 0,
    echo: Callable[[str], None],
    notify: Callable[[str], None] | None = None,
) -> None:
    """Serve the page on 127.0.0.1:`port` (0: a port the system picks) until interrupted.
    The bound port is known only after the bind, so the token and host are made then; the
    page's URL and how to stop are echoed, and the socket is closed at the end. The
    handler's notices (the device key's, an exception's type) go to `notify`, or `echo` when
    it is None. A port it cannot listen on raises PortUnavailable."""
    try:
        server = HTTPServer(("127.0.0.1", port), ReviewHandler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise PortUnavailable(f"port {port} in use") from None
        raise PortUnavailable(f"could not listen on port {port}: {type(exc).__name__}") from None
    try:
        state = PageState(token=secrets.token_urlsafe(32), host=f"127.0.0.1:{server.server_port}")
        server.RequestHandlerClass = handler_for(solo, state, echo if notify is None else notify)
        echo(f"review page: {page_url(state)}")
        echo("press Ctrl-C to stop")
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    finally:
        server.server_close()
