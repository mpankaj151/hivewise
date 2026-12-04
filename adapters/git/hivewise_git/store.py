"""The git store: the memory store's logic over one git repository per scope.

`GitStore` holds a `MemoryStore` and loads it from the working tree when it opens. A batch runs
inside the memory store's own batch; on a clean exit every file whose rendering changed is
written and committed through `RepoSet`, and the vector index (`local/vectors.sqlite`) follows.
A commit that fails rolls the memory store back and loads it again from disk, since the batch
may stand (decision 14). A write the load would refuse is refused before anything on disk
changes. Every error names a fixed phrase, never a path, a text or what `meta.json` holds.

Two stores on one directory, in two processes or two threads, share it through `local/lock`
(`StoreLock`) and `local/generation`. A write holds the lock exclusive from before its first
read to after its commit, and first loads again if the disk moved; a read loads again under the
lock shared only when the generation moved, and otherwise answers from memory with no lock
(decision 7). A journal on disk is a writer at work or one that died: a write, holding the lock,
finishes it; a read finishes it only when it gets the lock at its one try, and else answers from
the state it has, so no reader ever loads half a batch. Each store holds one `threading.RLock`
for the length of every public call.

A store with a remote (a directory of bare repositories, `RemoteSet`) synchronises with it under
its exclusive lock and the remote's (`RemoteSet.held()`), at three moments: the open, before a
write (`batch` and `restore`, after `_refresh_write`), and `sync()`; a write keeps the remote's
lock until it ends and pushes after its commit stands (U2b-4, U2b-6). A read never synchronises.
A store with no commit seeds an empty remote or clones one at its open, and fails its open when
neither lands (decision 32). It writes into a remote's directory only when it is bound to that
directory's identity, at the open's seed, or through `sync(seed=True)` (ruling M5b2b-R13-1). A
sync failure never fails a write that stands: it is recorded in `local/sync.json` as one word.
"""

from __future__ import annotations

import os
import re
import secrets
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Concatenate

from hivewise_core.errors import EmbedderMismatch, StoreError
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Embedder
from hivewise_core.portable import layout
from hivewise_core.portable.layout import (
    LAYOUT,
    META,
    OtherLayout,
    TreeMeta,
    TreeNames,
    batch_name,
    extend_names,
    meta_from,
    names_from,
    next_sequence,
    record_json,
    snapshot_from,
    tree_files,
)
from hivewise_core.records import AuditEvent, KBMeta
from hivewise_core.schema import SCHEMA_VERSION
from hivewise_core.store import (
    KB_SECRET_PATTERN,
    RESTORE_NEEDS_AN_EMPTY_STORE,
    Capabilities,
    Clock,
    StoreSnapshot,
)
from hivewise_git.git import Git
from hivewise_git.index import INDEX_FAILED, VectorIndex, claim_tag
from hivewise_git.lock import LOCK, LOCK_TIMEOUT, LOCKED, StoreLock
from hivewise_git.remote import (
    REMOTE_LOCKED,
    REMOTE_UNREACHABLE,
    Moved,
    RemoteSet,
    same_check,
    secret_check,
)
from hivewise_git.replay import Conflict, merge_files, violations
from hivewise_git.repos import (
    CANNOT_WRITE,
    DAMAGED,
    JOURNAL,
    LOCAL,
    REMOTE_DAMAGED,
    SECRET,
    Fetched,
    RepoSet,
    _read_file,
    _reading,
    _write_new,
    _writing,
    blob_id,
    check_blobs,
    durable,
    repo_of,
)
from hivewise_git.sync import (
    PUSH_TRIES,
    Blocked,
    Last,
    Standing,
    Sync,
    SyncFile,
    read_sync,
    write_sync,
)

if TYPE_CHECKING:
    from hivewise_core.store import Store

OTHER_LAYOUT = (
    "the git store was written in another layout; move it with kb export and kb import --restore"
)
EMBEDDER_MISMATCH = (
    "the git store was built with another embedder; re-embed before switching models"
)
CANNOT_HOLD = "the git store cannot hold this write"
NOT_A_DIRECTORY = "the git store's path is not a directory"
CLOSED = "the git store is closed"
DIVERGED = "the git store has diverged from its remote; run kb store reclone"
SECRET_NEEDED = "the git remote holds a store; cloning it needs its KB secret"
SECRET_MISMATCH = "the KB secret does not match the git remote's"
UNPUSHED = "the git store holds changes its remote lacks; pass --discard-unpushed to drop them"

_DIR_MODE = 0o700
_SECRET_BYTES = 4096

# Decision 8: the mutating calls that remove text. A batch in which any of them ran is
# committed as a rewrite, as is one whose commit deletes a path (`RepoSet.commit`, ruling
# T5-3), so what it removed is in no object of any repository it touched.
REMOVERS: frozenset[str] = frozenset(
    {
        "forget",
        "delete_item",
        "discard_candidate",
        "unmerge",
        "clear_votes",
        "delete_vote",
        "delete_notices_for",
        "delete_notices_to",
        "delete_person",
        "delete_key",
        "delete_needs_review",
        "edit_candidate",
    }
)


