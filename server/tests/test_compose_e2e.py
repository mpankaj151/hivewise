"""The team tier end to end, against the Docker Compose stack the compose-e2e CI job brings
up (deploy/compose/docker-compose.yml with docker-compose.e2e.yml): `kb server` over
Postgres, signing people in against the test-only fake issuer
(`hivewise_server.testing_issuer`).

A member's kb CLI enrols its device key through the signed-in browser, harvests a memory
file, approves it by hand (no fixture approves anything: `HIVEWISE_TEST=1` enables
nothing), pushes it, signs in with `kb login`, and searches the server; an agent reads the
item over MCP as its person, and another person's agent does not. Everything goes over real
HTTP: each browser is its own httpx.Client, with its own cookie jar and the server's Origin,
and the CLI's requests are its own.

Without HIVEWISE_COMPOSE_URL the module skips; only the compose-e2e job sets it.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from typer.testing import CliRunner, Result

from hivewise_core.records import Person
from hivewise_harvester.cli import app as cli_app
from hivewise_harvester.remote import SESSION_FILE, load_pending, load_session
from hivewise_server.testing import bearer, point_harvest_sources

URL = os.environ.get("HIVEWISE_COMPOSE_URL")
pytestmark = pytest.mark.skipif(
    not URL, reason="HIVEWISE_COMPOSE_URL is not set; the compose-e2e CI job runs it"
)
# The fake issuer's published port: the test asks it for authorization codes.
ISSUER = os.environ.get("HIVEWISE_COMPOSE_ISSUER", "http://localhost:9000")

CLAIM = "The deploy window is Tuesday 10:00 UTC."
_ENROL_LINE = re.compile(r"open this link signed in to enrol key (\S+) \([^)]*\):")
_HIDDEN = re.compile(r'<input type="hidden" name="(\w+)" value="([^"]*)">')
_LOGIN_LINE = "open this link signed in, then run kb login --code <the code it shows>:"
_CLI_CODE = re.compile(r'id="cli-code">([^<]+)<')


def _server_url() -> str:
    assert URL is not None
    return URL.rstrip("/")


def _browser() -> httpx.Client:
    """A browser on the server's origin: its own cookie jar, and the Origin the server's
    public URL names, which every cookie write must carry."""
    url = _server_url()
    return httpx.Client(base_url=url, headers={"Origin": url}, timeout=30)


def _sign_in(browser: httpx.Client, sub: str, *, name: str, email: str | None = None) -> Person:
    """Sign `sub` in through the browser flow, the issuer's consent being the fake issuer's
    POST /grant for the nonce the login named; the person GET /me then reports."""
    login = browser.get("/auth/login")
    assert login.status_code == 302, login.text
    query = parse_qs(urlsplit(login.headers["location"]).query)
    [state], [nonce] = query["state"], query["nonce"]
    granted = httpx.post(
        f"{ISSUER}/grant",
        json={"sub": sub, "nonce": nonce, "email": email, "name": name},
        timeout=30,
    )
    assert granted.status_code == 200, granted.text
    callback = browser.get(
        "/auth/callback", params={"code": granted.json()["code"], "state": state}
    )
    assert callback.status_code == 303, callback.text
    assert "hw_session" in browser.cookies
    me = browser.get("/me")
    assert me.status_code == 200, me.text
    return Person.model_validate(me.json()["person"])


def _agent_token(browser: httpx.Client, label: str) -> str:
    """A token for the browser's person's agent, minted with the session."""
    issued = browser.post("/v1/tokens", json={"label": label, "kind": "person"})
    assert issued.status_code == 201, issued.text
    token = issued.json()["token"]
    assert isinstance(token, str)
    return token


def _cited(token: str) -> list[str]:
    """The ids kb_search over the server's /mcp cites for "deploy window", as `token`."""

    async def call() -> Any:
        async with (
            httpx2.AsyncClient(headers=bearer(token), timeout=30) as http,
            Client(streamable_http_client(f"{_server_url()}/mcp", http_client=http)) as session,
        ):
            result = await session.call_tool("kb_search", {"query": "deploy window"})
        assert not result.is_error, result.content
        return result.structured_content

    found = asyncio.run(call())
    return sorted(citation["id"] for citation in found["result"])


@dataclass
class _Kb:
    """The member's kb CLI over `directory`, talking to the server over real HTTP. Every
    stdout and stderr it prints is kept in `printed`, and checked against `secrets` (each a
    bare boolean) before anything else is asserted over it."""

    directory: Path
    printed: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)

    def __call__(self, *args: str, code: int = 0) -> Result:
        result = CliRunner().invoke(cli_app, [*args, "--dir", str(self.directory)])
        self.printed += [result.stdout, result.stderr]
        leaked = any(secret in text for secret in self.secrets for text in self.printed)
        assert not leaked
        assert result.exit_code == code, result.output
        return result


