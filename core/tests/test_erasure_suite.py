import pytest

from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.erasure import ErasureContract
from hivewise_core.testing.factories import FakeClock


class TestErasureMemory(ErasureContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> Store:
        return MemoryStore(embedder, clock=clock)
