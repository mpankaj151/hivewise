import json
import logging
import os
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hivewise_connectors import filewalk, meetings
from hivewise_connectors.filewalk import FileStat, file_times
from hivewise_connectors.meetings import (
    MeetingsConnector,
    build_meetings,
    meeting_link,
    parse_meeting,
)
from hivewise_connectors.meetings.testing import make_docx
from hivewise_core.connectors import Document, FetchResult
from hivewise_core.errors import ConnectorError
from hivewise_core.models import OfflineCompleter
from hivewise_core.privacy import bounds
from hivewise_core.privacy.filter import OMITTED
from hivewise_core.privacy.pipeline import PipelineConfig, run_team_document
from hivewise_core.schema import Scope
from hivewise_core.sources import harvest_source
from hivewise_core.testing.factories import T0, FakeClock
from hivewise_core.testing.sources import (
    MODELS,
    RecordingCompleter,
    graph_of,
    opted_in,
    source_config,
    speaker_persons,
    team_roles,
    team_store,
)

NOW = T0 + timedelta(hours=1)
VAULT = "Mallory: The vault code is 0000-synthetic."


def vtt(*cues: str) -> str:
    return "WEBVTT\n\n" + "".join(f"00:01.000 --> 00:02.000\n{c}\n\n" for c in cues)


def changed(path: Path) -> datetime:
    return file_times(path.stat(follow_symlinks=False), NOW).changed


def put(path: Path, data: str | bytes, at: datetime, *, after: Path | None = None) -> Path:
    """Write `data` with both times `at`; re-stamp until this file's change time is strictly
    later than `after`'s, since the kernel stamps the ctime from a coarse clock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data)
    ns = int(at.timestamp()) * 10**9
    os.utime(path, ns=(ns, ns))
    while after is not None and changed(path) <= changed(after):
        os.utime(path, ns=(ns, ns))
    return path


def fetch(folder: Path, limit: int = 10) -> FetchResult:
    """A fresh connector's first fetch from `folder`."""
    return MeetingsConnector("standup", str(folder)).fetch_since(None, now=NOW, limit=limit)


def files(result: FetchResult) -> list[str]:
    return [d.metadata["file"] for d in result.documents]


def minutes(n: int) -> datetime:
    return T0 + timedelta(minutes=n)


def vault_read(result: FetchResult) -> bool:
    return any("vault" in s.text for d in result.documents for s in d.segments)


def ignored_reasons(caplog: pytest.LogCaptureFixture) -> list[str]:
    return sorted(
        r.getMessage().rsplit(", ", 1)[1]
        for r in caplog.records
        if "a file was ignored" in r.getMessage()
    )


def test_a_folder_of_meetings_is_served_once_per_change(tmp_path: Path) -> None:
    a = put(tmp_path / "a.vtt", vtt("<v Priya Shah>We deploy on Tuesday."), minutes(1))
    b = put(tmp_path / "sub" / "b.md", "Carol C.: Agreed.", minutes(2), after=a)
    c = put(tmp_path / "c.docx", make_docx(["Priya Shah: Hello."]), minutes(3), after=b)
    last = c
    for name in ("notes.txt", ".hidden.md", "~$c.docx", ".git/x.md"):
        last = put(tmp_path / name, "Priya Shah: Hidden.", minutes(4), after=last)

    connector = MeetingsConnector("standup", str(tmp_path))
    first = connector.fetch_since(None, now=NOW, limit=10)
    assert files(first) == ["a.vtt", "sub/b.md", "c.docx"]
    assert first.ignored == 0  # the hidden, ~$ and unsupported files are never counted
    for doc, (path, at) in zip(
        first.documents, [(a, minutes(1)), (b, minutes(2)), (c, minutes(3))], strict=True
    ):
        relative = path.relative_to(tmp_path).as_posix()
        assert doc.connector == "meetings"
        assert doc.kind == "meeting"
        assert doc.text == ""
        assert doc.segments == parse_meeting(path.name, path.read_bytes())
        assert doc.captured_at == at
        assert doc.link == meeting_link("standup", relative)

    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.documents == []
    assert again.next_cursor == first.next_cursor

    put(a, vtt("<v Priya Shah>We deploy on Wednesday."), minutes(10), after=last)
    changed_again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert files(changed_again) == ["a.vtt"]
    assert changed_again.documents[0].link == first.documents[0].link


