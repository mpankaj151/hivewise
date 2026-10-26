import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest

from hivewise_connectors.sessions import SessionsConnector
from hivewise_connectors.sessions.claude import parse_claude
from hivewise_connectors.sessions.codex import parse_codex
from hivewise_connectors.sessions.facets import load_facet, render_facet
from hivewise_connectors.sessions.transcript import Transcript, render_turns
from hivewise_core.connectors import Connector, Document, FetchResult

CLAUDE_ID = "5f0c1a2e-7b3d-4e8f-9a10-2b3c4d5e6f70"
LEGACY_ID = "0199a1b2-c3d4-7e5f-8a6b-7c8d9e0f1a2b"
PAGINATED_ID = "0199a3c4-d5e6-7f80-9a1b-2c3d4e5f6a7b"
CLAUDE = f"session://claude/{CLAUDE_ID}"
LEGACY = f"session://codex/{LEGACY_ID}"
PAGINATED = f"session://codex/{PAGINATED_ID}"
SETTLE = timedelta(hours=2)
GRACE = timedelta(hours=48)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ROOT = hasattr(os, "geteuid") and os.geteuid() == 0  # root reads a mode-000 file


class Sources(NamedTuple):
    """The fixture transcripts copied under ``tmp_path``, and an empty session-browser dir."""

    claude_dir: Path
    codex_dir: Path
    browser: Path
    claude: Path
    legacy: Path
    paginated: Path


@pytest.fixture
def src(tmp_path: Path, fixtures: Path) -> Sources:
    shutil.copytree(fixtures / "claude", tmp_path / "claude")
    shutil.copytree(fixtures / "codex", tmp_path / "codex")
    browser = tmp_path / "session-browser"
    browser.mkdir()
    day = tmp_path / "codex" / "2026" / "10" / "01"
    return Sources(
        claude_dir=tmp_path / "claude",
        codex_dir=tmp_path / "codex",
        browser=browser,
        claude=tmp_path / "claude" / "-Users-dev-projects-ledger" / f"{CLAUDE_ID}.jsonl",
        legacy=day / f"rollout-2026-10-01T09-00-00-{LEGACY_ID}.jsonl",
        paginated=day / f"rollout-2026-10-01T14-30-00-{PAGINATED_ID}.jsonl",
    )


def transcript(path: Path) -> Transcript:
    """The fixture transcript as the parser reads it: expectations come from here."""
    parsed = parse_codex(path) if path.name.startswith("rollout-") else parse_claude(path)
    assert parsed is not None
    return parsed


def ended(path: Path) -> datetime:
    return transcript(path).ended_at


def touch(path: Path, when: datetime) -> None:
    ns = (when - EPOCH) // timedelta(microseconds=1) * 1000
    os.utime(path, ns=(ns, ns))


def settle_all(src: Sources, when: datetime, *extra: Path) -> None:
    for path in (src.claude, src.legacy, src.paginated, *extra):
        touch(path, when)


def install(browser: Path) -> None:
    """Make ``browser`` look like an installed session-browser that has summarised nothing."""
    (browser / "registry.db").write_bytes(b"")


def add_facet(browser: Path, fixtures: Path, session_id: str) -> Path:
    (browser / "facets").mkdir(exist_ok=True)
    return Path(shutil.copy(fixtures / "facets" / f"{session_id}.json", browser / "facets"))


def connector(src: Sources, *, browser: Path | None) -> SessionsConnector:
    return SessionsConnector(
        claude_projects_dir=src.claude_dir,
        codex_sessions_dir=src.codex_dir,
        session_browser_dir=browser,
        settle=SETTLE,
        facet_grace=GRACE,
    )


def links(result: FetchResult) -> list[str]:
    return [d.link for d in result.documents]


def done(result: FetchResult) -> dict[str, datetime]:
    assert result.next_cursor is not None
    state = json.loads(result.next_cursor)
    assert state.keys() == {"done"}
    return {key: datetime.fromisoformat(value) for key, value in state["done"].items()}


def cursor(done: dict[str, datetime]) -> str:
    return json.dumps({"done": {key: when.isoformat() for key, when in done.items()}})


