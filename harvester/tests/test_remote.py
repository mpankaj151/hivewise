"""The remote client every remote kb command goes through: the session file, the refusals
before any request, and how each answer maps to an error and its line. No server: an
httpx.MockTransport stands in, recording every request it is sent.

Every session and verifier here is synthetic, and every check of one against text is a bare
boolean computed first, so no failure message prints it.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import httpx
import pytest
import typer
from typer.testing import CliRunner

from hivewise_core.config import CONFIG_FILENAME, load_config
from hivewise_core.errors import RedactionError
from hivewise_core.review import QueueDocument
from hivewise_core.schema import Kind, Status
from hivewise_core.serving import Brief, Citation
from hivewise_core.testing.factories import T0, make_item
from hivewise_harvester.cli import app
from hivewise_harvester.cli._common import _remote_failure, _with_remote
from hivewise_harvester.remote import (
    LOGIN_FILE,
    SESSION_FILE,
    CliSession,
    CliToken,
    PendingLogin,
    Remote,
    RemoteError,
    challenge_for,
    forget_session,
    load_pending,
    load_session,
    model,
    models,
    open_remote,
    remote_mode,
    save_session,
    secure_server,
    segment,
    usable_session,
)
from hivewise_harvester.solo import Solo, open_solo, set_team_server_url
from hivewise_server.testing import s256_challenge

SERVER = "https://kb.test"
EXPIRES = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


def _init(directory: Path, server_url: str | None = SERVER) -> None:
    result = CliRunner().invoke(app, ["init", "--dir", str(directory)])
    assert result.exit_code == 0, result.output
    if server_url is not None:
        set_team_server_url(directory, server_url)


def _session(
    person_id: str, *, server_url: str = SERVER, value: str = "SESSIONVALUE"
) -> CliSession:
    return CliSession(
        server_url=server_url,
        person_id=person_id,
        origin=SERVER,
        expires_at=EXPIRES,
        session=value,
    )


class _Server:
    """A MockTransport answering from a list, in order, recording every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[httpx.Response | Exception] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    """The httpx.Client every remote call opens reaches only this server."""
    fake = _Server()
    real = httpx.Client

    def client(*args: object, timeout: float | None = None, **kwargs: object) -> httpx.Client:
        return real(transport=httpx.MockTransport(fake.handler), timeout=timeout)

    monkeypatch.setattr(httpx, "Client", client)
    return fake


@pytest.fixture
def solo(tmp_path: Path) -> Iterator[Solo]:
    """A kb init install in team mode on SERVER, its store open."""
    _init(tmp_path)
    opened = open_solo(tmp_path)
    try:
        yield opened
    finally:
        opened.store.close()


def test_session_files_are_private_and_never_shown(tmp_path: Path) -> None:
    session = _session("01ARZ3NDEKTSV4RRFFQ69G5FAV")
    save_session(tmp_path, session)
    assert (tmp_path / SESSION_FILE).stat().st_mode & 0o777 == 0o600
    loaded = load_session(tmp_path)
    assert loaded == session  # the positive control: the value was stored and read back
    leaked = "SESSIONVALUE" in repr(loaded) or "SESSIONVALUE" in str(loaded)
    assert not leaked
    for malformed in ("{not json", '{"server_url": "https://kb.test"}', "[]", "\xff"):
        (tmp_path / SESSION_FILE).write_text(malformed)
        assert load_session(tmp_path) is None
    assert forget_session(tmp_path) is True
    assert not (tmp_path / SESSION_FILE).exists()
    assert forget_session(tmp_path) is False
    assert load_session(tmp_path) is None

    pending = PendingLogin(server_url=SERVER, created_at=EXPIRES, verifier="PLANTEDVERIFIER")
    (tmp_path / LOGIN_FILE).write_text(pending.model_dump_json())
    assert load_pending(tmp_path) == pending
    leaked = "PLANTEDVERIFIER" in repr(load_pending(tmp_path))
    assert not leaked
    (tmp_path / LOGIN_FILE).write_text('{"server_url": "https://kb.test", "verifier": "v"}')
    assert load_pending(tmp_path) is None
    (tmp_path / LOGIN_FILE).unlink()
    assert load_pending(tmp_path) is None
    # The S256 challenge, computed apart from the server's own (the test helper's).
    verifier = secrets.token_urlsafe(32)
    assert challenge_for(verifier) == s256_challenge(verifier)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge_for(verifier))


