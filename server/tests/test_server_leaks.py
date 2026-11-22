"""The scope-leak suite's server layer: every way an item, a dispute, a notice, a person or an
id's existence could cross a boundary through the server, over HTTP and MCP.

Each test reads the team `seed_team` writes, its persons stored with the OIDC subject
`sub-<person_id>` so that `issuer.token("sub-p1")` is alice's bearer, on every adapter the
`store` fixture names: memory, and Postgres when HIVEWISE_PG_DSN is set. A leak test that
passed on an empty answer would prove nothing, so each first shows that the caller who should
see the item, or may act on the id, does. A failure here is a leak: it is fixed in the module
that owns the rule, never here.
"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp.shared.exceptions import MCPError
from starlette.testclient import TestClient

from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.keys import (
    generate_private_key,
    key_id_for,
    public_key_text,
    sign_items,
    sign_payload,
)
from hivewise_core.records import Person
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Kind,
    LinkType,
    Scope,
    Source,
    Status,
    content_hash,
    new_item_id,
)
from hivewise_core.serving import ANSWER_K_MAX
from hivewise_core.store import SEARCH_MAX, Store
from hivewise_core.testing.factories import ALICE, BOB, T0, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import (
    ACME,
    CAROL,
    FINANCE,
    OUTSIDE,
    PLATFORM,
    Seeded,
    merge_copy,
)
from hivewise_harvester.push import PUSH_BATCH_ITEMS, PushBatch, payload
from hivewise_server.principals import OBO_HEADER
from hivewise_server.routes import MAX_BODY_BYTES, MAX_JSON_NODES
from hivewise_server.routes import push as push_route
from hivewise_server.routes.persons import TEXT_LIMIT
from hivewise_server.routes.push import MAX_PUSH_ITEMS
from hivewise_server.testing import (
    Recorded,
    add_queued,
    audit_rows,
    bearer,
    bot_token,
    mcp_call,
    obo_grant,
    person_bearer,
    queued_ids,
)

NOT_FOUND = (404, {"error": "not found"})
PUBLIC_FIELDS = {"person_id", "display_name", "teams", "org", "admin"}
PLATFORM_CLAIM = "Platform deploys happen on Tuesday."
MINE_CLAIM = "Alice deploys from the release branch."


def _ids(items: list[Item]) -> list[str]:
    return [item.core.id for item in items]


def _cited(value: Any) -> set[str]:
    """Every value an `id` key holds anywhere in a JSON answer: each citation's, each
    decision's and each dispute member's, whatever the shape."""
    if isinstance(value, dict):
        own = {value["id"]} if isinstance(value.get("id"), str) else set()
        return own.union(*(_cited(each) for each in value.values()))
    if isinstance(value, list):
        return set().union(*(_cited(each) for each in value))
    return set()


def _holds(value: Any, ids: set[str]) -> bool:
    """Whether any of `ids` appears anywhere in the answer, an answer's text included."""
    text = value if isinstance(value, str) else json.dumps(value)
    return any(each in text for each in ids)


