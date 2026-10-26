import json
import os
from datetime import UTC, datetime
from pathlib import Path

from hivewise_connectors.sessions.copilot import discover_copilot, parse_copilot
from hivewise_connectors.sessions.transcript import Turn, render_turns

SESSION = "7c3e9a41-2b5d-4f86-9e17-0a4b8c6d2f53"
# Text that sits in the fixture only in events or fields the parser must drop.
DROPPED = (
    "SYSTEM-ONLY",
    "TRANSFORMED-ONLY",
    "REASONING-ONLY",
    "TOOL-ARGUMENT-ONLY",
    "TOOL-OUTPUT-ONLY",
    "SUB-AGENT-PROMPT-ONLY",
    "SKILL-BODY-ONLY",
    "<skill-context",
    "SUB-AGENT-REPLY-ONLY",
    "half a rec",
)


def write_events(path: Path, records: list[object], tail: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records) + tail)
    return path


def event(kind: str, data: object, timestamp: str | None = None) -> dict[str, object]:
    record: dict[str, object] = {"type": kind, "data": data, "id": "e", "parentId": None}
    if timestamp is not None:
        record["timestamp"] = timestamp
    return record


def start(cwd: str, timestamp: str | None = None) -> dict[str, object]:
    return event("session.start", {"sessionId": SESSION, "context": {"cwd": cwd}}, timestamp)


def test_parse_copilot_keeps_user_and_assistant_text(fixtures: Path) -> None:
    path = fixtures / "copilot" / SESSION / "events.jsonl"

    transcript = parse_copilot(path)

    assert transcript is not None
    assert transcript.cli == "copilot"
    assert transcript.session_id == SESSION
    assert transcript.path == str(path.absolute())
    assert transcript.cwd == "/Users/dev/projects/ledger"
    assert transcript.started_at == datetime(2026, 10, 2, 10, 0, 0, tzinfo=UTC)
    # The last event is a session.shutdown, not a turn; its time still ends the session.
    assert transcript.ended_at == datetime(2026, 10, 2, 10, 5, 0, tzinfo=UTC)
    assert transcript.turns == [
        Turn(role="user", text="Add a retry around the ledger fetch."),
        # The reply that only requested a tool has no prose, so it is not a turn.
        Turn(
            role="assistant",
            text="Done: the fetch retries once with backoff. Questions go to dana@example.com.",
        ),
        Turn(role="user", text="Also log each retry."),
        Turn(role="assistant", text="Each retry is now logged at warning level."),
    ]
    rendered = render_turns(transcript.turns)
    assert "dana@example.com" in rendered
    for marker in DROPPED:
        assert marker not in rendered


def test_drops_sub_agent_prompts_and_prefers_content_over_transformed(tmp_path: Path) -> None:
    path = write_events(
        tmp_path / SESSION / "events.jsonl",
        [
            start("/w", "2026-10-02T09:00:00Z"),
            event(
                "user.message",
                {
                    "content": "Typed prompt.",
                    "transformedContent": "<current_datetime>DROP</current_datetime>\nTyped.",
                },
            ),
            event("user.message", {"content": "Sub-agent prompt.", "parentAgentTaskId": "task-1"}),
            # transformedContent alone is never read in place of content.
            event("user.message", {"transformedContent": "DROP: no content field"}),
            event("user.message", {"content": ["not", "a", "string"]}),
            event("user.message", {"content": "  \n\t"}),
            event("user.message", "data that is not an object"),
            event("assistant.message", {"content": "Reply.", "reasoningText": "DROP: thinking"}),
            event("system.message", {"content": "DROP: system"}),
        ],
    )

    transcript = parse_copilot(path)

    assert transcript is not None
    assert transcript.turns == [
        Turn(role="user", text="Typed prompt."),
        Turn(role="assistant", text="Reply."),
    ]


def test_drops_injected_skill_bodies(tmp_path: Path) -> None:
    path = write_events(
        tmp_path / SESSION / "events.jsonl",
        [
            event("user.message", {"content": "Typed prompt."}),
            event(
                "user.message",
                {
                    "content": '<skill-context name="foo">\nDROP: skill body\n</skill-context>',
                    "source": "skill-foo",
                },
            ),
            # Only a non-empty string source marks an injection.
            event("user.message", {"content": "Empty source.", "source": ""}),
            event("assistant.message", {"content": "Reply."}),
        ],
    )

    transcript = parse_copilot(path)

    assert transcript is not None
    assert transcript.turns == [
        Turn(role="user", text="Typed prompt."),
        Turn(role="user", text="Empty source."),
        Turn(role="assistant", text="Reply."),
    ]


