"""Opening a Hivewise SQLite file: extensions, pragmas, migrations and KBMeta."""

from __future__ import annotations

import re
import secrets
import sqlite3
from pathlib import Path

import sqlite_vec

from hivewise_core.errors import EmbedderMismatch
from hivewise_core.models import Embedder
from hivewise_core.records import KBMeta
from hivewise_core.schema import SCHEMA_VERSION

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_.*\.sql$")


def open_connection(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level="DEFERRED")
    conn.row_factory = sqlite3.Row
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


def apply_migrations(conn: sqlite3.Connection) -> int:
    current = _db_version(conn)
    for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_NAME.match(file.name)
        if match is None:
            continue
        number = int(match.group(1))
        if number <= current:
            continue
        with conn:
            conn.executescript(file.read_text())
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('db_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(number),),
            )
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
