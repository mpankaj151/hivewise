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

A push (`receive`) moves the remote only by `git fetch` and `git update-ref` run in its own bare
repositories. It is journalled in `<remote>/push.json`, durable before its first git call that
writes in the remote. It fetches each repository's new commit into `refs/hivewise/staged/<new>`,
then moves the root's `main` by a compare-and-swap with the push's base: that is the commit
point (U2-1), and only after it does any scope's `main` move. A push whose commit does not
descend from the remote's old one is pruned there: every ref but `main` deleted, the reflogs
expired, `gc --prune=now`. `settle()` finishes a journal whose root moved and undoes any other,
so no clone reads half of a push.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from hivewise_core.errors import StoreError
from hivewise_core.portable import layout
from hivewise_git import lock, repos
from hivewise_git.git import REMOTE_STAGED, ZERO, Git, GitError

REMOTE_UNREACHABLE = "the git store's remote cannot be reached"
REMOTE_LOCKED = "the git store's remote is locked"
MOVED = "the git store's remote moved"
REMOTE_LOCK_TIMEOUT = 30.0  # decision 36; read at each held()
ROOT, LOCK, PUSH, CHECK, ID = "root", "lock", "push.json", "check", "id"
CHECK_TEXT = b"hivewise-remote-v1\n"  # decision 27: what `<remote>/check` is the HMAC of

_OID = re.compile(r"[0-9a-f]{40}")
_TIP = re.compile(rb"[0-9a-f]{40}\n")
_CHECK = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{32}")
_CHECK_FILE = re.compile(rb"[0-9a-f]{64}\n")
_ID_FILE = re.compile(rb"[0-9a-f]{32}\n")
_JOURNAL_KEYS = frozenset({"root", "base", "check", "id", "repos"})
_ENTRY_KEYS = frozenset({"old", "new", "made", "rewrite"})
# fmt: off
_INIT = (
    "init", "-q", "--bare", "--template=", "--ref-format=files", "--initial-branch=main",
    "--object-format=sha1",
)
_EXPIRE = ("reflog", "expire", "--expire=all", "--expire-unreachable=all", "--all")
# fmt: on

Settled = Literal["moved", "undone"]


class Moved(StoreError):
    """The remote's root is not at the push's base: nothing moved (`MOVED`)."""


@dataclass(frozen=True)
class Push:
    """What one push lands at the remote."""

    root: str  # the local root's main
    base: str | None  # the remote root's main this push expects; None for an empty remote
    tips: Mapping[str, str]  # every local repository's main: "" and each scope
    check: str  # the secret check to stand at the remote
    id: str  # the identity the caller has bound (Task 8's bind), 32 hex


def secret_check(secret: str) -> str:
    """HMAC-SHA256 of `CHECK_TEXT` under the KB secret, as 64 hex digits (decision 27)."""
    return hmac.new(secret.encode(), CHECK_TEXT, hashlib.sha256).hexdigest()


def same_check(a: str, b: str) -> bool:
    """Whether two checks are equal, compared in constant time through the `hmac` module
    (ruling M5b2b-R0-2). Every comparison of checks is this one, so none shows a value."""
    return hmac.compare_digest(a.encode("ascii"), b.encode("ascii"))


@dataclass(frozen=True)
class _Entry:
    """A repository a push moves: its `main` before (None when missing or unborn) and after,
    whether the push made its directory, and whether `new` does not descend from `old`."""

    old: str | None
    new: str
    made: bool
    rewrite: bool


@dataclass(frozen=True)
class _Journal:
    """`push.json`: the root's `main` after and before, the check and identity to stand at the
    remote, and every repository the push moves."""

    root: str
    base: str | None
    check: str
    id: str
    entries: Mapping[str, _Entry]


def _encode(journal: _Journal) -> bytes:
    listed = {
        repo: {"old": entry.old, "new": entry.new, "made": entry.made, "rewrite": entry.rewrite}
        for repo, entry in journal.entries.items()
    }
    shaped = {
        "root": journal.root,
        "base": journal.base,
        "check": journal.check,
        "id": journal.id,
        "repos": listed,
    }
    return json.dumps(shaped, sort_keys=True).encode("ascii")


def _commit_id(value: object) -> str:
    if isinstance(value, str) and _OID.fullmatch(value):
        return value
    raise repos._Damaged


