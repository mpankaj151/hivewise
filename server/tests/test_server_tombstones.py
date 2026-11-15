"""Member-local tombstone sync: GET /v1/tombstones names a forgotten or retracted item's id only
to a person whose own audit rows record a copy of it they hold, and `kb push` and `kb harvest`
in remote mode remove this machine's copies of those items, on both stores.

kb push signs its sent_at from the wall clock, and both stores stamp a stone with the store's
clock, so this module's `clock` starts at the wall clock's now (`wall_clock`), and the store
and the context share it. Every session, key and token here is synthetic, and every check of
a planted secret or a keyed hash against text is a bare boolean computed first, so no failure
message prints it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient
from ulid import ULID

from hivewise_core.ingest import WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.keys import sign_items
from hivewise_core.records import Person, TombstoneKind
from hivewise_core.schema import Approval, Item, Scope, Status
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, BOB, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.wire import TombstonePage
from hivewise_harvester.harvest import load_status, save_status
from hivewise_harvester.push import REJECTED_DIR, PushBatch
from hivewise_harvester.remote import load_session, save_session
from hivewise_harvester.solo import PUSH_QUEUE_DIR, open_solo
from hivewise_server.context import ServerContext
from hivewise_server.routes.tombstones import TOMBSTONE_SYNC_LAG
from hivewise_server.testing import (
    MemberKb,
    UnclosedClient,
    agent_token,
    audit_rows,
    bearer,
    cli_enrol,
    cli_login,
    cross_scope_supersede,
    member_directory,
    person_bearer,
    point_harvest_sources,
    wall_clock,
)

TOMBSTONES = "/v1/tombstones"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
EPOCH_TEXT = "1970-01-01T00:00:00+00:00"
MINE = Scope(kind="person", id="p1")
NOT_FOUND = {"error": "not found"}
HUMANS_ONLY = {"error": "humans_only"}
BAD_SINCE = {"error": "ValueError", "detail": "since needs a time with a UTC offset"}
# The claim each kb push test's member adds, pushes and forgets.
CLAIM = "The cache TTL is 60 seconds."
REMOVED = "removed 1 local copies of forgotten items"


@pytest.fixture
def clock() -> FakeClock:
    """The wall clock's now, so kb push's wall-clock sent_at falls inside the push window."""
    return wall_clock()


def _forget_path(item_id: str) -> str:
    return f"/v1/items/{item_id}/forget"


def _retract_path(item_id: str) -> str:
    return f"/v1/items/{item_id}/retract"


def _rows(store: Store, item_id: str) -> list[tuple[str, str]]:
    """(action, actor) of every audit row on `item_id`."""
    return [(event.action, event.actor) for event in store.query_audit(item_id=item_id)]


def _approved(clock: FakeClock, claim: str, scope: Scope = MINE, **core: Any) -> Item:
    """An approved candidate alice authored, as review leaves it before the push signs it."""
    return make_item(
        Status.CANDIDATE,
        claim=claim,
        scope=scope,
        author=ALICE,
        approval=Approval(approver="p1", approved_at=clock.now),
        **core,
    )


def _pushed(store: Store, seeded: Seeded, ctx: ServerContext, item: Item) -> WriteResult:
    """p1's push of `item`, signed with p1's seeded key and ingested as the push route
    ingests it: as p1, with no candidate row on the server."""
    [signed] = sign_items([item], *seeded.keys["p1"])
    [result] = ingest(store, [signed], actor="p1", context=ctx.ingest_context())
    return result


def _no_keyed_hash(store: Store, text: str) -> None:
    """No keyed hash of any stone the store holds is in `text`: a bare boolean, computed
    before any equality over the same text."""
    hashes = [stone.keyed_hash for stone in store.tombstones_since(EPOCH)]
    leaked = any(keyed in text for keyed in hashes)
    assert not leaked


def test_tombstone_sync_names_only_the_callers_own_items(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    clock: FakeClock,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    ctx: ServerContext,
) -> None:
    p1, p2, root = (person_bearer(issuer, person) for person in ("p1", "p2", "p0"))

    def page(headers: dict[str, str]) -> TombstonePage:
        response = client.get(TOMBSTONES, params={"since": EPOCH_TEXT}, headers=headers)
        _no_keyed_hash(store, response.text)
        assert response.status_code == 200, response.text
        return TombstonePage.model_validate(response.json()["data"])

    def ids(headers: dict[str, str]) -> list[str]:
        return [entry.item_id for entry in page(headers).tombstones]

    # p1's written push of a person:p1 item, which p1 forgets: a stone under each of her keys.
    mine = _pushed(store, seeded, ctx, _approved(clock, "Alice's cache TTL is 60 seconds."))
    assert mine.outcome is WriteOutcome.WRITTEN
    # p2 tries to retract the platform item first: refused as an absent one, audited as p2.
    platform = seeded.items["team:platform"].core.id
    refused = client.post(_retract_path(platform), json={}, headers=p2)
    assert (refused.status_code, refused.json()) == (404, NOT_FOUND)
    assert ("refused_retract", "p2") in _rows(store, platform)
    forgot = client.post(_forget_path(mine.id), json={}, headers=p1)
    assert forgot.status_code == 200, forgot.text
    retracted = client.post(_retract_path(platform), json={}, headers=root)
    assert retracted.status_code == 200, retracted.text
    stones = store.tombstones_since(EPOCH)
    assert {stone.item_id for stone in stones} == {mine.id, platform}
    mine_stones = [stone for stone in stones if stone.item_id == mine.id]
    assert len(mine_stones) == 2
    clock.tick(minutes=6)

    since = len(store.query_audit())
    first = page(p1)
    [entry] = first.tombstones  # two stones, one entry: the earliest
    assert (entry.item_id, entry.kind) == (mine.id, TombstoneKind.FORGET)
    assert entry.time == min(stone.time for stone in mine_stones)
    assert first.until == clock.now - TOMBSTONE_SYNC_LAG
    # p2's audit rows never record a copy of the platform item: the refusal is no copy.
    assert ids(p2) == []
    # The positive control: root's own retraction names the platform item to root.
    assert [(e.item_id, e.kind) for e in page(root).tombstones] == [
        (platform, TombstoneKind.RETRACTION)
    ]
    assert audit_rows(store, since) == []  # a read writes nothing

    # p1's push supersedes p2's finance item across scopes: p1's supersede row names it.
    _, finance = cross_scope_supersede(store, seeded, clock)
    assert ("supersede", "p1") in _rows(store, finance)
    forgot = client.post(_forget_path(finance), json={}, headers=p2)
    assert forgot.status_code == 200, forgot.text
    clock.tick(minutes=6)
    assert finance not in ids(p1)
    assert finance in ids(p2)  # the positive control: p2's own forget

    # p1 pushes under the id of p2's own item, rejected id_conflict as p1, then p2 forgets it.
    theirs = make_item(
        Status.ACTIVE,
        claim="Bob's laptop runs the finance build.",
        scope=Scope(kind="person", id="p2"),
        author=BOB,
        approval=Approval(approver="p2", approved_at=clock.now),
    )
    store.insert([theirs], actor="seed")
    clash = _pushed(
        store, seeded, ctx, _approved(clock, "Alice names a taken id.", id=theirs.core.id)
    )
    assert (clash.outcome, clash.reason) == (WriteOutcome.REJECTED, "id_conflict")
    assert ("reject_id_conflict", "p1") in _rows(store, theirs.core.id)
    forgot = client.post(_forget_path(theirs.core.id), json={}, headers=p2)
    assert forgot.status_code == 200, forgot.text
    clock.tick(minutes=6)
    assert theirs.core.id not in ids(p1)
    assert theirs.core.id in ids(p2)

    # p1 pushes one claim twice, in two batches: the second merges, and p1 forgets that id.
    claim = "Alice's builds pin the toolchain."
    kept = _pushed(store, seeded, ctx, _approved(clock, claim))
    merged = _pushed(store, seeded, ctx, _approved(clock, claim))
    assert kept.outcome is WriteOutcome.WRITTEN
    assert (merged.outcome, merged.target_id) == (WriteOutcome.MERGED, kept.id)
    forgot = client.post(_forget_path(merged.id), json={}, headers=p1)
    assert forgot.status_code == 200, forgot.text
    assert forgot.json()["data"]["merged"] is True
    assert ("forget_merged", "p1") in _rows(store, merged.id)
    assert ("insert", "p1") not in _rows(store, merged.id)  # its own forget is its only row
    assert merged.id not in ids(p1)  # read at once: its stone is after `until`
    clock.tick(minutes=6)
    assert ids(p1) == [mine.id, merged.id]
    assert merged.id not in ids(p2)
    assert merged.id not in ids(root)

    # A since that is no time, or has no offset, or is missing: the one fixed 400.
    for params in ({"since": "2026-01-01"}, {"since": "garbage"}, {}):
        bad = client.get(TOMBSTONES, params=params, headers=p1)
        _no_keyed_hash(store, bad.text)
        assert (bad.status_code, bad.json()) == (400, BAD_SINCE), params

    # Alice's own agent is no person in person, refused before since is read.
    agent, record = agent_token(client, signed_in, "sub-p1")
    since = len(store.query_audit())
    for params in ({"since": EPOCH_TEXT}, {"since": "garbage"}):
        as_agent = client.get(TOMBSTONES, params=params, headers=bearer(agent))
        _no_keyed_hash(store, as_agent.text)
        assert (as_agent.status_code, as_agent.json()) == (403, HUMANS_ONLY)
    refusal = ("refused_tombstones", f"token:{record.token_id}", None, None)
    assert audit_rows(store, since) == [refusal, refusal]
    # The positive control for every keyed-hash check above: the store holds stones.
    assert store.tombstones_since(EPOCH) != []


# --- kb push and kb harvest in remote mode -----------------------------------------------------


def _member(
    client: TestClient,
    signed_in: Callable[..., Person],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> MemberKb:
    """Alice's member install, its key enrolled and alice signed in."""
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    alice = signed_in("sub-alice", name="Alice")
    kb = MemberKb(member_directory(tmp_path, alice), client)
    cli_enrol(kb, client, signed_in, "sub-alice")
    cli_login(kb, client, signed_in, "sub-alice")
    return kb


