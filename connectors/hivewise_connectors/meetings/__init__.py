"""The meetings connector: meeting notes and transcripts (.md, .vtt, .docx) as speaker segments.

A meetings source is one folder on the server, read with its subfolders, into which the team's
own tools export or sync their meeting files. The folder is never trusted:

- Only regular files under it are read, never a symbolic link. The walk is ``os.fwalk``, which
  descends only into the directory it listed; ``load`` reaches that directory again one
  component at a time with ``O_NOFOLLOW``, checks each descriptor's inode against the walk's,
  and opens the file ``O_NOFOLLOW | O_NONBLOCK``, so a path swapped for a link or a FIFO since
  the walk is never read.
- A file is read up to ``MAX_FILE_BYTES``; a hidden name, a name that is not strict UTF-8
  (ruling R9-1), or a suffix other than ``SUFFIXES`` is left out. A file with more than one
  link (``st_nlink``) is never read: a hard link can bring in a file from outside the folder
  (ruling T6-3, fail closed; a hard-linked export is skipped).
- The walk goes at most ``MAX_DEPTH`` directories below the folder (ruling T6-1): ``fwalk``
  holds one descriptor per ancestor, so a deeper chain would run the worker out of them and
  stop the source on every fetch. Each directory pruned there is counted and logged.
- One guard per file (ruling R9-2): whatever one file raises makes it ignored, counted and
  logged by a reason word or an exception type alone, never its path, name or text. A file
  that cannot be stat'ed, opened or read (an ``OSError``) is retried instead: counted in
  ``FetchResult.retrying`` and logged once per fetch, ``unreadable`` and how many, with no
  path (final review I-2). Only the
  folder itself failing stops the source. ``fwalk``'s ``onerror`` covers only its opens of
  subdirectories: its root open and any ``scandir`` failure raise, and are left to raise, since
  a partial walk could let the cursor pass files it never saw. A folder gone or replaced by a
  file between the check and the walk is ``ConnectorError("meetings:folder")``.
- No file name reaches a stored link: ``meeting_link`` holds a hash of the path.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import os
import stat
from datetime import datetime
from pathlib import Path, PurePosixPath

from hivewise_connectors.filewalk import FileStat, fetch_changed, file_times
from hivewise_connectors.meetings.parse import MeetingParseError, parse_meeting
from hivewise_core.config import SourceConfig
from hivewise_core.connectors import Document, FetchResult
from hivewise_core.errors import ConnectorError

__all__ = [
    "MAX_DEPTH",
    "MAX_FILE_BYTES",
    "SUFFIXES",
    "MeetingsConnector",
    "build_meetings",
    "meeting_link",
    "parse_meeting",
]

logger = logging.getLogger(__name__)

SUFFIXES = frozenset({".md", ".vtt", ".docx"})
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_DEPTH = 32  # directories below the folder (ruling T6-1)
_READ_CHUNK = 1024 * 1024
_FOLDER = "."  # the folder's own key among the walked directories

_Inode = tuple[int, int]  # (st_dev, st_ino)


def meeting_link(source: str, relative: str) -> str:
    """The stored link of the file at `relative` (its POSIX path under the folder): a hash of
    the path and its suffix, never its name."""
    digest = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:16]
    return f"meeting://{source}/{digest}{PurePosixPath(relative).suffix.lower()}"


def _utf8(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class _Ignored(Exception):
    """A file that holds nothing to harvest, and the one word that says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Walk:
    """One fetch's walk: each counted file's times and inode, each directory's inode, the
    files that could not be stat'ed, and how many files a backstop left out."""

    def __init__(self) -> None:
        self.found: dict[str, FileStat] = {}
        self.unstattable: set[str] = set()
        self.files: dict[str, _Inode] = {}
        self.directories: dict[str, _Inode] = {}
        self.ignored = 0


