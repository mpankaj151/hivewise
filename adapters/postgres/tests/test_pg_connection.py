from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import hivewise_postgres.connection as connection
from hivewise_core.errors import EmbedderMismatch, StoreError
from hivewise_core.models import FakeEmbedder
from hivewise_core.testing.factories import SOLO, FakeClock, make_item
from hivewise_postgres.connection import (
    MIN_SERVER_VERSION_NUM,
    OLD_SERVER,
    apply_migrations,
    open_connection,
    refuse_old_server,
)
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema, owner_with_schema, plain_connection
from hivewise_postgres.worker_lock import WorkerLock, worker_lock_key

# Every table the migrations create, and the ones a restricted setting may read rows of.
TABLES = {
    "meta",
    "items",
    "links",
    "merged_sources",
    "corroborations",
    "audit",
    "tombstones",
    "cursors",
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
}
READABLE = {
    "items",
    "links",
    "merged_sources",
    "corroborations",
    "audit",
    "disputes",
    "dispute_items",
    "votes",
    "needs_review",
}


def _stored_version(conn: psycopg.Connection[dict[str, Any]]) -> str | None:
    """The stored db_version, read under `*` so the policies show it to any owner."""
    with conn.transaction():
        conn.execute("SELECT set_config('hivewise.scopes', '*', true)")
        row = conn.execute("SELECT value FROM meta WHERE key = 'db_version'").fetchone()
    return None if row is None else str(row["value"])


def _row_security(conn: psycopg.Connection[dict[str, Any]], table: str) -> tuple[bool, bool]:
    row = conn.execute(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = to_regclass(%s)",
        (table,),
    ).fetchone()
    assert row is not None, table
    return bool(row["relrowsecurity"]), bool(row["relforcerowsecurity"])


def _policies(conn: psycopg.Connection[dict[str, Any]], table: str) -> set[str]:
    rows = conn.execute(
        "SELECT policyname FROM pg_policies WHERE schemaname = current_schema() AND tablename = %s",
        (table,),
    )
    return {str(r["policyname"]) for r in rows}


def test_migrations_create_the_tables_the_role_and_the_policies_and_are_idempotent(
    pg_schema_dsn: str,
) -> None:
    conn = open_connection(pg_schema_dsn)
    try:
        assert apply_migrations(conn) == 4
        assert apply_migrations(conn) == 4
        rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        assert {str(r["tablename"]) for r in rows} >= TABLES
        assert (
            conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'hivewise_app'").fetchone()
            is not None
        )
        assert {"items_read", "items_write"} <= _policies(conn, "items")
        # Every table is under its policies, the owner too; a restricted setting reads only the
        # tables a reader-taking call reads.
        for table in sorted(TABLES):
            assert _row_security(conn, table) == (True, True), table
            expected = {f"{table}_write"} | ({f"{table}_read"} if table in READABLE else set())
            assert _policies(conn, table) == expected, table
        assert _stored_version(conn) == "4"
    finally:
        conn.close()


def test_a_database_newer_than_the_migrations_is_refused(pg_schema_dsn: str) -> None:
    conn = open_connection(pg_schema_dsn)
    try:
        assert apply_migrations(conn) == 4
        with conn.transaction():
            conn.execute("SELECT set_config('hivewise.scopes', '*', true)")
            conn.execute("UPDATE meta SET value = '999' WHERE key = 'db_version'")
        with pytest.raises(
            StoreError, match=r"^db_version 999 is newer than the newest migration, 4$"
        ):
            apply_migrations(conn)
        # Refused, never written to: the stored version stands, and no store opens on it.
        assert _stored_version(conn) == "999"
        with pytest.raises(StoreError, match="newer"):
            PgStore(pg_schema_dsn, FakeEmbedder(16))
        assert _stored_version(conn) == "999"
    finally:
        conn.close()


def test_ensure_meta_fixes_the_embedding_dimension(pg_schema_dsn: str) -> None:
    PgStore(pg_schema_dsn, FakeEmbedder(16)).close()
    with pytest.raises(EmbedderMismatch):
        PgStore(pg_schema_dsn, FakeEmbedder(32))

    class Other(FakeEmbedder):
        model_id = "other-model"

    with pytest.raises(EmbedderMismatch):
        PgStore(pg_schema_dsn, Other(16))
    conn = plain_connection(pg_schema_dsn)
    try:
        row = conn.execute(
            "SELECT format_type(atttypid, atttypmod) AS type FROM pg_attribute "
            "WHERE attrelid = to_regclass('items_vec') AND attname = 'embedding'"
        ).fetchone()
        assert row is not None and row["type"] == "vector(16)"
        assert _row_security(conn, "items_vec") == (True, True)
        assert _policies(conn, "items_vec") == {"items_vec_read", "items_vec_write"}
    finally:
        conn.close()
    again = PgStore(pg_schema_dsn, FakeEmbedder(16))
    try:
        assert again.get_meta().embedding_dimension == 16
    finally:
        again.close()


