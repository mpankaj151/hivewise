"""Helpers the server tests share, importable from any test module (a conftest is not: every
tests directory's conftest is the top-level module `conftest`, so an import from one binds
whichever loaded last). Fixtures stay in server/tests/conftest.py.

Every value here is synthetic: the session secret, the OIDC tokens the fake issuer signs, and
the tokens and grants the server under test issues.

hivewise-server declares neither the harvester nor typer nor click (the harvester depends on
the server, through its `server` extra), so the member CLI helpers import them inside the
helper that runs them, never at module level.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.types import ASGIApp, Message, Receive, Send
from starlette.types import Scope as AsgiScope

from hivewise_core.classify import ClassifyLabel, ClassifyRole
from hivewise_core.config import CONFIG_FILENAME, SlackConfig, SourceConfig
from hivewise_core.connectors import Document
from hivewise_core.ingest import WriteOutcome
from hivewise_core.ingest_context import INGEST_READER, IngestContext, source_harvester_id
from hivewise_core.models import OfflineCompleter, TokenBudget
from hivewise_core.owners import OwnersFile
from hivewise_core.privacy.pipeline import PipelineConfig
from hivewise_core.records import Person, Principal, TokenRecord
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Approval, Author, Item, Scope, Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.sources import harvest_source
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, BOB, T0, TEAM_PERSONS, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import ACME, FINANCE, Seeded, _Labels, _push, _vote
from hivewise_core.testing.slack import SIGNING_SECRET, FakeSlack, signed
from hivewise_core.testing.sources import (
    FakeConnector,
    addressed,
    opted_in,
    source_config,
    team_roles,
)
from hivewise_core.withdrawal import compromise_key
from hivewise_server.context import OWNERS_FILENAME, ServerContext
from hivewise_server.slack.app import SlackApp

if TYPE_CHECKING:
    # typer 0.27 vendors click, so its CliRunner's Result is typer's own, not click's.
    from typer.testing import Result

# A synthetic 36-byte session secret: never a real one.
SESSION_SECRET = "test-session-secret-0123456789abcdef"
# The harness's origin: the conftest's `[server] public_url`, every TestClient's base URL and
# Origin, mcp_call's base URL and member_directory's `[team] server_url`. It is https, as a
# real deployment is, so the server's cookies carry Secure and the member CLI sends its session.
TEST_ORIGIN = "https://testserver"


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


def wall_clock() -> FakeClock:
    """A fake clock starting at the wall clock's now. The review expiry ages a candidate by
    the time in its ULID id, which POST /v1/add mints from the wall clock, so a module that
    ages candidates overrides the conftest's `clock` fixture with this one, and the store,
    the context and the test then share it."""
    return FakeClock(datetime.now(UTC))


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


def add_queued(client: TestClient, headers: dict[str, str], claim: str, **body: Any) -> str:
    """POST /v1/add, which must queue the claim: the candidate's id. Each claim gets its own
    source link, so each candidate is a document of its own."""
    link = f"https://wiki.example.test/{len(claim)}/{claim.split()[0].lower()}"
    response = client.post(
        "/v1/add", json={"claim": claim, "source_link": link, **body}, headers=headers
    )
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["outcome"] == "queued"
    assert isinstance(data["id"], str)
    return data["id"]


def ask(client: TestClient, headers: dict[str, str], question: str, **body: Any) -> dict[str, Any]:
    """POST /v1/ask, which must answer 201: the `data` object, an AskResult. `where`
    defaults to a synthetic chat thread."""
    response = client.post(
        "/v1/ask",
        json={"question": question, "where": "https://chat.example.test/t/1", **body},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


def write_owners(directory: Path, experts: dict[str, list[str]]) -> None:
    """Write the server's owners.toml in `directory` from {topic: experts}, with an mtime
    later than any it had before, so the next request reloads it (`refresh_owners`, which
    keys on st_mtime_ns)."""
    path = directory / OWNERS_FILENAME
    previous = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(
        "".join(
            f'[[owners]]\ntopic = "{topic}"\nexperts = {json.dumps(listed)}\n'
            for topic, listed in experts.items()
        )
    )
    stamp = max(time.time_ns(), previous + 10**9)
    os.utime(path, ns=(stamp, stamp))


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


def _context(
    store: Store, now: Callable[[], datetime] | None, *, labels: _Labels | None = None
) -> IngestContext:
    """A context over the scope graph of the persons the store holds, with no listed experts,
    whose classifier labels each pair as `labels` does, else calls every pair unrelated; on
    `now`, the wall clock unless given."""
    completer = OfflineCompleter() if labels is None else labels
    context = IngestContext(
        classifier=ClassifyRole(completer, TokenBudget("classify", None)),
        shortlist_k=10,
        graph=ScopeGraph.from_persons(store.list_persons()),
        owners=OwnersFile.empty(),
    )
    if now is not None:
        context.now = now
    return context


def contested(
    store: Store,
    item_id: str,
    voters: Sequence[str],
    *,
    now: Callable[[], datetime] | None = None,
) -> Item:
    """Contest `item_id`: a human "wrong" vote from each person in `voters`, cast as `kb
    feedback` casts it (the scope-leak contract's `_vote`), over the scope graph of the
    persons the store holds and no listed experts; the item as it then stands.

    Each voter must read the item's scope, and there must be at least the default contested
    threshold (3) of them: an item the votes leave uncontested is an AssertionError. `now`
    is the clock core's own audit rows and notices are stamped with, the wall clock unless
    given (the server tests pass their `clock`).
    """
    context = _context(store, now)
    for voter in voters:
        _vote(store, context, item_id, Principal(id=voter, person_id=voter, kind="human"))
    item = store.get(item_id, INGEST_READER)
    if item is None or item.status is not Status.CONTESTED:
        raise AssertionError("the votes left the item uncontested")
    return item


def held_by(
    store: Store,
    seeded: Seeded,
    *,
    count: int,
    scope: str = "team:platform",
    signer: str = "p1",
    now: Callable[[], datetime] | None = None,
) -> list[str]:
    """Hold `count` new items the signer's seeded key signed: each is pushed as review leaves
    it (the scope-leak contract's `_push`), in `scope`, authored and approved by the signer,
    and then the key is revoked with `compromised_since` just before the first of them, as
    `kb key revoke --compromised-since` does. Their ids, in push order.

    The signer must read `scope`, so each push is written. Their key is revoked afterwards,
    so a second call for the same signer pushes nothing it can sign. `now` is the clock
    core's own audit rows and notices are stamped with, the wall clock unless given (the
    server tests pass their `clock`). An item the hold leaves out is an AssertionError.
    """
    context = _context(store, now)
    person = store.get_person(signer)
    if person is None:
        raise AssertionError(f"no stored person {signer}")
    author = Author(person_id=signer, display_name=person.display_name, harvester_id=f"h-{signer}")
    ids: list[str] = []
    for n in range(count):
        result = _push(
            store,
            seeded,
            context,
            approver=signer,
            claim=f"Held claim {n} of {signer}: builds pin toolchain {n}.",
            scope=Scope.parse(scope),
            author=author,
        )
        if result.outcome is not WriteOutcome.WRITTEN:
            raise AssertionError(f"push {n} was {result.outcome.value}")
        ids.append(result.id)
    times: list[datetime] = []
    for item_id in ids:
        item = store.get(item_id, INGEST_READER)
        if item is None or item.ingested_at is None:
            raise AssertionError("a pushed item has no ingest time")
        times.append(item.ingested_at)
    _, record = seeded.keys[signer]
    report = compromise_key(
        store,
        record.key_id,
        compromised_since=min(times) - timedelta(seconds=1),
        reason=None,
        person_id=signer,
        context=context,
        actor=signer,
    )
    if sorted(report.held) != sorted(ids):
        raise AssertionError("the revocation held other items than those pushed")
    return ids


def cross_scope_supersede(
    store: Store, seeded: Seeded, clock: Callable[[], datetime]
) -> tuple[str, str]:
    """p1's push of an org:acme item that supersedes a team:finance item p2 authored and
    approved, which p1 cannot read: (the org item's id, the finance item's id).

    The finance item is kept first, valid from T0; the org push (the scope-leak contract's
    `_push`, signed with p1's seeded key) is valid a day later, and the classifier labels
    that pair `supersedes` and every other unrelated. Across scopes only the narrower item
    changes, so the finance item becomes superseded, audited `supersede` with actor p1 on
    its id: a row of p1's that names another person's item. `clock` is the clock core's own
    audit rows are stamped with (the server tests pass their `clock`). Anything else is an
    AssertionError.
    """
    finance = make_item(
        Status.ACTIVE,
        claim="Finance invoices close on the fifth.",
        scope=FINANCE,
        author=BOB,
        approval=Approval(approver="p2", approved_at=clock()),
    )
    store.insert([finance], actor="seed")
    labels = _Labels({finance.core.claim: ClassifyLabel.SUPERSEDES})
    result = _push(
        store,
        seeded,
        _context(store, clock, labels=labels),
        approver="p1",
        claim="Acme invoices close on the tenth.",
        scope=ACME,
        author=ALICE,
        valid_from=T0 + timedelta(days=1),
    )
    if result.outcome is not WriteOutcome.WRITTEN:
        raise AssertionError(f"the org push was {result.outcome.value}")
    superseded = store.get(finance.core.id, INGEST_READER)
    if superseded is None or superseded.status is not Status.SUPERSEDED:
        raise AssertionError("the org push left the finance item unsuperseded")
    rows = [(e.action, e.actor) for e in store.query_audit(item_id=finance.core.id)]
    if ("supersede", "p1") not in rows:
        raise AssertionError("no supersede row of p1's names the finance item")
    return result.id, finance.core.id


def with_source(
    ctx: ServerContext, config: SourceConfig | None = None, *, opt_in: bool = True
) -> SourceConfig:
    """Add `config` (the standing source when None) to the server's `[[sources]]`, opted in
    by its owner with the server's `[models]` when `opt_in`; the config added. The owner must
    be a stored person who reads its scope."""
    source = config or source_config()
    ctx.config.sources.append(source)
    if opt_in:
        opted_in(ctx.store, source, models=ctx.config.models, now=ctx.clock())
    return source


def seed_source_queue(ctx: ServerContext, config: SourceConfig, *documents: Document) -> list[str]:
    """Harvest `documents` from a `FakeConnector` into the source's queue, as the worker
    would, with the offline team roles; the ids of the source's candidates, by id. A run
    that stops short is an AssertionError naming its reason (a type or a fixed word)."""
    run = harvest_source(
        ctx.store,
        config,
        FakeConnector(documents),
        models=ctx.config.models,
        roles=team_roles(),
        pipeline=PipelineConfig(),
        graph=ctx.graph(),
        now=ctx.clock(),
    )
    if run.stopped is not None:
        raise AssertionError(f"the harvest stopped: {run.stopped}")
    harvester_ids = [source_harvester_id(config.name)]
    return [item.core.id for item in ctx.store.list_candidates(None, harvester_ids=harvester_ids)]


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
                base_url=TEST_ORIGIN,
                headers=headers,
            ) as http,
            Client(streamable_http_client(f"{TEST_ORIGIN}/mcp", http_client=http)) as session,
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


# --- the member CLI against the app ----------------------------------------------------------

# The line `kb login` prints its link after, and the code the sign-in page shows.
LOGIN_LINE = "open this link signed in, then run kb login --code <the code it shows>:"
CLI_CODE = re.compile(r'id="cli-code">([^<]+)<')
# The link code GET /slack/link shows.
SLACK_CODE = re.compile(r'id="slack-code">([^<]+)<')
# The line `kb enrol` prints before its link, and the enrol form's hidden fields.
ENROL_LINE = re.compile(r"open this link signed in to enrol key (\S+) \([^)]*\):")
HIDDEN = re.compile(r'<input type="hidden" name="(\w+)" value="([^"]*)">')


class UnclosedClient:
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


@dataclass
class Recorded:
    """What the app saw, whoever asked: each request's path and header names, its path and
    raw query string, each request body it read, and each response body it sent."""

    requests: list[tuple[str, frozenset[str]]] = field(default_factory=list)
    queries: list[tuple[str, str]] = field(default_factory=list)
    bodies: list[bytes] = field(default_factory=list)
    request_bodies: list[bytes] = field(default_factory=list)


class Recording:
    """ASGI middleware filling `Recorded` for every HTTP request: the test's own, the member
    CLI's through the TestClient, and mcp_call's."""

    def __init__(self, app: ASGIApp, *, recorded: Recorded) -> None:
        self.app = app
        self.recorded = recorded

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        names = frozenset(name.decode("latin-1").lower() for name, _ in scope["headers"])
        self.recorded.requests.append((scope["path"], names))
        self.recorded.queries.append((scope["path"], scope["query_string"].decode("latin-1")))

        async def receiving() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                self.recorded.request_bodies.append(message.get("body", b""))
            return message

        async def recording(message: Message) -> None:
            if message["type"] == "http.response.body":
                self.recorded.bodies.append(message.get("body", b""))
            await send(message)

        await self.app(scope, receiving, recording)


class MemberKb:
    """The kb CLI over a member directory, its httpx.Client the browser's TestClient (patch
    `httpx.Client` to `UnclosedClient(client)`), keeping every stdout and stderr it prints
    in `printed` and every request `recorded` saw during its calls in `requests`."""

    def __init__(
        self, directory: Path, client: TestClient, recorded: Recorded | None = None
    ) -> None:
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
        back afterwards.

        A wrong exit fails naming the exit code and stderr's first line as one safe line,
        and that line only when it holds none of the call's secrets (`_secrets`), checked as
        a bare boolean first: no failure message prints a session, code or verifier."""
        from typer.testing import CliRunner

        from hivewise_harvester.cli import app as cli_app

        self.client.cookies.clear()
        origin = self.client.headers.pop("origin", None)
        start = 0 if self.recorded is None else len(self.recorded.requests)
        before = self._secrets(args)
        try:
            result = CliRunner().invoke(cli_app, [*args, "--dir", str(self.directory)])
        finally:
            if origin is not None:
                self.client.headers["origin"] = origin
        if self.recorded is not None:
            self.requests += self.recorded.requests[start:]
        self.printed += [result.stdout, result.stderr]
        if result.exit_code != code:
            secrets = [*before, *self._secrets(args)]
            lines = result.stderr.splitlines()
            first = one_line_safe(lines[0]) if lines else ""
            leaked = any(secret in first for secret in secrets)
            shown = "(withheld)" if leaked else first
            raise AssertionError(f"kb exited {result.exit_code}, not {code}: {shown}")
        return result

    def _secrets(self, args: Sequence[str]) -> list[str]:
        """Every secret a call could print: the CLI code it was given (`--code`), the
        verifier login.json holds and the session session.json holds."""
        from hivewise_harvester.remote import load_pending, load_session

        found = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--code"]
        pending = load_pending(self.directory)
        session = load_session(self.directory)
        if pending is not None:
            found.append(pending.verifier)
        if session is not None:
            found.append(session.session)
        return [secret for secret in found if secret]


def member_directory(root: Path, person: Person) -> Path:
    """A member install for `person` in `root / member-<the person id's last 6>`: `kb init`,
    `[team] server_url` the TestClient's TEST_ORIGIN, and `[solo]` naming the person
    and their person scope.

    `[solo]` is written directly, past `rewrite_solo_identity`'s ULID check, so the seeded
    persons p0 to p4 get member directories too.
    """
    from typer.testing import CliRunner

    from hivewise_harvester import solo
    from hivewise_harvester.cli import app as cli_app

    directory = root / f"member-{person.person_id[-6:]}"
    result = CliRunner().invoke(cli_app, ["init", "--dir", str(directory)])
    assert result.exit_code == 0, result.output
    solo.set_team_server_url(directory, TEST_ORIGIN)
    solo._write_table(
        directory,
        "solo",
        {
            "person_id": person.person_id,
            "display_name": person.display_name,
            "scope": f"person:{person.person_id}",
        },
    )
    return directory


def cli_login(
    kb: MemberKb,
    client: TestClient,
    signed_in: Callable[..., Person],
    sub: str,
    *,
    code: int = 0,
) -> None:
    """`kb login` end to end: the CLI prints its link, `sub` signs in through the browser
    and opens it, and the CLI is given the code the page shows, `kb login --code` exiting
    `code`."""
    lines = kb("login").stdout.splitlines()
    link = lines[lines.index(LOGIN_LINE) + 1]
    signed_in(sub)  # the browser's jar now holds that person's session
    target = urlsplit(link)
    page = client.get(f"{target.path}?{target.query}")
    assert page.status_code == 200
    found = CLI_CODE.search(page.text)
    assert found is not None, "the sign-in page shows no code"
    kb("login", "--code", found.group(1), code=code)


def point_harvest_sources(directory: Path, root: Path) -> Path:
    """Point a member install's harvest sources away from `~`, as `test_cli._harvest_dir`
    does: its kb.toml's Claude projects, Codex sessions and session-browser directories
    become `root / "claude"`, `root / "codex"` and `root / "session-browser"` (absent, so
    empty), and its memory root the empty directory `root / "memory"`, which it creates and
    returns."""
    path = directory / CONFIG_FILENAME
    text = path.read_text()
    memory = root / "memory"
    memory.mkdir()
    for old, new in (
        (
            'claude_projects_dir = "~/.claude/projects"',
            f'claude_projects_dir = "{root / "claude"}"',
        ),
        ('codex_sessions_dir = "~/.codex/sessions"', f'codex_sessions_dir = "{root / "codex"}"'),
        (
            'session_browser_dir = "~/.session-browser"',
            f'session_browser_dir = "{root / "session-browser"}"',
        ),
        ('roots = ["~/.claude/projects/*/memory"]', f'roots = ["{memory}"]'),
    ):
        if old not in text:
            raise AssertionError(f"kb.toml has no line {old}")
        text = text.replace(old, new)
    path.write_text(text)
    return memory


def cli_enrol(
    kb: Callable[..., Result],
    client: httpx.Client,
    signed_in: Callable[..., Person] | None = None,
    sub: str | None = None,
    *,
    first: Sequence[str] = (),
) -> str:
    """`kb enrol` end to end: the CLI (`kb enrol FIRST --wait 0`) prints this device's key id
    and its link, the browser `client` opens it and confirms with the key id's last 4
    characters, and a second `kb enrol --wait 0` records the enrolment the server now
    reports. This device's key id.

    Without `first` the member directory's `[team] server_url` and `[solo]` person must be
    set; `first` is what the first call adds, such as the server URL, `--person-id` and
    `--display-name`. With `signed_in`, `sub` signs in through the browser after the first
    call (a MemberKb empties the browser's cookie jar on every call); without it, the
    client's jar must already hold the person's session. `client` is the in-process
    TestClient or a real browser's httpx.Client on the server's origin."""
    [line, link] = kb("enrol", *first, "--wait", "0").stdout.splitlines()
    found = ENROL_LINE.fullmatch(line)
    assert found is not None
    key_id = found.group(1)
    if signed_in is not None:
        assert sub is not None, "signed_in needs sub"
        signed_in(sub)  # the browser's jar now holds that person's session
    target = urlsplit(link)
    page = client.get(f"{target.path}?{target.query}")
    assert page.status_code == 200
    hidden = {name: html.unescape(value) for name, value in HIDDEN.findall(page.text)}
    confirmed = client.post("/enrol", data={**hidden, "confirm": key_id[-4:]})
    assert confirmed.status_code == 200, confirmed.text
    assert kb("enrol", "--wait", "0").stdout.splitlines() == [f"enrolled {key_id}"]
    return key_id


@dataclass
class FakeSmtp:
    """An SMTP server in process, for the email transport's `connect`: no socket.

    `connect` opens a session and `send_message` sends on it, each first raising the next of
    its own failures (`connect_failures`, `failures`) when any is left. A send keeps
    (from, to, message) in `sent` and returns `refused`, the recipients the server refused
    while it took the message for the others.
    """

    sent: list[tuple[str, list[str], EmailMessage]] = field(default_factory=list)
    sessions: int = 0
    quits: int = 0
    connect_failures: list[Exception] = field(default_factory=list)
    failures: list[Exception] = field(default_factory=list)
    refused: dict[str, tuple[int, bytes]] = field(default_factory=dict)

    def connect(self) -> FakeSmtp:
        if self.connect_failures:
            raise self.connect_failures.pop(0)
        self.sessions += 1
        return self

    def send_message(
        self,
        msg: EmailMessage,
        from_addr: str | None = None,
        to_addrs: Sequence[str] | None = None,
    ) -> dict[str, tuple[int, bytes]]:
        if self.failures:
            raise self.failures.pop(0)
        sender = from_addr if from_addr is not None else str(msg["From"])
        recipients = list(to_addrs) if to_addrs is not None else [str(msg["To"])]
        self.sent.append((sender, recipients, msg))
        return dict(self.refused)

    def quit(self) -> object:
        self.quits += 1
        return (221, b"bye")


# The facts the Slack app's tests ask about (`slack_facts`). None shares a content word with a
# claim `seed_team` writes, so no seeded dispute outranks one.
PLATFORM_FACT = "The cache TTL is 60 seconds."
ALICE_FACT = "The scratch bucket holds runbook drafts."
HOSTILE_FACT = "The pager rota <!channel> is *bold* <https://evil.test|the wiki> & more."


def slack_facts(store: Store) -> dict[str, Item]:
    """The three facts, each active and inserted: "platform" (PLATFORM_FACT, team:platform)
    and "alice" (ALICE_FACT, person:p1), both by alice, and "hostile" (HOSTILE_FACT,
    team:platform)."""
    platform = Scope(kind="team", id="platform")
    facts = {
        "platform": make_item(claim=PLATFORM_FACT, scope=platform, author=ALICE),
        "alice": make_item(claim=ALICE_FACT, scope=Scope(kind="person", id="p1"), author=ALICE),
        "hostile": make_item(claim=HOSTILE_FACT, scope=platform),
    }
    store.insert(list(facts.values()), actor="seed")
    return facts


def link_team(store: Store) -> None:
    """Alice, Bob and Carol linked to the Slack ids U1, U2 and U3."""
    for person_id, slack_user_id in (("p1", "U1"), ("p2", "U2"), ("p3", "U3")):
        addressed(store, person_id, slack=slack_user_id)


def with_slack(
    ctx: ServerContext, fake: FakeSlack, *, channels: Mapping[str, str] | None = None
) -> SlackApp:
    """Turn the Slack app on for `ctx`, over the fake workspace: `ctx.slack`, returned, with
    the synthetic signing secret and `channels` mapped (C0PLATFORM to team:platform by
    default). The app's identity is asked once and `fake.calls` then cleared, so a test's
    `slack.calls == []` means the request made no call."""
    app = SlackApp(
        client=fake.client(),
        config=SlackConfig(app=True, channels=dict(channels or {"C0PLATFORM": "team:platform"})),
        signing_secret=SIGNING_SECRET.encode(),
    )
    app.client.identity()
    fake.calls.clear()
    ctx.slack = app
    return app


def slack_code(client: TestClient) -> str:
    """The link code GET /slack/link shows the person whose session `client` holds. Each
    check is a bare boolean, so no failure prints the page or its code."""
    page = client.get("/slack/link")
    shown = page.status_code == 200
    assert shown
    found = SLACK_CODE.search(page.text)
    assert found is not None
    return html.unescape(found.group(1))


def slack_post(
    client: TestClient,
    path: str,
    body: bytes,
    *,
    at: datetime,
    secret: str = SIGNING_SECRET,
    headers: Mapping[str, str | bytes] | None = None,
    signed_headers: bool = True,
) -> httpx2.Response:
    """POST `body` to `path` as Slack would at `at`: signed under `secret` (unless
    `signed_headers` is false), with the Content-Type of a JSON body (one starting with "{")
    or else of a form, then `headers` laid over them. The headers go as raw byte pairs (a
    str value encoded ASCII, a bytes value as it is), so a test can send a header that is not
    ASCII; Starlette decodes each as latin-1."""
    laid: dict[str, tuple[bytes, bytes]] = {}

    def lay(name: str, value: str | bytes) -> None:
        raw = value if isinstance(value, bytes) else value.encode("ascii")
        laid[name.lower()] = (name.encode("ascii"), raw)

    json_body = body.startswith(b"{")
    lay("Content-Type", "application/json" if json_body else "application/x-www-form-urlencoded")
    if signed_headers:
        for name, signature_part in signed(body, at=at, secret=secret).items():
            lay(name, signature_part)
    for name, value in (headers or {}).items():
        lay(name, value)
    return client.post(path, content=body, headers=list(laid.values()))
