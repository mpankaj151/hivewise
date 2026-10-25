import threading
from pathlib import Path
from typing import Any

import pytest

from hivewise_core.errors import CandidateError
from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import FakeClock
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
    first.close()
    second = SqliteStore(path, FakeEmbedder(16))
    assert second.get(item.core.id, SOLO) is not None
    assert [h.item.core.id for h in second.search(SearchQuery(text=item.core.claim), SOLO)] == [
        item.core.id
    ]
    assert second.get_meta() == first.get_meta()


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
    from hivewise_core.schema import Status
    from hivewise_core.testing.factories import SOLO, make_item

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
