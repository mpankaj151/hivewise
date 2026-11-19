"""The scope-leak suite's team-source layer: what a source's queue, its needs-review chunks,
its state and its transcript could show through the server's source routes, its review routes,
its status and its review page, to a person who is not its reviewer.

Each test reads the team `seed_team` writes (persons stored with the OIDC subject
`sub-<person_id>`), with the standing source `standup` (scope team:platform, owner p1,
delegate p3) opted in, on every adapter the `store` fixture names: memory, and Postgres when
HIVEWISE_PG_DSN is set. Each first shows that a reviewer sees what a stranger must not. A
failure here is a leak: it is fixed in the module that owns the rule, never here. Every
person, transcript and key is synthetic; no connector, model API or transport is called.

The transcript's secret is in the sentence the offline extractor keeps as the claim, so only
the team pipeline's redaction keeps it out of what the server stores and answers. Every
response is checked for it as a bare boolean before anything else is asserted over its text,
so no failure message can print it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
from starlette.testclient import TestClient

from hivewise_core.records import NeedsReviewChunk, Person
from hivewise_core.schema import new_item_id
from hivewise_core.sources import source_digest
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.sources import meeting
from hivewise_server.context import ServerContext
from hivewise_server.testing import person_bearer, seed_source_queue, with_source

SECRET = "sk-ant-api03-FAKEanthropic0000synthetic1111"
# The claim the offline extractor keeps: this first sentence, its secret masked.
CLAIM = "Rollbacks need two approvals"
DOC = meeting(("Priya Shah", f"{CLAIM} while the staging key {SECRET} is shared. Thanks all."))
NOT_FOUND = {"error": "not found"}
CHUNK_TEXT = '{"speaker": "S1", "text": "Rollbacks after midnight need a page."}'


def _checked(response: httpx.Response) -> httpx.Response:
    """The response, once its body is shown not to hold the secret (a bare boolean, before
    any assertion that could print the body)."""
    leaked = SECRET in response.text
    assert not leaked
    return response


def _data(client: TestClient, method: str, path: str, headers: dict[str, str], **kw: Any) -> Any:
    """The `data` of a request that must answer 200."""
    response = _checked(client.request(method, path, headers=headers, **kw))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _queued(client: TestClient, headers: dict[str, str]) -> list[str]:
    """The item ids GET /v1/review lists for `headers`, document by document."""
    documents = _data(client, "GET", "/v1/review", headers)
    return [item["core"]["id"] for document in documents for item in document["items"]]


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
    response = _checked(client.post(path, json=body, headers=headers))
    return response.status_code, response.json()


def _page(client: TestClient) -> str:
    """GET /review as the signed-in person, which must answer 200: its text."""
    response = _checked(client.get("/review"))
    assert response.status_code == 200, response.text
    return response.text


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
    assert ctx.config.sources == [config]
    [item_id] = seed_source_queue(ctx, config, DOC)
    chunk = _chunk(ctx)
    digest = source_digest(config, ctx.config.models)
    opted = ctx.store.get_source_state("standup")
    assert opted is not None and opted.opted_in_at is not None

    # The positive control: the owner's queue lists the candidate, and the source is hers.
    p1 = person_bearer(issuer, "p1")
    assert _queued(client, p1) == [item_id]
    assert [entry["name"] for entry in _data(client, "GET", "/v1/sources", p1)] == ["standup"]
    status = _data(client, "GET", "/v1/status", p1)
    assert [entry["name"] for entry in status["sources"]] == ["standup"]
    assert status["queue"]["documents"] == 1

    # Bob reads another team; dave reads none.
    for person_id in ("p2", "p4"):
        headers = person_bearer(issuer, person_id)
        assert _data(client, "GET", "/v1/sources", headers) == []
        assert _team_source_documents(client, headers) == []
        assert item_id not in _queued(client, headers)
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
    assert _queued(client, p1) == [item_id]
    assert ctx.store.get_source_state("standup") == opted

    # The positive control for the page: the owner sees the candidate and the chunk.
    signed_in("sub-p1")
    page = _page(client)
    assert item_id in page and chunk.id in page
    assert CLAIM in page and "Rollbacks after midnight need a page." in page

    signed_in("sub-p2")
    page = _page(client)
    for word in (item_id, "Rollbacks", "standup", chunk.id):
        assert word not in page

    # A reader of the scope whom the config no longer names is a stranger too: the operator
    # removes the delegate, whom the stored opt-in still names.
    p3 = person_bearer(issuer, "p3")
    assert _queued(client, p3) == [item_id]
    ctx.config.sources[0] = config.model_copy(update={"delegate": None})
    # The positive control: the owner, whom the config still names, still lists the queue.
    assert _queued(client, p1) == [item_id]
    assert _queued(client, p3) == []
    assert _data(client, "GET", "/v1/sources", p3) == []
    signed_in("sub-p3")
    page = _page(client)
    for word in (item_id, "Rollbacks", "standup", chunk.id):
        assert word not in page


def test_no_response_or_audit_row_carries_a_transcript_secret_or_a_claim_to_a_stranger(
    client: TestClient, ctx: ServerContext, issuer: FakeIssuer, seeded: Seeded
) -> None:
    config = with_source(ctx)
    [item_id] = seed_source_queue(ctx, config, DOC)
    paths = ("/v1/review", "/v1/status", "/v1/sources")

    def bodies(person_id: str) -> list[str]:
        headers = person_bearer(issuer, person_id)
        responses = [client.get(path, headers=headers) for path in paths]
        leaked = any(SECRET in response.text for response in responses)
        assert not leaked
        assert [response.status_code for response in responses] == [200, 200, 200]
        return [response.text for response in responses]

    owners = bodies("p1")
    # The positive control: the owner's queue shows the claim, its secret masked.
    assert CLAIM in owners[0]
    assert "[REDACTED" in owners[0]

    for person_id in ("p2", "p4"):
        assert not any("Rollbacks" in body for body in bodies(person_id))

    # No audit row, in any field, holds the speaker's name, the claim or the secret.
    events = [event.model_dump_json() for event in ctx.store.query_audit()]
    leaked = any(word in event for event in events for word in ("Priya", "Rollbacks", SECRET))
    assert not leaked
    # The positive control: the harvest's audit row naming the queued candidate is there.
    queued = [e for e in ctx.store.query_audit() if e.action == "put_candidate"]
    assert [event.item_id for event in queued] == [item_id]