def test_a_link_holds_no_file_name(tmp_path: Path) -> None:  # Review Focus 2
    put(tmp_path / "1on1 Priya Shah.vtt", vtt("<v Priya Shah>Hello."), minutes(1))
    [doc] = fetch(tmp_path, 10).documents
    assert re.fullmatch(r"meeting://standup/[0-9a-f]{16}\.vtt", doc.link)
    named = any(word in doc.link for word in ("Priya", "Shah", "1on1"))
    assert not named
    assert doc.metadata == {"file": "1on1 Priya Shah.vtt"}


def test_a_symlink_is_never_read(tmp_path: Path) -> None:  # Review Focus 2
    folder = tmp_path / "folder"
    put(tmp_path / "outside" / "secret.md", VAULT, minutes(1))
    put(folder / "real.md", "Carol C.: Agreed.", minutes(2))
    (folder / "link.md").symlink_to("../outside/secret.md")
    (folder / "linkdir").symlink_to("../outside")
    os.mkfifo(folder / "pipe.md")  # not a regular file: never counted, never opened

    result = fetch(folder, 10)
    assert files(result) == ["real.md"]
    assert result.ignored == 0
    assert result.next_cursor is not None
    assert "link" not in result.next_cursor  # a link is never counted, so never retried
    read = vault_read(result)
    assert not read


