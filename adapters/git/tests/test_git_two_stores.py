"""Two `GitStore`s on one directory, in two threads of one process: each `StoreLock` is its own
open file description of `local/lock`, so their flocks exclude each other as two processes'
do. A writer holds the lock exclusive; a reader loads under it shared only when the generation
moved, and a journal it finds is finished only by a reader that gets the lock at once."""

import errno
import fcntl
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.lock
from hivewise_core.errors import ErasedPerson, StoreError
from hivewise_core.ingest_context import tombstoned
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable.layout import BATCH_NAME
from hivewise_core.records import Person
from hivewise_core.schema import Status, new_item_id
from hivewise_core.store import SEARCH_MAX, SearchQuery
from hivewise_core.testing.factories import BOB_PERSON, SOLO, FakeClock, make_item
from hivewise_core.testing.portability import (
    forgotten_claim,
    keyed_under_secret_of,
    restore_under_secret_of,
    same_secret,
    seed_everything,
)
from hivewise_git.git import Done, Git, GitError
from hivewise_git.lock import LOCK, LOCKED, StoreLock
from hivewise_git.repos import CANNOT_WRITE, DAMAGED, JOURNAL, LOCAL, RepoSet
from hivewise_git.store import CLOSED, GitStore
from hivewise_git.testing import CrashingGit, _corrupt_page, _Crash, _within

HAL = Person(person_id="p8", display_name="Hal")
SCOPE = "scopes/team/platform"
GUARD = 60.0  # seconds a test may run before the timer guard fails it
_AUDIT = re.compile(rf"(?:.+/)?audit/(?P<batch>{BATCH_NAME})\.jsonl")


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder(16)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def _pair(tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock) -> tuple[GitStore, GitStore]:
    """Two stores on one root, opened on the test thread. Each waits for the lock as long as
    the timer guard lets a test run (ruling T8-2), so a loaded machine slows a test but never
    fails it with LOCKED."""
    root = tmp_path / "kb"
    return (
        GitStore(root, embedder, clock=clock, lock_timeout=GUARD),
        GitStore(root, embedder, clock=clock, lock_timeout=GUARD),
    )


def _killed_in_moving(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, item: Any
) -> GitStore:
    """A store that died in a two-repository batch (item, then HAL) at its second
    `update-ref`, its journal left saying `moving`, its lock released as a dead process's
    is. Returns the store, closed."""
    armed: dict[str, int] = {}

    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        return bool(armed) and args[0] == "update-ref" and count - armed["base"] == 2

    crashing = CrashingGit(tmp_path / "home", _Crash(), when)
    a = GitStore(tmp_path / "kb", embedder, clock=clock, git=crashing)
    armed["base"] = crashing.counts.get("update-ref", 0)
    with pytest.raises(_Crash), a.batch():
        a.insert([item], actor="ingest")
        a.put_person(HAL, actor="admin")
    a.close()
    return a


def _in_thread[T](action: Callable[[], T]) -> T:
    """`action()` run in another thread and joined; its error raised here."""
    out: dict[str, Any] = {}

    def run() -> None:
        try:
            out["value"] = action()
        except BaseException as exc:  # handed to the test thread
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join()
    if "error" in out:
        raise out["error"]
    value: T = out["value"]
    return value


def _audit_pairs(root: Path) -> list[tuple[str, int]]:
    """The (batch name, n) of every audit row of every audit file on disk."""
    files = RepoSet(root, Git(root / "local" / "home")).read()
    pairs: list[tuple[str, int]] = []
    for path, text in files.items():
        found = _AUDIT.fullmatch(path)
        if found is None:
            continue
        for line in text.splitlines():
            pairs.append((found["batch"], int(json.loads(line)["n"])))
    return pairs