def append_turn(path: Path, text: str, *, at: datetime) -> None:
    """Resume a Claude session: one more user prompt, written at ``at``."""
    record = {
        "type": "user",
        "message": {"role": "user", "content": text},
        "promptSource": "typed",
        "timestamp": at.isoformat().replace("+00:00", "Z"),
    }
    with path.open("a") as file:
        file.write(json.dumps(record) + "\n")


def test_live_session_waits_for_the_settle_window(src: Sources) -> None:
    """Review Focus 4: a transcript written within the settle window is not harvested."""
    now = ended(src.paginated) + timedelta(days=5)
    settle_all(src, now - SETTLE - timedelta(hours=1))
    touch(src.claude, now - SETTLE + timedelta(seconds=1))  # still being written
    sessions = connector(src, browser=None)

    live = sessions.fetch_since(None, now=now, limit=10)
    assert links(live) == [LEGACY, PAGINATED]
    assert done(live).keys() == {f"codex:{LEGACY_ID}", f"codex:{PAGINATED_ID}"}
    assert live.waiting == 1  # a transcript inside the settle window is waiting (R30)

    touch(src.claude, now - SETTLE)  # settled: the window is "at or before now - settle"
    settled = sessions.fetch_since(live.next_cursor, now=now, limit=10)
    assert links(settled) == [CLAUDE] and settled.waiting == 0


