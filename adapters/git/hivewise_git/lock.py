"""The git store's lock: `local/lock`, held with `fcntl.flock` (decision 11).

A writer holds it exclusive from before its first read to after its commit; a reader that must
load from disk holds it shared. Every git the store runs inherits its descriptor (`Git.hold`), so
a git a dead process left running still holds the lock until it exits: the flock belongs to the
open file description, not to the process.

A `StoreLock` is not thread-safe by itself: `GitStore` uses it only under its own lock.
"""

from __future__ import annotations

import errno
import fcntl
import os
import stat
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path
from typing import Literal

from hivewise_core.errors import StoreError
from hivewise_git import repos

LOCK = "local/lock"
LOCK_TIMEOUT = 30.0
LOCKED = "the git store is locked"
NOT_RAISED = "the git store's shared lock cannot be made exclusive"

_FILE_MODE = 0o600
_OPEN = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_POLL = 0.005  # seconds between two tries at a lock another holder has
# After it releases its exclusive lock, a lock waits this long before it tries to take it again,
# so a holder that writes in a loop leaves a waiter (which tries every `_POLL`) the gap
# (ruling T8-2): flock itself is not fair.
_YIELD = _POLL


def _open(path: Path, follow_parent: bool) -> int:
    """The lock file's descriptor: made 0600 (and durable, with its directory, synced with
    `durable(path.parent, follow=follow_parent)`) when missing, never through a link, and
    always a regular file of one name (a hard link is DAMAGED before its mode is touched).
    CANNOT_WRITE or DAMAGED, raised outside every handler, quoting nothing."""
    failed = damaged = False
    fd = -1
    try:
        try:
            fd = os.open(path, _OPEN | os.O_CREAT | os.O_EXCL, _FILE_MODE)
            made = True
        except FileExistsError:
            fd = os.open(path, _OPEN)
            made = False
        info = os.fstat(fd)
        # Ruling T5-1: a second name (a hard link) is refused before anything changes the file.
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            damaged = True
        else:
            os.fchmod(fd, _FILE_MODE)
            if made:
                repos.durable(fd)
                repos.durable(path.parent, follow=follow_parent)
    except OSError as exc:
        damaged = exc.errno == errno.ELOOP  # a link where the lock file belongs
        failed = not damaged
    if (failed or damaged) and fd >= 0:
        os.close(fd)
    if damaged:
        raise StoreError(repos.DAMAGED)
    if failed:
        raise StoreError(repos.CANNOT_WRITE)
    return fd


class StoreLock:
    """One descriptor of the lock file, on which `flock` is taken without blocking and tried
    again until a timeout (the lock's own, or the one `exclusive` is given; 0 means one try),
    then `StoreError(LOCKED)`. Inside its own `exclusive` block, `exclusive` and `shared` pass
    straight through; inside its own `shared` block, `shared` passes through and `exclusive` is
    a `StoreError`. Any other `OSError` from `flock`, taking or releasing (ENOLCK, say), is
    `StoreError(CANNOT_WRITE)`, raised outside every handler, quoting nothing.

    A release whose `LOCK_UN` fails may leave the flock held, so it closes the descriptor,
    which gives the flock up, and the lock is broken for good: every later `exclusive` or
    `shared` is `CANNOT_WRITE`, and `fileno` a `ValueError`.

    `follow_parent` lets the sync of a new lock file's directory follow a link there: only a
    remote's lock passes it, since a remote's root may be a link."""

    def __init__(
        self, path: Path, *, timeout: float = LOCK_TIMEOUT, follow_parent: bool = False
    ) -> None:
        self._timeout = timeout
        self._fd: int | None = _open(path, follow_parent)
        self._held: Literal["shared", "exclusive"] | None = None
        self._released = -_YIELD  # time.monotonic() when it last released its exclusive lock

    def fileno(self) -> int:
        """The descriptor `flock` is taken on."""
        if self._fd is None:
            raise ValueError("the lock is closed")
        return self._fd

    def _take(self, operation: int, timeout: float) -> None:
        fd = self._fd
        if fd is None:  # closed, or broken by a failed release
            raise StoreError(repos.CANNOT_WRITE)
        gap = self._released + _YIELD - time.monotonic()
        if gap > 0:
            time.sleep(gap)  # a waiter's turn (ruling T8-2)
        deadline = time.monotonic() + timeout
        failed = False
        while True:
            try:
                fcntl.flock(fd, operation | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                pass
            except OSError:
                failed = True
            if failed:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(_POLL, left))
        if failed:
            raise StoreError(repos.CANNOT_WRITE)
        raise StoreError(LOCKED)

    @contextmanager
    def _holding(
        self, kind: Literal["shared", "exclusive"], operation: int, timeout: float
    ) -> Iterator[None]:
        self._take(operation, timeout)
        self._held = kind
        try:
            yield
        except BaseException:
            self._release(kind)  # the block's own error is the one raised
            raise
        if not self._release(kind):
            raise StoreError(repos.CANNOT_WRITE)

    def _release(self, kind: Literal["shared", "exclusive"]) -> bool:
        """The flock released; False when `flock` failed to release it, and then the
        descriptor is closed, which gives the flock up, and the lock holds none from here on."""
        self._held = None
        released = True
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                released = False
        if not released:
            fd, self._fd = self._fd, None
            assert fd is not None
            with suppress(OSError):  # the descriptor is gone either way
                os.close(fd)
        if kind == "exclusive":
            self._released = time.monotonic()
        return released

    @contextmanager
    def _through(self) -> Iterator[None]:
        yield

    def shared(self) -> AbstractContextManager[None]:
        """The lock shared, for the block; a pass-through inside this lock's own block."""
        if self._held is not None:
            return self._through()
        return self._holding("shared", fcntl.LOCK_SH, self._timeout)

    def exclusive(self, *, timeout: float | None = None) -> AbstractContextManager[None]:
        """The lock exclusive, for the block; a pass-through inside this lock's own exclusive
        block, and a `StoreError` inside its own shared block (a flock is never converted)."""
        if self._held == "exclusive":
            return self._through()
        if self._held == "shared":
            raise StoreError(NOT_RAISED)
        wait = self._timeout if timeout is None else timeout
        return self._holding("exclusive", fcntl.LOCK_EX, wait)

    def close(self) -> None:
        """Close the descriptor, which releases any flock on it; a second call does nothing."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)
