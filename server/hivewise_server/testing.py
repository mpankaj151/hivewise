"""Helpers the server tests share, importable from any test module (a conftest is not: every
tests directory's conftest is the top-level module `conftest`, so an import from one binds
whichever loaded last). Fixtures stay in server/tests/conftest.py.

Every value here is synthetic: the session secret, the OIDC tokens the fake issuer signs, and
the tokens and grants the server under test issues.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import parse_qs

from starlette.applications import Starlette
from starlette.testclient import TestClient

from hivewise_core.records import Person, TokenRecord
from hivewise_core.store import Store
from hivewise_core.testing.factories import TEAM_PERSONS
from hivewise_core.testing.oidc import FakeIssuer

# A synthetic 36-byte session secret: never a real one.
SESSION_SECRET = "test-session-secret-0123456789abcdef"


def s256_challenge(verifier: str) -> str:
    """The PKCE S256 challenge of `verifier` (RFC 7636), computed apart from the server's."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def token_form(issuer: FakeIssuer) -> dict[str, str]:
    """The form of the last request to the issuer's token endpoint."""
    request = [r for r in issuer.requests if r.method == "POST"][-1]
    return {k: v for k, [v] in parse_qs(request.content.decode()).items()}


def bearer(token: str) -> dict[str, str]:
    """The Authorization header presenting `token`."""
    return {"Authorization": f"Bearer {token}"}


def person_token(issuer: FakeIssuer, sub: str, **claims: Any) -> str:
    """An OIDC bearer for `sub`: the fake issuer's token, for the client id."""
    return issuer.token(sub, **claims)


def persons(store: Store, *people: Person) -> list[Person]:
    """Store `people`, TEAM_PERSONS when none are named, each with the OIDC subject
    `sub-<person_id>`, so `issuer.token(f"sub-{person_id}")` is that person's bearer."""
    stored = [
        person.replace(identities=person.identities.replace(oidc_subject=f"sub-{person.person_id}"))
        for person in (people or TEAM_PERSONS)
    ]
    for person in stored:
        store.put_person(person, actor="test")
    return stored


def _issue(
    client: TestClient, body: dict[str, Any], headers: dict[str, str] | None = None
) -> tuple[str, TokenRecord]:
    """POST /v1/tokens, which must answer 201: the token text it shows once, and the record
    as the server's store holds it."""
    response = client.post("/v1/tokens", json=body, headers=headers)
    assert response.status_code == 201, response.text
    issued = response.json()
    app = client.app
    assert isinstance(app, Starlette)
    record = app.state.ctx.store.get_token(issued["record"]["token_id"])
    assert isinstance(record, TokenRecord)
    text = issued["token"]
    assert isinstance(text, str)
    return text, record


def agent_token(
    client: TestClient, signed_in: Callable[..., Person], sub: str
) -> tuple[str, TokenRecord]:
    """Sign `sub` in through the browser, then mint a token bound to that person with the
    session: the token text and its stored record."""
    signed_in(sub)
    return _issue(client, {"label": "agent", "kind": "person"})


def bot_token(
    client: TestClient,
    issuer: FakeIssuer,
    admin_sub: str,
    *,
    scopes: Sequence[str],
    owner: str,
    label: str = "bot",
) -> tuple[str, TokenRecord]:
    """Mint a bot bound to `scopes` and owned by `owner`, as the admin whose OIDC subject is
    `admin_sub` (with that admin's bearer): the token text and its stored record."""
    return _issue(
        client,
        {"label": label, "kind": "bot", "scopes": list(scopes), "owner": owner},
        headers=bearer(issuer.token(admin_sub)),
    )


def obo_grant(client: TestClient, token_id: str, *, headers: dict[str, str]) -> str:
    """The on-behalf-of grant the person `headers` authenticate issues to `token_id`."""
    response = client.post("/v1/obo", json={"token_id": token_id}, headers=headers)
    assert response.status_code == 201, response.text
    grant = response.json()["grant"]
    assert isinstance(grant, str)
    return grant
