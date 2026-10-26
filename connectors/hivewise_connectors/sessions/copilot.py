"""GitHub Copilot CLI sessions: ``<state_dir>/<session-id>/events.jsonl``.

Adapted from session-browser's ``sources/copilot.py`` (MIT; see ``NOTICE``). A session is a
directory named after its id, and only its ``events.jsonl`` is a transcript: the
``workspace.yaml``, ``session.db``, ``checkpoints/`` and ``files/`` beside it hold metadata and
CLI state, never the conversation, and are not read. Each line of ``events.jsonl`` is one
event, ``{"type", "data": {...}, "id", "timestamp", "parentId"}``:

- ``session.start``: the session's working directory in ``data.context.cwd``;
- ``user.message``: what the user typed in ``data.content``. ``data.transformedContent`` is
  the same text wrapped in context the CLI injects, and is dropped. A message carrying
  ``data.parentAgentTaskId`` is a sub-agent's prompt, Copilot's sidechain, and is dropped.
  A message whose ``data.source`` is a non-empty string (``skill-<name>``) is a skill body
  the CLI injected, ``<skill-context name="...">``, and is dropped; a typed prompt carries no
  ``source``;
- ``assistant.message``: the reply's prose in ``data.content``. Its ``reasoningText`` and
  its ``toolRequests`` (with their arguments) are dropped. A message carrying
  ``data.parentToolCallId`` (and a top-level ``agentId``) is a sub-agent's reply, the other
  half of the sidechain, and is dropped.

Every other event (``session.model_change``, ``system.message``, tool execution, hooks) is
dropped.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from hivewise_connectors.sessions.transcript import (
    Transcript,
    Turn,
    file_mtime,
    iter_records,
    parse_timestamp,
)

_EVENTS = "events.jsonl"


def discover_copilot(state_dir: Path) -> Iterator[Path]:
    """Every session directory's ``events.jsonl``, in path order.

    Nothing else in a session directory is a transcript, and a directory without an
    ``events.jsonl`` (a session created but never used) yields nothing. A symlinked session
    directory or ``events.jsonl`` is skipped, so a linked session is not harvested twice. A
    missing ``state_dir`` yields nothing.
    """
    for path in sorted(state_dir.glob(f"*/{_EVENTS}")):
        if path.parent.is_symlink() or path.is_symlink():
            continue
        if path.is_file():
            yield path


def parse_copilot(path: Path) -> Transcript | None:
    """The session's user and assistant turns, possibly none; None when it holds no events.

    The session id is the directory's name, since every transcript is called
    ``events.jsonl``. ``cwd`` is the first one a ``session.start`` carries. ``started_at`` and
    ``ended_at`` are the first and last event timestamps, ``ended_at`` falling back to the
    file's mtime. A session made only of sub-agent prompts is a transcript with no user turn.
    A line that is not a JSON object with a string ``type`` is not an event and is skipped;
    an ``OSError`` while reading propagates.
    """
    cwd: str | None = None
    first: datetime | None = None
    last: datetime | None = None
    turns: list[Turn] = []
    has_events = False
    with path.open(encoding="utf-8", errors="replace") as lines:
        for record in iter_records(lines):
            kind = record.get("type")
            if not isinstance(kind, str):
                continue
            has_events = True
            stamp = parse_timestamp(record.get("timestamp"))
            if stamp is not None:
                first = stamp if first is None else first
                last = stamp
            raw = record.get("data")
            data: dict[str, Any] = raw if isinstance(raw, dict) else {}
            if kind == "session.start":
                cwd = cwd or _cwd(data)
                continue
            turn = _turn(kind, data)
            if turn is not None:
                turns.append(turn)
    if not has_events:
        return None
    return Transcript(
        cli="copilot",
        session_id=path.parent.name,
        path=str(path.absolute()),
        cwd=cwd,
        started_at=first,
        ended_at=last if last is not None else file_mtime(path),
        turns=turns,
    )


def _turn(kind: str, data: dict[str, Any]) -> Turn | None:
    if kind == "user.message":
        # A sub-agent's prompt or an injected skill body: the CLI wrote it, the user never
        # typed it.
        source = data.get("source")
        if data.get("parentAgentTaskId") is not None or (isinstance(source, str) and source):
            return None
        text = _text(data.get("content"))
        return Turn(role="user", text=text) if text else None
    if kind == "assistant.message":
        # A sub-agent's reply is sidechain. A reply that only requested tools has no prose,
        # and so is not a turn.
        if data.get("parentToolCallId") is not None:
            return None
        text = _text(data.get("content"))
        return Turn(role="assistant", text=text) if text else None
    return None


def _cwd(data: dict[str, Any]) -> str | None:
    """``data.context.cwd`` of a ``session.start``, or None when it is absent or empty."""
    context = data.get("context")
    value = context.get("cwd") if isinstance(context, dict) else None
    return value if isinstance(value, str) and value else None


def _text(value: object) -> str:
    """``value`` stripped when it is a string, else ""."""
    return value.strip() if isinstance(value, str) else ""
