"""Claude Code transcripts: ``<projects_dir>/<project>/<session-id>.jsonl``.

Adapted from session-browser's ``sources/claude.py`` (MIT; see ``NOTICE``). Each line of a
transcript is one JSON record. A user turn is a ``user`` record the human typed. An assistant
turn is the prose of one ``assistant`` record. Everything else, including tool results (user
records whose content is a list), thinking, tool calls and subagent sidechains, is dropped.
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

# Lines Claude Code wraps around a message that the human never typed: slash commands, local
# command output, ``!`` shell lines, injected reminders and background task notices. Matched
# after leading whitespace.
_MACHINERY = (
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<system-reminder>",
    "<task-notification>",
)
# The machinery tags whose content can run over several lines. A line opening one is dropped
# with every line up to and including the one that closes it, or to the end of the content
# when nothing does. Opened and closed on one line, only that line goes.
_BLOCKS = (
    "bash-stdout",
    "bash-stderr",
    "bash-input",
    "system-reminder",
    "task-notification",
    "local-command-stdout",
    "local-command-stderr",
    "command-name",
    "command-message",
    "command-args",
)
# A session that spawns subagents writes their sidechains under this directory.
_SUBAGENTS = "subagents"
# session-browser runs its own headless enrichment from a directory with this name.
_ENRICHMENT_CWD = "-enrichment-cwd"


def discover_claude(projects_dir: Path) -> Iterator[Path]:
    """Every session file directly inside a project directory, in path order.

    Nothing under a ``subagents`` directory and nothing in an ``-enrichment-cwd`` project is
    a session. A missing ``projects_dir`` yields nothing.
    """
    for path in sorted(projects_dir.glob("*/*.jsonl")):
        if _SUBAGENTS in path.relative_to(projects_dir).parts:
            continue
        if path.parent.name.endswith(_ENRICHMENT_CWD) or not path.is_file():
            continue
        yield path


def parse_claude(path: Path) -> Transcript | None:
    """The session's user and assistant turns, or None when the user typed nothing.

    ``cwd`` is the first one any record carries. ``started_at`` and ``ended_at`` are the
    first and last timestamps, ``ended_at`` falling back to the file's mtime. Lines that do
    not parse are skipped; an ``OSError`` while reading propagates.
    """
    cwd: str | None = None
    first: datetime | None = None
    last: datetime | None = None
    turns: list[Turn] = []
    with path.open(encoding="utf-8", errors="replace") as lines:
        for record in iter_records(lines):
            stamp = parse_timestamp(record.get("timestamp"))
            if stamp is not None:
                first = stamp if first is None else first
                last = stamp
            if cwd is None and isinstance(record.get("cwd"), str) and record["cwd"]:
                cwd = record["cwd"]
            turn = _turn(record)
            if turn is not None:
                turns.append(turn)
    if not any(turn.role == "user" for turn in turns):
        return None
    return Transcript(
        cli="claude",
        session_id=path.stem,
        path=str(path.absolute()),
        cwd=cwd,
        started_at=first,
        ended_at=last if last is not None else file_mtime(path),
        turns=turns,
    )


def _turn(record: dict[str, Any]) -> Turn | None:
    if record.get("isSidechain"):
        return None
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    kind = record.get("type")
    if kind == "user":
        text = _typed_text(record, content)
        return Turn(role="user", text=text) if text else None
    if kind == "assistant":
        text = _prose(content)
        return Turn(role="assistant", text=text) if text else None
    return None


def _typed_text(record: dict[str, Any], content: object) -> str:
    """What the human typed, or "" for a record that is not a typed prompt.

    An ``isMeta`` record is injected context, an ``isCompactSummary`` record is the model's
    summary of the conversation before a compaction, a ``promptSource`` other than ``typed``
    (it is absent in older transcripts) was written by the CLI, and list content is tool
    results.
    """
    if record.get("isMeta") or record.get("isCompactSummary"):
        return ""
    if record.get("promptSource") not in (None, "typed") or not isinstance(content, str):
        return ""
    return _strip_machinery(content)


def _strip_machinery(content: str) -> str:
    """``content`` without its machinery lines and blocks, stripped."""
    kept: list[str] = []
    closing: str | None = None  # the closing tag of the block being dropped
    for line in content.splitlines():
        if closing is not None:
            if closing in line:
                closing = None
            continue
        opening = line.lstrip()
        if not opening.startswith(_MACHINERY):
            kept.append(line)
            continue
        for tag in _BLOCKS:
            if opening.startswith(f"<{tag}>") and f"</{tag}>" not in opening:
                closing = f"</{tag}>"
                break
    return "\n".join(kept).strip()


def _prose(content: object) -> str:
    """The ``text`` blocks of an assistant message, joined by newlines.

    ``thinking``, ``tool_use``, ``tool_result`` and any other block type are dropped.
    """
    if not isinstance(content, list):
        return ""
    texts = [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block["text"]
    ]
    return "\n".join(texts).strip()
