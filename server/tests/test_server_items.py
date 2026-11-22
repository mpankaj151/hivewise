"""Erasure and key revocation over HTTP: POST /v1/items/{item_id}/forget and
/v1/items/{item_id}/retract, and `kb forget`, `kb retract`, `kb key list` and `kb key revoke`
from a member install in remote mode, on both stores.

Every session and key here is synthetic, and every check of a planted secret against text is
a bare boolean computed first, so no failure message prints it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.keys import generate_private_key, public_key_text, sign_items
from hivewise_core.records import Person
from hivewise_core.schema import Author, Item, LinkType, Scope, Source, Status, new_item_id
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, T0, make_item, make_key
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import ACME, CAROL, Seeded
from hivewise_core.wire import ErasureReportView, WithdrawalSummary
from hivewise_harvester.solo import open_solo
from hivewise_server.context import ServerContext
from hivewise_server.testing import (
    MemberKb,
    Recorded,
    UnclosedClient,
    agent_token,
    audit_rows,
    bearer,
    cli_enrol,
    cli_login,
    member_directory,
    person_bearer,
)

MINE = Scope(kind="person", id="p1")
# A well-formed id no row or merged entry has.
ABSENT = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
# A synthetic AKIA-shaped key, which redaction masks as [REDACTED:aws-key].
PLANTED = "AKIASYNTHETIC0000008"
MASKED = "[REDACTED:aws-key]"
NOT_FOUND = {"error": "not found"}
HUMANS_ONLY = {"error": "humans_only"}
# What a remote forget and retract print on stderr after withdrawing this machine's copy
# alone (ruling T9-2).
FORGOT_HERE_ONLY = "forgot on this machine only: the server holds no such item for you"
RETRACTED_HERE_ONLY = "retracted on this machine only: the server holds no such item for you"
# The offset message kb key revoke exits 2 with.
NEEDS_OFFSET = "--compromised-since needs a time with a UTC offset, e.g. 2026-10-27T09:00:00+00:00"


def _forget_path(item_id: str) -> str:
    return f"/v1/items/{item_id}/forget"


def _retract_path(item_id: str) -> str:
    return f"/v1/items/{item_id}/retract"


def _stored(store: Store, item_id: str) -> Item:
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    return item


def _kept(store: Store, claim: str, *, scope: Scope = MINE, author: Author = ALICE) -> Item:
    """A fresh active item, as the store holds it."""
    item = make_item(claim=claim, scope=scope, author=author)
    store.insert([item], actor="test")
    return _stored(store, item.core.id)


def _summary(item_id: str, **fields: object) -> dict[str, object]:
    """The `data` of a withdrawal answer: nothing done unless `fields` says so."""
    base: dict[str, object] = {
        "item_id": item_id,
        "merged": False,
        "merged_into": None,
        "tombstones": 0,
        "unlinked": 0,
        "restored": [],
        "rechecked": 0,
        "notified": 0,
        "deferred": 0,
    }
    return {"data": WithdrawalSummary.model_validate({**base, **fields}).model_dump(mode="json")}


def _merged(store: Store, target: Item, author: Author) -> str:
    """A merged entry of the author's copy of the target's claim, as ingest's merge writes
    one; the merged item's id, which has no row."""
    item_id = new_item_id()
    source = Source(
        type="session",
        link=f"https://example.test/{item_id}",
        excerpt=f"{author.display_name} said so",
        captured_at=T0,
    )
    store.merge(
        target.core.id,
        item_id,
        [source],
        author.person_id,
        author=author,
        content_hash=target.content_hash,
        actor="test",
    )
    assert store.get(item_id, INGEST_READER) is None
    return item_id


