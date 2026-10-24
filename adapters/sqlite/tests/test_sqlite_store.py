from pathlib import Path

import pytest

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


def test_zero_norm_query_has_no_vector_hits() -> None:
    # vec0 reports a NULL cosine distance for a zero vector; the memory store's cosine is 0.
    from hivewise_core.store import SearchQuery
    from hivewise_core.testing.factories import SOLO, make_item

    store = SqliteStore(":memory:", FakeEmbedder(16))
    store.insert([make_item()], actor="ingest")
    assert store.search(SearchQuery(vector=[0.0] * 16), SOLO) == []
    assert store.search(SearchQuery(text="..."), SOLO) == []