def test_a_session_resumed_while_it_is_read_is_not_harvested(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review Focus 4: a settled file that is written to during its parse has not settled."""
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE)

    def resumed_mid_read(path: Path) -> Transcript | None:
        parsed = parse_claude(path)
        append_turn(path, "One more thing.", at=now)
        touch(path, now)
        return parsed

    monkeypatch.setattr("hivewise_connectors.sessions.parse_claude", resumed_mid_read)
    result = connector(src, browser=None).fetch_since(None, now=now, limit=10)
    assert links(result) == [LEGACY, PAGINATED]
    assert f"claude:{CLAUDE_ID}" not in done(result)
    assert result.waiting == 1  # it is being written again, so it waits to settle (R30)


RESUMED_PROMPT = "Keep only the current month in ledger.csv."


def resume_claude(src: Sources) -> tuple[str, datetime]:
    """Resume the Claude session three days after it was harvested and let it settle.

    Returns the cursor that holds every fixture session at its old end, and the Claude
    session's new end.
    """
    old_end = ended(src.claude)
    state = cursor(
        {
            f"claude:{CLAUDE_ID}": old_end,
            f"codex:{LEGACY_ID}": ended(src.legacy),
            f"codex:{PAGINATED_ID}": ended(src.paginated),
        }
    )
    resumed_at = old_end + timedelta(days=3)
    append_turn(src.claude, RESUMED_PROMPT, at=resumed_at)
    settle_all(src, resumed_at)
    assert ended(src.claude) == resumed_at
    return state, resumed_at


def assert_waits_then_goes_native(sessions: SessionsConnector, state: str, end: datetime) -> None:
    """The resumed Claude session waits inside its facet grace and is native after it."""
    inside = sessions.fetch_since(state, now=end + GRACE - timedelta(seconds=1), limit=10)
    assert inside.documents == [] and inside.waiting == 1
    assert inside.next_cursor == state

    after = sessions.fetch_since(state, now=end + GRACE, limit=10)
    [doc] = after.documents
    assert doc.kind == "session_native" and doc.metadata["mode"] == "native"
    assert doc.text.endswith(f"User: {RESUMED_PROMPT}\n\n")
    assert done(after)[f"claude:{CLAUDE_ID}"] == end


def test_a_stale_facet_for_a_resumed_session_counts_as_missing(
    src: Sources, fixtures: Path
) -> None:
    """Ruling R29: a facet enriched before the session's end summarises an earlier end."""
    install(src.browser)
    facet_file = add_facet(src.browser, fixtures, CLAUDE_ID)
    old_end = ended(src.claude)
    state, new_end = resume_claude(src)
    facet = json.loads(facet_file.read_text())
    stale_at = datetime.fromisoformat(facet["_meta"]["enriched_at"])
    assert old_end <= stale_at < new_end  # the summary predates the resumption
    sessions = connector(src, browser=src.browser)

    assert_waits_then_goes_native(sessions, state, new_end)

    # Session-browser summarises it again: used only once enriched at or after the new end.
    now = new_end + SETTLE
    for enriched_at, kind in [
        (new_end - timedelta(microseconds=1), None),
        (new_end, "session_facets"),
    ]:
        facet["_meta"]["enriched_at"] = enriched_at.isoformat()
        facet_file.write_text(json.dumps(facet))
        result = sessions.fetch_since(state, now=now, limit=10)
        assert [d.kind for d in result.documents] == ([kind] if kind else [])
        assert result.waiting == (0 if kind else 1)
    assert result.documents[0].captured_at == new_end


def test_a_facet_without_enriched_at_is_dated_by_its_file(src: Sources, fixtures: Path) -> None:
    """Ruling R31: with no ``_meta.enriched_at``, the facet file's mtime is when it was
    enriched, for staleness and for ``captured_at`` alike."""
    install(src.browser)
    facet_file = add_facet(src.browser, fixtures, CLAUDE_ID)
    facet = json.loads(facet_file.read_text())
    del facet["_meta"]["enriched_at"]
    facet_file.write_text(json.dumps(facet))
    state, new_end = resume_claude(src)
    touch(facet_file, new_end - timedelta(seconds=1))  # written before the session resumed
    sessions = connector(src, browser=src.browser)

    assert_waits_then_goes_native(sessions, state, new_end)

    rewritten = new_end + timedelta(hours=1)  # session-browser summarises it again
    touch(facet_file, rewritten)
    [doc] = sessions.fetch_since(state, now=new_end + SETTLE, limit=10).documents
    assert doc.kind == "session_facets" and doc.captured_at == rewritten


def test_a_blank_facet_counts_as_missing(src: Sources) -> None:
    """Ruling R32: a facet with nothing to render is no summary, never an empty document."""
    install(src.browser)
    blank = {
        "brief_summary": " ",
        "goal": "",
        "accomplishments": [],
        "key_decisions": [""],
        "explorations": [],
        "open_threads": ["  "],
        "_meta": {
            "provider": "claude-headless",
            "model": "claude-haiku-4-5",
            "enriched_at": (ended(src.claude) + timedelta(hours=1)).isoformat(),
        },
    }
    (src.browser / "facets").mkdir()
    (src.browser / "facets" / f"{CLAUDE_ID}.json").write_text(json.dumps(blank))
    settle_all(src, ended(src.paginated) + timedelta(minutes=1))
    sessions = connector(src, browser=src.browser)

    inside = sessions.fetch_since(None, now=ended(src.paginated) + timedelta(hours=3), limit=10)
    assert inside.documents == [] and inside.waiting == 3
    assert inside.next_cursor is None  # not marked done

    after = sessions.fetch_since(None, now=ended(src.paginated) + GRACE, limit=10)
    assert links(after) == [CLAUDE, LEGACY, PAGINATED]
    assert {d.kind for d in after.documents} == {"session_native"}
    assert after.documents[0].text == render_turns(transcript(src.claude).turns)


def test_facets_mode_is_used_when_the_facet_exists(src: Sources, fixtures: Path) -> None:
    install(src.browser)
    facet_file = add_facet(src.browser, fixtures, CLAUDE_ID)
    now = ended(src.paginated) + timedelta(hours=3)  # inside every session's facet grace
    settle_all(src, now - SETTLE)
    sessions = connector(src, browser=src.browser)

    result = sessions.fetch_since(None, now=now, limit=10)
    assert result.waiting == 2  # the Codex sessions wait for session-browser's summary
    [doc] = result.documents
    facet = load_facet(src.browser, CLAUDE_ID)
    assert facet is not None and facet.enriched_at is not None
    assert doc.kind == "session_facets" and doc.link == CLAUDE
    assert doc.text == render_facet(facet)
    assert doc.text.startswith("Summary: Added a CSV export with a header row")
    assert doc.captured_at == facet.enriched_at
    assert doc.started_at == transcript(src.claude).started_at
    assert doc.metadata == {
        "mode": "facets",
        "cli": "claude",
        "path": str(src.claude),
        "facet_model": "claude-headless/claude-haiku-4-5",
    }
    assert done(result) == {f"claude:{CLAUDE_ID}": ended(src.claude)}  # the end, not enriched_at

    # Without enriched_at the facet file's mtime is the capture time (R31); a lone provider
    # or model is still named.
    rewritten = ended(src.claude) + timedelta(hours=1)
    for meta, named in [({"model": "m-1"}, "m-1"), ({"provider": "p-1"}, "p-1")]:
        facet_file.write_text(json.dumps({"brief_summary": "Short.", "_meta": meta}))
        touch(facet_file, rewritten)
        [doc] = sessions.fetch_since(None, now=now, limit=10).documents
        assert doc.text == "Summary: Short."
        assert doc.captured_at == rewritten
        assert doc.metadata["facet_model"] == named

    facet_file.write_text(json.dumps({"brief_summary": "Short."}))
    [doc] = sessions.fetch_since(None, now=now, limit=10).documents
    assert "facet_model" not in doc.metadata

    # A facet is used even without the registry; the sessions without one then go native.
    (src.browser / "registry.db").unlink()
    result = sessions.fetch_since(None, now=now, limit=10)
    assert [(d.link, d.kind) for d in result.documents] == [
        (CLAUDE, "session_facets"),
        (LEGACY, "session_native"),
        (PAGINATED, "session_native"),
    ]
    assert result.waiting == 0


def test_native_fallback_after_grace_and_waiting_before_it(src: Sources) -> None:
    install(src.browser)  # installed, but it has summarised nothing
    settle_all(src, ended(src.paginated) + timedelta(minutes=1))
    sessions = connector(src, browser=src.browser)
    claude_end = ended(src.claude)

    before = sessions.fetch_since(None, now=claude_end + GRACE - timedelta(seconds=1), limit=10)
    assert before.documents == [] and before.waiting == 3
    assert before.next_cursor is None  # nothing returned: the cursor does not move

    at = sessions.fetch_since(None, now=claude_end + GRACE, limit=10)
    assert links(at) == [CLAUDE] and at.waiting == 2
    [doc] = at.documents
    assert doc.kind == "session_native"
    assert doc.text == render_turns(transcript(src.claude).turns)
    assert doc.captured_at == claude_end
    assert doc.metadata == {"mode": "native", "cli": "claude", "path": str(src.claude)}
    assert done(at) == {f"claude:{CLAUDE_ID}": claude_end}  # the waiting sessions stay out

    later = sessions.fetch_since(at.next_cursor, now=ended(src.paginated) + GRACE, limit=10)
    assert links(later) == [LEGACY, PAGINATED] and later.waiting == 0
    assert {d.kind for d in later.documents} == {"session_native"}


def test_no_session_browser_means_native_immediately(src: Sources, fixtures: Path) -> None:
    now = ended(src.paginated) + SETTLE  # well inside the facet grace
    settle_all(src, now - SETTLE)
    # A session-browser directory the connector is not pointed at is never read.
    install(src.browser)
    add_facet(src.browser, fixtures, CLAUDE_ID)

    for browser in (None, src.browser.parent / "not-installed"):
        result = connector(src, browser=browser).fetch_since(None, now=now, limit=10)
        assert links(result) == [CLAUDE, LEGACY, PAGINATED]
        assert {d.kind for d in result.documents} == {"session_native"}
        assert {d.metadata["mode"] for d in result.documents} == {"native"}
        assert result.waiting == 0


SDK_ID = "6a7b8c9d-0e1f-4a2b-8c3d-4e5f6a7b8c9d"


def write_sdk_session(src: Sources) -> Path:
    """A session started through the Agent SDK: its prompts carry promptSource "sdk", so no
    turn is typed and the native parser finds nothing to harvest."""
    at = "2026-10-01T10:00:00.000Z"
    records = [
        {
            "type": "user",
            "message": {"role": "user", "content": "Summarise the ledger export failures."},
            "promptSource": "sdk",
            "cwd": "/Users/dev/projects/ledger",
            "sessionId": SDK_ID,
            "timestamp": at,
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "Two exports failed on Tuesday."}],
            },
            "sessionId": SDK_ID,
            "timestamp": at,
        },
    ]
    path = src.claude.with_name(f"{SDK_ID}.jsonl")
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def test_settled_sessions_with_nothing_to_harvest_are_counted_as_ignored(src: Sources) -> None:
    # R45: without the count, SDK-started sessions vanish without a trace.
    sdk = write_sdk_session(src)
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE, sdk)

    result = connector(src, browser=None).fetch_since(None, now=now, limit=10)
    assert links(result) == [CLAUDE, LEGACY, PAGINATED]
    assert result.ignored == 1 and result.waiting == 0
    assert f"claude:{SDK_ID}" not in done(result)

    # A live one waits instead: it is counted once it settles.
    touch(sdk, now)
    live = connector(src, browser=None).fetch_since(None, now=now, limit=10)
    assert (live.ignored, live.waiting) == (0, 1)


