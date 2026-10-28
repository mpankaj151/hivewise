import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from opencode_fixture import (
    CHILD,
    CWD,
    DROPPED,
    EARLY,
    LEGACY_ONLY,
    ROOT,
    STARTED,
    V2_ONLY,
    add_bare_root,
    at,
    build_opencode_db,
)

from hivewise_connectors.sessions.opencode import (
    OpenCodeReader,
    discover_opencode,
    parse_opencode,
)
from hivewise_connectors.sessions.transcript import Turn, render_turns


def test_reads_v2_when_present(tmp_path: Path) -> None:
    db = build_opencode_db(tmp_path / "opencode.db")

    transcript = parse_opencode(db, ROOT)

    assert transcript is not None
    assert transcript.cli == "opencode"
    assert transcript.session_id == ROOT
    assert transcript.path == str(db)
    assert transcript.cwd == CWD
    assert transcript.started_at == STARTED
    # The sub-agent's reply is the latest message in the tree.
    assert transcript.ended_at == at(7)
    # In seq order: by id or by time_created the turns would come out otherwise.
    assert transcript.turns == [
        Turn(role="user", text="Rename the ledger column."),
        Turn(role="assistant", text="Renamed it in the schema and the queries."),
        Turn(role="user", text="Also update the migration."),
        Turn(role="assistant", text="Updated the migration too."),
        Turn(role="assistant", text="Found three uses, all in queries.py."),
    ]
    rendered = render_turns(transcript.turns)
    assert "LEGACY" not in rendered
    for marker in DROPPED:
        assert marker not in rendered


def test_falls_back_to_legacy(tmp_path: Path) -> None:
    db = build_opencode_db(tmp_path / "opencode.db", v2=False)

    assert list(discover_opencode(db)) == [EARLY, ROOT, LEGACY_ONLY]
    transcript = parse_opencode(db, ROOT)

    assert transcript is not None
    assert transcript.cli == "opencode"
    assert transcript.path == str(db)
    assert transcript.cwd == CWD
    assert transcript.started_at == STARTED
    assert transcript.ended_at == at(7)
    # In time_created order, and each message's parts in theirs; neither follows the ids.
    # The compaction request and the summary it drew are not turns.
    assert transcript.turns == [
        Turn(role="user", text="LEGACY Rename the ledger column."),
        Turn(role="assistant", text="LEGACY Renamed it in the schema.\nLEGACY The tests pass."),
        Turn(role="user", text="LEGACY Also update the migration."),
        Turn(role="assistant", text="LEGACY Updated the migration too."),
        Turn(role="assistant", text="LEGACY Found three uses, all in queries.py."),
    ]
    rendered = render_turns(transcript.turns)
    for marker in DROPPED:
        assert marker not in rendered


@pytest.mark.parametrize("v2", [True, False], ids=["v2", "legacy"])
def test_sub_agent_child_folds_into_parent(tmp_path: Path, v2: bool) -> None:
    db = build_opencode_db(tmp_path / "opencode.db", v2=v2)

    assert CHILD not in list(discover_opencode(db))
    transcript = parse_opencode(db, ROOT)

    assert transcript is not None
    # The child's reply follows the root's turns and, the latest message, ends the session.
    # Its prompt is the parent agent's, not the user's, and is not a turn.
    rendered = render_turns(transcript.turns)
    assert "Find every use of the old column name." not in rendered
    assert transcript.turns[-1].role == "assistant"
    assert transcript.turns[-1].text.removeprefix("LEGACY ") == (
        "Found three uses, all in queries.py."
    )
    assert len(transcript.turns) == 5
    assert transcript.ended_at == at(7)


def test_a_root_only_in_legacy_is_read_from_legacy(tmp_path: Path) -> None:
    db = build_opencode_db(tmp_path / "opencode.db")

    # v2's roots, then the one only the legacy store holds, though it is older than V2_ONLY.
    assert list(discover_opencode(db)) == [EARLY, ROOT, V2_ONLY, LEGACY_ONLY]
    transcript = parse_opencode(db, LEGACY_ONLY)

    assert transcript is not None
    assert transcript.session_id == LEGACY_ONLY
    assert transcript.cwd == "/Users/dev/projects/tools"
    assert transcript.started_at == at(30)
    assert transcript.ended_at == at(31)
    assert transcript.turns == [
        Turn(role="user", text="LEGACY Tidy the imports."),
        Turn(role="assistant", text="LEGACY Tidied them."),
    ]


