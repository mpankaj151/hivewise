"""Disputes, rulings and confirmation over HTTP: GET /v1/disputes, POST
/v1/disputes/{dispute_id}/rule and POST /v1/items/{item_id}/confirm, and `kb disputes`,
`kb rule` and `kb confirm` from a member install in remote mode, on both stores.

Every session and key here is synthetic, and every check of a planted secret against text is
a bare boolean computed first, so no failure message prints it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from hivewise_core import serving
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.owners import route
from hivewise_core.records import Dispute, Person
from hivewise_core.schema import Item, Scope, Status
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import CAROL, Seeded
from hivewise_core.wire import DisputeMember, DisputeView
from hivewise_harvester.cli.team_cmd import _member_line
from hivewise_server.app import build_app
from hivewise_server.context import ServerContext
from hivewise_server.testing import (
    MemberKb,
    Recorded,
    Recording,
    UnclosedClient,
    agent_token,
    audit_rows,
    bearer,
    bot_token,
    cli_login,
    contested,
    member_directory,
    person_bearer,
    persons,
)

PLATFORM = Scope(kind="team", id="platform")
# A third platform reader, so three people's wrong votes can contest a platform item.
ERIN = Person(person_id="p5", display_name="Erin", teams=["platform"], org="acme")
# A well-formed id no row or dispute has.
ABSENT = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
# A synthetic AKIA-shaped key, which redaction masks as [REDACTED:aws-key].
PLANTED = "AKIASYNTHETIC0000007"
MASKED = "[REDACTED:aws-key]"
NOT_FOUND = {"error": "not found"}
HUMANS_ONLY = {"error": "humans_only"}
ONE_OUTCOME = {"error": "ValueError", "detail": "give exactly one of keep, replace or contexts"}


@pytest.fixture
def recorded() -> Recorded:
    """Every request the app has seen and every request body it has read, in order."""
    return Recorded()


@pytest.fixture
def app(ctx: ServerContext, recorded: Recorded) -> Starlette:
    """The server's app, recording what it sees into `recorded`."""
    built = build_app(ctx)
    built.add_middleware(Recording, recorded=recorded)
    return built


def _stored(store: Store, item_id: str) -> Item:
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    return item


def _member(store: Store, item_id: str) -> DisputeMember:
    """A dispute member as GET /v1/disputes shows it to a reader of its scope."""
    item = _stored(store, item_id)
    return DisputeMember(
        id=item_id,
        citation=serving._citation(item),
        valid_from_explicit=item.core.valid_from_explicit,
    )


def _view(store: Store, seeded: Seeded, team: str, *members: DisputeMember) -> dict[str, object]:
    dispute = _stored_dispute(store, seeded.disputes[team].id)
    view = DisputeView(
        id=dispute.id, scope=dispute.scope, owner=dispute.owner, members=list(members)
    )
    return view.model_dump(mode="json")


def _stored_dispute(store: Store, dispute_id: str) -> Dispute:
    dispute = store.get_dispute(dispute_id)
    assert dispute is not None
    return dispute


def _rule_path(dispute_id: str) -> str:
    return f"/v1/disputes/{dispute_id}/rule"


def _confirm_path(item_id: str) -> str:
    return f"/v1/items/{item_id}/confirm"


def _owner_of(ctx: ServerContext, store: Store, item: Item) -> str | None:
    """The topic owner `route` finds for the item now, as confirm asks it."""
    scope = str(item.core.scope)
    return route(
        topics=item.core.topics,
        scope=scope,
        item_scopes=[scope],
        owners=ctx.owners(),
        graph=ctx.graph(),
        store=store,
    ).owner


