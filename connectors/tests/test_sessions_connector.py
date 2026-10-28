import json
import os
import shutil
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from opencode_fixture import (
    EARLY,
    LEGACY_ONLY,
    V2_ONLY,
    add_bare_root,
    add_message,
    build_opencode_db,
)
from opencode_fixture import ROOT as OPENCODE_ROOT
from opencode_fixture import at as opencode_at

from hivewise_connectors.sessions import SessionsConnector
from hivewise_connectors.sessions.claude import parse_claude
from hivewise_connectors.sessions.codex import parse_codex
from hivewise_connectors.sessions.copilot import parse_copilot
from hivewise_connectors.sessions.facets import Facet, load_facet, render_facet
from hivewise_connectors.sessions.opencode import OpenCodeReader, parse_opencode
from hivewise_connectors.sessions.transcript import Transcript, file_mtime, render_turns
from hivewise_core.config import Config, default_config_toml
from hivewise_core.connectors import Connector, Document, FetchResult

CLAUDE_ID = "5f0c1a2e-7b3d-4e8f-9a10-2b3c4d5e6f70"
LEGACY_ID = "0199a1b2-c3d4-7e5f-8a6b-7c8d9e0f1a2b"
PAGINATED_ID = "0199a3c4-d5e6-7f80-9a1b-2c3d4e5f6a7b"
COPILOT_ID = "7c3e9a41-2b5d-4f86-9e17-0a4b8c6d2f53"
CLAUDE = f"session://claude/{CLAUDE_ID}"
LEGACY = f"session://codex/{LEGACY_ID}"
PAGINATED = f"session://codex/{PAGINATED_ID}"
COPILOT = f"session://copilot/{COPILOT_ID}"
SETTLE = timedelta(hours=2)
GRACE = timedelta(hours=48)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ROOT = hasattr(os, "geteuid") and os.geteuid() == 0  # root reads a mode-000 file


class Sources(NamedTuple):
    """The fixture transcripts copied under ``tmp_path``, and an empty session-browser dir.

    The Copilot state dir and the OpenCode database are absent until a test adds them.
    """

    claude_dir: Path
    codex_dir: Path
    copilot_dir: Path
    opencode_db: Path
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
        copilot_dir=tmp_path / "copilot",
        opencode_db=tmp_path / "opencode.db",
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


def write_facet(browser: Path, session_id: str, *, enriched_at: datetime) -> Facet:
    """A one-line summary of ``session_id`` enriched at ``enriched_at``, as it loads."""
    (browser / "facets").mkdir(exist_ok=True)
    meta = {"provider": "p-1", "model": "m-1", "enriched_at": enriched_at.isoformat()}
    summary = {"brief_summary": "Two ledger exports failed on Tuesday.", "_meta": meta}
    (browser / "facets" / f"{session_id}.json").write_text(json.dumps(summary))
    facet = load_facet(browser, session_id)
    assert facet is not None
    return facet


def add_copilot(src: Sources, fixtures: Path) -> Path:
    """Copy the fixture Copilot session into the state dir; returns its ``events.jsonl``."""
    shutil.copytree(fixtures / "copilot", src.copilot_dir)
    return src.copilot_dir / COPILOT_ID / "events.jsonl"


def connector(src: Sources, *, browser: Path | None) -> SessionsConnector:
    return SessionsConnector(
        claude_projects_dir=src.claude_dir,
        codex_sessions_dir=src.codex_dir,
        copilot_state_dir=src.copilot_dir,
        opencode_db=src.opencode_db,
        session_browser_dir=browser,
        settle=SETTLE,
        facet_grace=GRACE,
    )


def links(result: FetchResult) -> list[str]:
    return [d.link for d in result.documents]


def entries(state: str | None) -> dict[str, dict[str, Any]]:
    """Each session's entry in a cursor, by key, as stored."""
    assert state is not None
    parsed = json.loads(state)
    assert parsed.keys() == {"done"}
    stored: dict[str, dict[str, Any]] = parsed["done"]
    return stored


def ends(state: str | None) -> dict[str, datetime]:
    """The end time each session in a cursor was recorded at."""
    return {key: datetime.fromisoformat(entry["ended_at"]) for key, entry in entries(state).items()}


def done(result: FetchResult) -> dict[str, datetime]:
    return ends(result.next_cursor)


def _cursor_mtime(result: FetchResult, key: str) -> datetime:
    """The file mtime the cursor recorded ``key``'s session at."""
    return datetime.fromisoformat(entries(result.next_cursor)[key]["mtime"])


