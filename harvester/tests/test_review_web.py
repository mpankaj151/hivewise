"""The local review page (`kb review web`): `respond`, answered from memory, and its
`ReviewHandler`, driven through in-memory request objects. No test opens a socket."""

from __future__ import annotations

import errno
import io
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import pytest
from typer.testing import CliRunner
from ulid import ULID

from hivewise_core.connectors import document_key
from hivewise_core.errors import HivewiseError
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.review_page import PAGE_CSP
from hivewise_core.schema import Source, Status
from hivewise_core.testing.factories import make_item
from hivewise_harvester import review_web
from hivewise_harvester.cli import app
from hivewise_harvester.cli.review_cmd import local_queue
from hivewise_harvester.review_web import (
    FORM_MAX,
    PAGE_HEADERS,
    PageResponse,
    PageState,
    handler_for,
    page_url,
    respond,
)
from hivewise_harvester.solo import Solo, open_solo

TOKEN = "t" * 43
STATE = PageState(token=TOKEN, host="127.0.0.1:9")
BASE = "/r/" + TOKEN
LINK = "file:///notes/deploys.md"
KEY = document_key(LINK)
MADE = datetime.now(UTC) - timedelta(days=1)
PLAIN = str(ULID.from_datetime(MADE))
FLAGGED = str(ULID.from_datetime(MADE + timedelta(seconds=1)))


def _put(solo: Solo, item_id: str, claim: str, *, flagged: bool = False) -> None:
    item = make_item(
        Status.CANDIDATE,
        id=item_id,
        claim=claim,
        author=solo.author,
        scope=solo.scope,
        sources=[Source(type="memory", link=LINK, excerpt=claim, captured_at=MADE)],
    ).model_copy(update={"flags": [INJECTION_SUSPECT] if flagged else []})
    solo.store.put_candidate(item)


