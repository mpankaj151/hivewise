import json
import os
from datetime import UTC, datetime
from pathlib import Path

from hivewise_connectors.sessions.claude import discover_claude, parse_claude
from hivewise_connectors.sessions.transcript import Turn, parse_timestamp, render_turns

PROJECT = "-Users-dev-projects-ledger"
SESSION = "5f0c1a2e-7b3d-4e8f-9a10-2b3c4d5e6f70"
# Text that sits in the fixture only in places the parser must drop.
DROPPED = (
    "SYNTHETIC-TOOL-RESULT",
    "THINKING-ONLY",
    "REDACTED-THINKING-ONLY",
    "TOOL-INPUT-ONLY",
    "UNKNOWN-BLOCK-ONLY",
    "META-ONLY",
    "SYSTEM-ONLY",
    "REMINDER-ONLY",
    "SIDECHAIN-ONLY",
    "COMPACT-SUMMARY-MARKER",
    "TASK-NOTIFICATION-ONLY",
    "BASH-STDOUT-ONLY",
    "BASH-STDERR-ONLY",
    "SYNTHETIC-NOTICE-MARKER",
    "API-ERROR-MARKER",
    "ORIGIN-MARKER",
    "<command-name>",
    "<local-command",
    "<task-notification>",
    "<bash-stdout>",
    "<bash-stderr>",
)


def write_jsonl(path: Path, records: list[object], tail: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records) + tail)
    return path


def user(content: object, timestamp: str | None = None, **fields: object) -> dict[str, object]:
    record: dict[str, object] = {"type": "user", "message": {"role": "user", "content": content}}
    if timestamp is not None:
        record["timestamp"] = timestamp
    return record | fields


def assistant(
    *blocks: object, timestamp: str | None = None, model: str | None = None, **fields: object
) -> dict[str, object]:
    message: dict[str, object] = {"role": "assistant", "content": list(blocks)}
    if model is not None:
        message["model"] = model
    record: dict[str, object] = {"type": "assistant", "message": message}
    if timestamp is not None:
        record["timestamp"] = timestamp
    return record | fields


def text(value: str) -> dict[str, str]:
    return {"type": "text", "text": value}


def test_discover_claude_skips_sidechains_and_enrichment_dirs(fixtures: Path) -> None:
    root = fixtures / "claude"
    # The fixture tree really holds both kinds of file the discovery must pass over.
    assert list((root / PROJECT / "subagents").glob("*.jsonl"))
    assert list(root.glob("*-enrichment-cwd/*.jsonl"))

    assert list(discover_claude(root)) == [root / PROJECT / f"{SESSION}.jsonl"]


def test_discover_claude_finds_nothing_in_a_missing_directory(tmp_path: Path) -> None:
    assert list(discover_claude(tmp_path / "absent")) == []