def cursor(done: dict[str, datetime]) -> str:
    """A cursor holding each session at an end time, with no file mtime."""
    return json.dumps({"done": {key: {"ended_at": when.isoformat()} for key, when in done.items()}})


def _only(documents: list[Document]) -> Document:
    [document] = documents
    return document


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
    # No end moves and the waiting session is not recorded. The settled sessions this fetch
    # parsed record their file's mtime, so the cursor itself moves.
    assert ends(inside.next_cursor) == ends(state)
    assert "mtime" not in entries(inside.next_cursor)[f"claude:{CLAUDE_ID}"]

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
    # Recorded as ignored at its file's mtime, so it is not parsed again while unchanged.
    entry = entries(result.next_cursor)[f"claude:{SDK_ID}"]
    assert entry["ignored"] is True
    assert datetime.fromisoformat(entry["ended_at"]) == ended(sdk)
    assert datetime.fromisoformat(entry["mtime"]) == file_mtime(sdk)

    # A live one waits instead: it is counted once it settles.
    touch(sdk, now)
    live = connector(src, browser=None).fetch_since(None, now=now, limit=10)
    assert (live.ignored, live.waiting) == (0, 1)


def count_claude_parses(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every path the connector parses as a Claude transcript from now on, in order."""
    parsed: list[Path] = []

    def counted(path: Path) -> Transcript | None:
        parsed.append(path)
        return parse_claude(path)

    monkeypatch.setattr("hivewise_connectors.sessions.parse_claude", counted)
    return parsed


def test_an_ignored_zero_turn_session_is_not_reparsed_but_a_late_facet_promotes_it(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R45: a session with no typed prompt is ignored once at its file's mtime and is not
    parsed again while that file is unchanged, until a facet that can stand for it comes."""
    sdk = write_sdk_session(src)
    key = f"claude:{SDK_ID}"
    sdk_end = ended(sdk)
    now = ended(src.paginated) + GRACE  # every session's facet grace is over
    settle_all(src, now - SETTLE, sdk)
    install(src.browser)
    parsed = count_claude_parses(monkeypatch)
    sessions = connector(src, browser=src.browser)

    first = sessions.fetch_since(None, now=now, limit=10)
    assert links(first) == [CLAUDE, LEGACY, PAGINATED] and first.ignored == 1
    ignored_entry = entries(first.next_cursor)[key]
    assert ignored_entry["ignored"] is True

    # Unchanged, and still no facet: skipped unparsed, and still counted.
    parsed.clear()
    again = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    assert (again.documents, again.ignored, parsed) == ([], 1, [])
    assert again.next_cursor == first.next_cursor

    # A facet enriched before the session ended cannot stand for it, so it forces no parse.
    write_facet(src.browser, SDK_ID, enriched_at=sdk_end - timedelta(seconds=1))
    stale = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    assert (stale.documents, stale.ignored, parsed) == ([], 1, [])
    assert stale.next_cursor == first.next_cursor

    # One enriched after it promotes the session to facets mode, though the file is unchanged.
    facet = write_facet(src.browser, SDK_ID, enriched_at=sdk_end + timedelta(hours=1))
    promoted = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    doc = _only(promoted.documents)
    assert (doc.link, doc.kind, doc.text) == (
        f"session://claude/{SDK_ID}",
        "session_facets",
        render_facet(facet),
    )
    assert promoted.ignored == 0 and parsed == [sdk]
    # Rewritten as harvested, so it is neither served again nor parsed again.
    assert entries(promoted.next_cursor)[key] == {
        "ended_at": ignored_entry["ended_at"],
        "mtime": ignored_entry["mtime"],
    }
    parsed.clear()
    after = sessions.fetch_since(promoted.next_cursor, now=now, limit=10)
    assert (after.documents, after.ignored, parsed) == ([], 0, [])
    assert after.next_cursor == promoted.next_cursor


def test_an_sdk_prompt_session_reaches_facets_mode_when_summarised(src: Sources) -> None:
    """R45: a session with no typed prompt has no native turns to harvest, but its
    session-browser summary is served."""
    sdk = write_sdk_session(src)
    install(src.browser)
    now = ended(src.paginated) + SETTLE  # inside every session's facet grace
    settle_all(src, now - SETTLE, sdk)
    facet = write_facet(src.browser, SDK_ID, enriched_at=ended(sdk) + timedelta(hours=1))
    sessions = connector(src, browser=src.browser)

    result = sessions.fetch_since(None, now=now, limit=10)
    doc = _only(result.documents)  # the other three wait for their summaries
    assert doc.kind == "session_facets" and doc.link == f"session://claude/{SDK_ID}"
    assert doc.text == render_facet(facet) and doc.captured_at == facet.enriched_at
    assert doc.metadata == {
        "mode": "facets",
        "cli": "claude",
        "path": str(sdk),
        "facet_model": "p-1/m-1",
    }
    assert (result.waiting, result.ignored) == (3, 0)
    assert done(result) == {f"claude:{SDK_ID}": ended(sdk)}


def test_a_zero_turn_session_waits_within_grace_then_is_ignored(src: Sources) -> None:
    """R45: while session-browser may still summarise a session with no typed prompt, it
    waits; after the facet grace it is ignored. Resumed with a typed prompt, it is served."""
    sdk = write_sdk_session(src)
    key = f"claude:{SDK_ID}"
    sdk_end = ended(sdk)
    install(src.browser)
    settle_all(src, ended(src.paginated) + timedelta(minutes=1), sdk)
    sessions = connector(src, browser=src.browser)

    # The Claude and legacy Codex sessions ended before the SDK one: their grace is over.
    inside = sessions.fetch_since(None, now=sdk_end + GRACE - timedelta(seconds=1), limit=10)
    assert links(inside) == [CLAUDE, LEGACY]
    assert (inside.waiting, inside.ignored) == (2, 0)  # the SDK and paginated sessions wait
    assert key not in entries(inside.next_cursor)  # a waiting session is not recorded

    after = sessions.fetch_since(inside.next_cursor, now=sdk_end + GRACE, limit=10)
    assert after.documents == [] and (after.waiting, after.ignored) == (1, 1)
    assert entries(after.next_cursor)[key]["ignored"] is True

    resumed_at = sdk_end + GRACE
    append_turn(sdk, "Retry the Tuesday exports.", at=resumed_at)
    touch(sdk, resumed_at)
    resumed = sessions.fetch_since(after.next_cursor, now=resumed_at + GRACE, limit=10)
    assert links(resumed) == [PAGINATED, f"session://claude/{SDK_ID}"]
    doc = resumed.documents[1]
    assert doc.kind == "session_native"
    assert doc.text.endswith("User: Retry the Tuesday exports.\n\n")
    assert resumed.ignored == 0
    assert entries(resumed.next_cursor)[key].get("ignored", False) is False
    assert done(resumed)[key] == resumed_at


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


def test_copilot_and_opencode_sessions_are_discovered(src: Sources, fixtures: Path) -> None:
    """Copilot CLI and OpenCode sessions are harvested beside Claude Code's and Codex's.
    OpenCode writes no file per session: a session settles by its own end time, and its
    cursor entry carries no file mtime."""
    v2_only_end = opencode_at(60)  # the last OpenCode session to end
    now = v2_only_end + SETTLE - timedelta(seconds=1)
    copilot = add_copilot(src, fixtures)
    settle_all(src, now - SETTLE, copilot)
    sessions = connector(src, browser=None)

    # Without an OpenCode database there is nothing from OpenCode, and no error.
    first = sessions.fetch_since(None, now=now, limit=10)
    assert links(first) == [CLAUDE, LEGACY, PAGINATED, COPILOT]
    assert not src.opencode_db.exists()  # opened read-only, so never created
    parsed_copilot = parse_copilot(copilot)
    assert parsed_copilot is not None
    copilot_doc = first.documents[3]
    assert copilot_doc.kind == "session_native"
    assert copilot_doc.text == render_turns(parsed_copilot.turns)
    assert copilot_doc.captured_at == parsed_copilot.ended_at
    assert copilot_doc.metadata == {"mode": "native", "cli": "copilot", "path": str(copilot)}
    assert _cursor_mtime(first, f"copilot:{COPILOT_ID}") == file_mtime(copilot)

    build_opencode_db(src.opencode_db)
    opencode = {sid: f"session://opencode/{sid}" for sid in (EARLY, OPENCODE_ROOT, LEGACY_ONLY)}
    settled = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    assert links(settled) == [opencode[EARLY], opencode[OPENCODE_ROOT], opencode[LEGACY_ONLY]]
    assert settled.waiting == 1  # V2_ONLY ended inside the settle window
    root = parse_opencode(src.opencode_db, OPENCODE_ROOT)
    assert root is not None
    root_doc = settled.documents[1]
    assert root_doc.kind == "session_native" and root_doc.text == render_turns(root.turns)
    assert root_doc.captured_at == root.ended_at == opencode_at(7)
    assert root_doc.metadata == {"mode": "native", "cli": "opencode", "path": str(src.opencode_db)}
    root_entry = entries(settled.next_cursor)[f"opencode:{OPENCODE_ROOT}"]
    assert root_entry.keys() == {"ended_at"}
    assert datetime.fromisoformat(root_entry["ended_at"]) == root.ended_at

    later = sessions.fetch_since(settled.next_cursor, now=now + timedelta(seconds=1), limit=10)
    assert links(later) == [f"session://opencode/{V2_ONLY}"] and later.waiting == 0
    again = sessions.fetch_since(later.next_cursor, now=now + timedelta(seconds=1), limit=10)
    assert again.documents == [] and again.next_cursor == later.next_cursor


def test_scan_skips_the_parse_of_an_unchanged_opencode_session(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OpenCode session is parsed once per end time, as a file is once per mtime: its end,
    read without its messages, is checked against the cursor first. One that has not settled
    is not parsed, and one recorded ignored stays counted unparsed."""
    bare = "ses_fixture_bare"  # a root with no messages: nothing to harvest
    build_opencode_db(src.opencode_db)
    add_bare_root(src.opencode_db, bare, minutes=90)
    parsed: list[str] = []
    parse = OpenCodeReader.parse

    def counted(self: OpenCodeReader, session_id: str) -> Transcript | None:
        parsed.append(session_id)
        return parse(self, session_id)

    monkeypatch.setattr(OpenCodeReader, "parse", counted)
    sessions = SessionsConnector(
        claude_projects_dir=src.claude_dir,
        codex_sessions_dir=src.codex_dir,
        copilot_state_dir=src.copilot_dir,
        opencode_db=src.opencode_db,
        session_browser_dir=None,
        settle=SETTLE,
        facet_grace=GRACE,
        clis=["opencode"],
    )
    opencode = {sid: f"session://opencode/{sid}" for sid in (EARLY, OPENCODE_ROOT, LEGACY_ONLY)}

    # V2_ONLY and the bare root ended inside the settle window: live, and never parsed.
    early = sessions.fetch_since(
        None, now=opencode_at(60) + SETTLE - timedelta(seconds=1), limit=10
    )
    assert links(early) == list(opencode.values()) and early.waiting == 2
    assert sorted(parsed) == sorted(opencode)

    parsed.clear()
    now = opencode_at(120) + SETTLE
    first = sessions.fetch_since(early.next_cursor, now=now, limit=10)
    assert links(first) == [f"session://opencode/{V2_ONLY}"]
    assert (first.ignored, first.waiting) == (1, 0)
    assert sorted(parsed) == sorted([V2_ONLY, bare])
    assert entries(first.next_cursor)[f"opencode:{bare}"] == {
        "ended_at": opencode_at(90).isoformat(timespec="microseconds"),
        "ignored": True,
    }

    # Nothing has changed: nothing is parsed, and the ignored session is still counted.
    parsed.clear()
    second = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    assert (second.documents, second.ignored, second.waiting, parsed) == ([], first.ignored, 0, [])
    assert second.next_cursor == first.next_cursor

    # A resumed session ends later: it alone is parsed, and served again.
    add_message(src.opencode_db, OPENCODE_ROOT, minutes=100, text="Ship the rename.")
    third = sessions.fetch_since(second.next_cursor, now=now, limit=10)
    assert links(third) == [opencode[OPENCODE_ROOT]] and parsed == [OPENCODE_ROOT]
    assert done(third)[f"opencode:{OPENCODE_ROOT}"] == opencode_at(100)
    assert third.ignored == first.ignored


# [harvest.sessions] as an M2a kb.toml wrote it: before Copilot CLI and OpenCode, no `clis`.
M2A_SESSIONS = """
[harvest.sessions]
enabled = true
claude_projects_dir = "~/.claude/projects"
codex_sessions_dir = "~/.codex/sessions"
session_browser_dir = "~/.session-browser"
settle_hours = 2
facet_grace_hours = 48
"""


@pytest.mark.parametrize(
    ("toml", "clis"),
    [
        (M2A_SESSIONS, {"claude", "codex"}),
        (default_config_toml(), {"claude", "codex", "copilot", "opencode"}),
    ],
    ids=["m2a-config", "default-template"],
)
def test_only_the_configured_clis_are_discovered(
    src: Sources, fixtures: Path, toml: str, clis: set[str]
) -> None:
    # Each source is opt-in (D11): an M2a kb.toml keeps exactly the sessions it harvested.
    configured = Config.model_validate(tomllib.loads(toml)).harvest.sessions.clis
    assert set(configured) == clis
    now = opencode_at(60) + timedelta(days=1)
    copilot = add_copilot(src, fixtures)
    build_opencode_db(src.opencode_db)
    settle_all(src, now - SETTLE, copilot)
    sessions = SessionsConnector(
        claude_projects_dir=src.claude_dir,
        codex_sessions_dir=src.codex_dir,
        copilot_state_dir=src.copilot_dir,
        opencode_db=src.opencode_db,
        session_browser_dir=None,
        settle=SETTLE,
        facet_grace=GRACE,
        clis=configured,
    )
    found = sessions.fetch_since(None, now=now, limit=100)
    assert {link.split("/")[2] for link in links(found)} == clis
    assert found.waiting == 0 and found.ignored == 0


def test_a_harvested_transcript_is_not_reparsed_next_run(
    src: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review Focus 5: a settled transcript is parsed once per file mtime, not once per run."""
    key = f"claude:{CLAUDE_ID}"
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE)
    written = ended(src.claude) + timedelta(seconds=1)  # last written just after its end
    touch(src.claude, written)
    parsed = count_claude_parses(monkeypatch)
    sessions = connector(src, browser=None)

    first = sessions.fetch_since(None, now=now, limit=10)
    assert links(first) == [CLAUDE, LEGACY, PAGINATED] and parsed == [src.claude]
    # The stored mtime is the stat _scan took before the parse. On this settled path a fresh
    # stat gives the same value: storing the pre-parse one closes the window between _scan's
    # post-parse check and the cursor build, which no settled file can open.
    assert _cursor_mtime(first, key) == file_mtime(src.claude) == written

    parsed.clear()
    second = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    assert second.documents == [] and second.next_cursor == first.next_cursor
    assert parsed == []

    # An M2a cursor holds plain end times and no mtime: each session is parsed once more,
    # found done, and recorded at its mtime, giving the cursor a first fetch gives.
    m2a = json.dumps({"done": {k: when.isoformat() for k, when in done(first).items()}})
    parsed.clear()
    migrated = sessions.fetch_since(m2a, now=now, limit=10)
    assert migrated.documents == [] and parsed == [src.claude]
    assert migrated.next_cursor == first.next_cursor

    # A file touched with no new turn is parsed once, and its new mtime recorded.
    touch(src.claude, written + timedelta(minutes=5))
    parsed.clear()
    touched = sessions.fetch_since(first.next_cursor, now=now, limit=10)
    assert touched.documents == [] and parsed == [src.claude]
    assert done(touched) == done(first)
    assert _cursor_mtime(touched, key) == written + timedelta(minutes=5)
    parsed.clear()
    assert sessions.fetch_since(touched.next_cursor, now=now, limit=10).documents == []
    assert parsed == []


@pytest.mark.skipif(ROOT, reason="root can read a mode-000 file")
def test_unreadable_and_empty_transcripts_are_skipped_and_not_recorded(src: Sources) -> None:
    turnless_id = "11111111-1111-4111-8111-111111111111"
    turnless = src.claude.with_name(f"{turnless_id}.jsonl")
    turnless.write_text('{"type": "permission-mode"}\n')  # a record but no turn: ignored
    empty = src.claude.with_name("22222222-2222-4222-8222-222222222222.jsonl")
    empty.write_text("")  # no record at all
    now = ended(src.paginated) + timedelta(days=1)
    settle_all(src, now - SETTLE, turnless, empty)
    sessions = connector(src, browser=None)

    src.legacy.chmod(0)
    try:
        result = sessions.fetch_since(None, now=now, limit=10)
    finally:
        src.legacy.chmod(0o600)
    assert links(result) == [CLAUDE, PAGINATED]
    # The unreadable and the record-less files stay out; the turnless one is ignored.
    assert done(result).keys() == {
        f"claude:{CLAUDE_ID}",
        f"codex:{PAGINATED_ID}",
        f"claude:{turnless_id}",
    }
    assert entries(result.next_cursor)[f"claude:{turnless_id}"]["ignored"] is True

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