def test_timestamps_come_back_in_utc_whatever_the_server_zone(pg_schema_dsn: str) -> None:
    # A session that starts an hour from UTC at the clock's time: the server's default zone,
    # as far as this connection is concerned.
    params = conninfo_to_dict(pg_schema_dsn)
    params["options"] = f"{params.get('options', '')} -c TimeZone=Europe/London".strip()
    london = make_conninfo("", **params)
    noon = datetime(2026, 7, 1, 12, tzinfo=UTC)
    plain = plain_connection(london)
    try:
        row = plain.execute("SELECT %s::timestamptz AS t", (noon,)).fetchone()
        assert row is not None and row["t"] == noon
        assert row["t"].utcoffset() == timedelta(hours=1)  # the driver follows the session
    finally:
        plain.close()
    store = PgStore(london, FakeEmbedder(16), clock=FakeClock(noon))
    try:
        zone = store._conn.execute("SELECT current_setting('TimeZone') AS zone").fetchone()
        assert zone is not None and zone["zone"] == "UTC"
        item = make_item()
        store.insert([item], actor="ingest")
        stored = store.get(item.core.id, SOLO)
        cursor = store.set_cursor("sessions", "person:p1", "c")
        read = store.get_cursor("sessions", "person:p1")
        assert stored is not None and read is not None and cursor.updated_at == noon
        for when in (stored.ingested_at, store.query_audit()[0].time, read.updated_at):
            assert when == noon and when.utcoffset() == timedelta(0)
    finally:
        store.close()


def test_the_store_runs_as_hivewise_app(pg_schema_dsn: str) -> None:
    store = PgStore(pg_schema_dsn, FakeEmbedder(16))
    try:
        row = store._conn.execute("SELECT current_user AS who").fetchone()
        assert row is not None and row["who"] == "hivewise_app"
    finally:
        store.close()


def test_a_hivewise_app_that_bypasses_row_security_is_refused(pg_schema_dsn: str) -> None:
    PgStore(pg_schema_dsn, FakeEmbedder(16)).close()  # the role now exists
    admin = plain_connection(pg_schema_dsn)
    try:
        row = admin.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()
        if row is None or not row["rolsuper"]:
            pytest.skip("altering hivewise_app needs a superuser DSN")
        admin.execute("ALTER ROLE hivewise_app BYPASSRLS")
        try:
            with pytest.raises(StoreError, match=r"^postgres: hivewise_app bypasses row security$"):
                PgStore(pg_schema_dsn, FakeEmbedder(16))
        finally:
            # The role is cluster-wide: every other test's store runs as it.
            admin.execute("ALTER ROLE hivewise_app NOBYPASSRLS")
        PgStore(pg_schema_dsn, FakeEmbedder(16)).close()
    finally:
        admin.close()


def test_a_non_superuser_owner_migrates_and_reopens(pg_dsn: str) -> None:
    # A member owner: on PostgreSQL 16 and later it may not grant hivewise_app to itself, so
    # the migration's grant block must leave the grant alone.
    with owner_with_schema(pg_dsn, schema_named_after_it=False) as (_, dsn):
        item = make_item()
        first = PgStore(dsn, FakeEmbedder(16))
        try:
            first.insert([item], actor="ingest")
            meta = first.get_meta()
        finally:
            first.close()
        second = PgStore(dsn, FakeEmbedder(16))
        try:
            assert _stored_version(second._conn) == "4"
            assert second.get_meta().secret == meta.secret
            assert second.get(item.core.id, SOLO) is not None
        finally:
            second.close()


