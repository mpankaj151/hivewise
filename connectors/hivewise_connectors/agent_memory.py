"""Agent memory connector: markdown memory files such as ``~/.claude/projects/*/memory/*.md``."""

from __future__ import annotations

import glob
import json
import os
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict

from hivewise_core.connectors import Document, FetchResult


class _Cursor(BaseModel):
    """The newest harvested mtime and every harvested file at exactly that mtime."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mtime: AwareDatetime
    paths: list[str]


def strip_frontmatter(text: str) -> str:
    """Remove a leading block that opens with a ``---`` line and closes at the next one."""
    lines = text.split("\n")
    if lines[0].rstrip("\r") != "---":
        return text
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r") == "---":
            return "\n".join(lines[i + 1 :])
    return text


class AgentMemoryConnector:
    """Serves each memory file once per modification, oldest mtime first, then by path.

    Memory files are eligible as soon as they are written, so ``now`` is unused and ``waiting``
    is always 0. Only regular ``.md`` files are read; one that cannot be read is skipped.
    """

    name = "memory"

    def __init__(self, roots: Sequence[str]) -> None:
        self.roots = [os.path.expanduser(root) for root in roots]

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        after = _Cursor.model_validate_json(cursor) if cursor is not None else None
        seen = set(after.paths) if after is not None else set()
        eligible = sorted(
            (mtime, path)
            for path, mtime in self._files().items()
            if after is None or mtime > after.mtime or (mtime == after.mtime and path not in seen)
        )
        documents: list[Document] = []
        returned: list[tuple[datetime, str]] = []
        for mtime, path in eligible:
            if len(documents) >= limit:
                break
            text = _read(path)
            if text is None:
                continue
            documents.append(
                Document(
                    connector=self.name,
                    link=f"file://{path}",
                    kind="memory",
                    text=strip_frontmatter(text),
                    captured_at=mtime,
                    metadata={"path": path},
                )
            )
            returned.append((mtime, path))
        if not returned:
            return FetchResult(documents=[], next_cursor=cursor)
        last = returned[-1][0]
        at_last = {path for mtime, path in returned if mtime == last}
        if after is not None and after.mtime == last:
            at_last |= seen
        next_cursor = json.dumps(
            {"mtime": last.isoformat(timespec="microseconds"), "paths": sorted(at_last)}
        )
        return FetchResult(documents=documents, next_cursor=next_cursor)

    def _files(self) -> dict[str, datetime]:
        """Every regular ``.md`` file the roots match, by absolute path, with its mtime in UTC."""
        found: dict[str, datetime] = {}
        for root in self.roots:
            for match in glob.glob(root, recursive=True):
                if Path(match).suffix != ".md":
                    continue
                path = os.path.abspath(match)
                try:
                    info = os.stat(path)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    found[path] = datetime.fromtimestamp(info.st_mtime, UTC)
        return found


def _read(path: str) -> str | None:
    try:
        return Path(path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