def _parse(data: bytes) -> _Journal:
    """`push.json`, parsed as M5b-2a parses its journal: every key required and no other, each
    commit id 40 hex (`base` and an `old` may be null), `id` 32 hex, `check` 64 hex, each
    repository "" or `scopes/<kind>/<n>`, and the root's entry naming the journal's `root` and
    `base`. `_Damaged` (or a ValueError) for anything else."""
    loaded = json.loads(data)
    if not isinstance(loaded, dict) or set(loaded) != _JOURNAL_KEYS:
        raise repos._Damaged
    root, base = _commit_id(loaded["root"]), repos._oid_or_none(loaded["base"])
    check, ident, listed = loaded["check"], loaded["id"], loaded["repos"]
    if not (isinstance(check, str) and _CHECK.fullmatch(check)):
        raise repos._Damaged
    if not (isinstance(ident, str) and _ID.fullmatch(ident)) or not isinstance(listed, dict):
        raise repos._Damaged
    entries: dict[str, _Entry] = {}
    for repo, value in listed.items():
        if not (repo == "" or repos._is_scope(repo)):
            raise repos._Damaged
        if not isinstance(value, dict) or set(value) != _ENTRY_KEYS:
            raise repos._Damaged
        made, rewrite = value["made"], value["rewrite"]
        if not (isinstance(made, bool) and isinstance(rewrite, bool)):
            raise repos._Damaged
        old, new = repos._oid_or_none(value["old"]), _commit_id(value["new"])
        entries[repo] = _Entry(old, new, made, rewrite)
    top = entries.get("")
    if top is None or top.new != root or top.old != base:
        raise repos._Damaged
    return _Journal(root, base, check, ident, entries)


def _checked(push: Push) -> None:
    """ValueError, before anything is read or written, for a push that is not well formed."""
    shaped = _OID.fullmatch(push.root) and (push.base is None or _OID.fullmatch(push.base))
    if not (shaped and _CHECK.fullmatch(push.check) and _ID.fullmatch(push.id)):
        raise ValueError("not a push")
    for repo, tip in push.tips.items():
        if not ((repo == "" or repos._is_scope(repo)) and _OID.fullmatch(tip)):
            raise ValueError("not a push")


def _move(new: str, old: str | None) -> bytes:
    """One repository's `update-ref --stdin` transaction: `main` from `old` (ZERO for none) to
    `new`, and the staging ref the push's fetch wrote deleted."""
    return (
        f"start\nupdate {repos.MAIN} {new} {old or ZERO}\noption no-deref\n"
        f"delete {REMOTE_STAGED}{new}\nprepare\ncommit\n"
    ).encode()


def _remote_writing[T](action: Callable[..., T], *args: object) -> T:
    """`action(*args)`; StoreError(CANNOT_WRITE), raised outside every handler, for an
    `OSError` (which quotes a path)."""
    with suppress(OSError):
        return action(*args)
    raise StoreError(repos.CANNOT_WRITE)


