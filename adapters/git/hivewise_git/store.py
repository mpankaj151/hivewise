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
"""

from __future__ import annotations

import os
import re
import secrets
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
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
from hivewise_core.records import KBMeta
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
from hivewise_git.repos import (
    CANNOT_WRITE,
    DAMAGED,
    JOURNAL,
    LOCAL,
    SECRET,
    RepoSet,
    _read_file,
    _reading,
    durable,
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
        git = git if git is not None else Git(root / LOCAL / "home")
        if git.hold is not None:
            # Another open store's lock (ruling T8-3): taking the Git over would send its gits
            # out without that lock's descriptor. Refused before anything is made.
            raise StoreError(CANNOT_WRITE)
        self._git = git
        git.check_version()  # before anything is made: `git version` needs no home
        _make_root(root)  # open steps (2) to (4): no lock yet, since `local/` holds it
        self._lock = StoreLock(root / LOCK, timeout=lock_timeout)
        git.hold = self._lock.fileno()  # every git from here on inherits the lock
        self._repos = RepoSet(root, git)
        try:
            with self._lock.exclusive():
                self._repos.recover()
                # After recover(): a first open that died is undone, its root `.git` with it.
                if self._repos.unborn("") and not self._repos.read():
                    self._first_commit()
                self._load()
                self._seen = self._repos.generation()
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
        if embedded and write_index:
            held = self._state.vectors()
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
        `REMOVERS` ran commits as a rewrite (decision 8)."""
        with self._mutex:
            if self._in_batch:
                raise StoreError("batches do not nest")
            with self._lock_of().exclusive():
                self._refresh_write()
                self._in_batch = True
                committing = False
                landed: tuple[_Plan, dict[str, tuple[str, list[float]]]] | None = None
                try:
                    with self._state.batch():
                        yield
                        plan = self._plan()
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
                    # The memory store rolled back; the batch may stand on disk (decision 14).
                    # A BaseException leaves the journal, and the store stale, instead.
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

    def restore(self, snapshot: StoreSnapshot, *, actor: str, secret: str | None = None) -> None:
        """The memory store's restore, then one commit carrying the secret. It runs outside
        the memory store's batch and is no open batch of this store (ruling PF-11). It holds
        the exclusive `StoreLock` from before its first read to after its commit."""
        with self._mutex:
            if self._in_batch:
                raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
            with self._lock_of().exclusive():
                self._refresh_write()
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

    # --- the rest of the protocol --------------------------------------------------------

    @contextmanager
    def _acting_for(self, person_id: str | None) -> Iterator[None]:
        with self._mutex, self._state.acting_for(person_id):
            yield

    def acting_for(self, person_id: str | None) -> AbstractContextManager[None]:
        return self._acting_for(person_id)

    def close(self) -> None:
        """Close the vector index and the lock, whose flock goes with its descriptor; a second
        call does nothing (it closes no descriptor twice)."""
        with self._mutex:
            if self._index is not None:
                self._index.close()
            if self._lock is not None:
                # The number may be given out again. Never read from the lock: one broken by a
                # failed release has no descriptor left (`fileno` is a ValueError).
                self._git.hold = None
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
    append_audit = _write(MemoryStore.append_audit)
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
