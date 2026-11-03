"""Serving over MCP and HTTP as the caller: the five tools at /mcp and as JSON routes, through
one set of handlers, and a person's review of the candidates kb_add queued for them."""

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from mcp.shared.exceptions import MCPError
from starlette.testclient import TestClient

from hivewise_core.ingest_context import INGEST_READER, KB_ADD_HARVESTER_ID
from hivewise_core.memory_store import MemoryStore
from hivewise_core.records import AuditEvent, Principal
from hivewise_core.schema import Author, Item, Kind, Scope, Status, new_item_id
from hivewise_core.testing.factories import ALICE_PERSON, make_dispute, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_server.principals import OBO_HEADER
from hivewise_server.testing import bearer, bot_token, mcp_call, obo_grant, persons

PLATFORM = Scope(kind="team", id="platform")
FINANCE = Scope(kind="team", id="finance")
ACME = Scope(kind="org", id="acme")
P1_SCOPE = Scope(kind="person", id="p1")

Row = tuple[str, str, str | None, str | None]


def _as(issuer: FakeIssuer, person_id: str) -> dict[str, str]:
    """The OIDC bearer of a person `persons` stored."""
    return bearer(issuer.token(f"sub-{person_id}"))


def _agent(client: TestClient, issuer: FakeIssuer, person_id: str) -> tuple[dict[str, str], str]:
    """A token bound to the person, minted with their OIDC bearer (so no session cookie is
    left in the jar): its Authorization header and its id."""
    response = client.post(
        "/v1/tokens", json={"label": "agent", "kind": "person"}, headers=_as(issuer, person_id)
    )
    assert response.status_code == 201, response.text
    return bearer(response.json()["token"]), response.json()["record"]["token_id"]


def _seed(store: MemoryStore, claim: str, scope: Scope, **core: Any) -> Item:
    """An active item, already in the store."""
    item = make_item(claim=claim, scope=scope, **core)
    store.insert([item], actor="test")
    return item


def _add(client: TestClient, headers: dict[str, str], claim: str, **body: Any) -> str:
    """POST /v1/add, which must queue the claim: the candidate's id. Each claim gets its own
    source link, so each candidate is a document of its own."""
    link = f"https://wiki.example.test/{len(claim)}/{claim.split()[0].lower()}"
    response = client.post(
        "/v1/add", json={"claim": claim, "source_link": link, **body}, headers=headers
    )
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert (data["outcome"], data["flagged"]) == ("queued", False)
    assert isinstance(data["id"], str)
    return data["id"]


def _ids(citations: list[dict[str, Any]]) -> list[str]:
    return [citation["id"] for citation in citations]


def _queued(client: TestClient, headers: dict[str, str]) -> list[str]:
    """The item ids GET /v1/review lists for `headers`, document by document."""
    response = client.get("/v1/review", headers=headers)
    assert response.status_code == 200, response.text
    return [
        item["core"]["id"] for document in response.json()["data"] for item in document["items"]
    ]


def _events(store: MemoryStore, since: int) -> list[AuditEvent]:
    return store.query_audit()[since:]


def _rows(store: MemoryStore, since: int) -> list[Row]:
    """(action, actor, item_id, related_id) of every row from `since` on, less the sign_in row
    each OIDC bearer request appends."""
    return [
        (e.action, e.actor, e.item_id, e.related_id)
        for e in _events(store, since)
        if e.action != "sign_in"
    ]


def _candidate(store: MemoryStore, item_id: str) -> Item:
    """The stored row, which must still be an unapproved candidate."""
    item = store.get(item_id, INGEST_READER)
    assert item is not None and item.status is Status.CANDIDATE
    assert item.core.approval is None
    return item


# --- the five tools, as the caller ---------------------------------------------------------