def test_open_remote_refuses_before_any_request(
    tmp_path: Path, server: _Server, solo: Solo
) -> None:
    def refusal() -> str:
        with pytest.raises(RemoteError) as raised, open_remote(solo):
            pass
        return raised.value.code

    assert refusal() == "not_signed_in"
    save_session(tmp_path, _session(solo.person_id, server_url="http://other.test"))
    assert refusal() == "other_server"
    save_session(tmp_path, _session("01ARZ3NDEKTSV4RRFFQ69G5FAV"))
    assert refusal() == "other_person"
    assert server.requests == []

    # The positive control: a trailing "/" in [team] server_url still matches the session.
    set_team_server_url(tmp_path, SERVER + "/")
    save_session(tmp_path, _session(solo.person_id))
    trailing = open_solo(tmp_path)
    try:
        server.answers.append(httpx.Response(200, json={"data": {"ok": True}}))
        with open_remote(trailing) as remote:
            assert remote.get("/me") == {"ok": True}
    finally:
        trailing.store.close()
    [request] = server.requests
    assert str(request.url) == "https://kb.test/me"


PLAIN = "http://kb.example.test"


@pytest.mark.parametrize(
    ("url", "secure"),
    [
        ("https://kb.example.test", True),
        ("https://kb.example.test:8443/", True),
        ("http://127.0.0.1:8787", True),
        ("http://127.9.9.9", True),
        ("http://localhost:8787", True),
        ("http://[::1]:8787", True),
        ("http://kb.example.test", False),
        ("http://127.0.0.1.evil.test", False),
        ("http://localhost.evil.test", False),
        ("http://10.0.0.5:8787", False),
        ("ftp://kb.example.test", False),
        ("https://", False),
        ("http://[::1", False),
        ("", False),
    ],
)
def test_a_server_is_secure_over_https_or_on_this_machine(url: str, secure: bool) -> None:
    assert secure_server(url) is secure


def test_open_remote_refuses_a_plain_http_server_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(tmp_path, server_url=PLAIN)
    solo = open_solo(tmp_path)
    try:
        save_session(tmp_path, _session(solo.person_id, server_url=PLAIN))

        def built(*args: object, **kwargs: object) -> httpx.Client:
            raise AssertionError("no client is built for a plain http server")

        monkeypatch.setattr(httpx, "Client", built)
        with pytest.raises(RemoteError) as refused:
            open_remote(solo).__enter__()
        assert refused.value.code == "insecure_server"
        assert _remote_failure(refused.value, PLAIN, not_found=None) == (
            "kb.example.test is not https: kb signs in only over https, or to this machine",
            1,
        )
        # The session is checked before the scheme: with none, the soft fallbacks stay silent.
        assert forget_session(tmp_path)
        with pytest.raises(RemoteError) as refused:
            open_remote(solo).__enter__()
        assert refused.value.code == "not_signed_in"
    finally:
        solo.store.close()


def test_usable_session_is_the_one_rule(tmp_path: Path) -> None:
    _init(tmp_path)
    solo = open_solo(tmp_path)
    try:
        assert _raised(partial(usable_session, solo)).code == "not_signed_in"
        save_session(tmp_path, _session(solo.person_id, server_url="https://other.test"))
        assert _raised(partial(usable_session, solo)).code == "other_server"
        save_session(tmp_path, _session("01ARZ3NDEKTSV4RRFFQ69G5FAV"))
        assert _raised(partial(usable_session, solo)).code == "other_person"
        right = _session(solo.person_id)
        save_session(tmp_path, right)
        assert usable_session(solo) == right
    finally:
        solo.store.close()


def test_a_remote_path_starts_with_a_slash(server: _Server) -> None:
    with httpx.Client() as client:
        remote = Remote(server_url=SERVER, session=_session("p1"), client=client)
        for call in (
            partial(remote.get, "@evil.test/v1/x"),
            partial(remote.post, "v1/x", {}),
        ):
            with pytest.raises(ValueError) as refused:
                call()
            assert str(refused.value) == "a remote path starts with /"
    assert server.requests == []


