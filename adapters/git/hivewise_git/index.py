"""The git store's vector index: `local/vectors.sqlite`, a stdlib SQLite file outside every
repository.

One row an item: its id, a tag (the HMAC of its claim under the KB secret, so a stored vector is
used only for the claim it was made from) and its vector as float64 bytes. The file is made
0600, uses SQLite's rollback journal (never WAL, which keeps deleted pages in a second file) and
`secure_delete`, so a dropped row's bytes are overwritten. A file SQLite cannot read, without the
tables, or written for another model or dimension is deleted and made empty: losing it costs one
embedding of every claim. Every other failure is `StoreError(INDEX_FAILED)`, which says nothing
of SQLite's message or the path.

Not thread-safe by itself: every use is under `GitStore`'s lock.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import sqlite3
from array import array
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from hivewise_core.errors import StoreError

INDEX_FAILED = "the git store's vector index could not be used"
_TAG_DOMAIN = b"hivewise-vector-v1\n"
_FORMAT = "hivewise-vector-v1"
_BUSY_TIMEOUT_MS = 5000
# SQLite's primary result codes for a file that is not a database, or is corrupt.
_UNREADABLE = frozenset({sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT})
_SIDE_FILES = ("-journal", "-wal", "-shm")


def claim_tag(secret: str, claim: str) -> str:
    """The keyed tag of a claim: 64 hex digits, which only the KB secret's holder can link to
    the claim. A claim holding a lone surrogate still gets one."""
    message = _TAG_DOMAIN + claim.encode("utf-8", "surrogatepass")
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


class _Unreadable(Exception):
    """The file is not one this index can use, and is rebuilt."""


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(path), timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None, check_same_thread=False
    )
    try:
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        # Overwrite a deleted row's bytes, in the file and in the free space of its pages.
        conn.execute("PRAGMA secure_delete = ON")
        mode = conn.execute("PRAGMA journal_mode = DELETE").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise sqlite3.OperationalError("journal mode")
    except BaseException:
        conn.close()
        raise
    return conn


def _create(path: Path, *, model_id: str, dimension: int) -> sqlite3.Connection:
    """A new, empty index at `path`, which must not exist."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    conn = _connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE vectors (id TEXT PRIMARY KEY, tag TEXT NOT NULL, vector BLOB NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [("format", _FORMAT), ("model_id", model_id), ("dimension", str(dimension))],
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.close()
        raise
    return conn


def _check(conn: sqlite3.Connection, *, model_id: str, dimension: int) -> None:
    """`_Unreadable` unless the file holds this index's tables, for this model and dimension."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if tables != {"meta", "vectors"}:
        raise _Unreadable
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    if meta != {"format": _FORMAT, "model_id": model_id, "dimension": str(dimension)}:
        raise _Unreadable


def _open(path: Path, *, model_id: str, dimension: int) -> sqlite3.Connection:
    """The index at `path`; a file this index cannot use is deleted, with any journal beside
    it (a hot journal would otherwise be played back into the new file), and made anew."""
    if os.path.lexists(path):
        conn: sqlite3.Connection | None = None
        try:
            conn = _connect(path)
            _check(conn, model_id=model_id, dimension=dimension)
        except _Unreadable:
            pass
        except sqlite3.DatabaseError as exc:
            if exc.sqlite_errorcode & 0xFF not in _UNREADABLE:
                if conn is not None:
                    conn.close()
                raise
        else:
            assert conn is not None
            return conn
        if conn is not None:
            conn.close()
        path.unlink()
        for suffix in _SIDE_FILES:
            Path(f"{path}{suffix}").unlink(missing_ok=True)
    return _create(path, model_id=model_id, dimension=dimension)


class VectorIndex:
    """The stored vector of each item, kept only for the claim it was made from."""

    def __init__(self, path: Path, *, model_id: str, dimension: int) -> None:
        self._dimension = dimension
        self._conn: sqlite3.Connection | None = None
        failed = False
        try:
            self._conn = _open(path, model_id=model_id, dimension=dimension)
        except (sqlite3.Error, OSError):
            failed = True
        if failed:
            raise StoreError(INDEX_FAILED)

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise sqlite3.ProgrammingError("closed")
        return self._conn

    def load(self, tags: Mapping[str, str]) -> dict[str, list[float]]:
        """The stored vector of each id in `tags` whose stored tag is `tags[id]`."""
        width = self._dimension * array("d").itemsize
        found: dict[str, list[float]] = {}
        failed = False
        try:
            for item_id, tag, blob in self._connection().execute(
                "SELECT id, tag, vector FROM vectors"
            ):
                if item_id not in tags or tags[item_id] != tag or len(blob) != width:
                    continue
                vector = array("d")
                vector.frombytes(blob)
                found[item_id] = vector.tolist()
        except (sqlite3.Error, OSError):
            failed = True
        if failed:
            raise StoreError(INDEX_FAILED)
        return found

    def replace(
        self, rows: Mapping[str, tuple[str, Sequence[float]]], *, keep: Collection[str]
    ) -> None:
        """Store each id's (tag, vector), then delete every id not in `keep`, in one
        transaction: a failure changes no row."""
        for _, vector in rows.values():
            if len(vector) != self._dimension:
                raise ValueError("a vector's length is not the index's dimension")
        kept = set(keep)
        failed = False
        try:
            conn = self._connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(
                    "INSERT INTO vectors (id, tag, vector) VALUES (?, ?, ?) "
                    "ON CONFLICT (id) DO UPDATE SET tag = excluded.tag, vector = excluded.vector",
                    [
                        (item_id, tag, array("d", vector).tobytes())
                        for item_id, (tag, vector) in rows.items()
                    ],
                )
                gone = [
                    (item_id,)
                    for (item_id,) in conn.execute("SELECT id FROM vectors").fetchall()
                    if item_id not in kept
                ]
                conn.executemany("DELETE FROM vectors WHERE id = ?", gone)
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        except (sqlite3.Error, OSError):
            failed = True
        if failed:
            raise StoreError(INDEX_FAILED)

    def close(self) -> None:
        """Close the file; a second call does nothing."""
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()
