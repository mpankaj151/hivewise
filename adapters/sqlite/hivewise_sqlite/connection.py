"""Opening a Hivewise SQLite file: extensions, pragmas, migrations and KBMeta."""

from __future__ import annotations

import re
import secrets
import sqlite3
from pathlib import Path

import sqlite_vec

from hivewise_core.errors import EmbedderMismatch, StoreError
from hivewise_core.models import Embedder
from hivewise_core.records import KBMeta
from hivewise_core.schema import SCHEMA_VERSION

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_.*\.sql$")


def open_connection(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level="DEFERRED")
    conn.row_factory = sqlite3.Row
    # A second process waits up to 5 s for the write lock instead of failing at once. Set
    # explicitly: sqlite3.connect's default timeout gives the same 5 s today, but the store's
    # locking should not depend on that default.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("PRAGMA foreign_keys = ON")
    # Overwrite deleted content with zeros, so a forgotten claim's text does not linger in
    # freed pages or in the free space of pages still in use.
    conn.execute("PRAGMA secure_delete = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _db_version(conn: sqlite3.Connection) -> int:
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone()
    if not has_meta:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key='db_version'").fetchone()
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


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Apply every pending migration, each file and its db_version bump in one transaction.

    The file list and the stored db_version are checked before anything runs: a database newer
    than the newest migration belongs to a later Hivewise and is refused, not written to.
    Migration files hold no BEGIN or COMMIT of their own.
    """
    migrations = _migrations()
    current = _db_version(conn)
    newest = migrations[-1][0] if migrations else 0
    if current > newest:
        raise StoreError(f"db_version {current} is newer than the newest migration, {newest}")
    for number, file in migrations:
        if number <= current:
            continue
        script = (
            "BEGIN;\n"
            + file.read_text()
            + f"\nINSERT INTO meta(key, value) VALUES ('db_version', '{number}') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value;\nCOMMIT;"
        )
        try:
            conn.executescript(script)
        except sqlite3.Error as exc:
            conn.rollback()
            raise StoreError(f"migration {file.name} failed: {type(exc).__name__}") from exc
        current = number
    return current


def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}


def ensure_meta(conn: sqlite3.Connection, embedder: Embedder) -> KBMeta:
    existing = _read_meta(conn)
    if "embedding_model" in existing:
        meta = KBMeta(
            embedding_model=existing["embedding_model"],
            embedding_dimension=int(existing["embedding_dimension"]),
            schema_version=int(existing["item_schema_version"]),
            secret=existing["secret"],
        )
        if (
            meta.embedding_model != embedder.model_id
            or meta.embedding_dimension != embedder.dimension
        ):
            raise EmbedderMismatch(
                f"store was built with {meta.embedding_model}/{meta.embedding_dimension}, "
                f"got {embedder.model_id}/{embedder.dimension}; re-embed before switching models"
            )
        return meta
    meta = KBMeta(
        embedding_model=embedder.model_id,
        embedding_dimension=embedder.dimension,
        schema_version=SCHEMA_VERSION,
        secret=secrets.token_hex(32),
    )
    with conn:
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("embedding_model", meta.embedding_model),
                ("embedding_dimension", str(meta.embedding_dimension)),
                ("item_schema_version", str(meta.schema_version)),
                ("secret", meta.secret),
            ],
        )
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS items_vec USING vec0("
            f"id TEXT PRIMARY KEY, "
            f"embedding float[{meta.embedding_dimension}] distance_metric=cosine)"
        )
    return meta
