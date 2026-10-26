"""Codex CLI rollouts: ``<sessions_dir>/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl``.

Adapted from session-browser's ``sources/codex.py`` (MIT; see ``NOTICE``). Each line is a JSON
record, usually an envelope ``{"timestamp", "type", "payload": {"type", ...}}``. Two dialects
carry the conversation and a rollout uses one or the other:

- legacy: ``payload.type`` ``user_message`` or ``agent_message``, text in ``payload.message``;
- paginated: ``payload.type`` ``item_completed``, whose ``item.type`` (any case) is
  ``UserMessage`` or ``AgentMessage``, text in the ``text`` chunks of ``item.content``.

Every other record (reasoning, tool calls and their output, the ``response_item`` copies of
messages, injected instructions) is dropped. Codex compresses old rollouts in place to
``.jsonl.zst``; those are read only when the optional ``zstandard`` package imports.
"""

from __future__ import annotations

import importlib
import io
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from hivewise_connectors.sessions.transcript import (
    Transcript,
    Turn,
    file_mtime,
    iter_records,
    parse_timestamp,
)

_PREFIX = "rollout-"
_JSONL = ".jsonl"
_ZST = ".zst"
# The "2026-10-01T09-00-00" stamp between the prefix and the session id.
_STAMP_LENGTH = 19
_Role = Literal["user", "assistant"]
_LEGACY_ROLES: dict[str, _Role] = {"user_message": "user", "agent_message": "assistant"}
_ITEM_ROLES: dict[str, _Role] = {"usermessage": "user", "agentmessage": "assistant"}


def discover_codex(sessions_dir: Path) -> Iterator[Path]:
    """Every rollout in a ``YYYY/MM/DD`` directory, in path order.

    ``.jsonl.zst`` rollouts are included only when ``zstandard`` imports. A symlink is
    skipped, so a linked rollout is not harvested twice. A missing ``sessions_dir`` yields
    nothing.
    """
    patterns = [f"*/*/*/{_PREFIX}*{_JSONL}"]
    if _zstandard() is not None:
        patterns.append(f"*/*/*/{_PREFIX}*{_JSONL}{_ZST}")
    found = sorted(path for pattern in patterns for path in sessions_dir.glob(pattern))
    yield from (path for path in found if not path.is_symlink() and path.is_file())


def parse_codex(path: Path) -> Transcript | None:
    """The rollout's user and assistant turns, possibly none; None when it holds no record.

    The session id and ``cwd`` come from the first ``session_meta`` record, the id falling
    back to the one in the filename. ``started_at`` and ``ended_at`` are the first and last
    timestamps, ``ended_at`` falling back to the file's mtime. Lines that do not parse are
    skipped; an ``OSError`` while reading propagates, and a ``.jsonl.zst`` that fails to
    decompress raises one.
    """
    session_id: str | None = None
    cwd: str | None = None
    first: datetime | None = None
    last: datetime | None = None
    turns: list[Turn] = []
    seen_meta = False
    has_records = False
    for record in iter_records(_lines(path)):
        has_records = True
        stamp = parse_timestamp(record.get("timestamp"))
        if stamp is not None:
            first = stamp if first is None else first
            last = stamp
        kind, payload = _payload(record)
        if kind == "session_meta":
            if not seen_meta:
                seen_meta = True
                session_id = _nonempty(payload.get("id"))
                cwd = _nonempty(payload.get("cwd"))
            continue
        turn = _turn(kind, payload)
        if turn is not None:
            turns.append(turn)
    if not has_records:
        return None
    return Transcript(
        cli="codex",
        session_id=session_id or _id_from_name(path),
        path=str(path.absolute()),
        cwd=cwd,
        started_at=first,
        ended_at=last if last is not None else file_mtime(path),
        turns=turns,
    )


def _zstandard() -> Any:
    """The ``zstandard`` module, or None when it does not import. Never a dependency."""
    try:
        return importlib.import_module("zstandard")
    except ImportError:
        return None


def _lines(path: Path) -> Iterator[str]:
    """The rollout's text lines. A ``.jsonl.zst`` needs ``zstandard`` to import."""
    if not path.name.endswith(_ZST):
        with path.open(encoding="utf-8", errors="replace") as lines:
            yield from lines
        return
    zstandard = importlib.import_module("zstandard")
    try:
        with path.open("rb") as raw, zstandard.ZstdDecompressor().stream_reader(raw) as reader:
            yield from io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
    except zstandard.ZstdError as error:
        # ZstdError is not an OSError; raising one keeps "cannot read this file" a single
        # exception type for callers.
        raise OSError("the rollout's zstd stream does not decompress") from error


def _payload(record: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(record type, the dict holding its fields): the payload's, else the record's own."""
    payload = record.get("payload")
    if isinstance(payload, dict):
        return str(payload.get("type") or record.get("type") or ""), payload
    return str(record.get("type") or ""), record


def _turn(kind: str, payload: dict[str, Any]) -> Turn | None:
    if kind in _LEGACY_ROLES:
        message = payload.get("message")
        text = message.strip() if isinstance(message, str) else ""
        return Turn(role=_LEGACY_ROLES[kind], text=text) if text else None
    if kind == "item_completed":
        item = payload.get("item")
        if not isinstance(item, dict):
            return None
        role = _ITEM_ROLES.get(str(item.get("type", "")).lower())
        text = _item_text(item)
        return Turn(role=role, text=text) if role and text else None
    return None


def _item_text(item: dict[str, Any]) -> str:
    """The ``text`` chunks of a paginated item, joined. Chunk types are compared in any case."""
    chunks = item.get("content")
    if not isinstance(chunks, list):
        return ""
    return "".join(
        chunk["text"]
        for chunk in chunks
        if isinstance(chunk, dict)
        and str(chunk.get("type", "")).lower() == "text"
        and isinstance(chunk.get("text"), str)
    ).strip()


def _id_from_name(path: Path) -> str:
    """The session id in ``rollout-<stamp>-<id>.jsonl[.zst]``; a reverted thread's ``_<n>``
    suffix is cut off. A name of another shape is returned without its extensions."""
    name = path.name.removesuffix(_ZST).removesuffix(_JSONL)
    core = name.removeprefix(_PREFIX)
    if len(core) > _STAMP_LENGTH + 1 and core[_STAMP_LENGTH] == "-":
        return core[_STAMP_LENGTH + 1 :].split("_", 1)[0] or name
    return name


def _nonempty(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
