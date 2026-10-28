"""OpenCode sessions: one SQLite database, ``~/.local/share/opencode/opencode.db`` (WAL mode).

Adapted from session-browser's ``sources/opencode.py`` (MIT; see ``NOTICE``), its database
reading only. OpenCode writes no file per session: every session is rows in one database,
and a sub-agent is a child session whose ``parent_id`` names the session that started it.
A root session (no ``parent_id``) is one transcript, its descendants folded in: their
assistant prose is kept, but a descendant's user messages are prompts the parent agent
wrote, the sub-agent's sidechain, and are not turns.

The database is mid-migration and can hold two layouts at once. Its sessions are the
union of the two, by id: a session the v2 store holds is read from v2, and one only the
legacy store holds is read from legacy. Times are epoch milliseconds, and ``data`` is JSON:

- v2: ``session_v2(id, parent_id, directory, time_created, ...)`` and
  ``session_message(id, session_id, type, seq, time_created, data)``.
  A ``user`` message's ``data.text`` is what the user typed. An ``assistant`` message's
  ``data.content`` is a list of parts: its ``text`` parts are the reply's prose, and its
  ``reasoning`` and ``tool`` parts are dropped. The ``system``, ``synthetic``,
  ``compaction`` (OpenCode's summary of older history), ``idle`` and ``model-switched``
  messages are OpenCode's own, and are dropped. A session's messages are ordered by
  ``seq``, then ``id``.
- legacy: ``session(id, parent_id, directory, time_created, ...)``,
  ``message(id, session_id, time_created, data)`` whose ``data.role`` is ``user`` or
  ``assistant``, and ``part(id, message_id, session_id, time_created, data)`` whose
  ``data.type`` is ``text``, ``reasoning``, ``tool``, ``step-start``, ``step-finish``,
  ``patch``, ``compaction`` and so on. A message's ``text`` parts are its turn; every other
  part is dropped. A user message holding a ``compaction`` part asked for OpenCode's
  summary, and an assistant message whose ``data.summary`` is set is that summary; neither
  is a turn. Ids are not chronological, so messages and parts are ordered by
  ``time_created``, then ``id``.

In both layouts a ``text`` part flagged ``synthetic`` (text OpenCode attached) or
``ignored`` is dropped. A database with neither layout is one this module does not
recognise, and yields nothing.

The database is the user's live one. It is only ever opened read-only (``mode=ro``), so
nothing here can write to it, checkpoint its WAL or migrate it, and the ``opencode`` binary
is never run. Every ``sqlite3.Error`` is caught: an absent, unreadable or locked database
(a WAL database whose ``-shm`` cannot be created in a read-only directory, say) yields
nothing, silently, rather than raising and pausing every other session source with it.

A caller reading many sessions reads them through one ``OpenCodeReader``: one connection,
and each layout's session rows read once, however many sessions it reads. Its ``ended_at``
dates a session from its messages' times alone, without their ``data``, so a session
already read can be found unchanged without being parsed again.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict, deque
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, NamedTuple

from hivewise_connectors.sessions.transcript import Transcript, Turn

_Layout = Literal["v2", "legacy"]

# The columns read from each table, by layout, in order of preference. A layout is present
# when every one of its tables has every one of these columns.
_LAYOUTS: dict[_Layout, dict[str, frozenset[str]]] = {
    "v2": {
        "session_v2": frozenset({"id", "parent_id", "directory", "time_created"}),
        "session_message": frozenset({"id", "session_id", "type", "seq", "time_created", "data"}),
    },
    "legacy": {
        "session": frozenset({"id", "parent_id", "directory", "time_created"}),
        "message": frozenset({"id", "session_id", "time_created", "data"}),
        "part": frozenset({"id", "message_id", "session_id", "time_created", "data"}),
    },
}
# Each layout's session table, and the message table whose times date its sessions. Table
# names reach SQL text only from these constants.
_SESSIONS: dict[_Layout, str] = {"v2": "session_v2", "legacy": "session"}
_MESSAGES: dict[_Layout, str] = {"v2": "session_message", "legacy": "message"}

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)
# The epoch-millisecond times a datetime can hold: the only ones `_utc` reads.
_MS_MIN = (datetime.min.replace(tzinfo=UTC) - _EPOCH) // _MS
_MS_MAX = (datetime.max.replace(tzinfo=UTC) - _EPOCH) // _MS


class _Session(NamedTuple):
    id: str
    parent_id: str | None
    directory: str | None
    created: int | None


class _Index(NamedTuple):
    """One layout's session rows by id, and each session's children, oldest first."""

    sessions: dict[str, _Session]
    children: dict[str, list[_Session]]


class OpenCodeReader:
    """A read-only connection to an OpenCode database, for reading many sessions.

    The connection is opened once, here, and each layout's session rows are read here once,
    so reading every session reads the session tables once rather than once per session.
    ``available`` is False when the database cannot be opened or read or has neither
    layout; then, as after ``close``, ``roots`` is empty and ``ended_at`` and ``parse`` are
    None. A ``sqlite3.Error`` while one session is read gives None for that session. Use
    it as a context manager, or call ``close``.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._indexes: list[tuple[_Layout, _Index]] = []
        try:
            # as_uri() escapes a path holding "?", "#" or "%", which would otherwise end the
            # path and start the query.
            conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True)
        except (sqlite3.Error, OSError, ValueError):
            return
        try:
            indexes = [(layout, _index(conn, layout)) for layout in _layouts(conn)]
        except sqlite3.Error:
            indexes = []
        if not indexes:
            conn.close()
            return
        self._conn, self._indexes = conn, indexes

    @property
    def available(self) -> bool:
        return self._conn is not None

    def __enter__(self) -> OpenCodeReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the connection; the reader reads nothing after."""
        if self._conn is not None:
            self._conn.close()
        self._conn, self._indexes = None, []

    def roots(self) -> list[str]:
        """Every root session's id: v2's, then the legacy roots v2 does not hold.

        Within each layout the roots are oldest ``time_created`` first, then by id. A child
        session (one with a ``parent_id``) is part of its root's transcript, not a session
        of its own.
        """
        held: set[str] = set()
        roots: list[str] = []
        for _, index in self._indexes:
            roots += [
                session.id
                for session in sorted(index.sessions.values(), key=_age)
                if session.parent_id is None and session.id not in held
            ]
            held |= index.sessions.keys()
        return roots

    def ended_at(self, session_id: str) -> datetime | None:
        """When the session ended, as ``parse`` dates it, read without any message's data.

        The latest message time in the session's tree, from one query over the times alone,
        else the session's ``time_created``. None when the session is not in the database,
        when nothing dates it, or when its messages cannot be read.
        """
        conn, found = self._conn, self._holding(session_id)
        if conn is None or found is None:
            return None
        layout, index = found
        tree = _tree(index.children, session_id)
        marks = ", ".join("?" * len(tree))
        try:
            # Only a time `_utc` reads can date the session, so the latest is the one
            # `parse` finds.
            [latest] = conn.execute(
                f"SELECT MAX(time_created) FROM {_MESSAGES[layout]}"
                f" WHERE session_id IN ({marks}) AND typeof(time_created) = 'integer'"
                " AND time_created BETWEEN ? AND ?",
                (*tree, _MS_MIN, _MS_MAX),
            ).fetchone()
        except sqlite3.Error:
            return None
        ended = _utc(_int(latest))
        return ended if ended is not None else _utc(index.sessions[session_id].created)

    def parse(self, session_id: str) -> Transcript | None:
        """The session's turns and its descendants' assistant turns after them, possibly none.

        The session and its descendants are read from v2 when the v2 store holds the
        session, else from legacy. Each session's messages are read in its layout's order:
        the root's first, then its descendants', breadth-first and oldest first among
        siblings. ``cwd`` is the session's ``directory``, ``started_at`` its
        ``time_created``, and ``ended_at`` the latest message time in the tree, falling back
        to ``started_at``. ``path`` is the database's.

        None when the session is not in the database, when it cannot be read, or when
        nothing dates it.
        """
        conn, found = self._conn, self._holding(session_id)
        if conn is None or found is None:
            return None
        layout, index = found
        try:
            return _project(conn, layout, index, self.db_path, session_id)
        except sqlite3.Error:
            return None

    def _holding(self, session_id: str) -> tuple[_Layout, _Index] | None:
        """The first layout, in order of preference, that holds the session, with its index."""
        return next(
            ((layout, index) for layout, index in self._indexes if session_id in index.sessions),
            None,
        )


def discover_opencode(db_path: Path) -> Iterator[str]:
    """Every root session's id, as ``OpenCodeReader.roots`` gives them, from one reader.

    An absent or unopenable database, or one with neither layout, yields nothing.
    """
    with OpenCodeReader(db_path) as reader:
        roots = reader.roots()
    yield from roots


def parse_opencode(db_path: Path, session_id: str) -> Transcript | None:
    """The session as ``OpenCodeReader.parse`` reads it, from one reader.

    None too when the database cannot be opened or read, or has neither layout.
    """
    with OpenCodeReader(db_path) as reader:
        return reader.parse(session_id)


def _layouts(conn: sqlite3.Connection) -> list[_Layout]:
    """The layouts whose tables and columns are all present, in order of preference."""
    return [
        layout
        for layout, tables in _LAYOUTS.items()
        if all(columns <= _columns(conn, table) for table, columns in tables.items())
    ]


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """The table's column names; none when it does not exist."""
    return {row[0] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _project(
    conn: sqlite3.Connection, layout: _Layout, index: _Index, db_path: Path, session_id: str
) -> Transcript | None:
    root = index.sessions[session_id]
    turns: list[Turn] = []
    last: datetime | None = None
    for sid in _tree(index.children, session_id):
        for created, turn in _messages(conn, layout, sid):
            stamp = _utc(created)
            if stamp is not None and (last is None or stamp > last):
                last = stamp
            # A descendant's user message is the parent agent's prompt to its sub-agent.
            if turn is not None and (sid == session_id or turn.role == "assistant"):
                turns.append(turn)
    started = _utc(root.created)
    ended = last if last is not None else started
    if ended is None:
        return None
    return Transcript(
        cli="opencode",
        session_id=session_id,
        path=str(db_path),
        cwd=root.directory,
        started_at=started,
        ended_at=ended,
        turns=turns,
    )


def _sessions(conn: sqlite3.Connection, layout: _Layout) -> dict[str, _Session]:
    """Every session row by id. Session rows are metadata only, so reading them all is cheap."""
    rows = conn.execute(f"SELECT id, parent_id, directory, time_created FROM {_SESSIONS[layout]}")
    return {
        sid: _Session(sid, _str(parent), _str(directory), _int(created))
        for sid, parent, directory, created in rows
        if isinstance(sid, str)
    }


def _index(conn: sqlite3.Connection, layout: _Layout) -> _Index:
    """The layout's session rows, and each session's children, oldest first."""
    sessions = _sessions(conn, layout)
    children: dict[str, list[_Session]] = defaultdict(list)
    for session in sorted(sessions.values(), key=_age):
        if session.parent_id is not None:
            children[session.parent_id].append(session)
    return _Index(sessions, dict(children))


def _tree(children: dict[str, list[_Session]], root: str) -> list[str]:
    """``root`` and every descendant, breadth-first, siblings in the order ``children``
    holds them, oldest first.

    A session is visited once, so a corrupt ``parent_id`` cycle cannot loop.
    """
    order: list[str] = []
    seen = {root}
    queue = deque([root])
    while queue:
        sid = queue.popleft()
        order.append(sid)
        for child in children.get(sid, []):
            if child.id not in seen:
                seen.add(child.id)
                queue.append(child.id)
    return order


def _age(session: _Session) -> tuple[int, str]:
    """Oldest ``time_created`` first, then by id; a session with no time sorts first."""
    return (session.created or 0, session.id)


def _messages(
    conn: sqlite3.Connection, layout: _Layout, session_id: str
) -> Iterator[tuple[int | None, Turn | None]]:
    """Each of the session's messages in order: its ``time_created`` and its turn, if any."""
    if layout == "v2":
        rows = conn.execute(
            "SELECT type, time_created, data FROM session_message WHERE session_id = ?"
            " ORDER BY seq, id",
            (session_id,),
        ).fetchall()
        for kind, created, data in rows:
            yield _int(created), _v2_turn(kind, _loads(data))
        return
    parts: dict[object, list[dict[str, Any]]] = defaultdict(list)
    for message_id, data in conn.execute(
        "SELECT message_id, data FROM part WHERE session_id = ? ORDER BY time_created, id",
        (session_id,),
    ):
        parts[message_id].append(_loads(data))
    rows = conn.execute(
        "SELECT id, time_created, data FROM message WHERE session_id = ? ORDER BY time_created, id",
        (session_id,),
    ).fetchall()
    for message_id, created, data in rows:
        yield _int(created), _legacy_turn(_loads(data), parts.get(message_id, []))


def _v2_turn(kind: object, data: dict[str, Any]) -> Turn | None:
    if kind == "user":
        text = data.get("text")
        text = text.strip() if isinstance(text, str) else ""
        return Turn(role="user", text=text) if text else None
    if kind == "assistant":
        # A reply that only reasoned or called tools has no prose, and so is not a turn.
        text = _text(data.get("content"))
        return Turn(role="assistant", text=text) if text else None
    return None


def _legacy_turn(info: dict[str, Any], parts: list[dict[str, Any]]) -> Turn | None:
    role = info.get("role")
    if role == "user":
        # Asking for a compaction: OpenCode wrote it, the user never typed it.
        if any(part.get("type") == "compaction" for part in parts):
            return None
        text = _text(parts)
        return Turn(role="user", text=text) if text else None
    if role == "assistant":
        # The compaction summary. A user message's ``summary`` is its diff summary, so the
        # rule is the assistant's alone.
        if info.get("summary"):
            return None
        text = _text(parts)
        return Turn(role="assistant", text=text) if text else None
    return None


def _text(parts: object) -> str:
    """The ``text`` parts that are neither ``synthetic`` nor ``ignored``, joined by newlines.

    ``reasoning``, ``tool`` and every other part type are dropped.
    """
    if not isinstance(parts, list):
        return ""
    texts = [
        part["text"].strip()
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and not part.get("synthetic")
        and not part.get("ignored")
        and isinstance(part.get("text"), str)
        and part["text"].strip()
    ]
    return "\n".join(texts)


def _loads(value: object) -> dict[str, Any]:
    """A ``data`` column as a JSON object; {} for one that does not parse or is not an object."""
    if not isinstance(value, str | bytes):
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _utc(ms: int | None) -> datetime | None:
    """Epoch milliseconds as an aware UTC datetime; None for none or one out of range."""
    if ms is None or not _MS_MIN <= ms <= _MS_MAX:
        return None
    return _EPOCH + ms * _MS


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: object) -> str | None:
    """``value`` when it is a non-empty string, else None."""
    return value if isinstance(value, str) and value else None
