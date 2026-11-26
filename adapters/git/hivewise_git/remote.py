"""The git store's remote: a directory of bare repositories that mirrors the store's tree
(decision 23), reached only by a path (U2-4).

`<remote>/root` is the root's repository and `<remote>/scopes/<kind>/<n>` each scope's, beside
`lock`, `push.json`, `check` and `id`; any other entry at the top is ignored. Every repository
is reached through the walk: `<remote>` is a directory (it may be a link, so a share mounted
through one works), and every directory below it, down to the repository's, is a real
directory (no link), whose contents `BARE_RULES` allow (ruling M5b2-R10-1). The walk runs before
an operation's first git call in that repository, and a refusal is
`StoreError(REMOTE_DAMAGED)`, with no git run.

Every read and write of the remote runs inside `held()`: an exclusive flock on `<remote>/lock`,
opened afresh for each block, so a remote renamed, unmounted or relinked is found at the next
block. Every git the remote's runner starts inherits the lock's descriptor (`Git.hold`).
"""

from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from pathlib import Path

from hivewise_core.errors import StoreError
from hivewise_git import lock, repos
from hivewise_git.git import Git

REMOTE_UNREACHABLE = "the git store's remote cannot be reached"
REMOTE_LOCKED = "the git store's remote is locked"
REMOTE_LOCK_TIMEOUT = 30.0  # decision 36; read at each held()
ROOT, LOCK, PUSH, CHECK, ID = "root", "lock", "push.json", "check", "id"

_OID = re.compile(r"[0-9a-f]{40}")
_TIP = re.compile(rb"[0-9a-f]{40}\n")


def _remote_reading[T](action: Callable[[], T]) -> T:
    """`action()`; StoreError(REMOTE_DAMAGED), raised outside every handler, for an `OSError`,
    a refusal or a text that does not decode or parse. A `GitError` passes through."""
    with suppress(OSError, ValueError, RecursionError, repos._Damaged):
        return action()
    raise StoreError(repos.REMOTE_DAMAGED)


def _object_id(value: str) -> str:
    if not _OID.fullmatch(value):
        raise ValueError("not an object id")
    return value


