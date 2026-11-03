import copy

import pytest

from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import FakeClock

# MemoryStore attributes that are configuration, not state a batch must restore.
NOT_STATE = {"_embedder", "_clock", "_meta", "_in_batch"}


class TestMemoryStore(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> Store:
        return MemoryStore(embedder, clock=clock)


def test_batch_rollback_restores_every_state_attribute() -> None:
    # Every attribute but the configuration is store state. One the batch snapshot misses,
    # including one a later change adds, keeps its in-batch value here and fails the test.
    store = MemoryStore(FakeEmbedder(dimension=8), clock=FakeClock())
    state = sorted(set(vars(store)) - NOT_STATE)
    assert {
        "_rows",
        "_audit",
        "_persons",
        "_keys",
        "_tokens",
        "_disputes",
        "_votes",
        "_notices",
        "_on_behalf_of",
    } <= set(state)
    before = {name: copy.deepcopy(getattr(store, name)) for name in state}
    with pytest.raises(RuntimeError), store.batch():
        for name in state:
            setattr(store, name, object())
        raise RuntimeError("roll back")
    assert {name: getattr(store, name) for name in state} == before
