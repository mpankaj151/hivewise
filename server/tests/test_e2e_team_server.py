"""The member-to-server loop end to end, offline: a member's kb CLI enrols its device key
through the signed-in browser and pushes a signed item, which agents read over /mcp as their
own person and no one else; a bot's kb_add waits in its owner's review, an on-behalf-of grant
lets another person's agent read as the grantor, and revoking the key holds what it signed
and sends the member back to kb enrol. The device key never leaves device.key.

One member directory, one server app over the parametrised store (memory and Postgres), the
fake issuer; no network: the member's httpx.Client is the app's own TestClient.

The module's `ctx` runs on the wall clock, not the conftest's FakeClock: kb add and kb push
sign sent_at with the real time, which a server on T0 would refuse `stale_push`.
"""

from __future__ import annotations

import base64
import html
import re
import socket
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from click.testing import Result
from psycopg import sql
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.types import ASGIApp, Message, Receive, Send
from starlette.types import Scope as AsgiScope
from typer.testing import CliRunner

from hivewise_core.config import load_config
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.keys import KEY_ID_PATTERN, key_id_for, load_private_key_pem, verify_core
from hivewise_core.memory_store import MemoryStore
from hivewise_core.records import Person
from hivewise_core.schema import ITEM_ID_PATTERN, Status
from hivewise_core.store import Store
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_harvester.cli import app as cli_app
from hivewise_harvester.keys import DEVICE_KEY_FILENAME
from hivewise_harvester.solo import PUSH_QUEUE_DIR, open_solo
from hivewise_postgres.store import PgStore
from hivewise_server.app import build_app
from hivewise_server.context import ServerContext
from hivewise_server.principals import OBO_HEADER
from hivewise_server.testing import SESSION_SECRET, bearer, mcp_call, obo_grant, queued_ids

runner = CliRunner()

SERVER_URL = "http://testserver"
PUSHED = "The cache TTL is 60 seconds."
BOT_CLAIM = "The cache TTL on the platform cluster is 30 seconds."
LATER = "The cache TTL in production is 90 seconds."
# Far before anything here was ingested, so every item the key signed is held.
LONG_AGO = "2000-01-01T00:00:00+00:00"
_HIDDEN = re.compile(r'<input type="hidden" name="(\w+)" value="([^"]*)">')
_LINK_LINE = re.compile(r"open this link signed in to enrol key (\S+) \(kb-cli\):")
# The server store tables whose every row is checked for the device key.
_TABLES = ("items", "keys", "audit", "tokens")


def _no_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("the offline team-server loop opened a network connection")


@dataclass
class _Recorded:
    """What the app saw, whoever asked: each request's path and header names, and each
    response body it sent."""

    requests: list[tuple[str, frozenset[str]]] = field(default_factory=list)
    bodies: list[bytes] = field(default_factory=list)


class _Recording:
    """ASGI middleware filling `_Recorded` for every HTTP request: the test's own, the member
    CLI's through the TestClient, and mcp_call's."""

    def __init__(self, app: ASGIApp, *, recorded: _Recorded) -> None:
        self.app = app
        self.recorded = recorded

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        names = frozenset(name.decode("latin-1").lower() for name, _ in scope["headers"])
        self.recorded.requests.append((scope["path"], names))

        async def recording(message: Message) -> None:
            if message["type"] == "http.response.body":
                self.recorded.bodies.append(message.get("body", b""))
            await send(message)

        await self.app(scope, receive, recording)


