"""A store with a remote: the seed, the clone, the pull before each write and the push after it
(Task 9).

`GitStore(remote=...)` synchronises under its exclusive lock and the remote's at its open,
before every write and at `sync()`; a write keeps the remote's lock to its end and pushes once
its commit stands. A store writes into a remote's directory only when it is bound to that
directory's identity, at the open's seed of an empty directory, or through `sync(seed=True)`
(ruling M5b2b-R13-1), and a sync failure never fails a write that stands.
"""

import json
import os
import re
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.git
import hivewise_git.lock
import hivewise_git.remote
import hivewise_git.repos
from hivewise_core.config import Config
from hivewise_core.errors import ConfigError, EmbedderMismatch, StoreError
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.schema import Item, Scope, Status
from hivewise_core.store import SEARCH_MAX, SearchQuery
from hivewise_core.testing.factories import SOLO, T0, FakeClock, make_item
from hivewise_core.testing.portability import seed_everything
from hivewise_git import open_git_store
from hivewise_git.git import Git, GitError
from hivewise_git.lock import StoreLock
from hivewise_git.remote import REMOTE_LOCKED, REMOTE_UNREACHABLE, RemoteSet, secret_check
from hivewise_git.repos import CANNOT_WRITE, DAMAGED, JOURNAL, LOCAL, MAIN, SECRET, RepoSet
from hivewise_git.store import (
    SECRET_MISMATCH,
    SECRET_NEEDED,
    UNPUSHED,
    GitStore,
    SyncState,
)
from hivewise_git.sync import PUSH_TRIES, Sync, read_sync, write_sync
from hivewise_git.testing import (
    CrashingGit,
    _bare_hook,
    _bare_main_of,
    _bare_repositories,
    _clones,
    _Crash,
    _crash_on,
    _held,
    _offline,
    _remote_held,
    _secret_of,
    _within,
)

MARK = "FORGOTTEN zebrafish claim"
PLATFORM = "scopes/team/platform"
PLANTED = "items/01ARZ3NDEKTSV4RRFFQ69G5FZZ.md"  # a path of the layout, holding no record
EXTRA = Scope(kind="team", id="extra")  # a scope only a blocked clone holds
SECRET_VARIABLE = "HIVEWISE_KB_SECRET"  # `[store] secret_env`'s default
SEED_HINT = "to seed a new remote"


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder(16)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def closing() -> Iterator[ExitStack]:
    """Closes every store a test hands it, however the test ends."""
    with ExitStack() as stack:
        yield stack


class RecordingGit(Git):
    def __init__(self, home: Path) -> None:
        super().__init__(home)
        self.calls: list[tuple[Path, tuple[str, ...]]] = []

    def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
        self.calls.append((repo, args))
        return super().run(repo, *args, **kwargs)


def _kept(closing: ExitStack, *stores: GitStore) -> None:
    for store in stores:
        closing.callback(store.close)


def _pair(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack, **kw: Any
) -> tuple[GitStore, GitStore]:
    a, b = _clones(tmp_path, embedder, clock, **kw)
    _kept(closing, a, b)
    return a, b


def _one(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack, **kw: Any
) -> GitStore:
    (a,) = _clones(tmp_path, embedder, clock, count=1, **kw)
    _kept(closing, a)
    return a


def _tips(root: Path) -> dict[str, str | None]:
    """Each repository of the store at `root` by name ("" for the root), with its `main`."""
    repos = RepoSet(root, Git(root.parent / "tips-home"))
    named = {
        "" if directory == root else directory.relative_to(root).as_posix()
        for directory in repos.repositories()
    }
    return {name: repos.tip(name) for name in sorted(named)}


def _remote_tips(remote: Path) -> dict[str, str | None]:
    """Each bare repository under `remote` by name ("" for `remote / "root"`), with its
    `main`, read from the files."""
    return {
        "" if path == remote / "root" else path.relative_to(remote).as_posix(): _bare_main_of(path)
        for path in _bare_repositories(remote)
    }


def _identity(remote: Path) -> str | None:
    found = RemoteSet(remote, Git(remote.parent / "identity-home"))
    with found.held():
        return found.identity()


def _directory(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True)
    path.chmod(0o700)
    return path


def _point(link: Path, target: str) -> None:
    """The relative link `link` pointed at `target` instead."""
    os.unlink(link)
    os.symlink(target, link)


def _vector_hit(store: GitStore, item: Item) -> str:
    query = SearchQuery(
        vector=FakeEmbedder(16).embed([item.core.claim])[0], k=SEARCH_MAX, statuses=set(Status)
    )
    hits = store.search(query, SOLO)
    return next(hit for hit in hits if hit.vector_rank == 1).item.core.id


def _bare_of_store(root: Path) -> dict[str, bool]:
    """What a store's root holds outside `local/`."""
    return {
        ".git": (root / ".git").exists(),
        "records": (root / "records").exists(),
        "scopes": (root / "scopes").exists(),
    }


def _no_fetch_head(*tops: Path) -> bool:
    return not any("FETCH_HEAD" in files for top in tops for _, _, files in os.walk(top))


def _phase(root: Path) -> str | None:
    try:
        loaded: dict[str, Any] = json.loads((root / JOURNAL).read_text())
    except FileNotFoundError:
        return None
    phase: str = loaded["phase"]
    return phase


def _index_ids(root: Path) -> set[str]:
    connection = sqlite3.connect(f"file:{root / LOCAL / 'vectors.sqlite'}?mode=ro", uri=True)
    try:
        return {row[0] for row in connection.execute("SELECT id FROM vectors")}
    finally:
        connection.close()


def _with_entry(git: Git, repo: Path, tree: str, name: str, entry: bytes) -> str:
    """The id of a new tree: `tree`'s entries, the one named `name` replaced by `entry`."""
    listed = git.run(repo, "ls-tree", "-z", tree, bare=True).stdout.split(b"\0")
    kept = [record for record in listed if record and record.split(b"\t", 1)[1] != name.encode()]
    stdin = b"".join(record + b"\0" for record in [*kept, entry])
    return git.run(repo, "mktree", "-z", stdin=stdin, bare=True).stdout.decode().strip()


def _commit(git: Git, repo: Path, tree: str, parent: str) -> str:
    made = git.run(repo, "commit-tree", tree, "-p", parent, "-m", "planted", at=T0, bare=True)
    commit = made.stdout.decode().strip()
    git.run(repo, "update-ref", MAIN, commit, parent, bare=True)
    return commit


def _plant_in_platform(git: Git, remote: Path, path: str, text: str) -> None:
    """With plain git in the remote's bare repositories: a commit in the platform scope adding
    `path` with `text`, and a root commit pinning it."""
    platform, root = remote / PLATFORM, remote / "root"
    old, old_root = _bare_main_of(platform), _bare_main_of(root)
    assert old is not None and old_root is not None
    blob = git.run(platform, "hash-object", "-w", "--stdin", stdin=text.encode(), bare=True)
    folder, name = path.split("/")
    leaf = f"100644 blob {blob.stdout.decode().strip()}\t{name}".encode()
    items = _with_entry(git, platform, f"{old}:{folder}", name, leaf)
    top = _with_entry(git, platform, old, folder, f"040000 tree {items}\t{folder}".encode())
    pinned = _commit(git, platform, top, old)
    team = _with_entry(
        git,
        root,
        f"{old_root}:scopes/team",
        "platform",
        f"160000 commit {pinned}\tplatform".encode(),
    )
    scopes = _with_entry(
        git, root, f"{old_root}:scopes", "team", f"040000 tree {team}\tteam".encode()
    )
    tree = _with_entry(git, root, old_root, "scopes", f"040000 tree {scopes}\tscopes".encode())
    _commit(git, root, tree, old_root)