def _raised(call: Callable[[], object]) -> RemoteError:
    with pytest.raises(RemoteError) as raised:
        call()
    return raised.value


def test_remote_maps_answers_to_errors_and_lines(
    tmp_path: Path, server: _Server, solo: Solo
) -> None:
    save_session(tmp_path, _session(solo.person_id))

    def answered(response: httpx.Response | Exception) -> RemoteError:
        server.answers.append(response)
        with open_remote(solo) as remote:
            return _raised(lambda: remote.get("/v1/items/01X"))

    def line(response: httpx.Response | Exception, not_found: str | None = None) -> tuple[str, int]:
        return _remote_failure(answered(response), SERVER, not_found=not_found)

    assert line(httpx.Response(404, json={"error": "not found"}), "01X") == ("not found: 01X", 1)
    assert line(httpx.Response(404, json={"error": "not found"})) == ("not found", 1)
    assert line(httpx.Response(403, json={"error": "humans_only"})) == (
        "not allowed: humans_only",
        1,
    )
    refused = answered(
        httpx.Response(400, json={"error": "ValueError", "detail": "give exactly one"})
    )
    assert (refused.code, refused.status, refused.detail) == ("ValueError", 400, "give exactly one")
    assert str(refused) == "ValueError"
    assert _remote_failure(refused, SERVER, not_found=None) == ("give exactly one", 2)
    assert line(httpx.Response(400, json={"error": "ValidationError"})) == ("ValidationError", 2)
    unauthenticated = answered(httpx.Response(401, json={"error": "unauthenticated"}))
    assert (unauthenticated.code, unauthenticated.status) == ("unauthenticated", 401)
    assert _remote_failure(unauthenticated, SERVER, not_found=None) == (
        "your sign-in to kb.test is no longer valid; run kb login",
        1,
    )
    assert line(httpx.Response(409, json={"error": "StoreError"})) == (
        "server refused: StoreError",
        1,
    )
    assert line(httpx.Response(503, json={"error": "BudgetExhausted"})) == (
        "server unavailable: BudgetExhausted",
        1,
    )
    assert line(httpx.ConnectError("refused")) == ("server unreachable (ConnectError)", 1)
    assert line(httpx.ReadTimeout("slow")) == ("server unreachable (ReadTimeout)", 1)
    # Starlette's own plain-text answers, and a JSON one naming no error.
    plain = answered(httpx.Response(405, text="Method Not Allowed"))
    assert (plain.code, plain.status) == ("HTTP 405", 405)
    assert _remote_failure(plain, SERVER, not_found=None) == ("server answered 405", 1)
    no_error = answered(httpx.Response(502, json={"detail": "x"}))
    assert (no_error.code, no_error.status, no_error.detail) == ("HTTP 502", 502, "x")
    assert _remote_failure(no_error, SERVER, not_found=None) == ("server answered 502", 1)
    odd = answered(httpx.Response(418, json={"error": ["x"], "detail": 3}))
    assert (odd.code, odd.detail) == ("HTTP 418", None)
    # Every interpolated value is one safe line.
    assert line(httpx.Response(403, json={"error": "a\nb\x1b[31m"})) == ("not allowed: a b [31m", 1)
    # The refusals before any request, as lines.
    for code in ("other_server", "other_person"):
        assert _remote_failure(RemoteError(code), SERVER, not_found=None) == (
            "your sign-in to kb.test is no longer valid; run kb login",
            1,
        )
    assert _remote_failure(RemoteError("not_signed_in"), SERVER, not_found=None) == (
        "not signed in to kb.test; run kb login",
        1,
    )

    # 2xx answers: the data envelope's content, else the body; a body that is not JSON is
    # bad_response.
    server.answers += [
        httpx.Response(200, json={"data": [1]}),
        httpx.Response(201, json={"written": []}),
        httpx.Response(200, text="<html>"),
    ]
    with open_remote(solo) as remote:
        assert remote.get("/v1/disputes", params={"since": "x"}) == [1]
        assert remote.post("/v1/rule", {"claim": "c"}) == {"written": []}
        assert _raised(lambda: remote.get("/me")).code == "bad_response"
    assert server.requests[-3].url.params["since"] == "x"
    assert server.requests[-2].read() == b'{"claim":"c"}'
    assert server.requests[-2].headers["content-type"] == "application/json"
    assert _raised(lambda: model([1], Brief)).code == "bad_response"
    for data in (None, 3, [{}], {"id": "x"}):
        assert _raised(partial(models, data, Citation)).code == "bad_response"
    assert models([], Citation) == []
    token = _raised(lambda: model({"session": "SESSIONVALUE", "expires_at": "x"}, CliToken))
    assert token.code == "bad_response"
    suppressed = token.__cause__ is None and token.__suppress_context__
    assert suppressed
    parsed = model(
        {"session": "s", "expires_at": EXPIRES.isoformat(), "person_id": "p", "origin": SERVER},
        CliToken,
    )
    assert (parsed.person_id, parsed.origin, parsed.expires_at) == ("p", SERVER, EXPIRES)
    leaked = "SESSIONVALUE" in repr(token) or "SESSIONVALUE" in str(token)
    assert not leaked

    # Every request carried the session cookie and the session's Origin, and no other.
    assert server.requests
    sent = all(
        request.headers.get("cookie") == "hw_session=SESSIONVALUE"
        and request.headers.get("origin") == SERVER
        for request in server.requests
    )
    assert sent

    # A caller's path segment never retargets the request; "." and ".." are not found, unsent.
    sent_before = len(server.requests)
    server.answers.append(httpx.Response(200, json={"data": {}}))
    with open_remote(solo) as remote:
        remote.post(f"/v1/items/{segment('../x')}/confirm", {})
    assert server.requests[-1].url.raw_path == b"/v1/items/..%2Fx/confirm"
    assert segment("a/b?c#d e") == "a%2Fb%3Fc%23d%20e"
    for dots in (".", ".."):
        refused_dots = _raised(partial(segment, dots))
        assert refused_dots.status == 404
        assert _remote_failure(refused_dots, SERVER, not_found="..") == ("not found: ..", 1)
    assert len(server.requests) == sent_before + 1

    # A hand-edited server URL httpx cannot parse is unreachable, and nothing is sent.
    set_team_server_url(tmp_path, "https://kb.test:abc")
    save_session(tmp_path, _session(solo.person_id, server_url="https://kb.test:abc"))
    edited = open_solo(tmp_path)
    try:
        with open_remote(edited) as remote:
            invalid = _raised(lambda: remote.get("/me"))
    finally:
        edited.store.close()
    assert (invalid.code, invalid.status) == ("InvalidURL", None)
    assert _remote_failure(invalid, "https://kb.test:abc", not_found=None) == (
        "server unreachable (InvalidURL)",
        1,
    )
    assert len(server.requests) == sent_before + 1


