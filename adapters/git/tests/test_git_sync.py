"""Where a clone stands against its remote, and its pull and push (Task 8).

`Sync.standing()` applies the binding rule (ruling M5b2b-R13-1) before it settles or writes
anything in the remote, then compares the local root's `main`, the remote root's and the base
the sync file records; `pull` lands the remote's tip through the batch journal, its sync record
riding in that journal (ruling M5b2b-R15-1), and `push` lands the local tips at the remote
through its compare-and-swap. Every `Sync` call runs inside the remote's `held()`.
"""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.git
import hivewise_git.repos
from hivewise_core.errors import StoreError
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable.layout import batch_name
from hivewise_core.testing.factories import T0, FakeClock
from hivewise_core.testing.portability import SYNTHETIC_SECRET
from hivewise_git.git import Git, GitError
from hivewise_git.remote import LOCK, PUSH, REMOTE_UNREACHABLE, Moved, RemoteSet, secret_check
from hivewise_git.repos import DAMAGED, LOCAL, REMOTE_DAMAGED, SYNC, RepoSet
from hivewise_git.store import GitStore, SyncState
from hivewise_git.sync import Sync, SyncFile, read_sync, write_sync
from hivewise_git.testing import (
    CrashingGit,
    _bare_hook,
    _bare_main_of,
    _bare_repositories,
    _Crash,
    _crash_on,
    _held,
    _root,
)

KEY = "records/keys/k1.json"
PLATFORM = "scopes/team/platform"
FINANCE = "scopes/team/finance"
ITEM = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"  # test_git_remote.py's, repeated
FINANCE_ITEM = f"{FINANCE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB1.md"
OTHER = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md"
FIRST = {ITEM: "platform claim\n", KEY: '{"key": 1}\n'}
SECOND = {FINANCE_ITEM: "finance claim\n"}
CHECK1 = secret_check(SYNTHETIC_SECRET)  # test_git_push.py's, repeated
ID1, ID2 = "a1" * 16, "b2" * 16
MARK = "FORGOTTEN zebrafish claim"
DOOMED = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FD0.md"
WITH_DOOMED = {**FIRST, DOOMED: f"{MARK}\n"}


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


class RecordingGit(Git):
    def __init__(self, home: Path) -> None:
        super().__init__(home)
        self.calls: list[tuple[Path, tuple[str, ...]]] = []

    def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
        self.calls.append((repo, args))
        return super().run(repo, *args, **kwargs)


def _directory(path: Path) -> Path:
    path.mkdir()
    path.chmod(0o700)
    return path


def _sync(
    top: Path,
    name: str,
    remote_root: Path,
    *,
    git: Git | None = None,
    remote_git: Git | None = None,
) -> Sync:
    """A `Sync` of the store at `top / name` (made holding only `local/` when missing) against
    `remote_root`, each runner its own unless given."""
    if not (top / name).exists():
        _root(top, name)
    local = RepoSet(top / name, git or Git(top / f"{name}-home"))
    return Sync(local, RemoteSet(remote_root, remote_git or Git(top / f"{name}-remote-home")))


def _standing(sync: Sync) -> str:
    with sync.remote.held():
        return sync.standing()


def _bind(sync: Sync, remote_id: str) -> None:
    with sync.remote.held():
        sync.bind(remote_id)


def _pull(sync: Sync, sequence: int) -> None:
    with sync.remote.held():
        sync.pull(batch_name(sequence, "0000beef"), at=T0)


def _push(sync: Sync, *, seed: bool = False) -> None:
    with sync.remote.held():
        sync.push(CHECK1, seed=seed)


def _batch(
    sync: Sync, sequence: int, writes: dict[str, str], deletes: tuple[str, ...] = ()
) -> None:
    assert sync.repos.commit(batch_name(sequence, "0000abcd"), writes, deletes, at=T0)


def _seeded(
    top: Path, remote_root: Path, writes: dict[str, str] = FIRST, *, ident: str = ID1
) -> Sync:
    """`a`: a store of one batch that seeds the remote, bound to `ident`."""
    a = _sync(top, "a", remote_root)
    _batch(a, 1, writes)
    _bind(a, ident)
    _push(a, seed=True)
    return a