# --- the seed and the clone ----------------------------------------------------------------


def test_a_new_store_seeds_an_empty_remote(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote, root = tmp_path / "remote", tmp_path / "kb-0"
    a = _one(tmp_path, embedder, clock, closing)
    assert a.sync_state() == SyncState(False, None, "ok")
    assert _remote_tips(remote) == _tips(root)
    checked = (remote / "check").read_text() == secret_check(_secret_of(root)) + "\n"
    assert checked
    found = _remote_held(remote, git, embedder.model_id)  # the seed's records/meta.json
    assert found
    in_remote = _remote_held(remote, git, _secret_of(root))
    assert not in_remote


def test_a_second_directory_clones_the_remote(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    a = _one(tmp_path, embedder, clock, closing)
    seed_everything(a, clock)
    x = make_item(claim="Clones find this claim by its vector.")
    a.insert([x], actor="ingest")
    os.symlink("remote", tmp_path / "remote-1")
    assert not (tmp_path / "kb-1").exists()  # so b's open clones and does not pull
    b = GitStore(
        tmp_path / "kb-1",
        embedder,
        clock=clock,
        remote=tmp_path / "remote-1",
        clone_secret=_secret_of(tmp_path / "kb-0"),
    )
    _kept(closing, b)
    assert b.snapshot() == a.snapshot()
    assert _tips(tmp_path / "kb-1") == _tips(tmp_path / "kb-0")
    assert _vector_hit(b, x) == x.core.id
    RepoSet(tmp_path / "kb-1", git).read()  # the working tree passes the read
    assert _no_fetch_head(tmp_path / "kb-0", tmp_path / "kb-1", tmp_path / "remote")
    same = _secret_of(tmp_path / "kb-1") == _secret_of(tmp_path / "kb-0")
    assert same


def test_a_clone_without_the_right_secret_writes_nothing(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # Review Focus 3
    remote, kbx = tmp_path / "remote", tmp_path / "kb-x"
    a = _one(tmp_path, embedder, clock, closing)
    a.insert([make_item(claim="A claim the clone never gets.")], actor="ingest")
    before = _remote_tips(remote)
    compared: list[int] = []
    real = hivewise_git.remote.hmac.compare_digest

    def counted(left: bytes, right: bytes) -> bool:
        compared.append(1)
        return real(left, right)

    for clone_secret, phrase in ((None, SECRET_NEEDED), ("0" * 64, SECRET_MISMATCH)):
        compared.clear()
        monkeypatch.setattr(hivewise_git.remote.hmac, "compare_digest", counted)
        with pytest.raises(StoreError) as caught:
            GitStore(kbx, embedder, clock=clock, remote=remote, clone_secret=clone_secret)
        monkeypatch.undo()
        hex_run = re.search(r"[0-9a-f]{64}", str(caught.value)) is not None  # the leak first
        assert not hex_run
        assert str(caught.value) == phrase
        assert not (kbx / SECRET).exists()
        assert not (kbx / LOCAL / "sync.json").exists()
        assert _bare_of_store(kbx) == {".git": False, "records": False, "scopes": False}
        assert _remote_tips(remote) == before
        if phrase == SECRET_MISMATCH:
            assert compared  # the check went through hmac.compare_digest


def test_a_clone_with_another_embedder_is_refused(
    tmp_path: Path, git: Git, clock: FakeClock, closing: ExitStack
) -> None:
    remote, kb1 = tmp_path / "remote", tmp_path / "kb-1"
    _one(tmp_path, FakeEmbedder(16), clock, closing)
    os.symlink("remote", tmp_path / "remote-1")
    before = _remote_tips(remote)
    secret = _secret_of(tmp_path / "kb-0")
    for _ in range(2):  # a second open of the same directory pushes nothing either
        with pytest.raises(EmbedderMismatch):
            GitStore(
                kb1, FakeEmbedder(8), clock=clock, remote=tmp_path / "remote-1", clone_secret=secret
            )
        assert _bare_of_store(kb1) == {".git": False, "records": False, "scopes": False}
        assert not (kb1 / SECRET).exists()
        assert _remote_tips(remote) == before


def test_a_store_with_no_commit_needs_its_remote(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    root = tmp_path / "kb"
    with pytest.raises(StoreError) as caught:
        GitStore(root, embedder, clock=clock, remote=tmp_path / "missing")
    assert str(caught.value) == REMOTE_UNREACHABLE
    assert _bare_of_store(root) == {".git": False, "records": False, "scopes": False}


def test_a_clone_whose_first_fetch_fails_is_not_damage(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    kb1 = tmp_path / "kb-1"
    a = _one(tmp_path, embedder, clock, closing)
    a.insert([make_item(claim="A claim the second open clones.")], actor="ingest")
    os.symlink("remote", tmp_path / "remote-1")
    runner = CrashingGit(kb1 / LOCAL / "home", GitError("fetch", 128), _crash_on("fetch", 1))
    with pytest.raises(GitError) as caught:
        GitStore(
            kb1,
            embedder,
            clock=clock,
            git=runner,
            remote=tmp_path / "remote-1",
            clone_secret=_secret_of(tmp_path / "kb-0"),
        )
    assert str(caught.value) != DAMAGED
    assert _bare_of_store(kb1) == {".git": False, "records": False, "scopes": False}
    assert read_sync(kb1).remote == _identity(tmp_path / "remote")  # bound before the fetch
    b = GitStore(kb1, embedder, clock=clock, remote=tmp_path / "remote-1")  # local/secret is there
    _kept(closing, b)
    assert b.snapshot() == a.snapshot()


_CUTS = [
    "fetch_fails",
    "before_the_pull",
    "after_the_moving_journal",
    "after_the_last_update_ref",
    "before_the_sync_write",
]
_LANDED = ("after_the_moving_journal", "after_the_last_update_ref", "before_the_sync_write")


def _update_refs_of_a_clone(tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock) -> int:
    """How many `update-ref` calls the clone of `tmp_path / "remote"` runs, counted by a
    recording Git on a copy of the remote."""
    __tracebackhide__ = True
    copy = _directory(tmp_path / "copy")
    shutil.copytree(tmp_path / "remote", copy / "remote", symlinks=True)
    os.symlink("remote", copy / "remote-1")
    recording = RecordingGit(copy / "kb-1" / LOCAL / "home")
    store = GitStore(
        copy / "kb-1",
        embedder,
        clock=clock,
        git=recording,
        remote=copy / "remote-1",
        clone_secret=_secret_of(tmp_path / "kb-0"),
    )
    store.close()
    return sum(1 for _, args in recording.calls if args[0] == "update-ref")


@pytest.mark.parametrize("cut", _CUTS)
def test_a_first_clone_cut_short_never_writes_an_empty_directory(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
) -> None:  # Review Focus 1; rulings M5b2b-R13-1 and M5b2b-R15-1
    remote, kb1, link = tmp_path / "remote", tmp_path / "kb-1", tmp_path / "remote-1"
    a = _one(tmp_path, embedder, clock, closing)
    x = make_item(claim=MARK)
    a.insert([x], actor="ingest")
    os.symlink("remote", link)
    landed_root = _bare_main_of(remote / "root")
    home = kb1 / LOCAL / "home"
    runner: Git | None = None
    expected: type[BaseException] = _Crash
    if cut == "fetch_fails":
        runner, expected = (
            CrashingGit(home, GitError("fetch", 128), _crash_on("fetch", 1)),
            GitError,
        )
    elif cut == "before_the_pull":
        runner = CrashingGit(home, _Crash(), _crash_on("fetch", 1))
    elif cut == "after_the_moving_journal":
        runner = CrashingGit(
            home,
            _Crash(),
            lambda n, repo, args: args[0] == "update-ref" and _phase(kb1) == "moving",
        )
    elif cut == "after_the_last_update_ref":
        last = _update_refs_of_a_clone(tmp_path, embedder, clock)
        runner = CrashingGit(home, _Crash(), _crash_on("update-ref", last), after=True)
    else:
        real = hivewise_git.repos.write_sync_record
        fired: list[bool] = []

        def cut_once(root: Path, record: Any) -> None:
            if not fired and record.get("base") is not None:  # the pull's commit, not the bind
                fired.append(True)
                raise _Crash
            real(root, record)

        # sync.py reaches it as `repos.write_sync_record`, so this one name covers both.
        monkeypatch.setattr(hivewise_git.repos, "write_sync_record", cut_once)
    with pytest.raises(expected):
        GitStore(
            kb1,
            embedder,
            clock=clock,
            git=runner,
            remote=link,
            clone_secret=_secret_of(tmp_path / "kb-0"),
        )
    assert read_sync(kb1).remote == _identity(remote)
    empty = _directory(tmp_path / "E")  # the unmounted share
    _point(link, "E")
    if cut in _LANDED:
        reopened = GitStore(kb1, embedder, clock=clock, remote=link)
        # recover() finished the clone and wrote its journal's record
        assert read_sync(kb1).base == landed_root
        assert reopened.sync_state() == SyncState(False, None, "unreachable")
        reopened.close()
        held = _held(kb1, git, MARK)
        assert held  # the control for the forget below
    else:
        with pytest.raises(StoreError) as caught:
            GitStore(kb1, embedder, clock=clock, remote=link)
        assert str(caught.value) == REMOTE_UNREACHABLE
        assert _bare_of_store(kb1) == {".git": False, "records": False, "scopes": False}
    assert sorted(os.listdir(empty)) == ["lock"]
    _point(link, "remote")
    a.forget(x.core.id, actor="p1")  # a removing batch, pushed: the remote prunes kb-1's root
    b = GitStore(kb1, embedder, clock=clock, remote=link)
    _kept(closing, b)
    assert b.snapshot() == a.snapshot()
    assert b.sync() == SyncState(False, None, "ok")
    if cut in _LANDED:
        held = _held(kb1, git, MARK)
        assert not held


def test_a_store_with_no_commit_and_a_clone_secret_never_seeds(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # Review Focus 1
    root, empty = tmp_path / "kb", _directory(tmp_path / "empty")
    with pytest.raises(StoreError) as caught:
        GitStore(root, embedder, clock=clock, remote=empty, clone_secret="0" * 64)
    assert str(caught.value) == REMOTE_UNREACHABLE
    assert _bare_of_store(root) == {".git": False, "records": False, "scopes": False}
    assert not (root / SECRET).exists()
    assert not any((empty / name).exists() for name in ("root", "check", "id"))
    seeded = GitStore(root, embedder, clock=clock, remote=empty)  # the control
    _kept(closing, seeded)
    assert (empty / "root").is_dir()


def _git_config(remote: Path) -> Config:
    """A config of the git adapter at `kb-store` with `remote`, embedding as the stores here."""
    return Config.model_validate(
        {
            "store": {"adapter": "git", "path": "kb-store", "remote": str(remote)},
            "models": {"embed": {"provider": "fake", "dimension": 16}},
        }
    )


def test_no_seed_hint_for_a_remote_that_holds_a_store(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # M-1
    remote = tmp_path / "remote"
    _one(tmp_path, embedder, clock, closing)
    holds = (remote / "id").is_file() and (remote / "root").is_dir()
    assert holds  # the control: the remote holds a store
    monkeypatch.setenv(SECRET_VARIABLE, _secret_of(tmp_path / "kb-0"))
    monkeypatch.setattr(hivewise_git.remote, "REMOTE_LOCK_TIMEOUT", 0.1)  # read at each held()
    second = _directory(tmp_path / "second")
    other = RemoteSet(remote, Git(tmp_path / "other-home"))
    # The remote's lock, held for longer than the store waits for it.
    with other.held(), _within(10), pytest.raises((StoreError, ConfigError)) as caught:
        open_git_store(_git_config(remote), second)
    message = str(caught.value)
    assert REMOTE_UNREACHABLE in message
    assert SEED_HINT not in message
    assert not (second / "kb-store" / ".git").exists()

    # The control: a new, empty directory, the variable set, gets the hint, as before.
    empty = _directory(tmp_path / "empty")
    with pytest.raises(ConfigError) as hinted:
        open_git_store(_git_config(empty), _directory(tmp_path / "third"))
    message = str(hinted.value)
    assert REMOTE_UNREACHABLE in message
    assert SEED_HINT in message
    assert not any((empty / name).exists() for name in ("root", "check", "id"))


# --- writes, pulls and pushes ----------------------------------------------------------------


def test_every_write_reaches_the_remote_and_the_other_clone(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    a, b = _pair(tmp_path, embedder, clock, closing)
    x, y = make_item(claim="The first clone wrote this."), make_item(claim="The second one this.")
    a.insert([x], actor="ingest")
    assert _remote_tips(tmp_path / "remote") == _tips(tmp_path / "kb-0")
    b.sync()
    assert b.get(x.core.id, SOLO) == a.get(x.core.id, SOLO)
    b.insert([y], actor="ingest")  # no sync() first: the write pulls and pushes
    a.sync()
    assert a.get(y.core.id, SOLO) == b.get(y.core.id, SOLO)
    assert a.get(y.core.id, SOLO) is not None
    assert a.snapshot() == b.snapshot()


def test_two_clones_writing_at_once_lose_nothing(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    a, b = _pair(tmp_path, embedder, clock, closing)
    errors: list[BaseException] = []
    written: list[str] = []

    def work(store: GitStore, name: str) -> None:
        try:
            for i in range(10):
                item = make_item(claim=f"Clone {name} wrote claim number {i}.")
                written.append(item.core.id)
                store.insert([item], actor="ingest")
        except BaseException as error:  # reported below, on the main thread
            errors.append(error)

    threads = [threading.Thread(target=work, args=(s, n)) for s, n in ((a, "a"), (b, "b"))]
    with _within(120):
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert errors == []
    a.sync()
    b.sync()
    for store in (a, b):
        assert all(store.get(item_id, SOLO) is not None for item_id in written)
    assert len(written) == 20
    assert a.snapshot() == b.snapshot()
    assert _remote_tips(tmp_path / "remote") == _tips(tmp_path / "kb-0") == _tips(tmp_path / "kb-1")
    for store in (a, b):
        state = store.sync_state()
        assert state is not None and state.blocked is None and not state.unpushed


def test_no_clone_writes_between_anothers_pull_and_push(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = _pair(tmp_path, embedder, clock, closing)
    x, y = make_item(claim="Written while the other waits."), make_item(claim="Written after.")
    waiting = threading.Event()
    errors: list[BaseException] = []

    def insert_y() -> None:
        try:
            b.insert([y], actor="ingest")
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=insert_y)
    real_flock = hivewise_git.lock.fcntl.flock

    def flock(fd: int, operation: int) -> None:
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            # b's own store lock is uncontended, so only the remote's lock can make b wait.
            if threading.current_thread() is thread:
                waiting.set()
            raise

    monkeypatch.setattr(hivewise_git.lock.fcntl, "flock", flock)
    seen: list[bool] = []

    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        if args[0] == "fast-import" and not seen:
            thread.start()
            seen.append(waiting.wait(10))
            thread.join(5)
            seen.append(thread.is_alive())  # still waiting on the remote's lock (30 s)
        return False

    a.close()
    home = tmp_path / "kb-0" / LOCAL / "home"
    a = GitStore(  # the open is synced, so it runs no fast-import
        tmp_path / "kb-0",
        embedder,
        clock=clock,
        git=CrashingGit(home, None, when),
        remote=tmp_path / "remote-0",
    )
    _kept(closing, a)
    a.insert([x], actor="ingest")
    assert seen == [True, True]
    with _within(30):
        thread.join()
    assert errors == []
    a.sync()
    for store in (a, b):
        state = store.sync_state()
        assert state is not None and state.blocked is None and not state.unpushed
        assert store.get(x.core.id, SOLO) is not None
        assert store.get(y.core.id, SOLO) is not None


def test_a_write_with_the_remote_gone_stands_and_is_pushed_later(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote = tmp_path / "remote"
    _, b = _pair(tmp_path, embedder, clock, closing)
    y = make_item(claim="Written with the share unmounted.")
    before = _remote_tips(remote)
    with _offline(tmp_path, 1):
        b.insert([y], actor="ingest")
        assert b.get(y.core.id, SOLO) is not None
        assert b.sync_state() == SyncState(True, None, "unreachable")
        assert _remote_tips(remote) == before
    assert b.sync() == SyncState(False, None, "ok")
    assert _remote_tips(remote) == _tips(tmp_path / "kb-1")


def test_an_empty_directory_where_the_remote_was_is_not_seeded(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # Review Focus 1
    _, b = _pair(tmp_path, embedder, clock, closing)
    empty = _directory(tmp_path / "empty")
    _point(tmp_path / "remote-1", "empty")
    y = make_item(claim="Written over an empty mount point.")
    b.insert([y], actor="ingest")
    assert b.get(y.core.id, SOLO) is not None
    assert b.sync() == SyncState(True, None, "unreachable")
    assert sorted(os.listdir(empty)) == ["lock"]
    assert b.sync(seed=True) == SyncState(False, None, "ok")  # the operator's explicit seed
    assert _remote_tips(empty) == _tips(tmp_path / "kb-1")
    assert (empty / "check").is_file()
    assert _identity(empty) == read_sync(tmp_path / "kb-1").remote


def test_adding_a_remote_to_a_store_seeds_it(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # Review Focus 1
    root = tmp_path / "kb"
    plain = GitStore(root, embedder, clock=clock)
    plain.insert([make_item(claim="Written before there was a remote.")], actor="ingest")
    plain.close()
    empty = _directory(tmp_path / "empty")
    store = GitStore(root, embedder, clock=clock, remote=empty)
    # A store with a commit is never the open's seed.
    assert store.sync_state() == SyncState(True, None, "unreachable")
    assert sorted(os.listdir(empty)) == ["lock"]
    store.sync(seed=True)
    assert _remote_tips(empty) == _tips(root)
    assert _identity(empty) == read_sync(root).remote
    assert store.sync_state() == SyncState(False, None, "ok")
    snapshot = store.snapshot()
    store.close()

    other = _directory(tmp_path / "other")
    _one(other, embedder, clock, closing)  # another store: another secret, another identity
    before, ours, theirs = read_sync(root), _remote_tips(empty), _remote_tips(other / "remote")
    store = GitStore(root, embedder, clock=clock, remote=other / "remote")
    # Unpushed from the unchanged base: Task 8's other-remote rule writes nothing.
    assert store.sync_state() == SyncState(False, None, "secret")
    assert read_sync(root) == before.model_copy(update={"last": "secret"})  # the word alone
    assert _remote_tips(empty) == ours
    assert _remote_tips(other / "remote") == theirs
    store.close()

    os.unlink(root / SECRET)  # given that store's secret by hand
    (root / SECRET).write_text(_secret_of(other / "kb-0"))
    (root / SECRET).chmod(0o600)
    store = GitStore(root, embedder, clock=clock, remote=other / "remote")
    _kept(closing, store)
    assert store.sync_state() == SyncState(False, "stale", "ok")
    assert _remote_tips(empty) == ours
    assert _remote_tips(other / "remote") == theirs
    assert store.snapshot() == snapshot  # its records are its own


def test_one_open_against_another_remote_keeps_the_base(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, root, link = tmp_path / "remote", tmp_path / "kb-0", tmp_path / "remote-0"
    a = _one(tmp_path, embedder, clock, closing)
    with _offline(tmp_path, 0):
        a.insert([make_item(claim="One unpushed batch.")], actor="ingest")
    a.close()
    before = read_sync(root)
    other = _directory(tmp_path / "other")
    _one(other, embedder, clock, closing)
    ours, theirs = _remote_tips(remote), _remote_tips(other / "remote")
    _point(link, str(other / "remote"))
    a = GitStore(root, embedder, clock=clock, remote=link)
    state = a.sync_state()
    assert state is not None and state.last == "secret"
    # base, check, remote and blocked are before's
    assert read_sync(root) == before.model_copy(update={"last": "secret"})
    assert _remote_tips(remote) == ours
    assert _remote_tips(other / "remote") == theirs
    a.close()

    _point(link, "remote")
    standings: list[str] = []
    real = Sync.standing

    def recorded(self: Sync) -> Any:
        standing = real(self)
        standings.append(standing)
        return standing

    monkeypatch.setattr(Sync, "standing", recorded)
    a = GitStore(root, embedder, clock=clock, remote=link)
    _kept(closing, a)
    assert standings[0] == "ahead"
    assert a.sync_state() == SyncState(False, None, "ok")
    assert _remote_tips(remote) == _tips(root)


def _unlink_pins(git: Git, root: Path) -> None:
    """Replace the root's main by a commit holding no link, as M5b-2a made it (Task 4's
    recipe): its top level less `scopes`, which holds every link."""
    old = git.run(root, "rev-parse", MAIN).stdout.decode().strip()
    top = git.run(root, "ls-tree", "-z", MAIN).stdout.split(b"\0")
    kept = b"".join(record + b"\0" for record in top if record and record[-7:] != b"\tscopes")
    tree = git.run(root, "mktree", "-z", stdin=kept).stdout.decode().strip()
    commit = git.run(root, "commit-tree", tree, "-p", old, "-m", "unlinked", at=T0)
    git.run(root, "update-ref", MAIN, commit.stdout.decode().strip(), old)


def test_a_store_made_before_pins_is_linked_and_pushed(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    root = tmp_path / "kb"
    plain = GitStore(root, embedder, clock=clock)
    plain.insert([make_item(claim="Written by M5b-2a.")], actor="ingest")
    plain.close()
    _unlink_pins(git, root)
    unlinked = RepoSet(root, git)
    assert unlinked.pins() == {}  # the control
    empty = _directory(tmp_path / "empty")
    store = GitStore(root, embedder, clock=clock, remote=empty)
    _kept(closing, store)
    scopes = {name: tip for name, tip in _tips(root).items() if name}
    assert scopes
    assert RepoSet(root, git).pins() == scopes
    store.sync(seed=True)
    assert _remote_tips(empty) == _tips(root)
    assert store.sync_state() == SyncState(False, None, "ok")


def test_a_forget_on_one_clone_leaves_the_text_nowhere_once_the_other_pulls(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote, kb0, kb1 = tmp_path / "remote", tmp_path / "kb-0", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    item = make_item(claim=MARK)
    a.insert([item], actor="ingest")
    b.sync()
    in_a, in_b, in_remote = (
        _held(kb0, git, MARK),
        _held(kb1, git, MARK),
        _remote_held(remote, git, MARK),
    )
    assert in_a and in_b and in_remote
    assert item.core.id in _index_ids(kb1)  # the control
    a.forget(item.core.id, actor="p1")
    in_a, in_remote = _held(kb0, git, MARK), _remote_held(remote, git, MARK)
    assert not in_a and not in_remote
    b.sync()
    in_b = _held(kb1, git, MARK)  # objects, working tree, .git bytes, vectors.sqlite's bytes
    assert not in_b
    assert item.core.id not in _index_ids(kb1)
    state = b.sync_state()
    # A stale clone with nothing unpushed cloned itself again, in place.
    assert state is not None and state.blocked is None and not state.unpushed


def test_a_pull_raises_the_generation_for_another_process(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    a, b = _pair(tmp_path, embedder, clock, closing)
    c = GitStore(tmp_path / "kb-1", embedder, clock=clock, remote=tmp_path / "remote-1")
    _kept(closing, c)
    x = make_item(claim="Seen by a second store on the same directory.")
    a.insert([x], actor="ingest")
    b.sync()
    assert c.get(x.core.id, SOLO) == b.get(x.core.id, SOLO)  # no sync by c: the generation
    assert c.get(x.core.id, SOLO) is not None


# --- the remote's errors -----------------------------------------------------------------------


def test_a_locked_remote_refuses_the_write_and_not_the_open(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = _pair(tmp_path, embedder, clock, closing)
    x = make_item(claim="Pulled before the lock is taken.")
    a.insert([x], actor="ingest")
    b.sync()
    monkeypatch.setattr(hivewise_git.remote, "REMOTE_LOCK_TIMEOUT", 0.0)  # read at each held()
    other = RemoteSet(tmp_path / "remote", Git(tmp_path / "other-home"))
    before = _tips(tmp_path / "kb-1")
    with other.held(), _within(10):
        with pytest.raises(StoreError) as caught:
            b.insert([make_item(claim="Never written.")], actor="ingest")
        assert str(caught.value) == REMOTE_LOCKED
        assert _tips(tmp_path / "kb-1") == before
        assert b.get(x.core.id, SOLO) is not None
        third = GitStore(tmp_path / "kb-1", embedder, clock=clock, remote=tmp_path / "remote-1")
        _kept(closing, third)
        state = third.sync_state()
        assert state is not None and state.last == "locked"


def test_a_damaged_remote_is_left_alone(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    # The push case: a hook in the remote's platform repository.
    remote, marker = tmp_path / "remote", tmp_path / "hook-ran"
    a, b = _pair(tmp_path, embedder, clock, closing)
    a.insert([make_item(claim="Makes the platform repository.")], actor="ingest")
    b.sync()
    platform = remote / PLATFORM
    main = _bare_main_of(platform)
    assert main is not None
    _bare_hook(git, platform, main)
    before = _remote_tips(remote)
    y = make_item(claim="Stands although the remote is damaged.")
    b.insert([y], actor="ingest")
    assert b.get(y.core.id, SOLO) is not None
    state = b.sync()
    assert state is not None and state.last == "damaged"
    assert not marker.exists()
    assert _remote_tips(remote) == before

    # The pull case: b behind a batch of a's in the platform scope, then the hook there.
    top = _directory(tmp_path / "pull")
    pa, pb = _pair(top, embedder, clock, closing)
    pa.insert([make_item(claim="Pulled once.")], actor="ingest")
    pb.sync()
    pa.insert([make_item(claim="Never pulled.")], actor="ingest")
    platform = top / "remote" / PLATFORM
    main = _bare_main_of(platform)
    assert main is not None
    hooked = Git(top / "home")
    _bare_hook(hooked, platform, main)
    before = _remote_tips(top / "remote")
    pb.close()
    recording = RecordingGit(top / "kb-1" / LOCAL / "home")
    pb = GitStore(top / "kb-1", embedder, clock=clock, git=recording, remote=top / "remote-1")
    _kept(closing, pb)
    state = pb.sync()
    assert state is not None and state.last == "damaged"
    assert not any(args[0] == "fetch" for _, args in recording.calls)
    assert not (top / "hook-ran").exists()
    z = make_item(claim="Stands although the pull was refused.")
    pb.insert([z], actor="ingest")  # rule 3: the pull's REMOTE_DAMAGED before a write
    assert pb.get(z.core.id, SOLO) is not None
    assert _remote_tips(top / "remote") == before
    assert pb.sync_state() == SyncState(True, None, "damaged")

    # The check case.
    top = _directory(tmp_path / "check")
    _, cb = _pair(top, embedder, clock, closing)
    (top / "remote" / "check").write_bytes(b"0" * 66)
    before = _remote_tips(top / "remote")
    w = make_item(claim="Stands although the check is damaged.")
    cb.insert([w], actor="ingest")
    assert cb.get(w.core.id, SOLO) is not None
    state = cb.sync()
    assert state is not None and state.last == "damaged"
    assert _remote_tips(top / "remote") == before


def test_a_remote_file_that_is_no_record_is_refused_at_the_pull(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # ruling T7-1
    remote = tmp_path / "remote"
    a, b = _pair(tmp_path, embedder, clock, closing)
    x = make_item(claim="The content the clone keeps.")
    a.insert([x], actor="ingest")
    b.sync()
    before = b.snapshot()
    # Small, UTF-8, and at a path of the layout, but it parses as no record.
    _plant_in_platform(git, remote, PLANTED, "not a record\n")
    state = b.sync()
    assert state is not None and state.last == "damaged"
    assert b.snapshot() == before
    b.close()
    c = GitStore(tmp_path / "kb-1", embedder, clock=clock, remote=tmp_path / "remote-1")
    _kept(closing, c)  # a fresh open succeeds
    assert c.sync_state() == SyncState(False, None, "damaged")
    assert c.snapshot() == before
    assert c.get(x.core.id, SOLO) is not None


@pytest.mark.parametrize("step", ["standing", "pull", "push"])
def test_a_remote_gone_inside_its_block_is_unreachable_and_the_write_stands(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:  # Task 8's review: a remote that vanished inside the block is rule 2's
    a, b = _pair(tmp_path, embedder, clock, closing)
    if step == "pull":
        a.insert([make_item(claim="Leaves b behind.")], actor="ingest")
    real: Callable[..., Any] = getattr(Sync, step)
    renamed: list[bool] = []

    def gone(self: Sync, *args: Any, **kwargs: Any) -> Any:
        if not renamed:
            renamed.append(True)
            os.rename(tmp_path / "remote", tmp_path / "away")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Sync, step, gone)
    y = make_item(claim="Stands although the remote went inside the block.")
    b.insert([y], actor="ingest")
    assert renamed
    assert b.get(y.core.id, SOLO) is not None
    state = b.sync_state()
    assert state is not None and state.last == "unreachable" and state.unpushed
    monkeypatch.undo()
    os.rename(tmp_path / "away", tmp_path / "remote")
    if step != "pull":  # after the pull's case, b has diverged from a: Task 10's
        assert b.sync() == SyncState(False, None, "ok")


def test_a_failed_push_leaves_the_write_standing(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb1 = tmp_path / "kb-1"
    _, b = _pair(tmp_path, embedder, clock, closing)
    b.close()
    runner = CrashingGit(kb1 / LOCAL / "home", GitError("fetch", 128), _crash_on("fetch", 1))
    # The synced reopen pushes nothing, so the remote runner's first fetch is the insert's push.
    b = GitStore(kb1, embedder, clock=clock, remote=tmp_path / "remote-1", remote_git=runner)
    _kept(closing, b)
    y = make_item(claim="Stands although its push failed.")
    b.insert([y], actor="ingest")
    assert b.get(y.core.id, SOLO) is not None
    assert b.sync_state() == SyncState(True, None, "failed")
    assert b.sync() == SyncState(False, None, "ok")

    fired: list[bool] = []

    class FailingRelease(StoreLock):
        def _release(self, kind: Any) -> bool:
            released = super()._release(kind)
            if not fired:
                fired.append(True)
                return False
            return released

    monkeypatch.setattr(hivewise_git.remote.lock, "StoreLock", FailingRelease)
    z = make_item(claim="Stands although the remote's lock failed its release.")
    b.insert([z], actor="ingest")
    assert fired
    assert b.get(z.core.id, SOLO) is not None
    state = b.sync_state()
    assert state is not None and state.last == "failed"


def test_a_push_that_keeps_moving_ends_after_its_tries(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # Task 6's carry: a P6 that fails for any reason surfaces as Moved
    kb1, link = tmp_path / "kb-1", tmp_path / "remote-1"
    _, b = _pair(tmp_path, embedder, clock, closing)
    b.close()
    root_dir = link / "root"
    runner = CrashingGit(
        kb1 / LOCAL / "home",
        GitError("update-ref", 128),
        lambda n, repo, args: repo == root_dir and args[:2] == ("update-ref", "--stdin"),
    )
    b = GitStore(kb1, embedder, clock=clock, remote=link, remote_git=runner)
    _kept(closing, b)
    pushes: list[int] = []
    real = Sync.push

    def counted(self: Sync, check: str, *, seed: bool = False) -> None:
        pushes.append(1)
        real(self, check, seed=seed)

    monkeypatch.setattr(Sync, "push", counted)
    before = _remote_tips(tmp_path / "remote")
    y = make_item(claim="Stands although every push moved.")
    with _within(60):
        b.insert([y], actor="ingest")
    assert len(pushes) == PUSH_TRIES
    assert b.get(y.core.id, SOLO) is not None
    assert b.sync_state() == SyncState(True, None, "failed")
    assert _remote_tips(tmp_path / "remote") == before


def test_the_synced_standing_records_its_base_with_the_identity(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # Task 8's review
    kb1 = tmp_path / "kb-1"
    _, b = _pair(tmp_path, embedder, clock, closing)
    state = read_sync(kb1)
    assert state.base is not None and state.remote is not None
    write_sync(kb1, state.model_copy(update={"base": None}))
    assert b.sync() == SyncState(False, None, "ok")
    after = read_sync(kb1)
    assert after.base == _tips(kb1)[""]
    assert after.remote == _identity(tmp_path / "remote")


# --- secrets -----------------------------------------------------------------------------------

NEW = "cd" * 32


def test_a_restore_carries_its_secret_check_to_the_remote(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote = tmp_path / "remote"
    memory = MemoryStore(embedder)
    seed_everything(memory, clock)
    snapshot = memory.snapshot()
    a = _one(tmp_path, embedder, clock, closing)
    old = _secret_of(tmp_path / "kb-0")
    a.restore(snapshot, actor="p0", secret=NEW)
    expected = secret_check(NEW) + "\n"
    carried = (remote / "check").read_text() == expected
    assert carried
    os.symlink("remote", tmp_path / "remote-1")
    b = GitStore(
        tmp_path / "kb-1", embedder, clock=clock, remote=tmp_path / "remote-1", clone_secret=NEW
    )
    _kept(closing, b)
    assert b.snapshot() == a.snapshot()
    assert b.snapshot().items == snapshot.items
    os.symlink("remote", tmp_path / "remote-2")
    with pytest.raises(StoreError) as caught:
        GitStore(
            tmp_path / "kb-2", embedder, clock=clock, remote=tmp_path / "remote-2", clone_secret=old
        )
    assert str(caught.value) == SECRET_MISMATCH


def test_a_clone_whose_secret_was_replaced_elsewhere_stops_syncing(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote = tmp_path / "remote"
    memory = MemoryStore(embedder)
    seed_everything(memory, clock)
    a, b = _pair(tmp_path, embedder, clock, closing)
    a.restore(memory.snapshot(), actor="p0", secret=NEW)
    before = _remote_tips(remote)
    state = b.sync()
    assert state is not None and state.last == "secret"
    b.insert([make_item(claim="Never pushed to a remote of another secret.")], actor="ingest")
    assert _remote_tips(remote) == before
    assert b.sync_state() == SyncState(True, None, "secret")


# --- the runner, reads, and no remote -----------------------------------------------------------


def test_a_remote_runner_is_never_the_stores_own(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    g, empty = Git(tmp_path / "home"), _directory(tmp_path / "empty")
    with pytest.raises(StoreError) as caught:
        GitStore(tmp_path / "kb", embedder, clock=clock, git=g, remote_git=g, remote=empty)
    assert str(caught.value) == CANNOT_WRITE
    assert not (tmp_path / "kb").exists()
    assert os.listdir(empty) == []

    r = Git(tmp_path / "r-home")
    a = _one(tmp_path, embedder, clock, closing, remote_git=r)
    assert r.also_hold is not None  # the control: another open store's
    with pytest.raises(StoreError) as caught:
        GitStore(tmp_path / "kb-y", embedder, clock=clock, remote=empty, remote_git=r)
    assert str(caught.value) == CANNOT_WRITE
    assert not (tmp_path / "kb-y").exists()
    a.close()
    assert r.also_hold is None


def test_reads_never_touch_the_remote(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb1 = tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    x = make_item(claim="Read without the remote.")
    a.insert([x], actor="ingest")
    b.close()
    recording = RecordingGit(kb1 / LOCAL / "home")
    b = GitStore(kb1, embedder, clock=clock, remote=tmp_path / "remote-1", remote_git=recording)
    _kept(closing, b)
    assert recording.calls  # the control: the open synchronised
    recording.calls.clear()
    entered: list[int] = []
    real = RemoteSet.held

    def counted(self: RemoteSet) -> Any:
        entered.append(1)
        return real(self)

    monkeypatch.setattr(RemoteSet, "held", counted)
    assert b.get(x.core.id, SOLO) is not None
    assert _vector_hit(b, x) == x.core.id
    b.snapshot()
    assert recording.calls == []
    assert entered == []


def test_a_store_without_a_remote_is_as_before(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    root = tmp_path / "kb"
    store = GitStore(root, embedder, clock=clock)
    _kept(closing, store)
    assert store.sync() is None
    assert store.sync_state() is None
    store.insert([make_item(claim="Written with no remote.")], actor="ingest")
    assert not (root / LOCAL / "sync.json").exists()


# --- the reclone (Task 11) ---------------------------------------------------------------------


def _conflicted(
    top: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    *,
    extra: tuple[Item, ...] = (),
) -> tuple[GitStore, GitStore, Item, Item]:
    """Two clones under `top` blocked as Task 10's conflict case: one item on both, then b,
    offline, sets its trust to 0.2 and inserts y (claim MARK) and `extra`; a sets it to 0.9,
    pushed; b's sync refuses the rebase. The item and y."""
    top.mkdir(exist_ok=True)
    a, b = _clones(top, embedder, clock)
    _kept(closing, a, b)
    item = make_item(claim="Both clones change this record.")
    y = make_item(claim=MARK)
    a.insert([item], actor="ingest")
    b.sync()
    with _offline(top, 1):
        b.update_state(item.core.id, trust=0.2, actor="p0")
        b.insert([y, *extra], actor="ingest")
    a.update_state(item.core.id, trust=0.9, actor="p0")
    assert b.sync() == SyncState(True, "conflict", "ok")
    return a, b, item, y


def test_a_reclone_drops_unpushed_work_only_when_told(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    kb1 = tmp_path / "kb-1"
    a, b, _, y = _conflicted(tmp_path, embedder, clock, closing)
    before = _tips(kb1)
    with pytest.raises(StoreError) as refused:
        b.reclone()
    assert str(refused.value) == UNPUSHED
    assert _tips(kb1) == before
    assert b.sync_state() == SyncState(True, "conflict", "ok")
    held = _held(kb1, git, MARK)
    assert held  # the control: y is there before
    assert y.core.id in _index_ids(kb1)  # the control: and has its row
    b.reclone(discard_unpushed=True)
    assert b.sync_state() == SyncState(False, None, "ok")
    assert b.snapshot() == a.snapshot()
    held = _held(kb1, git, MARK)
    assert not held
    assert y.core.id not in _index_ids(kb1)
    assert _tips(kb1) == _remote_tips(tmp_path / "remote")
    b.insert([make_item(claim="Written after the reclone.")], actor="ingest")
    assert b.sync_state() == SyncState(False, None, "ok")
    assert _remote_tips(tmp_path / "remote") == _tips(kb1)


def test_a_reclone_adopts_a_rebuilt_remote_and_never_an_empty_directory(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # ruling M5b2b-R13-1
    kb0, kb1 = tmp_path / "kb-0", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    a.insert([make_item(claim="Held by both clones.")], actor="ingest")
    assert b.sync() == SyncState(False, None, "ok")
    assert _tips(kb0) == _tips(kb1)
    empty = _directory(tmp_path / "E")
    _point(tmp_path / "remote-1", "E")
    before = read_sync(kb1)
    with pytest.raises(StoreError) as refused:
        b.reclone(discard_unpushed=True)
    assert str(refused.value) == REMOTE_UNREACHABLE
    assert sorted(os.listdir(empty)) == ["lock"]
    assert read_sync(kb1) == before

    rebuilt = _directory(tmp_path / "N")
    _point(tmp_path / "remote-0", "N")
    assert a.sync(seed=True) == SyncState(False, None, "ok")  # U2b-3's rebuild
    identity = _identity(rebuilt)
    assert identity is not None and identity != before.remote
    _point(tmp_path / "remote-1", "N")
    state = b.sync()
    assert state is not None and state.blocked == "stale"
    b.reclone()  # no flag: b's root is N's, so nothing is unpushed
    assert read_sync(kb1).remote == identity
    assert b.snapshot() == a.snapshot()
    assert b.sync_state() == SyncState(False, None, "ok")


def test_a_clean_clone_behind_a_rebuilt_remote_reclones(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # M-5
    kb0, kb1, kb2 = (tmp_path / f"kb-{i}" for i in range(3))
    a, b, c = _clones(tmp_path, embedder, clock, count=3)
    _kept(closing, a, b, c)
    with _offline(tmp_path, 2):  # c: one write of its own, never pushed
        c.insert([make_item(claim="Written by the third clone alone.")], actor="ingest")
    x = make_item(claim="Written by the first clone after the others cloned.")
    a.insert([x], actor="ingest")
    assert read_sync(kb0).base is not None  # a has landed
    assert b.get(x.core.id, SOLO) is None  # the control: b has not pulled
    old = read_sync(kb0).remote

    rebuilt = _directory(tmp_path / "N")
    _point(tmp_path / "remote-0", "N")
    assert a.sync(seed=True) == SyncState(False, None, "ok")  # U2b-3's rebuild
    identity = _identity(rebuilt)
    assert identity is not None and identity != old
    _point(tmp_path / "remote-1", "N")
    b.reclone()  # no flag: b's root is an ancestor of N's, so nothing is unpushed
    assert read_sync(kb1).remote == identity
    assert b.get(x.core.id, SOLO) is not None
    assert b.snapshot() == a.snapshot()
    assert b.sync_state() == SyncState(False, None, "ok")

    # The control: c's root holds a write N lacks, so it is refused, nothing changed.
    _point(tmp_path / "remote-2", "N")
    before = _tips(kb2)
    with pytest.raises(StoreError) as refused:
        c.reclone()
    assert str(refused.value) == UNPUSHED
    assert _tips(kb2) == before


def test_a_refused_reclone_never_lends_its_binding_to_a_later_seed(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # the final review's I-1: a seed reuses only an identity its own seed drew
    kb1, kb2, kb3 = tmp_path / "kb-1", tmp_path / "kb-2", tmp_path / "kb-3"
    a, b, c, d = _clones(tmp_path, embedder, clock, count=4)
    _kept(closing, a, b, c, d)
    with _offline(tmp_path, 2):  # c: one write of its own, never pushed
        c.insert([make_item(claim="Written by the third clone alone.")], actor="ingest")
    x = make_item(claim="Written by the first clone after the others cloned.")
    a.insert([x], actor="ingest")

    rebuilt = _directory(tmp_path / "N")
    _point(tmp_path / "remote-0", "N")
    assert a.sync(seed=True) == SyncState(False, None, "ok")  # U2b-3's rebuild
    rebuilt_id = _identity(rebuilt)
    assert rebuilt_id is not None
    for index, clean in ((1, b), (3, d)):  # b and d, clean, adopt N
        _point(tmp_path / f"remote-{index}", "N")
        clean.reclone()
        assert read_sync(tmp_path / f"kb-{index}").remote == rebuilt_id
    _point(tmp_path / "remote-2", "N")
    with pytest.raises(StoreError) as refused:
        c.reclone()  # c holds a write N lacks
    assert str(refused.value) == UNPUSHED

    # c, pointed at a new, empty directory M, seeds it: M must never carry N's identity.
    moved = _directory(tmp_path / "M")
    _point(tmp_path / "remote-2", "M")
    assert c.sync(seed=True) == SyncState(False, None, "ok")
    seeded_id = _identity(moved)
    assert seeded_id is not None and seeded_id != rebuilt_id
    assert read_sync(kb2).remote == seeded_id
    # b, a clean clone of N pointed at M, is refused as stale, never re-cloned onto c's lineage.
    before = _tips(kb1)
    _point(tmp_path / "remote-1", "M")
    state = b.sync()
    assert state is not None and state.blocked == "stale"
    assert _tips(kb1) == before
    assert b.get(x.core.id, SOLO) is not None
    assert read_sync(kb1).remote == rebuilt_id

    # The control: a directory seeded by a store that has landed gets a fresh identity, and d,
    # a clean clone of N like b, pointed at it reads stale too.
    fresh = _directory(tmp_path / "F")
    _point(tmp_path / "remote-0", "F")
    assert a.sync(seed=True) == SyncState(False, None, "ok")
    fresh_id = _identity(fresh)
    assert fresh_id is not None and fresh_id not in (rebuilt_id, seeded_id)
    before = _tips(kb3)
    _point(tmp_path / "remote-3", "F")
    state = d.sync()
    assert state is not None and state.blocked == "stale"
    assert _tips(kb3) == before


def test_a_reclone_removes_a_scope_the_remote_lacks(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    kb1 = tmp_path / "kb-1"
    extra = make_item(claim="Only the blocked clone holds this scope.", scope=EXTRA)
    _, b, _, _ = _conflicted(tmp_path, embedder, clock, closing, extra=(extra,))
    assert (kb1 / "scopes" / "team" / "extra" / ".git").is_dir()  # the control
    b.reclone(discard_unpushed=True)
    assert not os.path.lexists(kb1 / "scopes" / "team" / "extra")
    assert b.get(extra.core.id, SOLO) is None
    assert b.sync_state() == SyncState(False, None, "ok")


def _stood(root: Path, git: Git, before: str | None) -> bool:
    """Whether the killed commit stood: a `moving` journal, or none and the root moved."""
    phase = _phase(root)
    if phase is not None:
        return phase == "moving"
    return RepoSet(root, git).tip("") != before


def test_a_killed_reclone_is_whole_at_the_next_open(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # ruling M5b2b-R15-1
    template = tmp_path / "template"
    with ExitStack() as closing:
        _, _, item, y = _conflicted(template, embedder, clock, closing)
    runs = iter(range(1, 10_000))

    def copy() -> Path:
        top = tmp_path / f"run-{next(runs)}"
        shutil.copytree(template, top, symlinks=True)
        return top

    def reopen(top: Path, runner: Git) -> GitStore:
        return GitStore(top / "kb-1", embedder, clock=clock, remote=top / "remote-1", git=runner)

    def killed(top: Path, runner: Git) -> bool:
        """b's reclone killed with `runner` as its git; whether the killed commit stood."""
        kb1 = top / "kb-1"
        before = RepoSet(kb1, git).tip("")
        store = reopen(top, runner)
        try:
            with pytest.raises(_Crash):
                store.reclone(discard_unpushed=True)
        finally:
            store.close()
        return _stood(kb1, git, before)

    def whole(top: Path, stood: bool) -> None:
        """b opened again is in one of the two states: the one `stood` names."""
        a = GitStore(top / "kb-0", embedder, clock=clock, remote=top / "remote-0")
        b = GitStore(top / "kb-1", embedder, clock=clock, remote=top / "remote-1")
        try:
            if stood:
                assert b.sync_state() == SyncState(False, None, "ok")
                assert b.snapshot() == a.snapshot()
                assert b.get(y.core.id, SOLO) is None
            else:
                assert b.sync_state() == SyncState(True, "conflict", "ok")
                assert b.get(y.core.id, SOLO) is not None
        finally:
            a.close()
            b.close()

    def pruned_elsewhere(top: Path) -> None:
        """a forgets an item (a rewrite, pushed: the remote prunes the root b's reclone
        landed); then b opens synced and reclones again with no flag."""
        a = GitStore(top / "kb-0", embedder, clock=clock, remote=top / "remote-0")
        try:
            a.forget(item.core.id, actor="p1")
            assert a.sync_state() == SyncState(False, None, "ok")
            b = GitStore(top / "kb-1", embedder, clock=clock, remote=top / "remote-1")
            try:
                assert b.sync_state() == SyncState(False, None, "ok")
                assert b.snapshot() == a.snapshot()
                b.reclone()
            finally:
                b.close()
        finally:
            a.close()

    top = copy()
    recording = RecordingGit(top / "kb-1" / LOCAL / "home")
    store = reopen(top, recording)
    try:
        start = len(recording.calls)
        store.reclone(discard_unpushed=True)
    finally:
        store.close()
    calls = [args for _, args in recording.calls]
    assert len(calls) - start > 10  # the control: the reclone's calls were recorded
    outcomes: set[bool] = set()
    for i in range(start, len(calls)):
        cmd = calls[i][0]
        k = sum(1 for args in calls[: i + 1] if args[0] == cmd)
        top = copy()
        runner = CrashingGit(top / "kb-1" / LOCAL / "home", _Crash(), _crash_on(cmd, k))
        stood = killed(top, runner)
        whole(top, stood)
        outcomes.add(stood)
        if stood:
            top = copy()
            runner = CrashingGit(top / "kb-1" / LOCAL / "home", _Crash(), _crash_on(cmd, k))
            assert killed(top, runner)
            pruned_elsewhere(top)
    assert outcomes == {True, False}

    # The commit's own record write killed: its journal is `moving`, so the commit stood.
    real = hivewise_git.repos.write_sync_record
    armed = [False]

    def write_sync_record(root: Path, record: Any) -> None:
        if armed[0]:
            armed[0] = False
            raise _Crash
        real(root, record)

    monkeypatch.setattr(hivewise_git.repos, "write_sync_record", write_sync_record)
    for then_pruned in (False, True):
        top = copy()
        before = RepoSet(top / "kb-1", git).tip("")
        store = reopen(top, Git(top / "kb-1" / LOCAL / "home"))
        armed[0] = True
        try:
            with pytest.raises(_Crash):
                store.reclone(discard_unpushed=True)
        finally:
            store.close()
        assert not armed[0]  # the control: the record write was reached
        assert _phase(top / "kb-1") == "moving"
        assert _stood(top / "kb-1", git, before)
        if then_pruned:
            pruned_elsewhere(top)
        else:
            whole(top, True)


def test_a_killed_push_pruned_elsewhere_is_recloned_with_nothing_lost(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # decision 39
    kb0 = tmp_path / "kb-0"
    a, b = _pair(tmp_path, embedder, clock, closing)
    f = make_item(claim=MARK)
    a.insert([f], actor="ingest")
    assert b.sync() == SyncState(False, None, "ok")
    a.close()
    remote_root = tmp_path / "remote-0" / "root"
    fired = [False]

    def p6(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        if fired[0] or args[0] != "update-ref" or Path(repo) != remote_root:
            return False
        fired[0] = True  # the push's first update-ref in the root: the one moving its main
        return True

    crashing = CrashingGit(kb0 / LOCAL / "home", _Crash(), p6, after=True)
    a = GitStore(kb0, embedder, clock=clock, remote=tmp_path / "remote-0", remote_git=crashing)
    x = make_item(claim="Landed at the remote by a push that was killed.")
    try:
        with pytest.raises(_Crash):
            a.insert([x], actor="ingest")
    finally:
        a.close()
    assert fired[0]
    assert b.sync() == SyncState(False, None, "ok")  # its standing settles a's push
    assert b.get(x.core.id, SOLO) is not None
    b.forget(f.core.id, actor="p1")  # a removing batch, pushed: the remote prunes a's root
    a = GitStore(kb0, embedder, clock=clock, remote=tmp_path / "remote-0")
    _kept(closing, a)
    assert a.sync_state() == SyncState(True, "stale", "ok")
    with pytest.raises(StoreError) as refused:
        a.reclone()
    assert str(refused.value) == UNPUSHED
    held = _held(kb0, git, MARK)
    assert held  # the control: F's text is there before the reclone
    a.reclone(discard_unpushed=True)
    got = a.get(x.core.id, SOLO)
    assert got is not None and got.core.claim == x.core.claim  # nothing was lost
    assert a.get(f.core.id, SOLO) is None
    held = _held(kb0, git, MARK)
    assert not held
    assert a.sync_state() == SyncState(False, None, "ok")
