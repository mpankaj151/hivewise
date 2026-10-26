"""The ingest write path: tombstone check, exact-duplicate merge and write of approved items."""

from collections.abc import Iterator, Sequence
from typing import Any

import pytest

from hivewise_core.errors import CandidateError, StoreError
from hivewise_core.ingest import WriteOutcome, WriteResult, tombstoned, write_approved
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import TombstoneKind, keyed_hash
from hivewise_core.schema import Author, Item, Source, Status, new_item_id
from hivewise_core.store import InsertResult, Store
from hivewise_core.testing.factories import ALICE, BOB, PLATFORM, T0, FakeClock, make_item
from hivewise_sqlite.store import SqliteStore


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest) -> Iterator[Store]:
    embedder, clock = FakeEmbedder(dimension=64), FakeClock()
    if request.param == "memory":
        yield MemoryStore(embedder, clock=clock)
        return
    sqlite = SqliteStore(":memory:", embedder, clock=clock)
    yield sqlite
    sqlite.close()


def approved(store: Store, **core_overrides: Any) -> Item:
    """A candidate put into the store and approved by its author, as review would leave it."""
    candidate = make_item(Status.CANDIDATE, **core_overrides)
    store.put_candidate(candidate)
    author = candidate.core.author
    return store.approve(candidate.core.id, author.person_id or author.harvester_id)


def test_write_approved_writes_a_new_item_active(store: Store) -> None:
    item = approved(store)
    assert write_approved(store, [item], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.WRITTEN)
    ]
    got = store.get(item.core.id, PLATFORM)
    assert got is not None and got.status == Status.ACTIVE
    assert got.core == item.core and got.core.approval is not None
    assert store.list_candidates("p1") == []


@pytest.mark.parametrize(
    ("author", "corroborators"), [(ALICE, []), (BOB, ["p2"])], ids=["same-author", "other-author"]
)
def test_write_approved_merges_an_exact_duplicate_and_discards_the_candidate(
    store: Store, author: Author, corroborators: list[str]
) -> None:
    target = make_item()
    store.insert([target], actor="ingest")
    source = Source(type="session", link="session://2", excerpt="tuesday deploys", captured_at=T0)
    dup = approved(store, claim="deploys happen on TUESDAY", author=author, sources=[source])
    assert dup.content_hash == target.content_hash

    assert write_approved(store, [dup], actor="p1") == [
        WriteResult(id=dup.core.id, outcome=WriteOutcome.MERGED, target_id=target.core.id)
    ]
    got = store.get(target.core.id, PLATFORM)
    assert got is not None and got.status == Status.ACTIVE
    assert [(m.item_id, m.author, m.content_hash, m.source) for m in got.merged_sources] == [
        (dup.core.id, author, dup.content_hash, source)
    ]
    assert [c.person_id for c in got.corroborated_by] == corroborators
    assert store.get(dup.core.id, PLATFORM) is None
    assert store.list_candidates(author.person_id or "") == []


def test_write_approved_merges_into_the_lowest_id_when_several_match(store: Store) -> None:
    first, second = sorted([make_item(), make_item()], key=lambda i: i.core.id)
    store.insert([second, first], actor="ingest")
    dup = approved(store, author=BOB)
    [result] = write_approved(store, [dup], actor="p2")
    assert result.outcome == WriteOutcome.MERGED and result.target_id == first.core.id


@pytest.mark.parametrize(
    "key", ["person:p1", "name:alice", None], ids=["person", "name", "everyone"]
)
def test_write_approved_blocks_tombstoned_claims_under_all_three_keys(
    store: Store, key: str | None
) -> None:
    item = approved(store)
    secret = store.get_meta().secret
    store.put_tombstone(
        new_item_id(), keyed_hash(secret, item.content_hash, "person:p2"), TombstoneKind.FORGET
    )
    assert not tombstoned(store, item)  # another author's tombstone does not block Alice
    store.put_tombstone(
        new_item_id(), keyed_hash(secret, item.content_hash, key), TombstoneKind.FORGET
    )
    assert tombstoned(store, item)

    assert write_approved(store, [item], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone")
    ]
    assert store.get(item.core.id, PLATFORM) is None
    assert store.list_candidates("p1") == []
    assert store.find_by_content_hash(item.content_hash, "team:platform") == []


def test_write_approved_refuses_unapproved_candidates(store: Store) -> None:
    good = approved(store)
    unapproved = make_item(Status.CANDIDATE, claim="Releases freeze on Friday.")
    store.put_candidate(unapproved)
    active = make_item(claim="On-call rotates weekly.")
    for bad in (unapproved, active):
        with pytest.raises(CandidateError) as raised:
            write_approved(store, [good, bad], actor="p1")
        assert bad.core.id in str(raised.value) and bad.core.claim not in str(raised.value)
    # Validation runs before any write, so the approved item ahead of the bad one is untouched.
    pending = {c.core.id: c for c in store.list_candidates("p1")}
    assert set(pending) == {good.core.id, unapproved.core.id}
    assert pending[good.core.id].core.approval is not None
    assert store.get(active.core.id, PLATFORM) is None


def test_write_approved_resend_is_noop(store: Store) -> None:
    item = approved(store)
    write_approved(store, [item], actor="p1")
    assert write_approved(store, [item], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.NOOP)
    ]
    [live] = store.find_by_content_hash(item.content_hash, "team:platform")
    assert live.core.id == item.core.id and live.merged_sources == []


def test_write_approved_reports_an_insert_rejection(store: Store) -> None:
    item = approved(store)
    changed = item.model_copy(update={"core": item.core.model_copy(update={"topics": ["other"]})})
    assert write_approved(store, [changed], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.REJECTED, reason="id_conflict")
    ]
    # A rejection is final, so the candidate is discarded and never shows as pending write.
    assert store.list_candidates("p1") == []
    assert store.get(item.core.id, PLATFORM) is None


def test_insert_failure_leaves_the_candidate_approved(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second, third = (
        approved(store, claim=claim)
        for claim in (
            "Deploys happen on Tuesday.",
            "Releases freeze on Friday.",
            "CI runs nightly.",
        )
    )
    real_insert = store.insert

    def failing_insert(items: Sequence[Item], *, actor: str) -> list[InsertResult]:
        if any(i.core.id == second.core.id for i in items):
            raise StoreError("the embedder is unreachable")
        return real_insert(items, actor=actor)

    monkeypatch.setattr(store, "insert", failing_insert)
    with pytest.raises(StoreError, match="unreachable"):
        write_approved(store, [first, second, third], actor="p1")
    written = store.get(first.core.id, PLATFORM)
    assert written is not None and written.status == Status.ACTIVE
    pending = {c.core.id: c for c in store.list_candidates("p1")}
    assert set(pending) == {second.core.id, third.core.id}
    assert all(c.core.approval is not None for c in pending.values())

    # The queue retries the pending writes once the failure clears.
    monkeypatch.undo()
    assert [r.outcome for r in write_approved(store, [second, third], actor="p1")] == [
        WriteOutcome.WRITTEN,
        WriteOutcome.WRITTEN,
    ]