def test_remote_mode_needs_a_server_url_and_a_store_that_is_not_postgres(tmp_path: Path) -> None:
    _init(tmp_path, server_url=None)
    assert remote_mode(load_config(tmp_path)) is False
    set_team_server_url(tmp_path, SERVER)
    assert remote_mode(load_config(tmp_path)) is True
    path = tmp_path / CONFIG_FILENAME
    text = path.read_text()
    assert 'adapter = "sqlite"' in text
    path.write_text(text.replace('adapter = "sqlite"', 'adapter = "postgres"'))
    config = load_config(tmp_path)
    assert config.team.server_url == SERVER and config.store.adapter == "postgres"
    assert remote_mode(config) is False


def test_with_remote_runs_only_in_remote_mode_and_reports_failures(
    tmp_path: Path, server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    local, member = tmp_path / "local", tmp_path / "member"
    _init(local, server_url=None)
    _init(member)
    ran: list[str] = []

    def body(solo: Solo, remote: object) -> int:
        ran.append(solo.person_id)
        return 0

    assert _with_remote(local, body) is False and ran == []

    def exit_code(run: Callable[[Solo, object], int], *, not_found: str | None = None) -> int:
        capsys.readouterr()
        with pytest.raises(typer.Exit) as raised:
            _with_remote(member, run, not_found=not_found)
        return raised.value.exit_code

    assert exit_code(body) == 1 and ran == []
    assert capsys.readouterr().err == "not signed in to kb.test; run kb login\n"
    person = load_config(member).solo.person_id or load_config(member).solo.harvester_id
    save_session(member, _session(person))
    assert _with_remote(member, body) is True and ran == [person]

    def redaction(solo: Solo, remote: object) -> int:
        raise RedactionError("the blocklisted word")

    assert exit_code(redaction) == 1
    assert capsys.readouterr().err == "RedactionError\n"

    def missing(solo: Solo, remote: object) -> int:
        segment("..")
        return 0

    assert exit_code(missing, not_found="..") == 1
    assert capsys.readouterr().err == "not found: ..\n"
    assert exit_code(lambda solo, remote: 2) == 2
    assert server.requests == []


# 26 characters, an item id's length, holding an ANSI escape and a newline that would forge a
# second line; and an OSC sequence that would retitle the terminal.
HOSTILE_ID = "\x1b[2J\nFORGED" + "Z" * 15
HOSTILE_FLAG = "\x1b]0;owned\x07flag"
SAFE_ID = "[2J FORGED" + "Z" * 15
SAFE_FLAG = "]0;owned flag"


def test_server_text_prints_as_one_safe_line(tmp_path: Path, server: _Server) -> None:
    """A recorded server answer naming a hostile id prints it, wherever it is printed, as one
    line with no control character: kb review accept and show with --server, and kb search."""
    _init(tmp_path)
    save_session(tmp_path, _session(load_config(tmp_path).solo.person_id or ""))
    assert len(HOSTILE_ID) == 26
    runner = CliRunner()

    def kb(*args: str) -> list[str]:
        # color=True: click keeps escape sequences, as a terminal would get them.
        result = runner.invoke(app, [*args, "--dir", str(tmp_path)], color=True)
        assert result.exit_code == 0
        raw = any(c in result.output for c in ("\x1b", "\x07"))
        assert not raw
        return result.output.splitlines()

    report = {
        "written": [
            {"id": HOSTILE_ID, "outcome": "merged", "target_id": HOSTILE_ID, "reason": None},
            {"id": HOSTILE_ID, "outcome": "rejected", "target_id": None, "reason": HOSTILE_ID},
            {"id": HOSTILE_ID, "outcome": "written", "target_id": None, "reason": None},
        ],
        "skipped_flagged": [HOSTILE_ID],
        "not_found": [],
        "stopped": HOSTILE_ID,
    }
    server.answers.append(httpx.Response(200, json={"data": report}))
    assert kb("review", "accept", "--server", "doc-key") == [
        f"merged {SAFE_ID} into {SAFE_ID}",
        f"rejected {SAFE_ID}: {SAFE_ID}",
        f"written {SAFE_ID}",
        f"skipped 1 injection-suspect candidates: {SAFE_ID}; "
        "pass --include-flagged to accept them deliberately",
        f"stopped: {SAFE_ID}",
    ]

    item = make_item(Status.CANDIDATE, id=HOSTILE_ID, claim="Deploys happen on Tuesday.")
    item = item.model_copy(update={"flags": [HOSTILE_FLAG]})
    document = QueueDocument(
        key="doc-key",
        link="https://wiki.example.test/doc",
        source_type="manual",
        items=[item],
        flagged=[],
        pending_write=[],
        oldest=T0,
    )
    server.answers.append(httpx.Response(200, json={"data": [document.model_dump(mode="json")]}))
    shown = kb("review", "show", "--server", "doc-key")
    assert shown[1] == f"  {SAFE_ID}  [fact]  Deploys happen on Tuesday.  flags: {SAFE_FLAG}"

    citation = Citation(
        id=HOSTILE_ID,
        claim="Deploys happen on Tuesday.",
        kind=Kind.FACT,
        status=Status.ACTIVE,
        scope="team:platform",
        project=None,
        topics=[],
        flags=[],
        valid_from=T0,
        sources=[],
    )
    server.answers.append(httpx.Response(200, json={"data": [citation.model_dump(mode="json")]}))
    assert kb("search", "deploys") == [f"active     {SAFE_ID}  Deploys happen on Tuesday."]
