from collections.abc import Iterator

import pytest

from hivewise_postgres.testing import fresh_schema, require_dsn


@pytest.fixture(scope="session")
def pg_dsn() -> str:
    return require_dsn()


@pytest.fixture
def pg_schema_dsn(pg_dsn: str) -> Iterator[str]:
    with fresh_schema(pg_dsn) as dsn:
        yield dsn
