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
from psycopg.errors import DuplicateObject, UniqueViolation
from psycopg.rows import dict_row

from hivewise_core.errors import EmbedderMismatch, StoreError
from hivewise_core.models import Embedder
from hivewise_core.records import KBMeta
from hivewise_core.schema import SCHEMA_VERSION

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_.*\.sql$")

# The cluster-wide role 0001_init.sql creates, and the store's role unless `[store] app_role`
# names one of the deployment's own.
APP_ROLE = "hivewise_app"

# The key of the advisory lock every writer's outermost transaction holds, and every open's
# role grant: "hivewise" in ASCII.
HIVEWISE_WRITE_LOCK = 0x6869766577697365

# The namespace of the session advisory lock `kb worker` holds for its life, one per store
# (`hivewise_postgres.worker_lock`): no two workers run one store's schedule at once.
HIVEWISE_WORKER_LOCK = HIVEWISE_WRITE_LOCK + 1

# The oldest server the store opens: `grant_app_role` relies on the SET option of role
# membership, which PostgreSQL 16 introduced, and nothing older was ever tested.
MIN_SERVER_VERSION_NUM = 160000
OLD_SERVER = "postgres: the server is older than PostgreSQL 16"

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


def server_version_num(conn: Connection) -> int:
    """The server's version as one integer, 170002 for 17.2."""
    row = conn.execute("SELECT current_setting('server_version_num')::int AS v").fetchone()
    if row is None:
        raise StoreError("postgres: no server version")
    return int(row["v"])


def refuse_old_server(version_num: int) -> None:
    """StoreError(OLD_SERVER) for a server older than PostgreSQL 16."""
    if version_num < MIN_SERVER_VERSION_NUM:
        raise StoreError(OLD_SERVER)


def open_connection(dsn: str) -> Connection:
    """An autocommit connection with dict rows, in UTC, with the vector type registered.

    A server older than PostgreSQL 16 is refused first, before the extension is created or
    anything else runs. The session's zone is UTC whatever the server's default, so every
    timestamptz comes back as a UTC datetime, as SQLite's ISO strings do. The extension is
    created in public, never in the first schema on the search path: a test schema's
    DROP ... CASCADE would take it from every other schema.
    """
    try:
        conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    except psycopg.Error as exc:
        raise _error(exc) from None
    try:
        # A module global looked up at each call, so a test's patch of it is seen.
        refuse_old_server(server_version_num(conn))
        conn.execute("SET TIME ZONE 'UTC'")
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        register_vector(conn)
    except psycopg.Error as exc:
        conn.close()
        raise _error(exc) from None
    except BaseException:
        conn.close()
        raise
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


def _role_exists(conn: Connection, role: str) -> bool:
    return conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is not None


def grant_app_role(conn: Connection, role: str) -> None:
    """Give the store's role its schema, and take the cluster-wide hivewise_app's away there
    when the deployment names a role of its own. Runs as the DSN user on every open.

    In one transaction, under the writer lock (two opens at once would otherwise race on the
    same catalog rows) and the store's own authority:
    1. the role is created NOLOGIN when absent; one another database of the cluster created
       first or at the same moment (advisory locks are per database) counts as present;
    2. it is granted the schema, every table and every sequence in it;
    3. it is granted to the DSN user unless that user may already SET ROLE to it: only a
       superuser or a holder of ADMIN OPTION may grant it, so a member owner must not attempt
       the grant (0001_init.sql's guard, with the role a parameter);
    4. when it is not hivewise_app, hivewise_app loses every privilege on the schema: any
       member of it, every migrating owner on the cluster included, could otherwise SET ROLE
       to it and set the scopes to '*'.

    Isolation also needs a login of the deployment's own: the role is granted to the DSN
    user, so one login shared by two deployments holds both roles.
    """
    name = sql.Identifier(role)
    try:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (HIVEWISE_WRITE_LOCK,))
            conn.execute(_AS_THE_STORE)
            if not _role_exists(conn, role):
                try:
                    with conn.transaction():
                        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(name))
                except (DuplicateObject, UniqueViolation):
                    # Created first by an open in another database of the cluster: an
                    # earlier commit answers DuplicateObject, a true race on the catalog's
                    # unique index UniqueViolation. Either way the role is present.
                    pass
            row = conn.execute("SELECT current_schema() AS s").fetchone()
            if row is None or row["s"] is None:
                raise StoreError("postgres: no schema on the search path")
            schema = sql.Identifier(str(row["s"]))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, name))
            conn.execute(
                sql.SQL(
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}"
                ).format(schema, name)
            )
            conn.execute(
                sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}").format(
                    schema, name
                )
            )
            held = conn.execute(
                "SELECT pg_has_role(current_user, %s::name, 'SET') AS held", (role,)
            ).fetchone()
            if held is None or not held["held"]:
                conn.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(name))
            if role != APP_ROLE and _role_exists(conn, APP_ROLE):
                shared = sql.Identifier(APP_ROLE)
                conn.execute(
                    sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM {}").format(schema, shared)
                )
                conn.execute(
                    sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM {}").format(
                        schema, shared
                    )
                )
                conn.execute(sql.SQL("REVOKE USAGE ON SCHEMA {} FROM {}").format(schema, shared))
    except psycopg.Error as exc:
        raise _error(exc) from None


def ensure_meta(conn: Connection, embedder: Embedder, *, app_role: str = APP_ROLE) -> KBMeta:
    """The store's KBMeta: created with the vector table on first open, verified after.

    The vector table is granted to `app_role` when it is created: `grant_app_role`, which
    runs first, found no such table then. On later opens its ALL TABLES grant covers it.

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
            conn.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON items_vec TO {}").format(
                    sql.Identifier(app_role)
                )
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


def refuse_bypassing(conn: Connection, role: str) -> None:
    """StoreError when `role` exists and is a superuser or bypasses row security.

    Neither the migration nor `grant_app_role` alters a role that exists, so one a DBA
    altered would leave every policy silently unenforced. A role that does not exist yet
    passes: `grant_app_role` creates it NOLOGIN, which bypasses nothing.
    """
    try:
        row = conn.execute(
            "SELECT rolsuper OR rolbypassrls AS bypasses FROM pg_roles WHERE rolname = %s",
            (role,),
        ).fetchone()
    except psycopg.Error as exc:
        raise _error(exc) from None
    if row is not None and row["bypasses"]:
        raise StoreError(f"postgres: {role} bypasses row security")


def set_role(conn: Connection, role: str = APP_ROLE) -> None:
    """Switch the session to the store's role, the non-owner role every policy binds.

    Refused when the role is a superuser or bypasses row security (`refuse_bypassing`), on
    every switch, a reopened connection's included. Before the switch, still as the DSN user,
    the search path the migrations ran under is pinned for the session.
    """
    refuse_bypassing(conn, role)
    try:
        conn.execute(_PIN_SEARCH_PATH)
        conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
    except psycopg.Error as exc:
        raise _error(exc) from None
