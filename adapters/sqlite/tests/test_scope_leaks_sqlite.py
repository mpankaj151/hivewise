from pathlib import Path

import pytest

from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.scope_leaks import ScopeLeakContract
from hivewise_sqlite.store import SqliteStore


class TestScopeLeaksSqliteOnDisk(ScopeLeakContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock, tmp_path: Path) -> Store:
        return SqliteStore(tmp_path / "kb.sqlite", embedder, clock=clock)


class TestScopeLeaksSqliteInMemory(ScopeLeakContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> Store:
        return SqliteStore(":memory:", embedder, clock=clock)
