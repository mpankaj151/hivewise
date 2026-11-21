"""The CLI sign-in handoff: GET /auth/cli shows a signed-in person a short-lived code sealed to
the CLI's S256 challenge, and POST /auth/cli/token turns that code and its verifier into a
session. Then `kb login` and `kb logout` end to end against the app, the member's httpx.Client
being the app's own TestClient.

Every code, verifier and session here is synthetic, and every check of one against text is a
bare boolean computed first, so no failure message prints it.
"""

from __future__ import annotations

import html
import json
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from starlette.testclient import TestClient

from hivewise_core.config import load_config
from hivewise_core.keys import generate_private_key
from hivewise_core.records import Person
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE_PERSON, FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_harvester import cli, remote
from hivewise_harvester.keys import enrolment_url
from hivewise_harvester.remote import LOGIN_FILE, SESSION_FILE, load_pending, load_session
from hivewise_harvester.solo import open_solo, set_team_server_url
from hivewise_server.context import ServerContext
from hivewise_server.routes.cli import CLI_CODE_TTL
from hivewise_server.session import OIDC_COOKIE, SESSION_COOKIE, seal
from hivewise_server.testing import (
    TEST_ORIGIN,
    MemberKb,
    Recorded,
    UnclosedClient,
    agent_token,
    audit_rows,
    bearer,
    cli_login,
    member_directory,
    obo_grant,
    person_bearer,
    persons,
    s256_challenge,
)

# A person id of the shape sign_in mints, which no one here signed in as.
OTHER = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
_CODE = re.compile(r'id="cli-code">([^<]+)<')
_CSRF = re.compile(r'<input type="hidden" name="csrf" value="([^"]*)">')
_REFUSED = [("refused_cli_sign_in", "anonymous", None, None)]


def _verifier() -> str:
    """A fresh synthetic PKCE verifier, as kb login makes one."""
    return secrets.token_urlsafe(32)


def _code(client: TestClient, challenge: str) -> str:
    """The code GET /auth/cli shows the signed-in browser for `challenge`."""
    page = client.get("/auth/cli", params={"challenge": challenge})
    assert page.status_code == 200
    found = _CODE.search(page.text)
    assert found is not None
    return html.unescape(found.group(1))


def _exchange(client: TestClient, code: str, verifier: str) -> httpx.Response:
    return client.post("/auth/cli/token", json={"code": code, "verifier": verifier})


def test_the_cli_page_needs_a_session_and_shows_a_code_bound_to_the_challenge(
    client: TestClient, store: Store, signed_in: Callable[..., Person]
) -> None:
    verifier = _verifier()
    challenge = s256_challenge(verifier)

    # No session: the browser signs in and comes back to this page.
    away = client.get("/auth/cli", params={"challenge": challenge}, follow_redirects=False)
    assert away.status_code == 302
    assert away.headers["location"].startswith("/auth/login?next=%2Fauth%2Fcli%3Fchallenge%3D")
    comes_back = challenge in away.headers["location"]
    assert comes_back
    # A challenge that is not an S256 output, and a bearer, are refused.
    for bad in ("x", challenge + "A", challenge[:-1] + "=", challenge + "\n"):
        refused = client.get("/auth/cli", params={"challenge": bad})
        assert (refused.status_code, refused.json()) == (400, {"error": "ValidationError"})
    missing = client.get("/auth/cli")
    assert (missing.status_code, missing.json()) == (400, {"error": "ValidationError"})
    person = signed_in("sub-1", name="<i>Al</i>")
    with_bearer = client.get(
        "/auth/cli", params={"challenge": challenge}, headers=bearer("hwt_synthetic")
    )
    assert (with_bearer.status_code, with_bearer.json()) == (400, {"error": "session_only"})

    seen = len(store.query_audit())
    page = client.get("/auth/cli", params={"challenge": challenge})
    assert page.status_code == 200
    # The page shows the code: each check of its text is a bare boolean, so no failure
    # prints it.
    scripted = "<script" in page.text
    assert not scripted
    escaped = "&lt;i&gt;Al&lt;/i&gt;" in page.text and "<i>Al</i>" not in page.text
    assert escaped
    named = f"signed in as &lt;i&gt;Al&lt;/i&gt; ({person.person_id})" in page.text
    assert named
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    found = _CODE.search(page.text)
    assert found is not None
    code = html.unescape(found.group(1))
    pasted = f"paste it into the terminal where you ran kb login: kb login --code {code}"
    shown = pasted in html.unescape(page.text)
    assert shown  # a bare boolean: a failure never prints the code
    warned = "if you did not just run kb login, close this page" in page.text
    assert warned
    # One issue_cli_code row naming the person, and no part of the code or challenge.
    rows = store.query_audit()[seen:]
    assert [(e.action, e.actor, e.item_id, e.related_id) for e in rows] == [
        ("issue_cli_code", person.person_id, None, None)
    ]
    leaked = any(code in e.model_dump_json() or challenge in e.model_dump_json() for e in rows)
    assert not leaked