def _cloned(top: Path, remote_root: Path, name: str = "b") -> Sync:
    """A store cloned from the remote: bound to ID1, then pulled."""
    clone = _sync(top, name, remote_root)
    _bind(clone, ID1)
    _pull(clone, 1)
    return clone


def _pair(top: Path, writes: dict[str, str] = FIRST) -> tuple[Sync, Sync, Path]:
    """`a` seeded with `writes` and `b` cloned from it, under `top`, with their remote."""
    top.mkdir()
    remote_root = _directory(top / "remote")
    a = _seeded(top, remote_root, writes)
    return a, _cloned(top, remote_root), remote_root


def _name(repos: RepoSet, directory: Path) -> str:
    return "" if directory == repos.root else directory.relative_to(repos.root).as_posix()


def _tips(sync: Sync) -> dict[str, str | None]:
    """Every local repository of the store by name, each with its `main`."""
    names = [_name(sync.repos, directory) for directory in sync.repos.repositories()]
    return {name: sync.repos.tip(name) for name in names}


def _remote_tips(remote_root: Path) -> dict[str, str | None]:
    """Every bare repository under the remote, read from its files, each with its `main`."""
    return {
        path.relative_to(remote_root).as_posix(): _bare_main_of(path)
        for path in _bare_repositories(remote_root)
    }