def test_cursor_skips_done_sessions_and_reharvests_a_resumed_one(src: Sources) -> None:
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE)
    sessions = connector(src, browser=None)
    ends = {
        f"claude:{CLAUDE_ID}": ended(src.claude),
        f"codex:{LEGACY_ID}": ended(src.legacy),
        f"codex:{PAGINATED_ID}": ended(src.paginated),
    }

    first = sessions.fetch_since(None, now=now, limit=10)
    assert links(first) == [CLAUDE, LEGACY, PAGINATED]
    assert done(first) == ends
    again = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    assert again.documents == [] and again.next_cursor == first.next_cursor

    # Only a recorded end strictly earlier than the transcript's end harvests it again.
    claude_end = ends[f"claude:{CLAUDE_ID}"]
    for recorded, served in [
        (claude_end, []),
        (claude_end + timedelta(seconds=1), []),
        (claude_end - timedelta(microseconds=1), [CLAUDE]),
    ]:
        state = cursor(ends | {f"claude:{CLAUDE_ID}": recorded})
        assert links(sessions.fetch_since(state, now=now, limit=10)) == served

    # The session is resumed: a new prompt, a later end, and the file is being written again.
    resumed_at = now + timedelta(hours=1)
    append_turn(src.claude, "Keep only the current month in ledger.csv.", at=resumed_at)
    touch(src.claude, resumed_at)
    resumed_end = ended(src.claude)
    assert resumed_end == resumed_at

    live = sessions.fetch_since(
        first.next_cursor, now=resumed_at + SETTLE - timedelta(seconds=1), limit=10
    )
    assert live.documents == [] and live.next_cursor == first.next_cursor
    assert live.waiting == 1

    result = sessions.fetch_since(first.next_cursor, now=resumed_at + SETTLE, limit=10)
    assert links(result) == [CLAUDE]
    assert result.documents[0].text.endswith("User: Keep only the current month in ledger.csv.\n\n")
    assert done(result) == ends | {f"claude:{CLAUDE_ID}": resumed_end}
    assert (
        sessions.fetch_since(result.next_cursor, now=resumed_at + SETTLE, limit=10).documents == []
    )


