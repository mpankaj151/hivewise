import sqlite3
from pathlib import Path

import pytest

from hivewise_core.errors import EmbedderMismatch, ErasedPerson, StoreError
from hivewise_core.models import FakeEmbedder
from hivewise_core.testing.factories import ALICE_PERSON, SOLO, make_item, make_key, make_token
from hivewise_sqlite import connection
from hivewise_sqlite.connection import apply_migrations, ensure_meta, open_connection
from hivewise_sqlite.store import SqliteStore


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
    assert apply_migrations(conn) == 6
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
        "persons",
        "keys",
        "disputes",
        "dispute_items",
        "votes",
        "notices",
        "tokens",
        "source_states",
        "outbox",
        "needs_review",
        "erased_persons",
    } <= tables(conn)
    assert apply_migrations(conn) == 6
    assert conn.execute("select value from meta where key='db_version'").fetchone()[0] == "6"


def test_a_version_1_store_upgrades_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An M2b store: only 0001_init.sql applied, one item written.
    path = tmp_path / "kb.sqlite"
    first = [entry for entry in connection._migrations() if entry[0] == 1]
    assert [file.name for _, file in first] == ["0001_init.sql"]
    monkeypatch.setattr(connection, "_migrations", lambda: first)
    # M2b's writes read no erased-persons set: that table is version 6's.
    monkeypatch.setattr(SqliteStore, "is_erased", lambda self, person_id: False)
    old = SqliteStore(path, FakeEmbedder(dimension=16))
    item = make_item()
    old.insert([item], actor="ingest")
    meta = old.get_meta()
    assert "persons" not in tables(old._conn)
    old.close()
    monkeypatch.undo()

    upgraded = SqliteStore(path, FakeEmbedder(dimension=16))
    kept = upgraded.get(item.core.id, SOLO)
    assert kept is not None and kept.core == item.core
    assert [e.action for e in upgraded.query_audit(item_id=item.core.id)] == ["insert"]
    assert upgraded.get_meta() == meta
    assert {"persons", "keys", "disputes", "dispute_items", "votes", "notices", "tokens"} <= tables(
        upgraded._conn
    )
    assert (
        upgraded._conn.execute("select value from meta where key='db_version'").fetchone()[0] == "6"
    )
    upgraded.put_person(ALICE_PERSON, actor="p1")
    assert upgraded.list_persons() == [ALICE_PERSON]
    token = make_token()
    upgraded.put_token(token, actor="p1")
    assert upgraded.list_tokens("p1") == [token]


def test_a_version_2_store_gains_the_tokens_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = open_connection(tmp_path / "kb.sqlite")
    up_to_2 = [entry for entry in connection._migrations() if entry[0] <= 2]
    monkeypatch.setattr(connection, "_migrations", lambda: up_to_2)
    assert apply_migrations(conn) == 2 and "tokens" not in tables(conn)
    monkeypatch.undo()
    assert apply_migrations(conn) == 6 and "tokens" in tables(conn)
    assert conn.execute("select value from meta where key='db_version'").fetchone()[0] == "6"


def test_the_erased_persons_set_survives_a_reopen(tmp_path: Path) -> None:  # ruling R10-1
    path = tmp_path / "kb.sqlite"
    store = SqliteStore(path, FakeEmbedder(dimension=16))
    store.put_person(ALICE_PERSON, actor="t")
    assert store.delete_person("p1", actor="t")
    store.close()

    reopened = SqliteStore(path, FakeEmbedder(dimension=16))
    try:
        assert reopened.is_erased("p1")
        with pytest.raises(ErasedPerson):
            reopened.put_key(make_key("p1"), actor="t")
        assert reopened.list_keys("p1") == []
    finally:
        reopened.close()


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


def test_failed_migration_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = tmp_path / "migrations"
    bad.mkdir()
    (bad / "0001_init.sql").write_text(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL); "
        "CREATE TABLE a(x); THIS IS NOT SQL;"
    )
    monkeypatch.setattr(connection, "MIGRATIONS_DIR", bad)
    conn = connection.open_connection(tmp_path / "kb.sqlite")
    with pytest.raises(StoreError, match=r"^migration 0001_init\.sql failed: OperationalError$"):
        connection.apply_migrations(conn)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "a" not in names and connection._db_version(conn) == 0


def test_newer_db_version_is_refused(tmp_path: Path) -> None:
    conn = connection.open_connection(tmp_path / "kb.sqlite")
    connection.apply_migrations(conn)
    conn.execute("UPDATE meta SET value = '999' WHERE key = 'db_version'")
    conn.commit()
    with pytest.raises(StoreError, match="newer"):
        connection.apply_migrations(conn)


def test_duplicate_migration_numbers_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dup = tmp_path / "migrations"
    dup.mkdir()
    (dup / "0001_a.sql").write_text("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    (dup / "0001_b.sql").write_text("CREATE TABLE b(x);")
    monkeypatch.setattr(connection, "MIGRATIONS_DIR", dup)
    conn = connection.open_connection(tmp_path / "kb.sqlite")
    with pytest.raises(StoreError, match="0001"):
        connection.apply_migrations(conn)
    # The file list is checked before any migration runs.
    assert tables(conn) == set()


def test_busy_timeout_is_set(tmp_path: Path) -> None:
    conn = connection.open_connection(tmp_path / "kb.sqlite")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