def _write[**P, R](
    method: Callable[Concatenate[MemoryStore, P], R],
) -> Callable[Concatenate[GitStore, P], R]:
    """A mutating method: the memory store's, inside the store's open batch, else as a batch
    of its own. A method named in `REMOVERS` marks the batch it runs in, before it runs, so
    that batch is committed as a rewrite (decision 8)."""
    removes = method.__name__ in REMOVERS

    def call(self: GitStore, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._mutex:
            if self._in_batch:
                if removes:
                    self._removing = True
                return method(self._state, *args, **kwargs)
            with self.batch():
                if removes:
                    self._removing = True
                result = method(self._state, *args, **kwargs)
            return result

    call.__name__ = method.__name__
    call.__doc__ = method.__doc__
    setattr(call, "mutates", True)  # noqa: B010 - a function attribute mypy would refuse
    return call


def _read[**P, R](
    method: Callable[Concatenate[MemoryStore, P], R],
) -> Callable[Concatenate[GitStore, P], R]:
    """A read: the memory store's, after the read's refresh (`GitStore._refresh_read`)."""

    def call(self: GitStore, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._mutex:
            self._refresh_read()
            return method(self._state, *args, **kwargs)

    call.__name__ = method.__name__
    call.__doc__ = method.__doc__
    setattr(call, "mutates", False)  # noqa: B010 - a function attribute mypy would refuse
    return call


@dataclass(frozen=True)
class SyncState:
    """Where a store with a remote stands, read from `local/sync.json` with no lock."""

    unpushed: bool  # the local root is not the one the remote last held
    blocked: Blocked | None
    last: Last


# The remote's own errors, each with the word a synchronise records it as.
_WORDS: dict[str, Last] = {
    REMOTE_UNREACHABLE: "unreachable",
    REMOTE_LOCKED: "locked",
    REMOTE_DAMAGED: "damaged",
}
# The errors a store with no commit fails its open with as REMOTE_UNREACHABLE (rule 7).
_FIRST_REFUSED = frozenset(_WORDS)


class _NoMeta(Exception):
    """A remote root whose `records/meta.json` is missing or does not parse (rule 6)."""


def _word(error: StoreError) -> Last:
    """The word a sync failure is recorded as: the remote's own error's, else "failed"."""
    return _WORDS.get(str(error), "failed")


def _write_secret(root: Path, secret: str) -> None:
    """`local/secret` (0600) written through a temporary beside it, durable, renamed in, then
    `local/` durable."""
    temporary = root / LOCAL / f"secret.tmp-{secrets.token_hex(4)}"
    _write_new(temporary, secret.encode("ascii"))
    os.replace(temporary, root / SECRET)
    durable(root / LOCAL)


@dataclass(frozen=True)
class _Plan:
    """What one batch commits: its name, the names and files after it, the paths it writes and
    deletes, the claim of each item whose file it writes, every item id, and every item's
    claim."""

    name: str
    names: TreeNames
    after: dict[str, str]
    writes: dict[str, str]
    deletes: list[str]
    written: dict[str, str]  # item id -> claim
    items: frozenset[str]
    claims: dict[str, str]  # item id -> claim, every item after the batch


def _exists(path: Path) -> bool:
    """Whether anything, a dangling link included, is at `path`."""
    return os.path.lexists(path)


def _make_root(root: Path) -> None:
    """Open steps (2) and (4): `root` made 0700 when missing, then its parent durable; a root
    that is not a directory refused; `root/local` made 0700 when missing, then `root` durable.
    A root without `local/` that holds a `.git` is a checkout the store did not make (step 3):
    `.git` is looked for before `local/`, since the store makes `local/` before it."""
    failed = not_dir = foreign = False
    try:
        try:
            mode: int | None = os.stat(root).st_mode
        except FileNotFoundError:
            mode = None
        if mode is None:
            os.mkdir(root, _DIR_MODE)
            os.chmod(root, _DIR_MODE)
            durable(root.parent, follow=True)
        elif not stat.S_ISDIR(mode):
            not_dir = True
        if not not_dir:
            held_git = _exists(root / ".git")
            local = root / LOCAL
            if not _exists(local):
                if held_git:
                    foreign = True
                else:
                    os.mkdir(local, _DIR_MODE)
                    os.chmod(local, _DIR_MODE)
                    durable(root, follow=True)
            elif not stat.S_ISDIR(os.lstat(local).st_mode):
                foreign = True
    except OSError:
        failed = True
    if not_dir:
        raise StoreError(NOT_A_DIRECTORY)
    if foreign:
        raise StoreError(DAMAGED)
    if failed:
        raise StoreError(CANNOT_WRITE)


def _parsed(files: dict[str, str]) -> tuple[TreeMeta, StoreSnapshot, TreeNames]:
    """The tree's meta, snapshot and names. `meta_from` runs first, so a tree of another
    layout is OTHER_LAYOUT and not damage; any other refusal is DAMAGED. Both are raised
    outside every handler, so no error carries what a file held."""
    other = False
    parsed: tuple[TreeMeta, StoreSnapshot, TreeNames] | None = None
    try:
        meta = meta_from(files)
        if meta is not None:
            parsed = (meta, snapshot_from(files), names_from(files))
    except OtherLayout:
        other = True
    except (ValueError, RecursionError):
        parsed = None
    if other:
        raise StoreError(OTHER_LAYOUT)
    if parsed is None:
        raise StoreError(DAMAGED)
    return parsed


def _remote_files(
    remote: RemoteSet, repo: str, commit: str, own: dict[str, str], own_ids: dict[str, str]
) -> dict[str, str]:
    """The files of `commit`'s tree in the remote repository `repo`, by tree path: a path
    whose blob id is that of this store's own text for it takes that text; every other blob is
    untrusted (ruling T7-1), so it is held to the load's per-file rules before it is used,
    through `check_blobs`, the check a fetched tip passes: its size checked in the remote
    before any content is read, then UTF-8 and `layout.check_files`. StoreError(REMOTE_DAMAGED),
    quoting nothing, for a blob that fails them."""
    ids = remote.tree_ids(repo, commit)
    files = {path: own[path] for path, oid in ids.items() if own_ids.get(path) == oid}
    wanted = {path: oid for path, oid in ids.items() if path not in files}
    brought = check_blobs(
        remote.git, remote.directory(repo), wanted, bare=True, file_check=layout.check_files
    )
    return {**files, **brought}


class GitStore:
    """The store over the git repositories under `root`: the root's own, which holds
    `records/`, and one at `scopes/<kind>/<n>` for each scope."""

    def __init__(
        self,
        root: Path,
        embedder: Embedder,
        *,
        clock: Clock | None = None,
        git: Git | None = None,
        lock_timeout: float = LOCK_TIMEOUT,
        remote: Path | None = None,
        remote_git: Git | None = None,
        clone_secret: str | None = None,
    ) -> None:
        root = Path(os.path.abspath(root))  # never resolve(): the walk must see a link
        self._root = root
        self._embedder = embedder
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self._state = MemoryStore(embedder, clock=self._clock)
        self._mutex = threading.RLock()
        self._in_batch = False
        # Set by a call in REMOVERS inside the open batch, and cleared when that batch ends,
        # whatever its outcome: the batch's commit is then a rewrite (decision 8).
        self._removing = False
        # Set while memory and disk may disagree: a reload failed, or a commit started and its
        # memory batch did not exit cleanly. The next access loads again (rulings T7-1, T7-3).
        self._stale = False
        # The generation the memory store's state is of: set by a load, and by this store's
        # own commit once its memory batch has exited cleanly (ruling PF-12).
        self._seen = -1
        self._index: VectorIndex | None = None
        self._lock: StoreLock | None = None
        self._files: dict[str, str] = {}
        self._names = TreeNames(audit=[], merged={})
        self._tree_meta: TreeMeta | None = None
        self._remote_git: Git | None = None
        self._sync: Sync | None = None
        git = git if git is not None else Git(root / LOCAL / "home")
        if remote is not None and remote_git is None:
            remote_git = Git(root / LOCAL / "home")  # the remote's runner is its own
        for runner in (git, remote_git):
            if runner is not None and (runner.hold is not None or runner.also_hold is not None):
                # Another open store's lock (ruling T8-3): taking the Git over would send its
                # gits out without that lock's descriptor. Refused before anything is made.
                raise StoreError(CANNOT_WRITE)
        if remote_git is git:
            raise StoreError(CANNOT_WRITE)  # one Git serves one lock set (ruling T8-3)
        self._git = git
        git.check_version()  # before anything is made: `git version` needs no home
        _make_root(root)  # open steps (2) to (4): no lock yet, since `local/` holds it
        self._lock = StoreLock(root / LOCK, timeout=lock_timeout)
        git.hold = self._lock.fileno()  # every git from here on inherits the lock
        # Ruling T7-1: a pulled file must pass the load's per-file rule before it lands.
        self._repos = RepoSet(root, git, file_check=layout.check_files)
        if remote is not None and remote_git is not None:
            remote_git.also_hold = self._lock.fileno()  # its gits inherit the store's lock too
            self._remote_git = remote_git
            # No lock_timeout: REMOTE_LOCK_TIMEOUT is read at each held().
            self._sync = Sync(self._repos, RemoteSet(remote, remote_git))
        try:
            with self._lock.exclusive():
                self._repos.recover()
                # After recover(): a first open that died is undone, its root `.git` with it.
                first = self._repos.unborn("") and not self._repos.read()
                if first and self._sync is None:
                    self._first_commit()
                elif first:
                    self._seed_or_clone(clone_secret)  # rules 5 to 7, before the load
                self._load()
                self._seen = self._repos.generation()
                if self._sync is not None and not first:
                    # Only after the load, so a rebase merges the loaded files, never none.
                    self._link()
                    with self._synchronised(write=False):
                        pass
        except BaseException:
            self.close()
            raise

    def _first_commit(self) -> None:
        """Open step (6): `records/meta.json` for this embedder, and a new KB secret unless
        one is there; the commit makes the root's `.git` before it writes the secret."""
        meta = TreeMeta(
            layout=LAYOUT,
            embedding_model=self._embedder.model_id,
            embedding_dimension=self._embedder.dimension,
            schema_version=SCHEMA_VERSION,
        )
        secret = None if _exists(self._root / SECRET) else secrets.token_hex(32)
        self._repos.commit(
            batch_name(0, secrets.token_hex(4)),
            {META: record_json(meta)},
            (),
            at=self._clock(),
            secret=secret,
        )

    # --- the remote ----------------------------------------------------------------------

    def _link(self) -> None:
        """At the open of a store with commits and a remote, after the load: one batch with no
        writes and no deletes, which only links, when the root's pins are not its scopes' tips
        (a store M5b-2a made has none), so that its push passes P2. `RepoSet.commit` does
        nothing when they are. A blocked store commits nothing here: it writes nothing but the
        export's own audit row (ruling M5b2b-R3-1), and never pushes, so its pins matter to no
        push."""
        if read_sync(self._root).blocked is not None:
            return
        name = batch_name(next_sequence(self._names), secrets.token_hex(4))
        if self._repos.commit(name, {}, (), at=self._clock()):
            self._seen = self._repos.generation()

    def _record(self, **update: object) -> None:
        """`local/sync.json` with `update` applied, written only when that changes it. A
        failure to read or write it is dropped: a sync failure never fails a write that
        stands, and the next synchronise records again. `blocked` is never recorded here
        (`_block`)."""
        with suppress(StoreError):
            self._update_sync(**update)

    def _update_sync(self, **update: object) -> None:
        """`local/sync.json` with `update` applied, written only when that changes it; a
        StoreError passes."""
        state = read_sync(self._root)
        changed = state.model_copy(update=update)
        if changed != state:
            write_sync(self._root, changed)

    def _block(self, word: Blocked, *, write: bool) -> None:
        """`blocked = word`, written with no suppression: rule 1's second look reads the file
        this writes, so a mark that was dropped would let a write commit on a clone that must
        be read-only (U2b-1, U2b-2). When it cannot be written: before a write (`write`),
        DIVERGED is raised, before anything is written; otherwise "failed" is recorded, as
        `_record` records, and the next synchronise marks the store again."""
        try:
            self._update_sync(blocked=word)
        except StoreError:
            if write:
                raise StoreError(DIVERGED) from None
            self._record(last="failed")

    @contextmanager
    def _remote_held(self, sync: Sync) -> Iterator[None]:
        """The remote's lock for the block (`RemoteSet.held()`), always taken inside the
        store's exclusive lock, with the store's runner holding its descriptor too
        (`also_hold`), so a local fetch's `upload-pack` inherits both locks. A StoreError of
        its entry passes. One its clean exit raises (a failed release, the block's work done)
        is recorded as "failed" and never raised (rule 8); the next block opens a fresh lock."""
        block = sync.remote.held()
        block.__enter__()
        self._git.also_hold = sync.remote.lock_fd()
        try:
            yield
        except BaseException as error:
            self._git.also_hold = None
            block.__exit__(type(error), error, error.__traceback__)
            raise
        self._git.also_hold = None
        released = True
        try:
            block.__exit__(None, None, None)
        except StoreError:
            released = False
        if not released:
            self._record(last="failed")

    @contextmanager
    def _synchronised(
        self, *, write: bool, seed: bool = False, export: bool = False
    ) -> Iterator[bool]:
        """Synchronise a store with commits (rules 1 to 5, 8 and 10) under its exclusive lock;
        the block runs inside the remote's lock when that was taken, and the value is whether
        the store went on with the remote, after which a write pushes once its commit stands
        (rule 9). `write` makes the remote's lock, a blocked store and a failed pull or rebase
        refuse: each is raised before anything is written. `export` is the export's own audit
        row (ruling M5b2b-R3-1), which a blocked store takes with no synchronise and no push
        (`_only_the_export_row` holds it to that row). Without a remote nothing runs (False)."""
        sync = self._sync
        if sync is None:
            yield False
            return
        if read_sync(self._root).blocked is not None:  # rule 1
            if write and not export:
                raise StoreError(DIVERGED)
            yield False
            return
        with ExitStack() as stack:
            entered: StoreError | None = None
            try:
                stack.enter_context(self._remote_held(sync))  # rule 2
            except StoreError as error:
                entered = error
            if entered is not None:
                if write and str(entered) == REMOTE_LOCKED:
                    raise entered
                self._record(last=_word(entered))
                yield False
                return
            online = self._follow(sync, before_write=write, seed=seed, export=export)
            # Rule 1 again: a write whose own synchronise has just blocked the store.
            if write and not export and read_sync(self._root).blocked is not None:
                raise StoreError(DIVERGED)
            yield online

    def _standing(self, sync: Sync) -> Standing | None:
        """`sync.standing()`; None, with the failure recorded (rule 3: "damaged" for
        REMOTE_DAMAGED, "unreachable" for a remote gone inside the block, else "failed"), for
        a StoreError."""
        try:
            return sync.standing()
        except StoreError as error:
            self._record(last=_word(error))
        return None

    def _follow(self, sync: Sync, *, before_write: bool, seed: bool, export: bool = False) -> bool:
        """Rules 3 to 5 inside the remote's lock, for a store with a commit; whether the store
        goes on with the remote. `export` is the export's own audit row, which a blocked
        store still takes (ruling M5b2b-R3-1), so a `blocked` mark that cannot be written
        refuses every write but that one (`_block`)."""
        standing = self._standing(sync)  # rule 3
        if standing is None:
            return False
        mismatch = False
        try:  # rule 4
            found = sync.remote.check()
            if found is not None and not same_check(found, secret_check(self._read_secret())):
                kept = sync.current().check
                mismatch = kept is None or not same_check(found, kept)
        except StoreError as error:
            self._record(last=_word(error))
            return False
        if mismatch:
            self._record(last="secret")  # the word alone: nothing else of the file changes
            return False
        self._record(last="ok")
        return self._by_standing(
            sync, standing, before_write=before_write, seed=seed, export=export
        )

    def _by_standing(
        self,
        sync: Sync,
        standing: Standing,
        *,
        before_write: bool,
        seed: bool,
        export: bool = False,
    ) -> bool:
        """Rule 5 from `standing`; whether the store goes on with the remote. The `ahead` row
        goes round again, taking the standing again after a `Moved`, so it ends after at most
        `PUSH_TRIES` pushes, with "failed" recorded when the last one moved too; the
        `diverged` row (Task 10) takes the standing again after a rebase that committed, which
        is then `ahead`, at most `PUSH_TRIES` times."""
        tries = rebases = 0
        while True:
            if standing == "synced":
                return self._record_base(sync)
            if standing == "ahead":
                tries += 1
                pushed = self._push(sync)
                if pushed is not None:
                    return pushed
                if tries >= PUSH_TRIES:
                    self._record(last="failed")
                    return False
                again = self._standing(sync)
                if again is None:
                    return False
                standing = again
                continue
            if standing == "behind":
                return self._pull(sync, before_write=before_write)
            if standing == "diverged":
                rebases += 1
                if rebases > PUSH_TRIES:
                    self._record(last="failed")
                    return False
                if not self._rebase(sync, before_write=before_write, export=export):
                    return False
                again = self._standing(sync)  # step 6: the standing again, now `ahead`
                if again is None:
                    return False
                standing = again
                continue
            if standing == "stale":
                self._block("stale", write=before_write and not export)
                return False
            if standing == "missing" and seed:
                return self._seed_missing(sync)
            # `missing`: nothing is written to the directory (ruling M5b2b-R13-1). `seed` and
            # `clone` need a store with no commit, so a store with one never stands there.
            self._record(last="unreachable")
            return False

    def _record_base(self, sync: Sync) -> bool:
        """The `synced` row: `base`, with `remote` the identity (and `seeded` ended), recorded
        when it differs."""
        try:
            mine = self._repos.tip("")
            identity = sync.remote.identity()
            if sync.current().base != mine or read_sync(self._root).remote != identity:
                self._record(base=mine, remote=identity, seeded=None)
        except StoreError as error:
            self._record(last=_word(error))
            return False
        return True

    def _push(self, sync: Sync, *, seed: bool = False) -> bool | None:
        """One push, carrying the local secret's check: True when it landed (`last` "ok");
        None for `Moved`; False, with the failure recorded (rule 8: "failed", "damaged", or
        "unreachable" for a remote gone inside the block), for any other StoreError, which is
        never raised."""
        moved = False
        try:
            sync.push(secret_check(self._read_secret()), seed=seed)
        except Moved:
            moved = True
        except StoreError as error:
            self._record(last=_word(error))
            return False
        return None if moved else True

    def _pull(self, sync: Sync, *, before_write: bool) -> bool:
        """The `behind` row: the pull, then `_reload()`. REMOTE_DAMAGED, and REMOTE_UNREACHABLE
        for a remote gone inside the block, are recorded and the store goes on without the
        remote (rule 3). Any other StoreError is raised before a write, nothing written, and
        otherwise recorded as "failed" (rule 8), after the store has loaded again whatever its
        disk holds (a journal finished or undone first)."""
        name = batch_name(next_sequence(self._names), secrets.token_hex(4))
        failed: StoreError | None = None
        try:
            sync.pull(name, at=self._clock())
        except StoreError as error:
            failed = error
        if failed is None:
            self._reload()
            return True
        self._refresh_write()
        if str(failed) in (REMOTE_DAMAGED, REMOTE_UNREACHABLE):
            self._record(last=_word(failed))
            return False
        if before_write:
            raise failed
        self._record(last="failed")
        return False

    def _rebase(self, sync: Sync, *, before_write: bool, export: bool = False) -> bool:
        """The `diverged` row (Task 10): the backlog replayed onto the remote's tip
        (`_replay`), then `_reload()`; whether it committed. A refusal (`conflict` at step 2,
        `rules` at steps 3 and 4) is recorded as `blocked`, kept until `kb store reclone`, a
        mark that cannot be written raising DIVERGED before any write but the export's row
        (`_block`). A
        StoreError of steps 1 and 5 is never a refusal and never sets `blocked`: handled as
        `_pull` handles a pull's (REMOTE_DAMAGED, or REMOTE_UNREACHABLE for a remote gone
        inside the block, is recorded and the store goes on without the remote; any other is
        raised before a write, nothing written, else recorded as "failed"), after the store
        has loaded again whatever its disk holds. A BaseException passes."""
        failed: StoreError | None = None
        refused: Blocked | None = None
        try:
            refused = self._replay(sync)
        except StoreError as error:
            failed = error
        if failed is None:
            if refused is not None:
                self._block(refused, write=before_write and not export)
                return False
            self._reload()
            return True
        self._refresh_write()
        if str(failed) in (REMOTE_DAMAGED, REMOTE_UNREACHABLE):
            self._record(last=_word(failed))
            return False
        if before_write:
            raise failed
        self._record(last="failed")
        return False

    def _replay(self, sync: Sync) -> Blocked | None:
        """The rebase's steps 1 to 5, under both locks; None once its commit stands, else the
        refusal. Nothing is fetched into the clone before step 5, and a refusal changes no
        ref, file or object of the clone or the remote.

        1. Each repository of the remote's root tip R and its pins is walked and must be at
           its pin (REMOTE_DAMAGED otherwise); their files are read (`_remote_files`) and
           must load as a store (`_loaded`), else they are the remote's damage, REMOTE_DAMAGED,
           never a block (ruling T10-1); then the ids of the base's, `base` and its pins.
        2. `merge_files(base, ours, theirs)`; a `Conflict` is "conflict".
        3. The merged tree loaded (`_loaded`) and the tree it commits computed (`tree_files`);
           a refusal of either is "rules": theirs loads, so it is this clone's own replayed
           changes the merged state cannot hold.
        4. `violations` of the merged state against ours and theirs; any is "rules".
        5. The commit onto each fetched tip that is not the local one: the merged snapshot's
           tree, so every record sits in its home (ruling M5b-R7-2), written over what each
           repository holds after the fetch (theirs where R pins the repository, ours
           elsewhere), its writes held to `layout.check_files` as a batch's plan holds its
           own ("rules" for a refusal); a rewrite when the backlog holds a removing batch
           (`rewrote_since`) or ours deleted a path since the base (decision 28); its journal
           carries the sync record with `base` R (ruling M5b2b-R15-1)."""
        remote = sync.remote
        theirs = remote.tip("")
        base = sync.current().base
        if theirs is None or base is None:
            raise StoreError(REMOTE_DAMAGED)
        secret = self._read_secret()
        ours = self._files
        own_ids = {path: blob_id(text.encode("utf-8")) for path, text in ours.items()}
        tips = {"": theirs, **remote.pins(theirs)}  # step 1
        for repo, tip in sorted(tips.items()):
            if remote.tip(repo) != tip:
                raise StoreError(REMOTE_DAMAGED)
        theirs_files: dict[str, str] = {}
        for repo, tip in sorted(tips.items()):
            theirs_files.update(_remote_files(remote, repo, tip, ours, own_ids))
        their_state = self._loaded(theirs_files, secret)
        if their_state is None:  # ruling T10-1: the remote's damage, never a block
            raise StoreError(REMOTE_DAMAGED)
        base_ids: dict[str, str] = {}
        for repo, tip in sorted({"": base, **remote.pins(base)}.items()):
            base_ids.update(remote.tree_ids(repo, tip))
        try:  # step 2
            merged = merge_files(base_ids, ours, theirs_files)
        except Conflict:
            return "conflict"
        loaded = self._loaded(merged.files, secret)  # step 3
        if loaded is None:
            return "rules"
        meta, snapshot, names = loaded
        tree: dict[str, str] | None = None
        with suppress(ValueError, RecursionError):
            tree = tree_files(snapshot, names=names, meta=meta)
        if tree is None:
            return "rules"
        if violations(snapshot, self._state.snapshot(), their_state[1], secret=secret):
            return "rules"  # step 4
        # Step 5: what each repository holds once fetched, theirs where R pins it, else ours.
        landing = {**{p: t for p, t in ours.items() if repo_of(p) not in tips}, **theirs_files}
        writes = {path: text for path, text in tree.items() if landing.get(path) != text}
        deletes = sorted(set(landing) - set(tree))
        held = True
        try:
            layout.check_files(writes)  # as a batch's plan checks its writes
        except (ValueError, RecursionError):
            held = False
        if not held:
            return "rules"
        onto = {
            repo: Fetched(remote.directory(repo), tip)
            for repo, tip in tips.items()
            if self._repos.tip(repo) != tip
        }
        rewrite = self._repos.rewrote_since(base) or any(path not in ours for path in base_ids)
        record = read_sync(self._root).model_copy(update={"base": theirs})
        self._repos.commit(
            batch_name(next_sequence(names), secrets.token_hex(4)),
            writes,
            deletes,
            at=self._clock(),
            rewrite=rewrite,
            onto=onto,
            sync_record=record.model_dump(),
        )
        return None

    def _loaded(
        self, files: dict[str, str], secret: str
    ) -> tuple[TreeMeta, StoreSnapshot, TreeNames] | None:
        """The tree's meta, snapshot and names once it loads as a store: `_parsed`, then a
        scratch `MemoryStore`'s `load_state` with every vector given as zeros of the meta's
        length (so nothing is embedded) and the local secret; None for any refusal of either
        (a dangling record among them)."""
        loaded: tuple[TreeMeta, StoreSnapshot, TreeNames] | None = None
        try:
            meta, snapshot, names = _parsed(files)
            kb_meta = KBMeta(
                embedding_model=meta.embedding_model,
                embedding_dimension=meta.embedding_dimension,
                schema_version=meta.schema_version,
                secret=secret,
            )
            zeros = [0.0] * meta.embedding_dimension
            scratch = MemoryStore(self._embedder)
            try:
                vectors = {item.core.id: zeros for item in snapshot.items}
                scratch.load_state(snapshot, meta=kb_meta, vectors=vectors)
            finally:
                scratch.close()
            loaded = (meta, snapshot, names)
        except (StoreError, ValueError, RecursionError):
            loaded = None
        return loaded

    def _seed_missing(self, sync: Sync) -> bool:
        """`sync(seed=True)` at the `missing` row (U2b-3, the operator's explicit seed): when
        the remote has no root `main`, bound afresh, then the seed push; else `last =
        "unreachable"`. The standing taken first has settled the remote. The identity is the
        remote's own when it has one; else the store's binding when its own seed drew that
        identity and has not landed (`seeded` equal to `remote`, `base` None: a seed cut short),
        so a second seed keeps the identity the first one bound (M-3); else a new one. So a
        store that has landed and rebuilds its remote in a new, empty directory gives the
        rebuilt remote a new identity (ruling M5b2b-R13-2), and a binding a clone or a reclone
        made (a reclone refused UNPUSHED, or killed, after its `Sync.bind`) is never carried
        into a new directory, where a clean clone of that other remote would adopt it (the
        final review's I-1). A failure to read the remote or the sync file is recorded."""
        try:
            empty = sync.remote.tip("") is None
            identity = sync.remote.identity()
            state = sync.current()
        except StoreError as error:
            self._record(last=_word(error))
            return False
        if not empty:
            self._record(last="unreachable")
            return False
        own = state.seeded if state.base is None and state.seeded == state.remote else None
        if identity is None:
            return self._seed(sync, own or secrets.token_hex(16), drawn=True)
        return self._seed(sync, identity, drawn=identity == own)

    def _seed(self, sync: Sync, identity: str, *, drawn: bool) -> bool:
        """Bind to `identity` (durable before any git call in the remote), recording it as
        `seeded` when this store's seed drew it (`drawn`), then the seed push; a `Moved` or any
        failure of the push is recorded, never raised. `sync.bind` itself may raise
        StoreError(CANNOT_WRITE), which passes: at the open's seed `_first_commit()` has then
        committed, so the open fails and the store is one that waits for `kb store sync
        --seed` (ruling M5b2b-R13-2)."""
        sync.bind(identity, seeded=drawn)
        pushed = self._push(sync, seed=True)
        if pushed is None:
            self._record(last="failed")
            return False
        return pushed

    def _push_written(self) -> None:
        """Rule 9: after a write's commit stands, inside both locks, the `ahead` row. Nothing
        it meets is raised: the write stands."""
        sync = self._sync
        if sync is not None:
            self._by_standing(sync, "ahead", before_write=False, seed=False)

    def _seed_or_clone(self, clone_secret: str | None) -> None:
        """Rules 5 to 7 at the open of a store with no commit, before the load: the seed of an
        empty remote (case (b): no `clone_secret` and no `local/secret`; Task 8's `seed` row
        already means no binding), or the clone; otherwise the open fails, with no commit
        (decision 32). The remote unreachable, locked or damaged, or a standing that is
        neither, is REMOTE_UNREACHABLE; any other StoreError passes, never recorded as `last`.
        Nothing outside `local/` is left, where a clone's binding and `local/secret` may
        stand."""
        sync = self._sync
        if sync is None:
            return
        if read_sync(self._root).blocked is not None:
            raise StoreError(DIVERGED)
        refused = meta = False
        try:
            with self._remote_held(sync):
                standing = sync.standing()
                if standing == "seed" and clone_secret is None and not _exists(self._root / SECRET):
                    self._first_commit()
                    self._seed(sync, secrets.token_hex(16), drawn=True)
                elif standing == "clone":
                    self._clone(sync, clone_secret)
                else:
                    refused = True
        except _NoMeta:
            meta = True
        except StoreError as error:
            if str(error) not in _FIRST_REFUSED:
                raise
            refused = True
        if meta:
            raise StoreError(REMOTE_DAMAGED)
        if refused:
            raise StoreError(REMOTE_UNREACHABLE)

    def _clone(self, sync: Sync, clone_secret: str | None) -> None:
        """Rule 6, inside the remote's lock: the secret (`local/secret`, else `clone_secret`;
        SECRET_NEEDED with neither) checked against the remote's check before anything is
        written, the binding made durable before the first git call that touches the remote
        and the standing taken again, settled; the check again, then the remote's meta
        (EmbedderMismatch, OTHER_LAYOUT, or `_NoMeta`); then `local/secret` when it is missing,
        and the pull, whose commit records `base` through its journal (ruling M5b2b-R15-1)."""
        remote = sync.remote
        held = _exists(self._root / SECRET)
        secret = self._read_secret() if held else clone_secret
        if secret is None:
            raise StoreError(SECRET_NEEDED)
        if not re.fullmatch(KB_SECRET_PATTERN, secret):
            raise StoreError(SECRET_MISMATCH)
        mine = secret_check(secret)
        if read_sync(self._root).remote is None:
            found = remote.check()
            if found is not None and not same_check(found, mine):
                raise StoreError(SECRET_MISMATCH)
            identity = remote.identity()
            if identity is None:
                raise StoreError(REMOTE_UNREACHABLE)
            sync.bind(identity)
            if sync.standing() != "clone":
                raise StoreError(REMOTE_UNREACHABLE)
        found = remote.check()
        if found is None or not same_check(found, mine):
            raise StoreError(SECRET_MISMATCH)
        self._check_meta(remote)
        if not held:
            _writing(_write_secret, self._root, secret)
        sync.pull(batch_name(next_sequence(self._names), secrets.token_hex(4)), at=self._clock())

    def _check_meta(self, remote: RemoteSet) -> None:
        """The remote root's `records/meta.json`, parsed with `meta_from`: OTHER_LAYOUT for
        another layout, `_NoMeta` when it is missing or does not parse, EmbedderMismatch for a
        model or dimension that is not the embedder's."""
        theirs = remote.tip("")
        if theirs is None:
            raise _NoMeta
        oid = remote.tree_ids("", theirs).get(META)
        text = None if oid is None else remote.texts("", [oid]).get(oid)
        meta: TreeMeta | None = None
        other = False
        if text is not None:
            try:
                meta = meta_from({META: text})
            except OtherLayout:
                other = True
            except (ValueError, RecursionError):
                meta = None
        if other:
            raise StoreError(OTHER_LAYOUT)
        if meta is None:
            raise _NoMeta
        embedder = self._embedder
        if meta.embedding_model != embedder.model_id or (
            meta.embedding_dimension != embedder.dimension
        ):
            raise EmbedderMismatch(EMBEDDER_MISMATCH)

    def sync(self, *, seed: bool = False) -> SyncState | None:
        """Synchronise with the remote now, under the store's lock and its exclusive lock,
        after `_refresh_write()`, and return `sync_state()`; with `seed`, a `missing` standing
        over a remote with no root `main` seeds it (U2b-3). None with no remote."""
        if self._sync is None:
            return None
        with self._mutex:
            if self._in_batch:
                raise StoreError("batches do not nest")
            with self._lock_of().exclusive():
                self._refresh_write()
                with self._synchronised(write=False, seed=seed):
                    pass
        return self.sync_state()

    def sync_state(self) -> SyncState | None:
        """Where the store stands, from `local/sync.json`: whether the root's `main` is not the
        recorded `base`, `blocked` and `last`. No lock and no remote call, so it works on a
        closed store too. None with no remote."""
        if self._sync is None:
            return None
        state = read_sync(self._root)
        return SyncState(self._repos.tip("") != state.base, state.blocked, state.last)

    def reclone(self, *, discard_unpushed: bool = False) -> None:
        """The store made the remote's again, under the store's lock, its exclusive lock and
        the remote's (`_recloned`), then loaded again: the way out of a blocked store (U2b-1,
        U2b-2), and the operator's explicit adoption of the remote at the path, a rebuilt one
        among them (ruling M5b2b-R13-1). It runs no synchronise and no linking batch first
        (ruling M5b2b-R8-1). ValueError with no remote."""
        sync = self._sync
        if sync is None:
            raise ValueError("the git store has no remote")
        with self._mutex:
            if self._in_batch:
                raise StoreError("batches do not nest")
            with self._lock_of().exclusive():
                self._refresh_write()
                with self._remote_held(sync):
                    self._recloned(sync, discard_unpushed=discard_unpushed)
                    self._reload()

    def _recloned(self, sync: Sync, *, discard_unpushed: bool) -> None:
        """`reclone`'s work inside both locks. The remote must have an identity
        (REMOTE_UNREACHABLE otherwise: an empty directory is never recloned from); one that is
        not the binding is bound (`Sync.bind`, before any git call in the remote) only when the
        remote's check is this secret's (SECRET_MISMATCH otherwise). Then `settle()`; the
        remote's root R (REMOTE_UNREACHABLE without one) and its check again. A local root
        that is neither `base` nor R, nor an ancestor of R at the remote (a clean clone behind
        a rebuilt remote, whose binding has just reset `base`, M-5), is UNPUSHED without
        `discard_unpushed`, nothing changed but that binding. Every pinned scope must be at its
        pin at the remote (REMOTE_DAMAGED).
        Then one rewrite onto R and its pins, dropping each local scope R does not pin, whose
        journal carries the new sync record (`base` R, `blocked` cleared, ruling M5b2b-R15-1);
        with nothing to fetch or drop, the record alone."""
        remote = sync.remote
        identity = remote.identity()
        if identity is None:
            raise StoreError(REMOTE_UNREACHABLE)
        mine = secret_check(self._read_secret())
        if identity != read_sync(self._root).remote:
            found = remote.check()
            if found is None or not same_check(found, mine):
                raise StoreError(SECRET_MISMATCH)
            sync.bind(identity)
        remote.settle()
        theirs = remote.tip("")
        if theirs is None:
            raise StoreError(REMOTE_UNREACHABLE)
        check = remote.check()
        if check is None or not same_check(check, mine):
            raise StoreError(SECRET_MISMATCH)
        local = self._repos.tip("")
        unpushed = local not in (sync.current().base, theirs) and not discard_unpushed
        if unpushed and (local is None or not remote.descends("", local, theirs)):
            raise StoreError(UNPUSHED)
        pins = remote.pins(theirs)
        for repo, pin in sorted(pins.items()):
            if remote.tip(repo) != pin:
                raise StoreError(REMOTE_DAMAGED)
        onto = {
            repo: Fetched(remote.directory(repo), tip)
            for repo, tip in {"": theirs, **pins}.items()
            if self._repos.tip(repo) != tip
        }
        drop = sorted(set(self._repos._scope_tips()) - set(pins))
        record = SyncFile(base=theirs, check=check, remote=identity)
        if not onto and not drop:
            write_sync(self._root, record)
            return
        self._repos.commit(
            batch_name(next_sequence(self._names), secrets.token_hex(4)),
            {},
            (),
            at=self._clock(),
            rewrite=True,
            onto=onto,
            drop=drop,
            sync_record=record.model_dump(),
        )

    # --- loading -------------------------------------------------------------------------

    def _read_secret(self) -> str:
        """`local/secret`: a regular file holding exactly a KB secret, else DAMAGED."""
        data = _reading(_read_file, self._root / SECRET, _SECRET_BYTES)
        text = data.decode("ascii", "replace")
        if not re.fullmatch(KB_SECRET_PATTERN, text):
            raise StoreError(DAMAGED)
        return text

    def _vector_index(self) -> VectorIndex:
        if self._index is None:
            raise StoreError(INDEX_FAILED)
        return self._index

    def _load(self, *, write_index: bool = True) -> None:
        """Replace the memory store's state with the working tree's, its vectors from the
        index where the index holds them for the same claim, the others embedded and, under
        the exclusive lock (`write_index`), stored."""
        files = self._repos.read()
        meta, snapshot, names = _parsed(files)
        embedder = self._embedder
        if meta.embedding_model != embedder.model_id or (
            meta.embedding_dimension != embedder.dimension
        ):
            raise EmbedderMismatch(EMBEDDER_MISMATCH)
        secret = self._read_secret()
        if self._index is None:
            # Opened only after the meta check: it deletes a file of another model.
            self._index = VectorIndex(
                self._root / LOCAL / "vectors.sqlite",
                model_id=embedder.model_id,
                dimension=embedder.dimension,
            )
        index = self._index
        tags = {item.core.id: claim_tag(secret, item.core.claim) for item in snapshot.items}
        # Before any replace: only load finds a corrupt page. Under the shared lock a corrupt
        # file is left for a load under the exclusive lock to rebuild (ruling T8-1).
        stored = index.load(tags, rebuild=write_index)
        # load_state takes a vector as given; one of another length would fail a search.
        vectors = {
            item_id: vector
            for item_id, vector in stored.items()
            if len(vector) == meta.embedding_dimension
        }
        kb_meta = KBMeta(
            embedding_model=meta.embedding_model,
            embedding_dimension=meta.embedding_dimension,
            schema_version=meta.schema_version,
            secret=secret,
        )
        refused = False
        try:
            embedded = self._state.load_state(snapshot, meta=kb_meta, vectors=vectors)
        except StoreError:
            refused = True
        if refused:
            raise StoreError(DAMAGED)
        self._files, self._names, self._tree_meta = files, names, meta
        if write_index:
            # Always, with no row when nothing was embedded, so the row of an item that left
            # the tree (a pull removed it) goes: `keep` holds only the items loaded.
            held = self._state.vectors() if embedded else {}
            index.replace(
                {item_id: (tags[item_id], held[item_id]) for item_id in embedded}, keep=tags
            )

    def _reload(self) -> None:
        """Under the exclusive lock: load again from disk, after finishing or undoing an
        interrupted commit. Until a reload succeeds the store is stale (ruling T7-1): its files
        and names may be behind the disk and a journal may wait there, so the next access
        loads again."""
        self._stale = True
        self._repos.recover()
        self._load()
        self._seen = self._repos.generation()
        self._stale = False

    def _journal(self) -> bool:
        """Whether a journal is on disk: a writer at work, or one that died."""
        return os.path.lexists(self._root / JOURNAL)

    def _current(self) -> bool:
        """Whether the memory store holds the disk's state, as far as a look with no lock can
        tell: not stale, and the generation is the one it was loaded or committed at."""
        return not self._stale and self._repos.generation() == self._seen

    def _refresh_write(self) -> None:
        """Before a write, under the exclusive lock: memory loaded again, after the journal's
        batch is finished or undone (its writer died, since this store holds the lock), when
        the store is stale, a journal is there or the generation moved. A failure is the
        write's error, raised before anything is written (ruling T7-1)."""
        if self._journal() or not self._current():
            self._reload()

    def _refresh_read(self) -> None:
        """Before a read, with no lock while the generation is the one seen (decision 7).
        Inside the store's own open batch nothing refreshes; a closed store answers nothing."""
        if self._in_batch:
            return
        self._lock_of()
        if self._journal():
            self._finish_if_free()
            return
        if self._current():
            return
        with self._lock_of().shared():
            # A writer that died between the two looks left its journal: finished below.
            died = self._journal()
            if not died:
                self._stale = True
                seen = self._repos.generation()
                self._load(write_index=False)
                self._seen = seen
                self._stale = False
        if died:
            self._finish_if_free()

    def _finish_if_free(self) -> None:
        """A read that found a journal: one try at the exclusive lock. Got, the journal's batch
        is finished or undone and memory loaded again; not got, a writer is at work, and the
        read answers from the state it has."""
        with ExitStack() as held:
            refused: StoreError | None = None
            try:
                held.enter_context(self._lock_of().exclusive(timeout=0))
            except StoreError as exc:
                refused = exc
            if refused is not None:
                if str(refused) == LOCKED:
                    return  # a writer is at work
                raise refused
            self._reload()

    def _lock_of(self) -> StoreLock:
        """The store's lock; CLOSED once the store is closed."""
        if self._lock is None:
            raise StoreError(CLOSED)
        return self._lock

    def _generation_seen(self) -> None:
        """After this store's own commit, once its memory batch has exited cleanly and still
        under the exclusive lock: the generation it raised is the one its memory is of (ruling
        PF-12). A generation that cannot be read leaves the store stale, so the next access
        loads again (and fails closed) rather than this write, which stands, raising."""
        try:
            self._seen = self._repos.generation()
        except StoreError:
            self._stale = True

    # --- committing ----------------------------------------------------------------------

    def _plan(self) -> _Plan:
        """The batch's commit, computed from the memory store's snapshot. CANNOT_HOLD, raised
        outside every handler, for a file the load would refuse."""
        snapshot = self._state.snapshot()
        name = batch_name(next_sequence(self._names), secrets.token_hex(4))
        held: tuple[TreeNames, dict[str, str], dict[str, str]] | None = None
        try:
            names = extend_names(self._names, snapshot, name)
            after = tree_files(snapshot, names=names, meta=self._tree_meta)
            writes = {path: text for path, text in after.items() if self._files.get(path) != text}
            layout.check_files(writes)  # read from the module: its size cap is read at each call
            held = (names, after, writes)
        except (ValueError, RecursionError):
            held = None
        if held is None:
            raise StoreError(CANNOT_HOLD)
        names, after, writes = held
        claims = {item.core.id: item.core.claim for item in snapshot.items}
        written = {
            item_id: claims[item_id]
            for item_id in (
                layout.parse_item(writes[path]).core.id for path in layout.item_paths(writes)
            )
        }
        return _Plan(
            name=name,
            names=names,
            after=after,
            writes=writes,
            deletes=sorted(set(self._files) - set(after)),
            written=written,
            items=frozenset(claims),
            claims=claims,
        )

    def _drop_changed(self, plan: _Plan) -> None:
        """Before the commit: drop the index row of every item the batch removed or whose file
        it writes. A row dropped for a batch that then fails is embedded again at a load.

        A file the drop cannot use (`INDEX_FAILED`) is rebuilt here, under the exclusive lock
        the write holds (ruling FW-2), so a corrupt index never blocks a write, a forget
        included: the new file is empty, so no dropped row survives, and it is refilled with
        the vectors memory holds for the items the batch leaves as they were. A refill that
        fails leaves the empty file, whose missing rows a load embeds again. `INDEX_FAILED`,
        and no commit, when the rebuild itself fails."""
        index = self._vector_index()
        kept = plan.items - plan.written.keys()
        failed = False
        try:
            index.replace({}, keep=kept)
        except StoreError as exc:  # ruling T6-2: INDEX_FAILED is all replace raises
            if str(exc) != INDEX_FAILED:
                raise
            failed = True
        if not failed:
            return
        index.rebuild()
        secret = self._state.get_meta().secret
        held = self._state.vectors()
        rows = {
            item_id: (claim_tag(secret, plan.claims[item_id]), held[item_id]) for item_id in kept
        }
        try:
            index.replace(rows, keep=kept)
        except StoreError as exc:
            if str(exc) != INDEX_FAILED:
                raise

    def _rows(self, plan: _Plan) -> dict[str, tuple[str, list[float]]]:
        """The index rows of the items whose file the plan writes, computed before the
        commit, so nothing after a commit that stands needs the memory store."""
        if not plan.written:
            return {}
        key = self._state.get_meta().secret
        held = self._state.vectors()
        return {
            item_id: (claim_tag(key, claim), held[item_id])
            for item_id, claim in plan.written.items()
        }

    def _commit(self, plan: _Plan, secret: str | None, *, rewrite: bool = False) -> bool:
        """Commit the plan, as a rewrite of every repository it touches when `rewrite` (and
        always when it deletes a path); whether it stands. Once it does, only the store's view
        of the files changes here: nothing may raise between a commit that stands and the
        memory batch's clean exit."""
        if not self._repos.commit(
            plan.name, plan.writes, plan.deletes, at=self._clock(), secret=secret, rewrite=rewrite
        ):
            return False
        self._files, self._names = plan.after, plan.names
        return True

    def _update_index(self, plan: _Plan, rows: dict[str, tuple[str, list[float]]]) -> None:
        """After the memory batch has exited (ruling T7-3): the index takes the rows of the
        items the batch wrote. A failure is dropped: those rows were dropped before the commit
        and are embedded again at the next load."""
        if not rows:
            return
        try:
            self._vector_index().replace(rows, keep=plan.items)
        except StoreError as exc:  # ruling T6-2: INDEX_FAILED is all replace raises
            if str(exc) != INDEX_FAILED:
                raise

    @contextmanager
    def batch(self) -> Iterator[None]:
        """One commit for every mutating call inside the block (see Store.batch), under the
        store's lock and the exclusive `StoreLock` from before its first read to after its
        commit. A batch that changes no file commits nothing; one in which a call of
        `REMOVERS` ran commits as a rewrite (decision 8). With a remote it synchronises first,
        keeps the remote's lock to its end, and pushes once its commit stands (rule 9)."""
        with self._batch(export=False):
            yield

    @contextmanager
    def _batch(self, *, export: bool) -> Iterator[None]:
        """`batch()`; with `export`, the block is the export's own audit row (ruling
        M5b2b-R3-1), which a blocked store commits locally and never pushes."""
        with self._mutex:
            if self._in_batch:
                raise StoreError("batches do not nest")
            with self._lock_of().exclusive():
                self._refresh_write()
                with self._synchronised(write=True, export=export) as online:
                    self._in_batch = True
                    committing = False
                    landed: tuple[_Plan, dict[str, tuple[str, list[float]]]] | None = None
                    try:
                        with self._state.batch():
                            yield
                            plan = self._plan()
                            if export and read_sync(self._root).blocked is not None:
                                self._only_the_export_row(plan)
                            if plan.writes or plan.deletes:
                                rows = self._rows(plan)
                                self._drop_changed(plan)
                                committing = True
                                # Ruling T7-3: from here until the memory batch exits cleanly,
                                # memory and disk may disagree; a BaseException leaves it stale.
                                self._stale = True
                                if self._commit(plan, None, rewrite=self._removing):
                                    landed = (plan, rows)
                        self._stale = False
                    except Exception:
                        # The memory store rolled back; the batch may stand on disk (decision
                        # 14). A BaseException leaves the journal, and the store stale, instead.
                        self._in_batch = False
                        if committing:
                            self._reload()
                        raise
                    finally:
                        self._in_batch = False
                        self._removing = False  # the batch's mark, whatever its outcome
                    if landed is not None:
                        self._generation_seen()
                        self._update_index(*landed)
                        if online:
                            self._push_written()

    def _only_the_export_row(self, plan: _Plan) -> None:
        """On a blocked store, StoreError(DIVERGED), raised inside the memory batch so nothing
        is committed, unless the plan writes exactly one new path, its own
        `records/audit/<batch>.jsonl`, and deletes none (ruling M5b2b-R3-1)."""
        row = f"records/audit/{plan.name}.jsonl"
        if plan.deletes or set(plan.writes) != {row} or row in self._files:
            raise StoreError(DIVERGED)

    def append_audit(self, event: AuditEvent) -> None:
        """The memory store's `append_audit`, inside the store's open batch, else as a batch of
        its own. Outside a batch, an `export` row is the one write a blocked store takes
        (ruling M5b2b-R3-1, the first step of `kb export`, `kb store reclone`, `kb import`):
        committed locally, never pushed while the store is blocked, `blocked` and `last` kept.
        Inside an open batch it is the batch's, which a blocked store refused at its entry."""
        with self._mutex:
            if self._in_batch:
                self._state.append_audit(event)
                return
            with self._batch(export=event.action == "export"):
                self._state.append_audit(event)

    setattr(append_audit, "mutates", True)  # noqa: B010 - as `_write` marks its methods

    def restore(self, snapshot: StoreSnapshot, *, actor: str, secret: str | None = None) -> None:
        """The memory store's restore, then one commit carrying the secret. It runs outside
        the memory store's batch and is no open batch of this store (ruling PF-11). It holds
        the exclusive `StoreLock` from before its first read to after its commit. With a remote
        it synchronises first and pushes once its commit stands, the new secret's check with
        it (rule 9)."""
        with self._mutex:
            if self._in_batch:
                raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
            with self._lock_of().exclusive():
                self._refresh_write()
                with self._synchronised(write=True) as online:
                    landed: tuple[_Plan, dict[str, tuple[str, list[float]]]] | None = None
                    try:
                        self._state.restore(snapshot, actor=actor, secret=secret)
                        # The memory store is ahead of the disk until the commit stands (T7-3).
                        self._stale = True
                        plan = self._plan()
                        rows = self._rows(plan)
                        self._drop_changed(plan)
                        if self._commit(plan, secret):
                            landed = (plan, rows)
                    except Exception:
                        self._reload()
                        raise
                    self._stale = False
                    if landed is not None:
                        self._generation_seen()
                        self._update_index(*landed)
                        if online:
                            self._push_written()

    # --- the rest of the protocol --------------------------------------------------------

    @contextmanager
    def _acting_for(self, person_id: str | None) -> Iterator[None]:
        with self._mutex, self._state.acting_for(person_id):
            yield

    def acting_for(self, person_id: str | None) -> AbstractContextManager[None]:
        return self._acting_for(person_id)

    def close(self) -> None:
        """Close the vector index and the lock, whose flock goes with its descriptor; a second
        call does nothing (it closes no descriptor twice). The remote's `RemoteSet` holds no
        descriptor outside a `held()` block, so it has nothing to close."""
        with self._mutex:
            if self._index is not None:
                self._index.close()
            if self._lock is not None:
                # The number may be given out again. Never read from the lock: one broken by a
                # failed release has no descriptor left (`fileno` is a ValueError).
                self._git.hold = None
                self._git.also_hold = None
                if self._remote_git is not None:
                    self._remote_git.also_hold = None
                self._lock.close()
                self._lock = None
            self._state.close()

    @property
    def capabilities(self) -> Capabilities:
        # Decision 13: information only; the rewrite is the commit path's own duty.
        return Capabilities(vector_search=True, row_level_security=False, history_rewrite=True)

    put_candidate = _write(MemoryStore.put_candidate)
    edit_candidate = _write(MemoryStore.edit_candidate)
    list_candidates = _read(MemoryStore.list_candidates)
    list_expired = _read(MemoryStore.list_expired)
    discard_candidate = _write(MemoryStore.discard_candidate)
    approve = _write(MemoryStore.approve)
    insert = _write(MemoryStore.insert)
    merge = _write(MemoryStore.merge)
    unmerge = _write(MemoryStore.unmerge)
    update_state = _write(MemoryStore.update_state)
    link = _write(MemoryStore.link)
    unlink = _write(MemoryStore.unlink)
    update_question = _write(MemoryStore.update_question)
    get = _read(MemoryStore.get)
    search = _read(MemoryStore.search)
    neighbours = _read(MemoryStore.neighbours)
    history = _read(MemoryStore.history)
    list_items = _read(MemoryStore.list_items)
    find_by_content_hash = _read(MemoryStore.find_by_content_hash)
    list_questions = _read(MemoryStore.list_questions)
    forget = _write(MemoryStore.forget)
    items_of_person = _read(MemoryStore.items_of_person)
    merged_sources_of_person = _read(MemoryStore.merged_sources_of_person)
    corroborations_of_person = _read(MemoryStore.corroborations_of_person)
    votes_of = _read(MemoryStore.votes_of)
    delete_vote = _write(MemoryStore.delete_vote)
    delete_notices_to = _write(MemoryStore.delete_notices_to)
    delete_person = _write(MemoryStore.delete_person)
    is_erased = _read(MemoryStore.is_erased)
    erased_person_ids = _read(MemoryStore.erased_person_ids)
    mark_erased = _write(MemoryStore.mark_erased)
    delete_key = _write(MemoryStore.delete_key)
    get_cursor = _read(MemoryStore.get_cursor)
    set_cursor = _write(MemoryStore.set_cursor)
    query_audit = _read(MemoryStore.query_audit)
    put_tombstone = _write(MemoryStore.put_tombstone)
    has_tombstone = _read(MemoryStore.has_tombstone)
    tombstones_since = _read(MemoryStore.tombstones_since)
    get_meta = _read(MemoryStore.get_meta)
    snapshot = _read(MemoryStore.snapshot)
    counts_by_status = _read(MemoryStore.counts_by_status)
    put_person = _write(MemoryStore.put_person)
    get_person = _read(MemoryStore.get_person)
    list_persons = _read(MemoryStore.list_persons)
    put_key = _write(MemoryStore.put_key)
    get_key = _read(MemoryStore.get_key)
    list_keys = _read(MemoryStore.list_keys)
    revoke_key = _write(MemoryStore.revoke_key)
    put_token = _write(MemoryStore.put_token)
    get_token = _read(MemoryStore.get_token)
    list_tokens = _read(MemoryStore.list_tokens)
    revoke_token = _write(MemoryStore.revoke_token)
    open_dispute = _write(MemoryStore.open_dispute)
    update_dispute = _write(MemoryStore.update_dispute)
    close_dispute = _write(MemoryStore.close_dispute)
    get_dispute = _read(MemoryStore.get_dispute)
    list_disputes = _read(MemoryStore.list_disputes)
    record_vote = _write(MemoryStore.record_vote)
    clear_votes = _write(MemoryStore.clear_votes)
    list_votes = _read(MemoryStore.list_votes)
    flagged_votes = _read(MemoryStore.flagged_votes)
    put_notice = _write(MemoryStore.put_notice)
    get_notice = _read(MemoryStore.get_notice)
    list_notices = _read(MemoryStore.list_notices)
    dismiss_notice = _write(MemoryStore.dismiss_notice)
    notices_for = _read(MemoryStore.notices_for)
    delete_notices_for = _write(MemoryStore.delete_notices_for)
    put_source_state = _write(MemoryStore.put_source_state)
    get_source_state = _read(MemoryStore.get_source_state)
    list_source_states = _read(MemoryStore.list_source_states)
    put_message = _write(MemoryStore.put_message)
    get_message = _read(MemoryStore.get_message)
    list_messages = _read(MemoryStore.list_messages)
    count_messages = _read(MemoryStore.count_messages)
    count_message_errors = _read(MemoryStore.count_message_errors)
    put_needs_review = _write(MemoryStore.put_needs_review)
    list_needs_review = _read(MemoryStore.list_needs_review)
    delete_needs_review = _write(MemoryStore.delete_needs_review)
    links_to = _read(MemoryStore.links_to)
    delete_item = _write(MemoryStore.delete_item)
    items_signed_by = _read(MemoryStore.items_signed_by)
    live_items_flagged = _read(MemoryStore.live_items_flagged)
    merged_entries_by_key = _read(MemoryStore.merged_entries_by_key)
    merged_entry = _read(MemoryStore.merged_entry)


if TYPE_CHECKING:

    def _is_a_store(store: GitStore) -> Store:
        return store