def test_disputes_lists_only_readable_disputes_for_any_caller(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer
) -> None:
    platform, finance = seeded.disputes["platform"], seeded.disputes["finance"]
    bot, _ = bot_token(client, issuer, "sub-p0", scopes=[str(PLATFORM)], owner="p1")
    # Bob's second item loses its row through store.forget, which leaves the dispute naming it.
    gone = seeded.members["finance"][1].core.id
    store.forget(gone, actor="test")
    # No owner is stored while alice reads team:platform, so any reroute would write one.
    store.update_dispute(platform.id, owner="clear", actor="test")
    since = len(store.query_audit())

    as_alice = client.get("/v1/disputes", headers=person_bearer(issuer, "p1"))
    assert as_alice.status_code == 200, as_alice.text
    platform_view = _view(
        store, seeded, "platform", *(_member(store, m.core.id) for m in seeded.members["platform"])
    )
    assert as_alice.json() == {"data": [platform_view]}
    assert platform_view["owner"] is None

    as_bob = client.get("/v1/disputes", headers=person_bearer(issuer, "p2"))
    assert as_bob.status_code == 200, as_bob.text
    kept = seeded.members["finance"][0].core.id
    assert as_bob.json() == {
        "data": [
            _view(
                store,
                seeded,
                "finance",
                _member(store, kept),
                DisputeMember(id=gone, citation=None),
            )
        ]
    }
    assert as_bob.json()["data"][0]["id"] == finance.id

    # A bot bound to team:platform reads only that scope's dispute.
    as_bot = client.get("/v1/disputes", headers=bearer(bot))
    assert as_bot.status_code == 200, as_bot.text
    assert as_bot.json() == {"data": [platform_view]}

    # Dave reads no team: no dispute.
    as_dave = client.get("/v1/disputes", headers=person_bearer(issuer, "p4"))
    assert as_dave.status_code == 200, as_dave.text
    assert as_dave.json() == {"data": []}

    # The listing rerouted nothing and wrote nothing.
    assert _stored_dispute(store, platform.id).owner is None
    assert audit_rows(store, since) == []


def test_the_owner_rules_over_http_and_others_get_not_found(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
) -> None:
    dispute = seeded.disputes["platform"]
    first, second = (m.core.id for m in seeded.members["platform"])
    alice = person_bearer(issuer, "p1")
    agent, record = agent_token(client, signed_in, "sub-p1")
    token_actor = f"token:{record.token_id}"

    # Carol reads team:platform but does not own the dispute: answered as an absent one.
    since = len(store.query_audit())
    refused = client.post(
        _rule_path(dispute.id), json={"keep": first}, headers=person_bearer(issuer, "p3")
    )
    assert (refused.status_code, refused.json()) == (404, NOT_FOUND)
    assert audit_rows(store, since) == [
        ("refused_rule", "p3", first, None),
        ("refused_rule", "p3", second, None),
    ]

    # The owner's own agent is not the owner in person.
    since = len(store.query_audit())
    as_agent = client.post(_rule_path(dispute.id), json={"keep": first}, headers=bearer(agent))
    assert (as_agent.status_code, as_agent.json()) == (403, HUMANS_ONLY)
    assert audit_rows(store, since) == [("refused_rule", token_actor, None, dispute.id)]

    # Exactly one outcome.
    for body in ({"keep": first, "replace": "Deploys happen on Monday."}, {}):
        both = client.post(_rule_path(dispute.id), json=body, headers=alice)
        assert (both.status_code, both.json()) == (400, ONE_OUTCOME)

    # A replacement claim forgotten for everyone is blocked, with nothing written.
    claim = "Platform deploys happen on Wednesday."
    copy = make_item(claim=claim, scope=PLATFORM, author=CAROL)
    store.insert([copy], actor="test")
    store.forget(copy.core.id, actor="test", everyone=True)
    since = len(store.query_audit())
    blocked = client.post(_rule_path(dispute.id), json={"replace": claim}, headers=alice)
    assert blocked.status_code == 400
    assert blocked.json()["error"] == "RulingBlocked"
    assert "tombstone" in blocked.json()["detail"]
    assert audit_rows(store, since) == [
        ("reject_tombstone", "p1", first, None),
        ("reject_tombstone", "p1", second, None),
    ]
    assert _stored_dispute(store, dispute.id) == dispute

    # The owner keeps one member: both are superseded and the dispute closes with the ruling.
    ruled = client.post(_rule_path(dispute.id), json={"keep": first}, headers=alice)
    assert ruled.status_code == 200, ruled.text
    result = ruled.json()["data"]
    assert result["dispute_id"] == dispute.id
    assert (result["outcome"], result["superseded"]) == ("keep", [first, second])
    ruling = _stored(store, result["ruling_id"])
    assert (ruling.core.claim, ruling.status) == (
        seeded.members["platform"][0].core.claim,
        Status.ACTIVE,
    )
    for member_id in (first, second):
        assert _stored(store, member_id).status is Status.SUPERSEDED
    closed = _stored_dispute(store, dispute.id)
    assert closed.closed_at is not None and closed.ruling_id == result["ruling_id"]

    # A path id that is no id, and one no dispute has, answer alike, before any store call.
    since = len(store.query_audit())
    for target in ("not-a-dispute", ABSENT, dispute.id):  # the last one is closed now
        missing = client.post(_rule_path(target), json={"keep": first}, headers=alice)
        assert (missing.status_code, missing.json()) == (404, NOT_FOUND), target
    assert audit_rows(store, since) == []

    # A non-human is refused first, whatever the id or the body.
    since = len(store.query_audit())
    malformed = client.post(
        _rule_path("not-a-dispute"), json={"keep": first}, headers=bearer(agent)
    )
    assert (malformed.status_code, malformed.json()) == (403, HUMANS_ONLY)
    bogus = client.post(_rule_path(dispute.id), json={"bogus": 1}, headers=bearer(agent))
    assert (bogus.status_code, bogus.json()) == (403, HUMANS_ONLY)
    assert audit_rows(store, since) == [
        ("refused_rule", token_actor, None, None),
        ("refused_rule", token_actor, None, dispute.id),
    ]