def test_limit_and_cursor_advance_only_for_returned_sessions(src: Sources) -> None:
    # A second Claude session ending at the same moment: the link breaks the tie.
    twin_id = "00000000-0000-4000-8000-000000000000"
    twin = Path(shutil.copy(src.claude, src.claude.with_name(f"{twin_id}.jsonl")))
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE, twin)
    sessions = connector(src, browser=None)

    one = sessions.fetch_since(None, now=now, limit=1)
    assert links(one) == [f"session://claude/{twin_id}"]
    assert done(one) == {f"claude:{twin_id}": ended(src.claude)}

    two = sessions.fetch_since(one.next_cursor, now=now, limit=2)
    assert links(two) == [CLAUDE, LEGACY]
    assert done(two).keys() == {f"claude:{twin_id}", f"claude:{CLAUDE_ID}", f"codex:{LEGACY_ID}"}

    three = sessions.fetch_since(two.next_cursor, now=now, limit=2)
    assert links(three) == [PAGINATED]
    assert len(done(three)) == 4

    four = sessions.fetch_since(three.next_cursor, now=now, limit=2)
    assert four.documents == [] and four.next_cursor == three.next_cursor


def test_document_fields_link_project_participants(src: Sources, tmp_path: Path) -> None:
    # Point the Claude session at a real directory so its project resolves; the Codex
    # sessions keep a cwd that does not exist on this machine.
    project = tmp_path / "ledger"
    project.mkdir()
    original = src.claude.read_text()
    assert original.count('"/Users/dev/projects/ledger"') > 0
    src.claude.write_text(
        original.replace('"/Users/dev/projects/ledger"', json.dumps(str(project)))
    )
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE)
    sessions: Connector = connector(src, browser=None)
    assert sessions.name == "sessions"

    claude_doc, legacy_doc, paginated_doc = sessions.fetch_since(None, now=now, limit=10).documents

    claude = transcript(src.claude)
    assert claude_doc == Document(
        connector="sessions",
        link=CLAUDE,
        kind="session_native",
        text=render_turns(claude.turns),
        participants=["user", "assistant"],
        captured_at=claude.ended_at,
        started_at=claude.started_at,
        project="ledger",
        scope_hint=None,
        metadata={"mode": "native", "cli": "claude", "path": str(src.claude)},
    )
    for doc, path, session_id in [
        (legacy_doc, src.legacy, LEGACY_ID),
        (paginated_doc, src.paginated, PAGINATED_ID),
    ]:
        codex = transcript(path)
        assert doc.connector == "sessions" and doc.link == f"session://codex/{session_id}"
        assert doc.participants == ["user", "assistant"]
        assert doc.started_at == codex.started_at and doc.captured_at == codex.ended_at
        assert doc.project is None  # /Users/dev/projects/ledger is not a directory here
        assert doc.metadata == {"mode": "native", "cli": "codex", "path": str(path)}