def _remote_reading[T](action: Callable[..., T], *args: object) -> T:
    """`action(*args)`; StoreError(REMOTE_DAMAGED), raised outside every handler, for an
    `OSError`, a refusal or a text that does not decode or parse. A `GitError` passes
    through."""
    with suppress(OSError, ValueError, RecursionError, repos._Damaged):
        return action(*args)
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
        """Whether the root is a directory (a link to one is). False, too, for a path the
        system refuses outright (a NUL in it, which `os.stat` raises as ValueError)."""
        try:
            return stat.S_ISDIR(os.stat(self.root).st_mode)
        except (OSError, ValueError):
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
        """A new `StoreLock` on `<root>/lock`, which `StoreLock` requires to be a regular file
        of one name: a link there (symbolic or hard) is REMOTE_DAMAGED (ruling PF-11)."""
        phrase: str | None = None
        opened: lock.StoreLock | None = None
        try:
            opened = lock.StoreLock(self.root / LOCK, follow_parent=True)
        except StoreError as error:
            phrase = repos.REMOTE_DAMAGED if str(error) == repos.DAMAGED else REMOTE_UNREACHABLE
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

    # --- the check and the identity ------------------------------------------------------

    def check(self) -> str | None:
        """`<root>/check`, 64 hex digits; None when there is none. StoreError(REMOTE_DAMAGED)
        for anything else there (a link, other bytes, another length)."""
        return _remote_reading(self._value, CHECK, _CHECK_FILE)

    def identity(self) -> str | None:
        """`<root>/id`, 32 hex digits; else the `id` of an unsettled `push.json`, parsed as
        `settle()` parses it; None when there is neither. StoreError(REMOTE_DAMAGED) for either
        file when it does not parse."""
        found = _remote_reading(self._value, ID, _ID_FILE)
        if found is not None:
            return found
        journal = self._journal()
        return None if journal is None else journal.id

    def _value(self, name: str, form: re.Pattern[bytes]) -> str | None:
        """A one-line file at the top of the remote, which must match `form`; None when it is
        missing. Opened without following a link."""
        try:
            data = repos._read_file(self.root / name, repos._SMALL)
        except FileNotFoundError:
            return None
        if not form.fullmatch(data):
            raise repos._Damaged
        return data.decode("ascii")[:-1]

    def _journal(self) -> _Journal | None:
        """The push journal; None when there is none. StoreError(REMOTE_DAMAGED) for one that
        does not parse."""
        return _remote_reading(self._load_journal)

    def _load_journal(self) -> _Journal | None:
        try:
            data = repos._read_file(self.root / PUSH, layout.MAX_FILE_BYTES)
        except FileNotFoundError:
            return None
        return _parse(data)

    # --- files ---------------------------------------------------------------------------

    def _sync_dir(self, directory: Path) -> None:
        """`directory` durable: `<root>` through a link (it may be one), any other without."""
        repos.durable(directory, follow=directory == self.root)

    def _put(self, name: str, data: bytes) -> None:
        """`<root>/<name>` written: a temporary beside it (0600, durable), renamed in, then
        `<root>` durable."""
        temporary = self.root / f"{name}.tmp-{secrets.token_hex(4)}"
        repos._write_new(temporary, data)
        os.replace(temporary, self.root / name)
        self._sync_dir(self.root)

    def _remove_journal(self) -> None:
        """P10: `push.json` removed, then `<root>` durable."""
        if repos._mode(self.root / PUSH) is not None:
            os.unlink(self.root / PUSH)
        self._sync_dir(self.root)

    def _make(self, directory: Path) -> None:
        """P4 for a repository the push makes: its directory and each missing parent made 0700
        (an existing one must be a real directory), `init --bare`, then its `HEAD`, its
        `config`, and each directory made with its parent, durable."""
        made: list[Path] = []
        segment = self.root
        for part in directory.relative_to(self.root).parts:
            segment = segment / part
            mode = repos._mode(segment)
            if mode is None:
                os.mkdir(segment, 0o700)
                os.chmod(segment, 0o700)
                made.append(segment)
            elif not stat.S_ISDIR(mode):
                raise StoreError(repos.REMOTE_DAMAGED)
        self.git.run(directory, *_INIT, bare=True)
        repos.durable(directory / "HEAD")
        repos.durable(directory / "config")
        for path in reversed(made):
            self._sync_dir(path)
            self._sync_dir(path.parent)

    def _remove_made(self, repo: str) -> None:
        """The undo of a repository the push made, as M5b-2a's `_remove_made` removes one, with
        no walk and no allowlist check (an `init --bare` cut short leaves part of one): each
        segment below `<root>` `lstat`-checked as a real directory (nothing is removed past one
        that is not), the directory removed whole, then each parent this leaves empty, each
        change synced. Nothing is followed through a link."""
        directory = self.directory(repo)
        segment = self.root
        for part in directory.relative_to(self.root).parts:
            segment = segment / part
            if not repos._is_dir(segment):
                return
        shutil.rmtree(directory)
        parent = directory.parent
        self._sync_dir(parent)
        while parent != self.root and not os.listdir(parent):
            os.rmdir(parent)
            parent = parent.parent
            self._sync_dir(parent)

    # --- the push ------------------------------------------------------------------------

    def settle(self) -> bool:
        """Finish or undo the push `push.json` names (the caller holds `held()`); whether there
        was one. The root has moved when its directory passes the walk and its `main` is the
        journal's `root` (a root the push made that fails the walk has not; one it did not make
        is REMOTE_DAMAGED): then every listed repository is walked and its leftovers cleared,
        and P7 to P10 run again. Otherwise the push is undone: each repository it made removed
        (`_remove_made`), and in every other it lists, walked, the leftovers, every staging ref
        and every unreachable object removed; then P10. An `Exception` leaves the journal."""
        return self._settle() is not None

    def _settle(self) -> Settled | None:
        journal = self._journal()
        if journal is None:
            return None
        if self._moved(journal):
            _remote_writing(self._forward, journal, True)
            return "moved"
        _remote_writing(self._undo, journal)
        return "undone"

    def _moved(self, journal: _Journal) -> bool:
        """Whether the journal's root has moved: its directory passes the walk and its `main` is
        the journal's `root`."""
        made = journal.entries[""].made
        directory: Path | None = None
        failed = False
        try:
            directory = self._walk("")
        except StoreError:
            failed = True
        if failed or directory is None:
            if made:
                return False
            raise StoreError(repos.REMOTE_DAMAGED)
        return self.tip("") == journal.root

    def receive(self, local: repos.RepoSet, push: Push) -> bool:
        """Land `push` from the store `local` (the caller holds `held()` and the store's lock);
        whether anything moved.

        P0 `settle()`; P1 Moved unless the root's `main` is `push.base`; P2 the entries, each
        repository of `push.tips` whose tip differs (False with none; StoreError(DAMAGED),
        nothing written, unless the root pins the scope tips `push.tips` names); P3 the
        journal, durable; P4 each entry fetched into `refs/hivewise/staged/<new>`, every scope
        first, a missing repository made; P5 each entry durable; P6 the root's `main` moved by
        a compare-and-swap with `push.base` (the commit point); P7 every scope's `main`; P8
        each rewrite pruned; P9 the check and the identity; P10 the journal removed; P11 each
        entry holding over `PACK_LIMIT` packs repacked, a failure ignored (ruling FW-3).

        An `Exception` in P3 to P6 is followed by `settle()`'s test: a root that moved is rolled
        forward and the push stands (True); otherwise it is undone and the error raised, a
        `GitError` of P6's own transaction as Moved. An `Exception` in P7 to P10 leaves the
        journal and is raised: the push stands. A `BaseException` leaves the journal."""
        _checked(push)
        self.settle()  # P0
        if self.tip("") != push.base:  # P1: the only read of the root's tip before P6
            raise Moved(MOVED)
        entries = self._entries(local, push)  # P2
        if not entries:
            return False
        scopes = {repo: tip for repo, tip in push.tips.items() if repo}
        if push.tips.get("") != push.root or local.pins(push.root) != scopes:
            raise StoreError(repos.DAMAGED)
        if "" not in entries:  # a scope off its pin under a root at the push's own root
            raise StoreError(repos.REMOTE_DAMAGED)
        journal = _Journal(push.root, push.base, push.check, self.identity() or push.id, entries)
        error: Exception | None = None
        committing = False
        try:
            self._put(PUSH, _encode(journal))  # P3
            self._stage(local, journal)  # P4 and P5
            committing = True  # P6: the commit point, from the root entry's `old` (push.base)
            top = entries[""]
            move = _move(top.new, top.old)
            self.git.run(self.directory(""), "update-ref", "--stdin", stdin=move, bare=True)
        except Exception as caught:
            error = caught
        if error is not None:
            if self._settle() != "moved":
                if committing and isinstance(error, GitError):
                    raise Moved(MOVED)
                raise repos._public(error)
        else:
            _remote_writing(self._forward, journal, False)  # P7 to P10
        for repo in sorted(entries):  # P11
            # Ruling FW-3: the push already stands, and a repack that fails leaves only
            # states BARE_RULES allows, so it is ignored and the next push tries again.
            with suppress(StoreError):
                _remote_writing(self._compact, repo)
        return True

    def _entries(self, local: repos.RepoSet, push: Push) -> dict[str, _Entry]:
        """P2: each repository of `push.tips` whose tip differs from the remote's. The root's
        `old` is `push.base`, the value P1 checked, never read again; a scope's is its remote
        tip (None when missing or unborn)."""
        entries: dict[str, _Entry] = {}
        for repo in sorted(push.tips):
            new = push.tips[repo]
            old = push.base if repo == "" else self.tip(repo)
            if old == new:
                continue
            made = self._walk(repo) is None
            rewrite = old is not None and not local.descends(repo, old, new)
            entries[repo] = _Entry(old, new, made, rewrite)
        return entries

    def _stage(self, local: repos.RepoSet, journal: _Journal) -> None:
        """P4 and P5: each scope entry, sorted, then the root, made when missing and fetched
        into `refs/hivewise/staged/<new>` (REMOTE_DAMAGED unless the ref lands at `new`); then
        each entry durable."""
        order = sorted(journal.entries, key=lambda repo: (repo == "", repo))
        for repo in order:
            entry = journal.entries[repo]
            directory = self.directory(repo)
            if entry.made:
                self._make(directory)
            staged = f"{REMOTE_STAGED}{entry.new}"
            self.git.fetch(directory, local._dir(repo), f"+{repos.MAIN}:{staged}", bare=True)
            done = self.git.run(
                directory, "rev-parse", "-q", "--verify", staged, ok=(0, 1), bare=True
            )
            if done.stdout != f"{entry.new}\n".encode("ascii"):
                raise StoreError(repos.REMOTE_DAMAGED)
        for repo in order:
            repos.sync_git_dir(self.directory(repo))

    def _forward(self, journal: _Journal, settling: bool) -> None:
        """P7 to P10, the root having moved. When `settling`, every listed repository is walked
        and its leftovers cleared first, and a scope already at `new` only loses its staging
        ref (one at neither `old` nor `new` is REMOTE_DAMAGED)."""
        if settling:
            for repo in sorted(journal.entries):
                repos.clear_leftovers(self._found(repo), repos.BARE_RULES)
        scopes = sorted(repo for repo in journal.entries if repo)
        repos.sync_git_dir(self.directory(""))  # P7
        for repo in scopes:
            entry = journal.entries[repo]
            directory = self.directory(repo)
            if settling:
                tip = self.tip(repo)
                if tip == entry.new:
                    staged = f"{REMOTE_STAGED}{entry.new}"
                    self.git.run(directory, "update-ref", "--no-deref", "-d", staged, bare=True)
                    continue
                if tip != entry.old:
                    raise StoreError(repos.REMOTE_DAMAGED)
            move = _move(entry.new, entry.old)
            self.git.run(directory, "update-ref", "--stdin", stdin=move, bare=True)
        for repo in scopes:
            repos.sync_git_dir(self.directory(repo))
        for repo in sorted(journal.entries):  # P8
            if journal.entries[repo].rewrite:
                self._prune(repo)
        stood = self.check()  # P9
        if stood is None or not same_check(stood, journal.check):
            self._put(CHECK, f"{journal.check}\n".encode("ascii"))
        if _remote_reading(self._value, ID, _ID_FILE) is None:
            self._put(ID, f"{journal.id}\n".encode("ascii"))
        self._remove_journal()  # P10

    def _prune(self, repo: str) -> None:
        """P8 in one repository: the walk and allowlist, the leftovers cleared, every ref but
        `main` deleted, the empty ref directories removed, every reflog expired, `gc
        --prune=now`, the repository durable, then the allowlist again (REMOTE_DAMAGED)."""
        directory = self._found(repo)
        repos.clear_leftovers(directory, repos.BARE_RULES)
        listed = self.git.run(directory, "for-each-ref", "--format=%(refname)", bare=True).stdout
        for ref in listed.split(b"\n"):
            if ref and ref != repos.MAIN.encode():
                self.git.run(
                    directory, "update-ref", "--no-deref", "-d", os.fsdecode(ref), bare=True
                )
        repos.remove_ref_dirs(directory, repos.BARE_RULES)
        self.git.run(directory, *_EXPIRE, bare=True)
        self.git.run(directory, "gc", "--prune=now", "--quiet", bare=True)
        repos.sync_git_dir(directory)
        _remote_reading(repos.allowed, directory, repos.BARE_RULES)

    def _undo(self, journal: _Journal) -> None:
        """A push whose root did not move, undone: each repository it made removed; in every
        other it lists, the walk, the leftovers, every `refs/hivewise/staged/*` ref, the
        reflogs and every unreachable object removed, the repository durable; then P10."""
        for repo in sorted(journal.entries):
            if journal.entries[repo].made:
                self._remove_made(repo)
        for repo in sorted(journal.entries):
            if journal.entries[repo].made:
                continue
            directory = self._found(repo)
            repos.clear_leftovers(directory, repos.BARE_RULES)
            prefix = REMOTE_STAGED.rstrip("/")
            listed = self.git.run(
                directory, "for-each-ref", "--format=%(refname)", prefix, bare=True
            ).stdout
            for ref in listed.split(b"\n"):
                if ref:
                    self.git.run(
                        directory, "update-ref", "--no-deref", "-d", os.fsdecode(ref), bare=True
                    )
            self.git.run(directory, *_EXPIRE, bare=True)
            self.git.run(directory, "gc", "--prune=now", "--quiet", bare=True)
            repos.sync_git_dir(directory)
        self._remove_journal()

    def _compact(self, repo: str) -> None:
        """P11 in one repository (ruling M5b2-R18-1): the walk; when `objects/pack` holds more
        than `PACK_LIMIT` packs, the leftovers cleared, a plain `repack -a -d -q`, then the
        repository durable."""
        directory = self._found(repo)
        names = os.listdir(directory / "objects" / "pack")
        packs = [
            name for name in names if repos.PACK_FILE.fullmatch(name) and name.endswith(".pack")
        ]
        if len(packs) <= repos.PACK_LIMIT:
            return
        repos.clear_leftovers(directory, repos.BARE_RULES)
        self.git.run(directory, "repack", "-a", "-d", "-q", bare=True)
        repos.sync_git_dir(directory)
