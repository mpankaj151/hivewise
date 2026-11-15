"""The server's kb_add queue expires and is requeued: the sweep `resolve_caller` runs, GET
/v1/review/expired and POST /v1/review/requeue, and `kb review list`, `show`, `accept`,
`reject` and `requeue` with `--server` from a member install in remote mode, on both stores.

The expiry ages a candidate by the time in its ULID id, which POST /v1/add mints from the
wall clock, so this module's `clock` starts at the wall clock's now (`wall_clock`), and the
store and the context share it. Every session and token here is synthetic.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from typer.testing import CliRunner

from hivewise_core import review
from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import INGEST_READER, is_kb_add
from hivewise_core.records import Person
from hivewise_core.schema import Item, Scope, Status
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_harvester.cli import app as cli_app
from hivewise_harvester.cli.review_cmd import _header
from hivewise_server import context as server_context
from hivewise_server.app import build_app
from hivewise_server.context import EXPIRY_SWEEP_EVERY, ServerContext
from hivewise_server.testing import (
    MemberKb,
    Recorded,
    Recording,
    UnclosedClient,
    agent_token,
    audit_rows,
    bearer,
    cli_login,
    member_directory,
    person_bearer,
    persons,
    queued_ids,
    wall_clock,
)

EXPIRED = "/v1/review/expired"
REQUEUE = "/v1/review/requeue"
# A well-formed id no row has.
ABSENT = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
NOT_FOUND = {"error": "not found"}
HUMANS_ONLY = {"error": "humans_only"}
P1_SCOPE = Scope(kind="person", id="p1")


@pytest.fixture
def clock() -> FakeClock:
    """The wall clock's now, so a candidate POST /v1/add made is as old as the clock says."""
    return wall_clock()


@pytest.fixture
def recorded() -> Recorded:
    """Every request the app has seen, in order."""
    return Recorded()


@pytest.fixture
def app(ctx: ServerContext, recorded: Recorded) -> Starlette:
    """The server's app, recording what it sees into `recorded`."""
    built = build_app(ctx)
    built.add_middleware(Recording, recorded=recorded)
    return built


def _add(client: TestClient, headers: dict[str, str], claim: str, **body: Any) -> str:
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


def _stored(store: Store, item_id: str) -> Item:
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    return item


def _status(store: Store, item_id: str) -> Status:
    return _stored(store, item_id).status


def _me(client: TestClient, headers: dict[str, str] | None = None) -> None:
    """GET /me, which must answer 200: any request runs the sweep when it is due."""
    response = client.get("/me", headers=headers)
    assert response.status_code == 200, response.text


def _expired_ids(client: TestClient, headers: dict[str, str]) -> list[str]:
    response = client.get(EXPIRED, headers=headers)
    assert response.status_code == 200, response.text
    ids: list[str] = [
        item["core"]["id"] for document in response.json()["data"] for item in document["items"]
    ]
    return ids