def test_a_session_found_twice_in_one_scan_is_served_once(src: Sources) -> None:
    """A linked project directory shows the same session twice; the latest end is served."""
    copy_dir = src.claude_dir / "-Users-dev-projects-ledger-link"
    shutil.copytree(src.claude.parent, copy_dir)
    copy = copy_dir / src.claude.name
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE, copy)
    sessions = connector(src, browser=None)

    same = sessions.fetch_since(None, now=now, limit=10)
    assert links(same) == [CLAUDE, LEGACY, PAGINATED]
    assert same.documents[0].metadata["path"] == str(min(src.claude, copy))

    append_turn(copy, "One more thing.", at=now - SETTLE - timedelta(hours=1))
    touch(copy, now - SETTLE)
    newer = sessions.fetch_since(None, now=now, limit=10)
    assert links(newer) == [LEGACY, PAGINATED, CLAUDE]  # the copy's later end orders it last
    assert newer.documents[2].metadata["path"] == str(copy)
    assert done(newer)[f"claude:{CLAUDE_ID}"] == ended(copy)


@pytest.mark.skipif(ROOT, reason="root can read a mode-000 file")
def test_unreadable_and_empty_transcripts_are_skipped_and_not_recorded(src: Sources) -> None:
    empty = src.claude.with_name("11111111-1111-4111-8111-111111111111.jsonl")
    empty.write_text('{"type": "permission-mode"}\n')  # no user turn: not a session
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE, empty)
    sessions = connector(src, browser=None)

    src.legacy.chmod(0)
    try:
        result = sessions.fetch_since(None, now=now, limit=10)
    finally:
        src.legacy.chmod(0o600)
    assert links(result) == [CLAUDE, PAGINATED]
    assert done(result).keys() == {f"claude:{CLAUDE_ID}", f"codex:{PAGINATED_ID}"}

    retried = sessions.fetch_since(result.next_cursor, now=now, limit=10)
    assert links(retried) == [LEGACY]


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[]",
        "{}",
        '{"done": []}',
        '{"done": {"claude:x": "soon"}}',
        '{"done": {"claude:x": "2026-10-01T09:00:00"}}',  # naive: an end time is always aware
        '{"done": {}, "extra": 1}',
    ],
)
def test_a_malformed_cursor_raises(src: Sources, bad: str) -> None:
    with pytest.raises(ValueError):
        connector(src, browser=None).fetch_since(bad, now=datetime.now(UTC), limit=10)
