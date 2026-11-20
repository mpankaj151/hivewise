import json
import os
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hivewise_connectors.agent_memory import AgentMemoryConnector, strip_frontmatter
from hivewise_core.connectors import Connector, FetchResult

PAST = datetime.fromtimestamp(int(time.time()) - 30 * 86400, UTC)  # whole seconds, a month ago
FUTURE = datetime(2100, 1, 1, tzinfo=UTC)
NOW = PAST + timedelta(days=30)
REACHED = FUTURE + timedelta(days=1)  # a clock past every FUTURE mtime, which is not future
ROOT = hasattr(os, "geteuid") and os.geteuid() == 0  # root reads a mode-000 file


def past(seconds: int) -> datetime:
    return PAST + timedelta(seconds=seconds)


def future(seconds: int) -> datetime:
    return FUTURE + timedelta(seconds=seconds)


def changed_at(path: Path) -> datetime:
    """The change time the connector orders by, the later of the file's mtime and ctime,
    for a file whose mtime the connector's clock has reached."""
    info = path.stat()
    return datetime.fromtimestamp(max(info.st_mtime, info.st_ctime), UTC)


def write(path: Path, content: str | bytes, *, mtime: datetime, after: Path | None = None) -> Path:
    """Write a memory file with the given mtime, set to the nanosecond.

    Setting the mtime also stamps the ctime with the wall clock, so a file given a past mtime
    has a change time of "now". `after` stamps again until this file's change time is strictly
    later than that file's, so the order of writes is the order served. A FUTURE mtime
    outranks the ctime when the connector's clock has reached it (`now=REACHED`), so files
    given the same one share a change time exactly; read at the real time it is a future
    mtime, and the ctime alone counts (R46).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    ns = int(mtime.timestamp()) * 10**9
    os.utime(path, ns=(ns, ns))
    while after is not None and changed_at(path) <= changed_at(after):
        os.utime(path, ns=(ns, ns))
    return path


@pytest.fixture
def unsearchable() -> Iterator[Callable[[Path], None]]:
    """Make a directory listable but not searchable; its mode is restored at teardown."""
    locked: list[Path] = []

    def lock(path: Path) -> None:
        path.chmod(0o600)
        locked.append(path)

    yield lock
    for path in locked:
        path.chmod(0o700)


def cursor(when: datetime, *paths: Path, retry: Sequence[Path] = ()) -> dict[str, object]:
    state: dict[str, object] = {
        "mtime": when.isoformat(timespec="microseconds"),
        "paths": sorted(map(str, paths)),
    }
    if retry:
        state["retry"] = sorted(map(str, retry))
    return state


def cursor_at(last: Path, *also: Path, retry: Sequence[Path] = ()) -> dict[str, object]:
    """The cursor once `last` is served: its change time, listing `last` and each of `also`
    whose change time is exactly the same.

    No call sets a ctime: the kernel stamps one at a create, rename or chmod. Linux stamps it
    from a coarse clock (a jiffy, a few milliseconds), so a file stamped just after one already
    served can share its change time, and the cursor then lists both (the tie rule). macOS APFS
    stamps to the nanosecond, so there they differ.
    """
    when = changed_at(last)
    return cursor(when, last, *(path for path in also if changed_at(path) == when), retry=retry)


def decode(result: FetchResult) -> object:
    assert result.next_cursor is not None
    return json.loads(result.next_cursor)


def paths(result: FetchResult) -> list[str]:
    return [d.metadata["path"] for d in result.documents]


def test_fetch_since_returns_new_files_in_mtime_order_and_advances_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order is change-time order: the later of mtime and ctime (ruling R7)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    projects = tmp_path / ".claude" / "projects"
    oldest = write(
        projects / "zeta" / "memory" / "release.md", "Release on Fridays.\n", mtime=past(1)
    )
    middle = write(
        projects / "alpha" / "memory" / "deploys.md",
        "Deploys on Tuesday.\n",
        mtime=past(2),
        after=oldest,
    )
    newest = write(
        projects / "alpha" / "memory" / "oncall.md",
        "On-call is weekly.\n",
        mtime=past(3),
        after=middle,
    )
    connector: Connector = AgentMemoryConnector(["~/.claude/projects/*/memory/*.md"])
    assert connector.name == "memory"

    first = connector.fetch_since(None, now=NOW, limit=10)
    assert paths(first) == [str(oldest), str(middle), str(newest)]
    d = first.documents[0]
    assert d.connector == "memory" and d.kind == "memory" and d.link == f"file://{oldest}"
    assert d.text == "Release on Fridays.\n" and d.captured_at == past(1)  # the real mtime
    assert d.started_at is None and d.project is None and d.participants == []
    assert first.waiting == 0
    assert decode(first) == cursor(changed_at(newest), newest)

    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.documents == [] and again.next_cursor == first.next_cursor

    write(middle, "Deploys moved to Wednesday.\n", mtime=past(5), after=newest)
    backdated = write(  # copied in with an mtime older than the cursor, as cp -p or rsync -a do
        projects / "beta" / "memory" / "backdated.md", "Copied in.\n", mtime=past(0), after=middle
    )
    edited = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert paths(edited) == [str(middle), str(backdated)]
    assert edited.documents[0].text == "Deploys moved to Wednesday.\n"
    assert edited.documents[1].captured_at == past(0)
    assert decode(edited) == cursor(changed_at(backdated), backdated)


def test_a_file_renamed_after_the_cursor_passed_its_mtime_is_returned(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    outside = write(tmp_path / "elsewhere" / "moved.md", "Moved in later.\n", mtime=past(1))
    first_file = write(memory / "first.md", "First.\n", mtime=past(2), after=outside)
    connector = AgentMemoryConnector([str(memory / "*.md")])

    first = connector.fetch_since(None, now=NOW, limit=10)
    assert paths(first) == [str(first_file)]

    moved = memory / "moved.md"
    os.rename(outside, moved)  # a rename keeps the mtime and stamps the ctime
    second = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert paths(second) == [str(moved)]
    assert second.documents[0].captured_at == past(1)
    assert decode(second) == cursor_at(moved, first_file)  # and first_file, if the rename tied


def test_files_at_the_cursor_mtime_are_not_returned_twice(tmp_path: Path) -> None:
    # Mtimes later than the ctime each write stamps, read by a clock that has reached them
    # (R46), so all three files share one change time exactly.
    memory = tmp_path / "memory"
    a = write(memory / "a.md", "A.\n", mtime=future(1))
    c = write(memory / "c.md", "C.\n", mtime=future(1))
    connector = AgentMemoryConnector([str(memory / "*.md")])

    first = connector.fetch_since(None, now=REACHED, limit=10)
    assert paths(first) == [str(a), str(c)]
    assert decode(first) == cursor(future(1), a, c)

    b = write(memory / "b.md", "B.\n", mtime=future(1))
    second = connector.fetch_since(first.next_cursor, now=REACHED, limit=10)
    assert paths(second) == [str(b)]
    assert decode(second) == cursor(future(1), a, b, c)

    assert connector.fetch_since(second.next_cursor, now=REACHED, limit=10).documents == []


def test_a_future_mtime_does_not_pin_the_cursor_in_the_future(tmp_path: Path) -> None:
    # A file from a machine whose clock ran ahead is ordered by its ctime alone (R46), so a
    # normal edit after it is still served.
    memory = tmp_path / "memory"
    skewed = write(memory / "skewed.md", "Written on a fast clock.\n", mtime=FUTURE)
    connector = AgentMemoryConnector([str(memory / "*.md")])

    first = connector.fetch_since(None, now=datetime.now(UTC), limit=10)
    assert paths(first) == [str(skewed)]
    assert first.documents[0].captured_at == FUTURE  # captured_at stays the real mtime
    pinned = datetime.fromisoformat(decode(first)["mtime"])  # type: ignore[index]
    assert pinned < FUTURE

    edited = memory / "edited.md"
    edited.write_text("A normal edit, written now.\n")
    while edited.stat().st_ctime <= skewed.stat().st_ctime:
        os.utime(edited)  # until the filesystem clock has ticked past the first file
    second = connector.fetch_since(first.next_cursor, now=datetime.now(UTC), limit=10)
    assert paths(second) == [str(edited)]


def test_frontmatter_is_stripped_and_metadata_names_the_path(tmp_path: Path) -> None:
    text = "---\nname: deploys\ndescription: when we ship\n---\nDeploys happen on Tuesday.\n"
    path = write(tmp_path / "memory" / "deploys.md", text, mtime=past(1))
    connector = AgentMemoryConnector([str(tmp_path / "memory" / "*.md")])
    [d] = connector.fetch_since(None, now=NOW, limit=10).documents
    assert d.text == "Deploys happen on Tuesday.\n"
    assert d.metadata == {"path": str(path)}
    assert d.link == f"file://{path}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("---\nname: x\n---\nBody.\n", "Body.\n"),
        ("---\r\nname: x\r\n---\r\nBody.\r\n", "Body.\r\n"),
        ("---\n---\n", ""),
        ("No frontmatter.\n", "No frontmatter.\n"),
        ("---\nname: never closed\n", "---\nname: never closed\n"),
        ("Intro.\n---\nname: x\n---\n", "Intro.\n---\nname: x\n---\n"),
        ("--- \nname: x\n---\n", "--- \nname: x\n---\n"),
        ("", ""),
    ],
)
def test_strip_frontmatter_removes_only_a_leading_block(text: str, expected: str) -> None:
    assert strip_frontmatter(text) == expected


def test_limit_caps_a_batch_and_the_cursor_stops_at_the_last_returned(tmp_path: Path) -> None:
    # Mtimes later than every ctime, read by a clock that has reached them (R46), so the
    # change time is exactly the mtime.
    memory = tmp_path / "memory"
    one = write(memory / "one.md", "1\n", mtime=future(1))
    two_a = write(memory / "two-a.md", "2a\n", mtime=future(2))
    two_b = write(memory / "two-b.md", "2b\n", mtime=future(2))
    three = write(memory / "three.md", "3\n", mtime=future(3))
    connector = AgentMemoryConnector([str(memory / "*.md")])

    first = connector.fetch_since(None, now=REACHED, limit=2)
    assert paths(first) == [str(one), str(two_a)]
    assert decode(first) == cursor(future(2), two_a)

    second = connector.fetch_since(first.next_cursor, now=REACHED, limit=2)
    assert paths(second) == [str(two_b), str(three)]
    assert decode(second) == cursor(future(3), three)

    last = connector.fetch_since(second.next_cursor, now=REACHED, limit=2)
    assert last.documents == [] and last.next_cursor == second.next_cursor


def test_only_readable_markdown_files_are_served_once(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    good = write(memory / "good.md", "Good.\n", mtime=past(1))
    latin = write(memory / "latin.md", b"caf\xe9 notes\n", mtime=past(2), after=good)
    write(memory / "notes.txt", "Not markdown.\n", mtime=past(3))
    (memory / "folder.md").mkdir()
    locked = write(memory / "locked.md", "Locked.\n", mtime=past(4), after=latin)
    locked.chmod(0)
    connector = AgentMemoryConnector([str(memory / "*"), str(memory / "*.md")])
    result = connector.fetch_since(None, now=NOW, limit=10)
    assert result.documents[1].text == "caf� notes\n"
    if ROOT:
        assert paths(result) == [str(good), str(latin), str(locked)]
        assert decode(result) == cursor(changed_at(locked), locked)
    else:
        assert paths(result) == [str(good), str(latin)]
        assert decode(result) == cursor(changed_at(latin), latin, retry=[locked])


@pytest.mark.skipif(ROOT or sys.platform == "win32", reason="needs a file this user cannot read")
def test_an_unreadable_file_is_retried_until_it_can_be_read(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    stuck = write(memory / "stuck.md", "Stays unreadable.\n", mtime=past(1))
    x = write(memory / "x.md", "X.\n", mtime=past(2), after=stuck)
    gone = write(memory / "z.md", "Deleted before the retry.\n", mtime=past(3), after=x)
    for path in (stuck, x, gone):
        path.chmod(0)
    y = write(memory / "y.md", "Y.\n", mtime=past(4), after=gone)
    connector = AgentMemoryConnector([str(memory / "*.md")])

    first = connector.fetch_since(None, now=NOW, limit=10)
    assert paths(first) == [str(y)]
    assert decode(first) == cursor(changed_at(y), y, retry=[stuck, x, gone])

    x.chmod(0o600)
    gone.unlink()
    second = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert paths(second) == [str(x)]
    assert second.documents[0].text == "X.\n"
    assert decode(second) == cursor_at(x, y, retry=[stuck])  # and y, if the chmod tied

    third = connector.fetch_since(second.next_cursor, now=NOW, limit=10)
    assert third.documents == [] and third.next_cursor == second.next_cursor


@pytest.mark.skipif(ROOT or sys.platform == "win32", reason="needs a file this user cannot read")
def test_retried_files_come_first_and_count_against_the_limit(
    tmp_path: Path, unsearchable: Callable[[Path], None]
) -> None:
    memory = tmp_path / "memory"
    locked_dir = memory / "locked"
    hidden_a = write(locked_dir / "hidden-a.md", "Hidden A.\n", mtime=past(1))
    hidden_b = write(locked_dir / "hidden-b.md", "Hidden B.\n", mtime=past(1), after=hidden_a)
    b = write(memory / "b.md", "B.\n", mtime=past(2), after=hidden_b)
    unsearchable(locked_dir)  # still listable, but no file in it can be stat'd
    connector = AgentMemoryConnector([str(memory / "*.md"), str(memory / "*" / "*.md")])

    first = connector.fetch_since(None, now=NOW, limit=10)
    assert paths(first) == [str(b)]
    assert decode(first) == cursor(changed_at(b), b, retry=[hidden_a, hidden_b])

    locked_dir.chmod(0o700)  # the hidden files' own change times stay older than the cursor
    c = write(memory / "c.md", "C.\n", mtime=past(3), after=b)
    assert changed_at(hidden_b) < changed_at(b)
    second = connector.fetch_since(first.next_cursor, now=NOW, limit=1)
    assert paths(second) == [str(hidden_a)]
    assert decode(second) == cursor(changed_at(b), b, retry=[hidden_b])  # untried, so kept

    third = connector.fetch_since(second.next_cursor, now=NOW, limit=1)
    assert paths(third) == [str(hidden_b)]
    assert decode(third) == cursor(changed_at(b), b)

    fourth = connector.fetch_since(third.next_cursor, now=NOW, limit=1)
    assert paths(fourth) == [str(c)]


def test_no_matching_files_returns_the_cursor_unchanged(tmp_path: Path) -> None:
    connector = AgentMemoryConnector([str(tmp_path / "missing" / "*.md")])
    assert connector.fetch_since(None, now=NOW, limit=10) == FetchResult(
        documents=[], next_cursor=None
    )


def test_a_path_that_is_not_utf8_is_skipped_and_the_cursor_loads(tmp_path: Path) -> None:
    """Ruling R9-3: the cursor rule's one change of agent memory's behaviour. A glob can list a
    Latin-1 name (a lone surrogate, PEP 383); it is skipped instead of stored in a cursor that no
    later fetch could load."""
    from hivewise_connectors.filewalk import _Cursor

    good = write(tmp_path / "good.md", "kept", mtime=past(60))
    latin1 = os.fsencode(tmp_path) + b"/caf\xe9.md"
    try:
        with open(latin1, "wb") as handle:
            handle.write(b"dropped")
    except OSError:
        pytest.skip("this filesystem refuses a name that is not UTF-8 (APFS); Linux accepts it")
    ns = int(past(120).timestamp()) * 10**9
    os.utime(latin1, ns=(ns, ns))
    while datetime.fromtimestamp(os.stat(latin1).st_ctime, UTC) <= changed_at(good):
        os.utime(latin1, ns=(ns, ns))

    connector = AgentMemoryConnector([str(tmp_path / "*.md")])
    first = connector.fetch_since(None, now=NOW, limit=10)
    assert paths(first) == [str(good)]
    assert first.next_cursor is not None
    _Cursor.model_validate_json(first.next_cursor)
    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.documents == []