class _Unclosed:
    """The TestClient as the harvester's `httpx.Client`: entering it gives the TestClient, and
    leaving or closing it does nothing, since entering or closing the TestClient itself would
    start a second lifespan (mcp's session manager runs once) and then shut the app down.
    Every other attribute is the TestClient's."""

    def __init__(self, client: TestClient) -> None:
        self._client = client

    def __enter__(self) -> TestClient:
        return self._client

    def __exit__(self, *exc_info: object) -> None:
        return None

    def close(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class _Kb:
    """The kb CLI over the member directory, its httpx.Client the browser's TestClient,
    keeping every line it prints and every request it sends."""

    def __init__(self, directory: Path, client: TestClient, recorded: _Recorded) -> None:
        self.directory = directory
        self.client = client
        self.recorded = recorded
        self.printed: list[str] = []
        self.requests: list[tuple[str, frozenset[str]]] = []

    def __call__(self, *args: str, code: int = 0) -> Result:
        """Run `kb ARGS --dir DIR`, which must exit `code`.

        The member's CLI is not the browser: its requests carry neither the browser's
        session cookie nor its Origin, so no route it calls can lean on either. The cookie
        jar is emptied (a later browser step signs in again) and the Origin header is put
        back afterwards."""
        self.client.cookies.clear()
        origin = self.client.headers.pop("origin", None)
        start = len(self.recorded.requests)
        try:
            result = runner.invoke(cli_app, [*args, "--dir", str(self.directory)])
        finally:
            if origin is not None:
                self.client.headers["origin"] = origin
        self.requests += self.recorded.requests[start:]
        self.printed += [result.stdout, result.stderr]
        assert result.exit_code == code, result.output
        return result


@pytest.fixture
def ctx(
    kb_dir: Path, issuer: FakeIssuer, store: Store, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ServerContext]:
    """The conftest's server context, on the wall clock."""
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.delenv("HIVEWISE_OIDC_CLIENT_SECRET", raising=False)
    with httpx.Client(transport=issuer.transport()) as http:
        yield ServerContext.open(kb_dir, http=http, clock=lambda: datetime.now(UTC), store=store)


@pytest.fixture
def recorded() -> _Recorded:
    """Every request the app has seen and every response body it has sent, in order."""
    return _Recorded()


@pytest.fixture
def app(ctx: ServerContext, recorded: _Recorded) -> Starlette:
    """The server's app, recording what it sees and sends into `recorded`."""
    built = build_app(ctx)
    built.add_middleware(_Recording, recorded=recorded)
    return built


def _hidden(page: str) -> dict[str, str]:
    """The enrol form's hidden fields, unescaped."""
    return {name: html.unescape(value) for name, value in _HIDDEN.findall(page)}


def _link(lines: list[str]) -> tuple[str, str]:
    """The key id and link `kb enrol` printed, which must be all it printed."""
    [line, link] = lines
    found = _LINK_LINE.fullmatch(line)
    assert found is not None, line
    key_id = found.group(1)
    assert re.fullmatch(KEY_ID_PATTERN, key_id), key_id
    return key_id, link


def _issue(client: TestClient, headers: dict[str, str], body: dict[str, Any]) -> tuple[str, str]:
    """POST /v1/tokens as `headers`: the token text and its id."""
    issued = client.post("/v1/tokens", json=body, headers=headers)
    assert issued.status_code == 201, issued.text
    return issued.json()["token"], issued.json()["record"]["token_id"]


def _cited(client: TestClient, headers: dict[str, str]) -> list[str]:
    """The ids kb_search over /mcp cites for "cache TTL" as `headers`."""
    found = mcp_call(client, "kb_search", {"query": "cache TTL"}, headers=headers)
    return sorted(citation["id"] for citation in found["result"])


def _key_forms(path: Path) -> dict[str, bytes]:
    """The private key in `path` in each form a leak could take, by a name that is safe to
    print in a failure, since the forms themselves never are."""
    pem = path.read_bytes()
    raw = load_private_key_pem(pem).private_bytes_raw()
    return {
        f"{path.name} pem": pem,
        f"{path.name} pem body": b"".join(pem.splitlines()[1:-1]),
        f"{path.name} raw": raw,
        f"{path.name} raw base64": base64.b64encode(raw).rstrip(b"="),
        f"{path.name} raw base64url": base64.urlsafe_b64encode(raw).rstrip(b"="),
        f"{path.name} raw hex": raw.hex().encode(),
    }


def _leaked(forms: dict[str, bytes], content: bytes) -> list[str]:
    return [name for name, form in forms.items() if form in content]


def _server_rows(store: Store) -> dict[str, list[str]]:
    """Every row of the server store's items, keys, audit and tokens, as text.

    On Postgres through the store's own connection, as hivewise_app, in one transaction
    whose first statement sets the store's '*' scopes: without it the role reads every
    table empty, and a check over the rows would pass on none.
    """
    if isinstance(store, PgStore):
        conn = store._conn
        with conn.transaction():
            conn.execute("SELECT set_config('hivewise.scopes', '*', true)")
            return {
                table: [
                    str(row["line"])
                    for row in conn.execute(
                        sql.SQL("SELECT t::text AS line FROM {} t").format(sql.Identifier(table))
                    ).fetchall()
                ]
                for table in _TABLES
            }
    assert isinstance(store, MemoryStore)
    return {
        "items": [row.item.model_dump_json() for row in store._rows.values()],
        "keys": [key.model_dump_json() for key in store._keys.values()],
        "audit": [event.model_dump_json() for event in store._audit],
        "tokens": [token.model_dump_json() for token in store._tokens.values()],
    }


def test_a_member_enrols_pushes_and_an_agent_reads_it_over_mcp_as_its_person_only(
    client: TestClient,
    app: Starlette,
    store: Store,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    recorded: _Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    # kb status reads ~/.session-browser: HOME is the conftest's empty directory beside
    # tmp_path, never this machine's own.
    assert Path.home().parent == tmp_path.parent and not any(Path.home().iterdir())

    # 1. Three people sign in through the browser, each a fresh person; root is the admin.
    # The TestClient keeps one session cookie, which each sign-in replaces, so every later
    # call made as one of them carries that person's own OIDC bearer.
    root = signed_in("sub-root", email="root@example.test", name="Root")
    alice = signed_in("sub-alice", name="Alice")
    bob = signed_in("sub-bob", name="Bob")
    assert len({root.person_id, alice.person_id, bob.person_id}) == 3
    assert (root.admin, alice.admin, bob.admin) == (True, False, False)
    as_root, as_alice, as_bob = (
        bearer(issuer.token(sub)) for sub in ("sub-root", "sub-alice", "sub-bob")
    )

    # 2. Root puts alice in team:platform and bob in team:finance, both in org:acme.
    for person, team in ((alice, "platform"), (bob, "finance")):
        moved = client.patch(
            f"/v1/persons/{person.person_id}",
            json={"teams": [team], "org": "acme"},
            headers=as_root,
        )
        assert moved.status_code == 200, moved.text
        assert (moved.json()["data"]["teams"], moved.json()["data"]["org"]) == ([team], "acme")

    # 3. Alice's machine: a bare kb init, then kb enrol SERVER_URL, which puts it in team mode
    # and prints the link alice opens signed in and confirms with the last 4 characters of
    # the key id her terminal printed.
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: _Unclosed(client))
    member = tmp_path / "member"
    kb = _Kb(member, client, recorded)
    kb("init")
    assert load_config(member).team.server_url is None
    who = ("--person-id", alice.person_id, "--display-name", alice.display_name, "--wait", "0")
    key_id, link = _link(kb("enrol", SERVER_URL, *who).stdout.splitlines())
    assert load_config(member).team.server_url == SERVER_URL
    enrol = ("enrol", *who)  # the server [team] server_url now names
    query = parse_qs(urlsplit(link).query)
    assert query["person_id"] == [alice.person_id] and key_id_for(query["key"][0]) == key_id
    signed_in("sub-alice")  # the cookie jar holds alice's session for the browser step
    page = client.get(link)
    assert page.status_code == 200, page.text
    confirmed = client.post("/enrol", data={**_hidden(page.text), "confirm": key_id[-4:]})
    assert confirmed.status_code == 200, confirmed.text
    assert f"enrolled {key_id} for Alice" in confirmed.text
    status = client.get(f"/v1/keys/{key_id}/status", params={"person_id": alice.person_id})
    assert status.json() == {"enrolled": True, "revoked": False}
    # Every kb add here files its claim under no project: the default is the current
    # directory's git remote, which would make the items depend on where pytest runs.
    # In team mode since the first kb enrol, kb add refuses, writing nothing, until a kb
    # enrol has seen the key enrolled.
    refused = kb("add", PUSHED, "--project", "", code=1)
    assert refused.stderr.splitlines() == [
        f"this device's key {key_id} is not enrolled on {SERVER_URL} for {alice.person_id}; "
        "run kb enrol"
    ]
    assert not (member / PUSH_QUEUE_DIR).exists()
    assert kb(*enrol).stdout.splitlines() == [f"enrolled {key_id}"]

    # 4. kb add queues the claim, signed, and pushes it: the server holds it, the member not.
    added = kb("add", PUSHED, "--project", "")
    [queued_line, push_line] = added.stdout.splitlines()
    pushed_id = queued_line.removeprefix("queued ")
    assert queued_line == f"queued {pushed_id}" and re.fullmatch(ITEM_ID_PATTERN, pushed_id)
    assert push_line == (
        "pushed 1 batches: written 1, merged 0, noop 0, rejected 0, blocked 0; 0 left"
    )
    assert added.stderr == ""
    item = store.get(pushed_id, INGEST_READER)
    assert item is not None and item.status is Status.ACTIVE
    assert str(item.core.scope) == f"person:{alice.person_id}" and item.core.project is None
    key = store.get_key(key_id)
    assert key is not None and key.person_id == alice.person_id
    assert item.signer_key_id == key_id and item.signature is not None
    assert verify_core(item.core, item.signature, key.public_key)
    assert item.core.approval is not None and item.core.approval.approver == alice.person_id
    author = item.core.author
    assert (author.person_id, author.display_name) == (alice.person_id, alice.display_name)
    solo = open_solo(member)
    try:
        assert solo.store.get(pushed_id, INGEST_READER) is None
    finally:
        solo.store.close()

    # 5. Agents read it as their own person only: alice's cites it, bob's nothing, and a bot
    # bound to team:platform (owned by alice) nothing, since it never reads a person scope.
    alice_agent, _ = _issue(client, as_alice, {"label": "alice agent", "kind": "person"})
    bob_agent, bob_agent_id = _issue(client, as_bob, {"label": "bob agent", "kind": "person"})
    binding = {"scopes": ["team:platform"], "owner": alice.person_id}
    bot, _ = _issue(client, as_root, {"label": "platform bot", "kind": "bot", **binding})
    assert _cited(client, bearer(alice_agent)) == [pushed_id]
    assert _cited(client, bearer(bob_agent)) == []
    assert _cited(client, bearer(bot)) == []
    bot_add = {"claim": BOT_CLAIM, "source_link": "https://chat.example.test/thread/1"}
    queued = mcp_call(client, "kb_add", bot_add, headers=bearer(bot))
    assert (queued["outcome"], queued["flagged"]) == ("queued", False)
    bot_item = queued["id"]
    assert queued_ids(client, as_alice) == [bot_item]
    assert queued_ids(client, as_bob) == []

    # 6. Alice accepts the bot's claim, then grants bob's agent the right to act for her: it
    # reads both items as alice, and the store records whom it acted for.
    accepted = client.post("/v1/review/accept", json={"targets": [bot_item]}, headers=as_alice)
    assert accepted.status_code == 200, accepted.text
    written = accepted.json()["data"]["written"]
    assert [(each["id"], each["outcome"]) for each in written] == [(bot_item, "written")]
    grant = obo_grant(client, bob_agent_id, headers=as_alice)
    acting = {**bearer(bob_agent), OBO_HEADER: grant}
    assert _cited(client, acting) == sorted([pushed_id, bot_item])
    assert any(
        (event.action, event.actor, event.on_behalf_of)
        == ("on_behalf_of", f"token:{bob_agent_id}", alice.person_id)
        for event in store.query_audit()
    )
    # The bot reads its bound scope and still never the person scope; bob's agent, without
    # the grant, still reads neither.
    assert _cited(client, bearer(bot)) == [bot_item]
    assert _cited(client, bearer(bob_agent)) == []

    # 7. Alice revokes her key on the server as compromised long ago: the pushed item is held
    # and served to no one, while the bot's claim, which the key never signed, still is.
    revoked = client.post(
        f"/v1/keys/{key_id}/revoke", json={"compromised_since": LONG_AGO}, headers=as_alice
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["data"]["held"] == [pushed_id]
    held = store.get(pushed_id, INGEST_READER)
    assert held is not None and held.status is Status.HELD
    for headers in (bearer(alice_agent), acting, bearer(bot), bearer(bob_agent)):
        assert pushed_id not in _cited(client, headers)
    assert _cited(client, bearer(alice_agent)) == [bot_item]
    over_http = client.post("/v1/search", json={"query": "cache TTL"}, headers=as_alice)
    assert [citation["id"] for citation in over_http.json()["data"]] == [bot_item]
    # The member's next add is queued, and its push refused: run kb enrol.
    later = kb("add", LATER, "--project", "")
    later_id = later.stdout.splitlines()[0].removeprefix("queued ")
    assert later.stdout.splitlines() == [
        f"queued {later_id}",
        "pushed 0 batches: written 0, merged 0, noop 0, rejected 1, blocked 0; 1 left",
    ]
    assert later.stderr.splitlines() == ["push failed: HTTP 401 revoked_key; run kb enrol"]
    assert store.get(later_id, INGEST_READER) is None
    lines = kb("status").stdout.splitlines()
    at = lines.index("server rejections:")
    assert lines[at + 1] == "  revoked_key: 1" and not lines[at + 2].startswith("  ")
    assert "push queue: 1 items in 1 batches" in lines
    assert (
        "text leaves this machine: approved items (claims, excerpts, source links, projects) "
        "are pushed to testserver by kb push"
    ) in lines
    # kb enrol retires the revoked key and names a fresh one in a new link.
    again = kb(*enrol)
    fresh_id, fresh_link = _link(again.stdout.splitlines())
    assert fresh_id != key_id
    assert key_id_for(parse_qs(urlsplit(fresh_link).query)["key"][0]) == fresh_id
    assert again.stderr.splitlines() == [
        f"enrolled a new device key {fresh_id}; {key_id} stays revoked"
    ]
    solo = open_solo(member)
    try:
        old = solo.store.get_key(key_id)
        assert old is not None and old.revoked_at is not None
    finally:
        solo.store.close()
    # Every request the member's CLI sent, three key-status asks and two pushes, carried
    # neither the browser's session cookie nor its Origin, which the browser's own enrol
    # post did carry: the key status and the push stand on no session.
    asked = f"/v1/keys/{key_id}/status"
    assert [path for path, _ in kb.requests] == [asked, asked, "/v1/push", "/v1/push", asked]
    assert [names & {"cookie", "origin"} for _, names in kb.requests] == [frozenset()] * 5
    assert any(
        path == "/enrol" and {"cookie", "origin"} <= names for path, names in recorded.requests
    )

    # 8. No device key, the one in device.key or any set aside, is in any response body, any
    # line the CLI printed, or any row of the server store.
    key_files = sorted(member.glob(f"{DEVICE_KEY_FILENAME}*"))
    assert len(key_files) == 3  # kb init's, the one alice revoked, and the fresh one
    forms = {name: form for path in key_files for name, form in _key_forms(path).items()}
    # The positive control: the public key, which the enrol page and the keys table hold,
    # is found where the private one is looked for.
    public = {"public key": key.public_key.encode()}
    captured = b"\n".join(recorded.bodies)
    assert _leaked(public, captured) == ["public key"]
    assert _leaked(forms, captured) == []
    assert _leaked(forms, "".join(kb.printed).encode()) == []
    rows = _server_rows(store)
    assert _leaked(public, "\n".join(rows["keys"]).encode()) == ["public key"]
    for table, texts in rows.items():
        assert texts, table  # each table holds rows, so the check reads something
        assert _leaked(forms, "\n".join(texts).encode()) == [], table
