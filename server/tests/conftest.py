import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from hivewise_core.config import CONFIG_FILENAME, OidcConfig, ServerConfig, default_config_toml
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import Person
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded, seed_team
from hivewise_core.testing.slack import FakeSlack
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema, require_dsn
from hivewise_server.app import build_app
from hivewise_server.context import ServerContext
from hivewise_server.oidc import OidcClient
from hivewise_server.testing import (
    SESSION_SECRET,
    TEST_ORIGIN,
    Recorded,
    Recording,
    s256_challenge,
    token_form,
)


@pytest.fixture(autouse=True)
def _empty_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """HOME is an empty directory, so the `~` paths of a default kb.toml (kb status reads
    ~/.session-browser) never reach this machine's own."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


@pytest.fixture
def issuer() -> FakeIssuer:
    return FakeIssuer()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def oidc_config(issuer: FakeIssuer) -> OidcConfig:
    return OidcConfig(issuer=issuer.issuer, client_id=issuer.client_id)


@pytest.fixture
def oidc(issuer: FakeIssuer, oidc_config: OidcConfig, clock: FakeClock) -> Iterator[OidcClient]:
    """An OIDC client that reaches only the fake issuer, through its MockTransport."""
    with httpx.Client(transport=issuer.transport()) as http:
        yield OidcClient(oidc_config, http=http, client_secret=None, now=clock)


@pytest.fixture(params=["memory", "postgres"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    """The server's store, once per adapter a server test runs on: every test over the store
    runs on memory and on Postgres, which skips when HIVEWISE_PG_DSN is unset.

    SQLite is not a parameter. Starlette's TestClient runs the app on its portal thread,
    while SqliteStore's connection keeps sqlite3's default check_same_thread=True, so a store
    opened on the test thread would raise sqlite3.ProgrammingError on the first request;
    SQLite already passes both store contracts, and `kb server` refuses it.
    """
    if request.param == "memory":
        yield MemoryStore(FakeEmbedder(16), clock=clock)
        return
    with fresh_schema(require_dsn()) as dsn:
        pg = PgStore(dsn, FakeEmbedder(16), clock=clock)
        try:
            yield pg
        finally:
            pg.close()


@pytest.fixture
def seeded(store: Store, clock: FakeClock) -> Seeded:
    """The scope-leak contract's team, persons included, written to the server's store."""
    return seed_team(store, clock)


@pytest.fixture
def slack() -> FakeSlack:
    """The test workspace: users U1 to U4 (Alice, Bob, Carol, Dave) and U9, linked to no one
    unless a test links them, and the channels C0PLATFORM and C0RANDOM with no members kept,
    so membership rules apply only once a test calls `join` (ruling C14)."""
    fake = FakeSlack()
    for user_id, name in (
        ("U1", "Alice Example"),
        ("U2", "Bob Example"),
        ("U3", "Carol Example"),
        ("U4", "Dave Example"),
        ("U9", "Nina Nobody"),
    ):
        fake.add_user(user_id, name)
    fake.channels["C0PLATFORM"] = []
    fake.channels["C0RANDOM"] = []
    return fake


@pytest.fixture
def server_config() -> ServerConfig:
    return ServerConfig(public_url=TEST_ORIGIN, admin_emails=["root@example.test"])


def _toml_table(name: str, values: dict[str, Any]) -> str:
    """One TOML table of strings, numbers and string lists; JSON spells each as TOML does."""
    lines = [f"[{name}]"]
    lines += [f"{key} = {json.dumps(value)}" for key, value in values.items() if value is not None]
    return "\n".join(lines) + "\n"


@pytest.fixture
def kb_dir(tmp_path: Path, issuer: FakeIssuer, server_config: ServerConfig) -> Path:
    """The server's own directory, `tmp_path / "server"`: the default kb.toml plus [server]
    and, last, an [oidc] table for the fake issuer."""
    directory = tmp_path / "server"
    directory.mkdir()
    oidc = {"issuer": issuer.issuer, "client_id": issuer.client_id}
    (directory / CONFIG_FILENAME).write_text(
        default_config_toml()
        + "\n"
        + _toml_table("server", server_config.model_dump())
        + "\n"
        + _toml_table("oidc", oidc)
    )
    return directory


@pytest.fixture
def ctx(
    kb_dir: Path,
    issuer: FakeIssuer,
    clock: FakeClock,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[ServerContext]:
    """The server context over the injected store, reaching only the fake issuer."""
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.delenv("HIVEWISE_OIDC_CLIENT_SECRET", raising=False)
    with httpx.Client(transport=issuer.transport()) as http:
        yield ServerContext.open(kb_dir, http=http, clock=clock, store=store)


@pytest.fixture
def recorded() -> Recorded:
    """Every request the app has seen, its query string, each request body it read and each
    response body it sent, in order."""
    return Recorded()


@pytest.fixture
def app(ctx: ServerContext, recorded: Recorded) -> Starlette:
    """The server's app, recording what it sees and sends into `recorded`."""
    built = build_app(ctx)
    built.add_middleware(Recording, recorded=recorded)
    return built


@pytest.fixture
def client(app: Starlette) -> Iterator[TestClient]:
    """A browser on the server's own origin: the lifespan runs, and a cookie POST is
    same-origin unless a test says otherwise."""
    with TestClient(app, base_url=TEST_ORIGIN, headers={"Origin": TEST_ORIGIN}) as client:
        yield client


@pytest.fixture
def signed_in(client: TestClient, issuer: FakeIssuer) -> Callable[..., Person]:
    """Sign `sub` in through the whole browser flow; the person GET /me then reports.

    The token endpoint must have been sent the verifier of the login's challenge and the
    server's callback URL: the fake issuer accepts any for a known code.
    """

    def sign_in(sub: str, *, email: str | None = None, name: str | None = None) -> Person:
        login = client.get("/auth/login", follow_redirects=False)
        assert login.status_code == 302, login.text
        query = parse_qs(urlsplit(login.headers["location"]).query)
        [state], [nonce], [challenge] = query["state"], query["nonce"], query["code_challenge"]
        code = issuer.grant(sub, nonce=nonce, email=email, name=name)
        callback = client.get(
            "/auth/callback", params={"code": code, "state": state}, follow_redirects=False
        )
        assert callback.status_code == 303, callback.text
        assert "hw_session" in client.cookies
        form = token_form(issuer)
        assert form["code"] == code and s256_challenge(form["code_verifier"]) == challenge
        assert form["redirect_uri"] == f"{TEST_ORIGIN}/auth/callback"
        me = client.get("/me")
        assert me.status_code == 200, me.text
        return Person.model_validate(me.json()["person"])

    return sign_in
