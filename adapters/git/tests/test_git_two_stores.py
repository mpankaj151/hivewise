"""Two `GitStore`s on one directory, in two threads of one process: each `StoreLock` is its own
open file description of `local/lock`, so their flocks exclude each other as two processes'
do. A writer holds the lock exclusive; a reader loads under it shared only when the generation
moved, and a journal it finds is finished only by a reader that gets the lock at once."""

import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Collection
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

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
from hivewise_git.git import Done, Git
from hivewise_git.lock import LOCK, LOCKED, StoreLock
from hivewise_git.repos import JOURNAL, RepoSet
from hivewise_git.store import GitStore
from hivewise_git.testing import CrashingGit, _Crash, _within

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
    """Two stores on one root, opened on the test thread."""
    root = tmp_path / "kb"
    return GitStore(root, embedder, clock=clock), GitStore(root, embedder, clock=clock)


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

    def run(
        self,
        repo: Path,
        *args: str,
        stdin: bytes | None = None,
        ok: Collection[int] = (0,),
        at: datetime | None = None,
    ) -> Done:
        done = super().run(repo, *args, stdin=stdin, ok=ok, at=at)
        if self.armed and args[0] == "update-ref":
            self.moves += 1
            if self.moves == 1:
                self.hook()
        return done


def test_a_second_store_sees_the_firsts_writes(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    a, b = _pair(tmp_path, embedder, clock)
    with _within(GUARD):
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
    a, b = _pair(tmp_path, embedder, clock)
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

    threads = [
        threading.Thread(target=put, args=(s, t), daemon=True) for s, t in ((a, "a"), (b, "b"))
    ]
    with _within(4 * GUARD):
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
    a, b = _pair(tmp_path, embedder, clock)
    root = tmp_path / "kb"
    x = make_item()

    def read() -> tuple[bool, float]:
        began = time.monotonic()
        held = b.get(x.core.id, SOLO) is not None
        return held, time.monotonic() - began

    def late_writer() -> None:
        GitStore(root, embedder, clock=clock, lock_timeout=0.2).put_person(HAL, actor="admin")

    with _within(GUARD):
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
    b = GitStore(root, embedder, clock=clock)
    item = make_item(claim="Rollbacks need two approvals.")
    # The batch's two records, one in each repository.
    halves = [f"records/persons/{HAL.person_id}.json", f"{SCOPE}/items/{item.core.id}.md"]
    # (records on disk, person held, item held, b's snapshot unchanged, seconds), or what b
    # raised in place of the three answers: kept, so the writer's batch is not cut short by it
    answers: list[tuple[Any, ...]] = []
    before: list[Any] = []

    def ask() -> None:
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
    a = GitStore(root, embedder, clock=clock, git=hooked)
    seed = make_item(claim="Platform deploys on Tuesday.")
    a.insert([seed], actor="ingest")  # both repositories are born before the batch
    assert b.get(seed.core.id, SOLO) is not None  # b is current
    before.append(b.snapshot())
    real = a._repos._write_file
    written: list[str] = []

    def write_file(path: str, text: str) -> None:
        real(path, text)
        written.append(path)
        if path in halves and not any(half in written[:-1] for half in halves):
            ask()  # after the first of the two records is written into the working tree

    monkeypatch.setattr(a._repos, "_write_file", write_file)
    hooked.armed = True
    with _within(GUARD):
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
    b = GitStore(root, embedder, clock=clock)
    a = GitStore(root, embedder, clock=clock, git=crashing)
    seed = make_item(claim="Platform deploys on Tuesday.")
    a.insert([seed], actor="ingest")  # both repositories are born before the batch
    assert b.get(seed.core.id, SOLO) is not None  # b is current
    armed["base"] = crashing.counts.get(command, 0)
    item = make_item(claim="Rollbacks need two approvals.")
    stands = command == "update-ref"  # the refs started to move: the batch stands
    with _within(GUARD):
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

    store = GitStore(tmp_path / "kb", embedder, clock=clock)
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
