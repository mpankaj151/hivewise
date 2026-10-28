"""A synthetic OpenCode database, built in a test's ``tmp_path``; no ``.db`` is committed.

Every id, path and line of text here is invented. The tables carry the column names a real
OpenCode database has (a subset of them), and ``data`` holds the JSON shapes it writes. Both
layouts describe the same sessions with different text, every line of legacy text starting
``LEGACY``, so a test can tell which layout the parser read. Text the parser must drop is a
marker listed in ``DROPPED``.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = "ses_fixture_root"
CHILD = "ses_fixture_child"  # a sub-agent ROOT started
# Sorts after ROOT by id but was created a day before it.
EARLY = "ses_zz_fixture_early"
V2_ONLY = "ses_fixture_v2_only"  # a root the v2 store has and the legacy one lacks
# A root only the legacy store has, created between ROOT and V2_ONLY.
LEGACY_ONLY = "ses_fixture_legacy_only"
CWD = "/Users/dev/projects/ledger"
STARTED = datetime(2026, 10, 2, 10, 0, tzinfo=UTC)  # ROOT's time_created

DROPPED = (
    "REASONING-ONLY",
    "TOOL-INPUT-ONLY",
    "TOOL-OUTPUT-ONLY",
    "SYSTEM-ONLY",
    "COMPACTION-ONLY",
    "COMPACTION-SUMMARY-ONLY",
    "SYNTHETIC-ONLY",
    "SYNTHETIC-PART-ONLY",
    "IGNORED-ONLY",
)


def at(minutes: float) -> datetime:
    """``minutes`` after ROOT was created."""
    return STARTED + timedelta(minutes=minutes)


def _ms(minutes: float) -> int:
    """``at(minutes)`` as OpenCode stores a time: epoch milliseconds."""
    return int(at(minutes).timestamp() * 1000)


# (id, parent_id, directory, minutes): the same rows in both session tables.
_SESSIONS = [
    (ROOT, None, CWD, 0),
    (CHILD, ROOT, CWD, 2),
    (EARLY, None, "/Users/dev/projects/notes", -1440),
]

_TOOL = {
    "type": "tool",
    "id": "call_fixture_1",
    "name": "bash",
    "state": {
        "status": "completed",
        "input": {"command": "TOOL-INPUT-ONLY"},
        "content": [{"type": "text", "text": "TOOL-OUTPUT-ONLY"}],
    },
}

# (id, session_id, type, seq, minutes, data). The ids do not follow seq, so ordering by id
# would give other turns. msg_c's clock is set before msg_a's, which OpenCode would not
# write, only so that ordering by time_created gives other turns too: seq must win.
_V2_MESSAGES: list[tuple[str, str, str, int, float, dict[str, object]]] = [
    ("msg_e", ROOT, "user", 1, 0, {"text": "Rename the ledger column."}),
    (
        "msg_a",
        ROOT,
        "assistant",
        2,
        3,
        {
            "agent": "build",
            "model": {"id": "model-x", "providerID": "provider-x", "variant": "default"},
            "content": [
                {"type": "reasoning", "text": "REASONING-ONLY"},
                _TOOL,
                {"type": "text", "text": "Renamed it in the schema and the queries."},
            ],
        },
    ),
    ("msg_g", ROOT, "system", 3, 3.5, {"text": "SYSTEM-ONLY"}),
    ("msg_b", ROOT, "compaction", 4, 3.6, {"summary": "COMPACTION-ONLY", "reason": "auto"}),
    ("msg_d", ROOT, "synthetic", 5, 3.7, {"text": "SYNTHETIC-ONLY"}),
    ("msg_c", ROOT, "user", 6, 2, {"text": "Also update the migration."}),
    (
        "msg_f",
        ROOT,
        "assistant",
        7,
        6,
        {
            "content": [
                {"type": "text", "text": "Updated the migration too."},
                {"type": "text", "text": "SYNTHETIC-PART-ONLY", "synthetic": True},
                {"type": "text", "text": "IGNORED-ONLY", "ignored": True},
            ]
        },
    ),
    ("msg_k", CHILD, "user", 1, 2.5, {"text": "Find every use of the old column name."}),
    (
        "msg_j",
        CHILD,
        "assistant",
        2,
        7,  # the child's reply is the latest message in ROOT's tree
        {
            "content": [
                {"type": "reasoning", "text": "REASONING-ONLY"},
                {"type": "text", "text": "Found three uses, all in queries.py."},
            ]
        },
    ),
    ("msg_x", EARLY, "user", 1, -1440, {"text": "Draft the release notes."}),
    ("msg_y", V2_ONLY, "user", 1, 60, {"text": "Check the build."}),
]

# (id, session_id, minutes, data). The ids do not follow time_created.
_LEGACY_MESSAGES: list[tuple[str, str, float, dict[str, object]]] = [
    # A user message's ``summary`` is its diff summary, not a compaction.
    ("msg_3", ROOT, 0, {"role": "user", "summary": {"diffs": []}}),
    ("msg_1", ROOT, 1, {"role": "assistant", "path": {"cwd": CWD, "root": CWD}}),
    ("msg_2", ROOT, 2, {"role": "user"}),  # asks for a compaction
    ("msg_5", ROOT, 3, {"role": "assistant", "summary": True}),  # the compaction summary
    ("msg_4", ROOT, 4, {"role": "user"}),
    ("msg_6", ROOT, 6, {"role": "assistant"}),
    ("msg_8", CHILD, 2.5, {"role": "user"}),
    ("msg_7", CHILD, 7, {"role": "assistant"}),
    ("msg_0", EARLY, -1440, {"role": "user"}),
    ("msg_l1", LEGACY_ONLY, 30, {"role": "user"}),
    ("msg_l2", LEGACY_ONLY, 31, {"role": "assistant"}),
]

# (id, message_id, minutes, data). msg_1's two text parts have ids against their clock.
_LEGACY_PARTS: list[tuple[str, str, float, dict[str, object]]] = [
    ("prt_01", "msg_3", 0, {"type": "text", "text": "LEGACY Rename the ledger column."}),
    ("prt_19", "msg_1", 1.0, {"type": "step-start"}),
    ("prt_18", "msg_1", 1.1, {"type": "reasoning", "text": "REASONING-ONLY"}),
    (
        "prt_17",
        "msg_1",
        1.2,
        {
            "type": "tool",
            "tool": "bash",
            "state": {"input": {"command": "TOOL-INPUT-ONLY"}, "output": "TOOL-OUTPUT-ONLY"},
        },
    ),
    ("prt_16", "msg_1", 1.3, {"type": "text", "text": "LEGACY Renamed it in the schema."}),
    ("prt_15", "msg_1", 1.4, {"type": "text", "text": "LEGACY The tests pass."}),
    ("prt_14", "msg_1", 1.5, {"type": "step-finish", "reason": "stop"}),
    ("prt_21", "msg_2", 2, {"type": "compaction", "auto": True}),
    ("prt_22", "msg_2", 2, {"type": "text", "text": "COMPACTION-ONLY"}),
    ("prt_31", "msg_5", 3, {"type": "text", "text": "COMPACTION-SUMMARY-ONLY"}),
    ("prt_41", "msg_4", 4, {"type": "text", "text": "LEGACY Also update the migration."}),
    (
        "prt_42",
        "msg_4",
        4.1,
        {"type": "text", "text": "SYNTHETIC-PART-ONLY", "synthetic": True},
    ),
    ("prt_43", "msg_4", 4.2, {"type": "text", "text": "IGNORED-ONLY", "ignored": True}),
    ("prt_61", "msg_6", 6, {"type": "text", "text": "LEGACY Updated the migration too."}),
    (
        "prt_81",
        "msg_8",
        2.5,
        {"type": "text", "text": "LEGACY Find every use of the old column name."},
    ),
    (
        "prt_71",
        "msg_7",
        7,
        {"type": "text", "text": "LEGACY Found three uses, all in queries.py."},
    ),
    ("prt_01x", "msg_0", -1440, {"type": "text", "text": "LEGACY Draft the release notes."}),
    ("prt_l1", "msg_l1", 30, {"type": "text", "text": "LEGACY Tidy the imports."}),
    ("prt_l2", "msg_l2", 31, {"type": "text", "text": "LEGACY Tidied them."}),
]

_SESSION_COLUMNS = (
    "id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, slug TEXT, directory TEXT,"
    " title TEXT, version TEXT, time_created INTEGER, time_updated INTEGER"
)


def build_opencode_db(path: Path, *, v2: bool = True, legacy: bool = True) -> Path:
    """An OpenCode database at ``path`` holding the layouts asked for, in WAL mode.

    With neither layout it holds only an unrelated table. The WAL is checkpointed into the
    main file before the connection closes.
    """
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
        if legacy:
            _legacy(conn)
        if v2:
            _v2(conn)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


def add_bare_root(path: Path, session_id: str, *, minutes: float, v2: bool = True) -> None:
    """Add a root session with no messages to the v2 session table, or the legacy one."""
    conn = sqlite3.connect(path)
    try:
        table = "session_v2" if v2 else "session"
        row = _session_row(session_id, None, CWD, minutes)
        conn.execute(f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
        conn.commit()
    finally:
        conn.close()


def add_message(path: Path, session_id: str, *, minutes: float, text: str) -> None:
    """Add one v2 user message to ``session_id``, sent ``minutes`` after ROOT was created."""
    conn = sqlite3.connect(path)
    try:
        sent = _ms(minutes)
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, 'user', 99, ?, ?, ?)",
            (f"msg_added_{sent}", session_id, sent, sent, _data({"text": text}, minutes)),
        )
        conn.commit()
    finally:
        conn.close()


def _session_rows(extra: list[tuple[str, str | None, str, float]]) -> list[tuple[object, ...]]:
    return [_session_row(*session) for session in [*_SESSIONS, *extra]]


def _session_row(
    sid: str, parent: str | None, directory: str, minutes: float
) -> tuple[object, ...]:
    return (sid, "proj", parent, "slug", directory, "Title", "1.0.0", _ms(minutes), _ms(minutes))


def _v2(conn: sqlite3.Connection) -> None:
    conn.execute(f"CREATE TABLE session_v2 ({_SESSION_COLUMNS})")
    conn.execute(
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT,"
        " seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    conn.executemany(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        _session_rows([(V2_ONLY, None, CWD, 60)]),
    )
    conn.executemany(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (mid, sid, kind, seq, _ms(minutes), _ms(minutes), _data(data, minutes))
            for mid, sid, kind, seq, minutes, data in _V2_MESSAGES
        ],
    )


def _legacy(conn: sqlite3.Connection) -> None:
    conn.execute(f"CREATE TABLE session ({_SESSION_COLUMNS})")
    conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,"
        " time_updated INTEGER, data TEXT)"
    )
    conn.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,"
        " time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    conn.executemany(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        _session_rows([(LEGACY_ONLY, None, "/Users/dev/projects/tools", 30)]),
    )
    conn.executemany(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        [
            (mid, sid, _ms(minutes), _ms(minutes), _data(data, minutes))
            for mid, sid, minutes, data in _LEGACY_MESSAGES
        ],
    )
    session_of = {mid: sid for mid, sid, _, _ in _LEGACY_MESSAGES}
    conn.executemany(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        [
            (pid, mid, session_of[mid], _ms(minutes), _ms(minutes), json.dumps(data))
            for pid, mid, minutes, data in _LEGACY_PARTS
        ],
    )


def _data(data: dict[str, object], minutes: float) -> str:
    """A message's ``data`` JSON, with the ``time`` OpenCode writes into it."""
    return json.dumps({**data, "time": {"created": _ms(minutes)}})