def test_discover_claude_skips_symlinks_and_a_subagents_project(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    session = write_jsonl(projects / "-Users-dev-app" / "s.jsonl", [user("Hi.")])
    (projects / "-Users-dev-app" / "link.jsonl").symlink_to(session)
    write_jsonl(projects / "subagents" / "x.jsonl", [user("Hi.")])

    assert list(discover_claude(projects)) == [session]


def test_discover_claude_judges_only_the_path_inside_projects_dir(tmp_path: Path) -> None:
    projects = tmp_path / "subagents-enrichment-cwd" / "subagents" / "projects"
    session = write_jsonl(projects / "-Users-dev-app" / "s.jsonl", [user("Hi.")])

    assert list(discover_claude(projects)) == [session]


def test_parse_claude_keeps_typed_turns_and_assistant_prose_only(fixtures: Path) -> None:
    path = fixtures / "claude" / PROJECT / f"{SESSION}.jsonl"

    transcript = parse_claude(path)

    assert transcript is not None
    assert transcript.cli == "claude"
    assert transcript.session_id == SESSION
    assert transcript.path == str(path.absolute())
    assert transcript.cwd == "/Users/dev/projects/ledger"
    assert transcript.started_at == datetime(2026, 10, 1, 9, 0, 0, tzinfo=UTC)
    assert transcript.ended_at == datetime(2026, 10, 1, 9, 3, 5, tzinfo=UTC)
    assert transcript.turns == [
        Turn(role="user", text="Add a CSV export to the monthly ledger report."),
        Turn(role="assistant", text="I'll read the report module first."),
        Turn(
            role="assistant",
            text="The export is in place. The sample row lists the account owner as "
            "alice@example.com.",
        ),
        Turn(role="user", text="Now add a header row to the CSV."),
        # One reply streamed as two records stays two turns.
        Turn(role="assistant", text="Adding the header row."),
        Turn(role="assistant", text="The header row is now written before the data rows."),
        Turn(role="user", text="Thanks, that covers it."),
        Turn(role="assistant", text="Glad it helps."),
        # The compaction summary and the task notification are not turns; the typed text
        # after the shell blocks is. The CLI's own notices after it are not turns either.
        Turn(role="user", text="Why is ledger.csv so large?\nIt was small yesterday."),
        Turn(role="assistant", text="It now holds every account's full history."),
    ]
    rendered = render_turns(transcript.turns)
    assert "alice@example.com" in rendered
    for marker in DROPPED:
        assert marker not in rendered
    # The 10 kB tool result is in the file, not in the transcript.
    assert len(rendered) < 1_000 < 10_000 < path.stat().st_size


def test_parse_claude_drops_machinery_blocks_through_their_closing_tag(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "p" / "s.jsonl",
        [
            # Closed on a later line: dropped from the opening line through the closing one.
            user("<system-reminder>\nDROP: one\nDROP: two\n</system-reminder>\nFirst question?"),
            user("<local-command-stdout>DROP: a\nDROP: b</local-command-stdout>\nSecond question?"),
            # Closed on the same line, or a prefix that opens no block: only that line goes.
            user(
                "<command-name>/review</command-name>\nThird question?\n"
                "<local-command-caveat>DROP: caveat</local-command-caveat>"
            ),
            # A closing tag of another block does not end this one.
            user("<bash-stdout>DROP</bash-stderr>\nDROP: more\n</bash-stdout>\nFourth question?"),
            # Never closed: dropped to the end of the content.
            user("Fifth question?\n<bash-stderr>DROP: no closing tag\nDROP: still output"),
        ],
    )

    transcript = parse_claude(path)

    assert transcript is not None
    assert [turn.text for turn in transcript.turns] == [
        "First question?",
        "Second question?",
        "Third question?",
        "Fourth question?",
        "Fifth question?",
    ]


def test_parse_claude_rescans_a_line_after_a_block_closes(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "p" / "s.jsonl",
        [
            # The first block opens and closes on the line where the second opens.
            user("<bash-stdout></bash-stdout><bash-stderr>E1\nE2</bash-stderr>\nQ?"),
            # The first block closes on the line where the second opens.
            user("<bash-stdout>O1\nO2</bash-stdout><bash-stderr>E1\nE2</bash-stderr>\nQ2?"),
            # Three blocks on one line, the last left open.
            user(
                "<command-name>/x</command-name><command-message>x</command-message>"
                "<command-args>A1\nA2</command-args>\nQ3?"
            ),
        ],
    )

    transcript = parse_claude(path)

    assert transcript is not None
    assert [turn.text for turn in transcript.turns] == ["Q?", "Q2?", "Q3?"]


def test_parse_claude_keeps_a_session_without_user_turns(tmp_path: Path) -> None:
    """With no typed prompt the session is still a transcript, as for one driven through the
    Agent SDK: the connector decides what to do with it. Only a file with no record is None."""
    path = write_jsonl(
        tmp_path / "p" / "s.jsonl",
        [
            user("Injected context.", "2026-10-01T09:00:00Z", isMeta=True),
            user([{"type": "tool_result", "tool_use_id": "t1", "content": "output"}]),
            user("<command-name>/clear</command-name>\n<command-args></command-args>"),
            user("A subagent prompt.", isSidechain=True),
            user("A prompt the CLI wrote.", promptSource="system"),
            user("A task finished.", origin={"kind": "task-notification"}),
            user("A summary of the conversation so far.", isCompactSummary=True),
            user("  \n\t\n"),
            assistant(text("A reply with no question before it.")),
        ],
    )
    empty = tmp_path / "p" / "empty.jsonl"
    empty.write_text("")
    no_records = tmp_path / "p" / "junk.jsonl"
    no_records.write_text('[1, 2]\nnot json\n"a bare string"\n')

    transcript = parse_claude(path)

    assert transcript is not None
    assert (transcript.session_id, transcript.cwd) == ("s", None)
    assert transcript.started_at == transcript.ended_at == datetime(2026, 10, 1, 9, tzinfo=UTC)
    assert transcript.turns == [Turn(role="assistant", text="A reply with no question before it.")]
    assert parse_claude(empty) is None
    assert parse_claude(no_records) is None


def test_parse_claude_tolerates_a_truncated_last_line(tmp_path: Path) -> None:
    path = tmp_path / "p" / "s.jsonl"
    write_jsonl(
        path,
        [
            user("Why does the build fail?", "2026-10-01T09:00:00Z"),
            {"type": "assistant", "message": "not an object"},
            {"type": "user", "message": None},
            [1, 2],
            assistant(text("The lockfile is stale."), timestamp="2026-10-01T09:00:04Z"),
        ],
        tail='\n\nnot json at all\n{"type":"user","message":{"role":"user","content":"half a rec',
    )

    transcript = parse_claude(path)

    assert transcript is not None
    assert transcript.turns == [
        Turn(role="user", text="Why does the build fail?"),
        Turn(role="assistant", text="The lockfile is stale."),
    ]
    assert transcript.ended_at == datetime(2026, 10, 1, 9, 0, 4, tzinfo=UTC)


def test_parse_claude_ended_at_falls_back_to_the_file_mtime(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "p" / "s.jsonl", [user("Is this on?"), assistant(text("Yes."))])
    mtime = datetime(2026, 9, 30, 18, 15, 0, tzinfo=UTC)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))

    transcript = parse_claude(path)

    assert transcript is not None
    assert transcript.cwd is None
    assert transcript.started_at is None
    assert transcript.ended_at == mtime


