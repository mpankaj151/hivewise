"""The git store's vector index: `local/vectors.sqlite`, a stdlib SQLite file outside every
repository.

One row an item: its id, a tag (the HMAC of its claim under the KB secret, so a stored vector is
used only for the claim it was made from) and its vector as float64 bytes. The file is made
0600, uses SQLite's rollback journal (never WAL, which keeps deleted pages in a second file) and
`secure_delete`, so a dropped row's bytes are overwritten. A file SQLite cannot read, without the
tables, or written for another model or dimension is deleted and made empty: losing it costs one
embedding of every claim. Every other failure is `StoreError(INDEX_FAILED)`, which says nothing
of SQLite's message or the path.

Another connection's rebuild unlinks the file and makes a new one at the path, so `load` and
`replace` first compare the file at the path with the one the connection has open (its device
and inode) and, when they differ, open the file there.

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
# SQLite's primary result codes for a file another connection holds: never damage.
_HELD = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
_SIDE_FILES = ("-journal", "-wal", "-shm")
_META_TABLE = "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
_VECTORS_TABLE = (
    "CREATE TABLE vectors (id TEXT PRIMARY KEY, tag TEXT NOT NULL, vector BLOB NOT NULL)"
)
# Every row of sqlite_master in a file this index made, as SQLite records it.
_SCHEMA = {
    ("table", "meta", _META_TABLE),
    ("index", "sqlite_autoindex_meta_1", None),
    ("table", "vectors", _VECTORS_TABLE),
    ("index", "sqlite_autoindex_vectors_1", None),
}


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


def _code(exc: sqlite3.Error) -> int:
    """SQLite's primary result code for `exc`; 0 for an error SQLite did not raise."""
    return int(getattr(exc, "sqlite_errorcode", 0)) & 0xFF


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
        conn.execute(_META_TABLE)
        conn.execute(_VECTORS_TABLE)
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [("format", _FORMAT), ("model_id", model_id), ("dimension", str(dimension))],
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.close()
        raise
    return conn


def _rebuild(path: Path, *, model_id: str, dimension: int) -> sqlite3.Connection:
    """Delete the file at `path`, with any journal beside it (a hot journal would otherwise be
    played back into the new file), and make the index anew."""
    path.unlink(missing_ok=True)
    for suffix in _SIDE_FILES:
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    return _create(path, model_id=model_id, dimension=dimension)


def _check(conn: sqlite3.Connection, *, model_id: str, dimension: int) -> None:
    """`_Unreadable` unless the file holds exactly this index's tables, for this model and
    dimension. A lock is not damage: a file another connection holds is never rebuilt."""
    meta: dict[str, str] | None = None
    try:
        schema = set(conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall())
        if schema == _SCHEMA:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            conn.execute("SELECT id, tag, vector FROM vectors LIMIT 0").fetchall()
    except sqlite3.Error as exc:
        if _code(exc) in _HELD:
            raise
        meta = None
    if meta != {"format": _FORMAT, "model_id": model_id, "dimension": str(dimension)}:
        raise _Unreadable


def _identity(path: Path) -> tuple[int, int]:
    """The device and inode of the file at `path`."""
    found = os.stat(path)
    return found.st_dev, found.st_ino


def _open(path: Path, *, model_id: str, dimension: int, rebuild: bool = True) -> sqlite3.Connection:
    """The index at `path`; a file this index cannot use is rebuilt empty, or, with `rebuild`
    False, is `_Unreadable` and left as it is (ruling T8-1)."""
    if not os.path.lexists(path):
        return _create(path, model_id=model_id, dimension=dimension)
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect(path)
        _check(conn, model_id=model_id, dimension=dimension)
    except _Unreadable:
        pass
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        if _code(exc) not in _UNREADABLE:
            raise
    else:
        assert conn is not None
        return conn
    if conn is not None:
        conn.close()
    if not rebuild:
        raise _Unreadable
    return _rebuild(path, model_id=model_id, dimension=dimension)


