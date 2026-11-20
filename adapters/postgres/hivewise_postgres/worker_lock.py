"""The `kb worker` lock: a Postgres session advisory lock, held on a connection of its own.

One store runs one schedule. Two workers over one store would each list the same due
messages and harvest the same due sources, so `kb worker` takes this lock before its first
tick, checks it at the start of every tick, and holds it until it stops.

The lock lives on a dedicated connection, never the store's: the store replaces a lost
connection on its next call, which would drop a session lock without a word. Here a lost
connection reads as "not held", and `ensure` takes the lock again on a new one.

Advisory locks are database-wide, and a store is a schema of a database (the first one on
the DSN's search path), so the key is derived from `HIVEWISE_WORKER_LOCK` and that schema:
two stores in one database each run their own worker. Every error leaves as a StoreError
naming its type only, as `connection` does.
"""

from __future__ import annotations

import hashlib

import psycopg
from psycopg.rows import dict_row

from hivewise_core.errors import StoreError
from hivewise_postgres.connection import HIVEWISE_WORKER_LOCK, Connection

# Whether this session holds the advisory lock with the bigint key `high << 32 | low`: a
# bigint key is recorded with its high half in classid, its low half in objid and objsubid 1.
_HELD = (
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted"
    " AND pid = pg_backend_pid() AND objsubid = 1"
    " AND classid::bigint = %(high)s AND objid::bigint = %(low)s) AS held"
)


def worker_lock_key(schema: str | None) -> int:
    """The signed 64-bit advisory key of the worker lock of the store in `schema`."""
    seed = f"{HIVEWISE_WORKER_LOCK}:{schema or ''}".encode()
    return int.from_bytes(hashlib.sha256(seed).digest()[:8], "big", signed=True)


def _error(exc: psycopg.Error) -> StoreError:
    return StoreError(f"postgres: {type(exc).__name__}")


class WorkerLock:
    """The worker lock of the store the DSN opens. It connects only in `acquire`."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: Connection | None = None
        self._key: int | None = None

    def __repr__(self) -> str:  # the DSN may hold a password
        return f"WorkerLock(held={self._conn is not None})"

    def acquire(self) -> bool:
        """Take the lock unless another session holds it; whether this one holds it now. A
        connection lost since the last take is closed and replaced first. StoreError when
        the database cannot be reached."""
        if self.held():
            return True
        self.release()
        try:
            conn: Connection = psycopg.connect(self._dsn, autocommit=True, row_factory=dict_row)
        except psycopg.Error as exc:
            raise _error(exc) from None
        try:
            row = conn.execute("SELECT current_schema() AS schema").fetchone()
            key = worker_lock_key(None if row is None else row["schema"])
            taken = conn.execute("SELECT pg_try_advisory_lock(%s) AS taken", (key,)).fetchone()
        except psycopg.Error as exc:
            conn.close()
            raise _error(exc) from None
        if taken is None or not taken["taken"]:
            conn.close()
            return False
        self._conn, self._key = conn, key
        return True

    def held(self) -> bool:
        """Whether this lock's session still holds it, as the server says; False when it was
        never taken or its connection is lost."""
        conn, key = self._conn, self._key
        if conn is None or key is None or conn.closed:
            return False
        unsigned = key & 0xFFFF_FFFF_FFFF_FFFF
        try:
            row = conn.execute(_HELD, {"high": unsigned >> 32, "low": unsigned & 0xFFFF_FFFF})
            found = row.fetchone()
        except psycopg.Error:
            return False
        return bool(found and found["held"])

    def ensure(self) -> bool:
        """Whether the lock is held, taking it again when it is not; False, never an error,
        when the database cannot be reached."""
        try:
            return self.acquire()
        except StoreError:
            return False

    def release(self) -> None:
        """Close the lock's connection, which releases the lock; nothing when none is open."""
        conn, self._conn, self._key = self._conn, None, None
        if conn is not None:
            conn.close()