def test_the_code_and_its_verifier_buy_a_session_that_reads_as_the_person(
    client: TestClient, store: Store, signed_in: Callable[..., Person]
) -> None:
    person = signed_in("sub-1", name="Alice")
    verifier = _verifier()
    code = _code(client, s256_challenge(verifier))
    seen = len(store.query_audit())

    answer = _exchange(client, code, verifier)
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert set(body) == {"session", "expires_at", "person_id", "origin"}
    assert (body["person_id"], body["origin"]) == (person.person_id, TEST_ORIGIN)
    session = body["session"]
    assert audit_rows(store, seen) == [("cli_sign_in", person.person_id, None, person.person_id)]

    # The session alone, as the CLI sends it, reads as the person in person.
    client.cookies.clear()
    headers = {"Cookie": f"{SESSION_COOKIE}={session}", "Origin": body["origin"]}
    me = client.get("/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["person"]["person_id"] == person.person_id
    assert me.json()["admin"] is False and "enrol_command" in me.json()
    searched = client.post("/v1/search", json={"query": "x"}, headers=headers)
    assert searched.status_code == 200, searched.text
    # Without the Origin the token response named, a cookie write is refused.
    origin = client.headers.pop("origin")
    try:
        cross = client.post(
            "/v1/search", json={"query": "x"}, headers={"Cookie": f"{SESSION_COOKIE}={session}"}
        )
    finally:
        client.headers["origin"] = origin
    assert (cross.status_code, cross.json()) == (403, {"error": "csrf"})

    texts = [event.model_dump_json() for event in store.query_audit()]
    assert any("cli_sign_in" in text for text in texts)  # the rows were read
    leaked = any(secret in text for text in texts for secret in (code, verifier, session))
    assert not leaked


def test_cli_code_exchange_refuses_foreign_and_stale_codes(
    client: TestClient,
    store: Store,
    ctx: ServerContext,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    clock: FakeClock,
) -> None:
    persons(store)
    _, record = agent_token(client, signed_in, "sub-p1")
    grant = obo_grant(client, record.token_id, headers=person_bearer(issuer, "p2"))
    person = signed_in("sub-1", name="Alice")
    verifier = _verifier()
    challenge = s256_challenge(verifier)
    code = _code(client, challenge)
    session_cookie = client.cookies[SESSION_COOKIE]
    login = client.get("/auth/login", follow_redirects=False)
    oidc_cookie = login.cookies[OIDC_COOKIE]
    enrol_page = client.get(
        enrolment_url(
            TEST_ORIGIN, generate_private_key(), label="laptop", person_id=person.person_id
        )
    )
    assert enrol_page.status_code == 200
    found = _CSRF.search(enrol_page.text)
    assert found is not None
    enrol_csrf = html.unescape(found.group(1))
    unstored = seal(
        {"person_id": OTHER, "challenge": challenge},
        secret=ctx.session_secret,
        now=ctx.clock(),
        ttl=CLI_CODE_TTL,
        purpose="cli",
    )
    flipped = code[:-1] + ("0" if code[-1] != "0" else "1")

    def refused(presented: str, with_verifier: str = verifier) -> None:
        seen = len(store.query_audit())
        answer = _exchange(client, presented, with_verifier)
        # A bare boolean: a code wrongly accepted never prints the session it minted.
        refused_ok = answer.status_code == 400 and answer.json() == {"error": "cli_code"}
        assert refused_ok
        assert audit_rows(store, seen) == _REFUSED

    refused(code, _verifier())  # another verifier
    refused(code, "é" * 43)  # one no S256 input ever is
    for foreign in (session_cookie, grant, oidc_cookie, enrol_csrf, unstored, flipped, "x", ""):
        refused(foreign)
    # The positive control: the code itself still buys a session before it goes stale.
    assert _exchange(client, code, verifier).status_code == 200
    clock.tick(minutes=6)
    refused(code)

    seen = len(store.query_audit())
    extra = client.post("/auth/cli/token", json={"code": "x", "verifier": "y", "extra": "z"})
    assert (extra.status_code, extra.json()) == (400, {"error": "ValidationError"})
    plain = client.post(
        "/auth/cli/token",
        content=json.dumps({"code": code, "verifier": verifier}),
        headers={"Content-Type": "text/plain"},
    )
    # The real code and verifier: a bare boolean, so a wrong acceptance never prints a session.
    plain_refused = plain.status_code == 415 and plain.json() == {"error": "content_type"}
    assert plain_refused
    assert not [row for row in audit_rows(store, seen) if row[0] == "cli_sign_in"]


def test_kb_login_keeps_the_session_private_and_bound(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    alice = signed_in("sub-1", name="Alice")
    bob = signed_in("sub-2", name="Bob")
    seeded = {person.person_id: person for person in persons(store)}

    # A seeded person's directory names them, past rewrite_solo_identity's ULID check.
    p1 = load_config(member_directory(tmp_path, seeded["p1"])).solo
    assert (p1.person_id, p1.scope) == ("p1", "person:p1")

    directory = member_directory(tmp_path, alice)
    kb = MemberKb(directory, client)
    # No sign-in in progress: no login.json, or one that does not load.
    no_login = kb("login", "--code", "x", code=1)
    assert no_login.stderr.splitlines() == ["no sign-in in progress; run kb login"]
    planted = {"server_url": TEST_ORIGIN, "verifier": "PLANTEDVERIFIER"}
    (directory / LOGIN_FILE).write_text(json.dumps(planted))
    malformed = kb("login", "--code", "x", code=1)
    assert malformed.stderr.splitlines() == ["no sign-in in progress; run kb login"]
    planted_kept = "PLANTEDVERIFIER" in (directory / LOGIN_FILE).read_text()
    assert planted_kept  # the positive control: the planted file was there to read
    leaked = any("PLANTEDVERIFIER" in text for text in kb.printed)
    assert not leaked

    # The link and the stored server URL drop a trailing "/" in [team] server_url.
    set_team_server_url(directory, "https://testserver/")
    started = kb("login")
    link = started.stdout.splitlines()[-1]
    assert link.startswith("https://testserver/auth/cli?challenge=")
    cli_login(kb, client, signed_in, "sub-1")
    saved = load_session(directory)
    assert saved is not None and saved.server_url == TEST_ORIGIN
    assert saved.person_id == alice.person_id
    assert (directory / SESSION_FILE).stat().st_mode & 0o777 == 0o600
    assert not (directory / LOGIN_FILE).exists()
    assert kb.printed  # the output was kept
    leaked = any(saved.session in text for text in kb.printed)
    assert not leaked
    last = kb.printed[-2].splitlines()[-1]
    assert last.startswith(f"signed in to testserver as {alice.person_id} until ")

    status = kb("status").stdout.splitlines()
    leaves = next(i for i, line in enumerate(status) if line.startswith("text leaves this machine"))
    assert status[leaves + 1].startswith(f"signed in: testserver as {alice.person_id} until ")
    report = json.loads(kb("status", "--json").stdout)
    assert report["signed_in"] == {
        "server": "testserver",
        "person_id": alice.person_id,
        "expires_at": saved.expires_at.isoformat(),
    }
    leaked = any(saved.session in text for text in kb.printed)
    assert not leaked
    solo = open_solo(directory)
    try:
        with remote.open_remote(solo) as server:
            assert server.get("/me")["person"]["person_id"] == alice.person_id
    finally:
        solo.store.close()

    # Bob's directory signed in through alice's browser session: refused, nothing saved.
    bobs = member_directory(tmp_path, bob)
    bob_kb = MemberKb(bobs, client)
    cli_login(bob_kb, client, signed_in, "sub-1", code=1)
    assert bob_kb.printed[-1].splitlines() == [
        f"signed in as {alice.person_id}, but [solo] person_id is {bob.person_id}; "
        "run the kb enrol line /me shows, then kb login"
    ]
    assert not (bobs / SESSION_FILE).exists()

    # A stale code is not accepted, and the sign-in in progress is over.
    link = kb("login").stdout.splitlines()[-1]
    signed_in("sub-1")
    target = urlsplit(link)
    page = client.get(f"{target.path}?{target.query}")
    found = _CODE.search(page.text)
    assert found is not None
    clock.tick(minutes=6)
    stale = kb("login", "--code", html.unescape(found.group(1)), code=1)
    assert stale.stderr.splitlines() == ["the code was not accepted; run kb login again"]
    assert not (directory / LOGIN_FILE).exists()
    assert (directory / SESSION_FILE).exists()  # the earlier sign-in stands

    assert kb("logout").stdout.splitlines() == ["signed out of testserver"]
    assert not (directory / SESSION_FILE).exists()
    assert kb("logout").stdout.splitlines() == ["not signed in"]
    status = kb("status").stdout.splitlines()
    assert "signed in: no (run kb login)" in status
    assert json.loads(kb("status", "--json").stdout)["signed_in"] is None


def test_member_kb_never_fails_naming_a_secret(
    client: TestClient, signed_in: Callable[..., Person], tmp_path: Path
) -> None:
    """MemberKb's wrong-exit failure names the exit code and stderr's first line, and
    withholds that line when it holds the saved session or the --code given."""
    directory = member_directory(tmp_path, signed_in("sub-1", name="Alice"))
    kb = MemberKb(directory, client)
    planted = "PLANTEDSESSIONVALUE"
    saved = remote.CliSession(
        server_url=TEST_ORIGIN,
        person_id=OTHER,
        origin=TEST_ORIGIN,
        expires_at=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
        session=planted,
    )
    remote.save_session(directory, saved)

    def failure(*args: str) -> str:
        with pytest.raises(AssertionError) as raised:
            kb(*args)  # each exits 1, not the default 0
        return str(raised.value)

    # The positive control: a line holding no secret is shown.
    shown = failure("review", "show", "nothing-here")
    assert shown == "kb exited 1, not 0: not found: nothing-here"
    shown = failure("review", "show", planted)
    leaked = planted in shown
    assert not leaked
    assert shown == "kb exited 1, not 0: (withheld)"
    code = "PLANTEDCODE"
    shown = failure("login", "--code", code)
    leaked = code in shown
    assert not leaked


INSECURE = "kb.example.test is not https: kb signs in only over https, or to this machine"
PLAIN = "http://kb.example.test"


def test_kb_login_refuses_a_plain_http_server(
    client: TestClient, recorded: Recorded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    directory = member_directory(tmp_path, ALICE_PERSON)
    set_team_server_url(directory, PLAIN)
    kb = MemberKb(directory, client, recorded)
    assert kb("login", code=1).stderr.splitlines() == [INSECURE]
    assert not (directory / LOGIN_FILE).exists()  # nothing written before the refusal
    assert kb("login", "--code", "x", code=1).stderr.splitlines() == [INSECURE]
    assert kb.requests == []


def test_a_remote_command_refuses_a_plain_http_server(
    client: TestClient, recorded: Recorded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    directory = member_directory(tmp_path, ALICE_PERSON)
    set_team_server_url(directory, PLAIN)
    value = "PLANTEDSESSIONVALUE"
    saved = remote.CliSession(
        server_url=PLAIN,
        person_id=ALICE_PERSON.person_id,
        origin=PLAIN,
        expires_at=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
        session=value,
    )
    remote.save_session(directory, saved)
    kb = MemberKb(directory, client, recorded)
    assert kb("questions", "list", code=1).stderr.splitlines() == [INSECURE]
    assert kb.requests == []
    leaked = any(value in text for text in kb.printed)
    assert not leaked


def test_kb_login_reports_a_session_it_cannot_save(
    client: TestClient,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))

    def unwritable(directory: Path, session: remote.CliSession) -> None:
        raise PermissionError("synthetic: the directory is read-only")

    monkeypatch.setattr(cli, "save_session", unwritable)
    directory = member_directory(tmp_path, signed_in("sub-alice", name="Alice"))
    kb = MemberKb(directory, client, recorded)
    cli_login(kb, client, signed_in, "sub-alice", code=1)
    assert kb.printed[-1].splitlines()[-1] == "session.json not written (PermissionError)"
    traced = "Traceback" in "".join(kb.printed)
    assert not traced
    assert load_pending(directory) is not None
    assert not (directory / SESSION_FILE).exists()
