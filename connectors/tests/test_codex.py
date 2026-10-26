import io
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from hivewise_connectors.sessions.codex import discover_codex, parse_codex
from hivewise_connectors.sessions.transcript import Turn, render_turns

LEGACY_ID = "0199a1b2-c3d4-7e5f-8a6b-7c8d9e0f1a2b"
PAGINATED_ID = "0199a3c4-d5e6-7f80-9a1b-2c3d4e5f6a7b"
LEGACY = f"rollout-2026-10-01T09-00-00-{LEGACY_ID}.jsonl"
PAGINATED = f"rollout-2026-10-01T14-30-00-{PAGINATED_ID}.jsonl"
# Text that sits in the fixtures only in records the parser must drop.
DROPPED = (
    "environment_context",
    "INSTRUCTIONS-ONLY",
    "REASONING-ONLY",
    "COMMAND-ONLY",
    "SYNTHETIC-TOOL-OUTPUT",
)


class _ZstdError(Exception):
    pass


class _PassThrough:
    """Stands in for ``zstandard.ZstdDecompressor``: the test files are stored uncompressed."""

    def stream_reader(self, source: io.BufferedReader) -> io.BufferedReader:
        return source


class _Corrupt(io.RawIOBase):
    def readable(self) -> bool:
        return True

    def readinto(self, buffer: object) -> int:
        raise _ZstdError("corrupt frame")


class _CorruptDecompressor:
    def stream_reader(self, source: io.BufferedReader) -> _Corrupt:
        return _Corrupt()


def install_zstandard(monkeypatch: pytest.MonkeyPatch, decompressor: type) -> None:
    module = SimpleNamespace(ZstdDecompressor=decompressor, ZstdError=_ZstdError)
    monkeypatch.setitem(sys.modules, "zstandard", module)