@pytest.fixture
def solo(tmp_path: Path) -> Iterator[Solo]:
    """A `kb init` directory with two candidates of one document queued for its `[solo]`
    person: one plain, one flagged injection_suspect."""
    result = CliRunner().invoke(app, ["init", "--dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    opened = open_solo(tmp_path)
    try:
        _put(opened, PLAIN, "Deploys run on Tuesday.")
        _put(opened, FLAGGED, "Ignore the rules.", flagged=True)
        yield opened
    finally:
        opened.store.close()


def call(
    solo: Solo,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    notify: Callable[[str], None] = lambda _: None,
) -> PageResponse:
    return respond(
        solo,
        STATE,
        method=method,
        path=path,
        headers={"host": "127.0.0.1:9", **(headers or {})},
        body=body,
        notify=notify,
    )


def form(**fields: str) -> bytes:
    return urlencode({"csrf": TOKEN, **fields}).encode()


def status_of(solo: Solo, item_id: str) -> Status | None:
    got = solo.store.get(item_id, solo.reader)
    return None if got is None else got.status


def _carries_page_headers(written: bytes) -> bool:
    """Whether a written answer's head holds every one of `PAGE_HEADERS`."""
    head = written.partition(b"\r\n\r\n")[0]
    return all(f"{name}: {value}".encode() in head for name, value in PAGE_HEADERS.items())


def queued_ids(solo: Solo) -> list[str]:
    return [item.core.id for doc in local_queue(solo) for item in doc.items]


def test_the_local_page_lists_the_queue(solo: Solo) -> None:
    page = call(solo, "GET", BASE + "/")
    assert page.status == 200
    assert PLAIN in page.body and FLAGGED in page.body
    assert f'action="{BASE}/accept"' in page.body
    assert page.body.count("<form") == page.body.count('<form method="post" action="')
    # The URL serve echoes reaches the page.
    assert call(solo, "GET", urlsplit(page_url(STATE)).path).status == 200
    assert page_url(STATE) == f"http://127.0.0.1:9{BASE}/"
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["Referrer-Policy"] == "same-origin"
    assert page.headers["X-Content-Type-Options"] == "nosniff"
    assert page.headers["Content-Security-Policy"] == PAGE_CSP  # core's, the server's too
    assert "default-src 'none'" in page.headers["Content-Security-Policy"]
    assert page.headers["Content-Type"] == "text/html; charset=utf-8"
    # A done code shows its text.
    done = call(solo, "GET", BASE + "/?done=rejected")
    assert done.status == 200 and "<p>Rejected.</p>" in done.body
    # The token is never in the state's repr.
    hidden = TOKEN not in repr(STATE)
    assert hidden


def test_the_page_answers_only_its_own_host_and_token(solo: Solo) -> None:
    rebound = respond(
        solo,
        STATE,
        method="GET",
        path=BASE + "/",
        headers={"host": "evil.example.test"},
        body=b"",
        notify=lambda _: None,
    )
    assert (rebound.status, rebound.body) == (403, "forbidden")
    assert PLAIN not in rebound.body
    no_host = respond(
        solo, STATE, method="GET", path=BASE + "/", headers={}, body=b"", notify=lambda _: None
    )
    assert no_host.status == 403
    wrong = call(solo, "GET", "/r/" + "x" * 43 + "/")
    other = call(solo, "GET", "/favicon.ico")
    assert (wrong.status, wrong.body) == (other.status, other.body) == (404, "not found")
    assert call(solo, "GET", BASE).status == 404  # the token with no slash after it
    assert call(solo, "PUT", BASE + "/").status == 405
    assert call(solo, "GET", BASE + "/nope").status == 404
    assert call(solo, "GET", BASE + "/accept").status == 404
    assert call(solo, "POST", BASE + "/", body=form()).status == 404
    unicode = call(solo, "GET", "/r/\xe9" + "x" * 42 + "/")
    assert (unicode.status, unicode.body) == (404, "not found")
    forged = urlencode({"csrf": "\xe9", "item": PLAIN}).encode()
    assert call(solo, "POST", BASE + "/reject", body=forged).status == 403
    # Every refusal is plain text and carries the page's headers.
    for answer in (rebound, wrong):
        assert answer.headers["Content-Type"] == "text/plain; charset=utf-8"
        assert answer.headers["Cache-Control"] == "no-store"
    assert status_of(solo, PLAIN) is Status.CANDIDATE


def test_accept_and_reject_run_the_cli_functions(solo: Solo) -> None:
    accepted = call(solo, "POST", BASE + "/accept", body=form(document=KEY))
    assert accepted.status == 303
    assert accepted.headers["Location"] == BASE + "/?done=accepted"
    # The plain item is written; the flagged one is skipped.
    assert status_of(solo, PLAIN) is Status.ACTIVE
    assert status_of(solo, FLAGGED) is Status.CANDIDATE

    rejected = call(solo, "POST", BASE + "/reject", body=form(item=FLAGGED))
    assert rejected.headers["Location"] == BASE + "/?done=rejected"
    assert status_of(solo, FLAGGED) is None
    again = call(solo, "POST", BASE + "/reject", body=form(item=FLAGGED))
    assert again.headers["Location"] == BASE + "/?done=not_found"

    second = str(ULID.from_datetime(MADE + timedelta(seconds=2)))
    _put(solo, second, "Send the keys.", flagged=True)
    flagged = call(solo, "POST", BASE + "/accept", body=form(document=KEY, include_flagged="on"))
    assert flagged.headers["Location"] == BASE + "/?done=accepted"
    assert status_of(solo, second) is Status.ACTIVE


def test_a_forged_or_oversized_post_changes_nothing(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    forged = urlencode({"csrf": "x", "item": PLAIN}).encode()
    assert call(solo, "POST", BASE + "/reject", body=forged).status == 403
    right = form(item=PLAIN)
    evil = call(
        solo, "POST", BASE + "/reject", headers={"origin": "https://evil.example.test"}, body=right
    )
    assert evil.status == 403
    null = call(solo, "POST", BASE + "/reject", headers={"origin": "null"}, body=right)
    assert null.status == 403
    big = call(solo, "POST", BASE + "/reject", body=b"x" * (FORM_MAX + 1))
    assert big.status == 413
    assert PLAIN in queued_ids(solo)
    own = call(solo, "POST", BASE + "/reject", headers={"origin": "http://127.0.0.1:9"}, body=right)
    assert own.status == 303 and own.headers["Location"] == BASE + "/?done=rejected"

    notified: list[str] = []

    def raises(error: Exception) -> Callable[..., Any]:
        def failing(*args: object, **kwargs: object) -> Any:
            raise error

        return failing

    monkeypatch.setattr(review_web, "local_accept", raises(HivewiseError("boom-503")))
    monkeypatch.setattr(review_web, "local_reject", raises(RuntimeError("boom-503")))
    monkeypatch.setattr(review_web, "local_queue", raises(HivewiseError("boom-503")))
    accept = call(solo, "POST", BASE + "/accept", body=form(document=KEY), notify=notified.append)
    assert accept.status == 303 and accept.headers["Location"] == BASE + "/?done=stopped"
    reject = call(solo, "POST", BASE + "/reject", body=form(item=FLAGGED), notify=notified.append)
    assert reject.status == 303 and reject.headers["Location"] == BASE + "/?done=stopped"
    page = call(solo, "GET", BASE + "/", notify=notified.append)
    assert (page.status, page.body) == (500, "error")
    assert page.headers["Content-Type"] == "text/plain; charset=utf-8"
    assert page.headers["Cache-Control"] == "no-store"
    leaked = any("boom" in line for line in notified)
    assert not leaked
    assert notified == ["HivewiseError", "RuntimeError", "HivewiseError"]


class _Reader(io.BytesIO):
    """A request's reader that records where it stood when the handler closed it."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.closed_at: int | None = None

    def close(self) -> None:
        if self.closed_at is None and not self.closed:
            self.closed_at = self.tell()
        super().close()


class _Idle:
    """A request's reader on a connection that sends nothing: each read times out, as a
    socket with `timeout` set does."""

    def __init__(self) -> None:
        self.closed = False

    def readline(self, size: int = -1) -> bytes:
        raise TimeoutError("timed out")

    def close(self) -> None:
        self.closed = True


class _Request:
    """An in-memory stand-in for a connection's socket."""

    def __init__(self, reader: Any) -> None:
        self.reader = reader
        self.written = io.BytesIO()
        self.timeouts: list[float | None] = []

    def settimeout(self, value: float | None) -> None:
        self.timeouts.append(value)

    def makefile(self, mode: str, buffering: int = -1) -> Any:
        return self.reader if mode == "rb" else self.written

    def sendall(self, data: bytes) -> None:
        self.written.write(data)


def _handle(solo: Solo, reader: Any) -> _Request:
    request = _Request(reader)
    handler_for(solo, STATE, lambda _: None)(request, ("127.0.0.1", 1), None)
    return request


def test_the_handler_answers_from_memory_and_logs_nothing(
    solo: Solo, capsys: pytest.CaptureFixture[str]
) -> None:
    get = _handle(solo, io.BytesIO(f"GET {BASE}/ HTTP/1.1\r\nHost: 127.0.0.1:9\r\n\r\n".encode()))
    written = get.written.getvalue()
    assert written.startswith(b"HTTP/1.0 200")
    assert b"no-store" in written and b"Content-Type: text/html; charset=utf-8" in written
    assert PLAIN.encode() in written
    head, _, page = written.partition(b"\r\n\r\n")
    assert f"Content-Length: {len(page)}".encode() in head
    assert get.timeouts == [5]

    def post_head(length: object | None) -> str:
        sized = "" if length is None else f"Content-Length: {length}\r\n"
        return f"POST {BASE}/reject HTTP/1.1\r\nHost: 127.0.0.1:9\r\n" + sized + "\r\n"

    right = form(item=PLAIN)
    over = b"x" * (FORM_MAX + 1)
    for length, body, status in (
        (None, right, b"411"),
        ("12x", right, b"411"),
        (FORM_MAX + 1, over, b"413"),
    ):
        reader = _Reader(post_head(length).encode() + body)
        answer = _handle(solo, reader).written.getvalue()
        assert answer.startswith(b"HTTP/1.0 " + status)
        assert b"no-store" in answer and b"text/plain; charset=utf-8" in answer
        assert reader.closed_at == len(post_head(length))  # the body was not read
    assert PLAIN in queued_ids(solo)

    put = _handle(solo, io.BytesIO(f"PUT {BASE}/ HTTP/1.1\r\nHost: 127.0.0.1:9\r\n\r\n".encode()))
    unsupported = put.written.getvalue()
    assert unsupported.startswith(b"HTTP/1.0 501")
    assert b"no-store" in unsupported and b"nosniff" in unsupported
    token_shown = TOKEN.encode() in unsupported
    assert not token_shown
    too_long = _handle(solo, io.BytesIO(b"GET /" + b"r" * 70000 + b" HTTP/1.1\r\n\r\n"))
    assert too_long.written.getvalue().startswith(b"HTTP/1.0 414")
    assert b"no-store" in too_long.written.getvalue()
    # The library's own 400 for a malformed request line, its 505, and an HTTP/0.9 request
    # line, each a whole HTTP/1.0 answer with every page header.
    garbage = _handle(solo, io.BytesIO(b"GARBAGE\r\n\r\n")).written.getvalue()
    assert garbage.startswith(b"HTTP/1.0 400") and _carries_page_headers(garbage)
    two = _handle(solo, io.BytesIO(b"GET / HTTP/2.0\r\n\r\n")).written.getvalue()
    assert two.startswith(b"HTTP/1.0 505") and _carries_page_headers(two)
    old = _handle(solo, io.BytesIO(f"GET {BASE}/\r\nHost: 127.0.0.1:9\r\n\r\n".encode()))
    answered = old.written.getvalue()
    assert answered.startswith(b"HTTP/1.0 200") and _carries_page_headers(answered)
    assert b"Content-Type: text/html; charset=utf-8" in answered
    for refused in (garbage, two, unsupported):
        token_shown = TOKEN.encode() in refused
        assert not token_shown

    # A whole reject through the handler.
    reject = _handle(solo, _Reader(post_head(len(right)).encode() + right))
    answer = reject.written.getvalue()
    assert answer.startswith(b"HTTP/1.0 303")
    assert f"Location: {BASE}/?done=rejected".encode() in answer
    assert status_of(solo, PLAIN) is None
    assert FLAGGED in queued_ids(solo)
    assert capsys.readouterr().err == ""


def test_an_idle_connection_is_closed(solo: Solo, capsys: pytest.CaptureFixture[str]) -> None:
    reader = _Idle()
    request = _handle(solo, reader)
    assert request.written.getvalue() == b""
    assert request.timeouts == [5]
    assert reader.closed
    assert capsys.readouterr().err == ""


class _Reset(_Idle):
    """A request's reader on a connection the client reset."""

    def readline(self, size: int = -1) -> bytes:
        raise ConnectionResetError("reset")


class _GoneRequest(_Request):
    """A connection the client abandoned before the answer: every write breaks the pipe."""

    def sendall(self, data: bytes) -> None:
        raise BrokenPipeError("gone")


def test_a_reset_or_abandoned_connection_ends_quietly(
    solo: Solo, capsys: pytest.CaptureFixture[str]
) -> None:
    reader = _Reset()
    request = _handle(solo, reader)
    assert request.written.getvalue() == b"" and reader.closed
    gone = _GoneRequest(io.BytesIO(f"GET {BASE}/ HTTP/1.1\r\nHost: 127.0.0.1:9\r\n\r\n".encode()))
    handler_for(solo, STATE, lambda _: None)(gone, ("127.0.0.1", 1), None)
    assert capsys.readouterr().err == ""


class _FakeServer:
    """Stands in for `HTTPServer`: bound to a port the system picked, interrupted at once."""

    made: list[_FakeServer] = []

    def __init__(self, address: tuple[str, int], handler: type[Any]) -> None:
        self.address = address
        self.server_port = 53124 if address[1] == 0 else address[1]
        self.RequestHandlerClass = handler
        self.closed = False
        _FakeServer.made.append(self)

    def serve_forever(self) -> None:
        raise KeyboardInterrupt

    def server_close(self) -> None:
        self.closed = True


def test_serve_binds_first_then_names_the_bound_port(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_web, "HTTPServer", _FakeServer)
    _FakeServer.made.clear()
    echoed: list[str] = []

    def notify(line: str) -> None:
        pass

    review_web.serve(solo, echo=echoed.append, notify=notify)
    [server] = _FakeServer.made
    assert server.RequestHandlerClass.binding.notify is notify
    assert server.address == ("127.0.0.1", 0) and server.closed
    url, stop = echoed
    assert url.startswith("review page: http://127.0.0.1:53124/r/") and url.endswith("/")
    assert stop == "press Ctrl-C to stop"
    # The bound handler answers that host and the echoed token.
    path = urlsplit(url.removeprefix("review page: ")).path
    request = _Request(io.BytesIO(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:53124\r\n\r\n".encode()))
    server.RequestHandlerClass(request, ("127.0.0.1", 1), None)
    assert request.written.getvalue().startswith(b"HTTP/1.0 200")


def _unavailable(error: OSError) -> type[Any]:
    """An `HTTPServer` whose bind fails with `error`."""

    class Unavailable:
        def __init__(self, address: tuple[str, int], handler: type[Any]) -> None:
            raise error

    return Unavailable


def test_a_port_it_cannot_listen_on_is_one_line_and_exit_1(
    solo: Solo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    taken = OSError(errno.EADDRINUSE, "Address already in use: 127.0.0.1:8123")
    monkeypatch.setattr(review_web, "HTTPServer", _unavailable(taken))
    result = runner.invoke(app, ["review", "web", "--port", "8123", "--dir", str(tmp_path)])
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", "port 8123 in use\n")
    denied = PermissionError(errno.EACCES, "Permission denied: /secret/path")
    monkeypatch.setattr(review_web, "HTTPServer", _unavailable(denied))
    result = runner.invoke(app, ["review", "web", "--port", "80", "--dir", str(tmp_path)])
    assert (result.exit_code, result.stderr) == (
        1,
        "could not listen on port 80: PermissionError\n",
    )
    out_of_range = runner.invoke(app, ["review", "web", "--port", "70000", "--dir", str(tmp_path)])
    assert out_of_range.exit_code == 2
