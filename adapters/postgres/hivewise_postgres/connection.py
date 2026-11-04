"""Opening a Hivewise Postgres database: the vector extension, migrations, KBMeta and the role.

Every error a driver call raises leaves here as a StoreError naming only its type: a DSN that
fails to parse is quoted in the driver's own message, and a statement's error can carry the
values it failed on. `from None` keeps the original out of the traceback as well.
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any

import psycopg
from pgvector.psycopg import register_vector
from psycopg import sql
from psycopg.rows import dict_row

from hivewise_core.errors import EmbedderMismatch, StoreError
from hivewise_core.models import Embedder
from hivewise_core.records import KBMeta
from hivewise_core.schema import SCHEMA_VERSION

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_.*\.sql$")

# The first statement of every transaction that reads or writes as the store's own authority:
# under FORCE ROW LEVEL SECURITY an owner that is not a superuser sees nothing without it.
_AS_THE_STORE = "SELECT set_config('hivewise.scopes', '*', true)"

# The vector table, created once the embedding dimension is known, under the same row
# security as every other table: written under '*', and read by a restricted setting only
# for an item that setting can see.
_ITEMS_VEC = """
CREATE TABLE items_vec (
  id        TEXT COLLATE "C" PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
  embedding vector({dimension}) NOT NULL
);
ALTER TABLE items_vec ENABLE ROW LEVEL SECURITY;
ALTER TABLE items_vec FORCE ROW LEVEL SECURITY;
CREATE POLICY items_vec_write ON items_vec FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY items_vec_read ON items_vec FOR SELECT
  USING (EXISTS (SELECT 1 FROM items i WHERE i.id = items_vec.id));
GRANT SELECT, INSERT, UPDATE, DELETE ON items_vec TO hivewise_app;
"""

# Pins, for the session, the search path the migrations resolved, as explicit schema names.
# PostgreSQL expands a "$user" entry to current_user, and again after SET ROLE, so an owner
# whose tables sit in a schema named after it would otherwise reach only public as
# hivewise_app.
_PIN_SEARCH_PATH = (
    "SELECT set_config('search_path', (SELECT string_agg(quote_ident(s), ', ' ORDER BY i) "
    "FROM unnest(current_schemas(false)) WITH ORDINALITY AS t(s, i)), false)"
)

Connection = psycopg.Connection[dict[str, Any]]


def _error(exc: psycopg.Error) -> StoreError:
    return StoreError(f"postgres: {type(exc).__name__}")


def open_connection(dsn: str) -> Connection:
    """An autocommit connection with dict rows, in UTC, with the vector type registered.

    The session's zone is UTC whatever the server's default, so every timestamptz comes back
    as a UTC datetime, as SQLite's ISO strings do. The extension is created in public, never
    in the first schema on the search path: a test schema's DROP ... CASCADE would take it
    from every other schema.
    """
    try:
        conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    except psycopg.Error as exc:
        raise _error(exc) from None
    try:
        conn.execute("SET TIME ZONE 'UTC'")
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        register_vector(conn)
    except psycopg.Error as exc:
        conn.close()
        raise _error(exc) from None
    return conn


def _db_version(conn: Connection) -> int:
    with conn.transaction():
        conn.execute(_AS_THE_STORE)
        has_meta = conn.execute(
            "SELECT 1 FROM pg_tables WHERE schemaname = current_schema() AND tablename = 'meta'"
        ).fetchone()
        if has_meta is None:
            return 0
        row = conn.execute("SELECT value FROM meta WHERE key = 'db_version'").fetchone()
    return int(row["value"]) if row else 0


def _migrations() -> list[tuple[int, Path]]:
    """The numbered migration files, ascending. Two files with one number are refused."""
    found: dict[int, Path] = {}
    for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_NAME.match(file.name)
        if match is None:
            continue
        number = int(match.group(1))
        if number in found:
            raise StoreError(f"migrations {found[number].name} and {file.name} share a number")
        found[number] = file
    return sorted(found.items())


def apply_migrations(conn: Connection) -> int:
    """Apply every pending migration, each file and its db_version upsert in one transaction.

    The file list and the stored db_version are checked before anything runs: a database newer
    than the newest migration belongs to a later Hivewise and is refused, not written to.
    Migration files hold no BEGIN or COMMIT of their own.
    """
    migrations = _migrations()
    try:
        current = _db_version(conn)
    except psycopg.Error as exc:
        raise _error(exc) from None
    newest = migrations[-1][0] if migrations else 0
    if current > newest:
        raise StoreError(f"db_version {current} is newer than the newest migration, {newest}")
    for number, file in migrations:
        if number <= current:
            continue
        try:
            with conn.transaction():
                conn.execute(_AS_THE_STORE)
                # No parameters: one simple query runs every statement of the file as written.
                conn.execute(file.read_bytes())
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('db_version', %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (str(number),),
                )
        except psycopg.Error as exc:
            raise StoreError(f"migration {file.name} failed: {type(exc).__name__}") from None
        current = number
    return current


def ensure_meta(conn: Connection, embedder: Embedder) -> KBMeta:
    """The store's KBMeta: created with the vector table on first open, verified after.

    EmbedderMismatch when the embedder differs from the one the store was built with.
    """
    try:
        with conn.transaction():
            conn.execute(_AS_THE_STORE)
            existing = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
            if "embedding_model" in existing:
                return _verified(existing, embedder)
            meta = KBMeta(
                embedding_model=embedder.model_id,
                embedding_dimension=embedder.dimension,
                schema_version=SCHEMA_VERSION,
                secret=secrets.token_hex(32),
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (%s, %s), (%s, %s), (%s, %s), (%s, %s)",
                (
                    "embedding_model",
                    meta.embedding_model,
                    "embedding_dimension",
                    str(meta.embedding_dimension),
                    "item_schema_version",
                    str(meta.schema_version),
                    "secret",
                    meta.secret,
                ),
            )
            conn.execute(
                sql.SQL(_ITEMS_VEC).format(dimension=sql.Literal(meta.embedding_dimension))
            )
    except psycopg.Error as exc:
        raise _error(exc) from None
    return meta


def _verified(existing: dict[str, str], embedder: Embedder) -> KBMeta:
    meta = KBMeta(
        embedding_model=existing["embedding_model"],
        embedding_dimension=int(existing["embedding_dimension"]),
        schema_version=int(existing["item_schema_version"]),
        secret=existing["secret"],
    )
    if meta.embedding_model != embedder.model_id or meta.embedding_dimension != embedder.dimension:
        raise EmbedderMismatch(
            f"store was built with {meta.embedding_model}/{meta.embedding_dimension}, "
            f"got {embedder.model_id}/{embedder.dimension}; re-embed before switching models"
        )
    return meta


def set_role(conn: Connection) -> None:
    """Switch the session to hivewise_app, the non-owner role every policy binds.

    Refused when hivewise_app is a superuser or bypasses row security: the migration creates
    the role only when it is absent, so one a DBA altered would leave every policy silently
    unenforced. Before the switch, still as the DSN user, the search path the migrations ran
    under is pinned for the session.
    """
    try:
        row = conn.execute(
            "SELECT rolsuper OR rolbypassrls AS bypasses FROM pg_roles "
            "WHERE rolname = 'hivewise_app'"
        ).fetchone()
    except psycopg.Error as exc:
        raise _error(exc) from None
    if row is not None and row["bypasses"]:
        raise StoreError("postgres: hivewise_app bypasses row security")
    try:
        conn.execute(_PIN_SEARCH_PATH)
        conn.execute("SET ROLE hivewise_app")
    except psycopg.Error as exc:
        raise _error(exc) from None