def write_jsonl(path: Path, records: list[object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def event(payload: dict[str, object], timestamp: str = "2026-10-01T09:00:00Z") -> dict[str, object]:
    return {"timestamp": timestamp, "type": "event_msg", "payload": payload}


def test_parse_codex_legacy_and_paginated(fixtures: Path) -> None:
    day = fixtures / "codex" / "2026" / "10" / "01"

    legacy = parse_codex(day / LEGACY)
    paginated = parse_codex(day / PAGINATED)

    assert legacy is not None
    assert legacy.cli == "codex"
    assert legacy.session_id == LEGACY_ID
    assert legacy.path == str((day / LEGACY).absolute())
    assert legacy.cwd == "/Users/dev/projects/ledger"
    assert legacy.started_at == datetime(2026, 10, 1, 9, 0, 0, tzinfo=UTC)
    assert legacy.ended_at == datetime(2026, 10, 1, 9, 4, 30, tzinfo=UTC)
    assert legacy.turns == [
        Turn(role="user", text="Add a CSV export to the ledger report."),
        Turn(
            role="assistant",
            text="Done. The export writes one row per account; questions go to bob@example.com.",
        ),
        Turn(role="user", text="Also add a header row."),
        Turn(role="assistant", text="Added the header row."),
    ]

    assert paginated is not None
    assert paginated.session_id == PAGINATED_ID
    assert paginated.cwd == "/Users/dev/projects/atlas"
    assert paginated.started_at == datetime(2026, 10, 1, 14, 30, 0, tzinfo=UTC)
    assert paginated.ended_at == datetime(2026, 10, 1, 14, 36, 10, 500000, tzinfo=UTC)
    assert paginated.turns == [
        Turn(role="user", text="Why is the atlas build failing?"),
        Turn(
            role="assistant",
            text="The cache key omits the lockfile hash. The CI owner is carol@example.com.",
        ),
        Turn(role="user", text="Fix it, please."),
        Turn(role="assistant", text="Fixed: the cache key now includes the lockfile hash."),
    ]

    assert "bob@example.com" in render_turns(legacy.turns)
    assert "carol@example.com" in render_turns(paginated.turns)
    for transcript in (legacy, paginated):
        rendered = render_turns(transcript.turns)
        for marker in DROPPED:
            assert marker not in rendered


def test_parse_codex_session_id_from_meta_else_filename(tmp_path: Path) -> None:
    day = tmp_path / "2026" / "10" / "02"
    turn = event({"type": "user_message", "message": "Hello?"})
    with_meta = write_jsonl(
        day / f"rollout-2026-10-02T08-00-00-{LEGACY_ID}.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "meta-id", "cwd": "/w"}},
            turn,
            {"type": "session_meta", "payload": {"id": "later-id", "cwd": "/elsewhere"}},
        ],
    )
    without_meta = write_jsonl(day / f"rollout-2026-10-02T09-00-00-{PAGINATED_ID}.jsonl", [turn])

    first = parse_codex(with_meta)
    second = parse_codex(without_meta)

    assert first is not None and second is not None
    assert (first.session_id, first.cwd) == ("meta-id", "/w")
    assert (second.session_id, second.cwd) == (PAGINATED_ID, None)


def test_parse_codex_keeps_a_rollout_without_user_turns(tmp_path: Path) -> None:
    """With nothing the user said the rollout is still a transcript: the connector decides
    what to do with it. Only a rollout with no record is None."""
    day = tmp_path / "2026" / "10" / "02"
    path = write_jsonl(
        day / f"rollout-2026-10-02T08-00-00-{LEGACY_ID}.jsonl",
        [
            {"type": "session_meta", "payload": {"id": LEGACY_ID, "cwd": "/w"}},
            event({"type": "user_message", "message": "   "}),
            event({"type": "agent_message", "message": "Nobody asked."}),
            "a bare string",
        ],
    )
    empty = write_jsonl(day / f"rollout-2026-10-02T09-00-00-{PAGINATED_ID}.jsonl", ["a string"])

    transcript = parse_codex(path)

    assert transcript is not None
    assert (transcript.session_id, transcript.cwd) == (LEGACY_ID, "/w")
    assert transcript.ended_at == datetime(2026, 10, 1, 9, tzinfo=UTC)
    assert transcript.turns == [Turn(role="assistant", text="Nobody asked.")]
    assert parse_codex(empty) is None


def test_discover_codex_skips_zst_when_zstandard_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    day = tmp_path / "2026" / "10" / "01"
    day.mkdir(parents=True)
    plain = day / LEGACY
    packed = day / f"rollout-2026-09-20T08-00-00-{PAGINATED_ID}.jsonl.zst"
    for path in (plain, packed, day / "notes.jsonl", tmp_path / "2026" / "10" / LEGACY):
        path.write_text("{}\n")

    monkeypatch.setitem(sys.modules, "zstandard", None)  # makes `import zstandard` fail
    assert list(discover_codex(tmp_path)) == [plain]

    install_zstandard(monkeypatch, _PassThrough)
    assert list(discover_codex(tmp_path)) == [packed, plain]

    assert list(discover_codex(tmp_path / "absent")) == []


def test_discover_codex_skips_symlinks(tmp_path: Path) -> None:
    day = tmp_path / "2026" / "10" / "01"
    day.mkdir(parents=True)
    real = day / LEGACY
    real.write_text("{}\n")
    (day / f"rollout-2026-10-01T10-00-00-{PAGINATED_ID}.jsonl").symlink_to(real)

    assert list(discover_codex(tmp_path)) == [real]


def test_parse_codex_reads_zst_through_zstandard(
    monkeypatch: pytest.MonkeyPatch, fixtures: Path, tmp_path: Path
) -> None:
    source = fixtures / "codex" / "2026" / "10" / "01" / LEGACY
    packed = tmp_path / f"{LEGACY}.zst"
    shutil.copyfile(source, packed)
    install_zstandard(monkeypatch, _PassThrough)

    transcript = parse_codex(packed)
    plain = parse_codex(source)

    assert transcript is not None and plain is not None
    assert transcript.session_id == LEGACY_ID
    assert transcript.turns == plain.turns


def test_parse_codex_reports_a_corrupt_zst_as_an_os_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    packed = tmp_path / f"{LEGACY}.zst"
    packed.write_bytes(b"\x28\xb5\x2f\xfd")
    install_zstandard(monkeypatch, _CorruptDecompressor)

    with pytest.raises(OSError):
        parse_codex(packed)