def _forgotten(kb: MemberKb, store: Store) -> Item:
    """kb add CLAIM, written on the server, then kb forget of it: the item as the server
    held it before the forget. Every kb add files its claim under no project, so the item
    never depends on where pytest runs."""
    [queued, pushed] = kb("add", CLAIM, "--project", "").stdout.splitlines()
    item_id = queued.removeprefix("queued ")
    assert pushed.startswith("pushed 1 batches: written 1,"), pushed
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    kb("forget", item_id)
    assert store.get(item_id, INGEST_READER) is None
    return item


def _plant_candidate(directory: Path, item: Item) -> None:
    """The item in this machine's review queue, unapproved and unsigned, as a candidate the
    server returned for review."""
    candidate = Item(core=item.core.model_copy(update={"approval": None}), status=Status.CANDIDATE)
    solo = open_solo(directory)
    try:
        solo.store.put_candidate(candidate)
    finally:
        solo.store.close()


def _plant_rejected(directory: Path, item: Item) -> Path:
    """The item, as it was sent, kept in push-queue/rejected: the file."""
    folder = directory / PUSH_QUEUE_DIR / REJECTED_DIR
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    sent = Item(
        core=item.core,
        signature=item.signature,
        signer_key_id=item.signer_key_id,
        status=Status.CANDIDATE,
    )
    batch = PushBatch(
        id=str(ULID()), key_id=item.signer_key_id or "", created_at=datetime.now(UTC), items=[sent]
    )
    path = folder / f"{batch.id}.json"
    path.write_text(batch.model_dump_json(indent=2) + "\n")
    return path