def test_confirm_over_http_is_the_topic_owners(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    ctx: ServerContext,
    clock: FakeClock,
) -> None:
    persons(store, ERIN)
    item = make_item(claim="Platform builds take ten minutes.", scope=PLATFORM, author=ALICE)
    store.insert([item], actor="test")
    voted = contested(store, item.core.id, ["p1", "p3", "p5"], now=clock)
    assert voted.status is Status.CONTESTED
    owner = _owner_of(ctx, store, voted)
    assert owner is not None
    [other] = sorted({"p1", "p3"} - {owner})
    agent, record = agent_token(client, signed_in, f"sub-{owner}")

    # Another platform reader, bob who reads another team, and the owner's agent are refused
    # while the item is still contested, so no refusal learns its status.
    since = len(store.query_audit())
    for reader in (other, "p2"):
        refused = client.post(
            _confirm_path(item.core.id), json={}, headers=person_bearer(issuer, reader)
        )
        assert (refused.status_code, refused.json()) == (404, NOT_FOUND), reader
    as_agent = client.post(_confirm_path(item.core.id), json={}, headers=bearer(agent))
    assert (as_agent.status_code, as_agent.json()) == (403, HUMANS_ONLY)
    assert audit_rows(store, since) == [
        ("refused_confirm", other, item.core.id, None),
        ("refused_confirm", "p2", item.core.id, None),
        ("refused_confirm", f"token:{record.token_id}", None, item.core.id),
    ]
    assert _stored(store, item.core.id).status is Status.CONTESTED

    # The routed owner confirms it: active again, its votes reset.
    confirmed = client.post(
        _confirm_path(item.core.id), json={}, headers=person_bearer(issuer, owner)
    )
    assert confirmed.status_code == 200, confirmed.text
    stored = _stored(store, item.core.id)
    assert stored.status is Status.ACTIVE and store.list_votes(item.core.id) == []
    assert confirmed.json() == {"data": serving._citation(stored).model_dump(mode="json")}
    assert confirmed.json()["data"]["status"] == "active"

    # A confirm of an item that is not contested is refused, only after the read check.
    again = client.post(_confirm_path(item.core.id), json={}, headers=person_bearer(issuer, owner))
    assert (again.status_code, again.json()) == (409, {"error": "StoreError"})
    for target in ("not-an-item", ABSENT):
        missing = client.post(_confirm_path(target), json={}, headers=person_bearer(issuer, owner))
        assert (missing.status_code, missing.json()) == (404, NOT_FOUND), target