def _data(client: TestClient, route: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    """POST `route`, which must answer 200: its `data`."""
    response = client.post(route, json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _mint(client: TestClient, headers: dict[str, str]) -> tuple[str, str]:
    """A person token minted with `headers`: its text and its id."""
    response = client.post("/v1/tokens", json={"label": "agent", "kind": "person"}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["token"], response.json()["record"]["token_id"]


def _signed(seeded: Seeded, signer: str, **core: Any) -> Item:
    """An item as a member's accept leaves it: a candidate approved by `signer` and signed
    with `signer`'s seeded key."""
    core.setdefault("approval", Approval(approver=signer, approved_at=T0))
    [signed] = sign_items([make_item(Status.CANDIDATE, **core)], *seeded.keys[signer])
    return signed


def _push(
    client: TestClient, seeded: Seeded, key_person: str, items: list[Item], clock: FakeClock
) -> list[dict[str, Any]]:
    """POST /v1/push of `items`, the batch signed with `key_person`'s seeded key, which must
    answer 200: its results."""
    key, record = seeded.keys[key_person]
    batch = PushBatch(id=new_item_id(), key_id=record.key_id, created_at=T0, items=items)
    body = payload(batch, key_id=record.key_id, sent_at=clock.now)
    response = client.post("/v1/push", json={**body, "signature": sign_payload(body, key)})
    assert response.status_code == 200, response.text
    results: list[dict[str, Any]] = response.json()["results"]
    return results


def _person(store: Store, person_id: str) -> Person:
    person = store.get_person(person_id)
    assert person is not None
    return person


# --- serving ------------------------------------------------------------------------------


def test_serving_over_http_and_mcp_never_crosses_scopes(
    client: TestClient, issuer: FakeIssuer, seeded: Seeded
) -> None:
    platform = seeded.items["team:platform"].core.id
    alices = [seeded.items["person:p1"], *seeded.members["platform"]]
    # Their ids and their claims: an answer quoting a claim without citing it leaks too.
    hidden = {*_ids(alices), *(item.core.claim for item in alices)}
    bobs = {seeded.items["org:acme"].core.id, *_ids(seeded.members["finance"])}
    p1, p2 = person_bearer(issuer, "p1"), person_bearer(issuer, "p2")
    question = "When do platform deploys happen?"
    calls = (
        ("/v1/search", "kb_search", {"query": question, "k": SEARCH_MAX}),
        ("/v1/answer", "kb_answer", {"question": question, "k": ANSWER_K_MAX}),
        ("/v1/brief", "kb_brief", {}),
    )
    for route, tool, args in calls:
        # The positive control: alice, in team:platform, is served the platform item.
        for served in (_data(client, route, args, p1), mcp_call(client, tool, args, headers=p1)):
            assert platform in _cited(served), tool
        # Bob, in team:finance, is served his own items and no id alice's scopes hold, in
        # any citation, decision or dispute.
        for served in (_data(client, route, args, p2), mcp_call(client, tool, args, headers=p2)):
            assert _cited(served) and _cited(served) <= bobs, tool
            assert not _holds(served, hidden), tool
    # Bob's brief, as of the seed's clock: every seeded item is a decision ingested at T0.
    for brief in (_data(client, "/v1/brief", {}, p2), mcp_call(client, "kb_brief", {}, headers=p2)):
        assert {c["id"] for c in brief["disputes"]} == set(_ids(seeded.members["finance"]))
        assert {c["id"] for c in brief["decisions"]} == bobs


# --- ids the caller cannot read -------------------------------------------------------------


def test_unreadable_and_absent_ids_answer_alike(  # Review Focus 1
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    p1, p2, root, carol = (person_bearer(issuer, p) for p in ("p1", "p2", "p0", "p3"))
    absent = new_item_id()
    platform = seeded.items["team:platform"].core.id
    org = seeded.items["org:acme"].core.id
    finance = seeded.items["team:finance"].core.id
    key_id = seeded.keys["p1"][1].key_id
    agent_text, token_id = _mint(client, p1)
    _, bot = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    candidate = add_queued(client, p1, "Alice drafts the runbook.")  # in person:p1
    # Bob's candidate in org:acme, which alice reads: still his private queue's.
    shared = add_queued(client, p2, "Bob drafts the org budget.", scope="org:acme")

    # The positive controls: each route acts for a caller who may act on its id.
    for headers, item_id in ((p1, platform), (p1, org), (p2, org)):
        vote = {"item_id": item_id, "value": "wrong"}
        assert client.post("/v1/feedback", json=vote, headers=headers).status_code == 200
    _, spent = _mint(client, p1)
    assert client.post(f"/v1/tokens/{spent}/revoke", json={}, headers=p1).status_code == 200
    carols_key = seeded.keys["p3"][1].key_id
    assert client.post(f"/v1/keys/{carols_key}/revoke", json={}, headers=carol).status_code == 200
    owner = client.patch(f"/v1/tokens/{bot.token_id}", json={"owner": "p3"}, headers=root)
    assert owner.status_code == 200, owner.text
    own = client.patch("/v1/persons/p2", json={"slack_user_id": "U2"}, headers=p2)
    assert own.status_code == 200, own.text
    for method in ("POST", "DELETE"):
        spoken = client.request(
            method, "/v1/persons/p2/speaker-names", json={"name": "Bobby"}, headers=p2
        )
        assert spoken.status_code == 200, spoken.text
    assert client.get("/v1/persons/p1", headers=p2).status_code == 200  # a co-member
    assert candidate in queued_ids(client, p1) and shared in queued_ids(client, p2)
    persons_before = {p: _person(store, p) for p in ("p1", "p4")}

    # Each row maps an id to (method, path, body), so the id reaches the body as well as the
    # path. Every id a row names is one its caller may not act on: each answers as an id no
    # record has, and its refusal is audited on the id.
    def feedback(i: str) -> tuple[str, str, dict[str, Any]]:
        return "POST", "/v1/feedback", {"item_id": i, "value": "wrong"}

    rows: list[tuple[dict[str, str], str, tuple[str, ...], str, Any]] = [
        (p2, "p2", (platform, candidate), "refused_feedback", feedback),
        (p1, "p1", (shared,), "refused_feedback", feedback),
        (p2, "p2", (key_id,), "refused_revoke", lambda i: ("POST", f"/v1/keys/{i}/revoke", {})),
        (
            p2,
            "p2",
            (token_id, bot.token_id),
            "refused_revoke_token",
            lambda i: ("POST", f"/v1/tokens/{i}/revoke", {}),
        ),
        (
            p2,
            "p2",
            (bot.token_id,),
            "refused_update_token",
            lambda i: ("PATCH", f"/v1/tokens/{i}", {"owner": "p2"}),
        ),
        (
            p2,
            "p2",
            ("p1", "p4"),
            "refused_update_person",
            lambda i: ("PATCH", f"/v1/persons/{i}", {"slack_user_id": "U2"}),
        ),
        (
            p2,
            "p2",
            ("p1", "p4"),
            "refused_confirm_speaker_name",
            lambda i: ("POST", f"/v1/persons/{i}/speaker-names", {"name": "Bo"}),
        ),
        (
            p2,
            "p2",
            ("p1", "p4"),
            "refused_unlink_speaker_name",
            lambda i: ("DELETE", f"/v1/persons/{i}/speaker-names", {"name": "Al"}),
        ),
    ]
    for headers, actor, known_ids, action, row in rows:
        method, path, body = row(absent)
        missing = client.request(method, path, json=body, headers=headers)
        for known in known_ids:
            method, path, body = row(known)
            seen = len(store.query_audit())
            unreadable = client.request(method, path, json=body, headers=headers)
            assert (
                (unreadable.status_code, unreadable.json())
                == (missing.status_code, missing.json())
                == NOT_FOUND
            ), (path, known)
            [refusal] = audit_rows(store, seen)
            assert refusal[:2] == (action, actor) and known in refusal[2:], (path, refusal)
    revocable = store.get_token(token_id)
    assert revocable is not None and revocable.revoked_at is None
    held = store.get_token(bot.token_id)
    assert held is not None and (held.owner, held.revoked_at) == ("p3", None)
    key = store.get_key(key_id)
    assert key is not None and key.revoked_at is None
    assert (_person(store, "p1"), _person(store, "p4")) == (
        persons_before["p1"],
        persons_before["p4"],
    )
    assert store.list_votes(candidate) == [] and store.list_votes(shared) == []

    # Review: the positive control, alice accepting and rejecting her own candidates, then
    # bob answered with the request's own id, a foreign candidate exactly as an absent one.
    accepted_own = add_queued(client, p1, "Alice reviews the runbook.")
    rejected_own = add_queued(client, p1, "Alice retires the runbook.")
    mine = _data(client, "/v1/review/accept", {"targets": [accepted_own]}, p1)
    assert [(r["id"], r["outcome"]) for r in mine["written"]] == [(accepted_own, "written")]
    assert _data(client, "/v1/review/reject", {"item_ids": [rejected_own]}, p1) == [rejected_own]
    for target in (candidate, absent):
        data = _data(client, "/v1/review/accept", {"targets": [target]}, p2)
        assert (data["written"], data["skipped_flagged"], data["stopped"]) == ([], [], None)
        assert data["not_found"] == [target]
        rejected = client.post("/v1/review/reject", json={"item_ids": [target]}, headers=p2)
        assert (rejected.status_code, rejected.json()) == (200, {"data": []})
    assert candidate in queued_ids(client, p1)

    # A person bob does not see, and another person's tokens and keys, are absent ids too.
    seen_person, unseen = (client.get(f"/v1/persons/{i}", headers=p2) for i in ("p4", absent))
    assert (
        (seen_person.status_code, seen_person.json())
        == (unseen.status_code, unseen.json())
        == NOT_FOUND
    )
    for route in ("/v1/tokens", "/v1/keys"):
        assert client.get(route, params={"person_id": "p2"}, headers=p2).status_code == 200
        named, nobody = (
            client.get(route, params={"person_id": i}, headers=p2) for i in ("p1", absent)
        )
        assert (named.status_code, named.json()) == (nobody.status_code, nobody.json()) == NOT_FOUND

    # Over MCP each refused vote is the tool error an absent id gets, and core audits exactly
    # the refusals of ids that exist. The positive control: alice's agent client votes.
    agent_vote = {"item_id": platform, "value": "helpful"}
    assert mcp_call(client, "kb_feedback", agent_vote, headers=p1)["item_id"] == platform
    seen = len(store.query_audit())
    calls = ((p2, platform), (p2, candidate), (p1, shared), (p2, absent), (p1, absent))
    errors = [
        mcp_call(
            client, "kb_feedback", {"item_id": i, "value": "wrong"}, headers=h, expect_error=True
        )
        for h, i in calls
    ]
    assert errors == ["Error executing tool kb_feedback: not found"] * len(calls)
    assert audit_rows(store, seen) == [
        ("refused_feedback", "p2", platform, None),
        ("refused_feedback", "p2", candidate, None),
        ("refused_feedback", "p1", shared, None),
    ]

    # The on-behalf-of exchange grants any token id alike, live or absent. The positive
    # control: bob's grant to alice's live token lets her agent read as bob.
    agent = bearer(agent_text)
    finance_search = {"query": "Finance deploys happen on Monday.", "k": SEARCH_MAX}
    assert finance not in _cited(_data(client, "/v1/search", finance_search, agent))
    live = client.post("/v1/obo", json={"token_id": token_id}, headers=p2)
    assert live.status_code == 201, live.text
    as_bob = {**agent, OBO_HEADER: live.json()["grant"]}
    assert finance in _cited(_data(client, "/v1/search", finance_search, as_bob))
    gone = client.post("/v1/obo", json={"token_id": absent}, headers=p2)
    assert gone.status_code == 201, gone.text
    assert set(live.json()) == set(gone.json()) == {"grant", "expires_at"}
    assert live.json()["expires_at"] == gone.json()["expires_at"]
    assert len(live.json()["grant"]) == len(gone.json()["grant"])


def test_a_key_revocation_answers_only_ids_the_revoker_reads(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded, clock: FakeClock
) -> None:
    key_id = seeded.keys["p1"][1].key_id

    def kept(scope: Scope, claim: str, author: Author, *, signed: bool = False) -> Item:
        approval = Approval(approver=author.person_id or "p1", approved_at=clock.now)
        item = make_item(Status.ACTIVE, claim=claim, scope=scope, author=author, approval=approval)
        store.insert([item.replace(signer_key_id=key_id) if signed else item], actor="test")
        got = store.get(item.core.id, INGEST_READER)
        assert got is not None
        return got

    def corroborated(target: Item) -> None:
        """Alice's key merges a source into the target, as a push's merge does."""
        source = Source(
            type="session",
            link=f"https://example.test/{target.core.id}",
            excerpt="Alice said so",
            captured_at=clock.now,
        )
        store.merge(
            target.core.id,
            new_item_id(),
            [source],
            "p1",
            author=ALICE,
            content_hash=target.content_hash,
            signer_key_id=key_id,
            actor="test",
        )

    # What alice's key signed: an org item, which a team:finance item of bob's and a
    # platform item of hers link to, and an item in team:finance, a scope she reads no more.
    org = kept(ACME, "Acme deploys go through the release train.", ALICE, signed=True)
    theirs = kept(FINANCE, "Finance ships the ledger on Fridays.", BOB)
    mine = kept(PLATFORM, "Platform ships the runner on Fridays.", ALICE)
    for linked in (theirs, mine):
        store.link(linked.core.id, LinkType.RELATED, org.core.id, actor="test")
    gone = kept(FINANCE, "Finance closes the books monthly.", ALICE, signed=True)
    # And it corroborated bob's finance item and her own platform item.
    for target in (theirs, mine):
        corroborated(target)
    hidden = {theirs.core.id, gone.core.id}
    clock.tick(hours=1)

    since = (clock.now - timedelta(days=1)).isoformat()
    response = client.post(
        f"/v1/keys/{key_id}/revoke",
        json={"compromised_since": since},
        headers=person_bearer(issuer, "p1"),
    )
    assert response.status_code == 200, response.text
    report = response.json()["data"]
    # The positive control: everything she reads that the revocation touched is named.
    assert report["held"] == [org.core.id]
    assert report["rechecked"] == [mine.core.id]
    # Each merge left a merged source and a corroboration: the two entries in hers.
    assert [target for target, _ in report["unmerged"]] == [mine.core.id] * 2
    assert report["notified"] == ["p1"]  # the one held notice, about the org item
    # Nothing about bob's finance item or the finance item her key signed appears, as an
    # id or as a count, though the revocation held, unlinked and unmerged both.
    assert not _holds(report, hidden)
    assert _stored_status(store, gone.core.id) is Status.HELD
    unlinked = store.get(theirs.core.id, INGEST_READER)
    assert unlinked is not None and unlinked.links == []
    assert (unlinked.merged_sources, unlinked.corroborated_by) == ([], [])

    # An admin revoking another person's key is answered only what the admin reads: root
    # reads none of carol's org item, so the answer names nothing, the held notice carol
    # was sent included, though the item is held.
    carols = seeded.keys["p3"][1].key_id
    approval = Approval(approver="p3", approved_at=clock.now)
    signed = make_item(
        Status.ACTIVE, claim="Acme ships on Mondays.", scope=ACME, author=CAROL, approval=approval
    )
    store.insert([signed.replace(signer_key_id=carols)], actor="test")
    clock.tick(hours=1)
    by_root = client.post(
        f"/v1/keys/{carols}/revoke",
        json={"compromised_since": since},
        headers=person_bearer(issuer, "p0"),
    )
    assert by_root.status_code == 200, by_root.text
    assert by_root.json()["data"] == {
        "key_id": carols,
        "held": [],
        "unmerged": [],
        "rechecked": [],
        "deferred": [],
        "notified": [],
    }
    assert _stored_status(store, signed.core.id) is Status.HELD
    assert [n.recipient for n in store.list_notices("p3") if n.item_id == signed.core.id] == ["p3"]


def _stored_status(store: Store, item_id: str) -> Status:
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    return item.status


def test_a_scope_the_caller_cannot_read_answers_as_an_absent_scope(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    platform = seeded.items["team:platform"].core.id
    p1, p2 = person_bearer(issuer, "p1"), person_bearer(issuer, "p2")
    reads = (
        ("/v1/search", "kb_search", {"query": PLATFORM_CLAIM}),
        ("/v1/answer", "kb_answer", {"question": PLATFORM_CLAIM}),
        ("/v1/brief", "kb_brief", {}),
    )
    for route, tool, args in reads:
        # The positive control: alice, asking for team:platform, is served the platform item.
        scoped = {**args, "scope": "team:platform"}
        assert platform in _cited(_data(client, route, scoped, p1)), route
        assert platform in _cited(mcp_call(client, tool, scoped, headers=p1)), tool
        # Bob asking for it is answered as for a scope no person reads.
        held, nowhere = ({**args, "scope": s} for s in ("team:platform", "team:nosuch"))
        assert _data(client, route, held, p2) == _data(client, route, nowhere, p2), route
        over_mcp = (mcp_call(client, tool, each, headers=p2) for each in (held, nowhere))
        assert next(over_mcp) == next(over_mcp), tool
    added = add_queued(client, p1, "Platform builds run nightly.", scope="team:platform")
    assert added in queued_ids(client, p1)
    claim = {"claim": "Bob reads platform.", "source_link": "https://example.test/bob"}
    refusals = [
        client.post("/v1/add", json={**claim, "scope": s}, headers=p2)
        for s in ("team:platform", "team:nosuch")
    ]
    assert [(r.status_code, r.json()) for r in refusals] == [
        (403, {"error": "forbidden_scope"})
    ] * 2
    tool_errors = [
        mcp_call(client, "kb_add", {**claim, "scope": s}, headers=p2, expect_error=True)
        for s in ("team:platform", "team:nosuch")
    ]
    assert tool_errors == ["Error executing tool kb_add: Forbidden"] * 2
    assert store.list_candidates("p2") == []


def test_enrol_and_key_status_answer_another_persons_ids_as_absent_ones(
    client: TestClient, signed_in: Callable[..., Person], store: Store, seeded: Seeded
) -> None:
    alices = seeded.keys["p1"][1]
    unknown = key_id_for(public_key_text(generate_private_key()))  # a key no store holds
    # Key status: enrolled only for the pair the caller names, so another person's key named
    # for bob is answered as an unknown key is. The positive control: alice's own pair.
    status = client.get(f"/v1/keys/{alices.key_id}/status", params={"person_id": "p1"})
    assert status.json() == {"enrolled": True, "revoked": False}
    answers = [
        client.get(f"/v1/keys/{k}/status", params={"person_id": "p2"}).json()
        for k in (alices.key_id, unknown)
    ]
    assert answers == [{"enrolled": False, "revoked": False}] * 2

    # The enrol page refuses a link naming anyone but the signed-in person alike, a stored
    # person or no one.
    bob = signed_in("sub-p2")
    assert bob.person_id == "p2"
    device = public_key_text(generate_private_key())
    page = client.get("/enrol", params={"key": device, "label": "laptop", "person_id": "p2"})
    assert page.status_code == 200  # the positive control
    mismatches = [
        client.get("/enrol", params={"key": device, "label": "laptop", "person_id": p})
        for p in ("p1", new_item_id())
    ]
    assert [(m.status_code, m.json()) for m in mismatches] == [
        (400, {"error": "person_mismatch"})
    ] * 2


# --- bots and on-behalf-of ------------------------------------------------------------------


def test_a_bot_never_reads_a_person_scope_and_stays_inside_its_binding(  # Review Focus 2
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    mine = seeded.items["person:p1"].core.id
    platform = seeded.items["team:platform"].core.id
    p1, p2 = person_bearer(issuer, "p1"), person_bearer(issuer, "p2")
    bound = ["team:platform", "org:acme"]
    text, ops = bot_token(client, issuer, "sub-p0", scopes=bound, owner="p1", label="Ops bot")
    bot = bearer(text)
    asked = {"query": MINE_CLAIM, "scope": "person:p1"}
    # The positive controls: alice reads her person scope and votes there, and the bot reads
    # its bound scopes and votes there.
    assert mine in _cited(_data(client, "/v1/search", asked, p1))
    assert platform in _cited(_data(client, "/v1/search", {"query": PLATFORM_CLAIM}, bot))
    for headers, item_id in ((p1, mine), (bot, platform)):
        vote = {"item_id": item_id, "value": "helpful"}
        assert client.post("/v1/feedback", json=vote, headers=headers).status_code == 200

    assert _data(client, "/v1/search", asked, bot) == []
    empty = {"decisions": [], "open_questions": [], "disputes": []}
    assert _data(client, "/v1/brief", {"scope": "person:p1"}, bot) == empty
    add = {"claim": "Ops rotate the pager weekly.", "source_link": "https://example.test/pager"}
    into_mine = client.post("/v1/add", json={**add, "scope": "person:p1"}, headers=bot)
    assert (into_mine.status_code, into_mine.json()) == (403, {"error": "forbidden_scope"})
    vote = client.post("/v1/feedback", json={"item_id": mine, "value": "wrong"}, headers=bot)
    assert (vote.status_code, vote.json()) == NOT_FOUND
    unscoped = client.post("/v1/add", json=add, headers=bot)
    assert (unscoped.status_code, unscoped.json()) == (
        400,
        {"error": "ValueError", "detail": "scope is required for a bot bound to several scopes"},
    )
    queued = add_queued(client, bot, add["claim"], scope="team:platform")
    [candidate] = [c for c in store.list_candidates("p1") if c.core.id == queued]
    assert (candidate.core.author.person_id, candidate.core.author.display_name) == (
        "p1",
        "Ops bot",
    )
    assert queued in queued_ids(client, p1)

    # On behalf of alice, who reads person:p1, the bot still reads only its bound scopes.
    acting = {**bot, OBO_HEADER: obo_grant(client, ops.token_id, headers=p1)}
    assert platform in _cited(_data(client, "/v1/search", {"query": PLATFORM_CLAIM}, acting))
    for route, tool, args in (
        ("/v1/search", "kb_search", {"query": MINE_CLAIM, "k": SEARCH_MAX}),
        ("/v1/search", "kb_search", asked),
        ("/v1/answer", "kb_answer", {"question": MINE_CLAIM, "k": ANSWER_K_MAX}),
        ("/v1/answer", "kb_answer", {"question": MINE_CLAIM, "scope": "person:p1"}),
        ("/v1/brief", "kb_brief", {}),
        ("/v1/brief", "kb_brief", {"scope": "person:p1"}),
    ):
        hidden = {mine, MINE_CLAIM}
        assert not _holds(_data(client, route, args, acting), hidden), (route, args)
        assert not _holds(mcp_call(client, tool, args, headers=acting), hidden), (tool, args)
    refused = client.post("/v1/add", json={**add, "scope": "person:p1"}, headers=acting)
    assert (refused.status_code, refused.json()) == (403, {"error": "forbidden_scope"})
    landed = add_queued(client, acting, "Ops page the on-call lead.", scope="team:platform")
    [candidate] = [c for c in store.list_candidates("p1") if c.core.id == landed]
    assert (candidate.core.author.person_id, candidate.core.author.display_name) == (
        "p1",
        "Ops bot",
    )

    # On behalf of bob, who reads none of its scopes, a bot bound to team:platform adds
    # nowhere: refused, audited, and alice's queue unchanged.
    lone_text, lone = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    as_bob = {**bearer(lone_text), OBO_HEADER: obo_grant(client, lone.token_id, headers=p2)}
    queue = store.list_candidates("p1")
    seen = len(store.query_audit())
    nowhere = client.post("/v1/add", json=add, headers=as_bob)
    assert (nowhere.status_code, nowhere.json()) == (403, {"error": "forbidden_scope"})
    assert ("refused_add", f"token:{lone.token_id}", None, None) in audit_rows(store, seen)
    assert store.list_candidates("p1") == queue


def test_on_behalf_of_reads_as_the_person_and_a_mismatch_reads_nothing(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    platform = seeded.items["team:platform"].core.id
    p1, p2 = person_bearer(issuer, "p1"), person_bearer(issuer, "p2")
    text, token_id = _mint(client, p2)
    agent = bearer(text)
    question = {"query": PLATFORM_CLAIM, "k": SEARCH_MAX}
    # On its own, bob's agent reads as bob: no platform item.
    assert platform not in _cited(_data(client, "/v1/search", question, agent))

    acting = {**agent, OBO_HEADER: obo_grant(client, token_id, headers=p1)}
    assert platform in _cited(_data(client, "/v1/search", question, acting))
    vote = {"item_id": platform, "value": "helpful"}
    assert client.post("/v1/feedback", json=vote, headers=acting).status_code == 200
    [recorded] = [e for e in store.query_audit(item_id=platform) if e.action == "record_vote"]
    assert (recorded.actor, recorded.on_behalf_of) == (f"token:{token_id}", "p1")

    # Alice's raw OIDC token, or a grant alice issued to another token, is no grant to this
    # one: 401, one refused_on_behalf_of row and no on_behalf_of row, and nothing read.
    _, other = _mint(client, p1)
    for header in (issuer.token("sub-p1"), obo_grant(client, other, headers=p1)):
        before = store.query_audit()
        refused = client.post("/v1/search", json=question, headers={**agent, OBO_HEADER: header})
        assert (refused.status_code, refused.json()) == (401, {"error": "on_behalf_of_rejected"})
        after = store.query_audit()
        assert after[: len(before)] == before
        assert [(e.action, e.actor, e.related_id) for e in after[len(before) :]] == [
            ("refused_on_behalf_of", f"token:{token_id}", token_id)
        ]


def test_a_suspended_bot_and_a_revoked_token_read_nothing(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    platform = seeded.items["team:platform"].core.id
    root, carol = person_bearer(issuer, "p0"), person_bearer(issuer, "p3")
    bot_text, ops = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    agent_text, agent_id = _mint(client, carol)
    bot, agent = bearer(bot_text), bearer(agent_text)
    reads = (
        ("/v1/search", "kb_search", {"query": PLATFORM_CLAIM, "k": SEARCH_MAX}),
        ("/v1/answer", "kb_answer", {"question": PLATFORM_CLAIM}),
        ("/v1/brief", "kb_brief", {}),
    )
    # The positive control: the bot alice owns and carol's agent each read the platform
    # item, on every read, over HTTP and MCP.
    for headers in (bot, agent):
        for route, tool, args in reads:
            assert platform in _cited(_data(client, route, args, headers)), route
            assert platform in _cited(mcp_call(client, tool, args, headers=headers)), tool

    # Alice leaves team:platform through the admin API, which suspends her bot, and carol
    # revokes her agent's token.
    assert client.patch("/v1/persons/p1", json={"teams": []}, headers=root).status_code == 200
    assert client.post(f"/v1/tokens/{agent_id}/revoke", json={}, headers=carol).status_code == 200

    refusals = (
        (bot, ops.token_id, (403, {"error": "token_suspended"}), "refused_suspended_token"),
        (agent, agent_id, (401, {"error": "unauthenticated"}), "refused_token"),
    )
    requests = [("GET", "/me", None), *(("POST", route, args) for route, _, args in reads)]
    for headers, token_id, refusal, action in refusals:
        for method, route, body in requests:
            seen = len(store.query_audit())
            answer = client.request(method, route, json=body, headers=headers)
            assert (answer.status_code, answer.json()) == refusal, route
            assert audit_rows(store, seen) == [(action, f"token:{token_id}", None, token_id)], route
    for _, tool, args in reads:
        suspended = mcp_call(client, tool, args, headers=bot, expect_error=True)
        assert suspended == f"Error executing tool {tool}: Forbidden"
        # A revoked bearer is refused by /mcp's own 401, which fails the call.
        refused = pytest.RaisesExc(MCPError, match="^Server returned an error response$")
        with pytest.RaisesGroup(refused, flatten_subgroups=True):
            mcp_call(client, tool, args, headers=agent)
    # Carol still reads the item: the refusals are the tokens', not the item's absence.
    assert platform in _cited(_data(client, "/v1/search", reads[0][2], carol))


# --- review and persons ---------------------------------------------------------------------


def _listed(client: TestClient, route: str, headers: dict[str, str], **params: str) -> list[Any]:
    """GET `route`, which must answer 200: its `data`."""
    response = client.get(route, params=params, headers=headers)
    assert response.status_code == 200, response.text
    data: list[Any] = response.json()["data"]
    return data


def test_review_queues_are_private_and_persons_list_only_co_members(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    p1, p2, p4, root = (person_bearer(issuer, p) for p in ("p1", "p2", "p4", "p0"))
    candidate = add_queued(client, p1, "Alice drafts the runbook.")
    assert candidate in queued_ids(client, p1)  # the positive control
    assert candidate not in queued_ids(client, p2)
    report = _data(client, "/v1/review/accept", {"targets": [candidate]}, p2)
    assert (report["not_found"], report["written"]) == ([candidate], [])

    def persons_seen(headers: dict[str, str]) -> set[str]:
        return {p["person_id"] for p in _listed(client, "/v1/persons", headers)}

    assert persons_seen(root) == {"p0", "p1", "p2", "p3", "p4"}  # the positive control
    assert persons_seen(p1) == {"p1", "p2", "p3"}  # org:acme's readers
    assert persons_seen(p4) == {"p4"}  # dave reads no team and no org
    _mint(client, p1)
    for route in ("/v1/tokens", "/v1/keys"):
        # The positive control: an admin lists alice's tokens and keys.
        assert _listed(client, route, root, person_id="p1") != []
        theirs = client.get(route, params={"person_id": "p1"}, headers=p2)
        assert (theirs.status_code, theirs.json()) == NOT_FOUND

    # A reviewer who lost the candidate's scope (handlers.reviewable) reviews it no more.
    lost = add_queued(client, p1, "Platform deploys need a ticket.", scope="team:platform")
    assert lost in queued_ids(client, p1)
    assert client.patch("/v1/persons/p1", json={"teams": []}, headers=root).status_code == 200
    assert lost not in queued_ids(client, p1)
    report = _data(client, "/v1/review/accept", {"targets": [lost]}, p1)
    assert (report["not_found"], report["written"]) == ([lost], [])
    assert _data(client, "/v1/review/reject", {"item_ids": [lost]}, p1) == []
    row = store.get(lost, INGEST_READER)
    assert row is not None and row.status is Status.CANDIDATE and row.core.approval is None


def test_persons_show_a_person_only_to_co_members_and_identities_only_to_themself(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    p1, p2, p4, root = (person_bearer(issuer, p) for p in ("p1", "p2", "p4", "p0"))
    platform = seeded.items["team:platform"].core.id
    # The positive control: alice links her own Slack id and a speaker name, and sees both.
    linked = client.patch("/v1/persons/p1", json={"slack_user_id": "U-ALICE"}, headers=p1)
    assert linked.status_code == 200, linked.text
    named = client.post("/v1/persons/p1/speaker-names", json={"name": "Alice W"}, headers=p1)
    assert named.status_code == 200, named.text
    identities = _person(store, "p1").identities
    assert (identities.slack_user_id, identities.speaker_names) == ("U-ALICE", ["Alice W"])
    shown = client.get("/v1/persons/p1", headers=p1).json()["data"]["identities"]
    assert shown == identities.model_dump(mode="json")
    own = _listed(client, "/v1/persons", p1)
    private = {"U-ALICE", "Alice W", "sub-p1"}

    # Bob, a co-member through org:acme, sees alice without her identities, alone or listed;
    # nor does any list show them, alice's own included.
    seen = client.get("/v1/persons/p1", headers=p2)
    assert seen.status_code == 200 and set(seen.json()["data"]) == PUBLIC_FIELDS
    listed = client.get("/v1/persons", headers=p2)
    assert {p["person_id"] for p in listed.json()["data"]} == {"p1", "p2", "p3"}
    for response in (seen, listed):
        assert not _holds(response.text, private)
    assert not _holds(own, private)

    # Dave, in no team, sees only himself: alice is to him an absent id, and he reads no
    # platform item.
    unseen, missing = (client.get(f"/v1/persons/{i}", headers=p4) for i in ("p1", new_item_id()))
    assert (unseen.status_code, unseen.json()) == (missing.status_code, missing.json()) == NOT_FOUND
    search = {"query": PLATFORM_CLAIM, "k": SEARCH_MAX}
    assert platform not in _cited(_data(client, "/v1/search", search, p4))
    # An admin moves dave into team:platform: on his next request he reads it, alice lists
    # him, and he sees her, still without her identities.
    moved = client.patch(
        "/v1/persons/p4", json={"teams": ["platform"], "org": "acme"}, headers=root
    )
    assert moved.status_code == 200, moved.text
    assert platform in _cited(_data(client, "/v1/search", search, p4))
    assert "p4" in {p["person_id"] for p in _listed(client, "/v1/persons", p1)}
    now_seen = client.get("/v1/persons/p1", headers=p4)
    assert now_seen.status_code == 200 and not _holds(now_seen.text, private)

    # Alice unlinks her speaker name in another spelling.
    unlinked = client.request(
        "DELETE", "/v1/persons/p1/speaker-names", json={"name": "alice  w"}, headers=p1
    )
    assert unlinked.status_code == 200, unlinked.text
    assert _person(store, "p1").identities.speaker_names == []


def test_two_team_ids_sharing_an_80_character_prefix_are_refused_never_merged(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    root, p1 = person_bearer(issuer, "p0"), person_bearer(issuer, "p1")
    prefix = "platform-" + "x" * (TEXT_LIMIT - len("platform-"))
    claim = "Long teams deploy on Monday."
    item = make_item(
        kind=Kind.DECISION,
        claim=claim,
        scope=Scope(kind="team", id=prefix),
        approval=Approval(approver="p1", approved_at=T0),
    )
    store.insert([item], actor="seed")
    # The positive control: a team id of exactly the limit is taken whole, and its member is
    # served its item.
    joined = client.patch("/v1/persons/p1", json={"teams": ["platform", prefix]}, headers=root)
    assert joined.status_code == 200, joined.text
    assert _person(store, "p1").teams == ["platform", prefix]
    assert item.core.id in _cited(_data(client, "/v1/search", {"query": claim}, p1))

    # A longer id sharing those 80 characters is refused, never cut into the same team:
    # audited on the person, nothing written, and nothing of the team served.
    for person_id, team in (("p2", f"{prefix}-finance"), ("p4", f"{prefix}-dave")):
        before = _person(store, person_id)
        seen = len(store.query_audit())
        refused = client.patch(f"/v1/persons/{person_id}", json={"teams": [team]}, headers=root)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": f"a team is longer than {TEXT_LIMIT} characters"},
        )
        assert audit_rows(store, seen) == [("refused_update_person", "p0", None, person_id)]
        assert _person(store, person_id) == before
        served = _data(client, "/v1/search", {"query": claim}, person_bearer(issuer, person_id))
        assert item.core.id not in _cited(served)
    # An org id likewise: two long org ids sharing a prefix would be one org.
    long_org = f"acme-{'y' * TEXT_LIMIT}"
    refused = client.patch("/v1/persons/p4", json={"org": long_org}, headers=root)
    assert (refused.status_code, refused.json()["detail"]) == (
        400,
        f"org is longer than {TEXT_LIMIT} characters",
    )
    teams = {team for person in store.list_persons() for team in person.teams}
    assert {team for team in teams if team.startswith(prefix)} == {prefix}
    assert all(person.org in (None, "acme") for person in store.list_persons())


# --- push -----------------------------------------------------------------------------------


def _merge_into(store: Store, target: Item) -> str:
    """A fresh id merged into `target` as bob's duplicate, as ingest's merge records one."""
    merged_id = new_item_id()
    source = Source(type="session", link="session://bob/2", excerpt="deploys", captured_at=T0)
    store.merge(
        target.core.id,
        merged_id,
        [source],
        None,
        author=BOB,
        content_hash=content_hash(f"{target.core.claim} Again.", target.core.scope),
        actor="seed",
    )
    return merged_id


def test_push_is_bound_to_the_keys_person(  # Review Focus 3
    client: TestClient, store: Store, seeded: Seeded, clock: FakeClock
) -> None:
    # The positive control: alice's own batch lands.
    own = _signed(seeded, "p1", claim="Builds run nightly.", scope=PLATFORM)
    [landed] = _push(client, seeded, "p1", [own], clock)
    assert (landed["id"], landed["outcome"]) == (own.core.id, "written")
    # A batch signed with bob's key, carrying an item alice approved and signed, writes
    # nothing; in alice's own batch the same item lands.
    item = _signed(seeded, "p1", claim="Builds run hourly on main.", scope=PLATFORM)
    [forged] = _push(client, seeded, "p2", [item], clock)
    assert (forged["outcome"], forged["reason"]) == ("rejected", "approver_not_key_person")
    assert store.get(item.core.id, INGEST_READER) is None
    [later] = _push(client, seeded, "p1", [item], clock)
    assert (later["id"], later["outcome"]) == (item.core.id, "written")
    # Bob's batch into team:finance lands; alice approving into it, which she cannot read,
    # is rejected.
    bobs_own = _signed(seeded, "p2", claim="Invoices go out weekly.", scope=FINANCE, author=BOB)
    [written] = _push(client, seeded, "p2", [bobs_own], clock)
    assert (written["id"], written["outcome"]) == (bobs_own.core.id, "written")
    outside = _signed(seeded, "p1", claim="Expense reports close on Friday.", scope=FINANCE)
    [refused] = _push(client, seeded, "p1", [outside], clock)
    assert (refused["outcome"], refused["reason"]) == ("rejected", "approver_cannot_read_scope")
    assert store.get(outside.core.id, INGEST_READER) is None

    # An id merged into a finance item: bob, who reads it, is named the target; alice is
    # answered noop and named nothing.
    target = seeded.items["team:finance"]
    merged_id = _merge_into(store, target)
    bobs = _signed(seeded, "p2", id=merged_id, claim="Ledgers close.", scope=FINANCE, author=BOB)
    [named] = _push(client, seeded, "p2", [bobs], clock)
    assert (named["outcome"], named["target_id"]) == ("noop", target.core.id)
    probe = _signed(seeded, "p1", id=merged_id, claim="Builds are cached.", scope=PLATFORM)
    [results] = _push(client, seeded, "p1", [probe], clock)
    assert results == {"id": merged_id, "outcome": "noop", "target_id": None, "reason": None}


def test_a_push_answers_every_id_held_where_the_pusher_cannot_read_alike(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded, clock: FakeClock
) -> None:
    bob = person_bearer(issuer, "p2")
    finance = seeded.items["team:finance"]
    candidate = add_queued(client, bob, "Bob reconciles the ledger.")  # in person:p2
    # In org:acme, a scope alice reads: still bob's private queue's, so its scope class is
    # no more hers to learn than the person-scope candidate's.
    shared = add_queued(client, bob, "Bob reconciles the org ledger.", scope="org:acme")
    merged_id = _merge_into(store, finance)
    held = {
        finance.core.id: ("rejected", "id_conflict", None),
        candidate: ("rejected", "id_conflict", None),
        shared: ("rejected", "id_conflict", None),
        merged_id: ("noop", None, finance.core.id),
    }
    # The positive control: bob, who reads what holds each id, is told what holds it.
    for held_id, (outcome, reason, target_id) in held.items():
        pushed = _signed(seeded, "p2", id=held_id, claim="Bob pushes.", scope=FINANCE, author=BOB)
        [result] = _push(client, seeded, "p2", [pushed], clock)
        assert (result["outcome"], result["reason"], result["target_id"]) == (
            outcome,
            reason,
            target_id,
        ), held_id
    # So is alice for an id an item she reads holds.
    daves = seeded.members["platform"][1].core.id
    readable = _signed(seeded, "p1", id=daves, claim="Alice pushes.", scope=PLATFORM)
    [result] = _push(client, seeded, "p1", [readable], clock)
    assert (result["outcome"], result["reason"]) == ("rejected", "id_conflict")

    # Alice, who may read none of them, is answered each alike: the id is taken, and nothing
    # says by what (a live item, a queued candidate or a merged duplicate), where, or whose.
    # Core still audits each conflict by its reason.
    finance_now = store.get(finance.core.id, INGEST_READER)
    seen = len(store.query_audit())
    for held_id in held:
        pushed = _signed(seeded, "p1", id=held_id, claim="Alice pushes.", scope=PLATFORM)
        [result] = _push(client, seeded, "p1", [pushed], clock)
        assert result == {
            "id": held_id,
            "outcome": "noop",
            "target_id": None,
            "reason": None,
        }, held_id
    assert audit_rows(store, seen) == [
        ("reject_id_conflict", "p1", finance.core.id, None),
        ("reject_id_conflict", "p1", candidate, None),
        ("reject_id_conflict", "p1", shared, None),
    ]
    assert store.get(finance.core.id, INGEST_READER) == finance_now
    queue = queued_ids(client, bob)
    assert candidate in queue and shared in queue
    # The residual the controller ruled acceptable: an id no record holds is written, so a
    # push still tells an id held elsewhere from an absent one, and nothing more.
    absent = _signed(seeded, "p1", claim="Alice pushes something new.", scope=PLATFORM)
    [written] = _push(client, seeded, "p1", [absent], clock)
    assert written["outcome"] == "written"


def test_a_push_tells_a_key_ids_state_only_to_the_keys_holder(
    client: TestClient, store: Store, seeded: Seeded, clock: FakeClock
) -> None:
    alice_key, alice = seeded.keys["p1"]
    carol_key, carol = seeded.keys["p3"]
    stranger = generate_private_key()
    item = _signed(seeded, "p1", claim="Builds run nightly.", scope=PLATFORM)

    def post(key_id: str, signer: Ed25519PrivateKey, sent_at: datetime) -> httpx.Response:
        batch = PushBatch(id=new_item_id(), key_id=key_id, created_at=T0, items=[item])
        body = payload(batch, key_id=key_id, sent_at=sent_at)
        return client.post("/v1/push", json={**body, "signature": sign_payload(body, signer)})

    # The positive controls: a batch alice's key signs lands; and only to the holder of a
    # revoked key, or of a key whose batch is stale, does a batch it signs say so.
    landed = post(alice.key_id, alice_key, clock.now)
    assert landed.status_code == 200 and landed.json()["results"][0]["outcome"] == "written"
    store.revoke_key(carol.key_id, revoked_at=clock.now, actor="p3")
    revoked = post(carol.key_id, carol_key, clock.now)
    assert (revoked.status_code, revoked.json()) == (401, {"error": "revoked_key"})
    stale = clock.now - timedelta(hours=2)
    late = post(alice.key_id, alice_key, stale)
    assert (late.status_code, late.json()) == (401, {"error": "stale_push"})

    # Without the private key, a key id no one enrolled, alice's live key, carol's revoked
    # one and a stale batch on alice's key answer byte for byte alike, each audited on the
    # key id alone.
    unknown = key_id_for(public_key_text(stranger))
    seen = len(store.query_audit())
    named = (
        (unknown, clock.now),
        (alice.key_id, clock.now),
        (carol.key_id, clock.now),
        (alice.key_id, stale),
    )
    answers = [post(key_id, stranger, sent_at) for key_id, sent_at in named]
    assert {(r.status_code, r.content, tuple(sorted(r.headers.items()))) for r in answers} == {
        (401, b'{"error":"unknown_key"}', tuple(sorted(answers[0].headers.items())))
    }
    assert audit_rows(store, seen) == [
        ("refused_push", f"key:{key_id}", None, key_id) for key_id, _ in named
    ]

    def raw(key_id: str, items: str, *, signature: str = "A" * 86) -> httpx.Response:
        """POST /v1/push of a body whose items are the JSON text `items`, with a signature
        no key made (by default 64 zero bytes, in the form sign_payload writes)."""
        text = (
            f'{{"key_id": {json.dumps(key_id)}, "sent_at": {json.dumps(clock.now.isoformat())},'
            f' "items": [{items}], "signature": {json.dumps(signature)}}}'
        )
        return client.post("/v1/push", content=text, headers={"Content-Type": "application/json"})

    def alike(responses: list[httpx.Response]) -> set[tuple[int, bytes, tuple[Any, ...]]]:
        return {(r.status_code, r.content, tuple(sorted(r.headers.items()))) for r in responses}

    # A body nested 2000 deep, past RFC 8785's recursion, is a bad body for an unknown key id
    # and alice's live one alike, refused before any key is read: nothing is audited.
    deep = '{"n": ' * 2000 + "1" + "}" * 2000
    seen = len(store.query_audit())
    nested = [raw(key_id, deep) for key_id in (unknown, alice.key_id, carol.key_id)]
    assert alike(nested) == {
        (400, b'{"error":"ValidationError"}', tuple(sorted(nested[0].headers.items())))
    }
    assert audit_rows(store, seen) == []
    # A payload RFC 8785 cannot canonicalise (an integer outside its domain), canonicalised
    # before the key is read, is answered as an unknown key whatever key it names.
    seen = len(store.query_audit())
    huge = [raw(key_id, '{"n": 18446744073709551616}') for key_id in (unknown, alice.key_id)]
    assert alike(huge) == alike(answers[:1])
    assert audit_rows(store, seen) == [
        ("refused_push", f"key:{key_id}", None, key_id) for key_id in (unknown, alice.key_id)
    ]

    # A signature that is not the 86-character base64url of 64 bytes sign_payload writes (too
    # long, too short, padded, another alphabet, a non-canonical last character) is a bad
    # body before any key is read, for every key id alike: nothing is audited.
    seen = len(store.query_audit())
    malformed = ("A" * 87, "A" * 1_000_000, "A" * 85, "A" * 86 + "==", "!" * 86, "A" * 85 + "B")
    shaped = [raw(k, "", signature=s) for s in malformed for k in (unknown, alice.key_id)]
    assert alike(shaped) == alike(nested[:1])
    assert audit_rows(store, seen) == []

    # A body past MAX_BODY_BYTES is refused before it is read, for every key id alike.
    seen = len(store.query_audit())
    filler = json.dumps({"n": "x" * MAX_BODY_BYTES})
    large = [raw(key_id, filler) for key_id in (unknown, alice.key_id)]
    assert alike(large) == {
        (413, b'{"error":"body_too_large"}', tuple(sorted(large[0].headers.items())))
    }
    assert audit_rows(store, seen) == []


def test_a_push_past_the_value_or_item_limit_is_a_bad_body_for_every_key_id(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The value and item limits run before canonicalisation and before any key is read, so
    an anonymous caller's oversized body costs the event loop a bounded walk, and its
    answer is the same whatever key id it names."""
    alice = seeded.keys["p1"][1]
    unknown = key_id_for(public_key_text(generate_private_key()))
    keys_read: list[str] = []
    canonicalised: list[object] = []
    real_get_key, real_canonical = store.get_key, push_route.canonical_payload

    def get_key(key_id: str) -> Any:
        keys_read.append(key_id)
        return real_get_key(key_id)

    def canonical(value: Any) -> bytes | None:
        canonicalised.append(value)
        return real_canonical(value)

    monkeypatch.setattr(store, "get_key", get_key)
    monkeypatch.setattr(push_route, "canonical_payload", canonical)

    def raw(key_id: str, items: str) -> httpx.Response:
        """POST /v1/push of a body whose `items` list holds the JSON text `items`, signed by
        no key (64 zero bytes, in the form sign_payload writes)."""
        text = (
            f'{{"key_id": {json.dumps(key_id)}, "sent_at": {json.dumps(clock.now.isoformat())},'
            f' "items": [{items}], "signature": {json.dumps("A" * 86)}}}'
        )
        return client.post("/v1/push", content=text, headers={"Content-Type": "application/json"})

    def alike(responses: list[httpx.Response]) -> set[tuple[int, bytes, tuple[Any, ...]]]:
        return {(r.status_code, r.content, tuple(sorted(r.headers.items()))) for r in responses}

    # The body's own five values (the object, key_id, sent_at, items and signature) and one
    # item `{"n": [0, ...]}`'s two containers leave the rest of the limit to the zeros.
    def one_item(values: int) -> str:
        return '{"n": [' + ", ".join(["0"] * (values - 7)) + "]}"

    many_items = ", ".join(["{}"] * MAX_PUSH_ITEMS)
    # The positive controls: a body holding exactly the limit's values, and a batch of
    # exactly MAX_PUSH_ITEMS items, are read, canonicalised and checked against the key.
    for items in (one_item(MAX_JSON_NODES), many_items):
        keys_read.clear()
        canonicalised.clear()
        seen = len(store.query_audit())
        answers = [raw(key_id, items) for key_id in (unknown, alice.key_id)]
        assert [(r.status_code, r.json()) for r in answers] == [(401, {"error": "unknown_key"})] * 2
        assert keys_read == [unknown, alice.key_id] and len(canonicalised) == 2
        assert len(audit_rows(store, seen)) == 2

    # One value more, one item more, or the size limit's worth of empty items, is a bad body
    # for an unknown key id and alice's live one alike: nothing is canonicalised, no key is
    # read and nothing is audited.
    keys_read.clear()
    canonicalised.clear()
    seen = len(store.query_audit())
    widest = ",".join(["{}"] * (MAX_BODY_BYTES // 3 - 100))
    refused = [
        raw(key_id, items)
        for items in (one_item(MAX_JSON_NODES + 1), many_items + ", {}", widest)
        for key_id in (unknown, alice.key_id)
    ]
    assert alike(refused) == {
        (400, b'{"error":"ValidationError"}', tuple(sorted(refused[0].headers.items())))
    }
    assert (keys_read, canonicalised) == ([], [])
    assert audit_rows(store, seen) == []
    # The member side never sends a batch near the limit: it queues at most PUSH_BATCH_ITEMS.
    assert MAX_PUSH_ITEMS >= 5 * PUSH_BATCH_ITEMS


def test_a_push_verifies_the_signature_whatever_key_id_it_names(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown key's batch is verified as a known key's is, against a key no one holds,
    so the signature's decode and the payload's hash run whatever key id the body names; the
    answers are alike, and the work differs only by the key's store hit or miss."""
    alice_key, alice = seeded.keys["p1"]
    stranger = generate_private_key()
    calls: list[tuple[bytes, str, str]] = []
    real = push_route.verify_canonical

    def recorded(canonical: bytes, signature: str, public_key_text: str) -> bool:
        calls.append((canonical, signature, public_key_text))
        return real(canonical, signature, public_key_text)

    monkeypatch.setattr(push_route, "verify_canonical", recorded)
    item = _signed(seeded, "p1", claim="Builds run nightly.", scope=PLATFORM)
    unknown = key_id_for(public_key_text(stranger))
    # The positive control: alice's own batch verifies under her key, and lands.
    for key_id, signer, status in (
        (alice.key_id, alice_key, 200),
        (unknown, stranger, 401),
        (alice.key_id, stranger, 401),
    ):
        batch = PushBatch(id=new_item_id(), key_id=key_id, created_at=T0, items=[item])
        body = payload(batch, key_id=key_id, sent_at=clock.now)
        sent = client.post("/v1/push", json={**body, "signature": sign_payload(body, signer)})
        assert sent.status_code == status, sent.text
    [(_, _, own), (_, _, dummy), (_, _, named)] = calls
    stored = {k.public_key for p in ("p0", "p1", "p2", "p3", "p4") for k in store.list_keys(p)}
    assert own == named == alice.public_key
    # The unknown key's batch was verified too, against a key no stored record holds, and
    # (signed by the stranger) did not verify.
    assert dummy not in stored and dummy != public_key_text(stranger)


# --- notices and disputes -------------------------------------------------------------------


def test_notices_and_disputes_reach_only_their_readers_through_the_server(
    client: TestClient, issuer: FakeIssuer, store: Store, seeded: Seeded
) -> None:
    mine = seeded.items["person:p1"].core.id
    notice = seeded.notices["p1"].id
    platform_members = set(_ids(seeded.members["platform"]))
    p1, p2, p4 = (
        person_bearer(issuer, "p1"),
        person_bearer(issuer, "p2"),
        person_bearer(issuer, "p4"),
    )
    # The positive controls: alice holds the notice, is cited her own item, and her brief
    # lists the platform dispute.
    assert [n.id for n in store.list_notices("p1")] == [notice]
    assert mine in _cited(_data(client, "/v1/search", {"query": MINE_CLAIM}, p1))
    alices = _data(client, "/v1/brief", {}, p1)
    assert {c["id"] for c in alices["disputes"]} == platform_members

    # Dave wrote a platform member but reads no team: his brief lists no dispute.
    daves = _data(client, "/v1/brief", {}, p4)
    assert daves["disputes"] == [] and not _holds(daves, platform_members)
    # No response to bob holds alice's notice or her person-scope item, by id or by claim.
    # Every seeded item carries make_item's default source link and excerpt, so a link check
    # could not tell a leak from bob's own citations: the ids and the claim are compared.
    responses = (
        client.get("/me", headers=p2),
        client.post("/v1/brief", json={}, headers=p2),
        client.get("/v1/review", headers=p2),
        client.post("/v1/search", json={"query": MINE_CLAIM}, headers=p2),
    )
    for response in responses:
        assert response.status_code == 200, response.text
        assert not _holds(response.text, {notice, mine, MINE_CLAIM}), response.request.url


# --- erasure reports (spec Erasure > Who may erase; Review Focus 4) ------------------------


def test_a_self_erasure_answer_holds_no_unreadable_text(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer, recorded: Recorded
) -> None:
    # Dave erases himself; his one item sits in team:platform, which he does not read, and
    # carol merged a copy into it.
    daves = seeded.members["platform"][1]
    merge_copy(store, daves, CAROL, at=T0)
    answer = client.post("/v1/persons/p4/forget", json={}, headers=person_bearer(issuer, "p4"))
    leaked = any(text.encode() in body for body in recorded.bodies for text in OUTSIDE)
    assert not leaked
    # The positive control: the answer is his report, naming his item by id and counts.
    assert answer.status_code == 200, answer.text
    [view] = [v for v in answer.json()["data"]["items"] if v["item_id"] == daves.core.id]
    assert view["shown"] is False and view["co_contributor_count"] == 1
    assert store.get(daves.core.id, INGEST_READER) is None


def test_an_admins_erasure_answer_holds_no_unreadable_text(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer, recorded: Recorded
) -> None:
    # Root, an admin in no team, erases alice, whose items are in person:p1 and team:platform;
    # carol merged a copy into the platform one.
    platform = seeded.members["platform"][0]
    merge_copy(store, platform, CAROL, at=T0)
    hers = sorted([seeded.items["person:p1"].core.id, platform.core.id])
    answer = client.post("/v1/persons/p1/forget", json={}, headers=person_bearer(issuer, "p0"))
    probes = ("person:p1", *OUTSIDE)
    leaked = any(text.encode() in body for body in recorded.bodies for text in probes)
    assert not leaked
    # The positive control: the answer is the report, naming her items by id and counts.
    assert answer.status_code == 200, answer.text
    items = answer.json()["data"]["items"]
    assert sorted(view["item_id"] for view in items) == hers
    assert all(view["shown"] is False for view in items)
    [counted] = [view for view in items if view["item_id"] == platform.core.id]
    assert counted["co_contributor_count"] == 1