def test_forget_and_retract_over_http_follow_the_erasure_authority(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    ctx: ServerContext,
) -> None:
    alice = person_bearer(issuer, "p1")
    mine = seeded.items[str(MINE)]
    platform = seeded.items["team:platform"]

    # Alice forgets her own person:p1 item: a stone under each of her two keys.
    forgot = client.post(_forget_path(mine.core.id), json={}, headers=alice)
    assert forgot.status_code == 200, forgot.text
    assert forgot.json()["data"]["summary"] == _summary(mine.core.id, tombstones=2)["data"]
    assert store.get(mine.core.id, INGEST_READER) is None

    # A re-ingest of that claim by alice, signed by her seeded key, is blocked.
    copy = make_item(Status.CANDIDATE, claim=mine.core.claim, scope=MINE, author=ALICE)
    store.put_candidate(copy)
    approved = store.approve(copy.core.id, "p1")
    [signed] = sign_items([approved], *seeded.keys["p1"])
    [result] = ingest(store, [signed], actor="p1", context=ctx.ingest_context())
    assert result.outcome is WriteOutcome.BLOCKED

    # Bob is not its author, a listed expert or an admin: answered as an absent item.
    since = len(store.query_audit())
    refused = client.post(
        _retract_path(platform.core.id), json={}, headers=person_bearer(issuer, "p2")
    )
    assert (refused.status_code, refused.json()) == (404, NOT_FOUND)
    assert audit_rows(store, since) == [("refused_retract", "p2", platform.core.id, None)]
    assert _stored(store, platform.core.id).status is Status.DISPUTED

    # Root, the admin, retracts it.
    retracted = client.post(
        _retract_path(platform.core.id), json={}, headers=person_bearer(issuer, "p0")
    )
    assert retracted.status_code == 200, retracted.text
    assert retracted.json() == _summary(platform.core.id)
    assert _stored(store, platform.core.id).status is Status.RETRACTED

    # --everyone needs a listed expert or an admin, even from the item's author.
    second = _kept(store, "Alice reviews on Fridays.")
    since = len(store.query_audit())
    everyone = client.post(_forget_path(second.core.id), json={"everyone": True}, headers=alice)
    assert (everyone.status_code, everyone.json()) == (404, NOT_FOUND)
    assert audit_rows(store, since) == [("refused_forget", "p1", second.core.id, None)]
    assert _stored(store, second.core.id) == second

    # Alice's own agent is not alice in person; a body that is not a bool is refused.
    agent, record = agent_token(client, signed_in, "sub-p1")
    since = len(store.query_audit())
    as_agent = client.post(_forget_path(second.core.id), json={}, headers=bearer(agent))
    assert (as_agent.status_code, as_agent.json()) == (403, HUMANS_ONLY)
    assert audit_rows(store, since) == [
        ("refused_forget", f"token:{record.token_id}", None, second.core.id)
    ]
    since = len(store.query_audit())
    maybe = client.post(_forget_path(second.core.id), json={"everyone": "maybe"}, headers=alice)
    assert (maybe.status_code, maybe.json()) == (400, {"error": "ValidationError"})
    assert audit_rows(store, since) == []
    assert _stored(store, second.core.id) == second

    # A path id that is no id, and one no row or entry has, answer alike, before any store
    # call.
    since = len(store.query_audit())
    for path in (_forget_path, _retract_path):
        for target in ("not-an-item", ABSENT):
            missing = client.post(path(target), json={}, headers=alice)
            assert (missing.status_code, missing.json()) == (404, NOT_FOUND), target
    assert audit_rows(store, since) == []


def test_forget_names_the_merge_target_only_after_authority_passes(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer
) -> None:
    alice = person_bearer(issuer, "p1")
    target = seeded.items["team:platform"]
    entry = _merged(store, target, ALICE)

    # Bob may not erase alice's entry: answered as an absent id, naming no id.
    since = len(store.query_audit())
    refused = client.post(_forget_path(entry), json={}, headers=person_bearer(issuer, "p2"))
    assert (refused.status_code, refused.json()) == (404, NOT_FOUND)
    assert audit_rows(store, since) == [("refused_forget", "p2", entry, None)]
    assert store.merged_entry(entry) is not None

    # Alice, its author, reads team:platform, so the answer names the target.
    forgot = client.post(_forget_path(entry), json={}, headers=alice)
    assert forgot.status_code == 200, forgot.text
    assert (
        forgot.json()["data"]["summary"]
        == _summary(entry, merged=True, merged_into=target.core.id, tombstones=2)["data"]
    )
    assert store.merged_entry(entry) is None

    # A retraction on a merged id is answered the same way. Carol's entry, since a retraction
    # stone never replaces the forget stones alice's keys now hold at this claim.
    retracted_entry = _merged(store, target, CAROL)
    retracted = client.post(
        _retract_path(retracted_entry), json={}, headers=person_bearer(issuer, "p3")
    )
    assert retracted.status_code == 200, retracted.text
    assert retracted.json() == _summary(
        retracted_entry, merged=True, merged_into=target.core.id, tombstones=2
    )

    # Once alice has left team:platform she may still erase her entry, but the answer does
    # not name a target in a scope she no longer reads.
    later = _merged(store, target, ALICE)
    moved = client.patch("/v1/persons/p1", json={"teams": []}, headers=person_bearer(issuer, "p0"))
    assert moved.status_code == 200, moved.text
    left = client.post(_forget_path(later), json={}, headers=alice)
    assert left.status_code == 200, left.text
    assert left.json()["data"]["summary"] == _summary(later, merged=True, tombstones=2)["data"]
    named = target.core.id in left.text
    assert not named
    assert store.merged_entry(later) is None


