"""The server application: sealed values, the browser sign-in flow and its session cookie,
/healthz and /me, the error mapping, the server context and the `kb server` entry point."""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import tracemalloc
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

from hivewise_core.config import CONFIG_FILENAME, default_config_toml
from hivewise_core.errors import (
    BudgetExhausted,
    CandidateError,
    ConfigError,
    NotAuthorised,
    NotFound,
    RedactionError,
    RulingBlocked,
    StoreError,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import Dispute, Person
from hivewise_core.schema import Author, Link, LinkType, MergedSource, Source, new_item_id
from hivewise_core.store import Store
from hivewise_core.testing.factories import (
    T0,
    TEAM_PERSONS,
    FakeClock,
    make_dispute,
    make_item,
)
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.slack import SIGNING_SECRET, FakeSlack
from hivewise_harvester.push import PUSH_BATCH_ITEMS, PushBatch, payload
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import require_dsn
from hivewise_server import context as server_context
from hivewise_server import handlers, main
from hivewise_server.app import build_app, transport_security
from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyInvalid, ContentTypeError, http_error, json_error, tool_error
from hivewise_server.oidc import OidcError
from hivewise_server.principals import Forbidden, OnBehalfOfRejected, Unauthenticated
from hivewise_server.routes import (
    MAX_BODY_BYTES,
    MAX_JSON_DEPTH,
    MAX_JSON_NODES,
    json_body,
    json_shape,
    nesting_depth,
)
from hivewise_server.session import seal, unseal
from hivewise_server.slack import app as slack_app
from hivewise_server.testing import (
    SESSION_SECRET,
    TEST_ORIGIN,
    Recorded,
    agent_token,
    audit_rows,
    bearer,
    mcp_call,
    person_bearer,
    persons,
    s256_challenge,
    token_form,
)

SECRET = b"s" * 32
PURPOSES = ("session", "oidc", "enrol", "obo")
CALLBACK = "https://testserver/auth/callback"


def _query(response: httpx.Response) -> dict[str, str]:
    """The single-valued query of a redirect's Location."""
    return {k: v for k, [v] in parse_qs(urlsplit(response.headers["location"]).query).items()}


def _cookie(response: httpx.Response, name: str) -> str:
    """The one Set-Cookie line of the response for `name`."""
    [line] = [c for c in response.headers.get_list("set-cookie") if c.startswith(f"{name}=")]
    return line


def _callback(
    client: TestClient, issuer: FakeIssuer, sub: str, *, login: str = "/auth/login"
) -> httpx.Response:
    """The browser flow for `sub` from `login` up to the callback's answer, not followed."""
    query = _query(client.get(login, follow_redirects=False))
    code = issuer.grant(sub, nonce=query["nonce"])
    return client.get(
        "/auth/callback", params={"code": code, "state": query["state"]}, follow_redirects=False
    )


def _context(
    kb_dir: Path, issuer: FakeIssuer, clock: FakeClock, store: Store, http: httpx.Client
) -> ServerContext:
    """A context opened as the ctx fixture opens it, over kb_dir's kb.toml as it now is."""
    return ServerContext.open(kb_dir, http=http, clock=clock, store=store)


# --- sealed values ------------------------------------------------------------------------


def _signed(body: bytes) -> str:
    """`body` base64url-encoded and MACed under SECRET as seal signs, whatever it holds."""
    encoded = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
    return f"{encoded}.{hmac.new(SECRET, encoded.encode(), hashlib.sha256).hexdigest()}"


def test_seal_and_unseal_round_trip_expire_and_reject_tampering(clock: FakeClock) -> None:
    now, ttl = clock(), timedelta(minutes=10)
    exp = int((now + ttl).timestamp())
    for purpose in PURPOSES:
        text = seal({"person_id": "p1"}, secret=SECRET, now=now, ttl=ttl, purpose=purpose)
        assert re.fullmatch(r"[A-Za-z0-9_-]+\.[0-9a-f]{64}", text)  # cookie-safe, unpadded
        opened = unseal(text, secret=SECRET, now=now, purpose=purpose)
        assert opened == {"person_id": "p1", "purpose": purpose, "exp": exp}
        # Sealed for one purpose, it is nothing for any other.
        for other in PURPOSES:
            if other != purpose:
                assert unseal(text, secret=SECRET, now=now, purpose=other) is None, other

    text = seal({"person_id": "p1"}, secret=SECRET, now=now, ttl=ttl, purpose="session")
    # It holds until its exp, and not at it.
    before = now + ttl - timedelta(seconds=1)
    assert unseal(text, secret=SECRET, now=before, purpose="session") is not None
    assert unseal(text, secret=SECRET, now=now + ttl, purpose="session") is None
    # Under another secret, or with any one character changed, it is nothing.
    assert unseal(text, secret=b"t" * 32, now=now, purpose="session") is None
    for i, char in enumerate(text):
        flipped = text[:i] + ("B" if char == "A" else "A") + text[i + 1 :]
        assert unseal(flipped, secret=SECRET, now=now, purpose="session") is None, i
    # A payload cannot name its own purpose or expiry: seal's stand.
    forged = seal(
        {"person_id": "p1", "purpose": "session", "exp": exp + 10**6},
        secret=SECRET,
        now=now,
        ttl=ttl,
        purpose="enrol",
    )
    assert unseal(forged, secret=SECRET, now=now, purpose="session") is None
    assert unseal(forged, secret=SECRET, now=now, purpose="enrol") == {
        "person_id": "p1",
        "purpose": "enrol",
        "exp": exp,
    }
    # A bad shape is nothing, and so is a correctly MACed body that is not a sealed object.
    for bad in ("", "no-dot", ".", f"{text}.extra", "é.é"):
        assert unseal(bad, secret=SECRET, now=now, purpose="session") is None, bad
    for body in (
        b"not json",
        b"\xff",
        b"[1, 2]",
        b'{"purpose": "session"}',
        b'{"purpose": "session", "exp": "soon"}',
        b'{"purpose": "session", "exp": true}',
    ):
        assert unseal(_signed(body), secret=SECRET, now=now, purpose="session") is None, body
    # The positive control for the hand-signed values: a well-formed body opens.
    well_formed = _signed(json.dumps({"purpose": "session", "exp": exp}).encode())
    assert unseal(well_formed, secret=SECRET, now=now, purpose="session") == {
        "purpose": "session",
        "exp": exp,
    }


def test_a_sealed_enrol_value_is_not_a_session(
    client: TestClient, ctx: ServerContext, signed_in: Callable[..., Person]
) -> None:
    person = signed_in("sub-1")
    client.cookies.clear()
    assert client.get("/me").status_code == 401
    now, ttl = ctx.clock(), timedelta(minutes=10)
    payload = {"person_id": person.person_id, "key": "k"}
    for purpose in ("enrol", "oidc", "obo"):
        sealed = seal(payload, secret=ctx.session_secret, now=now, ttl=ttl, purpose=purpose)
        client.cookies.set("hw_session", sealed)
        me = client.get("/me")
        assert (me.status_code, me.json()) == (401, {"error": "unauthenticated"}), purpose
    # The positive control: the same payload sealed as a session is one.
    client.cookies.set(
        "hw_session",
        seal(payload, secret=ctx.session_secret, now=now, ttl=ttl, purpose="session"),
    )
    assert client.get("/me").json()["person"]["person_id"] == person.person_id


# --- routes -------------------------------------------------------------------------------


def test_healthz_needs_no_auth_and_me_needs_a_session(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"ok": True}
    me = client.get("/me")
    assert me.status_code == 401 and me.json() == {"error": "unauthenticated"}
    # resource_server_url=None: no OAuth flow is advertised.
    assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 404
    unauthenticated = client.post("/mcp", json={})
    assert unauthenticated.status_code == 401
    assert "resource_metadata" not in unauthenticated.headers["www-authenticate"]


def test_the_conftest_app_records_every_request(
    client: TestClient, recorded: Recorded, issuer: FakeIssuer, seeded: Seeded
) -> None:
    assert client.get("/healthz").status_code == 200
    assert "/healthz" in [path for path, _ in recorded.requests]
    # The refusal comes before the body is read, so no body is recorded for it.
    refused = client.post("/v1/search", json={"query": "x"})
    assert refused.status_code == 401
    assert "/v1/search" in [path for path, _ in recorded.requests]
    found = client.post(
        "/v1/search", json={"query": "recorded body"}, headers=person_bearer(issuer, "p1")
    )
    assert found.status_code == 200
    assert any(b"recorded body" in body for body in recorded.request_bodies)


def test_healthz_reads_the_store_and_answers_503_when_the_read_fails(
    client: TestClient,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    real = store.get_person
    reads: list[str] = []

    def counted(person_id: str) -> Person | None:
        reads.append(person_id)
        return real(person_id)

    monkeypatch.setattr(store, "get_person", counted)
    healthy = client.get("/healthz")
    assert (healthy.status_code, healthy.json()) == (200, {"ok": True})
    assert len(reads) == 1  # one cheap store read per probe

    # A store that cannot be read, a lost Postgres connection among them, is unhealthy, so a
    # supervisor sees the outage; the log names the failure's type and nothing else.
    for failure in (StoreError("postgres: OperationalError"), RuntimeError("anything at all")):

        def failing(person_id: str, failure: Exception = failure) -> Person | None:
            raise failure

        monkeypatch.setattr(store, "get_person", failing)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hivewise_server"):
            down = client.get("/healthz")
        assert (down.status_code, down.json()) == (503, {"error": "unavailable"})
        logged = [r.getMessage() for r in caplog.records if r.name == "hivewise_server"]
        assert logged == [f"healthz: store read failed: {type(failure).__name__}"]
        assert all(r.exc_info is None for r in caplog.records)
    monkeypatch.setattr(store, "get_person", real)
    assert client.get("/healthz").status_code == 200  # healthy again once the store answers


def test_healthz_sees_a_lost_postgres_connection_and_the_server_recovers(
    client: TestClient, store: Store, issuer: FakeIssuer
) -> None:
    if not isinstance(store, PgStore):
        pytest.skip("a Postgres connection only")
    persons(store)
    p1 = person_bearer(issuer, "p1")
    assert client.get("/me", headers=p1).status_code == 200
    with psycopg.connect(require_dsn(), autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (store._conn.info.backend_pid,))
    # The probe that meets the lost connection answers 503; the next call reopens it, and
    # the server serves again without a restart.
    down = client.get("/healthz")
    assert (down.status_code, down.json()) == (503, {"error": "unavailable"})
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/me", headers=p1).status_code == 200


def test_the_harness_runs_on_https(
    client: TestClient, ctx: ServerContext, issuer: FakeIssuer
) -> None:
    assert str(client.base_url) == TEST_ORIGIN == ctx.public_url == "https://testserver"
    callback = _callback(client, issuer, "sub-1")
    assert callback.status_code == 303, callback.text
    assert "Secure" in _cookie(callback, "hw_session")
    assert client.get("/me").status_code == 200


def test_login_redirects_to_the_issuer_with_pkce_and_callback_signs_in(
    client: TestClient, issuer: FakeIssuer, store: Store, signed_in: Callable[..., Person]
) -> None:
    login = client.get("/auth/login", follow_redirects=False)
    assert login.status_code == 302
    location = urlsplit(login.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == f"{issuer.issuer}/authorize"
    query = _query(login)
    assert (query["client_id"], query["redirect_uri"]) == (issuer.client_id, CALLBACK)
    assert query["code_challenge_method"] == "S256" and query["state"] and query["nonce"]
    oidc_cookie = _cookie(login, "hw_oidc")
    for flag in ("HttpOnly", "Max-Age=600", "Path=/", "SameSite=lax"):
        assert flag in oidc_cookie, flag
    assert "Secure" in oidc_cookie  # public_url is https

    # The callback posts the login's verifier and the callback URL, and sets the session.
    code = issuer.grant("sub-0", nonce=query["nonce"])
    callback = client.get(
        "/auth/callback", params={"code": code, "state": query["state"]}, follow_redirects=False
    )
    assert (callback.status_code, callback.headers["location"]) == (303, "/me")
    form = token_form(issuer)
    assert form["code"] == code and s256_challenge(form["code_verifier"]) == query["code_challenge"]
    assert form["redirect_uri"] == CALLBACK
    session_cookie = _cookie(callback, "hw_session")
    for flag in ("HttpOnly", f"Max-Age={12 * 3600}", "Path=/", "SameSite=lax"):
        assert flag in session_cookie, flag
    assert "Secure" in session_cookie
    assert "Max-Age=0" in _cookie(callback, "hw_oidc")  # the login state is spent
    assert "hw_oidc" not in client.cookies

    person = signed_in("sub-1", email="root@example.test", name="Root")
    assert person.admin is True and person.identities.oidc_subject == "sub-1"
    assert store.get_person(person.person_id) == person
    me = client.get("/me").json()
    assert me["person"]["person_id"] == person.person_id
    assert me["scopes"] == [f"person:{person.person_id}"]
    assert me["enrol_command"] == (
        f"kb enrol https://testserver --person-id {person.person_id} --display-name Root"
    )
    assert "Set-Cookie" not in client.get("/me").headers  # the session is not re-issued
    # A display name is quoted for the shell.
    other = signed_in("sub-2", email="dev@example.test", name="Dev O'Neil")
    assert other.admin is False
    assert client.get("/me").json()["enrol_command"].endswith("--display-name 'Dev O'\"'\"'Neil'")


def test_callback_refuses_a_wrong_state_a_bad_code_and_a_wrong_nonce(
    client: TestClient, issuer: FakeIssuer, store: Store, clock: FakeClock
) -> None:
    def refused(response: httpx.Response, error: str, *, code: str) -> None:
        assert (response.status_code, response.json()) == (400, {"error": error})
        assert code not in response.text and "eyJ" not in response.text  # no code, no JWT
        assert "hw_session" not in response.headers.get("set-cookie", "")

    def login() -> dict[str, str]:
        return _query(client.get("/auth/login", follow_redirects=False))

    def callback(code: str, state: str) -> httpx.Response:
        return client.get(
            "/auth/callback", params={"code": code, "state": state}, follow_redirects=False
        )

    # Another state than the login's: the code is never exchanged.
    query = login()
    posts = len([r for r in issuer.requests if r.method == "POST"])
    code = issuer.grant("sub-1", nonce=query["nonce"])
    refused(callback(code, "another-state"), "oidc_state", code=code)
    assert len([r for r in issuer.requests if r.method == "POST"]) == posts
    # No login state at all.
    query = login()
    client.cookies.delete("hw_oidc")
    code = issuer.grant("sub-1", nonce=query["nonce"])
    refused(callback(code, query["state"]), "oidc_state", code=code)
    # A login state past its ten minutes.
    query = login()
    clock.tick(minutes=10)
    code = issuer.grant("sub-1", nonce=query["nonce"])
    refused(callback(code, query["state"]), "oidc_state", code=code)
    # A code the token endpoint refuses.
    query = login()
    refused(callback("bad-code", query["state"]), "oidc_token_endpoint", code="bad-code")
    assert "hw_oidc" not in client.cookies  # a failed exchange ends the sign-in
    # An id token for another nonce, though the verifier and callback URL posted are right.
    query = login()
    code = issuer.grant("sub-1", nonce="another-nonce")
    refused(callback(code, query["state"]), "oidc_nonce", code=code)
    form = token_form(issuer)
    assert s256_challenge(form["code_verifier"]) == query["code_challenge"]
    assert form["redirect_uri"] == CALLBACK

    assert store.list_persons() == []
    events = store.query_audit()
    assert [(e.action, e.actor, e.item_id) for e in events] == [
        ("refused_sign_in", "anonymous", None)
    ] * 5
    # The positive control: the same browser signs in with an honest callback.
    query = login()
    code = issuer.grant("sub-1", nonce=query["nonce"])
    assert callback(code, query["state"]).status_code == 303
    [person] = store.list_persons()
    assert person.identities.oidc_subject == "sub-1"


def test_an_api_audience_still_signs_people_in_through_the_callback(
    kb_dir: Path,
    issuer: FakeIssuer,
    clock: FakeClock,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = kb_dir / CONFIG_FILENAME
    assert path.read_text().endswith(f'client_id = "{issuer.client_id}"\n')  # [oidc] is last
    path.write_text(path.read_text() + 'audience = "api://hivewise"\n')
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    with httpx.Client(transport=issuer.transport()) as http:
        ctx = _context(kb_dir, issuer, clock, store, http)
        assert ctx.oidc.config.audience == "api://hivewise"
        with TestClient(
            build_app(ctx), base_url=TEST_ORIGIN, headers={"Origin": TEST_ORIGIN}
        ) as client:
            callback = _callback(client, issuer, "sub-1")  # a default-audience id token
            assert callback.status_code == 303, callback.text
            assert "hw_session" in client.cookies
            me = client.get("/me")
            assert me.status_code == 200
            assert me.json()["person"]["identities"]["oidc_subject"] == "sub-1"


def test_the_server_ingest_context_reads_the_questions_settings(
    kb_dir: Path,
    issuer: FakeIssuer,
    clock: FakeClock,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = kb_dir / CONFIG_FILENAME
    text = path.read_text()
    assert "escalate_days = 3" in text and "# auto_close_confidence = 0.9" in text
    path.write_text(
        text.replace("escalate_days = 3", "escalate_days = 5").replace(
            "# auto_close_confidence = 0.9", "auto_close_confidence = 0.9"
        )
    )
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    with httpx.Client(transport=issuer.transport()) as http:
        context = _context(kb_dir, issuer, clock, store, http).ingest_context()
    assert (context.escalate_after, context.auto_close_confidence) == (timedelta(days=5), 0.9)


def test_next_must_be_a_local_path(client: TestClient, issuer: FakeIssuer) -> None:
    def landing(login: str) -> str:
        callback = _callback(client, issuer, "sub-1", login=login)
        assert callback.status_code == 303
        return str(callback.headers["location"])

    for raw in (
        "https://evil.test",
        "//evil.test",
        "/%5Cevil.test",  # /\evil.test
        "///evil.test",
        "%2F%2F%2Fevil.test",
        "/%09/evil.test",  # a browser drops the tab, leaving //evil.test
        "/ok%01path",  # a control character urlsplit keeps
        "/ok%7Fpath",
        "/ok%5Cpath",
        "javascript:alert(1)",
        "",
    ):
        assert landing(f"/auth/login?next={raw}") == "/me", raw
    assert landing("/auth/login") == "/me"
    # The positive control: a local path, its query included, is where the callback lands.
    assert landing("/auth/login?next=/enrol%3Fkey%3Dx") == "/enrol?key=x"
    assert landing("/auth/login?next=/") == "/"


def test_logout_clears_the_session(
    client: TestClient, store: Store, signed_in: Callable[..., Person]
) -> None:
    person = signed_in("sub-1")
    # A cookie POST from another origin, or from none, is refused, audited and writes nothing.
    seen = len(store.query_audit())
    cross = client.post("/auth/logout", headers={"Origin": "https://evil.test"})
    assert (cross.status_code, cross.json()) == (403, {"error": "csrf"})
    assert "set-cookie" not in cross.headers
    request = client.build_request("POST", "/auth/logout")
    del request.headers["origin"]
    bare = client.send(request)
    assert (bare.status_code, bare.json()) == (403, {"error": "csrf"})
    assert [(e.action, e.actor, e.item_id) for e in store.query_audit()[seen:]] == [
        ("refused_csrf", person.person_id, None)
    ] * 2
    assert client.get("/me").status_code == 200  # still signed in

    out = client.post("/auth/logout")
    assert (out.status_code, out.content) == (204, b"")
    assert "Max-Age=0" in _cookie(out, "hw_session")
    assert "hw_session" not in client.cookies
    me = client.get("/me")
    assert (me.status_code, me.json()) == (401, {"error": "unauthenticated"})
    # Signing out again, with no session, is still 204 and audits nothing.
    seen = len(store.query_audit())
    assert client.post("/auth/logout").status_code == 204
    assert store.query_audit()[seen:] == []


def test_cookies_are_secure_and_testserver_is_no_host_on_an_https_public_url(
    kb_dir: Path,
    issuer: FakeIssuer,
    clock: FakeClock,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = kb_dir / CONFIG_FILENAME
    http_url = 'public_url = "https://testserver"'
    assert http_url in path.read_text()
    path.write_text(path.read_text().replace(http_url, 'public_url = "https://kb.example.test/"'))
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    with httpx.Client(transport=issuer.transport()) as http:
        ctx = _context(kb_dir, issuer, clock, store, http)
        assert ctx.public_url == "https://kb.example.test"
        security = transport_security(ctx)
        assert security.allowed_hosts == ["kb.example.test", "127.0.0.1:8787"]
        assert security.allowed_origins == ["https://kb.example.test"]
        with TestClient(
            build_app(ctx),
            base_url="https://kb.example.test",
            headers={"Origin": "https://kb.example.test"},
        ) as client:
            login = client.get("/auth/login", follow_redirects=False)
            assert "Secure" in _cookie(login, "hw_oidc")
            assert _query(login)["redirect_uri"] == "https://kb.example.test/auth/callback"
            callback = _callback(client, issuer, "sub-1")
            assert callback.status_code == 303
            assert "Secure" in _cookie(callback, "hw_session")
            assert client.get("/me").status_code == 200


# --- errors -------------------------------------------------------------------------------


def test_errors_map_to_status_codes_and_never_echo_values(caplog: pytest.LogCaptureFixture) -> None:
    assert (
        http_error(NotFound("x")) == http_error(NotAuthorised("y")) == (404, {"error": "not found"})
    )
    assert http_error(Unauthenticated()) == (401, {"error": "unauthenticated"})
    assert http_error(OnBehalfOfRejected()) == (401, {"error": "on_behalf_of_rejected"})
    for reason in ("csrf", "token_suspended", "forbidden_scope", "humans_only", "admins_only"):
        assert http_error(Forbidden(reason)) == (403, {"error": reason})
    assert http_error(ContentTypeError()) == (415, {"error": "content_type"})
    assert http_error(BodyInvalid()) == (400, {"error": "ValidationError"})
    for exc in (
        ValueError("k must be at least 1"),
        RedactionError("redaction failed"),
        CandidateError("not a candidate"),
        RulingBlocked("the dispute is closed"),
        OidcError("nonce"),
    ):
        assert http_error(exc) == (400, {"error": type(exc).__name__, "detail": str(exc)})
    assert http_error(BudgetExhausted("screen")) == (503, {"error": "BudgetExhausted"})
    assert http_error(StoreError("row sk-ant-api03-FAKE")) == (409, {"error": "StoreError"})
    assert http_error(ConfigError("HIVEWISE_PG_DSN is not set")) == (500, {"error": "ConfigError"})
    with caplog.at_level(logging.ERROR, logger="hivewise_server"):
        assert http_error(RuntimeError("sk-ant-api03-FAKE")) == (500, {"error": "InternalError"})
    [record] = [r for r in caplog.records if r.name == "hivewise_server"]
    assert "RuntimeError" in record.getMessage() and "sk-ant" not in caplog.text

    response = json_error(NotAuthorised("an id"))
    assert response.status_code == 404 and json.loads(response.body) == {"error": "not found"}

    assert tool_error(NotFound("x")) == tool_error(NotAuthorised("y")) == "not found"
    assert tool_error(ValueError("k must be at least 1")) == "k must be at least 1"
    assert tool_error(OidcError("token")) == "oidc: token"
    assert tool_error(BudgetExhausted("screen")) == "BudgetExhausted"
    assert tool_error(StoreError("row sk-ant-api03-FAKE")) == "StoreError"
    assert tool_error(RuntimeError("sk-ant-api03-FAKE")) == "RuntimeError"


def test_an_unexpected_error_in_a_tool_is_logged_by_its_type_alone(
    client: TestClient,
    issuer: FakeIssuer,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    persons(store)
    p1 = person_bearer(issuer, "p1")
    args = {"query": "deploys"}
    assert mcp_call(client, "kb_search", args, headers=p1) is not None  # the positive control

    def broken(*_: Any) -> Any:
        raise RuntimeError("row sk-ant-api03-FAKE")

    monkeypatch.setattr(handlers, "search", broken)
    with caplog.at_level(logging.DEBUG):
        error = mcp_call(client, "kb_search", args, headers=p1, expect_error=True)
    assert error == "Error executing tool kb_search: InternalError"
    # The server's own line names the type, and no record anywhere (the SDK's included)
    # carries the message or a traceback.
    ours = [r.getMessage() for r in caplog.records if r.name == "hivewise_server"]
    assert ours == ["tool failed: RuntimeError"]
    assert "sk-ant" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")

    k: int


def test_a_validation_error_is_answered_without_the_input_it_quotes() -> None:
    with pytest.raises(ValidationError) as caught:
        _Body.model_validate({"k": "sk-ant-api03-FAKE"})
    exc = caught.value
    assert "sk-ant-api03-FAKE" in str(exc)  # pydantic's message quotes the input
    assert isinstance(exc, ValueError)  # so without its own row it would be the ValueError one
    assert http_error(exc) == (400, {"error": "ValidationError"})
    assert tool_error(exc) == "ValidationError"


async def _echo(request: Request) -> Response:
    try:
        body = await json_body(request, _Body)
    except Exception as exc:
        return json_error(exc)
    return JSONResponse({"k": body.k})


def test_json_body_needs_json_and_never_echoes_the_body() -> None:
    with TestClient(Starlette(routes=[Route("/echo", _echo, methods=["POST"])])) as client:
        assert client.post("/echo", json={"k": 3}).json() == {"k": 3}
        charset = {"content-type": "application/json; charset=utf-8"}
        assert client.post("/echo", content=b'{"k": 3}', headers=charset).json() == {"k": 3}
        for headers in ({"content-type": "text/plain"}, {"content-type": "application/jsonx"}, {}):
            response = client.post("/echo", content=b'{"k": 3}', headers=headers)
            assert (response.status_code, response.json()) == (415, {"error": "content_type"})
        for content in (
            b"{not json",
            b"\xff",
            b'{"k": "sk-ant-api03-FAKE"}',
            b'{"k": 3, "extra": "sk-ant-api03-FAKE"}',
        ):
            response = client.post(
                "/echo", content=content, headers={"content-type": "application/json"}
            )
            assert (response.status_code, response.json()) == (400, {"error": "ValidationError"})


class _Nested(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: Any


async def _nested(request: Request) -> Response:
    try:
        await json_body(request, _Nested)
    except Exception as exc:
        return json_error(exc)
    return JSONResponse({"ok": True})


def _deep(depth: int) -> str:
    """A JSON body `{"v": ...}` whose objects and arrays nest `depth` deep in all."""
    return '{"v": ' + "[" * (depth - 1) + "]" * (depth - 1) + "}"


def test_json_body_refuses_a_body_nested_past_the_limit(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    # The deepest body any route reads, a push batch whose item carries every nested field,
    # nests far less deep than the limit.
    item = make_item(author=Author(person_id="p1", display_name="Alice", harvester_id="h1"))
    entry = MergedSource(
        entry_id=new_item_id(),
        item_id=new_item_id(),
        author=item.core.author,
        content_hash=item.content_hash,
        signer_key_id=None,
        ingested_at=item.core.valid_from,
        source=item.core.sources[0],
    )
    full = item.replace(
        links=[Link(type=LinkType.RELATED, to_id=new_item_id())], merged_sources=[entry]
    )
    batch = PushBatch(
        id=new_item_id(), key_id="0" * 16, created_at=item.core.valid_from, items=[full]
    )
    pushed = {**payload(batch, key_id="0" * 16, sent_at=item.core.valid_from), "signature": "s"}
    assert nesting_depth(pushed) <= MAX_JSON_DEPTH // 4

    json_type = {"content-type": "application/json"}
    with TestClient(Starlette(routes=[Route("/nested", _nested, methods=["POST"])])) as unit:
        # The positive control: a body exactly at the limit is read.
        at_limit = unit.post("/nested", content=_deep(MAX_JSON_DEPTH), headers=json_type)
        assert (at_limit.status_code, at_limit.json()) == (200, {"ok": True})
        # One level deeper, past RFC 8785's recursion, and past the parser's own: one answer.
        for depth in (MAX_JSON_DEPTH + 1, 2000, 100_000):
            refused = unit.post("/nested", content=_deep(depth), headers=json_type)
            assert (refused.status_code, refused.json()) == (
                400,
                {"error": "ValidationError"},
            ), depth

    # Every route reads its body through json_body: a deep body is a bad body on search and
    # on feedback too, never a 500.
    persons(store)
    alice = bearer(issuer.token("sub-p1"))
    assert client.post("/v1/search", json={"query": "deploys"}, headers=alice).status_code == 200
    for route in ("/v1/search", "/v1/feedback"):
        for depth in (MAX_JSON_DEPTH + 1, 100_000):
            refused = client.post(route, content=_deep(depth), headers={**alice, **json_type})
            assert (refused.status_code, refused.json()) == (
                400,
                {"error": "ValidationError"},
            ), (route, depth)


def test_nesting_depth_holds_no_entry_per_scalar() -> None:
    """A wide flat body costs the walk nothing per value: only containers are stacked."""
    wide = [0] * 200_000
    tracemalloc.start()
    try:
        assert nesting_depth(wide) == 1
        assert json_shape(wide) == (1, 200_001)  # every value counted, none stacked
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 64 * 1024, peak
    assert nesting_depth([{"a": [1, {"b": []}]}, 2, [[]]]) == 5
    assert nesting_depth(7) == 0 and nesting_depth({}) == 1
    # Every value, containers and scalars alike, is counted once; an object's keys are not.
    assert json_shape([{"a": [1, {"b": []}]}, 2, [[]]]) == (5, 9)
    assert json_shape(7) == (0, 1) and json_shape({}) == (1, 1)
    assert json_shape({"a": None, "b": "x", "c": 1.5, "d": True}) == (1, 5)


def test_json_body_refuses_a_body_holding_more_values_than_the_limit() -> None:
    # The largest legitimate body is a push batch. A member queues at most PUSH_BATCH_ITEMS
    # items a batch, and 200 generous items (a thousand-character claim, eight topics, ten
    # sources with long links and full excerpts) hold under a tenth of the limit's values.
    item = make_item(
        claim="c" * 1000,
        topics=[f"topic-{n}" for n in range(8)],
        sources=[
            Source(
                type="session",
                link="https://example.test/" + "l" * 400,
                excerpt="e" * 280,
                captured_at=T0,
            )
            for _ in range(10)
        ],
        author=Author(person_id="p1", display_name="Alice", harvester_id="h1"),
    )
    batch = PushBatch(id=new_item_id(), key_id="0" * 16, created_at=T0, items=[item] * 200)
    pushed = {**payload(batch, key_id="0" * 16, sent_at=T0), "signature": "s"}
    assert PUSH_BATCH_ITEMS <= 200
    assert json_shape(pushed)[1] * 10 < MAX_JSON_NODES

    def flat(values: int) -> str:
        """A body `{"v": [0, ...]}` holding `values` JSON values in all."""
        return '{"v": [' + ", ".join(["0"] * (values - 2)) + "]}"

    json_type = {"content-type": "application/json"}
    with TestClient(Starlette(routes=[Route("/nested", _nested, methods=["POST"])])) as unit:
        # The positive control: a body holding exactly the limit's values is read.
        at_limit = unit.post("/nested", content=flat(MAX_JSON_NODES), headers=json_type)
        assert (at_limit.status_code, at_limit.json()) == (200, {"ok": True})
        # One value more, or a body of empty objects as wide as the size limit allows, is a
        # bad body: one answer, which names nothing of the body.
        wide = '{"v": [' + ",".join(["{}"] * (MAX_BODY_BYTES // 3 - 4)) + "]}"
        for body in (flat(MAX_JSON_NODES + 1), wide):
            refused = unit.post("/nested", content=body, headers=json_type)
            assert (refused.status_code, refused.json()) == (400, {"error": "ValidationError"})


def _padded(body: dict[str, Any], size: int) -> bytes:
    """`body` as JSON padded with trailing spaces to exactly `size` bytes."""
    text = json.dumps(body).encode()
    return text + b" " * (size - len(text))


def test_a_body_over_the_size_limit_is_refused_before_it_is_read(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    alice = {**bearer(issuer.token("sub-p1")), "content-type": "application/json"}
    too_large = (413, {"error": "body_too_large"})
    # The positive control: a search body of exactly MAX_BODY_BYTES is read and served.
    at_limit = client.post(
        "/v1/search", content=_padded({"query": "deploys"}, MAX_BODY_BYTES), headers=alice
    )
    assert (at_limit.status_code, at_limit.json()) == (200, {"data": []})
    # One byte more is refused by its Content-Length, before the body is read; a body sent
    # without one is refused once the stream passes the limit.
    over = _padded({"query": "deploys"}, MAX_BODY_BYTES + 1)
    stated = client.post("/v1/search", content=over, headers=alice)
    assert (stated.status_code, stated.json()) == too_large
    chunks = [over[i : i + 65536] for i in range(0, len(over), 65536)]
    streamed = client.post("/v1/search", content=iter(chunks), headers=alice)
    assert "content-length" not in streamed.request.headers
    assert (streamed.status_code, streamed.json()) == too_large

    # The enrol form is read by the same bounded reader, and its refusal is audited.
    seen = len(store.query_audit())
    form = {"content-type": "application/x-www-form-urlencoded"}
    enrolled = client.post("/enrol", content=b"k" * (MAX_BODY_BYTES + 1), headers=form)
    assert (enrolled.status_code, enrolled.json()) == too_large
    assert audit_rows(store, seen) == [("refused_enrol", "anonymous", None, None)]


# --- the server context -------------------------------------------------------------------


def test_open_requires_server_and_oidc_sections_and_the_session_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / CONFIG_FILENAME
    path.write_text(default_config_toml())
    monkeypatch.delenv("HIVEWISE_SESSION_SECRET", raising=False)
    monkeypatch.delenv("HIVEWISE_PG_DSN", raising=False)
    with pytest.raises(ConfigError) as e:
        ServerContext.open(tmp_path)
    assert str(e.value) == f"{path}: [server] and [oidc] are required by kb server"

    tables = (
        '\n[server]\npublic_url = "https://kb.example.test/"\n'
        '\n[oidc]\nissuer = "https://issuer.test"\nclient_id = "hivewise-test"\n'
    )
    path.write_text(default_config_toml() + tables)
    # The default [store] is SQLite: refused before the secret is read or any store opens.
    with pytest.raises(ConfigError) as e:
        ServerContext.open(tmp_path)
    assert str(e.value) == (
        f'{path}: kb server needs [store] adapter = "postgres"; SQLite serves a single user'
    )
    assert not (tmp_path / "kb.sqlite").exists()

    store = MemoryStore(FakeEmbedder(16))
    with pytest.raises(ConfigError) as e:
        ServerContext.open(tmp_path, store=store)
    assert str(e.value) == "HIVEWISE_SESSION_SECRET is not set"
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", "")
    with pytest.raises(ConfigError) as e:
        ServerContext.open(tmp_path, store=store)
    assert str(e.value) == "HIVEWISE_SESSION_SECRET is not set"
    # Bytes count, not characters: 31 q's, or 15 two-byte characters and a q, are short.
    for short in ("q" * 31, "é" * 15 + "q"):
        monkeypatch.setenv("HIVEWISE_SESSION_SECRET", short)
        with pytest.raises(ConfigError) as e:
            ServerContext.open(tmp_path, store=store)
        assert str(e.value) == "HIVEWISE_SESSION_SECRET must hold at least 32 bytes"
        assert short not in str(e.value) and short not in repr(e.value)
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", "é" * 16)
    opened = ServerContext.open(tmp_path, store=store)
    assert opened.session_secret == ("é" * 16).encode()
    opened.close()

    # The Postgres store opens through the one open rule, which names the DSN's variable.
    path.write_text(
        default_config_toml().replace('adapter = "sqlite"', 'adapter = "postgres"') + tables
    )
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    with pytest.raises(ConfigError) as e:
        ServerContext.open(tmp_path)
    assert str(e.value) == "HIVEWISE_PG_DSN is not set"

    ctx = ServerContext.open(tmp_path, store=store)
    try:
        assert ctx.session_secret == SESSION_SECRET.encode()
        assert SESSION_SECRET not in repr(ctx) and str(ctx.session_secret) not in repr(ctx)
        assert ctx.public_url == "https://kb.example.test"
        # The client it builds for the issuer gives up rather than block the event loop.
        assert ctx.http.timeout == httpx.Timeout(3.0)  # httpx's default is 5 seconds
    finally:
        ctx.close()


def test_kb_server_refuses_the_git_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # User decision U2-2: kb server (and kb worker, which opens the same context) is Postgres
    # only; the git store serves the kb on one machine. Refused before the session secret is
    # read and before any store opens, with a DSN set so the Postgres path would be reached.
    # The DSN names a socket directory, so a regression that reached the store looks no
    # host name up.
    path = tmp_path / CONFIG_FILENAME
    tables = (
        '\n[server]\npublic_url = "https://kb.example.test/"\n'
        '\n[oidc]\nissuer = "https://issuer.test"\nclient_id = "hivewise-test"\n'
    )
    path.write_text(default_config_toml("git") + tables)
    monkeypatch.delenv("HIVEWISE_SESSION_SECRET", raising=False)
    monkeypatch.setenv("HIVEWISE_PG_DSN", "postgresql:///x?host=/nonexistent-hivewise-test")
    with pytest.raises(ConfigError) as e:
        ServerContext.open(tmp_path)
    assert str(e.value) == (
        f'{path}: kb server needs [store] adapter = "postgres"; '
        "the git store serves the kb on one machine"
    )
    assert not (tmp_path / "kb-store").exists()


def _dispute_on(store: Store, topic: str) -> Dispute:
    """An open team:platform dispute with no owner, over two items on `topic` that Carol (p3)
    wrote: without an owners entry, routing would name her, its scope's top author."""
    carol = Author(person_id="p3", display_name="Carol", harvester_id="h3")
    items = [make_item(claim=f"{topic} {n}", topics=[topic], author=carol) for n in (1, 2)]
    store.insert(items, actor="test")
    dispute = make_dispute([item.core.id for item in items], owner=None)
    store.open_dispute(dispute, actor="test")
    return dispute


def _owner(store: Store, dispute: Dispute) -> str | None:
    stored = store.get_dispute(dispute.id)
    assert stored is not None
    return stored.owner


def test_owners_file_is_reloaded_when_it_changes(
    ctx: ServerContext,
    kb_dir: Path,
    store: Store,
    client: TestClient,
    signed_in: Callable[..., Person],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    owners = kb_dir / "owners.toml"
    mtime = [1_800_000_000 * 10**9]

    def write(text: str) -> None:
        """Rewrite owners.toml with an mtime later than any before."""
        owners.write_text(text)
        mtime[0] += 10**9
        os.utime(owners, ns=(mtime[0], mtime[0]))

    def listing(topic: str, *experts: str) -> str:
        return f'[[owners]]\ntopic = "{topic}"\nexperts = {json.dumps(list(experts))}\n'

    assert ctx.owners().entries == []
    for person in TEAM_PERSONS:
        store.put_person(person, actor="test")
    deploy = _dispute_on(store, "deploy")
    write(listing("deploy", "p1"))
    assert ctx.owners().entries == []  # it never reads the disk
    seen = len(store.query_audit())
    ctx.refresh_owners()
    assert ctx.owners().experts_for(["deploy"]) == ["p1"]
    assert _owner(store, deploy) == "p1"  # rerouted on the reload, once
    assert [(e.action, e.actor) for e in store.query_audit()[seen:]] == [
        ("update_dispute", "server")
    ]
    # Unchanged, it is neither read nor rerouted.
    seen = len(store.query_audit())
    ctx.refresh_owners()
    assert store.query_audit()[seen:] == []
    # A rewrite with a later mtime is read on the next refresh; a deleted file lists no one.
    write(listing("deploy", "p3", "p1"))
    ctx.refresh_owners()
    assert ctx.owners().experts_for(["deploy"]) == ["p3", "p1"]
    owners.unlink()
    ctx.refresh_owners()
    assert ctx.owners().entries == []

    # A malformed rewrite keeps the last good file, is logged by type once, and refuses nothing.
    write(listing("deploy", "p1"))
    ctx.refresh_owners()
    good = ctx.owners()
    assert good.experts_for(["deploy"]) == ["p1"]
    write('[[owners]\ntopic = "secret-topic"\n')
    with caplog.at_level(logging.WARNING, logger="hivewise_server"):
        ctx.refresh_owners()
        ctx.refresh_owners()
    assert ctx.owners() == good
    [record] = [r for r in caplog.records if r.name == "hivewise_server"]
    assert "ConfigError" in record.getMessage() and "secret-topic" not in caplog.text
    assert signed_in("sub-1").identities.oidc_subject == "sub-1"  # GET /me answered 200

    # A reroute that fails runs again on the next refresh.
    release = _dispute_on(store, "release")
    real = server_context.reroute_open_disputes
    calls: list[str] = []

    def flaky(store: Any, *, context: Any, actor: str) -> Any:
        calls.append(actor)
        if len(calls) == 1:
            raise StoreError("transient")
        return real(store, context=context, actor=actor)

    monkeypatch.setattr(server_context, "reroute_open_disputes", flaky)
    write(listing("release", "p1"))
    with pytest.raises(StoreError):
        ctx.refresh_owners()
    assert _owner(store, release) is None
    ctx.refresh_owners()
    assert _owner(store, release) == "p1" and calls == ["server", "server"]
    ctx.refresh_owners()
    assert calls == ["server", "server"]  # recorded once the reroute returned


def test_an_unreadable_owners_file_keeps_the_last_good_one(
    ctx: ServerContext,
    kb_dir: Path,
    client: TestClient,
    signed_in: Callable[..., Person],
    caplog: pytest.LogCaptureFixture,
) -> None:
    owners = kb_dir / "owners.toml"
    owners.write_text('[[owners]]\ntopic = "deploy"\nexperts = ["p1"]\n')
    ctx.refresh_owners()
    good = ctx.owners()
    assert good.experts_for(["deploy"]) == ["p1"]
    # A directory where the file was: its read raises IsADirectoryError, an OSError.
    owners.unlink()
    owners.mkdir()
    later = 1_900_000_000 * 10**9
    os.utime(owners, ns=(later, later))
    with caplog.at_level(logging.WARNING, logger="hivewise_server"):
        ctx.refresh_owners()
        ctx.refresh_owners()  # its mtime was recorded: not read, nor logged, again
        # Every request refreshes the owners file first, and answers all the same.
        assert signed_in("sub-1").identities.oidc_subject == "sub-1"
    assert ctx.owners() == good
    [record] = [r for r in caplog.records if r.name == "hivewise_server"]
    assert "IsADirectoryError" in record.getMessage() and "deploy" not in caplog.text


# --- kb server ----------------------------------------------------------------------------


def test_run_binds_the_resolved_address_once_and_closes_the_store(
    ctx: ServerContext, kb_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []
    built: list[tuple[str | None, int | None]] = []
    served: list[tuple[Starlette, dict[str, Any]]] = []
    closed: list[bool] = []

    def open_ctx(cls: type[ServerContext], directory: Path) -> ServerContext:
        opened.append(directory)
        return ctx

    def build(context: ServerContext, *, host: str | None, port: int | None) -> Starlette:
        built.append((host, port))
        return build_app(context, host=host, port=port)

    monkeypatch.setattr(ServerContext, "open", classmethod(open_ctx))
    monkeypatch.setattr(main, "build_app", build)
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kw: served.append((app, kw)))
    monkeypatch.setattr(ctx.store, "close", lambda: closed.append(True))

    main.run(kb_dir, port=9000)
    assert opened == [kb_dir] and built == [("127.0.0.1", 9000)]
    [(app, options)] = served
    assert options == {"host": "127.0.0.1", "port": 9000, "log_level": "info", "access_log": False}
    assert app.state.ctx is ctx and closed == [True]
    # The address it binds is an allowed Host beside the public URL's, and no other is.
    allowed = transport_security(ctx, host="127.0.0.1", port=9000).allowed_hosts
    assert allowed == ["testserver", "127.0.0.1:9000"]
    assert transport_security(ctx, host="0.0.0.0", port=None).allowed_hosts == [
        "testserver",
        "0.0.0.0:8787",
    ]


def test_kb_server_serves_mcp_at_the_address_it_binds(
    ctx: ServerContext,
    client: TestClient,
    signed_in: Callable[..., Person],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text, _ = agent_token(client, signed_in, "sub-1")
    bound: list[tuple[str, int]] = []
    statuses: list[int] = []

    def serve(app: Starlette, *, host: str, port: int, **options: Any) -> None:
        """uvicorn.run's stand-in: the app it is handed answers /mcp under two Hosts."""
        bound.append((host, port))
        with TestClient(app) as direct:
            for url in ("http://127.0.0.1:9/mcp", "http://127.0.0.1:8787/mcp"):
                statuses.append(direct.post(url, json={}, headers=bearer(text)).status_code)

    monkeypatch.setattr(main.ServerContext, "open", classmethod(lambda cls, directory: ctx))
    monkeypatch.setattr(main.uvicorn, "run", serve)
    main.run(ctx.directory, port=9)
    assert bound == [("127.0.0.1", 9)]
    # The bearer authenticates, so the transport's Host check answers: the bound port is a
    # Host, and the config's port, replaced rather than added, is not.
    first, second = statuses
    assert first not in (401, 421) and second == 421


def test_kb_server_opens_the_slack_app_and_the_worker_never_does(
    kb_dir: Path,
    issuer: FakeIssuer,
    clock: FakeClock,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.delenv("HIVEWISE_OIDC_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("HIVEWISE_SLACK_SIGNING_SECRET", raising=False)
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    path = kb_dir / CONFIG_FILENAME
    assert TEST_ORIGIN.startswith("https://")
    path.write_text(path.read_text() + "\n[slack]\napp = true\n")
    real_open = ServerContext.open

    # The worker's side: the same context opens with no signing secret, and holds no app.
    with httpx.Client(transport=issuer.transport()) as http:
        worker = real_open(kb_dir, http=http, clock=clock, store=store)
        assert worker.slack is None

    monkeypatch.setenv("HIVEWISE_SLACK_SIGNING_SECRET", SIGNING_SECRET)
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    opened = real_open(
        kb_dir, http=httpx.Client(transport=issuer.transport()), clock=clock, store=store
    )
    assert opened.slack is None
    served: list[Starlette] = []
    app_closed: list[bool] = []
    store_closed: list[bool] = []
    monkeypatch.setattr(ServerContext, "open", classmethod(lambda cls, directory: opened))
    monkeypatch.setattr(slack_app, "open_slack", lambda config, client=None: FakeSlack().client())
    monkeypatch.setattr(slack_app.SlackApp, "close", lambda self: app_closed.append(True))
    monkeypatch.setattr(opened.store, "close", lambda: store_closed.append(True))
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kw: served.append(app))

    main.run(kb_dir)
    [app] = served
    assert isinstance(app.state.ctx.slack, slack_app.SlackApp)
    assert app_closed == [True] and store_closed == [True]

    # With the secret unset, kb server refuses to start, and closes the context it opened.
    monkeypatch.delenv("HIVEWISE_SLACK_SIGNING_SECRET")
    second = real_open(
        kb_dir, http=httpx.Client(transport=issuer.transport()), clock=clock, store=store
    )
    assert second.slack is None
    second_closed: list[bool] = []
    monkeypatch.setattr(ServerContext, "open", classmethod(lambda cls, directory: second))
    monkeypatch.setattr(second.store, "close", lambda: second_closed.append(True))
    with pytest.raises(ConfigError) as raised:
        main.run(kb_dir)
    assert str(raised.value) == "HIVEWISE_SLACK_SIGNING_SECRET is not set"
    assert served == [app] and second_closed == [True] and app_closed == [True]
