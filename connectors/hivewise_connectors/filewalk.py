"""Files served once per change, in order of change time and then path, with a retry list.

The connectors that read a folder or a glob of files (agent memory, meetings) share this walk.
Files are ordered by their change time, the later of mtime and ctime, never by mtime alone. A
rename, ``cp -p``, ``rsync -a``, a tar extraction or a restored backup keeps an old mtime but
stamps a new ctime, so a file that arrives that way is still served. A file whose mtime is
later than ``now``, as one from a machine whose clock runs ahead, is ordered by its ctime
alone, so it cannot pin the cursor in the future (ruling R46). ``Document.captured_at``
stays the real mtime.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from typing import NamedTuple

from pydantic import AwareDatetime, BaseModel, ConfigDict

from hivewise_core.connectors import Document, FetchResult


class _Cursor(BaseModel):
    """How far the harvest has got.

    ``mtime`` holds the newest harvested change time (the later of mtime and ctime, despite the
    key's name), and ``paths`` every harvested file at exactly that change time. ``retry`` names
    the files whose stat or read failed. They are tried again whatever their change time, and
    the JSON leaves the key out when the list is empty. Every path in ``paths`` and ``retry`` is
    a string already proven to encode as strict UTF-8: ``json.dumps`` would write a lone
    surrogate that this model then refuses, so a cursor holding one would fail every later
    fetch (ruling R9-2).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mtime: AwareDatetime
    paths: list[str]
    retry: list[str] = []


class FileStat(NamedTuple):
    changed: datetime  # what the cursor orders by: max(mtime, ctime), or ctime (R46)
    mtime: datetime  # what the document reports as captured_at


def file_times(info: os.stat_result, now: datetime) -> FileStat:
    """A file's change time, the later of its mtime and ctime, or its ctime alone when its
    mtime is after ``now`` (ruling R46), and its mtime."""
    mtime = datetime.fromtimestamp(info.st_mtime, UTC)
    ctime = datetime.fromtimestamp(info.st_ctime, UTC)
    # A future mtime (a fast clock elsewhere, an extracted archive) would pin the cursor in
    # the future and hide every later edit.
    return FileStat(changed=ctime if mtime > now else max(mtime, ctime), mtime=mtime)


def _utf8(path: str) -> bool:
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def fetch_changed(
    found: Mapping[str, FileStat],
    unstattable: Collection[str],
    cursor: str | None,
    *,
    limit: int,
    load: Callable[[str, FileStat], Document | None],
) -> FetchResult:
    """Serve each file of ``found`` once per change, in order of change time and then path.

    ``load(path, stat)`` gives the file's document, or None for a file that holds nothing to
    harvest. It raises ``FileNotFoundError`` for a file gone since the walk (skipped, nothing to
    retry) and any other ``OSError`` for one that could not be read: that file, and each of
    ``unstattable``, goes on the cursor's retry list. A retried file is ordered by its change
    time with the rest, so one the cursor has already passed comes first. A None is counted in
    ``ignored`` and passed as a served file is: it moves the cursor and leaves the retry list.
    ``retrying`` counts the files this fetch could not stat or read (final review I-2): each
    of ``unstattable`` and each ``load`` that raised another ``OSError``. Only documents count
    against ``limit``. A path that does not encode as strict UTF-8 is left out before anything
    else (ruling R9-2).
    """
    found = {path: stat for path, stat in found.items() if _utf8(path)}
    unstattable = {path for path in unstattable if _utf8(path)}
    after = _Cursor.model_validate_json(cursor) if cursor is not None else None
    seen = set(after.paths) if after is not None else set()
    retry = set(after.retry) if after is not None else set()

    def is_new(path: str) -> bool:
        changed = found[path].changed
        if after is None or changed > after.mtime:
            return True
        return changed == after.mtime and path not in seen

    candidates = sorted((found[p].changed, p) for p in found if p in retry or is_new(p))
    documents: list[Document] = []
    ignored = 0
    served_new: list[tuple[datetime, str]] = []
    next_retry = set(unstattable)
    retrying = len(unstattable)
    for i, (changed, path) in enumerate(candidates):
        if len(documents) >= limit:
            next_retry.update(p for _, p in candidates[i:] if p in retry)
            break
        try:
            document = load(path, found[path])
        except FileNotFoundError:
            continue  # removed since the walk: nothing left to retry
        except OSError:
            next_retry.add(path)
            retrying += 1
            continue
        if document is None:
            ignored += 1
        else:
            documents.append(document)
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
        return FetchResult(
            documents=documents, next_cursor=None, ignored=ignored, retrying=retrying
        )
    state: dict[str, object] = {
        "mtime": last.isoformat(timespec="microseconds"),
        "paths": sorted(at_last),
    }
    if next_retry:
        state["retry"] = sorted(next_retry)
    return FetchResult(
        documents=documents, next_cursor=json.dumps(state), ignored=ignored, retrying=retrying
    )
