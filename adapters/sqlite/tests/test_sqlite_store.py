import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from hivewise_core.errors import CandidateError, StoreError
from hivewise_core.ingest_context import tombstoned
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import AuditEvent, TombstoneKind
from hivewise_core.schema import LIVE_STATUSES, Status
from hivewise_core.store import InsertOutcome, SearchQuery, Store
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import SOLO, FakeClock, make_item
from hivewise_core.testing.portability import (
    forgotten_claim,
    keyed_under_secret_of,
    restore_under_secret_of,
    same_secret,
    seed_everything,
)
from hivewise_sqlite.store import SqliteStore


class TestSqliteStoreOnDisk(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock, tmp_path: Path) -> Store:
        return SqliteStore(tmp_path / "kb.sqlite", embedder, clock=clock)


class TestSqliteStoreInMemory(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> Store:
        return SqliteStore(":memory:", embedder, clock=clock)


def test_reopen_sees_the_same_items(tmp_path: Path) -> None:
    from hivewise_core.store import SearchQuery
    from hivewise_core.testing.factories import SOLO, make_item

    path = tmp_path / "kb.sqlite"
    first = SqliteStore(path, FakeEmbedder(16))
    item = make_item()
    first.insert([item], actor="ingest")
    # Read before the close: get_meta reads the KB secret from the file each time.
    meta = first.get_meta()
    first.close()
    second = SqliteStore(path, FakeEmbedder(16))
    assert second.get(item.core.id, SOLO) is not None
    assert [h.item.core.id for h in second.search(SearchQuery(text=item.core.claim), SOLO)] == [
        item.core.id
    ]
    assert second.get_meta() == meta


def test_find_by_content_hash_returns_live_items_in_the_scope_only() -> None:
    from hivewise_core.schema import Scope, Status
    from hivewise_core.testing.factories import make_item

    store = SqliteStore(":memory:", FakeEmbedder(16))
    platform = Scope(kind="team", id="platform")
    live = make_item(scope=platform)
    elsewhere = make_item(scope=Scope(kind="team", id="finance"))
    superseded = make_item(Status.SUPERSEDED, scope=platform)
    store.insert([live, elsewhere, superseded], actor="ingest")
    assert live.content_hash == superseded.content_hash
    found = store.find_by_content_hash(live.content_hash, str(platform))
    assert [item.core.id for item in found] == [live.core.id]


def test_zero_norm_query_has_no_vector_hits() -> None:
    # vec0 reports a NULL cosine distance for a zero vector; the memory store's cosine is 0.
    from hivewise_core.store import SearchQuery
    from hivewise_core.testing.factories import SOLO, make_item

    store = SqliteStore(":memory:", FakeEmbedder(16))
    store.insert([make_item()], actor="ingest")
    assert store.search(SearchQuery(vector=[0.0] * 16), SOLO) == []
    assert store.search(SearchQuery(text="..."), SOLO) == []


def _file_bytes(path: Path) -> bytes:
    """The database file plus any WAL sidecar left behind, as one byte string."""
    wal = path.with_name(path.name + "-wal")
    return path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")


def test_forget_leaves_no_claim_text_in_the_file(tmp_path: Path) -> None:
    from hivewise_core.testing.factories import make_item

    path = tmp_path / "kb.sqlite"
    token = "zebrafish-quantum-7731"
    item = make_item(claim=f"The {token} cluster deploys on Tuesday.")
    store = SqliteStore(path, FakeEmbedder(16))
    store.insert([item], actor="ingest")
    store.close()
    before = _file_bytes(path)
    # The whole token proves the row text is there; "zebrafish" alone is an FTS5 index term.
    assert token.encode() in before and b"zebrafish" in before
    store = SqliteStore(path, FakeEmbedder(16))
    store.forget(item.core.id, actor="p1")
    store.close()
    after = _file_bytes(path)
    assert token.encode() not in after
    assert b"zebrafish" not in after


def test_concurrent_put_candidate_same_id_is_a_candidate_error_not_integrity_error(
    tmp_path: Path,
) -> None:
    path = tmp_path / "kb.sqlite"
    # Opened first so the thread's open finds the schema and never races the migrations.
    second = SqliteStore(path, FakeEmbedder(16))
    item = make_item(Status.CANDIDATE)
    gate = threading.Event()
    entered = threading.Event()

    def put_first() -> None:
        # A sqlite3 connection belongs to the thread that made it, so this thread opens its own.
        first = SqliteStore(path, FakeEmbedder(16))
        original = first._write

        def slow_write(*args: Any, **kwargs: Any) -> None:
            entered.set()
            gate.wait(5)
            original(*args, **kwargs)

        first._write = slow_write  # type: ignore[method-assign]
        try:
            first.put_candidate(item)
        finally:
            first.close()

    t = threading.Thread(target=put_first)
    t.start()
    # The first put is now inside _write, past its existence check.
    assert entered.wait(5)
    with pytest.raises(CandidateError):
        gate.set()
        second.put_candidate(item)
    t.join(5)
    assert not t.is_alive()
    assert second.get(item.core.id, SOLO) is not None


class _OutsideTransactionEmbedder(FakeEmbedder):
    """Counts the texts it embeds and fails if the store's connection is inside a transaction."""

    def __init__(self, dimension: int) -> None:
        super().__init__(dimension)
        self.conn: sqlite3.Connection | None = None
        self.texts = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        assert self.conn is not None and not self.conn.in_transaction, "embedded under the lock"
        self.texts += len(texts)
        return super().embed(texts)


def _vector_hits(store: SqliteStore, claim: str) -> list[str]:
    [query] = FakeEmbedder(16).embed([claim])
    return [h.item.core.id for h in store.search(SearchQuery(vector=query), SOLO)]


def test_insert_embeds_outside_the_write_lock_and_never_for_a_promotion(tmp_path: Path) -> None:
    embedder = _OutsideTransactionEmbedder(16)
    store = SqliteStore(tmp_path / "kb.sqlite", embedder)
    embedder.conn = store._conn
    cand = make_item(Status.CANDIDATE, claim="Deploys freeze in December.")
    store.put_candidate(cand)
    approved = store.approve(cand.core.id, "p1")
    created = make_item(claim="Releases ship on Thursday.")
    before = embedder.texts
    results = store.insert(
        [approved.model_copy(update={"status": Status.ACTIVE}), created], actor="ingest"
    )
    assert [r.outcome for r in results] == [InsertOutcome.PROMOTED, InsertOutcome.CREATED]
    # Only the created claim is embedded. The promoted row's canonical bytes equal the stored
    # ones, so it keeps the vector put_candidate wrote.
    assert embedder.texts == before + 1
    assert cand.core.id in _vector_hits(store, cand.core.claim)
    assert created.core.id in _vector_hits(store, created.core.claim)


def test_insert_embeds_under_the_lock_only_a_row_another_writer_removed(tmp_path: Path) -> None:
    path = tmp_path / "kb.sqlite"
    store = SqliteStore(path, FakeEmbedder(16))
    other = SqliteStore(path, FakeEmbedder(16))
    item = make_item(claim="Releases ship on Thursday.")
    store.insert([item], actor="ingest")
    original_tx = store._tx

    def forget_then_tx() -> Any:
        # Between insert's planning pass and its transaction, another writer erases the row,
        # so the first pass planned a no-op and embedded nothing.
        other.forget(item.core.id, actor="p1")
        return original_tx()

    store._tx = forget_then_tx  # type: ignore[method-assign]
    [result] = store.insert([item], actor="ingest")
    assert result.outcome == InsertOutcome.CREATED
    assert _vector_hits(store, item.core.claim) == [item.core.id]


def test_a_lock_wait_that_runs_out_is_a_store_error(tmp_path: Path) -> None:
    path = tmp_path / "kb.sqlite"
    holder = SqliteStore(path, FakeEmbedder(16))
    waiter = SqliteStore(path, FakeEmbedder(16))
    waiter._conn.execute("PRAGMA busy_timeout = 100")
    item = make_item(Status.CANDIDATE)
    holder._conn.execute("BEGIN IMMEDIATE")
    try:
        # Anchored: the message names the exception type and carries no SQL.
        with pytest.raises(StoreError, match=r"^knowledge base is busy: OperationalError$"):
            waiter.put_candidate(item)
    finally:
        holder._conn.rollback()
    # The refused call left no transaction open, so the next write goes through.
    waiter.put_candidate(item)
    assert waiter.get(item.core.id, SOLO) is not None


def test_a_forget_on_another_connection_never_lands_inside_a_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    path = tmp_path / "kb.sqlite"
    a = SqliteStore(path, FakeEmbedder(16), clock=clock)
    b = SqliteStore(path, FakeEmbedder(16), clock=clock)
    try:
        b._conn.execute("PRAGMA busy_timeout = 100")
        seed_everything(a, clock)
        [a_id] = [
            item.core.id
            for item in a.list_items(SOLO, statuses=LIVE_STATUSES)
            if item.core.claim == "Deploys are tagged on Monday."
        ]
        raised: list[StoreError] = []
        original = a.query_audit

        def hooked(**filters: Any) -> list[AuditEvent]:
            # Between the snapshot's item read and its tombstone read, B forgets A. The snapshot
            # holds the write lock, so B fails busy; were none held, B would commit here.
            try:
                b.forget(a_id, actor="p1")
            except StoreError as exc:
                raised.append(exc)
            return original(**filters)

        # snapshot reads the audit log after the items and before the tombstones.
        monkeypatch.setattr(a, "query_audit", hooked)
        snap = a.snapshot()
        monkeypatch.undo()

        # The snapshot holds A, and none of the stones a forget of A writes, because B failed busy.
        assert a_id in {item.core.id for item in snap.items}
        assert [s for s in snap.tombstones if s.item_id == a_id] == []
        assert [str(exc) for exc in raised] == ["knowledge base is busy: OperationalError"]

        # Once the snapshot is done, the forget lands whole.
        b.forget(a_id, actor="p1")
        after = a.snapshot()
        assert a_id not in {item.core.id for item in after.items}
        stones = {s.kind for s in after.tombstones if s.item_id == a_id}
        assert stones == {TombstoneKind.FORGET}
    finally:
        a.close()
        b.close()


def test_a_store_opened_before_a_restore_keys_by_the_restored_secret(tmp_path: Path) -> None:
    clock = FakeClock()
    embedder = FakeEmbedder(16)
    path = tmp_path / "kb.sqlite"
    # A kb server, worker or serve that opened the file before the restore.
    early = SqliteStore(path, embedder, clock=clock)
    target = SqliteStore(path, embedder, clock=clock)
    try:
        source = MemoryStore(embedder, clock=clock)
        seed_everything(source, clock)
        snap = source.snapshot()
        restore_under_secret_of(target, snap, source)

        blocked = tombstoned(early, forgotten_claim())
        assert blocked
        [a] = [item for item in snap.items if item.core.claim == "Deploys are tagged on Monday."]
        early.forget(a.core.id, actor="p1")
        found = target.has_tombstone(keyed_under_secret_of(source, a, "person:p1")) is not None
        assert found
        same = same_secret(early, source)
        assert same
    finally:
        early.close()
        target.close()


def test_a_message_the_query_filters_out_is_never_parsed() -> None:
    import hivewise_sqlite.store
    from hivewise_core.records import MessageState
    from hivewise_core.schema import new_item_id

    assert not hasattr(hivewise_sqlite.store, "message_matches")
    store = SqliteStore(":memory:", FakeEmbedder(16))
    # A row no OutboxMessage validates: it names no notice, and has no id or times inside.
    store._conn.execute(
        "INSERT INTO outbox(id, state, created_at, sent_at, record_json) "
        "VALUES (?, 'sent', ?, NULL, ?)",
        (new_item_id(), "2026-10-01T09:00:00+00:00", '{"recipients": ["p9"], "kind": "notice"}'),
    )
    # The query filters it out, so none of these parses it, and none raises.
    assert store.list_messages(recipient="p1") == []
    assert store.list_messages(states={MessageState.PENDING}) == []
    assert store.list_messages(notice_id=new_item_id()) == []
    assert store.count_messages() == {MessageState.SENT: 1}