def test_drops_sub_agent_replies(tmp_path: Path) -> None:
    sub_agent_reply = event(
        "assistant.message", {"content": "DROP: sub-agent reply", "parentToolCallId": "call-1"}
    )
    sub_agent_reply["agentId"] = "agent-1"
    path = write_events(
        tmp_path / SESSION / "events.jsonl",
        [
            event("user.message", {"content": "Typed prompt."}),
            event("subagent.started", {"toolCallId": "call-1", "agentName": "reviewer"}),
            sub_agent_reply,
            event("subagent.completed", {"toolCallId": "call-1"}),
            event("assistant.message", {"content": "Reply."}),
        ],
    )

    transcript = parse_copilot(path)

    assert transcript is not None
    assert transcript.turns == [
        Turn(role="user", text="Typed prompt."),
        Turn(role="assistant", text="Reply."),
    ]


def test_discover_skips_symlinks_and_missing_dir(fixtures: Path, tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    first = write_events(state / "a-session" / "events.jsonl", [start("/w")])
    second = write_events(state / "b-session" / "events.jsonl", [start("/w")])
    # The files beside a transcript, and a transcript-named file anywhere else, are not one.
    (state / "a-session" / "workspace.yaml").write_text("cwd: /w\n")
    (state / "a-session" / "session.db").write_bytes(b"SQLite format 3\x00")
    write_events(state / "a-session" / "checkpoints" / "events.jsonl", [start("/w")])
    write_events(state / "a-session" / "files" / "events.jsonl", [start("/w")])
    (state / "events.jsonl").write_text("{}\n")
    (state / "c-never-used").mkdir()
    # A linked session directory, and a linked events.jsonl in a real one.
    (state / "d-linked-dir").symlink_to(state / "a-session", target_is_directory=True)
    (state / "e-linked-file").mkdir()
    (state / "e-linked-file" / "events.jsonl").symlink_to(second)

    assert list(discover_copilot(state)) == [first, second]
    assert list(discover_copilot(tmp_path / "absent")) == []
    root = fixtures / "copilot"
    assert list(discover_copilot(root)) == [root / SESSION / "events.jsonl"]


def test_a_session_with_only_sub_agent_prompts_has_no_user_turn(tmp_path: Path) -> None:
    path = write_events(
        tmp_path / SESSION / "events.jsonl",
        [
            start("/Users/dev/projects/ledger", "2026-10-02T09:00:00Z"),
            event("session.model_change", {"newModel": "synthetic-model"}, "2026-10-02T09:00:01Z"),
            event(
                "user.message",
                {"content": "Review the retry.", "parentAgentTaskId": "task-1"},
                "2026-10-02T09:00:02Z",
            ),
            event("system.message", {"content": "You are a reviewer."}, "2026-10-02T09:00:03Z"),
            event(
                "assistant.message",
                {"content": "", "toolRequests": [{"name": "view"}], "reasoningText": "Look."},
                "2026-10-02T09:00:30Z",
            ),
            event(
                "user.message",
                {"content": "Now the tests.", "parentAgentTaskId": "task-2"},
                "2026-10-02T09:00:45Z",
            ),
            event("session.shutdown", {}, "2026-10-02T09:01:00Z"),
        ],
    )

    transcript = parse_copilot(path)

    # Still a transcript, not None: the connector sends it to facets mode.
    assert transcript is not None
    assert transcript.turns == []
    assert transcript.cli == "copilot"
    assert transcript.session_id == SESSION
    assert transcript.cwd == "/Users/dev/projects/ledger"
    assert transcript.started_at == datetime(2026, 10, 2, 9, 0, 0, tzinfo=UTC)
    assert transcript.ended_at == datetime(2026, 10, 2, 9, 1, 0, tzinfo=UTC)


def test_parse_copilot_returns_none_only_for_a_file_without_events(tmp_path: Path) -> None:
    empty = tmp_path / "empty" / "events.jsonl"
    empty.parent.mkdir()
    empty.write_text("")
    noise = write_events(
        tmp_path / "noise" / "events.jsonl",
        [[1, 2], "a bare string", {"data": {"content": "an object with no type"}}],
        tail='\n\nnot json at all\n{"type":"user.message","data":{"content":"half',
    )
    one_event = write_events(tmp_path / "one" / "events.jsonl", [event("session.shutdown", {})])

    assert parse_copilot(empty) is None
    assert parse_copilot(noise) is None
    assert parse_copilot(one_event) is not None


def test_parse_copilot_ended_at_falls_back_to_the_file_mtime(tmp_path: Path) -> None:
    path = write_events(
        tmp_path / SESSION / "events.jsonl",
        [
            event("user.message", {"content": "Is this on?"}),
            event("assistant.message", {"content": "Yes."}, timestamp="yesterday"),
        ],
    )
    mtime = datetime(2026, 9, 30, 18, 15, 0, tzinfo=UTC)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))

    transcript = parse_copilot(path)

    assert transcript is not None
    assert transcript.cwd is None
    assert transcript.started_at is None
    assert transcript.ended_at == mtime
    assert [turn.text for turn in transcript.turns] == ["Is this on?", "Yes."]
