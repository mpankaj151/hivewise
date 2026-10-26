"""Agent memory connector: markdown memory files such as ``~/.claude/projects/*/memory/*.md``.

Files are ordered by their change time, the later of mtime and ctime, never by mtime alone. A
rename, ``cp -p``, ``rsync -a``, a tar extraction or a restored backup keeps an old mtime but
stamps a new ctime, so a file that arrives that way is still served. A file whose mtime is
later than ``now``, as one from a machine whose clock runs ahead, is ordered by its ctime
alone, so it cannot pin the cursor in the future (ruling R46). ``Document.captured_at``
stays the real mtime.
"""

from __future__ import annotations

import glob
import json
import os
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from pydantic import AwareDatetime, BaseModel, ConfigDict

from hivewise_core.connectors import Document, FetchResult


class _Cursor(BaseModel):
    """How far the harvest has got.

    ``mtime`` holds the newest harvested change time (the later of mtime and ctime, despite the
    key's name), and ``paths`` every harvested file at exactly that change time. ``retry`` names
    the files whose stat or read failed. They are tried again whatever their change time, and
    the JSON leaves the key out when the list is empty.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mtime: AwareDatetime
    paths: list[str]
    retry: list[str] = []


class _Stat(NamedTuple):
    changed: datetime  # what the cursor orders by: max(mtime, ctime), or ctime (R46)
    mtime: datetime  # what the document reports as captured_at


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
    """Serves each memory file once per change, in order of change time and then path.

    Memory files are eligible as soon as they are written, so ``waiting`` is always 0;
    ``now`` only tells a future mtime from a past one. Only regular ``.md`` files are read.
    A file whose stat or read fails goes on the cursor's retry list. A retried file is
    ordered by its change time with the rest, so one the cursor has already passed comes
    first. It counts against ``limit``. It leaves the list when it is served, or when it no
    longer exists or no longer matches the roots.
    """

    name = "memory"

    def __init__(self, roots: Sequence[str]) -> None:
        self.roots = [os.path.expanduser(root) for root in roots]

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        after = _Cursor.model_validate_json(cursor) if cursor is not None else None
        seen = set(after.paths) if after is not None else set()
        retry = set(after.retry) if after is not None else set()
        found, unstattable = self._files(now)

        def is_new(path: str) -> bool:
            changed = found[path].changed
            if after is None or changed > after.mtime:
                return True
            return changed == after.mtime and path not in seen

        candidates = sorted((found[p].changed, p) for p in found if p in retry or is_new(p))
        documents: list[Document] = []
        served_new: list[tuple[datetime, str]] = []
        next_retry = set(unstattable)
        for i, (changed, path) in enumerate(candidates):
            if len(documents) >= limit:
                next_retry.update(p for _, p in candidates[i:] if p in retry)
                break
            try:
                raw = Path(path).read_bytes()
            except FileNotFoundError:
                continue  # removed since the glob: nothing left to retry
            except OSError:
                next_retry.add(path)
                continue
            documents.append(
                Document(
                    connector=self.name,
                    link=f"file://{path}",
                    kind="memory",
                    text=strip_frontmatter(raw.decode("utf-8", errors="replace")),
                    captured_at=found[path].mtime,
                    metadata={"path": path},
                )
            )
            if is_new(path):
                served_new.append((changed, path))

        if served_new:
            last = served_new[-1][0]
            at_last = {path for changed, path in served_new if changed == last}
            if after is not None and after.mtime == last:
                at_last |= seen
        elif after is not None:
            last, at_last = after.mtime, seen
        else:
            # Nothing served yet: every file is still eligible, so a retry list adds nothing.
            return FetchResult(documents=documents, next_cursor=None)
        state: dict[str, object] = {
            "mtime": last.isoformat(timespec="microseconds"),
            "paths": sorted(at_last),
        }
        if next_retry:
            state["retry"] = sorted(next_retry)
        return FetchResult(documents=documents, next_cursor=json.dumps(state))

    def _files(self, now: datetime) -> tuple[dict[str, _Stat], set[str]]:
        """Matched regular ``.md`` files by absolute path, and the matched paths stat failed on.

        A file's change time is the later of its mtime and ctime, or its ctime alone when
        its mtime is after ``now`` (ruling R46).
        """
        found: dict[str, _Stat] = {}
        unstattable: set[str] = set()
        for root in self.roots:
            for match in glob.glob(root, recursive=True):
                if Path(match).suffix != ".md":
                    continue
                path = os.path.abspath(match)
                try:
                    info = os.stat(path)
                except FileNotFoundError:
                    continue  # removed since the glob, or a dangling link
                except OSError:
                    unstattable.add(path)
                    continue
                if stat.S_ISREG(info.st_mode):
                    mtime = datetime.fromtimestamp(info.st_mtime, UTC)
                    ctime = datetime.fromtimestamp(info.st_ctime, UTC)
                    # A future mtime (a fast clock elsewhere, an extracted archive) would
                    # pin the cursor in the future and hide every later edit.
                    found[path] = _Stat(
                        changed=ctime if mtime > now else max(mtime, ctime), mtime=mtime
                    )
        return found, unstattable - found.keys()