class RemoteSet:
    """The remote's bare repositories under `root`, run by the remote's own `git`."""

    def __init__(self, root: Path, git: Git, *, lock_timeout: float | None = None) -> None:
        self.root = Path(os.path.abspath(root))
        self.git = git
        self._lock_timeout = lock_timeout  # None: REMOTE_LOCK_TIMEOUT, read at each held()
        self._lock: lock.StoreLock | None = None
        self._released: float | None = None  # time.monotonic() at its last release

    # --- the lock ------------------------------------------------------------------------

    def reachable(self) -> bool:
        """Whether the root is a directory (a link to one is)."""
        try:
            return stat.S_ISDIR(os.stat(self.root).st_mode)
        except OSError:
            return False

    def lock_fd(self) -> int | None:
        """The lock's descriptor inside `held()`, else None."""
        return None if self._lock is None else self._lock.fileno()

    def held(self) -> AbstractContextManager[None]:
        """The remote's lock, exclusive, for the block; a pass-through inside its own block.

        At its outermost entry the root must be a directory, else REMOTE_UNREACHABLE; then the
        lock file is opened afresh (a link there is REMOTE_DAMAGED, ruling PF-11; any other
        failure to open it REMOTE_UNREACHABLE) and its flock taken, waiting up to the timeout
        (REMOTE_LOCKED after it; a flock the mount cannot take, ENOLCK, REMOTE_UNREACHABLE).
        Inside the block `git.hold` is the lock's descriptor. On exit the lock is closed and
        `git.hold` cleared; a release that fails at a clean exit is StoreError(CANNOT_WRITE).
        After a release, the next outermost take waits out `lock._YIELD` (ruling T8-2)."""
        if self._lock is not None:
            return nullcontext()
        return self._holding()

    @contextmanager
    def _holding(self) -> Iterator[None]:
        if not self.reachable():
            raise StoreError(REMOTE_UNREACHABLE)
        if self._released is not None:
            gap = self._released + lock._YIELD - time.monotonic()
            if gap > 0:
                time.sleep(gap)  # a waiter's turn (ruling T8-2)
        timeout = REMOTE_LOCK_TIMEOUT if self._lock_timeout is None else self._lock_timeout
        opened = self._open_lock()
        block = self._take(opened, timeout)
        self._lock = opened
        self.git.hold = opened.fileno()
        try:
            try:
                yield
            except BaseException as error:
                block.__exit__(type(error), error, error.__traceback__)
                raise
            block.__exit__(None, None, None)  # StoreError(CANNOT_WRITE) when it fails
        finally:
            self._lock = None
            self.git.hold = None
            opened.close()
            self._released = time.monotonic()

    def _open_lock(self) -> lock.StoreLock:
        """A new `StoreLock` on `<root>/lock`, which must be a regular file of one name."""
        phrase: str | None = None
        opened: lock.StoreLock | None = None
        try:
            opened = lock.StoreLock(self.root / LOCK, follow_parent=True)
        except StoreError as error:
            phrase = repos.REMOTE_DAMAGED if str(error) == repos.DAMAGED else REMOTE_UNREACHABLE
        if opened is not None:
            try:
                if os.fstat(opened.fileno()).st_nlink != 1:  # a hard link (ruling PF-11)
                    phrase = repos.REMOTE_DAMAGED
            except OSError:
                phrase = REMOTE_UNREACHABLE
            if phrase is not None:
                opened.close()
        if phrase is not None:
            raise StoreError(phrase)
        assert opened is not None
        return opened

    def _take(self, opened: lock.StoreLock, timeout: float) -> AbstractContextManager[None]:
        """The lock's exclusive block, entered; the lock closed when it cannot be."""
        block = opened.exclusive(timeout=timeout)
        phrase: str | None = None
        try:
            block.__enter__()
        except StoreError as error:
            phrase = REMOTE_LOCKED if str(error) == lock.LOCKED else REMOTE_UNREACHABLE
        except BaseException:
            opened.close()
            raise
        if phrase is not None:
            opened.close()
            raise StoreError(phrase)
        return block

    # --- the walk ------------------------------------------------------------------------

    def directory(self, repo: str) -> Path:
        """The directory of a repository named as `repo_of` names it: "" is `<root>/root`,
        `scopes/<kind>/<n>` is `<root>/scopes/<kind>/<n>`. ValueError for any other name."""
        if repo == "":
            return self.root / ROOT
        if not repos._is_scope(repo):
            raise ValueError("not a repository of the store")
        return self.root / repo

    def _walk(self, repo: str) -> Path | None:
        """The repository's directory after the walk; None when a directory on the way to it
        (or it) is missing. StoreError(REMOTE_DAMAGED) for a refusal; no git call."""
        directory = self.directory(repo)
        return _remote_reading(lambda: self._walked(directory))

    def _walked(self, directory: Path) -> Path | None:
        if not stat.S_ISDIR(os.stat(self.root).st_mode):
            raise repos._Damaged
        segment = self.root
        for part in directory.relative_to(self.root).parts:
            if not repos._SEGMENT.fullmatch(part):
                raise repos._Damaged
            segment = segment / part
            mode = repos._mode(segment)
            if mode is None:
                return None
            if not stat.S_ISDIR(mode):
                raise repos._Damaged
        repos.allowed(directory, repos.BARE_RULES)
        return directory

    def _found(self, repo: str) -> Path:
        """The walked directory of a repository that must be there."""
        directory = self._walk(repo)
        if directory is None:
            raise StoreError(repos.REMOTE_DAMAGED)
        return directory

    def repositories(self) -> list[str]:
        """ "" when `<root>/root` exists, then each `scopes/<kind>/<n>`, sorted; every one
        walked. StoreError(REMOTE_DAMAGED) for a refusal anywhere on the way."""
        return _remote_reading(self._all)

    def _all(self) -> list[str]:
        found = [""] if self._walked(self.directory("")) is not None else []
        scopes = self.root / "scopes"
        mode = repos._mode(scopes)
        if mode is None:
            return found
        if not stat.S_ISDIR(mode):
            raise repos._Damaged
        for kind in sorted(os.listdir(scopes)):
            if not (repos._SEGMENT.fullmatch(kind) and repos._is_dir(scopes / kind)):
                raise repos._Damaged
            for name in sorted(os.listdir(scopes / kind)):
                repo = f"scopes/{kind}/{name}"
                if not (repos._SEGMENT.fullmatch(name) and self._walked(self.directory(repo))):
                    raise repos._Damaged
                found.append(repo)
        return found

    # --- reads ---------------------------------------------------------------------------

    def tip(self, repo: str) -> str | None:
        """The repository's `main`; None with no directory, or an unborn `main`."""
        directory = self._walk(repo)
        if directory is None:
            return None
        done = self.git.run(
            directory, "rev-parse", "-q", "--verify", repos.MAIN, ok=(0, 1), bare=True
        )
        if done.returncode == 1:
            return None
        if not _TIP.fullmatch(done.stdout):
            raise StoreError(repos.REMOTE_DAMAGED)
        return done.stdout.decode("ascii")[:-1]

    def pins(self, commit: str) -> dict[str, str]:
        """The git links of the root's `commit`: `scopes/<kind>/<n>` -> the commit it pins."""
        _object_id(commit)
        directory = self._found("")
        return _remote_reading(lambda: repos.tree_of(self.git, directory, "", commit, bare=True)[1])

    def descends(self, repo: str, old: str, new: str) -> bool:
        """Whether `old` is `new` or an ancestor of it in the repository: `merge-base
        --is-ancestor`, where a commit the repository lacks (exit 128) is no ancestor; False
        with no directory."""
        _object_id(old)
        _object_id(new)
        directory = self._walk(repo)
        if directory is None:
            return False
        done = self.git.run(
            directory, "merge-base", "--is-ancestor", old, new, ok=(0, 1, 128), bare=True
        )
        return done.returncode == 0

    def tree_ids(self, repo: str, commit: str) -> dict[str, str]:
        """The files of `commit`'s tree by tree path, each its blob id (the root's git links
        left out)."""
        _object_id(commit)
        directory = self._found(repo)
        return _remote_reading(
            lambda: repos.tree_of(self.git, directory, repo, commit, bare=True)[0]
        )

    def texts(self, repo: str, oids: Sequence[str]) -> dict[str, str]:
        """The text of each blob, by its id."""
        for oid in oids:
            _object_id(oid)
        directory = self._found(repo)
        if not oids:
            return {}
        return _remote_reading(lambda: repos.blobs_of(self.git, directory, oids, bare=True))
