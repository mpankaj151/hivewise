"""OpenCode sessions: one SQLite database, ``~/.local/share/opencode/opencode.db`` (WAL mode).

Adapted from session-browser's ``sources/opencode.py`` (MIT; see ``NOTICE``), its database
reading only. OpenCode writes no file per session: every session is rows in one database,
and a sub-agent is a child session whose ``parent_id`` names the session that started it.
A root session (no ``parent_id``) is one transcript, its descendants folded in.

The database is mid-migration and can hold two layouts at once. Times are epoch
milliseconds, and ``data`` is JSON:

- v2, read whenever its tables are there: ``session_v2(id, parent_id, directory,
  time_created, ...)`` and ``session_message(id, session_id, type, seq, time_created, data)``.
  A ``user`` message's ``data.text`` is what the user typed. An ``assistant`` message's
  ``data.content`` is a list of parts: its ``text`` parts are the reply's prose, and its
  ``reasoning`` and ``tool`` parts are dropped. The ``system``, ``synthetic``,
  ``compaction`` (OpenCode's summary of older history), ``idle`` and ``model-switched``
  messages are OpenCode's own, and are dropped. A session's messages are ordered by
  ``seq``, then ``id``.
- legacy, read when v2 is absent: ``session(id, parent_id, directory, time_created, ...)``,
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
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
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
# Each layout's session table. Table names reach SQL text only from these constants.
_SESSIONS: dict[_Layout, str] = {"v2": "session_v2", "legacy": "session"}


class _Session(NamedTuple):
    id: str
    parent_id: str | None
    directory: str | None
    created: int | None


def discover_opencode(db_path: Path) -> Iterator[str]:
    """Every root session's id, oldest ``time_created`` first, then by id.

    The roots come from the present layout, v2 preferred. A child session (one with a
    ``parent_id``) is part of its root's transcript, not a session of its own. An absent or
    unopenable database, or one with neither layout, yields nothing.
    """
    yield from _read(db_path, _root_ids) or []


def parse_opencode(db_path: Path, session_id: str) -> Transcript | None:
    """The session's user and assistant turns, its descendants' after its own, possibly none.

    Each session's messages are read in its layout's order: the root's first, then its
    descendants', breadth-first and oldest first among siblings. ``cwd`` is the session's
    ``directory``, ``started_at`` its ``time_created``, and ``ended_at`` the latest message
    time in the tree, falling back to ``started_at``. ``path`` is the database's.

    None when the database cannot be opened or read, when it has neither layout, when the
    session is not in it, or when nothing dates the session.
    """
    return _read(db_path, lambda conn, layout: _transcript(conn, layout, db_path, session_id))


def _read[T](db_path: Path, read: Callable[[sqlite3.Connection, _Layout], T]) -> T | None:
    """``read`` over a read-only connection to the database and its layout.

    None when the database cannot be opened, has neither layout, or raises any
    ``sqlite3.Error`` while it is read. The connection is always closed.
    """
    try:
        # as_uri() escapes a path holding "?", "#" or "%", which would otherwise end the
        # path and start the query.
        conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True)
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        layout = _layout(conn)
        return None if layout is None else read(conn, layout)
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _layout(conn: sqlite3.Connection) -> _Layout | None:
    """The first layout in preference order whose tables and columns are all present."""
    for layout, tables in _LAYOUTS.items():
        if all(columns <= _columns(conn, table) for table, columns in tables.items()):
            return layout
    return None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """The table's column names; none when it does not exist."""
    return {row[0] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _root_ids(conn: sqlite3.Connection, layout: _Layout) -> list[str]:
    rows = conn.execute(
        f"SELECT id FROM {_SESSIONS[layout]} WHERE parent_id IS NULL OR parent_id = ''"
        " ORDER BY time_created, id"
    )
    return [row[0] for row in rows if isinstance(row[0], str)]


def _transcript(
    conn: sqlite3.Connection, layout: _Layout, db_path: Path, session_id: str
) -> Transcript | None:
    sessions = _sessions(conn, layout)
    root = sessions.get(session_id)
    if root is None:
        return None
    turns: list[Turn] = []
    last: datetime | None = None
    for sid in _tree(sessions, session_id):
        for created, turn in _messages(conn, layout, sid):
            stamp = _utc(created)
            if stamp is not None and (last is None or stamp > last):
                last = stamp
            if turn is not None:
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


def _tree(sessions: dict[str, _Session], root: str) -> list[str]:
    """``root`` and every descendant, breadth-first, siblings by ``time_created`` then id.

    A session is visited once, so a corrupt ``parent_id`` cycle cannot loop.
    """
    children: dict[str, list[_Session]] = defaultdict(list)
    for session in sessions.values():
        if session.parent_id is not None:
            children[session.parent_id].append(session)
    order: list[str] = []
    seen = {root}
    queue = deque([root])
    while queue:
        sid = queue.popleft()
        order.append(sid)
        for child in sorted(children[sid], key=lambda s: (s.created or 0, s.id)):
            if child.id not in seen:
                seen.add(child.id)
                queue.append(child.id)
    return order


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
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms // 1000, UTC) + timedelta(milliseconds=ms % 1000)
    except (OverflowError, OSError, ValueError):
        return None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: object) -> str | None:
    """``value`` when it is a non-empty string, else None."""
    return value if isinstance(value, str) and value else None