class _HookedGit(Git):
    """A `Git` that calls `hook` after the first `update-ref` it runs once armed."""

    def __init__(self, home: Path, hook: Callable[[], None]) -> None:
        super().__init__(home)
        self.hook = hook
        self.armed = False
        self.moves = 0

    def run(self, repo: Path, *args: str, **kwargs: Any) -> Done:
        done = super().run(repo, *args, **kwargs)
        if self.armed and args[0] == "update-ref":
            self.moves += 1
            if self.moves == 1:
                self.hook()
        return done


class _Counting(FakeEmbedder):
    """A FakeEmbedder that records every text it embeds."""

    def __init__(self, dimension: int) -> None:
        super().__init__(dimension)
        self.texts: list[str] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return super().embed(texts)


def test_a_second_store_sees_the_firsts_writes(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    with _within(GUARD):
        a, b = _pair(tmp_path, embedder, clock)
        item = make_item(claim="Deploys are tagged on Monday.")
        a.insert([item], actor="ingest")
        assert b.get(item.core.id, SOLO) is not None
        vector = FakeEmbedder(16).embed([item.core.claim])[0]
        hits = b.search(SearchQuery(vector=vector, k=SEARCH_MAX, statuses=set(Status)), SOLO)
        assert [hit.item.core.id for hit in hits if hit.vector_rank == 1] == [item.core.id]
        b.put_person(BOB_PERSON, actor="admin")
        assert a.get_person("p2") == BOB_PERSON
        a.delete_person("p2", actor="admin")
        assert b.is_erased("p2") is True
        with pytest.raises(ErasedPerson):  # R10-1, across stores
            b.put_person(BOB_PERSON, actor="admin")
        assert a.snapshot() == b.snapshot()
    a.close()
    b.close()


def test_two_stores_writing_at_once_lose_nothing(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    start = threading.Barrier(2)
    errors: list[BaseException] = []

    def put(store: GitStore, tag: str) -> None:
        try:
            start.wait()
            for n in range(25):
                claim = f"Candidate {n} of {tag}."
                store.put_candidate(make_item(Status.CANDIDATE, id=new_item_id(), claim=claim))
        except BaseException as exc:  # handed to the test thread
            errors.append(exc)

    with _within(4 * GUARD):
        a, b = _pair(tmp_path, embedder, clock)
        threads = [
            threading.Thread(target=put, args=(s, t), daemon=True) for s, t in ((a, "a"), (b, "b"))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        third = GitStore(tmp_path / "kb", embedder, clock=clock)
        listed = third.list_candidates("p1")
        assert len(listed) == 50
        assert len({item.core.id for item in listed}) == 50
        assert [event.action for event in third.snapshot().audit].count("put_candidate") == 50
        # Each writer still sees every candidate: none wrote over a view the other had moved.
        assert len(a.list_candidates("p1")) == len(b.list_candidates("p1")) == 50
        assert a.snapshot() == b.snapshot() == third.snapshot()
    pairs = _audit_pairs(tmp_path / "kb")
    assert len(pairs) == 50  # control: every row was found in an audit file
    assert len(set(pairs)) == len(pairs)
    # One batch a sequence number: each batch was named after the one before it on disk.
    sequences = [int(batch.split("-")[0]) for batch in {batch for batch, _ in pairs}]
    assert len(sequences) == len(set(sequences)) == 50
    a.close()
    b.close()
    third.close()


def test_a_read_during_another_stores_batch_sees_the_store_before_it(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    root = tmp_path / "kb"
    x = make_item()

    def read() -> tuple[bool, float]:
        began = time.monotonic()
        held = b.get(x.core.id, SOLO) is not None
        return held, time.monotonic() - began

    def late_writer() -> None:
        GitStore(root, embedder, clock=clock, lock_timeout=0.2).put_person(HAL, actor="admin")

    with _within(GUARD):
        a, b = _pair(tmp_path, embedder, clock)
        with a.batch():
            a.insert([x], actor="ingest")
            held, took = _in_thread(read)
            assert held is False
            assert took < 1.0
            with pytest.raises(StoreError) as refused:
                _in_thread(late_writer)
            assert str(refused.value) == LOCKED
        assert b.get(x.core.id, SOLO) is not None
        assert b.get_person(HAL.person_id) is None
    a.close()
    b.close()


def test_no_reader_loads_half_a_batch(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "kb"
    item = make_item(claim="Rollbacks need two approvals.")
    # The batch's two records, one in each repository.
    halves = [f"records/persons/{HAL.person_id}.json", f"{SCOPE}/items/{item.core.id}.md"]
    # (records on disk, person held, item held, b's snapshot unchanged, seconds), or what b
    # raised in place of the three answers: kept, so the writer's batch is not cut short by it
    answers: list[tuple[Any, ...]] = []
    before: list[Any] = []
    readers: list[GitStore] = []

    def ask() -> None:
        [b] = readers
        on_disk = sum((root / half).exists() for half in halves)
        began = time.monotonic()
        try:
            person = b.get_person(HAL.person_id) is not None
            found = b.get(item.core.id, SOLO) is not None
            same = b.snapshot() == before[0]
        except Exception as exc:  # recorded, and asserted below
            answers.append((on_disk, type(exc).__name__, str(exc), None, 0.0))
            return
        answers.append((on_disk, person, found, same, time.monotonic() - began))

    hooked = _HookedGit(tmp_path / "home", ask)
    written: list[str] = []
    with _within(GUARD):
        b = GitStore(root, embedder, clock=clock)
        readers.append(b)
        a = GitStore(root, embedder, clock=clock, git=hooked)
        seed = make_item(claim="Platform deploys on Tuesday.")
        a.insert([seed], actor="ingest")  # both repositories are born before the batch
        assert b.get(seed.core.id, SOLO) is not None  # b is current
        before.append(b.snapshot())
        real = a._repos._write_file

        def write_file(path: str, text: str) -> None:
            real(path, text)
            written.append(path)
            if path in halves and not any(half in written[:-1] for half in halves):
                ask()  # after the first of the two records is written into the working tree

        monkeypatch.setattr(a._repos, "_write_file", write_file)
        hooked.armed = True
        with a.batch():
            a.insert([item], actor="ingest")
            a.put_person(HAL, actor="admin")
        # Neither record, and b's view as before the batch, at each hook
        assert [answer[1:4] for answer in answers] == [(False, False, True)] * 2
        # control: the first hook ran before any file was written, the second with one of the
        # two records on disk and not the other
        assert [answer[0] for answer in answers] == [0, 1]
        assert hooked.moves == 2  # control: a two-repository batch
        assert sorted(set(written) & set(halves)) == sorted(halves)
        assert all(answer[4] < 1.0 for answer in answers)  # it did not wait for the writer
        assert b.get_person(HAL.person_id) == HAL
        assert b.get(item.core.id, SOLO) is not None
    a.close()
    b.close()


@pytest.mark.parametrize("command", ["update-ref", "fast-import"])
def test_a_killed_writer_is_finished_by_the_next_open(  # Review Focus 2
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, command: str
) -> None:
    root = tmp_path / "kb"
    armed: dict[str, int] = {}

    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        return bool(armed) and args[0] == command and count - armed["base"] == 2

    crashing = CrashingGit(tmp_path / "home", _Crash(), when)
    item = make_item(claim="Rollbacks need two approvals.")
    stands = command == "update-ref"  # the refs started to move: the batch stands
    with _within(GUARD):
        b = GitStore(root, embedder, clock=clock)
        a = GitStore(root, embedder, clock=clock, git=crashing)
        seed = make_item(claim="Platform deploys on Tuesday.")
        a.insert([seed], actor="ingest")  # both repositories are born before the batch
        assert b.get(seed.core.id, SOLO) is not None  # b is current
        armed["base"] = crashing.counts.get(command, 0)
        with pytest.raises(_Crash), a.batch():
            a.insert([item], actor="ingest")
            a.put_person(HAL, actor="admin")
        a.close()  # its lock released, as a dead process's is
        phase = json.loads((root / JOURNAL).read_text())["phase"]
        assert phase == ("moving" if stands else "staging")  # control: the batch was cut short
        assert (b.get(item.core.id, SOLO) is not None) is stands
        assert (b.get_person(HAL.person_id) == HAL) is stands
        assert not (root / JOURNAL).exists()
        c = GitStore(root, embedder, clock=clock)
        assert (c.get(item.core.id, SOLO) is not None) is stands
        assert (c.get_person(HAL.person_id) == HAL) is stands
        assert b.snapshot() == c.snapshot()
        assert not (root / JOURNAL).exists()
    b.close()
    c.close()


def test_a_store_opened_before_a_restore_keys_by_the_restored_secret(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    root = tmp_path / "kb"
    with _within(GUARD):
        # A kb serve that opened the store before the restore.
        early = GitStore(root, embedder, clock=clock)
        target = GitStore(root, embedder, clock=clock)
    try:
        with _within(GUARD):
            source = MemoryStore(embedder, clock=clock)
            seed_everything(source, clock)
            snap = source.snapshot()
            restore_under_secret_of(target, snap, source)

            blocked = tombstoned(early, forgotten_claim())
            assert blocked
            [a] = [
                item for item in snap.items if item.core.claim == "Deploys are tagged on Monday."
            ]
            early.forget(a.core.id, actor="p1")
            found = target.has_tombstone(keyed_under_secret_of(source, a, "person:p1")) is not None
            assert found
            same = same_secret(early, source)
            assert same
    finally:
        early.close()
        target.close()


def test_the_lock_excludes_and_shares(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    path = tmp_path / "lock"
    one, two = StoreLock(path, timeout=0.2), StoreLock(path, timeout=0.2)
    with _within(GUARD):
        with one.shared(), two.shared():
            pass  # both shared at once
        with one.shared():
            began = time.monotonic()
            with pytest.raises(StoreError) as refused, two.exclusive():
                pass
            took = time.monotonic() - began
        assert str(refused.value) == LOCKED
        assert 0.2 <= took < 5.0
        # control: with the shared lock gone, it is free; and held, it excludes a shared one
        with two.exclusive(), pytest.raises(StoreError) as excluded, one.shared():
            pass
        assert str(excluded.value) == LOCKED
        with one.exclusive(), one.exclusive(), one.shared():
            pass
        with one.shared(), pytest.raises(StoreError):
            one.exclusive()
        with one.exclusive():  # nothing above left a flock held
            pass
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    one.close()
    one.close()
    two.close()

    with _within(GUARD):
        store = GitStore(tmp_path / "kb", embedder, clock=clock)
    assert store._lock is not None
    assert store._git.hold == store._lock.fileno()
    assert stat.S_IMODE(os.stat(tmp_path / "kb" / LOCK).st_mode) == 0o600
    held = store._lock.fileno()
    store.close()
    (tmp_path / "other").write_bytes(b"")
    opened: list[int] = []
    while held not in opened and len(opened) < 32:
        opened.append(os.open(tmp_path / "other", os.O_RDONLY))
    try:
        assert held in opened  # control: the lock's descriptor number was given out again
        store.close()
        for fd in opened:
            os.fstat(fd)  # still open
    finally:
        for fd in opened:
            os.close(fd)


def test_a_hard_linked_lock_is_damage_and_left_as_it_was(tmp_path: Path) -> None:
    # Ruling T5-1: a second name for the lock file is refused before its mode is touched.
    target = tmp_path / "elsewhere"
    target.write_bytes(b"kept\n")
    target.chmod(0o755)
    path = tmp_path / "kb" / LOCK
    path.parent.mkdir(parents=True)
    os.link(target, path)
    with pytest.raises(StoreError) as refused:
        StoreLock(path, timeout=0)
    quoted = str(tmp_path) in str(refused.value)
    assert not quoted
    assert str(refused.value) == DAMAGED
    assert refused.value.__context__ is None  # raised outside every handler
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o755
    assert target.read_bytes() == b"kept\n"
    os.unlink(path)
    lock = StoreLock(path, timeout=0)  # control: a lock file of one name is taken
    try:
        with lock.exclusive():
            pass
    finally:
        lock.close()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.parametrize("kind", ["shared", "exclusive"])
@pytest.mark.parametrize("failing", ["take", "release"])
def test_a_flock_error_is_a_fixed_phrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str, kind: str
) -> None:
    path = tmp_path / "lock"
    real = fcntl.flock

    def flock(fd: int, operation: int) -> None:
        if (operation == fcntl.LOCK_UN) == (failing == "release"):
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK), str(path))
        real(fd, operation)

    def held(lock: StoreLock) -> AbstractContextManager[None]:
        return lock.shared() if kind == "shared" else lock.exclusive()

    lock = StoreLock(path, timeout=0.2)
    monkeypatch.setattr(fcntl, "flock", flock)
    with _within(GUARD):
        with pytest.raises(StoreError) as refused, held(lock):
            pass
        assert str(refused.value) == CANNOT_WRITE  # a fixed phrase, never the path
        assert refused.value.__context__ is None  # raised outside every handler
        assert refused.value.__cause__ is None
        if failing == "release":
            # A failed release breaks the lock for good, so a new one takes it here.
            fresh = StoreLock(path, timeout=0.2)
            with pytest.raises(RuntimeError), held(fresh):  # the block's own error wins
                raise RuntimeError("the block failed")
            fresh.close()
        monkeypatch.undo()
        lock.close()  # a second close of a broken lock closes nothing
        with held(StoreLock(path, timeout=0.2)):  # control: the real flock works here
            pass


def test_a_store_on_a_system_whose_flock_fails_is_refused(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def flock(fd: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    monkeypatch.setattr(fcntl, "flock", flock)
    with _within(GUARD), pytest.raises(StoreError) as refused:
        GitStore(tmp_path / "kb", embedder, clock=clock)
    assert str(refused.value) == CANNOT_WRITE
    assert refused.value.__context__ is None


def test_a_write_finishes_a_dead_writers_journal(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # the Task 7 carry: a write recovers first, under its lock, and does not fail once
    root = tmp_path / "kb"
    item = make_item(claim="Rollbacks need two approvals.")
    other = make_item(claim="Builds are cached for a day.")
    with _within(GUARD):
        b = GitStore(root, embedder, clock=clock)
        seed = make_item(claim="Platform deploys on Tuesday.")
        b.insert([seed], actor="ingest")  # both repositories are born before the batch
        _killed_in_moving(tmp_path, embedder, clock, item)
        assert json.loads((root / JOURNAL).read_text())["phase"] == "moving"  # control
        assert b._current()  # control: no generation was raised, so only the journal tells
        b.insert([other], actor="ingest")  # a write, not a read, finds the journal first
        assert not (root / JOURNAL).exists()
        assert b._state.get(item.core.id, SOLO) is not None  # memory, not a read's refresh
        assert b._state.get_person(HAL.person_id) == HAL
        assert b._state.get(other.core.id, SOLO) is not None
        fresh = GitStore(root, embedder, clock=clock)
        assert fresh.get(item.core.id, SOLO) is not None
        assert fresh.get(other.core.id, SOLO) is not None
        assert fresh.snapshot() == b.snapshot()
    fresh.close()
    b.close()


def test_a_stale_store_loads_before_it_reads(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:  # the Task 7 carry: `_stale` is stale to a read, with no journal and no new generation
    root = tmp_path / "kb"
    armed: dict[str, int] = {}

    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        return bool(armed) and args[0] == "fast-import" and count - armed["base"] == 1

    failing = CrashingGit(tmp_path / "home", GitError("fast-import", 1), when)

    def damaged() -> dict[str, str]:
        raise StoreError(DAMAGED)

    with _within(GUARD):
        store = GitStore(root, embedder, clock=clock, git=failing)
        store.insert([make_item(claim="Platform deploys on Tuesday.")], actor="ingest")
        real = store._repos.read
        armed["base"] = failing.counts.get("fast-import", 0)
        monkeypatch.setattr(store._repos, "read", damaged)
        # The commit fails before its refs move; the reload after it fails too.
        with pytest.raises(StoreError) as failed:
            store.put_person(HAL, actor="admin")
        assert str(failed.value) == DAMAGED
        armed.clear()
        assert store._stale  # control
        assert not (root / JOURNAL).exists()  # control: no journal sends the read to a reload
        assert store._repos.generation() == store._seen  # control: nor does the generation
        with pytest.raises(StoreError) as refused:  # the read loads, and fails closed
            store.get_person(HAL.person_id)
        assert str(refused.value) == DAMAGED
        monkeypatch.setattr(store._repos, "read", real)
        assert store.get_person(HAL.person_id) is None
        assert not store._stale  # the read's load cleared it
    store.close()


def test_a_shared_load_leaves_the_vector_index_as_it_is(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # ruling T8-1
    root = tmp_path / "kb"
    index = root / LOCAL / "vectors.sqlite"
    item = make_item(claim="Deploys are tagged on Monday.")
    vector = FakeEmbedder(16).embed([item.core.claim])[0]
    query = SearchQuery(vector=vector, k=SEARCH_MAX, statuses=set(Status))
    with _within(GUARD):
        a, b = _pair(tmp_path, embedder, clock)
        a.insert([item], actor="ingest")  # the generation moves: b's next read loads
        _corrupt_page(index)
        kept, inode = index.read_bytes(), index.stat().st_ino
        assert b.get(item.core.id, SOLO) is not None
        assert b._seen == b._repos.generation()  # control: b loaded, under the shared lock
        assert (index.read_bytes(), index.stat().st_ino) == (kept, inode)
        # the vector the index could not give was embedded in memory
        hits = b.search(query, SOLO)
        assert [hit.item.core.id for hit in hits if hit.vector_rank == 1] == [item.core.id]
        a.close()
        b.close()
        c = GitStore(root, embedder, clock=clock)  # an open holds the exclusive lock
        assert index.read_bytes() != kept  # control: the file was corrupt, and is rebuilt
        c.close()


def test_a_reader_stops_embedding_after_a_writers_rebuild(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # the parked carry: a reader's index follows the file a writer's rebuild made
    root = tmp_path / "kb"
    index = root / LOCAL / "vectors.sqlite"
    item = make_item(claim="Deploys are tagged on Monday.")
    other = make_item(claim="Rollbacks need two approvals.")
    third = make_item(claim="Pagers are tested every Friday.")
    vector = FakeEmbedder(16).embed([item.core.claim])[0]
    query = SearchQuery(vector=vector, k=SEARCH_MAX, statuses=set(Status))
    counting = _Counting(16)
    with _within(GUARD):
        a = GitStore(root, embedder, clock=clock, lock_timeout=GUARD)
        b = GitStore(root, counting, clock=clock, lock_timeout=GUARD)
        a.insert([item, other], actor="ingest")
        assert b.get(item.core.id, SOLO) is not None  # b's first reload
        assert b._seen == b._repos.generation()  # control: b loaded
        embedded = len(counting.texts)
        inode = index.stat().st_ino
        _corrupt_page(index)
        a.forget(other.core.id, actor="p1")  # ruling FW-2: the write rebuilds and refills
        assert index.stat().st_ino != inode  # control: a new file stands at the path
        assert b.get(item.core.id, SOLO) is not None  # b loads again, under the shared lock
        assert b._seen == b._repos.generation()  # control: b loaded
        hits = b.search(query, SOLO)
        assert [hit.item.core.id for hit in hits if hit.vector_rank == 1] == [item.core.id]
        a.insert([third], actor="ingest")
        assert b.get(third.core.id, SOLO) is not None
        assert b._seen == b._repos.generation()  # control: b loaded
        assert len(counting.texts) == embedded  # every vector came from the rebuilt index
    a.close()
    b.close()


def test_a_failed_unlock_does_not_keep_the_lock(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:  # the parked carry: a descriptor whose LOCK_UN failed may still hold its flock
    path = tmp_path / "lock"
    real = fcntl.flock
    armed = [True]
    failed: list[int] = []

    def flock(fd: int, operation: int) -> None:
        # The first LOCK_UN once armed, never keyed by descriptor: a's closed one is given out
        # again, so b's has the same number.
        if operation == fcntl.LOCK_UN and armed[0] and not failed:
            failed.append(operation)
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        real(fd, operation)

    a = StoreLock(path)
    monkeypatch.setattr(hivewise_git.lock.fcntl, "flock", flock)
    with _within(GUARD), pytest.raises(StoreError) as refused, a.exclusive():
        pass
    assert str(refused.value) == CANNOT_WRITE
    assert failed  # control: the release did fail
    b = StoreLock(path, timeout=0)
    with _within(5), b.exclusive():  # free at once: one try
        pass
    for take in (a.exclusive, a.shared):
        with _within(GUARD), pytest.raises(StoreError) as broken, take():
            pass
        message = str(broken.value)
        quoted = str(path) in message or path.name in message
        assert not quoted
        assert message == CANNOT_WRITE
        assert broken.value.__context__ is None
    with pytest.raises(ValueError):
        a.fileno()
    a.close()
    b.close()

    failed.clear()
    armed[0] = False  # the open's own release is a real one
    with _within(GUARD):
        store = GitStore(tmp_path / "kb", embedder, clock=clock)
        assert store._lock is not None
        armed[0] = True
        with pytest.raises(StoreError) as refused, store._lock.exclusive():
            pass
        assert str(refused.value) == CANNOT_WRITE
        assert failed  # control: this lock's release failed too
        store.close()
        store.close()
    assert store._git.hold is None


def test_a_closed_store_answers_nothing(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    root = tmp_path / "kb"
    item = make_item(claim="Rollbacks need two approvals.")
    with _within(GUARD):
        b = GitStore(root, embedder, clock=clock)
        seed = make_item(claim="Platform deploys on Tuesday.")
        b.insert([seed], actor="ingest")
        b.close()
        with pytest.raises(StoreError) as closed:
            b.get(seed.core.id, SOLO)
        assert str(closed.value) == CLOSED
        # With a journal on disk: the read's one try at the lock is not LOCKED, so it raises.
        _killed_in_moving(tmp_path, embedder, clock, item)
        assert (root / JOURNAL).exists()  # control
        with pytest.raises(StoreError) as closed:
            b.get(item.core.id, SOLO)
        assert str(closed.value) == CLOSED
        with pytest.raises(StoreError) as closed:
            b.put_person(HAL, actor="admin")
        assert str(closed.value) == CLOSED


def test_one_git_serves_one_open_store(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # ruling T8-3
    git = Git(tmp_path / "home")
    with _within(GUARD):
        first = GitStore(tmp_path / "kb", embedder, clock=clock, git=git)
        assert first._lock is not None
        held = first._lock.fileno()
        with pytest.raises(StoreError) as refused:
            GitStore(tmp_path / "other", embedder, clock=clock, git=git)
        assert str(refused.value) == CANNOT_WRITE
        assert not (tmp_path / "other").exists()  # refused before anything is made
        assert git.hold == held  # the first store's lock still travels with its gits
        first.insert([make_item()], actor="ingest")
        first.close()
        assert git.hold is None
        again = GitStore(tmp_path / "other", embedder, clock=clock, git=git)  # free again
        assert again._lock is not None
        assert git.hold == again._lock.fileno()
        again.close()