def _count_settles(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """`RemoteSet.settle` wrapped to count its calls, each still running the real one."""
    calls: list[int] = []
    real = RemoteSet.settle

    def counting(self: RemoteSet) -> bool:
        calls.append(1)
        return real(self)

    monkeypatch.setattr(RemoteSet, "settle", counting)
    return calls


def _refusal(action: Callable[[], object]) -> tuple[type[Exception], str] | None:
    """The type and text of the `Exception` `action` raises; None when it returns."""
    try:
        action()
    except Exception as error:
        return type(error), str(error)
    return None


def _fetched(recording: RecordingGit) -> list[Path]:
    return [repo for repo, args in recording.calls if args[0] == "fetch"]


def _root_moves(remote_root: Path) -> Callable[[int, Path, tuple[str, ...]], bool]:
    """`CrashingGit`'s `when` for each `update-ref --stdin` in the remote's root repository:
    within a push, its P6, the compare-and-swap that is the commit point."""
    root = Path(os.path.abspath(remote_root)) / "root"
    return lambda count, repo, args: repo == root and args[:2] == ("update-ref", "--stdin")


def _killed_push(sync: Sync, remote_root: Path, error: BaseException) -> Sync:
    """`sync`'s store and remote, the remote run by a `CrashingGit` that raises `error` just
    after the push's root moved (P6)."""
    crashing = CrashingGit(sync.remote.git.home, error, _root_moves(remote_root), after=True)
    return Sync(sync.repos, RemoteSet(remote_root, crashing))


# --- push, pull and the table --------------------------------------------------------------


def test_a_push_then_a_pull_carries_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote_root = _directory(tmp_path / "remote")
    a = _sync(tmp_path, "a", remote_root)
    assert _standing(a) == "seed"
    _batch(a, 1, FIRST)
    _bind(a, ID1)
    _push(a, seed=True)
    assert _standing(a) == "synced"
    assert read_sync(a.repos.root).base == a.repos.tip("")
    assert read_sync(a.repos.root) == SyncFile(base=a.repos.tip(""), check=CHECK1, remote=ID1)
    with a.remote.held():
        assert a.remote.identity() == ID1

    b = _sync(tmp_path, "b", remote_root)
    settles = _count_settles(monkeypatch)
    assert _standing(b) == "clone"
    assert settles == []  # the unbound row decides before any settle()
    _bind(b, ID1)
    assert _standing(b) == "clone"
    assert settles == [1]  # control: a bound standing settles
    _pull(b, 1)
    assert b.repos.read() == a.repos.read()
    assert _standing(b) == "synced"
    assert read_sync(b.repos.root) == SyncFile(base=a.repos.tip(""), remote=ID1)

    _batch(a, 2, SECOND)
    assert _standing(a) == "ahead"
    _push(a)
    assert _standing(b) == "behind"
    _pull(b, 2)
    assert b.repos.read() == a.repos.read()
    assert _standing(b) == "synced"
    assert read_sync(b.repos.root).base == a.repos.tip("")


def test_standing_names_every_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # seed, clone, synced, ahead and behind, built one by one
    top = tmp_path / "one"
    top.mkdir()
    remote_root = _directory(top / "remote")
    a = _sync(top, "a", remote_root)
    assert _standing(a) == "seed"
    _batch(a, 1, FIRST)
    _bind(a, ID1)
    _push(a, seed=True)
    assert _standing(a) == "synced"
    b = _sync(top, "b", remote_root)
    assert _standing(b) == "clone"
    _bind(b, ID1)
    _pull(b, 1)
    assert _standing(b) == "synced"
    _batch(a, 2, SECOND)
    assert _standing(a) == "ahead"
    _push(a)
    assert _standing(b) == "behind"
    _pull(b, 2)
    assert _standing(b) == "synced"

    # diverged: b commits without pushing while a commits and pushes
    _batch(b, 3, {OTHER: "other claim\n"})
    _batch(a, 3, {FINANCE_ITEM: "finance two\n"})
    _push(a)
    assert _standing(b) == "diverged"

    # stale: b commits without pushing while a pushes a rewrite (a delete); c, which has
    # nothing unpushed, is behind after the same rewrite
    a2, b2, remote2 = _pair(tmp_path / "two", WITH_DOOMED)
    c2 = _cloned(tmp_path / "two", remote2, "c")
    _batch(b2, 2, {OTHER: "other claim\n"})
    _batch(a2, 2, {}, (DOOMED,))
    _push(a2)
    assert _standing(b2) == "stale"
    assert _standing(c2) == "behind"

    # stale: a store with commits of its own and no sync.json, against a remote holding another's
    d = _sync(tmp_path / "two", "d", remote2)
    _batch(d, 1, SECOND)
    assert _standing(d) == "stale"
    assert not (d.repos.root / SYNC).exists()

    # stale: a synced store against another remote (its own identity) holding another store
    top3 = tmp_path / "three"
    top3.mkdir()
    remote3 = _directory(top3 / "remote")
    e = _seeded(top3, remote3, SECOND, ident=ID2)
    assert _standing(e) == "synced"
    recorded, tips, remote_tips = read_sync(e.repos.root), _tips(e), _remote_tips(remote_root)
    other = Sync(e.repos, RemoteSet(remote_root, Git(top3 / "e-other-home")))
    assert _standing(other) == "stale"
    with other.remote.held():
        current = other.current()
    assert (current.base, current.check, current.remote) == (None, None, ID2)
    assert read_sync(e.repos.root) == recorded
    assert recorded.base is not None and recorded.check == CHECK1 and recorded.remote == ID2
    assert _tips(e) == tips
    assert _remote_tips(remote_root) == remote_tips
    assert _standing(e) == "synced"  # its own remote is still its own

    # the binding rule's rows: none of them settles
    settles = _count_settles(monkeypatch)
    # stale: bound to ID1, against a remote whose identity is ID2 through its push.json
    top4 = tmp_path / "four"
    top4.mkdir()
    remote4 = _directory(top4 / "remote")
    f = _sync(top4, "f", remote4)
    _batch(f, 1, FIRST)
    _bind(f, ID2)
    crashing = CrashingGit(top4 / "f-crash-home", _Crash(), _crash_on("fetch", 1))
    with pytest.raises(_Crash):
        _push(Sync(f.repos, RemoteSet(remote4, crashing)), seed=True)
    journal = (remote4 / PUSH).read_bytes()
    assert json.loads(journal)["id"] == ID2  # control: the remote's identity is the journal's
    settles.clear()
    against = Sync(a.repos, RemoteSet(remote4, Git(top4 / "a-home")))
    found = _standing(against)
    assert (remote4 / PUSH).read_bytes() == journal  # left as it was: never settled
    assert settles == []
    assert found == "stale"
    # missing: an unbound store with a commit, against an empty directory
    empty = _directory(top4 / "empty")
    g = _sync(top4, "g", empty)
    _batch(g, 1, FIRST)
    assert _standing(g) == "missing"
    assert settles == []
    assert os.listdir(empty) == [LOCK]
    # REMOTE_DAMAGED: an unbound store, against a directory holding root/ and no id
    rooted = _directory(top4 / "rooted")
    _directory(rooted / "root")
    h = _sync(top4, "h", rooted)
    with pytest.raises(StoreError) as caught:
        _standing(h)
    assert str(caught.value) == REMOTE_DAMAGED
    assert settles == []
    assert sorted(os.listdir(rooted)) == [LOCK, "root"]
    assert os.listdir(rooted / "root") == []


def test_a_pull_walks_every_repository_it_fetches_from(tmp_path: Path, git: Git) -> None:
    a, b, remote_root = _pair(tmp_path / "t")
    _batch(a, 2, {ITEM: "platform two\n"})
    _push(a)
    platform = remote_root / PLATFORM
    tip = _bare_main_of(platform)
    assert tip is not None
    _bare_hook(git, platform, tip)
    recording = RecordingGit(b.repos.git.home)
    pulled = Sync(RepoSet(b.repos.root, recording), b.remote)
    before = (b.repos.read(), _tips(b), read_sync(b.repos.root))
    refused = _refusal(lambda: _pull(pulled, 2))
    assert _fetched(recording) == []
    assert refused == (StoreError, REMOTE_DAMAGED)
    assert (b.repos.read(), _tips(b), read_sync(b.repos.root)) == before
    assert not (b.repos.root / hivewise_git.repos.JOURNAL).exists()


def test_an_empty_directory_where_the_remote_was_is_missing(tmp_path: Path) -> None:
    remote_root = _directory(tmp_path / "remote")
    a = _seeded(tmp_path, remote_root)
    assert _standing(a) == "synced"
    with a.remote.held():
        identity = a.remote.identity()
    assert identity == ID1
    os.rename(remote_root, tmp_path / "remote-away")
    _directory(remote_root)
    before = (a.repos.read(), _tips(a), read_sync(a.repos.root))
    assert _standing(a) == "missing"
    with pytest.raises(ValueError):
        _pull(a, 2)
    assert (a.repos.read(), _tips(a), read_sync(a.repos.root)) == before
    assert os.listdir(remote_root) == [LOCK]

    # a seed bound before a first push that never landed (base None), against the empty one
    b = _sync(tmp_path, "b", remote_root)
    _batch(b, 1, SECOND)
    write_sync(b.repos.root, SyncFile(remote=identity))
    assert _standing(b) == "missing"
    assert os.listdir(remote_root) == [LOCK]
    assert read_sync(b.repos.root) == SyncFile(remote=identity)


def _identity_at(remote_root: Path, home: Path) -> str | None:
    """The remote's identity, read under its lock by a runner of its own."""
    found = RemoteSet(remote_root, Git(home))
    with found.held():
        return found.identity()


def test_a_second_seed_keeps_the_identity_the_store_bound(tmp_path: Path) -> None:  # M-3
    embedder, clock = FakeEmbedder(16), FakeClock()
    root, remote_root = tmp_path / "kb", _directory(tmp_path / "remote")
    # The store's first seed: bound to a new identity I, its push killed at its first fetch,
    # after the journal (P3).
    crashing = CrashingGit(tmp_path / "crash-home", _Crash(), _crash_on("fetch", 1))
    with pytest.raises(_Crash):
        GitStore(root, embedder, clock=clock, remote=remote_root, remote_git=crashing)
    bound = read_sync(root).remote
    assert bound is not None
    assert json.loads((remote_root / PUSH).read_bytes())["id"] == bound  # the push stood at P3
    store = GitStore(root, embedder, clock=clock, remote=remote_root)
    try:
        assert not (remote_root / PUSH).exists()  # the open's standing settled: undone
        assert read_sync(root).base is None
        assert _identity_at(remote_root, tmp_path / "id-home") is None
        assert store.sync(seed=True) == SyncState(False, None, "ok")  # the operator's seed
        assert read_sync(root).remote == bound
        assert _identity_at(remote_root, tmp_path / "id-home") == bound
    finally:
        store.close()

    # The control: the same store, its seed landed (base set), seeding a new, empty directory
    # draws an identity other than I.
    assert read_sync(root).base is not None
    other = _directory(tmp_path / "other")
    store = GitStore(root, embedder, clock=clock, remote=other)
    try:
        assert store.sync(seed=True) == SyncState(False, None, "ok")
        drawn = read_sync(root).remote
        assert drawn is not None and drawn != bound
        assert _identity_at(other, tmp_path / "id-home") == drawn
    finally:
        store.close()


@pytest.mark.parametrize("seeded", [False, True])
def test_a_seed_reuses_only_an_identity_its_own_seed_drew(tmp_path: Path, seeded: bool) -> None:
    """A binding with `base` None that no seed of this store drew (a reclone's, killed or
    refused after its `Sync.bind`) is never carried into a new directory (the final review's
    I-1); the control: one its own seed drew and recorded is (M-3)."""
    embedder, clock = FakeEmbedder(16), FakeClock()
    root, first = tmp_path / "kb", _directory(tmp_path / "remote")
    GitStore(root, embedder, clock=clock, remote=first).close()  # seeded and landed
    write_sync(root, SyncFile(remote=ID1, seeded=ID1 if seeded else None))
    empty = _directory(tmp_path / "empty")
    store = GitStore(root, embedder, clock=clock, remote=empty)
    try:
        assert os.listdir(empty) == [LOCK]  # the open wrote nothing: bound, not seeding
        assert store.sync(seed=True) == SyncState(False, None, "ok")
        drawn = read_sync(root).remote
        assert _identity_at(empty, tmp_path / "id-home") == drawn
        assert (drawn == ID1) is seeded
        assert read_sync(root).seeded is None  # the record ends when the seed lands
    finally:
        store.close()


def test_push_and_pull_refuse_a_directory_they_are_not_bound_to(tmp_path: Path) -> None:
    empty = _directory(tmp_path / "empty")
    s = _sync(tmp_path, "s", empty)
    _batch(s, 1, FIRST)
    bound = _sync(tmp_path, "bound", empty)
    _batch(bound, 1, FIRST)
    _bind(bound, ID1)
    refused = [_refusal(lambda: _push(bound))]  # bound to ID1, against an empty directory
    refused += [_refusal(lambda: _push(s)), _refusal(lambda: _push(s, seed=True))]  # unbound
    assert os.listdir(empty) == [LOCK]
    assert [None if found is None else found[0] for found in refused] == [ValueError] * 3

    remote_root = _directory(tmp_path / "remote")
    _seeded(tmp_path, remote_root)  # identity ID1
    tips = _remote_tips(remote_root)
    assert "root" in tips  # control: the seeded remote holds root/
    t = _sync(tmp_path, "t", remote_root)
    _batch(t, 1, SECOND)
    _bind(t, ID2)
    before = (t.repos.read(), _tips(t))
    with pytest.raises(ValueError):
        _push(t)
    with pytest.raises(ValueError):
        _pull(t, 2)
    assert (t.repos.read(), _tips(t)) == before
    assert _remote_tips(remote_root) == tips

    u = _sync(tmp_path, "u", remote_root)
    _batch(u, 1, SECOND)
    _bind(u, ID1)
    with pytest.raises(ValueError):
        _push(u, seed=True)
    assert _remote_tips(remote_root) == tips
    assert os.listdir(empty) == [LOCK]


def test_a_pulled_rewrite_is_a_re_clone_in_place(tmp_path: Path, git: Git) -> None:
    a, b, _ = _pair(tmp_path / "t", WITH_DOOMED)
    held = _held(b.repos.root, git, MARK)
    assert held
    _batch(a, 2, {}, (DOOMED,))
    _push(a)
    assert _standing(b) == "behind"
    _pull(b, 2)
    held = _held(b.repos.root, git, MARK)
    assert not held
    assert b.repos.read() == a.repos.read()
    assert _standing(b) == "synced"


def test_ancestry_is_asked_of_the_remote(tmp_path: Path, git: Git) -> None:
    a, b, _ = _pair(tmp_path / "t", WITH_DOOMED)
    base = read_sync(b.repos.root).base
    assert base is not None
    _batch(b, 2, {}, (DOOMED,))  # a local rewrite
    lacks = git.run(b.repos.root, "cat-file", "-e", base, ok=(0, 1, 128)).returncode != 0
    assert lacks  # b's base is pruned from b
    _batch(a, 2, SECOND)
    _push(a)
    recording = RecordingGit(b.repos.git.home)
    asked = Sync(RepoSet(b.repos.root, recording), b.remote)
    assert _standing(asked) == "diverged"  # the remote still holds the base
    assert _fetched(recording) == []


def test_a_push_whose_base_moved_is_refused_by_the_compare_and_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b, remote_root = _pair(tmp_path / "t")
    _batch(b, 2, {OTHER: "other claim\n"})
    _batch(a, 2, SECOND)
    _push(a)
    assert _standing(b) == "diverged"
    tips, recorded = _remote_tips(remote_root), read_sync(b.repos.root)
    assert tips["root"] == a.repos.tip("")
    monkeypatch.setattr(Sync, "standing", lambda self: "ahead")  # Sync.standing bypassed
    with pytest.raises(Moved):
        _push(b)
    assert _remote_tips(remote_root) == tips
    assert read_sync(b.repos.root) == recorded


def test_standing_settles_a_dead_push_first(tmp_path: Path) -> None:
    # a's push killed just after the root's update-ref
    top = tmp_path / "one"
    a, b, remote_root = _pair(top)
    base = read_sync(a.repos.root).base
    _batch(a, 2, SECOND)
    with pytest.raises(_Crash):
        _push(_killed_push(a, remote_root, _Crash()))
    assert (remote_root / PUSH).exists()  # control: the push's journal stands
    assert _remote_tips(remote_root)["root"] == a.repos.tip("")  # control: its root moved
    assert read_sync(a.repos.root).base == base
    assert _standing(b) == "behind"
    assert not (remote_root / PUSH).exists()
    with b.remote.held():
        root = b.remote.tip("")
        assert root is not None
        pins = b.remote.pins(root)
        assert FINANCE in pins
        assert pins == {scope: b.remote.tip(scope) for scope in pins}
    _pull(b, 2)
    assert b.repos.read() == a.repos.read()
    # b pushes a non-removing batch on top; a's base is still the one before its killed push
    _batch(b, 3, {OTHER: "other claim\n"})
    assert _standing(b) == "ahead"
    _push(b)
    fresh = _sync(top, "a", remote_root)
    assert read_sync(fresh.repos.root).base == base
    assert _standing(fresh) == "behind"  # L, a's own pushed root, is an ancestor of R
    _pull(fresh, 3)
    assert fresh.repos.read() == b.repos.read()
    assert _standing(fresh) == "synced"

    # the same kill on a fresh pair, then b pushes a removing batch (decision 39)
    top2 = tmp_path / "two"
    a2, b2, remote2 = _pair(top2, WITH_DOOMED)
    _batch(a2, 2, SECOND)
    with pytest.raises(_Crash):
        _push(_killed_push(a2, remote2, _Crash()))
    assert _standing(b2) == "behind"
    _pull(b2, 2)
    _batch(b2, 3, {}, (DOOMED,))
    assert _standing(b2) == "ahead"
    _push(b2)
    assert _standing(_sync(top2, "a", remote2)) == "stale"

    # the same with a GitError after the root's update-ref: the push stands and returns
    a3, b3, remote3 = _pair(tmp_path / "three")
    _batch(a3, 2, SECOND)
    _push(_killed_push(a3, remote3, GitError("update-ref", 1)))
    assert not (remote3 / PUSH).exists()
    assert _standing(a3) == "synced"
    assert read_sync(a3.repos.root).base == a3.repos.tip("")
    _pull(b3, 2)
    assert b3.repos.read() == a3.repos.read()


@pytest.mark.parametrize("kill", ["second fetch", "first update-ref", "sync record"])
def test_a_killed_pull_is_whole_at_the_next_standing(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch, kill: str
) -> None:
    a, b, remote_root = _pair(tmp_path / "t")
    _batch(a, 2, {DOOMED: f"{MARK}\n"})
    _push(a)
    r0 = a.repos.tip("")
    home = b.repos.git.home
    runner: Git = Git(home)
    if kill == "second fetch":
        runner = CrashingGit(home, _Crash(), _crash_on("fetch", 2))
    elif kill == "first update-ref":
        runner = CrashingGit(home, _Crash(), _crash_on("update-ref", 1), after=True)
    else:
        real = hivewise_git.repos.write_sync_record
        fired: list[int] = []

        def once(root: Path, record: Any) -> None:
            if not fired:
                fired.append(1)
                raise _Crash
            real(root, record)

        monkeypatch.setattr(hivewise_git.repos, "write_sync_record", once)
    killed = Sync(RepoSet(b.repos.root, runner), b.remote)
    with pytest.raises(_Crash):
        _pull(killed, 2)
    RepoSet(b.repos.root, Git(home)).recover()
    if kill == "second fetch":
        assert not (b.repos.root / hivewise_git.repos.JOURNAL).exists()
        assert _standing(b) == "behind"
        _pull(b, 3)
        assert b.repos.read() == a.repos.read()
        assert _standing(b) == "synced"
        return
    # killed at or after the moving journal: recover() wrote the journal's record
    assert read_sync(b.repos.root).base == r0
    held = _held(b.repos.root, git, MARK)
    assert held  # control: b holds DOOMED's text
    _batch(a, 3, {}, (DOOMED,))  # a rewrite: the remote prunes r0 and b's older base
    _push(a)
    assert _standing(b) == "behind"  # L == base
    _pull(b, 3)
    assert b.repos.read() == a.repos.read()
    held = _held(b.repos.root, git, MARK)
    assert not held
    assert read_sync(b.repos.root).base == _remote_tips(remote_root)["root"]


def test_a_remote_gone_inside_its_block_is_the_remotes_error(tmp_path: Path) -> None:
    # Review Focus 1 (T5's carry): a remote directory that vanishes inside held() is never
    # read as a standing (stale, or seed for an unbound store), and nothing is written
    remote_root = _directory(tmp_path / "remote")
    a = _seeded(tmp_path, remote_root)
    c = _sync(tmp_path, "c", remote_root)  # unbound, with no commit
    recorded = read_sync(a.repos.root)
    away = tmp_path / "remote-away"
    with a.remote.held():
        assert a.standing() == "synced"
        os.rename(remote_root, away)
        with pytest.raises(StoreError) as caught:
            a.standing()
        assert str(caught.value) == REMOTE_UNREACHABLE
    assert read_sync(a.repos.root) == recorded
    os.rename(away, remote_root)
    with c.remote.held():
        assert c.standing() == "clone"  # control: with the directory there
        os.rename(remote_root, away)
        with pytest.raises(StoreError) as caught:
            c.standing()
        assert str(caught.value) == REMOTE_UNREACHABLE
    assert not (c.repos.root / SYNC).exists()
    assert sorted(os.listdir(away)) == sorted([LOCK, "id", "check", "root", "scopes"])


def test_a_remote_gone_inside_a_write_block_fails_push_and_pull_with_the_remotes_error(
    tmp_path: Path,
) -> None:
    # Review Focus 1 (fix round 1): one held() block covers a whole write, so a remote that
    # vanishes after its standing is the remote's error at push and pull, never a ValueError
    a, b, remote_root = _pair(tmp_path / "t")
    away = tmp_path / "t" / "remote-away"
    _batch(a, 2, SECOND)
    recorded, tips = read_sync(a.repos.root), _tips(a)
    with a.remote.held():
        assert a.standing() == "ahead"
        os.rename(remote_root, away)
        refused = [_refusal(lambda: a.push(CHECK1)), _refusal(lambda: a.push(CHECK1, seed=True))]
    assert refused == [(StoreError, REMOTE_UNREACHABLE)] * 2
    assert (read_sync(a.repos.root), _tips(a)) == (recorded, tips)
    os.rename(away, remote_root)
    _push(a)  # control: with the directory back, the push lands
    recorded, before = read_sync(b.repos.root), (b.repos.read(), _tips(b))
    with b.remote.held():
        assert b.standing() == "behind"
        os.rename(remote_root, away)
        refused = [_refusal(lambda: b.pull(batch_name(2, "0000beef"), at=T0))]
    assert refused == [(StoreError, REMOTE_UNREACHABLE)]
    assert read_sync(b.repos.root) == recorded
    assert (b.repos.read(), _tips(b)) == before
    assert not (b.repos.root / hivewise_git.repos.JOURNAL).exists()


# --- the sync file -------------------------------------------------------------------------


def test_the_sync_file_is_durable_and_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, "kb")
    assert read_sync(root) == SyncFile()  # a missing file
    synced: list[object] = []
    real = hivewise_git.repos.durable

    def recording(target: int | Path, *, follow: bool = False) -> None:
        synced.append(os.fstat(target).st_ino if isinstance(target, int) else target)
        real(target, follow=follow)

    monkeypatch.setattr(hivewise_git.repos, "durable", recording)
    full = SyncFile(base="ab" * 20, check="cd" * 32, remote=ID1, blocked="conflict", last="secret")
    write_sync(root, full)
    assert read_sync(root) == full
    assert os.stat(root / SYNC).st_ino in synced  # the temporary file's descriptor
    assert root / LOCAL in synced
    assert not [name for name in os.listdir(root / LOCAL) if name != "sync.json"]
    for state in (
        SyncFile(base="ef" * 20),
        SyncFile(check="01" * 32),
        SyncFile(remote=ID2),
        SyncFile(remote=ID2, seeded=ID2),
        SyncFile(blocked="stale"),
        SyncFile(blocked="rules"),
        SyncFile(last="unreachable"),
        SyncFile(last="locked"),
        SyncFile(last="damaged"),
        SyncFile(last="failed"),
        SyncFile(),
    ):
        write_sync(root, state)
        assert read_sync(root) == state
    # `seeded` is written only while it is set, so every other file keeps the five keys
    write_sync(root, SyncFile(remote=ID2))
    assert sorted(json.loads((root / SYNC).read_bytes())) == [
        "base",
        "blocked",
        "check",
        "last",
        "remote",
    ]

    shaped = {"base": None, "check": None, "remote": None, "blocked": None, "last": "ok"}
    bad = [
        json.dumps({**shaped, "zebrafish": 1}).encode(),
        json.dumps({**shaped, "base": "a" * 39}).encode(),
        json.dumps({**shaped, "base": "zebrafish" + "a" * 31}).encode(),
        json.dumps({**shaped, "check": "a" * 63}).encode(),
        json.dumps({**shaped, "remote": "zebrafish"}).encode(),
        json.dumps({**shaped, "seeded": "zebrafish"}).encode(),
        json.dumps({**shaped, "blocked": "zebrafish"}).encode(),
        json.dumps({**shaped, "last": "zebrafish"}).encode(),
        json.dumps({**shaped, "last": None}).encode(),
        json.dumps({**shaped, "base": 7}).encode(),
        json.dumps(["zebrafish"]).encode(),
        b"zebrafish \xff not json",
    ]
    for data in bad:
        (root / SYNC).write_bytes(data)
        with pytest.raises(StoreError) as caught:
            read_sync(root)
        assert str(caught.value) == DAMAGED
        shown = f"{caught.value!s} {caught.value!r}"
        quoted = "zebra" in shown or "a" * 31 in shown
        assert not quoted
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    marked = sum(b"zebrafish" in data for data in bad)
    assert marked == 8  # control: the files hold the text the check looks for