def test_an_owner_whose_schema_bears_its_name_keeps_its_tables_after_set_role(
    pg_dsn: str,
) -> None:
    with owner_with_schema(pg_dsn, schema_named_after_it=True) as (schema, dsn):
        own = plain_connection(dsn)
        try:
            path = own.execute("SHOW search_path").fetchone()
        finally:
            own.close()
        if path is None or path["search_path"] != '"$user", public':
            pytest.skip("the owner's search_path is not the default this case pins")
        item = make_item()
        first = PgStore(dsn, FakeEmbedder(16))
        try:
            own = plain_connection(dsn)
            try:
                found = own.execute(
                    "SELECT to_regclass(%s) IS NOT NULL AS found", (f"{schema}.items",)
                ).fetchone()
            finally:
                own.close()
            assert found is not None and found["found"]
            first.insert([item], actor="ingest")
        finally:
            first.close()
        second = PgStore(dsn, FakeEmbedder(16))
        try:
            assert second.get(item.core.id, SOLO) is not None
            who = second._conn.execute("SELECT current_user AS who").fetchone()
            assert who is not None and who["who"] == "hivewise_app"
        finally:
            second.close()


@pytest.mark.parametrize("dsn", ["postgresql://u:p%zz@localhost/x", "user:secret@host"])
def test_a_malformed_dsn_names_no_part_of_it(dsn: str) -> None:
    # No server needed: the parse fails before any connection is attempted.
    with pytest.raises(StoreError) as e:
        open_connection(dsn)
    assert str(e.value) == "postgres: ProgrammingError"
    assert not any(part in str(e.value) for part in ("p%zz", "secret", "u:"))
    assert e.value.__cause__ is None and e.value.__suppress_context__


# --- the server version floor ---------------------------------------------------------------


def _has_meta(dsn: str) -> bool:
    admin = plain_connection(dsn)
    try:
        row = admin.execute("SELECT to_regclass('meta') IS NOT NULL AS there").fetchone()
        return bool(row and row["there"])
    finally:
        admin.close()


@pytest.mark.parametrize("version_num", [90624, 150014, MIN_SERVER_VERSION_NUM - 1])
def test_a_server_below_the_floor_is_refused(version_num: int) -> None:  # needs no server
    with pytest.raises(StoreError) as e:
        refuse_old_server(version_num)
    assert str(e.value) == OLD_SERVER


@pytest.mark.parametrize("version_num", [MIN_SERVER_VERSION_NUM, 160004, 170002, 180000])
def test_a_server_at_or_above_the_floor_passes(version_num: int) -> None:  # needs no server
    assert refuse_old_server(version_num) is None


def test_an_old_server_is_refused_before_anything_is_written(
    pg_schema_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connection, "server_version_num", lambda conn: 150014)
    with pytest.raises(StoreError) as e:
        PgStore(pg_schema_dsn, FakeEmbedder(16))
    assert str(e.value) == OLD_SERVER
    assert not _has_meta(pg_schema_dsn)
    monkeypatch.undo()
    PgStore(pg_schema_dsn, FakeEmbedder(16)).close()
    assert _has_meta(pg_schema_dsn)  # the control: an accepted server is migrated


def test_the_server_under_test_is_at_the_floor(pg_schema_dsn: str) -> None:
    conn = connection.open_connection(pg_schema_dsn)
    try:
        assert connection.server_version_num(conn) >= MIN_SERVER_VERSION_NUM
    finally:
        conn.close()


# --- the kb worker lock ---------------------------------------------------------------------


def _worker_lock_key(dsn: str) -> int:
    """The worker lock key of the store `dsn` opens: pg_locks' two halves, joined as a
    bigint, wrap to the same signed value."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute("SELECT current_schema()").fetchone()
    assert row is not None
    return worker_lock_key(row[0])


def test_one_worker_lock_per_store_retaken_after_a_lost_connection(
    pg_dsn: str, pg_schema_dsn: str
) -> None:
    first, second = WorkerLock(pg_schema_dsn), WorkerLock(pg_schema_dsn)
    try:
        assert first.acquire() and first.held()
        assert not second.acquire() and not second.held()
        assert not second.ensure()
        # Another store in the same database has a worker lock of its own.
        with fresh_schema(pg_dsn) as other_dsn:
            other = WorkerLock(other_dsn)
            assert other.acquire()
            other.release()

        # The first worker's connection is lost: it no longer holds the lock, the second
        # takes it, and the first cannot take it back.
        with psycopg.connect(pg_dsn, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory'"
                " AND objsubid = 1 AND (classid::bigint << 32 | objid::bigint) = %s",
                (_worker_lock_key(pg_schema_dsn),),
            )
        assert not first.held()
        assert second.ensure()
        assert not first.ensure()

        # Released, it is free again: the first takes it on a new connection.
        second.release()
        assert first.ensure() and first.held()
        assert "postgres" not in repr(first)  # no DSN in a repr
    finally:
        first.release()
        second.release()
