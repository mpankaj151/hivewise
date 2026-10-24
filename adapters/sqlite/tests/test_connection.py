import sqlite3
from pathlib import Path

import pytest

from hivewise_core.errors import EmbedderMismatch
from hivewise_core.models import FakeEmbedder
from hivewise_sqlite.connection import apply_migrations, ensure_meta, open_connection


def tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r["name"]
        for r in conn.execute("select name from sqlite_master where type in ('table','view')")
    }


def test_open_loads_vec_and_fts(tmp_path: Path) -> None:
    conn = open_connection(tmp_path / "kb.sqlite")
    assert conn.execute("select vec_version()").fetchone()[0].startswith("v")
    assert conn.execute("pragma journal_mode").fetchone()[0] == "wal"
    assert conn.execute("pragma foreign_keys").fetchone()[0] == 1


@pytest.mark.parametrize("where", ["file", "memory"])
def test_open_turns_on_secure_delete(tmp_path: Path, where: str) -> None:
    conn = open_connection(tmp_path / "kb.sqlite" if where == "file" else ":memory:")
    assert conn.execute("pragma secure_delete").fetchone()[0] == 1
    apply_migrations(conn)
    row = conn.execute("select v from items_fts_config where k = 'secure-delete'").fetchone()
    assert row is not None and row[0] == 1


def test_migrations_create_tables_and_are_idempotent(tmp_path: Path) -> None:
    conn = open_connection(tmp_path / "kb.sqlite")
    assert apply_migrations(conn) == 1
    assert {
        "meta",
        "items",
        "links",
        "merged_sources",
        "corroborations",
        "audit",
        "tombstones",
        "cursors",
        "items_fts",
    } <= tables(conn)
    assert apply_migrations(conn) == 1
    assert conn.execute("select value from meta where key='db_version'").fetchone()[0] == "1"


def test_ensure_meta_creates_then_verifies(tmp_path: Path) -> None:
    path = tmp_path / "kb.sqlite"
    conn = open_connection(path)
    apply_migrations(conn)
    meta = ensure_meta(conn, FakeEmbedder(dimension=16))
    assert (
        meta.embedding_model == "fake-hash-v1"
        and meta.embedding_dimension == 16
        and len(meta.secret) == 64
    )
    assert "items_vec" in tables(conn)
    conn.close()
    again = open_connection(path)
    apply_migrations(again)
    assert ensure_meta(again, FakeEmbedder(dimension=16)) == meta
    with pytest.raises(EmbedderMismatch):
        ensure_meta(again, FakeEmbedder(dimension=32))

    class Other(FakeEmbedder):
        model_id = "other-model"

    with pytest.raises(EmbedderMismatch):
        ensure_meta(again, Other(dimension=16))


def test_in_memory_store_works(tmp_path: Path) -> None:
    conn = open_connection(":memory:")
    apply_migrations(conn)
    ensure_meta(conn, FakeEmbedder(dimension=8))
    conn.execute(
        "insert into items_vec(id, embedding) values ('a', ?)",
        (sqlite_serialize([1.0] + [0.0] * 7),),
    )
    assert conn.execute("select count(*) from items_vec").fetchone()[0] == 1


def sqlite_serialize(vector: list[float]) -> bytes:
    import sqlite_vec

    return bytes(sqlite_vec.serialize_float32(vector))
