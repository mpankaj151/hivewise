"""The scope-leak suite's team-source layer: what a source's queue, its needs-review chunks,
its state and its transcript could show through the server's source routes, its review routes,
its status and its review page, to a person who is not its reviewer.

Each test reads the team `seed_team` writes (persons stored with the OIDC subject
`sub-<person_id>`), with the standing source `standup` (scope team:platform, owner p1,
delegate p3) opted in, on every adapter the `store` fixture names: memory, and Postgres when
HIVEWISE_PG_DSN is set. Each first shows that a reviewer sees what a stranger must not. A
failure here is a leak: it is fixed in the module that owns the rule, never here. Every
person, transcript and key is synthetic; no connector, model API or transport is called.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.testclient import TestClient

from hivewise_core.records import NeedsReviewChunk, Person
from hivewise_core.schema import new_item_id
from hivewise_core.sources import source_digest
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.sources import meeting
from hivewise_server.context import ServerContext
from hivewise_server.testing import (
    audit_rows,
    person_bearer,
    queued_ids,
    seed_source_queue,
    with_source,
)

SECRET = "sk-ant-api03-FAKEanthropic0000synthetic1111"
DOC = meeting(("Priya Shah", f"Rollbacks need two approvals. The staging key is {SECRET} for now."))
NOT_FOUND = {"error": "not found"}
CHUNK_TEXT = '{"speaker": "S1", "text": "Rollbacks after midnight need a page."}'


def _data(client: TestClient, method: str, path: str, headers: dict[str, str], **kw: Any) -> Any:
    """The `data` of a request that must answer 200."""
    response = client.request(method, path, headers=headers, **kw)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _team_source_documents(client: TestClient, headers: dict[str, str]) -> list[Any]:
    """The documents GET /v1/review lists that hold a team source's candidate."""
    documents = _data(client, "GET", "/v1/review", headers)
    return [
        document
        for document in documents
        if any(
            item["core"]["author"]["harvester_id"].startswith("source:")
            for item in document["items"]
        )
    ]


def _answer(client: TestClient, path: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    response = client.post(path, json=body, headers=headers)
    return response.status_code, response.json()


def _chunk(ctx: ServerContext) -> NeedsReviewChunk:
    chunk = NeedsReviewChunk(
        id=new_item_id(),
        source="standup",
        scope="team:platform",
        link="meeting://standup/2026-10-02",
        chunk_index=0,
        text=CHUNK_TEXT,
        error="ValidationError",
        created_at=ctx.clock(),
    )
    ctx.store.put_needs_review(chunk, actor="test")
    return chunk


def test_source_routes_and_the_page_show_a_stranger_nothing(
    client: TestClient,
    ctx: ServerContext,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    seeded: Seeded,
) -> None:
    config = with_source(ctx)
    [item_id] = seed_source_queue(ctx, config, DOC)
    chunk = _chunk(ctx)
    digest = source_digest(config, ctx.config.models)
    opted = ctx.store.get_source_state("standup")
    assert opted is not None and opted.opted_in_at is not None

    # The positive control: the owner's queue lists the candidate, and the source is hers.
    p1 = person_bearer(issuer, "p1")
    assert queued_ids(client, p1) == [item_id]
    assert [entry["name"] for entry in _data(client, "GET", "/v1/sources", p1)] == ["standup"]
    status = _data(client, "GET", "/v1/status", p1)
    assert [entry["name"] for entry in status["sources"]] == ["standup"]
    assert status["queue"]["documents"] == 1

    # Bob reads another team; dave reads none.
    for person_id in ("p2", "p4"):
        headers = person_bearer(issuer, person_id)
        assert _data(client, "GET", "/v1/sources", headers) == []
        assert _team_source_documents(client, headers) == []
        assert item_id not in queued_ids(client, headers)
        status = _data(client, "GET", "/v1/status", headers)
        assert status["sources"] == [] and status["queue"]["documents"] == 0

        accepted = _data(client, "POST", "/v1/review/accept", headers, json={"targets": [item_id]})
        assert accepted["not_found"] == [item_id] and accepted["written"] == []
        rejected = _data(client, "POST", "/v1/review/reject", headers, json={"item_ids": [item_id]})
        assert rejected == []

        # A source the stranger may not touch answers as one that does not exist.
        out = [
            _answer(client, "/v1/sources/opt-out", {"name": name}, headers)
            for name in ("standup", "absent")
        ]
        assert out == [(404, NOT_FOUND), (404, NOT_FOUND)]
        opt_ins = [
            _answer(client, "/v1/sources/opt-in", {"name": name, "digest": digest}, headers)
            for name in ("standup", "absent")
        ]
        assert opt_ins == [(404, NOT_FOUND), (404, NOT_FOUND)]

    # Nothing a stranger did changed the queue or the opt-in.
    assert queued_ids(client, p1) == [item_id]
    assert ctx.store.get_source_state("standup") == opted

    # The positive control for the page: the owner sees the candidate and the chunk.
    signed_in("sub-p1")
    page = client.get("/review")
    assert page.status_code == 200, page.text
    assert item_id in page.text and chunk.id in page.text
    assert "Rollbacks need two approvals." in page.text
    assert "Rollbacks after midnight need a page." in page.text

    signed_in("sub-p2")
    page = client.get("/review")
    assert page.status_code == 200, page.text
    for word in (item_id, "Rollbacks", "standup", chunk.id):
        assert word not in page.text

    # A reader of the scope whom the config no longer names is a stranger too: the operator
    # removes the delegate, whom the stored opt-in still names.
    p3 = person_bearer(issuer, "p3")
    assert queued_ids(client, p3) == [item_id]
    ctx.config.sources[0] = config.model_copy(update={"delegate": None})
    assert queued_ids(client, p3) == []
    assert _data(client, "GET", "/v1/sources", p3) == []
    signed_in("sub-p3")
    page = client.get("/review")
    assert page.status_code == 200, page.text
    for word in (item_id, "Rollbacks", "standup", chunk.id):
        assert word not in page.text


def test_no_response_or_audit_row_carries_a_transcript_secret_or_a_claim_to_a_stranger(
    client: TestClient, ctx: ServerContext, issuer: FakeIssuer, seeded: Seeded
) -> None:
    config = with_source(ctx)
    seed_source_queue(ctx, config, DOC)
    paths = ("/v1/review", "/v1/status", "/v1/sources")

    def bodies(person_id: str) -> list[str]:
        headers = person_bearer(issuer, person_id)
        responses = [client.get(path, headers=headers) for path in paths]
        assert [response.status_code for response in responses] == [200, 200, 200]
        return [response.text for response in responses]

    owners = bodies("p1")
    leaked = any(SECRET in body for body in owners)
    assert not leaked
    # The positive control: the owner's queue shows the claim, the secret masked.
    assert "Rollbacks need two approvals." in owners[0]

    for person_id in ("p2", "p4"):
        assert not any("Rollbacks" in body for body in bodies(person_id))

    # Every audit row since the seed names ids and action names only.
    leaked = any(
        word in str(row)
        for row in audit_rows(ctx.store, 0)
        for word in ("Priya", "Rollbacks", SECRET)
    )
    assert not leaked