def test_the_sweep_expires_only_stale_unapproved_kb_add_candidates(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    ctx: ServerContext,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    persons(store)
    p1 = person_bearer(issuer, "p1")
    stale = _add(client, p1, "Deploys happen on Tuesday.")
    pending = _add(client, p1, "Rollbacks need a ticket.")
    # A candidate the operator's CLI harvested onto the team store: not the server's to expire.
    harvested = make_item(Status.CANDIDATE, claim="Hotfixes skip review.", scope=P1_SCOPE)
    assert not is_kb_add(harvested) and harvested.core.author == ALICE
    store.put_candidate(harvested)
    store.approve(pending, "p1")  # approved, its write not yet made: pending write

    clock.tick(days=15)
    since = len(store.query_audit())
    _me(client, p1)
    assert _status(store, stale) is Status.EXPIRED
    assert _status(store, pending) is Status.CANDIDATE
    assert _status(store, harvested.core.id) is Status.CANDIDATE
    [expiry] = [e for e in store.query_audit()[since:] if e.item_id == stale]
    assert (expiry.action, expiry.actor, expiry.on_behalf_of) == ("update_state", "server", None)
    assert audit_rows(store, since) == [("update_state", "server", stale, None)]

    # Requeued at day 15, it waits a fresh window: the next sweep leaves it queued.
    requeued = client.post(REQUEUE, json={"target": stale}, headers=p1)
    assert (requeued.status_code, requeued.json()) == (200, {"data": [stale]})
    assert _status(store, stale) is Status.CANDIDATE

    # The rate limit, by call count: one call per stored person when the sweep is due, and
    # none within EXPIRY_SWEEP_EVERY of the last.
    real = server_context.expire_candidates
    calls: list[str] = []

    def counting(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(kwargs["reviewer"])
        return real(*args, **kwargs)

    monkeypatch.setattr(server_context, "expire_candidates", counting)
    clock.tick(minutes=11)
    _me(client, p1)
    assert sorted(calls) == sorted(person.person_id for person in store.list_persons())
    assert _status(store, stale) is Status.CANDIDATE
    _me(client, p1)
    assert len(calls) == len(store.list_persons())

    # A failing sweep fails no request and leaves _swept_at, so the next request retries.
    # p1 signs in first: the sign-in's own requests read the persons too.
    signed_in("sub-p1")
    clock.tick(minutes=11)
    before = ctx._swept_at
    assert before is not None and clock.now - before > EXPIRY_SWEEP_EVERY
    swept = len(calls)
    real_persons = store.list_persons
    failures = [StoreError("lost")]

    def failing_once() -> list[Person]:
        if failures:
            raise failures.pop()
        return real_persons()

    monkeypatch.setattr(store, "list_persons", failing_once)
    with caplog.at_level(logging.WARNING, logger="hivewise_server"):
        _me(client)  # the session cookie: no bearer's sign-in reads the persons first
    assert failures == []  # the sweep spent the failure; ctx.graph() then read the persons
    assert ctx._swept_at == before
    assert len(calls) == swept
    warned = [r.getMessage() for r in caplog.records if r.name == "hivewise_server"]
    assert warned == ["review queue not swept: StoreError"]
    _me(client)
    assert len(calls) == swept + len(store.list_persons())
    assert ctx._swept_at == clock.now


def test_requeue_and_the_expired_list_are_the_callers_own(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
) -> None:
    persons(store)
    p1, p3 = person_bearer(issuer, "p1"), person_bearer(issuer, "p3")
    alices = _add(client, p1, "Deploys happen on Tuesday.", scope="team:platform")
    carols = _add(client, p3, "Rollbacks need a ticket.", scope="team:platform")
    clock.tick(days=15)
    _me(client, p1)
    assert (_status(store, alices), _status(store, carols)) == (Status.EXPIRED, Status.EXPIRED)

    # Each lists only their own expired candidates, though both read team:platform.
    assert _expired_ids(client, p1) == [alices]
    assert _expired_ids(client, p3) == [carols]
    [document] = client.get(EXPIRED, headers=p1).json()["data"]
    assert review.QueueDocument.model_validate(document).items[0].core.claim == (
        "Deploys happen on Tuesday."
    )

    # Another's expired candidate, an absent id and an unknown document key are not found,
    # alike, with nothing moved or audited.
    since = len(store.query_audit())
    for target in (carols, ABSENT, "no-such-document"):
        refused = client.post(REQUEUE, json={"target": target}, headers=p1)
        assert (refused.status_code, refused.json()) == (404, NOT_FOUND), target
    assert _status(store, carols) is Status.EXPIRED
    assert audit_rows(store, since) == []
    nul = client.post(REQUEUE, json={"target": "a\x00b"}, headers=p1)
    assert (nul.status_code, nul.json()) == (
        400,
        {"error": "ValueError", "detail": "requeue target must not contain U+0000"},
    )

    requeued = client.post(REQUEUE, json={"target": alices}, headers=p1)
    assert (requeued.status_code, requeued.json()) == (200, {"data": [alices]})
    assert queued_ids(client, p1) == [alices]
    assert _expired_ids(client, p1) == []
    assert _status(store, carols) is Status.EXPIRED

    # An agent token is no human: refused before its body is read, audited.
    text, record = agent_token(client, signed_in, "sub-p1")
    agent = bearer(text)
    since = len(store.query_audit())
    listed = client.get(EXPIRED, headers=agent)
    assert (listed.status_code, listed.json()) == (403, HUMANS_ONLY)
    for body in ({"target": carols}, {"zebra-field": "zebra"}):
        refused = client.post(REQUEUE, json=body, headers=agent)
        assert (refused.status_code, refused.json()) == (403, HUMANS_ONLY)
    actor = f"token:{record.token_id}"
    assert audit_rows(store, since) == [
        ("refused_review_expired", actor, None, None),
        ("refused_review_requeue", actor, None, None),
        ("refused_review_requeue", actor, None, None),
    ]
    assert _status(store, carols) is Status.EXPIRED


def test_a_reviewer_who_lost_the_scope_sees_the_candidate_expire(
    client: TestClient, store: Store, clock: FakeClock, issuer: FakeIssuer
) -> None:
    persons(store)
    p1, root = person_bearer(issuer, "p1"), person_bearer(issuer, "p0")
    lost = _add(client, p1, "Deploys happen on Tuesday.", scope="team:platform")
    removed = client.patch("/v1/persons/p1", json={"teams": []}, headers=root)
    assert removed.status_code == 200, removed.text
    assert queued_ids(client, p1) == []  # the queue no longer lists what p1 cannot read

    clock.tick(days=15)
    _me(client, root)
    assert _status(store, lost) is Status.EXPIRED
    assert _expired_ids(client, p1) == []  # nor the expired list


def test_remote_review_of_the_server_queue_from_the_member_cli(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    persons(store)
    text, _ = agent_token(client, signed_in, "sub-p1")
    agent = bearer(text)
    first = _add(client, agent, "Deploys happen on Tuesday.")
    alice = store.get_person("p1")
    assert alice is not None
    directory = member_directory(tmp_path, alice)
    kb = MemberKb(directory, client, recorded)
    cli_login(kb, client, signed_in, "sub-p1")

    # kb review list: this machine has no queue, so the server's queue alone.
    [document] = review.queue(store, reviewer="p1")
    listed = kb("review", "list")
    assert listed.stdout.splitlines() == ["server queue:", _header(document)]
    assert listed.stderr == ""

    # kb review show --server prints the document as the local show does.
    shown = kb("review", "show", "--server", first).stdout.splitlines()
    assert shown[0] == _header(document)
    assert f"  {first}  [fact]  Deploys happen on Tuesday." in shown
    dumped = json.loads(kb("review", "show", "--server", document.key, "--json").stdout)
    assert dumped == json.loads(document.model_dump_json())
    missing = kb("review", "show", "--server", ABSENT, code=1)
    assert missing.stderr.splitlines() == [f"not found: {ABSENT}"]

    # kb review accept --server writes it, verified by its approval and never signed.
    assert kb("review", "accept", "--server", first).stdout.splitlines() == [f"written {first}"]
    written = _stored(store, first)
    assert (written.status, written.signature) == (Status.ACTIVE, None)
    unknown = kb("review", "accept", "--server", ABSENT, code=1)
    assert (unknown.stdout, unknown.stderr.splitlines()) == ("", [f"not found: {ABSENT}"])

    second = _add(client, agent, "Rollbacks need a ticket.")
    rejected = kb("review", "reject", "--server", second, ABSENT, code=0)
    assert rejected.stdout.splitlines() == [f"rejected {second}"]
    assert rejected.stderr.splitlines() == [f"not found: {ABSENT}"]
    assert store.get(second, INGEST_READER) is None
    none = kb("review", "reject", "--server", ABSENT, code=1)
    assert none.stderr.splitlines() == [f"not found: {ABSENT}"]

    # A third is left unreviewed past the window: the sweep expires it.
    third = _add(client, agent, "Hotfixes need two approvals.")
    clock.tick(days=15)
    cli_login(kb, client, signed_in, "sub-p1")  # the 12-hour session expired with the tick
    assert _status(store, third) is Status.EXPIRED
    [gone] = review.expired_documents(store, reader=INGEST_READER)
    lines = kb("review", "list").stdout.splitlines()
    assert lines == [
        "server expired documents: 1 (kb review requeue --server KEY)",
        f"  {_header(gone)}",
    ]
    key = lines[1].split()[0]  # the document key, as the expired line prints it
    assert kb("review", "show", "--server", key).stdout.splitlines()[0] == _header(gone)
    assert kb("review", "requeue", "--server", key).stdout.splitlines() == ["requeued 1 candidates"]
    assert _status(store, third) is Status.CANDIDATE
    again = kb("review", "requeue", "--server", key, code=1)
    assert again.stderr.splitlines() == [f"not found: {key}"]

    # Every remote command went as alice's session, never a bearer.
    paths = {path for path, _ in kb.requests}
    assert {"/v1/review", EXPIRED, "/v1/review/accept", "/v1/review/reject", REQUEUE} <= paths
    for path, names in kb.requests:
        if path.startswith("/v1/review"):
            assert "cookie" in names and "authorization" not in names

    # Without [team] server_url, --server is a usage error, with no request sent.
    plain = tmp_path / "plain"
    assert CliRunner().invoke(cli_app, ["init", "--dir", str(plain)]).exit_code == 0
    local = MemberKb(plain, client, recorded)
    for args in (
        ("show", "--server", "x"),
        ("accept", "--server", "x"),
        ("reject", "--server", "x"),
        ("requeue", "--server", "x"),
    ):
        refused = local("review", *args, code=2)
        assert refused.stderr.splitlines() == ["--server needs [team] server_url"], args
    assert local.requests == []
