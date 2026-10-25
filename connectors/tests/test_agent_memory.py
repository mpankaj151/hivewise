import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hivewise_connectors.agent_memory import AgentMemoryConnector, strip_frontmatter
from hivewise_core.connectors import Connector, FetchResult

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=1)


def at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def write(path: Path, content: str | bytes, *, at: int) -> Path:
    """Write a memory file whose mtime is T0 plus `at` seconds, set to the nanosecond."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    ns = int(T0.timestamp() + at) * 10**9
    os.utime(path, ns=(ns, ns))
    return path


def cursor(seconds: int, *paths: Path) -> dict[str, object]:
    return {
        "mtime": at(seconds).isoformat(timespec="microseconds"),
        "paths": sorted(map(str, paths)),
    }


def decode(result: FetchResult) -> object:
    assert result.next_cursor is not None
    return json.loads(result.next_cursor)


def paths(result: FetchResult) -> list[str]:
    return [d.metadata["path"] for d in result.documents]


def test_fetch_since_returns_new_files_in_mtime_order_and_advances_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    projects = tmp_path / ".claude" / "projects"
    oldest = write(projects / "zeta" / "memory" / "release.md", "Release on Fridays.\n", at=1)
    middle = write(projects / "alpha" / "memory" / "deploys.md", "Deploys on Tuesday.\n", at=2)
    newest = write(projects / "alpha" / "memory" / "oncall.md", "On-call is weekly.\n", at=3)
    connector: Connector = AgentMemoryConnector(["~/.claude/projects/*/memory/*.md"])
    assert connector.name == "memory"

    first = connector.fetch_since(None, now=NOW, limit=10)
    assert paths(first) == [str(oldest), str(middle), str(newest)]
    d = first.documents[0]
    assert d.connector == "memory" and d.kind == "memory" and d.link == f"file://{oldest}"
    assert d.text == "Release on Fridays.\n" and d.captured_at == at(1)
    assert d.started_at is None and d.project is None and d.participants == []
    assert first.waiting == 0
    assert decode(first) == cursor(3, newest)

    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.documents == [] and again.next_cursor == first.next_cursor

    write(middle, "Deploys moved to Wednesday.\n", at=5)
    write(projects / "beta" / "memory" / "backdated.md", "Older than the cursor.\n", at=0)
    edited = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert paths(edited) == [str(middle)]
    assert edited.documents[0].text == "Deploys moved to Wednesday.\n"
    assert decode(edited) == cursor(5, middle)


def test_files_at_the_cursor_mtime_are_not_returned_twice(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    a = write(memory / "a.md", "A.\n", at=1)
    c = write(memory / "c.md", "C.\n", at=1)
    connector = AgentMemoryConnector([str(memory / "*.md")])

    first = connector.fetch_since(None, now=NOW, limit=10)
    assert paths(first) == [str(a), str(c)]
    assert decode(first) == cursor(1, a, c)

    b = write(memory / "b.md", "B.\n", at=1)  # copied in with its original mtime
    second = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert paths(second) == [str(b)]
    assert decode(second) == cursor(1, a, b, c)

    assert connector.fetch_since(second.next_cursor, now=NOW, limit=10).documents == []


def test_frontmatter_is_stripped_and_metadata_names_the_path(tmp_path: Path) -> None:
    text = "---\nname: deploys\ndescription: when we ship\n---\nDeploys happen on Tuesday.\n"
    path = write(tmp_path / "memory" / "deploys.md", text, at=1)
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
    memory = tmp_path / "memory"
    one = write(memory / "one.md", "1\n", at=1)
    two_a = write(memory / "two-a.md", "2a\n", at=2)
    two_b = write(memory / "two-b.md", "2b\n", at=2)
    three = write(memory / "three.md", "3\n", at=3)
    connector = AgentMemoryConnector([str(memory / "*.md")])

    first = connector.fetch_since(None, now=NOW, limit=2)
    assert paths(first) == [str(one), str(two_a)]
    assert decode(first) == cursor(2, two_a)

    second = connector.fetch_since(first.next_cursor, now=NOW, limit=2)
    assert paths(second) == [str(two_b), str(three)]
    assert decode(second) == cursor(3, three)

    last = connector.fetch_since(second.next_cursor, now=NOW, limit=2)
    assert last.documents == [] and last.next_cursor == second.next_cursor


def test_only_readable_markdown_files_are_served_once(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    good = write(memory / "good.md", "Good.\n", at=1)
    latin = write(memory / "latin.md", b"caf\xe9 notes\n", at=2)
    write(memory / "notes.txt", "Not markdown.\n", at=3)
    (memory / "folder.md").mkdir()
    locked = write(memory / "locked.md", "Locked.\n", at=4)
    locked.chmod(0)
    try:
        connector = AgentMemoryConnector([str(memory / "*"), str(memory / "*.md")])
        result = connector.fetch_since(None, now=NOW, limit=10)
    finally:
        locked.chmod(0o600)
    readable = [good, latin] if os.geteuid() != 0 else [good, latin, locked]  # root reads anything
    assert paths(result) == [str(p) for p in readable]
    assert result.documents[1].text == "caf� notes\n"


def test_no_matching_files_returns_the_cursor_unchanged(tmp_path: Path) -> None:
    connector = AgentMemoryConnector([str(tmp_path / "missing" / "*.md")])
    assert connector.fetch_since(None, now=NOW, limit=10) == FetchResult(
        documents=[], next_cursor=None
    )
