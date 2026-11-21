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
from starlette.testclient import TestClient
from typer.testing import CliRunner

from hivewise_core import review
from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import INGEST_READER, is_kb_add, is_team_source
from hivewise_core.records import Person
from hivewise_core.schema import Item, Scope, Status
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.sources import meeting, source_config
from hivewise_harvester.cli import app as cli_app
from hivewise_harvester.cli.review_cmd import _header
from hivewise_server import context as server_context
from hivewise_server.context import EXPIRY_SWEEP_EVERY, ServerContext
from hivewise_server.testing import (
    MemberKb,
    Recorded,
    UnclosedClient,
    add_queued,
    agent_token,
    audit_rows,
    bearer,
    cli_login,
    member_directory,
    person_bearer,
    persons,
    queued_ids,
    seed_source_queue,
    wall_clock,
    with_source,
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
    stale = add_queued(client, p1, "Deploys happen on Tuesday.")
    pending = add_queued(client, p1, "Rollbacks need a ticket.")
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

    # The rate limit, by call count: one call per stored person and one for the flagged
    # questions (reviewer None) when the sweep is due, and none within EXPIRY_SWEEP_EVERY of
    # the last. No source state is stored, so the team sources' call is never made.
    assert store.list_source_states() == []
    real = server_context.expire_candidates
    calls: list[str | None] = []

    def counting(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(kwargs["reviewer"])
        return real(*args, **kwargs)

    monkeypatch.setattr(server_context, "expire_candidates", counting)
    clock.tick(minutes=11)
    _me(client, p1)
    per_person = [reviewer for reviewer in calls if reviewer is not None]
    assert sorted(per_person) == sorted(person.person_id for person in store.list_persons())
    assert calls.count(None) == 1
    assert _status(store, stale) is Status.CANDIDATE
    _me(client, p1)
    assert len(calls) == len(store.list_persons()) + 1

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
    assert len(calls) == swept + len(store.list_persons()) + 1
    assert calls[swept:].count(None) == 1
    assert ctx._swept_at == clock.now


def test_a_buggy_expiry_sweep_fails_no_request_and_waits_for_its_interval(
    ctx: ServerContext,
    client: TestClient,
    seeded: Seeded,
    issuer: FakeIssuer,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A programming error in the sweep is no HivewiseError: logged by its type alone, and
    # its time recorded, so it is not retried on every request.
    calls: list[int] = []

    def buggy(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(1)
        raise RuntimeError("boom-detail")

    monkeypatch.setattr(server_context, "expire_candidates", buggy)
    p1 = person_bearer(issuer, "p1")
    with caplog.at_level(logging.WARNING, logger="hivewise_server"):
        first = client.get("/v1/status", headers=p1)
        assert first.status_code == 200, first.text
        assert len(calls) == 1
        assert ctx._swept_at == clock.now
        again = client.get("/v1/status", headers=p1)
        assert again.status_code == 200, again.text
        assert len(calls) == 1
        clock.tick(minutes=10)
        third = client.get("/v1/status", headers=p1)
        assert third.status_code == 200, third.text
        assert len(calls) == 2

    assert "RuntimeError" in caplog.text
    told = "boom-detail" in caplog.text
    assert not told
    errors = [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name == "hivewise_server" and r.levelno >= logging.ERROR
    ]
    assert errors == [(logging.ERROR, "review queue sweep failed: RuntimeError")] * 2


def test_requeue_and_the_expired_list_are_the_callers_own(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
) -> None:
    persons(store)
    p1, p3 = person_bearer(issuer, "p1"), person_bearer(issuer, "p3")
    alices = add_queued(client, p1, "Deploys happen on Tuesday.", scope="team:platform")
    carols = add_queued(client, p3, "Rollbacks need a ticket.", scope="team:platform")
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
    lost = add_queued(client, p1, "Deploys happen on Tuesday.", scope="team:platform")
    removed = client.patch("/v1/persons/p1", json={"teams": []}, headers=root)
    assert removed.status_code == 200, removed.text
    assert queued_ids(client, p1) == []  # the queue no longer lists what p1 cannot read

    clock.tick(days=15)
    _me(client, root)
    assert _status(store, lost) is Status.EXPIRED
    assert _expired_ids(client, p1) == []  # nor the expired list


def test_the_sweep_expires_team_source_candidates_in_one_more_call(
    client: TestClient,
    store: Store,
    ctx: ServerContext,
    clock: FakeClock,
    issuer: FakeIssuer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a source state stored, the sweep makes one more call, with no reviewer and no
    reader, over every stored source's harvester id, kept to team-source candidates."""
    persons(store)
    p1 = person_bearer(issuer, "p1")
    config = with_source(ctx)
    with_source(ctx, source_config("retro"))
    [item_id] = seed_source_queue(ctx, config, meeting(("Priya Shah", "Deploys need a ticket.")))
    kb_add = add_queued(client, p1, "Deploys happen on Tuesday.")

    real = server_context.expire_candidates
    calls: list[dict[str, Any]] = []

    def counting(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(server_context, "expire_candidates", counting)
    clock.tick(days=15)
    expired = ctx.expire_review_queue()
    assert sorted(expired) == sorted([item_id, kb_add])
    assert len(calls) == len(store.list_persons()) + 2
    sources_call = calls[-1]
    assert sources_call["reviewer"] is None and "reader" not in sources_call
    assert sources_call["harvester_ids"] == ["source:retro", "source:standup"]
    assert sources_call["only"] is is_team_source
    assert _status(store, item_id) is Status.EXPIRED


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
    first = add_queued(client, agent, "Deploys happen on Tuesday.")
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

    second = add_queued(client, agent, "Rollbacks need a ticket.")
    rejected = kb("review", "reject", "--server", second, ABSENT, code=0)
    assert rejected.stdout.splitlines() == [f"rejected {second}"]
    assert rejected.stderr.splitlines() == [f"not found: {ABSENT}"]
    assert store.get(second, INGEST_READER) is None
    none = kb("review", "reject", "--server", ABSENT, code=1)
    assert none.stderr.splitlines() == [f"not found: {ABSENT}"]

    # A third is left unreviewed past the window: the sweep expires it.
    third = add_queued(client, agent, "Hotfixes need two approvals.")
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
