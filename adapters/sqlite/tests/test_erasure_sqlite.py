from collections.abc import Iterator
from pathlib import Path

import pytest

from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.erasure import ErasureContract
from hivewise_core.testing.factories import FakeClock
from hivewise_sqlite.store import SqliteStore


class TestErasureSqlite(ErasureContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock, tmp_path: Path) -> Iterator[Store]:
        store = SqliteStore(tmp_path / "kb.sqlite", embedder, clock=clock)
        yield store
        store.close()