class MeetingsConnector:
    """Serves each meeting file in a folder once per change, in order of change time and then
    path, as a team document of speaker segments."""

    name = "meetings"

    def __init__(self, source: str, folder: str) -> None:
        self.source = source
        self.folder = os.path.realpath(folder)

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        try:
            os.close(os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY))
        except OSError:
            raise ConnectorError("meetings:folder") from None
        walk = self._walk(now)

        def load(relative: str, times: FileStat) -> Document | None:
            return self._load(relative, times, walk, now)

        result = fetch_changed(walk.found, walk.unstattable, cursor, limit=limit, load=load)
        if result.retrying:
            logger.warning(
                "meetings %s: %d files could not be read, unreadable", self.source, result.retrying
            )
        if not walk.ignored:
            return result
        return result.model_copy(update={"ignored": result.ignored + walk.ignored})

    def _ignored(self, reason: str) -> None:
        logger.warning("meetings %s: a file was ignored, %s", self.source, reason)

    def _walk(self, now: datetime) -> _Walk:
        """Every counted file under the folder, keyed by its POSIX path relative to it.

        A subdirectory ``fwalk`` cannot open is skipped (its ``onerror``). Its root open and its
        ``scandir`` raise: a root gone or no longer a directory (which ``fwalk`` answers with no
        entry at all) is the folder's own failure, and anything else propagates, so no partial
        walk moves the cursor.
        """
        walk = _Walk()
        entries = os.fwalk(self.folder, follow_symlinks=False)
        try:
            first = next(entries, None)
        except (FileNotFoundError, NotADirectoryError):
            raise ConnectorError("meetings:folder") from None
        if first is None:  # fwalk yields its root unless the root is no longer a directory
            raise ConnectorError("meetings:folder")
        for dirpath, dirnames, filenames, dirfd in itertools.chain([first], entries):
            directory = os.path.relpath(dirpath, self.folder)
            try:
                info = os.fstat(dirfd)
            except OSError:
                dirnames[:] = []
                continue
            walk.directories[directory] = (info.st_dev, info.st_ino)
            dirnames[:] = [name for name in dirnames if not name.startswith(".") and _utf8(name)]
            depth = 0 if directory == _FOLDER else directory.count("/") + 1
            if dirnames and depth + 1 > MAX_DEPTH:
                for _ in dirnames:
                    walk.ignored += 1
                    self._ignored("too_deep")
                dirnames[:] = []
            for name in filenames:
                try:
                    self._count(walk, directory, name, dirfd, now)
                except Exception as exc:  # the backstop: the file is left out, never opened
                    walk.ignored += 1
                    self._ignored(type(exc).__name__)
        return walk

    def _count(self, walk: _Walk, directory: str, name: str, dirfd: int, now: datetime) -> None:
        """Count one listed file when it is a regular meeting file."""
        if name.startswith((".", "~$")) or not _utf8(name):
            return
        if Path(name).suffix.lower() not in SUFFIXES:
            return
        relative = name if directory == _FOLDER else f"{directory}/{name}"
        try:
            info = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            return
        except OSError:
            walk.unstattable.add(relative)
            return
        if not stat.S_ISREG(info.st_mode):
            return
        times = file_times(info, now)
        walk.files[relative] = (info.st_dev, info.st_ino)
        walk.found[relative] = times

    def _load(self, relative: str, times: FileStat, walk: _Walk, now: datetime) -> Document | None:
        """The file's document, or None (logged) for one that holds nothing to harvest.

        ``FileNotFoundError`` drops a file no longer the one the walk listed; any other
        ``OSError`` keeps it for retry.
        """
        descriptors: list[int] = []
        try:
            directory = self._directory(relative, walk, descriptors)
            name = PurePosixPath(relative).name
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            descriptors.append(fd)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != walk.files.get(relative):
                raise FileNotFoundError(relative)
            if not stat.S_ISREG(info.st_mode):
                raise _Ignored("not_regular")
            if info.st_nlink != 1:  # a hard link can name a file from outside the folder
                raise _Ignored("linked")
            data = _read(fd, MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                raise _Ignored("too_large")
            try:
                segments = parse_meeting(relative, data)
            except MeetingParseError:
                raise _Ignored("MeetingParseError") from None
            if not segments:
                raise _Ignored("no_segments")
            return Document(
                connector=self.name,
                link=meeting_link(self.source, relative),
                kind="meeting",
                text="",
                segments=segments,
                captured_at=min(times.mtime, now),
                metadata={"file": relative},
            )
        except OSError:
            raise
        except _Ignored as ignored:
            self._ignored(ignored.reason)
            return None
        except Exception as exc:  # the backstop: DocumentTooLarge and anything no rule names
            self._ignored(type(exc).__name__)
            return None
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def _directory(self, relative: str, walk: _Walk, descriptors: list[int]) -> int:
        """A descriptor of the very directory the walk listed `relative` in, reached one
        component at a time from the folder; ``FileNotFoundError`` when any step fails or is not
        the directory the walk recorded."""
        try:
            fd = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            raise FileNotFoundError(relative) from None
        descriptors.append(fd)
        _same_directory(fd, walk.directories.get(_FOLDER), relative)
        parts = PurePosixPath(relative).parts[:-1]
        for depth, part in enumerate(parts, 1):
            try:
                fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptors[-1]
                )
            except OSError:  # a link there: ELOOP on Linux, ENOTDIR on macOS
                raise FileNotFoundError(relative) from None
            descriptors.append(fd)
            _same_directory(fd, walk.directories.get("/".join(parts[:depth])), relative)
        return descriptors[-1]


def _same_directory(fd: int, recorded: _Inode | None, relative: str) -> None:
    info = os.fstat(fd)
    if (info.st_dev, info.st_ino) != recorded:
        raise FileNotFoundError(relative)


def _read(fd: int, most: int) -> bytes:
    """At most `most` bytes from `fd`, whatever its size says, joined once (ruling RF4-1)."""
    chunks: list[bytes] = []
    left = most
    while left > 0:
        chunk = os.read(fd, min(left, _READ_CHUNK))
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def build_meetings(config: SourceConfig) -> MeetingsConnector:
    """A meetings connector for `config`, whose one option is an absolute `folder`."""
    folder = config.options.get("folder")
    if folder is None or not os.path.isabs(folder):
        raise ConnectorError("meetings:folder")
    if set(config.options) != {"folder"}:
        raise ConnectorError("meetings:option")
    return MeetingsConnector(config.name, folder)
