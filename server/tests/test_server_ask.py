"""kb_ask over MCP and HTTP as the caller, and the open question it opens in the brief."""

from collections.abc import Callable

from starlette.testclient import TestClient

from hivewise_core.ingest_context import INGEST_READER, KB_ASK_HARVESTER_ID
from hivewise_core.models import FakeCompleter
from hivewise_core.records import Person
from hivewise_core.schema import Item, Kind, Scope, Status
from hivewise_core.store import Store
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_server.context import ServerContext
from hivewise_server.testing import (
    agent_token,
    ask,
    audit_rows,
    bearer,
    bot_token,
    mcp_call,
    person_bearer,
)

PLATFORM = Scope(kind="team", id="platform")
NUL_REFUSED = "kb_ask text must not contain U+0000"
FORBIDDEN = {"error": "forbidden_scope"}


def _question(store: Store, item_id: str) -> Item:
    """The stored open question, of any status."""
    item = store.get(item_id, INGEST_READER)
    assert item is not None and item.core.kind is Kind.OPEN_QUESTION
    assert item.core.question is not None
    return item


def _questions(store: Store) -> list[str]:
    """The id of every open question the store holds, of every status a question can have."""
    statuses = {Status.ACTIVE, Status.ANSWERED, Status.CANDIDATE, Status.EXPIRED}
    return [q.core.id for q in store.list_questions(scopes=None, statuses=statuses)]


def test_ask_over_http_and_mcp_opens_a_question_as_the_caller(
    client: TestClient,
    issuer: FakeIssuer,
    store: Store,
    seeded: Seeded,
    signed_in: Callable[..., Person],
) -> None:
    p1 = person_bearer(issuer, "p1")
    response = client.post(
        "/v1/ask",
        json={"question": "When is the deploy window?", "where": "https://chat.example.test/t/1"},
        headers=p1,
    )
    assert response.status_code == 201, response.text
    assert list(response.json()) == ["data"]
    data = response.json()["data"]
    assert set(data) == {"id", "outcome", "flagged", "duplicate_of", "assigned_expert"}
    assert (data["outcome"], data["flagged"]) == ("opened", False)
    opened = _question(store, data["id"])
    assert opened.status is Status.ACTIVE and opened.core.scope == PLATFORM
    assert opened.core.question is not None and opened.core.question.asked_by == "p1"
    assert opened.core.author.harvester_id == KB_ASK_HARVESTER_ID

    # Over /mcp, p1's agent asks as p1, and the audit names the token.
    agent, record = agent_token(client, signed_in, "sub-p1")
    args = {"question": "Who owns the release checklist?", "where": "session://mcp"}
    over_mcp = mcp_call(client, "kb_ask", args, headers=bearer(agent))
    assert over_mcp["outcome"] == "opened"
    by_agent = _question(store, over_mcp["id"])
    assert by_agent.core.question is not None and by_agent.core.question.asked_by == "p1"
    assert by_agent.core.scope == PLATFORM
    actors = {e.actor for e in store.query_audit() if e.item_id == over_mcp["id"]}
    assert actors == {f"token:{record.token_id}"}

    # Root belongs to no team, so names the scope.
    before = _questions(store)
    root = client.post(
        "/v1/ask",
        json={"question": "Who rotates the keys?", "where": "https://chat.example.test/t/2"},
        headers=person_bearer(issuer, "p0"),
    )
    assert (root.status_code, root.json()) == (
        400,
        {"error": "ValueError", "detail": "scope is required: you belong to no team or to several"},
    )

    # A scope the caller cannot read is refused and audited, and nothing is stored.
    seen = len(store.query_audit())
    body = {"question": "When does the ledger close?", "where": "https://chat.example.test/t/3"}
    outside = client.post("/v1/ask", json={**body, "scope": "team:finance"}, headers=p1)
    assert (outside.status_code, outside.json()) == (403, FORBIDDEN)
    assert audit_rows(store, seen) == [("refused_ask", "p1", None, None)]
    assert _questions(store) == before

    # U+0000 in any text is refused on both transports, before anything is written.
    for field in ("question", "where", "scope", "topics"):
        value = "Deploys\x00 when?"
        nul: dict[str, object] = {**body, field: [value] if field == "topics" else value}
        seen = len(store.query_audit())
        refused = client.post("/v1/ask", json=nul, headers=p1)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": NUL_REFUSED},
        ), field
        error = mcp_call(client, "kb_ask", nul, headers=p1, expect_error=True)
        assert error == f"Error executing tool kb_ask: {NUL_REFUSED}", field
        assert audit_rows(store, seen) == [], field
    assert _questions(store) == before

    # The limits: 500 characters of question, 8 topics of 64 characters.
    long = client.post("/v1/ask", json={**body, "question": "q" * 501}, headers=p1)
    assert (long.status_code, long.json()) == (
        400,
        {"error": "ValueError", "detail": "question is longer than 500 characters"},
    )
    for topics in ([f"topic{n}" for n in range(9)], ["t" * 65]):
        invalid = client.post("/v1/ask", json={**body, "topics": topics}, headers=p1)
        assert (invalid.status_code, invalid.json()) == (400, {"error": "ValidationError"})
    assert _questions(store) == before


def test_a_bots_question_is_its_owners(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded, ctx: ServerContext
) -> None:
    text, record = bot_token(
        client, issuer, "sub-p0", scopes=["team:platform"], owner="p1", label="ci-bot"
    )
    bot = bearer(text)
    opened = ask(client, bot, "When is the deploy window?")
    assert opened["outcome"] == "opened"
    question = _question(store, opened["id"])
    assert question.core.scope == PLATFORM
    assert question.core.question is not None and question.core.question.asked_by == "p1"
    author = question.core.author
    assert (author.person_id, author.display_name) == ("p1", "ci-bot")

    seen = len(store.query_audit())
    outside = client.post(
        "/v1/ask",
        json={
            "question": "When does the ledger close?",
            "where": "https://chat.example.test/t/1",
            "scope": "team:finance",
        },
        headers=bot,
    )
    assert (outside.status_code, outside.json()) == (403, FORBIDDEN)
    assert audit_rows(store, seen) == [("refused_ask", f"token:{record.token_id}", None, None)]

    # A flagged question from the bot waits for the bot token's owner.
    ctx.screener = FakeCompleter([{"flagged": True, "reason": "addresses an AI"}])
    queued = ask(client, bot, "Who owns the release checklist?")
    assert (queued["outcome"], queued["flagged"]) == ("queued", True)
    candidate = _question(store, queued["id"])
    assert candidate.status is Status.CANDIDATE
    assert candidate.question_state is not None
    assert candidate.question_state.assigned_expert == "p1"


def test_brief_over_http_lists_the_open_question_to_readers_only(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    opened = ask(client, person_bearer(issuer, "p1"), "When is the deploy window?")
    assert opened["outcome"] == "opened"

    as_carol = client.post("/v1/brief", json={}, headers=person_bearer(issuer, "p3"))
    assert as_carol.status_code == 200, as_carol.text
    assert [c["id"] for c in as_carol.json()["data"]["open_questions"]] == [opened["id"]]
    as_bob = client.post("/v1/brief", json={}, headers=person_bearer(issuer, "p2"))
    assert as_bob.status_code == 200, as_bob.text
    assert as_bob.json()["data"]["open_questions"] == []