def test_the_compose_team_tier_harvests_approves_ingests_and_serves_an_agent(
    tmp_path: Path,
) -> None:
    url = _server_url()
    # Fresh people each run, so a stack kept up between runs still starts them empty.
    run = secrets.token_hex(4)
    with _browser() as as_admin, _browser() as as_alice, _browser() as as_bob:
        # 1. The admin and alice sign in through their browsers.
        admin = _sign_in(as_admin, f"sub-admin-{run}", name="Admin", email="admin@example.test")
        alice = _sign_in(as_alice, f"sub-alice-{run}", name="Alice")
        assert (admin.admin, alice.admin) == (True, False)

        # 2. The admin puts alice in team platform, in org acme.
        moved = as_admin.patch(
            f"/v1/persons/{alice.person_id}", json={"teams": ["platform"], "org": "acme"}
        )
        assert moved.status_code == 200, moved.text
        assert (moved.json()["data"]["teams"], moved.json()["data"]["org"]) == (
            ["platform"],
            "acme",
        )

        # 3. Alice's machine: kb init, its harvest sources away from ~, and kb enrol, which
        # she confirms in her browser with the last 4 characters of the key id.
        member = tmp_path / "member"
        kb = _Kb(member)
        kb("init")
        sources = tmp_path / "sources"
        sources.mkdir()
        memory = point_harvest_sources(member, sources)
        who = ("--person-id", alice.person_id, "--display-name", alice.display_name)
        [line, link] = kb("enrol", url, *who, "--wait", "0").stdout.splitlines()
        found = _ENROL_LINE.fullmatch(line)
        assert found is not None, line
        key_id = found.group(1)
        page = as_alice.get(link)
        assert page.status_code == 200, page.text
        hidden = {name: html.unescape(value) for name, value in _HIDDEN.findall(page.text)}
        confirmed = as_alice.post("/enrol", data={**hidden, "confirm": key_id[-4:]})
        assert confirmed.status_code == 200, confirmed.text
        assert kb("enrol", "--wait", "0").stdout.splitlines() == [f"enrolled {key_id}"]

        # 4. A memory file is harvested into one candidate, which alice approves by hand:
        # it is queued, signed, and pushed to the server, which writes it.
        (memory / "deploys.md").write_text(f"{CLAIM}\n")
        harvested = kb("harvest", "--source", "memory")
        assert harvested.stdout.splitlines() == [
            "memory: 1 documents, 1 candidates queued, 0 already known, 0 waiting"
        ]
        [document] = json.loads(kb("review", "list", "--json").stdout)
        [candidate] = document["items"]
        item_id = candidate["core"]["id"]
        assert candidate["core"]["claim"] == CLAIM
        accepted = kb("review", "accept", document["key"])
        assert accepted.stdout.splitlines() == [
            f"queued {item_id}",
            "pushed 1 batches: written 1, merged 0, noop 0, rejected 0, blocked 0; 0 left",
        ]

        # 5. kb login through alice's browser; then kb search and kb status ask the server.
        lines = kb("login").stdout.splitlines()
        pending = load_pending(member)
        assert pending is not None
        kb.secrets.append(pending.verifier)
        page = as_alice.get(lines[lines.index(_LOGIN_LINE) + 1])
        assert page.status_code == 200, page.text
        shown = _CLI_CODE.search(page.text)
        assert shown is not None, "the sign-in page shows no code"
        kb.secrets.append(shown.group(1))
        signed = kb("login", "--code", shown.group(1))
        saved = load_session(member)
        assert saved is not None
        kb.secrets.append(saved.session)
        # Bare booleans first: no failure message below can print a secret.
        leaked = any(secret in text for secret in kb.secrets for text in kb.printed)
        assert not leaked
        private = stat.S_IMODE((member / SESSION_FILE).stat().st_mode) == 0o600
        assert private
        assert signed.stdout.splitlines() == [
            f"signed in to localhost as {alice.person_id} until {saved.expires_at.isoformat()}"
        ]
        assert kb("search", "deploy window").stdout.splitlines() == [
            f"{'active':<10} {item_id}  {CLAIM}"
        ]
        assert "server: localhost" in kb("status").stdout.splitlines()

        # 6. Alice's agent finds the item over MCP; bob's, with no team, finds nothing.
        assert _cited(_agent_token(as_alice, "alice agent")) == [item_id]
        _sign_in(as_bob, f"sub-bob-{run}", name="Bob")
        assert _cited(_agent_token(as_bob, "bob agent")) == []