def test_a_summary_names_only_readable_restored_ids(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer
) -> None:
    root = person_bearer(issuer, "p0")
    moved = client.patch("/v1/persons/p0", json={"org": "acme"}, headers=root)
    assert moved.status_code == 200, moved.text

    # An org:acme item supersedes alice's person:p1 item across scopes, the link stored on the
    # narrower item.
    mine = seeded.items[str(MINE)]
    org = _kept(store, "Acme deploys from the release branch.", scope=ACME, author=CAROL)
    store.update_state(mine.core.id, status=Status.SUPERSEDED, actor="test")
    store.link(mine.core.id, LinkType.SUPERSEDED_BY, org.core.id, actor="test")

    # Root reads org:acme, not person:p1: alice's item is restored and re-checked, and the
    # answer names it nowhere and counts it in no list.
    forgot = client.post(_forget_path(org.core.id), json={}, headers=root)
    assert forgot.status_code == 200, forgot.text
    assert (
        forgot.json()["data"]["summary"] == _summary(org.core.id, tombstones=2, unlinked=1)["data"]
    )
    assert _stored(store, mine.core.id).status is Status.ACTIVE
    named = mine.core.id in forgot.text
    assert not named

    # The positive control: alice forgets a superseder in her own scope, and reads the
    # item it restores.
    older = _kept(store, "Alice's builds run nightly.")
    newer = _kept(store, "Alice's builds run hourly.")
    store.update_state(older.core.id, status=Status.SUPERSEDED, actor="test")
    store.link(newer.core.id, LinkType.SUPERSEDES, older.core.id, actor="test")
    own = client.post(_forget_path(newer.core.id), json={}, headers=person_bearer(issuer, "p1"))
    assert own.status_code == 200, own.text
    expected = _summary(
        newer.core.id, tombstones=2, unlinked=1, restored=[older.core.id], rechecked=1
    )
    assert own.json()["data"]["summary"] == expected["data"]
    assert _stored(store, older.core.id).status is Status.ACTIVE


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