def test_opened_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = build_opencode_db(tmp_path / "opencode.db")
    # OpenCode, still running, holds a new prompt in its WAL, not yet checkpointed.
    opencode = sqlite3.connect(db)
    try:
        opencode.execute("PRAGMA wal_autocheckpoint=0")
        sent = int(at(8).timestamp() * 1000)
        opencode.execute(
            "INSERT INTO session_message VALUES ('msg_z', ?, 'user', 8, ?, ?, ?)",
            (ROOT, sent, sent, json.dumps({"text": "Ship it."})),
        )
        opencode.commit()
        before = {path.name: _digest(path) for path in _data_files(db)}
        calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        connect = sqlite3.connect

        def recording(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            calls.append((args, kwargs))
            return connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", recording)

        assert list(discover_opencode(db)) == [EARLY, ROOT, V2_ONLY, LEGACY_ONLY]
        transcript = parse_opencode(db, ROOT)

        # The WAL is read, so the newest prompt is there.
        assert transcript is not None
        assert Turn(role="user", text="Ship it.") in transcript.turns
        assert transcript.ended_at == at(8)
        assert len(calls) == 2
        for args, kwargs in calls:
            dsn = str(args[0]) if args else str(kwargs["database"])
            assert kwargs.get("uri") is True
            assert "mode=ro" in dsn
        # Nothing was written to the database, and its WAL was not checkpointed.
        assert {path.name: _digest(path) for path in _data_files(db)} == before
    finally:
        opencode.close()


BARE_V2 = "ses_fixture_bare_v2"  # a root with no messages, in v2
BARE_LEGACY = "ses_fixture_bare_legacy"  # a root with no messages, only in legacy


def test_reader_opens_once_and_ended_at_reads_no_message_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = build_opencode_db(tmp_path / "opencode.db")
    add_bare_root(db, BARE_V2, minutes=90)
    add_bare_root(db, BARE_LEGACY, minutes=95, v2=False)
    opened: list[sqlite3.Connection] = []
    statements: list[str] = []
    columns: set[tuple[str, str]] = set()
    connect = sqlite3.connect

    def authorise(action: int, table: str | None, column: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_READ and table is not None and column is not None:
            columns.add((table, column))
        return sqlite3.SQLITE_OK

    def recording(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        conn.set_authorizer(authorise)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", recording)

    with OpenCodeReader(db) as reader:
        assert reader.available
        roots = reader.roots()
        assert roots == [EARLY, ROOT, V2_ONLY, BARE_V2, LEGACY_ONLY, BARE_LEGACY]
        statements.clear()
        columns.clear()
        ended = {root: reader.ended_at(root) for root in roots}
        # One query per tree, over the message times alone: no session row is read again
        # and no message's data is read at all.
        assert len(statements) == len(roots)
        assert all(sql.startswith("SELECT MAX(time_created)") for sql in statements)
        assert columns == {
            (table, column)
            for table in ("session_message", "message")
            for column in ("session_id", "time_created")
        }
        # The same end time a parse gives, a message-less root's own creation time included.
        for root in roots:
            transcript = reader.parse(root)
            assert transcript is not None and ended[root] == transcript.ended_at
        assert ended[ROOT] == at(7)  # the sub-agent's reply ends ROOT's tree
        assert (ended[BARE_V2], ended[BARE_LEGACY]) == (at(90), at(95))
        assert reader.ended_at("ses_not_there") is None
    assert len(opened) == 1
    # Closed, the reader reads nothing.
    assert (reader.roots(), reader.ended_at(ROOT), reader.parse(ROOT)) == ([], None, None)


def test_neither_layout_yields_nothing(tmp_path: Path) -> None:
    unrelated = build_opencode_db(tmp_path / "unrelated.db", v2=False, legacy=False)
    # A table from each layout is not a layout, and nor is a v2 store without seq.
    partial = tmp_path / "partial.db"
    _create(
        partial,
        "CREATE TABLE session_v2 (id TEXT, parent_id TEXT, directory TEXT, time_created INT);"
        "CREATE TABLE session (id TEXT, parent_id TEXT, directory TEXT, time_created INT);"
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT);"
        f"INSERT INTO session_v2 VALUES ('{ROOT}', NULL, '/w', 1);"
        f"INSERT INTO session VALUES ('{ROOT}', NULL, '/w', 1);",
    )
    no_seq = tmp_path / "no_seq.db"
    _create(
        no_seq,
        "CREATE TABLE session_v2 (id TEXT, parent_id TEXT, directory TEXT, time_created INT);"
        "CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT,"
        " time_created INT, data TEXT);"
        f"INSERT INTO session_v2 VALUES ('{ROOT}', NULL, '/w', 1);",
    )

    for db in (unrelated, partial, no_seq):
        assert list(discover_opencode(db)) == []
        assert parse_opencode(db, ROOT) is None
        _assert_unavailable(db)


def test_missing_or_unopenable_db_yields_nothing(tmp_path: Path) -> None:
    missing = tmp_path / "absent" / "opencode.db"
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"this is not a SQLite database " * 200)
    candidates = [missing, garbage, tmp_path]

    # A WAL database whose -shm cannot be created, its directory being read-only: SQLite
    # refuses a read-only open of it. Root ignores the mode, so the case is left out there.
    locked = tmp_path / "locked"
    locked.mkdir()
    wal = build_opencode_db(locked / "opencode.db")
    for sidecar in ("opencode.db-wal", "opencode.db-shm"):
        (locked / sidecar).unlink(missing_ok=True)
    if os.geteuid() != 0:
        candidates.append(wal)

    locked.chmod(0o555)
    try:
        for db in candidates:
            assert list(discover_opencode(db)) == []
            assert parse_opencode(db, ROOT) is None
            _assert_unavailable(db)
    finally:
        locked.chmod(0o755)
    # A read-only open never creates the file it was pointed at.
    assert not missing.exists()
    assert not missing.parent.exists()


def test_a_session_that_is_not_in_the_db_has_no_transcript(tmp_path: Path) -> None:
    db = build_opencode_db(tmp_path / "opencode.db")

    assert parse_opencode(db, "ses_not_there") is None


def _assert_unavailable(db: Path) -> None:
    """A reader of ``db`` is unavailable and reads nothing."""
    with OpenCodeReader(db) as reader:
        assert not reader.available
        assert (reader.roots(), reader.ended_at(ROOT), reader.parse(ROOT)) == ([], None, None)


def _data_files(db: Path) -> list[Path]:
    """The database and its write-ahead log; the -shm is an index a reader may touch."""
    return [path for path in (db, db.with_name(db.name + "-wal")) if path.exists()]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create(path: Path, script: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(script)
    finally:
        conn.close()