class VectorIndex:
    """The stored vector of each item, kept only for the claim it was made from."""

    def __init__(self, path: Path, *, model_id: str, dimension: int) -> None:
        self._path = path
        self._model_id = model_id
        self._dimension = dimension
        self._conn: sqlite3.Connection | None = None
        # The device and inode of the file `_conn` has open.
        self._file: tuple[int, int] | None = None
        failed = False
        try:
            self._conn = _open(path, model_id=model_id, dimension=dimension)
            self._file = _identity(path)
        except (sqlite3.Error, OSError):
            failed = True
        if failed:
            self.close()
            raise StoreError(INDEX_FAILED)

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise sqlite3.ProgrammingError("closed")
        return self._conn

    def _follow(self, *, rebuild: bool) -> bool:
        """Open the file now at the path when it is not the one the connection has open: the
        old connection is closed only once the new one stands. False when there is nothing to
        read and nothing may be made: with `rebuild` False, no file at the path, or one this
        index cannot use (left as it is, ruling T8-1). A closed index stays closed. Every
        other failure is `INDEX_FAILED`, raised outside every handler."""
        if self._conn is None:
            return True  # `_connection` says it is closed
        failed = False
        try:
            try:
                now: tuple[int, int] | None = _identity(self._path)
            except FileNotFoundError:
                now = None
            if now is not None and now == self._file:
                return True
            if now is None and not rebuild:
                return False
            conn = _open(
                self._path, model_id=self._model_id, dimension=self._dimension, rebuild=rebuild
            )
            try:
                opened = _identity(self._path)
            except BaseException:
                conn.close()
                raise
        except _Unreadable:
            return False
        except (sqlite3.Error, OSError):
            failed = True
        if failed:
            raise StoreError(INDEX_FAILED)
        old, self._conn, self._file = self._conn, conn, opened
        old.close()
        return True

    def load(self, tags: Mapping[str, str], *, rebuild: bool = True) -> dict[str, list[float]]:
        """The stored vector of each id in `tags` whose stored tag is `tags[id]`, read from the
        file now at the path. A file found corrupt here is rebuilt empty, and the answer is
        `{}`: every claim is embedded again; a missing one is made empty, as an open makes it.
        With `rebuild` False (a load under the store's shared lock, which writes nothing:
        ruling T8-1), a corrupt file answers `{}` and is left as it is, unlinked and remade by
        no one but a later load that may rebuild, and a missing one answers `{}` and is not
        made."""
        if not self._follow(rebuild=rebuild):
            return {}
        width = self._dimension * array("d").itemsize
        found: dict[str, list[float]] = {}
        damaged = failed = False
        try:
            for item_id, tag, blob in self._connection().execute(
                "SELECT id, tag, vector FROM vectors"
            ):
                if item_id not in tags or tags[item_id] != tag or len(blob) != width:
                    continue
                vector = array("d")
                vector.frombytes(blob)
                found[item_id] = vector.tolist()
        except sqlite3.Error as exc:
            damaged = _code(exc) in _UNREADABLE
            failed = not damaged
        except OSError:
            failed = True
        if damaged and not rebuild:
            return {}
        if damaged:
            self.rebuild()
            return {}
        if failed:
            raise StoreError(INDEX_FAILED)
        return found

    def rebuild(self) -> None:
        """Close the file, delete it with any journal beside it and make the index anew,
        empty: what a load does with a corrupt file, and what a write under the store's
        exclusive lock does when `replace` finds one (ruling FW-2). `INDEX_FAILED` when the new
        file cannot be made."""
        self.close()
        failed = False
        try:
            self._conn = _rebuild(self._path, model_id=self._model_id, dimension=self._dimension)
            self._file = _identity(self._path)
        except (sqlite3.Error, OSError):
            failed = True
        if failed:
            raise StoreError(INDEX_FAILED)

    def replace(
        self, rows: Mapping[str, tuple[str, Sequence[float]]], *, keep: Collection[str]
    ) -> None:
        """Store each id's (tag, vector) in the file now at the path (made, as an open makes
        it, when missing), then delete every id not in `keep`, in one transaction: a failure,
        a vector of another length among them, changes no row. A file now at the path that is
        not the one open and that this index cannot use is rebuilt empty first, with no error
        (`_follow`); the rows it lost are refilled at the next load, which embeds each claim
        with no row again. A file found corrupt inside the transaction is `INDEX_FAILED`; the
        store's next write (`rebuild`) or next open's `load` rebuilds it."""
        if any(len(vector) != self._dimension for _, vector in rows.values()):
            raise StoreError(INDEX_FAILED)
        self._follow(rebuild=True)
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
        conn, self._conn, self._file = self._conn, None, None
        if conn is not None:
            conn.close()
