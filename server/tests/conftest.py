import base64
import hashlib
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
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_server.app import build_app
from hivewise_server.context import ServerContext
from hivewise_server.oidc import OidcClient

# A synthetic 36-byte session secret: never a real one.
SESSION_SECRET = "test-session-secret-0123456789abcdef"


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


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    return MemoryStore(FakeEmbedder(16), clock=clock)


@pytest.fixture
def server_config() -> ServerConfig:
    return ServerConfig(public_url="http://testserver", admin_emails=["root@example.test"])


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
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[ServerContext]:
    """The server context over the injected store, reaching only the fake issuer."""
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.delenv("HIVEWISE_OIDC_CLIENT_SECRET", raising=False)
    with httpx.Client(transport=issuer.transport()) as http:
        yield ServerContext.open(kb_dir, http=http, clock=clock, store=store)


@pytest.fixture
def app(ctx: ServerContext) -> Starlette:
    return build_app(ctx)


@pytest.fixture
def client(app: Starlette) -> Iterator[TestClient]:
    """A browser on the server's own origin: the lifespan runs, and a cookie POST is
    same-origin unless a test says otherwise."""
    with TestClient(app, headers={"Origin": "http://testserver"}) as client:
        yield client


def _s256(verifier: str) -> str:
    """The PKCE S256 challenge of `verifier`."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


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
        token_request = [r for r in issuer.requests if r.method == "POST"][-1]
        form = {k: v for k, [v] in parse_qs(token_request.content.decode()).items()}
        assert form["code"] == code and _s256(form["code_verifier"]) == challenge
        assert form["redirect_uri"] == "http://testserver/auth/callback"
        me = client.get("/me")
        assert me.status_code == 200, me.text
        return Person.model_validate(me.json()["person"])

    return sign_in
