"""The parsed shape of an AI session transcript, and the helpers the native parsers share.

A transcript keeps only what the user typed and the prose the assistant wrote back. Tool
calls, tool output, thinking and sidechains are dropped by the parsers, so nothing here ever
holds them.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from hivewise_core.portable.layout import converts_to_utc


class Turn(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: Literal["user", "assistant"]
    text: str


class Transcript(BaseModel):
    """One session file. ``ended_at`` is the last record's timestamp, else the file's mtime."""

    model_config = ConfigDict(frozen=True)

    cli: Literal["claude", "codex", "copilot", "opencode"]
    session_id: str
    path: str
    cwd: str | None
    started_at: AwareDatetime | None
    ended_at: AwareDatetime
    turns: list[Turn]


# "Agent:", not "Assistant:": the injection prescreen reads "Assistant: <verb>" as text that
# addresses an AI, so that label would flag almost every chunk of a transcript.
_LABELS = {"user": "User:", "assistant": "Agent:"}


def render_turns(turns: Sequence[Turn]) -> str:
    """Each turn as ``"<label> <stripped text>\\n\\n"``, in order; empty turns are left out."""
    return "".join(
        f"{_LABELS[turn.role]} {turn.text.strip()}\n\n" for turn in turns if turn.text.strip()
    )


def iter_records(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Each line that parses as a JSON object.

    Blank lines, non-JSON lines, JSON that is not an object, and a last line truncated by a
    session still being written are all skipped.
    """
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield record


def parse_timestamp(value: object) -> datetime | None:
    """An ISO 8601 timestamp, with ``Z`` or an offset; a naive one is read as UTC.

    Anything that is not a string or does not parse gives None, as does a time that overflows
    on conversion to UTC, which no store holds.
    """
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    moment = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return moment if converts_to_utc(moment) else None


def file_mtime(path: Path) -> datetime:
    """The file's mtime in UTC: ``ended_at`` for a transcript whose records carry no time."""
    return datetime.fromtimestamp(path.stat().st_mtime, UTC)
