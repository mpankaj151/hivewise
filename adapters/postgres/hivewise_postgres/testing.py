"""Postgres test helpers: the DSN gate every Postgres test passes, and a schema per test.

Other packages' conftests import both, so every Postgres test in the workspace skips with one
reason when no server is configured and runs in a schema of its own when one is.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import quote

import psycopg
import pytest
from psycopg import sql

SKIP_REASON = "HIVEWISE_PG_DSN is not set; see CONTRIBUTING.md"


def require_dsn() -> str:
    """The test server's DSN; skips the calling test when HIVEWISE_PG_DSN is unset or empty."""
    dsn = os.environ.get("HIVEWISE_PG_DSN")
    if not dsn:
        pytest.skip(SKIP_REASON)
    return dsn


@contextmanager
def fresh_schema(dsn: str) -> Iterator[str]:
    """A new empty schema, as a DSN whose search_path selects it, dropped afterwards.

    The DSN is the given one with `options=-c search_path=<schema>,public` appended: the
    store's tables land in the schema, and public stays on the path so the vector type
    resolves. The extension itself lives in public, never in the schema, whose DROP ...
    CASCADE would otherwise take it from every other schema.
    """
    schema = f"hw_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    options = quote(f"-c search_path={schema},public", safe="")
    separator = "&" if "?" in dsn else "?"
    try:
        yield f"{dsn}{separator}options={options}"
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            # A test that left a transaction open fails here instead of hanging the run.
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
