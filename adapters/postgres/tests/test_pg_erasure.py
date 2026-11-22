from collections.abc import Iterator

import pytest

from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.erasure import ErasureContract
from hivewise_core.testing.factories import FakeClock
from hivewise_postgres.store import PgStore


class TestErasurePostgres(ErasureContract):
    @pytest.fixture
    def store(
        self, embedder: FakeEmbedder, clock: FakeClock, pg_schema_dsn: str
    ) -> Iterator[Store]:
        store = PgStore(pg_schema_dsn, embedder, clock=clock)
        yield store
        store.close()
