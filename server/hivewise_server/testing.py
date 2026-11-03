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

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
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


def person_bearer(issuer: FakeIssuer, person_id: str) -> dict[str, str]:
    """The OIDC bearer of a stored person whose subject is `sub-<person_id>`, as `persons`
    and `seed_team` store each one."""
    return bearer(issuer.token(f"sub-{person_id}"))


# An audit row as the server tests compare it: (action, actor, item_id, related_id).
AuditRow = tuple[str, str, str | None, str | None]


def audit_rows(store: Store, since: int) -> list[AuditRow]:
    """Every audit row from `since` on, less the sign_in row each OIDC bearer request
    appends."""
    return [
        (e.action, e.actor, e.item_id, e.related_id)
        for e in store.query_audit()[since:]
        if e.action != "sign_in"
    ]


def queued_ids(client: TestClient, headers: dict[str, str]) -> list[str]:
    """The item ids GET /v1/review lists for `headers`, document by document."""
    response = client.get("/v1/review", headers=headers)
    assert response.status_code == 200, response.text
    ids: list[str] = [
        item["core"]["id"] for document in response.json()["data"] for item in document["items"]
    ]
    return ids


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


def mcp_call(
    client: TestClient,
    tool: str,
    args: dict[str, Any],
    *,
    headers: dict[str, str],
    expect_error: bool = False,
) -> Any:
    """Call `tool` over the app's /mcp with `headers`, through the SDK's own streamable HTTP
    client and an in-process ASGI transport: no server, no socket.

    It runs on the TestClient's own event loop, so call it inside `with TestClient(app)`: the
    app's lifespan started the MCP session manager's task group on that loop, and no other
    loop can reach it. The result's structured content; with `expect_error`, the text of the
    tool error the call must end in, as the SDK wrote it (`Error executing tool <tool>: ...`).
    """
    portal = client.portal
    if portal is None:
        raise RuntimeError("mcp_call runs inside `with TestClient(app)`")

    async def _call() -> Any:
        async with (
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=client.app),
                base_url="http://testserver",
                headers=headers,
            ) as http,
            Client(streamable_http_client("http://testserver/mcp", http_client=http)) as session,
        ):
            result = await session.call_tool(tool, args)
        if not expect_error:
            if result.is_error:
                raise AssertionError(result.content)
            return result.structured_content
        if not result.is_error:
            raise AssertionError(f"{tool} answered without an error")
        [content] = result.content
        if not isinstance(content, TextContent):
            raise AssertionError(content)
        return content.text

    return portal.call(_call)