def _bodies_holding(recorded: Recorded, field: str) -> list[str]:
    """Every request body the app read that is a JSON object naming `field`."""
    found: list[str] = []
    for raw in recorded.request_bodies:
        try:
            body = json.loads(raw)
        except ValueError:
            continue
        if isinstance(body, dict) and field in body:
            found.append(raw.decode())
    return found


def test_remote_disputes_rule_and_confirm_from_the_member_cli(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    ctx: ServerContext,
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    persons(store, ERIN)
    dispute = seeded.disputes["platform"]
    members = seeded.members["platform"]
    alice = store.get_person("p1")
    assert alice is not None
    kb = MemberKb(member_directory(tmp_path, alice), client, recorded)
    cli_login(kb, client, signed_in, "sub-p1")

    # kb disputes: the local lines, one formatter, from the server's views.
    expected = [f"dispute {dispute.id}  scope team:platform  owner p1"]
    for member in members:
        core = member.core
        source = core.sources[0]
        expected.append(
            _member_line(
                core.id,
                member.status,
                core.valid_from,
                core.valid_from_explicit,
                source.type,
                source.link,
                core.claim,
            )
        )
    assert kb("disputes").stdout.splitlines() == expected
    dumped = json.loads(kb("disputes", "--json").stdout)
    assert [view["id"] for view in dumped] == [dispute.id]
    assert [DisputeView.model_validate(view).model_dump(mode="json") for view in dumped] == dumped

    # Two outcomes is the usage check, before any request.
    sent = len(kb.requests)
    kb("rule", dispute.id, "--keep", members[0].core.id, "--replace", "Y", code=2)
    assert len(kb.requests) == sent

    # A refused argument is exit 2 with the server's detail; an absent dispute is not found.
    empty = kb("rule", dispute.id, "--replace", "   ", code=2)
    assert empty.stderr.splitlines() == ["claim must not be empty"]
    absent = kb("rule", ABSENT, "--keep", members[0].core.id, code=1)
    assert absent.stderr.splitlines() == [f"not found: {ABSENT}"]

    # The replacement claim leaves the machine redacted.
    claim = f"The cache TTL is 120 seconds, key {PLANTED}."
    ruled = kb("rule", dispute.id, "--replace", claim).stdout.splitlines()
    closed = _stored_dispute(store, dispute.id)
    assert closed.ruling_id is not None
    assert ruled == [f"ruled {dispute.id}: replace, ruling {closed.ruling_id}, superseded 2"]
    replaced = _bodies_holding(recorded, "replace")
    assert any(MASKED in body for body in replaced)  # the positive control: it was recorded
    leaked = any(PLANTED in body.decode(errors="replace") for body in recorded.request_bodies)
    assert not leaked
    assert json.loads(replaced[-1]) == {"replace": f"The cache TTL is 120 seconds, key {MASKED}."}

    # kb confirm: the routed owner of a contested platform item.
    item = make_item(claim="Platform builds take ten minutes.", scope=PLATFORM, author=ALICE)
    store.insert([item], actor="test")
    contested(store, item.core.id, ["p1", "p3", "p5"], now=clock)
    assert _owner_of(ctx, store, _stored(store, item.core.id)) == "p1"
    assert kb("confirm", item.core.id).stdout.splitlines() == [f"confirmed {item.core.id}"]
    assert _stored(store, item.core.id).status is Status.ACTIVE
    missing = kb("confirm", ABSENT, code=1)
    assert missing.stderr.splitlines() == [f"not found: {ABSENT}"]

    # Every remote command went as alice's session, never a bearer.
    paths = {path for path, _ in kb.requests}
    assert {"/v1/disputes", _rule_path(dispute.id), _confirm_path(item.core.id)} <= paths
    for path, names in kb.requests:
        if path.startswith(("/v1/disputes", "/v1/items")):
            assert "cookie" in names and "authorization" not in names