def test_remote_forget_retract_and_keys_from_the_member_cli(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    alice = signed_in("sub-alice", name="Alice")
    kb = MemberKb(member_directory(tmp_path, alice), client, recorded)
    cli_login(kb, client, signed_in, "sub-alice")
    key_id = cli_enrol(kb, client, signed_in, "sub-alice")
    # Put in directly, signed by no key: a pushed item would be ingested at the clock's T0,
    # after the compromise time below, so the revoke would hold it.
    author = Author(person_id=alice.person_id, display_name="Alice", harvester_id="h-alice")
    scope = Scope(kind="person", id=alice.person_id)
    items = [
        make_item(Status.ACTIVE, claim=claim, scope=scope, author=author)
        for claim in ("Alice's laptop runs the nightly build.", "Alice pairs on Tuesdays.")
    ]
    store.insert(items, actor="test")
    assert all(_stored(store, item.core.id).signer_key_id is None for item in items)

    # kb key list: the local columns, from the server's records.
    record = store.get_key(key_id)
    assert record is not None
    assert kb("key", "list").stdout.splitlines() == [
        f"{key_id}  {record.device_label}  enrolled {record.enrolled_at.isoformat()}  "
        "revoked -  compromised-since -"
    ]

    # An offset-less --compromised-since is the usage check, exit 2, before any request.
    sent = len(kb.requests)
    naive = kb("key", "revoke", key_id, "--compromised-since", "2026-01-01", code=2)
    assert naive.stderr.splitlines() == [NEEDS_OFFSET]
    assert len(kb.requests) == sent

    # kb key revoke: the reason leaves the machine redacted, and this device's key is named.
    revoked = kb(
        "key",
        "revoke",
        key_id,
        "--compromised-since",
        "2026-01-01T00:00:00+00:00",
        "--reason",
        f"lost laptop\n{PLANTED}",
    )
    # Each leak check runs before any equality over the same text, so no failure message can
    # print the planted key.
    leaked = PLANTED in revoked.output
    assert not leaked
    assert revoked.stdout.splitlines() == [
        f"revoked {key_id}; held 0 items, removed 0 merged entries",
        "this device's key is revoked; run kb enrol",
    ]
    stored_key = store.get_key(key_id)
    assert stored_key is not None and stored_key.revoked_at is not None
    leaked = PLANTED in (stored_key.reason or "")
    assert not leaked
    assert stored_key.reason == f"lost laptop {MASKED}"
    reasons = _bodies_holding(recorded, "reason")
    assert any(MASKED in body for body in reasons)  # the positive control: it was recorded
    leaked = any(PLANTED in body.decode(errors="replace") for body in recorded.request_bodies)
    assert not leaked
    assert json.loads(reasons[-1]) == {
        "compromised_since": "2026-01-01T00:00:00+00:00",
        "reason": f"lost laptop {MASKED}",
    }
    [listed] = json.loads(kb("key", "list", "--json").stdout)
    assert listed["key_id"] == key_id and listed["revoked_at"] is not None
    assert "public_key" not in listed
    absent_key = kb("key", "revoke", "k-absent", code=1)
    assert absent_key.stderr.splitlines() == ["not found: k-absent"]
    # Another key of hers is not this device's, so kb enrol is not named.
    other = make_key(alice.person_id, public_key=public_key_text(generate_private_key()))
    store.put_key(other, actor="test")
    assert kb("key", "revoke", other.key_id).stdout.splitlines() == [
        f"revoked {other.key_id}; held 0 items, removed 0 merged entries"
    ]

    # kb forget and kb retract print the local lines.
    forgotten, retracted = (item.core.id for item in items)
    assert kb("forget", forgotten).stdout.splitlines()[0] == (
        f"forgot {forgotten}: 2 tombstones, 0 links removed, restored nothing, rechecked 0, "
        "notified 0"
    )
    assert store.get(forgotten, INGEST_READER) is None
    assert kb("retract", retracted).stdout.splitlines() == [
        f"retracted {retracted}: 0 links removed, restored nothing, rechecked 0, notified 0"
    ]
    assert _stored(store, retracted).status is Status.RETRACTED
    absent = kb("retract", ABSENT, code=1)
    assert absent.stderr.splitlines() == [f"not found: {ABSENT}"]

    # Every remote command went as alice's session, never a bearer.
    paths = {path for path, _ in kb.requests}
    assert {
        "/v1/keys",
        f"/v1/keys/{key_id}/revoke",
        _forget_path(forgotten),
        _retract_path(retracted),
    } <= paths
    for path, names in kb.requests:
        if path.startswith(("/v1/keys", "/v1/items")) and not path.endswith("/status"):
            assert "cookie" in names and "authorization" not in names


def test_remote_forget_and_retract_erase_a_pre_team_local_item(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member's pre-team items live only in their own store: when the server answers not
    found, kb forget and kb retract erase them there, as the local path does, with no
    further request. An id held in neither place is still not found, and a server-held id
    goes to the server alone."""
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    alice = signed_in("sub-alice", name="Alice")
    directory = member_directory(tmp_path, alice)
    kb = MemberKb(directory, client, recorded)
    cli_login(kb, client, signed_in, "sub-alice")
    author = Author(person_id=alice.person_id, display_name="Alice", harvester_id="h-alice")
    scope = Scope(kind="person", id=alice.person_id)
    claims = ("Alice's laptop runs the nightly build.", "Alice pairs on Tuesdays.")
    forgotten, retracted = (
        make_item(Status.ACTIVE, claim=claim, scope=scope, author=author) for claim in claims
    )
    # The server's item, and this machine's copy of it under the same id.
    held = make_item(Status.ACTIVE, claim="Alice reviews on Fridays.", scope=scope, author=author)
    store.insert([held], actor="test")
    local = open_solo(directory)
    try:
        local.store.insert([forgotten, retracted, held], actor="test")
    finally:
        local.store.close()

    def sent(item_id: str) -> list[str]:
        """The item paths this call sent for `item_id`."""
        return [path for path, _ in kb.requests if item_id in path]

    # A pre-team local item, unknown to the server, is forgotten here: the local lines, and
    # the local erasure audited as the local path audits it.
    since = len(kb.requests)
    out = kb("forget", forgotten.core.id)
    assert out.stdout.splitlines()[0] == (
        f"forgot {forgotten.core.id}: 2 tombstones, 0 links removed, restored nothing, "
        "rechecked 0, notified 0"
    )
    assert out.stderr.splitlines()[-1] == FORGOT_HERE_ONLY
    assert [path for path, _ in kb.requests[since:]] == [_forget_path(forgotten.core.id)]
    local = open_solo(directory)
    try:
        assert local.store.get(forgotten.core.id, INGEST_READER) is None
        actions = [e.action for e in local.store.query_audit(item_id=forgotten.core.id)]
        stored = local.store.get(retracted.core.id, INGEST_READER)
        assert stored is not None and stored.status is Status.ACTIVE
    finally:
        local.store.close()
    assert "forget" in actions

    since = len(kb.requests)
    out = kb("retract", retracted.core.id)
    assert out.stdout.splitlines() == [
        f"retracted {retracted.core.id}: 0 links removed, restored nothing, rechecked 0, notified 0"
    ]
    assert out.stderr.splitlines()[-1] == RETRACTED_HERE_ONLY
    assert [path for path, _ in kb.requests[since:]] == [_retract_path(retracted.core.id)]

    # An id held in neither place keeps the server's not found, after one request each.
    for command, path in (("forget", _forget_path(ABSENT)), ("retract", _retract_path(ABSENT))):
        since = len(kb.requests)
        absent = kb(command, ABSENT, code=1)
        assert absent.stderr.splitlines() == [f"not found: {ABSENT}"]
        assert [each for each, _ in kb.requests[since:]] == [path]

    # A server-held id goes to the server only: its local copy is left as it was.
    out = kb("forget", held.core.id)
    assert out.stdout.splitlines()[0].startswith(f"forgot {held.core.id}: ")
    assert store.get(held.core.id, INGEST_READER) is None
    assert sent(held.core.id) == [_forget_path(held.core.id)]
    local = open_solo(directory)
    try:
        copy = local.store.get(held.core.id, INGEST_READER)
        status = None if copy is None else copy.status
        retracted_row = local.store.get(retracted.core.id, INGEST_READER)
    finally:
        local.store.close()
    assert status is Status.ACTIVE
    assert retracted_row is not None and retracted_row.status is Status.RETRACTED


def test_a_refused_remote_forget_erases_only_this_machines_copy(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server holds the id in a scope the member may not erase, so it answers 404, and
    this machine holds a copy: the copy is erased, the server's row stands, and stderr's
    last line says the erasure was this machine's alone, so stdout stays the report."""
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    alice = signed_in("sub-alice", name="Alice")
    directory = member_directory(tmp_path, alice)
    kb = MemberKb(directory, client, recorded)
    cli_login(kb, client, signed_in, "sub-alice")
    finance = Scope(kind="team", id="finance")
    bob = Author(person_id="p2", display_name="Bob", harvester_id="h2")
    plain, as_json = (
        make_item(Status.ACTIVE, claim=claim, scope=finance, author=bob)
        for claim in ("Finance closes on the fifth.", "Finance pays on Fridays.")
    )
    store.insert([plain, as_json], actor="test")
    local = open_solo(directory)
    try:
        local.store.insert([plain, as_json], actor="test")
    finally:
        local.store.close()

    out = kb("forget", plain.core.id)
    assert out.stdout.splitlines()[0].startswith(f"forgot {plain.core.id}: 2 tombstones, ")
    assert out.stderr.splitlines()[-1] == FORGOT_HERE_ONLY
    out = kb("forget", as_json.core.id, "--json")
    report = ErasureReportView.model_validate_json(out.stdout)
    assert (report.command, report.subject) == ("forget", as_json.core.id)
    assert out.stderr.splitlines()[-1] == FORGOT_HERE_ONLY

    assert [path for path, _ in kb.requests if "/v1/items/" in path] == [
        _forget_path(plain.core.id),
        _forget_path(as_json.core.id),
    ]
    for item in (plain, as_json):
        assert store.get(item.core.id, INGEST_READER) is not None  # the server's row stands
    local = open_solo(directory)
    try:
        copies = [local.store.get(item.core.id, INGEST_READER) for item in (plain, as_json)]
    finally:
        local.store.close()
    assert copies == [None, None]