def test_parse_claude_reads_zulu_offset_and_naive_timestamps(tmp_path: Path) -> None:
    path = write_jsonl(
        tmp_path / "p" / "s.jsonl",
        [
            user("First.", "2026-10-01T09:00:00"),  # naive: read as UTC
            assistant(text("Second."), timestamp="2026-10-01T09:02:00.250Z"),
            user("Third.", "2026-10-01T11:05:00+02:00"),
            assistant(text("Fourth."), timestamp="yesterday"),  # unparseable: ignored
        ],
    )

    transcript = parse_claude(path)

    assert transcript is not None
    assert transcript.started_at == datetime(2026, 10, 1, 9, 0, 0, tzinfo=UTC)
    assert transcript.ended_at == datetime(2026, 10, 1, 9, 5, 0, tzinfo=UTC)
    assert [turn.text for turn in transcript.turns] == ["First.", "Second.", "Third.", "Fourth."]


def test_parse_claude_ignores_a_timestamp_that_overflows_utc(tmp_path: Path) -> None:
    # An aware time whose conversion to UTC overflows is ignored, as an unparseable one is.
    path = write_jsonl(
        tmp_path / "p" / "s.jsonl",
        [
            user("First.", "2026-10-01T09:00:00Z"),
            assistant(text("Second."), timestamp="0001-01-01T00:00:00+14:00"),
        ],
    )

    transcript = parse_claude(path)

    assert transcript is not None
    assert transcript.started_at == transcript.ended_at == datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
    # control: the same moment at offset zero converts, and is read.
    assert parse_timestamp("0001-01-01T00:00:00+00:00") == datetime(1, 1, 1, tzinfo=UTC)


def test_render_turns_labels_roles() -> None:
    turns = [
        Turn(role="user", text="  Run the tests.\n"),
        Turn(role="assistant", text="All green."),
        Turn(role="assistant", text=" \n "),
        Turn(role="user", text="Thanks."),
    ]

    assert render_turns(turns) == "User: Run the tests.\n\nAgent: All green.\n\nUser: Thanks.\n\n"
    assert render_turns([]) == ""