def _local_row(directory: Path, item_id: str) -> Item | None:
    solo = open_solo(directory)
    try:
        return solo.store.get(item_id, INGEST_READER)
    finally:
        solo.store.close()


def test_kb_push_removes_a_forgotten_items_local_candidate(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _member(client, signed_in, tmp_path, monkeypatch)
    item = _forgotten(kb, store)
    _plant_candidate(kb.directory, item)
    assert _local_row(kb.directory, item.core.id) is not None
    clock.tick(minutes=6)  # past TOMBSTONE_SYNC_LAG, inside the push window

    pushed = kb("push")
    assert pushed.stderr == ""
    assert REMOVED in pushed.stdout.splitlines()
    assert _local_row(kb.directory, item.core.id) is None


def test_kb_push_prunes_a_forgotten_id_from_returned_for_review(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _member(client, signed_in, tmp_path, monkeypatch)
    item = _forgotten(kb, store)
    _plant_candidate(kb.directory, item)
    # The id waits unapproved, so push_all's own record keeps it: only the sync prunes it.
    status = load_status(kb.directory)
    status.returned_for_review = [item.core.id]
    save_status(kb.directory, status)
    clock.tick(minutes=6)

    kb("push")
    after = load_status(kb.directory)
    assert after.returned_for_review == []
    assert after.tombstones_until is not None


def test_kb_push_json_keeps_stdout_parseable_with_a_removal(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _member(client, signed_in, tmp_path, monkeypatch)
    item = _forgotten(kb, store)
    kept = _plant_rejected(kb.directory, item)
    clock.tick(minutes=6)

    pushed = kb("push", "--json")
    report = json.loads(pushed.stdout)
    assert report["sent_batches"] == 0
    assert REMOVED not in pushed.stdout
    assert pushed.stderr.splitlines() == [REMOVED]
    assert not kept.exists()
    until = load_status(kb.directory).tombstones_until
    assert until is not None
    status = kb("status")
    assert f"tombstone sync: until {until.isoformat()}" in status.stdout.splitlines()
    as_json = json.loads(kb("status", "--json").stdout)
    assert as_json["tombstones_until"] == until.isoformat()
    keys = list(as_json)
    assert keys.index("tombstones_until") == keys.index("server") + 1


def test_kb_push_skips_the_sync_silently_without_a_session(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _member(client, signed_in, tmp_path, monkeypatch)
    kb("logout")

    pushed = kb("push")
    assert pushed.stderr == ""
    assert load_status(kb.directory).tombstones_until is None


def test_kb_push_reports_a_skipped_sync(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _member(client, signed_in, tmp_path, monkeypatch)
    saved = load_session(kb.directory)
    assert saved is not None
    value = saved.session
    altered = value[:-1] + ("A" if value[-1] != "A" else "B")
    save_session(kb.directory, saved.model_copy(update={"session": altered}))

    pushed = kb("push")  # the push stands: the sync changes no exit code
    # The leak check runs before any equality over the same text, so no failure message can
    # print either session value.
    leaked = any(each in text for each in (value, altered) for text in kb.printed)
    assert not leaked
    assert pushed.stderr.splitlines() == ["tombstone sync skipped (unauthenticated)"]
    assert load_status(kb.directory).tombstones_until is None


def test_kb_harvest_syncs_tombstones_except_on_dry_run(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _member(client, signed_in, tmp_path, monkeypatch)
    point_harvest_sources(kb.directory, tmp_path)
    item = _forgotten(kb, store)
    kept = _plant_rejected(kb.directory, item)
    clock.tick(minutes=6)

    dry = kb("harvest", "--dry-run")
    assert REMOVED not in dry.output
    assert kept.exists()
    assert load_status(kb.directory).tombstones_until is None

    harvested = kb("harvest")
    assert REMOVED in harvested.stdout.splitlines()
    assert not kept.exists()
    assert load_status(kb.directory).tombstones_until is not None