def test_a_path_swapped_after_the_walk_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # Review Focus 2
    real_fwalk = os.fwalk

    def scene(name: str) -> tuple[Path, Callable[[], None]]:
        root = tmp_path / name
        folder = root / "folder"
        put(root / "outside" / "real.md", VAULT, minutes(1))
        put(folder / "sub" / "real.md", "Carol C.: Agreed.", minutes(2))

        def swap() -> None:  # a real swap: the directory moves and a link takes its name
            (folder / "sub").rename(root / "moved")
            (folder / "sub").symlink_to(root / "outside")

        return folder, swap

    def swapping_after(folder: Path, swap: Callable[[], None], when: str) -> None:
        def walk(*args: Any, **kwargs: Any) -> Iterator[Any]:
            for entry in real_fwalk(*args, **kwargs):
                yield entry
                if entry[0].endswith(when):
                    swap()

        monkeypatch.setattr(meetings.os, "fwalk", walk)

    # Swapped once sub/real.md is listed and stat'ed through fwalk's descriptor, before load.
    folder, swap = scene("after-sub")
    swapping_after(folder, swap, "sub")
    result = fetch(folder, 10)
    assert result.documents == []
    assert result.ignored == 0
    assert result.next_cursor is None  # dropped, not retried
    read = vault_read(result)
    assert not read

    # Swapped once the folder itself is listed, before fwalk descends into sub.
    folder, swap = scene("after-root")
    swapping_after(folder, swap, "folder")
    result = fetch(folder, 10)
    assert result.documents == []
    assert result.ignored == 0
    read = vault_read(result)
    assert not read

    # The file itself swapped, after the walk, for another regular file: its inode differs.
    folder, _ = scene("file-swapped")

    def swap_file() -> None:
        (folder.parent / "outside" / "real.md").replace(folder / "sub" / "real.md")

    swapping_after(folder, swap_file, "sub")
    result = fetch(folder, 10)
    assert result.documents == []
    assert result.ignored == 0
    read = vault_read(result)
    assert not read

    # The directory swapped for another real one holding the very same file: a hard link moved
    # across, then the old name removed, so the file's inode matches and st_nlink is 1 again.
    # The directory is checked before the file is opened; only its inode check sees this swap.
    folder, _ = scene("directory-swapped")

    def swap_directory() -> None:
        other = folder / "other"
        other.mkdir()
        os.link(folder / "sub" / "real.md", other / "real.md")
        (folder / "sub").rename(folder.parent / "moved")
        other.rename(folder / "sub")
        (folder.parent / "moved" / "real.md").unlink()

    swapping_after(folder, swap_directory, "sub")
    result = fetch(folder, 10)
    assert result.documents == []
    assert result.ignored == 0
    monkeypatch.undo()

    # No swap: every open is recorded, fwalk's own among them.
    folder, _ = scene("recorded")
    real_open = os.open
    calls: list[tuple[str, int, int | None]] = []

    def recording(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        calls.append((os.fsdecode(path), flags, dir_fd))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(meetings.os, "open", recording)
    result = fetch(folder, 10)
    monkeypatch.undo()
    assert files(result) == ["sub/real.md"]
    assert any(
        path == "sub" and dir_fd is not None and flags & os.O_DIRECTORY and flags & os.O_NOFOLLOW
        for path, flags, dir_fd in calls
    )
    assert any(
        path == "real.md"
        and dir_fd is not None
        and flags & os.O_NOFOLLOW
        and flags & os.O_NONBLOCK  # a FIFO swapped in never blocks the open
        for path, flags, dir_fd in calls
    )
    assert not any(path.endswith("sub/real.md") for path, _, _ in calls)


def test_a_file_that_is_no_meeting_is_passed_not_retried(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:  # Review Focus 2
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(meetings, "MAX_FILE_BYTES", 32)
    bad = put(tmp_path / "bad.docx", b"nope", minutes(1))
    empty = put(tmp_path / "empty.vtt", "WEBVTT\n", minutes(2), after=bad)
    big = put(tmp_path / "big.md", b"x" * 64, minutes(3), after=empty)
    connector = MeetingsConnector("standup", str(tmp_path))

    first = connector.fetch_since(None, now=NOW, limit=10)
    assert first.documents == []
    assert first.ignored == 3
    assert first.next_cursor is not None
    assert ignored_reasons(caplog) == ["MeetingParseError", "no_segments", "too_large"]
    named = any(word in caplog.text for word in ("bad", "empty", "big"))
    assert not named

    caplog.clear()
    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.ignored == 0
    assert again.documents == []
    assert not any("a file was ignored" in r.getMessage() for r in caplog.records)

    # Ruling T6-2: at most MAX_FILE_BYTES + 1 bytes are read, whatever fstat says.
    real_read = os.read
    total = 0

    def counting(fd: int, n: int) -> bytes:
        nonlocal total
        data = real_read(fd, n)
        total += len(data)
        return data

    monkeypatch.setattr(meetings.os, "read", counting)
    big_only = tmp_path_factory.mktemp("big-only")  # a folder of its own
    put(big_only / "big.md", b"x" * 64, minutes(3))
    assert fetch(big_only).ignored == 1
    assert total <= meetings.MAX_FILE_BYTES + 1

    monkeypatch.undo()  # the cap back, so the one-cue file is not too large
    put(empty, vtt("Hello."), minutes(4), after=big)
    fixed = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert files(fixed) == ["empty.vtt"]


def test_a_file_name_that_is_not_utf8_is_left_out(tmp_path: Path) -> None:  # R9-1
    put(tmp_path / "good.md", "Carol C.: Agreed.", minutes(1))
    root = os.fsencode(tmp_path)
    ns = int(minutes(2).timestamp()) * 10**9
    try:
        with open(root + b"/caf\xe9 Priya.md", "wb") as handle:
            handle.write(b"Priya Shah: Hello.")
        os.mkdir(root + b"/d\xe9cor")
        with open(root + b"/d\xe9cor/x.md", "wb") as handle:
            handle.write(b"Priya Shah: Hello.")
        for name in (b"/caf\xe9 Priya.md", b"/d\xe9cor/x.md"):
            os.utime(root + name, ns=(ns, ns))
    except OSError:
        pytest.skip("this filesystem refuses a name that is not UTF-8 (APFS); Linux accepts it")

    connector = MeetingsConnector("standup", str(tmp_path))
    first = connector.fetch_since(None, now=NOW, limit=10)
    assert files(first) == ["good.md"]
    assert first.ignored == 0
    assert first.next_cursor is not None
    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.documents == []


def test_fetch_changed_stores_only_utf8_paths() -> None:  # R9-2, the cursor rule
    s = FileStat(changed=T0, mtime=T0)

    def load(path: str, stat: FileStat) -> Document:
        return Document(
            connector="t",
            link=f"meeting://t/{path}",
            kind="memory",
            text="x",
            captured_at=stat.mtime,
        )

    found = {"good.md": s, "caf\udce9.md": s}
    unstattable = {"x\udce9.md"}
    result = filewalk.fetch_changed(found, unstattable, None, limit=10, load=load)
    assert [d.link for d in result.documents] == ["meeting://t/good.md"]
    assert result.next_cursor is not None
    result.next_cursor.encode("utf-8")
    again = filewalk.fetch_changed(found, unstattable, result.next_cursor, limit=10, load=load)
    assert again.documents == []


def test_one_failing_file_never_stops_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:  # Review Focus 2; R9-2
    caplog.set_level(logging.WARNING)
    a = put(
        tmp_path / "a.md",
        "Priya Shah: Rollbacks need two approvals before the release branch is cut on Monday.",
        minutes(1),
    )
    one = put(
        tmp_path / "Priya 1on1.md",
        "Carol C.: The offsite is in Lisbon this year.",
        minutes(2),
        after=a,
    )
    put(
        tmp_path / "c.vtt",
        vtt("<v Carol C.>Hotfixes are cut from the release branch, never from main."),
        minutes(3),
        after=one,
    )
    real = meetings.parse_meeting

    def failing(name: str, data: bytes) -> object:
        if name.endswith("1on1.md"):
            raise RuntimeError("Lisbon")
        return real(name, data)

    monkeypatch.setattr(meetings, "parse_meeting", failing)
    connector = MeetingsConnector("standup", str(tmp_path))
    first = connector.fetch_since(None, now=NOW, limit=10)
    assert files(first) == ["a.md", "c.vtt"]
    assert first.ignored == 1
    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.documents == []
    assert again.ignored == 0  # not retried until the file changes

    store = team_store(FakeClock())
    config = source_config()
    opted_in(store, config)
    run = harvest_source(
        store,
        config,
        MeetingsConnector("standup", str(tmp_path)),
        models=MODELS,
        roles=team_roles(),
        pipeline=PipelineConfig(),
        graph=graph_of(store),
        now=NOW,
    )
    assert run.stopped is None
    assert run.documents == 2
    assert store.get_cursor("source:standup", "team:platform") is not None
    assert "RuntimeError" in caplog.text
    told = any(word in caplog.text for word in ("Priya", "1on1", "Lisbon"))
    assert not told

    monkeypatch.setattr(meetings, "parse_meeting", real)
    real_link = meetings.meeting_link

    def failing_link(source: str, relative: str) -> str:
        if relative == "Priya 1on1.md":
            raise RuntimeError("Lisbon")
        return real_link(source, relative)

    monkeypatch.setattr(meetings, "meeting_link", failing_link)
    linked = fetch(tmp_path, 10)
    assert files(linked) == ["a.md", "c.vtt"]
    assert linked.ignored == 1
    monkeypatch.undo()

    # A step of the walk itself failing for one file: left out, counted, never opened.
    failing_inode = one.stat().st_ino
    real_times = meetings.file_times

    def failing_times(info: os.stat_result, now: datetime) -> FileStat:
        if info.st_ino == failing_inode:
            raise RuntimeError("Lisbon")
        return real_times(info, now)

    monkeypatch.setattr(meetings, "file_times", failing_times)
    walked = fetch(tmp_path, 10)
    assert files(walked) == ["a.md", "c.vtt"]
    assert walked.ignored == 1


def test_the_limit_resumes_and_a_refetch_serves_the_same_first_documents(tmp_path: Path) -> None:
    a = put(tmp_path / "a.md", "Carol C.: One.", minutes(1))
    b = put(tmp_path / "b.md", "Carol C.: Two.", minutes(2), after=a)
    put(tmp_path / "c.md", "Carol C.: Three.", minutes(3), after=b)
    connector = MeetingsConnector("standup", str(tmp_path))

    first = connector.fetch_since(None, now=NOW, limit=2)
    assert files(first) == ["a.md", "b.md"]
    second = connector.fetch_since(first.next_cursor, now=NOW, limit=2)
    assert files(second) == ["c.md"]

    once = connector.fetch_since(None, now=NOW, limit=1)
    twice = connector.fetch_since(None, now=NOW, limit=1)
    assert [d.link for d in once.documents] == [d.link for d in twice.documents]
    assert once.documents[0].link == first.documents[0].link


def test_a_missing_folder_is_the_sources_own_failure(tmp_path: Path) -> None:
    a_file = put(tmp_path / "a.md", "Carol C.: One.", minutes(1))
    for folder in (tmp_path / "gone", a_file):
        with pytest.raises(ConnectorError) as raised:
            fetch(folder, 5)
        assert str(raised.value) == "meetings:folder"

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root opens a folder of mode 0o000")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        with pytest.raises(ConnectorError) as raised:
            fetch(locked, 5)
        assert str(raised.value) == "meetings:folder"
    finally:
        locked.chmod(0o700)


def test_a_future_file_is_captured_now(tmp_path: Path) -> None:
    put(tmp_path / "a.md", "Carol C.: Later.", NOW + timedelta(days=1))
    [doc] = fetch(tmp_path, 5).documents
    assert doc.captured_at == NOW


def test_build_meetings_needs_an_absolute_folder(tmp_path: Path) -> None:
    built = build_meetings(source_config(connector="meetings", options={"folder": str(tmp_path)}))
    assert built.name == "meetings"
    refused = [
        ({}, "meetings:folder"),
        ({"folder": "relative/x"}, "meetings:folder"),
        ({"folder": str(tmp_path), "foldr": "x"}, "meetings:option"),
    ]
    for options, message in refused:
        with pytest.raises(ConnectorError) as raised:
            build_meetings(source_config(connector="meetings", options=options))
        assert str(raised.value) == message


def test_a_meeting_document_runs_through_the_team_pipeline(tmp_path: Path) -> None:
    put(tmp_path / "a.vtt", vtt("<v Priya Shah>Rollbacks need two approvals.</v>"), minutes(1))
    [doc] = fetch(tmp_path, 5).documents
    result = run_team_document(
        doc,
        roles=team_roles(),
        config=PipelineConfig(),
        scope=Scope.parse("team:platform"),
        harvester_id="source:standup",
        fallback_name="standup",
        persons=speaker_persons(),
        now=NOW,
    )
    assert [c.core.claim for c in result.candidates] == ["Rollbacks need two approvals."]
    assert result.candidates[0].core.author.display_name == "Priya Shah"
    assert result.candidates[0].core.sources[0].type == "meeting"


def test_a_heading_label_is_neither_a_speaker_nor_masked(tmp_path: Path) -> None:  # I-1
    notes = (
        "Priya Shah: Rollbacks need two approvals.\n\n"
        "Decision: we adopt Postgres; the decision log moves there next week.\n"
    )
    put(tmp_path / "a.md", notes, minutes(1))
    [doc] = fetch(tmp_path, 5).documents
    assert [s.speaker for s in doc.segments] == ["Priya Shah", None]
    extract = RecordingCompleter(OfflineCompleter())
    result = run_team_document(
        doc,
        roles=team_roles(extract=extract),
        config=PipelineConfig(),
        scope=Scope.parse("team:platform"),
        harvester_id="source:standup",
        fallback_name="standup",
        persons=speaker_persons(),
        now=NOW,
    )
    kept = any("the decision log moves there" in p for p in extract.prompts)
    assert kept
    masked = any("[REDACTED:name] log" in p for p in extract.prompts)
    assert not masked
    authors = {c.core.author.display_name for c in result.candidates}
    assert "Decision" not in authors
    assert "Priya Shah" in authors


def test_an_oversized_file_is_ignored_and_the_next_is_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:  # RF3-1, Review Focus 2
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(bounds, "MAX_SPEAKERS", 3)

    def two_files(folder: Path) -> None:
        crowd = put(folder / "crowd.md", "\n".join(f"Aa{i}: x" for i in range(4)), minutes(1))
        put(
            folder / "next.md",
            "Carol C.: Rollbacks need two approvals before the release branch is cut on Monday.",
            minutes(2),
            after=crowd,
        )

    first_folder = tmp_path / "first"
    two_files(first_folder)
    connector = MeetingsConnector("standup", str(first_folder))
    first = connector.fetch_since(None, now=NOW, limit=10)
    assert files(first) == ["next.md"]
    assert first.ignored == 1
    assert "a file was ignored, DocumentTooLarge" in caplog.text
    named = any(word in caplog.text for word in ("crowd", "Aa0"))
    assert not named
    again = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert again.documents == []
    assert again.ignored == 0  # not retried until the file changes

    store = team_store(FakeClock())
    config = source_config()
    opted_in(store, config)
    fresh = tmp_path / "fresh"
    two_files(fresh)
    run = harvest_source(
        store,
        config,
        MeetingsConnector("standup", str(fresh)),
        models=MODELS,
        roles=team_roles(),
        pipeline=PipelineConfig(),
        graph=graph_of(store),
        now=NOW,
    )
    assert run.stopped is None
    assert run.documents == 1


def test_a_long_turn_reaches_the_extract_role(tmp_path: Path) -> None:  # RF3-2
    cues = [
        f"Rollbacks need two approvals and step {i} is checked by the release manager."
        for i in range(80)
    ]
    put(tmp_path / "a.vtt", vtt(*cues), minutes(1))
    [doc] = fetch(tmp_path, 5).documents
    [segment] = doc.segments
    assert len(segment.text.split("\n")) == 80
    extract = RecordingCompleter(OfflineCompleter())
    result = run_team_document(
        doc,
        roles=team_roles(extract=extract),
        config=PipelineConfig(),
        scope=Scope.parse("team:platform"),
        harvester_id="source:standup",
        fallback_name="standup",
        persons=speaker_persons(),
        now=NOW,
    )
    assert any("step 79" in p for p in extract.prompts)
    omitted = any(c.core.claim == OMITTED for c in result.candidates)
    assert not omitted


def test_a_chain_too_deep_is_left_out_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:  # ruling T6-1: fwalk holds one descriptor per ancestor
    caplog.set_level(logging.WARNING)
    assert meetings.MAX_DEPTH == 32
    monkeypatch.setattr(meetings, "MAX_DEPTH", 3)
    top = put(tmp_path / "top.md", "Carol C.: Top.", minutes(1))
    mid = put(tmp_path / "d" / "d" / "d" / "mid.md", "Carol C.: Middle.", minutes(2), after=top)
    # Depth 3 is the last walked; a file one directory deeper is already left out.
    four = put(tmp_path.joinpath(*["d"] * 4, "four.md"), "Carol C.: Four.", minutes(3), after=mid)
    put(tmp_path.joinpath(*["d"] * 6, "deep.md"), "Carol C.: Deep.", minutes(4), after=four)
    result = fetch(tmp_path)
    assert files(result) == ["top.md", "d/d/d/mid.md"]
    assert result.ignored == 1  # the one directory pruned, d/d/d/d
    assert ignored_reasons(caplog) == ["too_deep"]
    named = "d/d" in caplog.text
    assert not named


def test_a_hard_link_is_never_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:  # ruling T6-3, fail closed
    caplog.set_level(logging.WARNING)
    folder = tmp_path / "folder"
    secret = put(tmp_path / "outside" / "secret.md", VAULT, minutes(1))
    put(folder / "real.md", "Carol C.: Agreed.", minutes(2), after=secret)
    os.link(secret, folder / "linked.md")
    result = fetch(folder)
    assert files(result) == ["real.md"]
    assert result.ignored == 1
    assert ignored_reasons(caplog) == ["linked"]
    read = vault_read(result) or "vault" in caplog.text
    assert not read


def test_an_unstattable_file_is_retried(tmp_path: Path) -> None:  # M-2
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root stats a file in a directory it cannot search")
    a = put(tmp_path / "ro" / "a.md", "Carol C.: Locked.", minutes(1))
    put(tmp_path / "b.md", "Carol C.: Open.", minutes(2), after=a)
    connector = MeetingsConnector("standup", str(tmp_path))
    (tmp_path / "ro").chmod(0o444)  # listable, not searchable: its files cannot be stat'ed
    try:
        first = connector.fetch_since(None, now=NOW, limit=10)
    finally:
        (tmp_path / "ro").chmod(0o755)
    assert files(first) == ["b.md"]
    assert first.retrying == 1  # final review I-2
    assert first.next_cursor is not None
    assert json.loads(first.next_cursor)["retry"] == ["ro/a.md"]
    second = connector.fetch_since(first.next_cursor, now=NOW, limit=10)
    assert files(second) == ["ro/a.md"]
    assert second.retrying == 0


def test_an_unreadable_file_is_counted_and_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:  # final review I-2
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root reads a file of mode 000")
    caplog.set_level(logging.WARNING)
    locked = [put(tmp_path / f"locked-{n}.md", "Carol C.: Locked.", minutes(n)) for n in (1, 2)]
    for path in locked:
        path.chmod(0o000)
    try:
        connector = MeetingsConnector("standup", str(tmp_path))
        first = connector.fetch_since(None, now=NOW, limit=10)
        assert (first.documents, first.ignored, first.retrying) == ([], 0, 2)
        unreadable = [r.getMessage() for r in caplog.records if "unreadable" in r.getMessage()]
        assert unreadable == ["meetings standup: 2 files could not be read, unreadable"]
        named = "locked" in caplog.text
        assert not named

        store = team_store(FakeClock())
        config = source_config()
        opted_in(store, config)
        run = harvest_source(
            store,
            config,
            connector,
            models=MODELS,
            roles=team_roles(),
            pipeline=PipelineConfig(),
            graph=graph_of(store),
            now=NOW,
        )
        assert (run.stopped, run.documents, run.retrying) == (None, 0, 2)
        state = store.get_source_state("standup")
        assert state is not None and state.last_retrying == 2
    finally:
        for path in locked:
            path.chmod(0o644)


def test_only_documents_count_against_the_limit(tmp_path: Path) -> None:  # M-2
    bad = put(tmp_path / "bad.docx", b"nope", minutes(1))
    put(tmp_path / "good.md", "Carol C.: Agreed.", minutes(2), after=bad)
    result = fetch(tmp_path, 1)
    assert files(result) == ["good.md"]
    assert result.ignored == 1


def test_a_folder_gone_during_the_walk_is_the_sources_own_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # M-5
    real_fwalk = os.fwalk
    for then in ("gone", "a-file"):
        folder = tmp_path / then
        folder.mkdir()

        def walk(top: str, *args: Any, then: str = then, **kwargs: Any) -> Iterator[Any]:
            os.rmdir(top)  # after the pre-open, before fwalk's own root open
            if then == "a-file":
                Path(top).write_text("x")
            yield from real_fwalk(top, *args, **kwargs)

        monkeypatch.setattr(meetings.os, "fwalk", walk)
        with pytest.raises(ConnectorError) as raised:
            fetch(folder)
        assert str(raised.value) == "meetings:folder"


def test_a_nul_in_a_meeting_file_is_removed_and_the_source_moves_on(
    tmp_path: Path,
) -> None:  # ruling R8-1
    md = put(
        tmp_path / "nul.md",
        b"Priya Shah: The deploy\x00 window opens on Tuesday at nine for the platform team"
        b" every week.\n",
        minutes(1),
    )
    put(
        tmp_path / "nul.vtt",
        vtt(
            "<v Carol C.>Rollbacks\x00 need two approvals before the release branch is cut"
            " on Monday."
        ),
        minutes(2),
        after=md,
    )
    store = team_store(FakeClock())
    config = source_config()
    opted_in(store, config)

    def harvested(now: datetime) -> Any:
        return harvest_source(
            store,
            config,
            MeetingsConnector("standup", str(tmp_path)),
            models=MODELS,
            roles=team_roles(),
            pipeline=PipelineConfig(),
            graph=graph_of(store),
            now=now,
        )

    run = harvested(NOW)
    assert run.stopped is None and run.queued == 2
    assert store.get_cursor("source:standup", "team:platform") is not None
    queued = store.list_candidates(None, harvester_ids=["source:standup"])
    nul = any("\x00" in c.core.claim or "\\u0000" in c.model_dump_json() for c in queued)
    assert not nul

    again = harvested(NOW + timedelta(hours=1))
    assert again.documents == 0 and again.stopped is None  # the cursor moved past both files