def test_http_and_mcp_search_run_as_the_caller(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    platform = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    finance = _seed(store, "Ledger deploys happen on Friday.", FINANCE)
    p1, p2 = _as(issuer, "p1"), _as(issuer, "p2")

    searched = client.post("/v1/search", json={"query": "deploys"}, headers=p1)
    assert searched.status_code == 200, searched.text
    assert list(searched.json()) == ["data"]
    [citation] = searched.json()["data"]
    assert (citation["id"], citation["claim"], citation["scope"]) == (
        platform.core.id,
        "Deploys happen on Tuesday.",
        "team:platform",
    )
    over_mcp = mcp_call(client, "kb_search", {"query": "deploys"}, headers=p1)
    assert _ids(over_mcp["result"]) == [platform.core.id]
    # Asking for a scope the caller cannot read finds nothing, on either transport.
    asked = client.post(
        "/v1/search", json={"query": "deploys", "scope": "team:finance"}, headers=p1
    )
    assert asked.json() == {"data": []}
    finance_args = {"query": "deploys", "scope": "team:finance"}
    assert mcp_call(client, "kb_search", finance_args, headers=p1)["result"] == []

    as_bob = client.post("/v1/search", json={"query": "deploys"}, headers=p2)
    assert _ids(as_bob.json()["data"]) == [finance.core.id]
    over_mcp = mcp_call(client, "kb_search", {"query": "deploys"}, headers=p2)
    assert _ids(over_mcp["result"]) == [finance.core.id]

    # Without a bearer: 401 over HTTP, and /mcp's own 401 fails the MCP call, which the SDK
    # reports as an error response.
    anonymous = client.post("/v1/search", json={"query": "deploys"})
    assert (anonymous.status_code, anonymous.json()) == (401, {"error": "unauthenticated"})
    assert client.post("/mcp", json={}).status_code == 401
    refused = pytest.RaisesExc(MCPError, match="^Server returned an error response$")
    with pytest.RaisesGroup(refused, flatten_subgroups=True):
        mcp_call(client, "kb_search", {"query": "deploys"}, headers={})


def test_a_suspended_bots_mcp_call_is_refused(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    platform = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    text, record = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    bot = bearer(text)
    # The positive control: the bot reads its bound scope over /mcp.
    out = mcp_call(client, "kb_search", {"query": "deploys"}, headers=bot)
    assert _ids(out["result"]) == [platform.core.id]

    persons(store, ALICE_PERSON.replace(teams=[]))  # its owner leaves team:platform
    seen = len(store.query_audit())
    refused = mcp_call(client, "kb_search", {"query": "deploys"}, headers=bot, expect_error=True)
    assert refused == "Error executing tool kb_search: Forbidden"
    token_id = record.token_id
    assert _rows(store, seen) == [("refused_suspended_token", f"token:{token_id}", None, token_id)]


def test_an_mcp_call_on_behalf_of_runs_as_the_person(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    finance = _seed(store, "The ledger closes on Friday.", FINANCE)
    agent, token_id = _agent(client, issuer, "p1")
    # The positive control: on its own, p1's agent reads as p1, who cannot read team:finance.
    assert mcp_call(client, "kb_search", {"query": "ledger"}, headers=agent)["result"] == []

    grant = obo_grant(client, token_id, headers=_as(issuer, "p2"))
    acting = {**agent, OBO_HEADER: grant}
    seen = len(store.query_audit())
    out = mcp_call(client, "kb_search", {"query": "ledger"}, headers=acting)
    assert _ids(out["result"]) == [finance.core.id]
    [audited] = _events(store, seen)
    assert (audited.action, audited.actor, audited.related_id, audited.on_behalf_of) == (
        "on_behalf_of",
        f"token:{token_id}",
        token_id,
        "p2",
    )
    # Its vote is the person's agent's, stamped with the person.
    seen = len(store.query_audit())
    voted = mcp_call(
        client, "kb_feedback", {"item_id": finance.core.id, "value": "helpful"}, headers=acting
    )
    assert (voted["item_id"], voted["status"]) == (finance.core.id, "active")
    [vote] = store.list_votes(finance.core.id)
    assert vote.principal == Principal(id=f"agent:{token_id}", person_id="p2", kind="agent")
    [record_vote] = [e for e in _events(store, seen) if e.action == "record_vote"]
    assert (record_vote.actor, record_vote.on_behalf_of) == (f"token:{token_id}", "p2")

    # A header that is not a grant for this token is refused on /mcp as on every route.
    seen = len(store.query_audit())
    rejected = mcp_call(
        client,
        "kb_search",
        {"query": "ledger"},
        headers={**agent, OBO_HEADER: "not-a-grant"},
        expect_error=True,
    )
    assert rejected == "Error executing tool kb_search: OnBehalfOfRejected"
    assert _rows(store, seen) == [("refused_on_behalf_of", f"token:{token_id}", None, token_id)]


def test_kb_add_queues_in_the_actors_queue_with_the_marker_and_a_bot_adds_for_its_owner(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1, p2 = _as(issuer, "p1"), _as(issuer, "p2")

    added = _add(client, p1, "Deploys happen on Tuesday.")
    [candidate] = store.list_candidates("p1")
    assert candidate.core.id == added and candidate.core.scope == P1_SCOPE
    assert candidate.core.author == Author(
        person_id="p1", display_name="Alice", harvester_id=KB_ADD_HARVESTER_ID
    )
    assert candidate.core.project is None  # the server has no working directory
    assert _queued(client, p1) == [added]
    assert _queued(client, p2) == []

    # A bot adds into its one bound scope, for its owner, under its label.
    text, record = bot_token(
        client, issuer, "sub-p0", scopes=["team:platform"], owner="p1", label="Deploy bot"
    )
    bot = bearer(text)
    by_bot = _add(client, bot, "Rollbacks need a ticket.")
    [bots] = [c for c in store.list_candidates("p1") if c.core.id == by_bot]
    assert bots.core.scope == PLATFORM
    assert bots.core.author == Author(
        person_id="p1", display_name="Deploy bot", harvester_id=KB_ADD_HARVESTER_ID
    )
    assert sorted(_queued(client, p1)) == sorted([added, by_bot])  # the owner reviews it

    # Outside its binding, the bot is refused, audited, and nothing is queued.
    seen = len(store.query_audit())
    body = {"claim": "Ledgers close on Friday.", "source_link": "https://wiki.example.test/l"}
    outside = client.post("/v1/add", json={**body, "scope": "team:finance"}, headers=bot)
    assert (outside.status_code, outside.json()) == (403, {"error": "forbidden_scope"})
    assert _rows(store, seen) == [("refused_add", f"token:{record.token_id}", None, None)]
    # So is a person adding into a scope they cannot read.
    seen = len(store.query_audit())
    unreadable = client.post("/v1/add", json={**body, "scope": "team:finance"}, headers=p1)
    assert (unreadable.status_code, unreadable.json()) == (403, {"error": "forbidden_scope"})
    assert _rows(store, seen) == [("refused_add", "p1", None, None)]

    # A bot bound to several scopes names one; acting for a person who reads none of its
    # bound scopes, it has none to add into.
    several, _ = bot_token(
        client, issuer, "sub-p0", scopes=["team:platform", "org:acme"], owner="p1"
    )
    unnamed = client.post("/v1/add", json=body, headers=bearer(several))
    assert (unnamed.status_code, unnamed.json()) == (
        400,
        {"error": "ValueError", "detail": "scope is required for a bot bound to several scopes"},
    )
    named = _add(client, bearer(several), "Ledgers close on Friday.", scope="org:acme")
    [org] = [c for c in store.list_candidates("p1") if c.core.id == named]
    assert org.core.scope == ACME
    grant = obo_grant(client, record.token_id, headers=p2)
    seen = len(store.query_audit())
    for_bob = client.post("/v1/add", json=body, headers={**bot, OBO_HEADER: grant})
    assert (for_bob.status_code, for_bob.json()) == (403, {"error": "forbidden_scope"})
    refused = [row for row in _rows(store, seen) if row[0] != "on_behalf_of"]
    assert refused == [("refused_add", f"token:{record.token_id}", None, None)]
    assert len(store.list_candidates("p1")) == 3
    assert store.list_candidates("p2") == []


def test_kb_add_refuses_text_holding_nul_on_both_transports(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    """Postgres TEXT and JSONB refuse U+0000, which SQLite stores: both transports refuse it
    as a bad argument before anything reaches the store."""
    persons(store)
    p1 = _as(issuer, "p1")
    body = {"claim": "Deploys happen on Tuesday.", "source_link": "https://wiki.example.test/d"}
    for field in ("claim", "source_link", "project", "scope"):
        nul = {**body, field: "person:p1\x00" if field == "scope" else "Deploys\x00 on Tuesday"}
        seen = len(store.query_audit())
        refused = client.post("/v1/add", json=nul, headers=p1)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": "kb_add text must not contain U+0000"},
        ), field
        error = mcp_call(client, "kb_add", nul, headers=p1, expect_error=True)
        assert error == "Error executing tool kb_add: kb_add text must not contain U+0000", field
        assert _rows(store, seen) == [], field
    assert store.list_candidates("p1") == []
    # The positive control: without it, each transport queues the claim.
    over_http = _add(client, p1, "Deploys happen on Tuesday.")
    over_mcp = mcp_call(client, "kb_add", {**body, "claim": "Rollbacks need a ticket."}, headers=p1)
    assert over_mcp["outcome"] == "queued"
    queued = sorted(c.core.id for c in store.list_candidates("p1"))
    assert queued == sorted([over_http, over_mcp["id"]])


def _nul_calls(item_id: str) -> list[tuple[str, str, dict[str, Any]]]:
    """(route, tool, arguments) of a search query, a question and a vote's note, each holding
    U+0000, which Postgres TEXT refuses."""
    return [
        ("/v1/search", "kb_search", {"query": "deploys\x00"}),
        ("/v1/answer", "kb_answer", {"question": "When do deploys\x00 run?"}),
        ("/v1/feedback", "kb_feedback", {"item_id": item_id, "value": "wrong", "note": "old\x00"}),
    ]


def test_search_answer_and_feedback_refuse_text_holding_nul_over_http(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1 = _as(issuer, "p1")
    item = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    for route, tool, args in _nul_calls(item.core.id):
        seen = len(store.query_audit())
        refused = client.post(route, json=args, headers=p1)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": f"{tool} text must not contain U+0000"},
        ), tool
        assert _rows(store, seen) == [], tool
    assert store.list_votes(item.core.id) == []
    # The positive control: without it, the query finds the item and the note is stored.
    found = client.post("/v1/search", json={"query": "deploys"}, headers=p1)
    assert _ids(found.json()["data"]) == [item.core.id]
    asked = client.post("/v1/answer", json={"question": "When do deploys run?"}, headers=p1)
    assert asked.status_code == 200, asked.text
    vote = {"item_id": item.core.id, "value": "wrong", "note": "old"}
    assert client.post("/v1/feedback", json=vote, headers=p1).status_code == 200
    [stored] = store.list_votes(item.core.id)
    assert stored.note == "old"


def test_search_answer_and_feedback_refuse_text_holding_nul_over_mcp(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1 = _as(issuer, "p1")
    item = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    for _, tool, args in _nul_calls(item.core.id):
        seen = len(store.query_audit())
        error = mcp_call(client, tool, args, headers=p1, expect_error=True)
        assert error == f"Error executing tool {tool}: {tool} text must not contain U+0000", tool
        assert _rows(store, seen) == [], tool
    assert store.list_votes(item.core.id) == []
    # The positive control: without it, the query finds the item and the note is stored.
    found = mcp_call(client, "kb_search", {"query": "deploys"}, headers=p1)
    assert _ids(found["result"]) == [item.core.id]
    answered = mcp_call(client, "kb_answer", {"question": "When do deploys run?"}, headers=p1)
    assert isinstance(answered, dict)
    vote = {"item_id": item.core.id, "value": "wrong", "note": "old"}
    mcp_call(client, "kb_feedback", vote, headers=p1)
    [stored] = store.list_votes(item.core.id)
    assert stored.note == "old"


def test_feedback_over_mcp_votes_as_an_agent_and_over_http_as_a_human(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    voters = ("p1", "p2", "p3")
    item = _seed(store, "Deploys happen on Tuesday.", ACME)
    wrong = {"item_id": item.core.id, "value": "wrong"}

    # Three agent tokens' wrong votes move trust but contest nothing.
    for pid in voters:
        agent, _ = _agent(client, issuer, pid)
        vote = client.post("/v1/feedback", json=wrong, headers=agent)
        assert vote.status_code == 200, vote.text
        assert (vote.json()["data"]["status"], vote.json()["data"]["contested"]) == (
            "active",
            False,
        )
    # Three humans' votes over HTTP contest it.
    for pid in voters:
        vote = client.post("/v1/feedback", json=wrong, headers=_as(issuer, pid))
        assert vote.status_code == 200, vote.text
    assert list(vote.json()) == ["data"]
    assert (vote.json()["data"]["status"], vote.json()["data"]["contested"]) == ("contested", True)
    contested = store.get(item.core.id, INGEST_READER)
    assert contested is not None and contested.status is Status.CONTESTED

    # Over /mcp the same three people's own OIDC bearers vote as their agents.
    second = _seed(store, "Rollbacks need a ticket.", ACME)
    for pid in voters:
        out = mcp_call(
            client,
            "kb_feedback",
            {"item_id": second.core.id, "value": "wrong"},
            headers=_as(issuer, pid),
        )
        assert (out["item_id"], out["status"], out["contested"]) == (
            second.core.id,
            "active",
            False,
        )
    kept = store.get(second.core.id, INGEST_READER)
    assert kept is not None and kept.status is Status.ACTIVE
    votes = sorted(store.list_votes(second.core.id), key=lambda vote: vote.principal.id)
    assert [vote.principal for vote in votes] == [
        Principal(id=f"agent:{pid}", person_id=pid, kind="agent") for pid in voters
    ]

    # An unreadable id and an absent one answer alike on each transport; only the one that
    # exists is audited.
    finance = _seed(store, "The ledger closes on Friday.", FINANCE)
    absent = new_item_id()
    p1 = _as(issuer, "p1")
    seen = len(store.query_audit())
    for item_id in (finance.core.id, absent):
        http = client.post("/v1/feedback", json={"item_id": item_id, "value": "wrong"}, headers=p1)
        assert (http.status_code, http.json()) == (404, {"error": "not found"})
    texts = [
        mcp_call(
            client,
            "kb_feedback",
            {"item_id": item_id, "value": "wrong"},
            headers=p1,
            expect_error=True,
        )
        for item_id in (finance.core.id, absent)
    ]
    assert texts == ["Error executing tool kb_feedback: not found"] * 2
    assert _rows(store, seen) == [("refused_feedback", "p1", finance.core.id, None)] * 2
    assert store.list_votes(finance.core.id) == []


def test_on_behalf_of_votes_carry_the_person_in_the_audit_row(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore, kb_dir: Path
) -> None:
    persons(store)
    finance = _seed(store, "The ledger closes on Friday.", FINANCE)
    agent, token_id = _agent(client, issuer, "p1")
    helpful = {"item_id": finance.core.id, "value": "helpful"}
    # The positive control: without the grant, p1's agent cannot read the item.
    alone = client.post("/v1/feedback", json=helpful, headers=agent)
    assert (alone.status_code, alone.json()) == (404, {"error": "not found"})
    grant = obo_grant(client, token_id, headers=_as(issuer, "p2"))

    # An open team:platform dispute with no owner, over two items on "deploy" that Alice
    # wrote; the owners file, rewritten now, names Carol (p3) for the topic.
    members = [
        _seed(store, f"Deploys run at {hour}.", PLATFORM, topics=["deploy"]) for hour in (9, 5)
    ]
    dispute = make_dispute([member.core.id for member in members], owner=None)
    store.open_dispute(dispute, actor="test")
    owners = kb_dir / "owners.toml"
    owners.write_text('[[owners]]\ntopic = "deploy"\nexperts = ["p3"]\n')
    later = 1_900_000_000 * 10**9
    os.utime(owners, ns=(later, later))

    seen = len(store.query_audit())
    vote = client.post("/v1/feedback", json=helpful, headers={**agent, OBO_HEADER: grant})
    assert vote.status_code == 200, vote.text
    events = _events(store, seen)
    [recorded] = [e for e in events if e.action == "record_vote"]
    assert (recorded.actor, recorded.item_id, recorded.on_behalf_of) == (
        f"token:{token_id}",
        finance.core.id,
        "p2",
    )
    [vote_row] = store.list_votes(finance.core.id)
    assert vote_row.principal == Principal(id=f"agent:{token_id}", person_id="p2", kind="agent")
    # The request rerouted the dispute before its acting block: no reroute row is stamped.
    rerouted = store.get_dispute(dispute.id)
    assert rerouted is not None and rerouted.owner == "p3"
    reroute = [e for e in events if e.actor == "server"]
    assert "update_dispute" in [e.action for e in reroute]
    assert [e.on_behalf_of for e in reroute] == [None] * len(reroute)


def test_answer_and_brief_over_http_are_data_envelopes(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1 = _as(issuer, "p1")
    platform = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    answered = client.post("/v1/answer", json={"question": "When do deploys happen?"}, headers=p1)
    assert answered.status_code == 200, answered.text
    assert list(answered.json()) == ["data"]
    answer = answered.json()["data"]
    assert answer["status"] == "answered" and _ids(answer["citations"]) == [platform.core.id]

    # p1's own brief of person:p1 lists the decision seeded there (as of the server's clock).
    decision = _seed(store, "We deploy with Argo.", P1_SCOPE, kind=Kind.DECISION)
    own = client.post("/v1/brief", json={"scope": "person:p1"}, headers=p1)
    assert own.status_code == 200, own.text
    assert _ids(own.json()["data"]["decisions"]) == [decision.core.id]
    # A bot never reads a person scope: asked for one, its brief is empty, not an error.
    text, _ = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    brief = client.post("/v1/brief", json={"scope": "person:p1"}, headers=bearer(text))
    assert (brief.status_code, brief.json()) == (
        200,
        {"data": {"decisions": [], "open_questions": [], "disputes": []}},
    )


def test_request_bodies_are_validated_without_echoing_them(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1 = _as(issuer, "p1")
    refused = client.post("/v1/search", json={"query": 5, "k": 0}, headers=p1)
    assert (refused.status_code, refused.json()) == (400, {"error": "ValidationError"})
    assert "query" not in refused.text
    # Every serving and review POST reads its body through the one JSON body reader.
    routes = ["search", "answer", "brief", "add", "feedback", "review/accept", "review/reject"]
    for route in routes:
        unknown = client.post(f"/v1/{route}", json={"zebra-field": "zebra"}, headers=p1)
        assert (unknown.status_code, unknown.json()) == (400, {"error": "ValidationError"}), route
        assert "zebra" not in unknown.text, route
        text = client.post(
            f"/v1/{route}", content="{}", headers={**p1, "Content-Type": "text/plain"}
        )
        assert (text.status_code, text.json()) == (415, {"error": "content_type"}), route


# --- review of the kb_add queue --------------------------------------------------------------


def test_review_accept_over_http_writes_the_kb_add_candidate_by_its_approval(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1, p2 = _as(issuer, "p1"), _as(issuer, "p2")
    first = _add(client, p1, "Deploys happen on Tuesday.")
    second = _add(client, p1, "Rollbacks need a ticket.")

    # Another person's target is one they have no candidate for: not found, nothing written.
    foreign = client.post("/v1/review/accept", json={"targets": [first]}, headers=p2)
    assert (foreign.status_code, foreign.json()) == (
        200,
        {"data": {"written": [], "skipped_flagged": [], "not_found": [first], "stopped": None}},
    )
    rejected = client.post("/v1/review/reject", json={"item_ids": [first]}, headers=p2)
    assert (rejected.status_code, rejected.json()) == (200, {"data": []})
    _candidate(store, first)

    accepted = client.post("/v1/review/accept", json={"targets": [first]}, headers=p1)
    assert accepted.status_code == 200, accepted.text
    report = accepted.json()["data"]
    assert [(w["id"], w["outcome"]) for w in report["written"]] == [(first, "written")]
    assert report["not_found"] == [] and report["stopped"] is None
    written = store.get(first, INGEST_READER)
    assert written is not None and written.status is Status.ACTIVE
    assert written.signature is None  # verified by its approval, never signed
    assert written.core.approval is not None and written.core.approval.approver == "p1"
    discarded = client.post("/v1/review/reject", json={"item_ids": [second]}, headers=p1)
    assert discarded.json() == {"data": [second]}
    assert store.get(second, INGEST_READER) is None
    assert _queued(client, p1) == []

    # A candidate the operator's CLI harvested onto the team store is the CLI's to review:
    # never listed here, never approved, written or discarded through the server.
    harvested = make_item(Status.CANDIDATE, claim="Hotfixes skip review.", scope=P1_SCOPE)
    store.put_candidate(harvested)
    harvested_id = harvested.core.id
    assert [c.core.id for c in store.list_candidates("p1")] == [harvested_id]
    seen = len(store.query_audit())
    assert _queued(client, p1) == []
    untouched = client.post("/v1/review/accept", json={"targets": [harvested_id]}, headers=p1)
    assert untouched.json()["data"]["not_found"] == [harvested_id]
    assert untouched.json()["data"]["written"] == []
    skipped = client.post("/v1/review/reject", json={"item_ids": [harvested_id]}, headers=p1)
    assert skipped.json() == {"data": []}
    _candidate(store, harvested_id)
    assert _rows(store, seen) == []  # no approve, reject_ or discard_candidate row


def test_review_lists_only_kb_add_candidates_whose_scope_the_reviewer_reads_now(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1 = _as(issuer, "p1")
    own = _add(client, p1, "Deploys happen on Tuesday.")
    team = _add(client, p1, "Rollbacks need a ticket.", scope="team:platform")
    assert sorted(_queued(client, p1)) == sorted([own, team])

    persons(store, ALICE_PERSON.replace(teams=[]))  # an admin takes Alice off team:platform
    assert _queued(client, p1) == [own]
    accepted = client.post("/v1/review/accept", json={"targets": [team]}, headers=p1)
    assert accepted.json()["data"]["not_found"] == [team]
    rejected = client.post("/v1/review/reject", json={"item_ids": [team]}, headers=p1)
    assert rejected.json() == {"data": []}
    _candidate(store, team)


def test_an_agent_cannot_approve_its_own_kb_add(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    persons(store)
    p1 = _as(issuer, "p1")
    agent, token_id = _agent(client, issuer, "p1")
    candidate = _add(client, agent, "Deploys happen on Tuesday.")
    [queued] = store.list_candidates("p1")  # waits in the queue of the person it is bound to
    assert queued.core.id == candidate and queued.core.author.display_name == "Alice"

    seen = len(store.query_audit())
    listed = client.get("/v1/review", headers=agent)
    assert (listed.status_code, listed.json()) == (403, {"error": "humans_only"})
    accept = {"targets": [candidate]}
    accepted = client.post("/v1/review/accept", json=accept, headers=agent)
    assert (accepted.status_code, accepted.json()) == (403, {"error": "humans_only"})
    reject = {"item_ids": [candidate]}
    rejected = client.post("/v1/review/reject", json=reject, headers=agent)
    assert (rejected.status_code, rejected.json()) == (403, {"error": "humans_only"})
    actor = f"token:{token_id}"
    assert _rows(store, seen) == [
        ("refused_review_list", actor, None, None),
        ("refused_review_accept", actor, None, None),
        ("refused_review_reject", actor, None, None),
    ]

    # Nor may an agent of p2 acting for p1, or a bot.
    other, other_id = _agent(client, issuer, "p2")
    acting = {**other, OBO_HEADER: obo_grant(client, other_id, headers=p1)}
    seen = len(store.query_audit())
    listed = client.get("/v1/review", headers=acting)
    assert (listed.status_code, listed.json()) == (403, {"error": "humans_only"})
    accepted = client.post("/v1/review/accept", json=accept, headers=acting)
    assert (accepted.status_code, accepted.json()) == (403, {"error": "humans_only"})
    refusals = [e for e in _events(store, seen) if e.action.startswith("refused_")]
    assert [(e.action, e.actor, e.on_behalf_of) for e in refusals] == [
        ("refused_review_list", f"token:{other_id}", "p1"),
        ("refused_review_accept", f"token:{other_id}", "p1"),
    ]
    text, _ = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    by_bot = client.get("/v1/review", headers=bearer(text))
    assert (by_bot.status_code, by_bot.json()) == (403, {"error": "humans_only"})
    _candidate(store, candidate)

    # The person, in person, accepts it.
    approved = client.post("/v1/review/accept", json=accept, headers=p1)
    assert [w["outcome"] for w in approved.json()["data"]["written"]] == ["written"]
    written = store.get(candidate, INGEST_READER)
    assert written is not None and written.status is Status.ACTIVE


# --- one event loop -------------------------------------------------------------------------


def test_concurrent_requests_never_share_an_on_behalf_of_stamp(
    client: TestClient, issuer: FakeIssuer, store: MemoryStore
) -> None:
    """Request A suspends while reading its body, on the event loop every request shares,
    until request B has been answered: A's on-behalf-of stamp must not reach B's rows."""
    persons(store)
    finance = _seed(store, "The ledger closes on Friday.", FINANCE)
    platform = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    agent, token_id = _agent(client, issuer, "p1")
    acting = {
        **agent,
        OBO_HEADER: obo_grant(client, token_id, headers=_as(issuer, "p2")),
        "Content-Type": "application/json",
    }
    p3 = _as(issuer, "p3")
    portal = client.portal
    assert portal is not None
    seen = len(store.query_audit())

    async def both() -> dict[str, int]:
        statuses: dict[str, int] = {}
        answered = anyio.Event()

        async def body() -> AsyncIterator[bytes]:
            yield f'{{"item_id": "{finance.core.id}", '.encode()
            await anyio.sleep(0)
            await answered.wait()
            yield b'"value": "wrong"}'

        transport = httpx2.ASGITransport(app=client.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as http:

            async def a() -> None:
                response = await http.post("/v1/feedback", content=body(), headers=acting)
                statuses["a"] = response.status_code

            async def b() -> None:
                try:
                    response = await http.post(
                        "/v1/feedback",
                        json={"item_id": platform.core.id, "value": "helpful"},
                        headers=p3,
                    )
                    statuses["b"] = response.status_code
                finally:
                    answered.set()

            with anyio.fail_after(10):
                async with anyio.create_task_group() as group:
                    group.start_soon(a)
                    await anyio.sleep(0)
                    group.start_soon(b)
        return statuses

    assert portal.call(both) == {"a": 200, "b": 200}
    events = _events(store, seen)
    [a_vote] = [e for e in events if e.action == "record_vote" and e.item_id == finance.core.id]
    assert (a_vote.actor, a_vote.on_behalf_of) == (f"token:{token_id}", "p2")
    [b_vote] = [e for e in events if e.action == "record_vote" and e.item_id == platform.core.id]
    [b_sign_in] = [e for e in events if e.action == "sign_in"]
    assert (b_vote.actor, b_vote.on_behalf_of) == ("p3", None)
    assert (b_sign_in.related_id, b_sign_in.on_behalf_of) == ("p3", None)
    # B was answered before A finished reading its body.
    assert events.index(b_vote) < events.index(a_vote)
