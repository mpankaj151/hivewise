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
import os
import stat
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from hivewise_connectors.filewalk import FileStat, fetch_changed, file_times
from hivewise_core.connectors import Document, FetchResult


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
    longer exists or no longer matches the roots. A matched path that does not encode as strict
    UTF-8 (a Latin-1 name, listed with a lone surrogate) is skipped, since no cursor can hold it
    (ruling R9-3). The walk itself is ``filewalk.fetch_changed``.
    """

    name = "memory"

    def __init__(self, roots: Sequence[str]) -> None:
        self.roots = [os.path.expanduser(root) for root in roots]

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        def load(path: str, times: FileStat) -> Document:
            raw = Path(path).read_bytes()
            return Document(
                connector=self.name,
                link=f"file://{path}",
                kind="memory",
                text=strip_frontmatter(raw.decode("utf-8", errors="replace")),
                captured_at=times.mtime,
                metadata={"path": path},
            )

        return fetch_changed(*self._files(now), cursor, limit=limit, load=load)

    def _files(self, now: datetime) -> tuple[dict[str, FileStat], set[str]]:
        """Matched regular ``.md`` files by absolute path, and the matched paths stat failed on.

        A file's change time is the later of its mtime and ctime, or its ctime alone when
        its mtime is after ``now`` (ruling R46).
        """
        found: dict[str, FileStat] = {}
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
                    found[path] = file_times(info, now)
        return found, unstattable - found.keys()
