import json
import os
import re
import shutil
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.git
import hivewise_git.remote
import hivewise_git.repos
import hivewise_git.store
from hivewise_core.errors import StoreError
from hivewise_core.portable.layout import batch_name
from hivewise_core.testing.factories import T0
from hivewise_core.testing.portability import SYNTHETIC_SECRET
from hivewise_git.git import Git, GitError
from hivewise_git.remote import (
    CHECK,
    ID,
    LOCK,
    MOVED,
    PUSH,
    Moved,
    Push,
    RemoteSet,
    same_check,
    secret_check,
)
from hivewise_git.repos import BARE_RULES, DAMAGED, MAIN, REMOTE_DAMAGED, RepoSet, allowed
from hivewise_git.testing import (
    CrashingGit,
    _bare_main_of,
    _bare_repositories,
    _Crash,
    _crash_on,
    _fast,
    _no_sync,
    _remote_held,
    _root,
)

KEY = "records/keys/k1.json"
PLATFORM = "scopes/team/platform"
FINANCE = "scopes/team/finance"
ITEM = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"  # test_git_remote.py's, repeated
FINANCE_ITEM = f"{FINANCE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB1.md"
FIRST = {ITEM: "platform claim\n", KEY: '{"key": 1}\n'}
SECOND = {FINANCE_ITEM: "finance claim\n"}
REPOS = ("", FINANCE, PLATFORM)
CHECK1 = secret_check(SYNTHETIC_SECRET)
CHECK2 = secret_check("cd" * 32)  # another secret's check: 64 hex digits, not CHECK1
ID1, ID2 = "a1" * 16, "b2" * 16
MARK = "FORGOTTEN zebrafish claim"
DOOMED = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FD0.md"
_STAGED_REF = re.compile(r"refs/hivewise/staged/[0-9a-f]{40}")


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def remote_git(tmp_path: Path) -> Git:
    return Git(tmp_path / "remote-home")


@pytest.fixture
def remote(tmp_path: Path, remote_git: Git) -> RemoteSet:
    return RemoteSet(_directory(tmp_path / "remote"), remote_git)


@pytest.fixture
def store(tmp_path: Path, git: Git) -> RepoSet:
    """A store at `tmp_path / "kb"` of two batches, as test_git_remote.py's `_seeded` makes
    them, not mirrored."""
    return _two_batches(tmp_path, git, "kb")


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


def _one_batch(tmp_path: Path, git: Git, name: str) -> RepoSet:
    store = RepoSet(_root(tmp_path, name), git)
    assert store.commit(batch_name(1, "0000abcd"), FIRST, [], at=T0)
    return store


def _two_batches(tmp_path: Path, git: Git, name: str) -> RepoSet:
    store = _one_batch(tmp_path, git, name)
    assert store.commit(batch_name(2, "0000abcd"), SECOND, [], at=T0)
    return store


def _commit(
    store: RepoSet, sequence: int, writes: dict[str, str], deletes: tuple[str, ...] = ()
) -> None:
    assert store.commit(batch_name(sequence, "0000abcd"), writes, deletes, at=T0)


def _names(store: RepoSet) -> list[str]:
    return [
        "" if path == store.root else str(path.relative_to(store.root))
        for path in store.repositories()
    ]


def _push_of(store: RepoSet, base: str | None, check: str = CHECK1, id: str = ID1) -> Push:
    """A push of every repository's tip."""
    tips: dict[str, str] = {}
    for repo in _names(store):
        tip = store.tip(repo)
        assert tip is not None
        tips[repo] = tip
    return Push(root=tips[""], base=base, tips=tips, check=check, id=id)


def _receive(remote: RemoteSet, store: RepoSet, push: Push) -> bool:
    with remote.held():
        return remote.receive(store, push)


def _settle(root: Path, home: Path) -> bool:
    settler = RemoteSet(root, Git(home))
    with settler.held():
        return settler.settle()


def _refs(git: Git, bare: Path) -> list[str]:
    return git.run(bare, "for-each-ref", "--format=%(refname)", bare=True).stdout.decode().split()


def _state(git: Git, root: Path) -> dict[str, tuple[str | None, list[str]]]:
    return {
        str(bare.relative_to(root)): (_bare_main_of(bare), sorted(_refs(git, bare)))
        for bare in _bare_repositories(root)
    }


def _tips(remote: RemoteSet) -> dict[str, str | None]:
    return {repo: remote.tip(repo) for repo in REPOS}


def _local_tips(store: RepoSet) -> dict[str, str | None]:
    return {repo: store.tip(repo) for repo in REPOS}


def _commit_objects(git: Git, bare: Path) -> int:
    out = git.run(
        bare,
        "cat-file",
        "--batch-all-objects",
        "--batch-check=%(objecttype)",
        bare=True,
    ).stdout
    return out.decode().split().count("commit")


def _fsck(git: Git, bare: Path) -> None:
    git.run(bare, "fsck", "--strict", bare=True)  # a GitError unless it exits 0


def _whole(git: Git, root: Path) -> None:
    """No push.json, and every bare repository the adapter's walk lists, each allowed."""
    assert not os.path.lexists(root / PUSH)
    walked = RemoteSet(root, git)
    found = _bare_repositories(root)
    assert {walked.directory(repo) for repo in walked.repositories()} == set(found)
    for bare in found:
        assert allowed(bare, BARE_RULES) is None


def _empty(root: Path) -> bool:
    return _bare_repositories(root) == [] and sorted(os.listdir(root)) == [LOCK]


def _calls_of(
    home: Path, root: Path, store: RepoSet, push: Push
) -> list[tuple[Path, tuple[str, ...]]]:
    recording = RecordingGit(home)
    assert _receive(RemoteSet(root, recording), store, push)
    return recording.calls


def _kill(
    home: Path,
    root: Path,
    store: RepoSet,
    push: Push,
    calls: list[tuple[Path, tuple[str, ...]]],
    i: int,
    after: bool,
) -> None:
    """The push at `root` killed at `calls[i]` (counted as the sketches count it)."""
    command = calls[i][1][0]
    count = sum(1 for _, args in calls[: i + 1] if args[0] == command)
    crashing = CrashingGit(home, _Crash(), _crash_on(command, count), after=after)
    with pytest.raises(_Crash):
        _receive(RemoteSet(root, crashing), store, push)


# --- a push ------------------------------------------------------------------------------------


def test_a_push_lands_every_repository(
    tmp_path: Path, git: Git, store: RepoSet, remote: RemoteSet
) -> None:
    assert _receive(remote, store, _push_of(store, None)) is True
    assert remote.repositories() == list(REPOS)
    assert _tips(remote) == _local_tips(store)
    root = remote.tip("")
    assert root is not None and remote.pins(root) == store.pins()
    assert set(store.pins()) == {FINANCE, PLATFORM}
    bares = _bare_repositories(remote.root)
    assert len(bares) == 3
    for bare in bares:
        assert _refs(git, bare) == [MAIN]
        assert allowed(bare, BARE_RULES) is None
    _whole(git, remote.root)
    assert remote.check() == CHECK1
    names = [path.name for path in _all_files(remote.root)]
    assert "HEAD" in names  # control: the listing reaches into the repositories
    assert "FETCH_HEAD" not in names
    assert remote.identity() == ID1

    # The push Sync makes once it has recorded base: nothing to move, and no fetch.
    recording = RecordingGit(remote.git.home)
    again = RemoteSet(remote.root, recording)
    assert _receive(again, store, _push_of(store, root)) is False
    assert recording.calls  # control: it read the remote
    assert not any(args[0] == "fetch" for _, args in recording.calls)

    _commit(store, 3, {ITEM: "platform claim, edited\n"})
    assert _receive(remote, store, _push_of(store, root, id=ID2)) is True
    assert remote.tip(PLATFORM) == store.tip(PLATFORM)
    assert remote.identity() == ID1


def _all_files(top: Path) -> Iterator[Path]:
    for directory, _, files in os.walk(top, followlinks=False):
        for name in files:
            yield Path(directory) / name


def test_the_root_moves_after_every_fetch_and_before_any_scope(
    tmp_path: Path, store: RepoSet
) -> None:
    root = _directory(tmp_path / "remote")
    calls = _calls_of(tmp_path / "remote-home", root, store, _push_of(store, None))
    root_dir = root / "root"
    fetches = [i for i, (_, args) in enumerate(calls) if args[0] == "fetch"]
    moves = [(i, repo) for i, (repo, args) in enumerate(calls) if args[0] == "update-ref"]
    root_moves = [i for i, repo in moves if repo == root_dir]
    scope_moves = [i for i, repo in moves if repo != root_dir]
    assert len(fetches) == 3 and len(root_moves) == 1 and len(scope_moves) == 2
    assert max(fetches) < root_moves[0] < min(scope_moves)


def test_a_push_whose_base_moved_is_refused(
    tmp_path: Path, git: Git, store: RepoSet, remote: RemoteSet
) -> None:
    other = RepoSet(_root(tmp_path, "other"), git)
    _commit(other, 1, {ITEM: "the other store's claim\n", KEY: '{"key": 2}\n'})
    assert _receive(remote, other, _push_of(other, None))
    before = _state(git, remote.root)
    assert before  # control: the other store's push landed
    with pytest.raises(Moved) as caught:
        _receive(remote, store, _push_of(store, None))
    assert str(caught.value) == MOVED
    assert _state(git, remote.root) == before
    held = _remote_held(remote.root, git, SECOND[FINANCE_ITEM])
    assert not held
    _whole(git, remote.root)
    with remote.held():
        base = remote.tip("")
    assert _receive(remote, store, _push_of(store, base))  # control: the right base lands
    held = _remote_held(remote.root, git, SECOND[FINANCE_ITEM])
    assert held


def test_the_compare_and_swap_is_the_last_guard(
    tmp_path: Path, git: Git, store: RepoSet, remote: RemoteSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = RepoSet(_root(tmp_path, "other"), git)
    _commit(other, 1, {ITEM: "the other store's claim\n", KEY: '{"key": 2}\n'})
    assert _receive(remote, other, _push_of(other, None))
    before = _state(git, remote.root)
    real = RemoteSet.tip
    answered: list[str] = []

    def stale(self: RemoteSet, repo: str) -> str | None:
        if repo == "" and not answered:  # a lock that was not honoured: the stale base, once
            answered.append(repo)
            return None
        return real(self, repo)

    monkeypatch.setattr(RemoteSet, "tip", stale)
    recording = RecordingGit(remote.git.home)
    pushed = RemoteSet(remote.root, recording)
    with pytest.raises(Moved) as caught:
        _receive(pushed, store, _push_of(store, None))
    assert str(caught.value) == MOVED
    assert answered == [""]  # control: P1 read the stale base
    root_moves = [
        args
        for repo, args in recording.calls
        if args[:2] == ("update-ref", "--stdin") and repo == remote.directory("")
    ]
    assert len(root_moves) == 1  # refused by P6, whose old value is push.base
    monkeypatch.undo()
    assert _state(git, remote.root) == before
    held = _remote_held(remote.root, git, SECOND[FINANCE_ITEM])
    assert not held
    _whole(git, remote.root)


# --- a push cut short --------------------------------------------------------------------------


def test_a_crash_at_any_call_is_all_or_nothing(tmp_path: Path, git: Git, store: RepoSet) -> None:
    home = tmp_path / "remote-home"
    one = _one_batch(tmp_path, git, "one")
    assert store.descends("", _require(one.tip("")), _require(store.tip("")))  # one is batch 1
    template = _directory(tmp_path / "template")
    assert _receive(RemoteSet(template, Git(home)), one, _push_of(one, None))
    push = _push_of(store, one.tip(""))
    recorded = tmp_path / "recorded"
    shutil.copytree(template, recorded, symlinks=True)
    calls = _calls_of(home, recorded, store, push)
    assert len(calls) > 5
    # The positive control of the leak check below: the same scan finds the text in the
    # remote the whole push landed in, which still holds it.
    found = _remote_held(recorded, git, SECOND[FINANCE_ITEM])
    assert found
    old_tips, new_tips = _local_tips(one), _local_tips(store)
    outcomes: set[str] = set()
    for i in range(len(calls)):
        for after in (False, True):
            root = tmp_path / f"remote-{i}-{after}"
            shutil.copytree(template, root, symlinks=True)
            _kill(home, root, store, push, calls, i, after)
            _settle(root, home)
            checked = RemoteSet(root, Git(home))
            tips = _tips(checked)
            only_main = all(_refs(git, bare) == [MAIN] for bare in _bare_repositories(root))
            held = _remote_held(root, git, SECOND[FINANCE_ITEM])
            old = tips == old_tips and only_main and not held
            root_tip = tips[""]
            new = (
                tips == new_tips
                and root_tip is not None
                and checked.pins(root_tip) == {FINANCE: tips[FINANCE], PLATFORM: tips[PLATFORM]}
                and only_main
            )
            assert old or new, (i, calls[i][1][0], after)
            _whole(git, root)
            outcomes.add("old" if old else "new")
    assert outcomes == {"old", "new"}


def _require(value: str | None) -> str:
    assert value is not None
    return value


def test_a_failure_before_the_root_moves_is_undone(
    tmp_path: Path, git: Git, store: RepoSet, remote: RemoteSet
) -> None:  # Review Focus 5
    crashing = CrashingGit(remote.git.home, GitError("fetch", 128), _crash_on("fetch", 2))
    pushed = RemoteSet(remote.root, crashing)
    with pytest.raises(GitError) as caught:
        _receive(pushed, store, _push_of(store, None))
    assert caught.value.command == "fetch"
    assert crashing.counts["init"] == 2  # control: two repositories were made before it failed
    assert _empty(remote.root)
    assert pushed.check() is None
    assert pushed.identity() is None


def test_a_root_that_moved_before_its_update_ref_failed_is_rolled_forward(
    tmp_path: Path, git: Git, store: RepoSet, remote: RemoteSet
) -> None:
    error = GitError("update-ref", 1)
    crashing = CrashingGit(remote.git.home, error, _crash_on("update-ref", 1), after=True)
    pushed = RemoteSet(remote.root, crashing)
    assert _receive(pushed, store, _push_of(store, None)) is True
    root = remote.tip("")
    assert root is not None and root == store.tip("")
    pins = remote.pins(root)
    assert set(pins) == {FINANCE, PLATFORM}
    for scope, commit in pins.items():
        assert remote.tip(scope) == commit
    for bare in _bare_repositories(remote.root):
        assert not any(_STAGED_REF.fullmatch(ref) for ref in _refs(git, bare))
        _fsck(git, bare)
    _whole(git, remote.root)
    held = _remote_held(remote.root, git, FIRST[ITEM])
    assert held

    # control: the same failure before the call, so the root never moved
    fresh = _directory(tmp_path / "fresh")
    crashing = CrashingGit(remote.git.home, error, _crash_on("update-ref", 1))
    with pytest.raises(Moved):
        _receive(RemoteSet(fresh, crashing), store, _push_of(store, None))
    assert crashing.counts["update-ref"] == 1
    assert _empty(fresh)


def test_a_push_cut_short_inside_a_made_repository_is_undone(
    tmp_path: Path, git: Git, store: RepoSet
) -> None:
    home = tmp_path / "remote-home"
    one = _one_batch(tmp_path, git, "one")
    template = _directory(tmp_path / "template")
    assert _receive(RemoteSet(template, Git(home)), one, _push_of(one, None))
    push = _push_of(store, one.tip(""))  # batch 2 makes scopes/team/finance there
    for half_made in (False, True):
        root = tmp_path / f"remote-{half_made}"
        shutil.copytree(template, root, symlinks=True)
        crashing = CrashingGit(home, _Crash(), _crash_on("init", 1))
        with pytest.raises(_Crash):
            _receive(RemoteSet(root, crashing), store, push)
        made = root / FINANCE
        assert made.is_dir() and os.listdir(made) == []  # control: made, its init cut short
        if half_made:
            (made / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        assert _settle(root, home) is True
        assert not os.path.lexists(made)
        _whole(git, root)
        assert _tips(RemoteSet(root, Git(home))) == _local_tips(one)

    # A made root cut short the same way, on a first push: the third init, after both scopes.
    first = _directory(tmp_path / "first")
    crashing = CrashingGit(home, _Crash(), _crash_on("init", 3))
    with pytest.raises(_Crash):
        _receive(RemoteSet(first, crashing), store, _push_of(store, None))
    assert os.listdir(first / "root") == []  # control: the root made, its init cut short
    assert len(_bare_repositories(first)) == 2  # control: both scopes stand, whole
    assert _settle(first, home) is True
    assert _empty(first)


# --- a rewrite ---------------------------------------------------------------------------------


def test_a_rewrite_is_pruned_at_the_remote(git: Git, store: RepoSet, remote: RemoteSet) -> None:
    assert _receive(remote, store, _push_of(store, None))
    _commit(store, 3, {DOOMED: f"{MARK}\n"})
    assert _receive(remote, store, _push_of(store, remote.tip("")))
    held = _remote_held(remote.root, git, MARK)
    assert held  # control
    finance = remote.directory(FINANCE)
    finance_commits = _commit_objects(git, finance)
    assert finance_commits == 1
    _commit(store, 4, {}, (DOOMED,))  # a removing batch: a rewrite
    assert _receive(remote, store, _push_of(store, remote.tip("")))
    held = _remote_held(remote.root, git, MARK)
    assert not held
    assert _tips(remote) == _local_tips(store)
    for repo in ("", PLATFORM):
        assert _commit_objects(git, remote.directory(repo)) == 1
        _fsck(git, remote.directory(repo))
    assert _commit_objects(git, finance) == finance_commits  # untouched, keeps its commits
    assert remote.tip(FINANCE) == store.tip(FINANCE)
    _whole(git, remote.root)


def _doomed_template(tmp_path: Path, git: Git, store: RepoSet, home: Path) -> tuple[Path, Push]:
    """A remote holding DOOMED, and the push of the batch that removes it."""
    template = _directory(tmp_path / "template")
    remote = RemoteSet(template, Git(home))
    assert _receive(remote, store, _push_of(store, None))
    _commit(store, 3, {DOOMED: f"{MARK}\n"})
    assert _receive(remote, store, _push_of(store, remote.tip("")))
    base = remote.tip("")
    _commit(store, 4, {}, (DOOMED,))
    return template, _push_of(store, base)


def test_a_rewrite_that_dies_is_pruned_by_the_next_settle(
    tmp_path: Path, git: Git, store: RepoSet
) -> None:
    home = tmp_path / "remote-home"
    template, push = _doomed_template(tmp_path, git, store, home)
    before = _tips(RemoteSet(template, Git(home)))
    recorded = tmp_path / "recorded"
    shutil.copytree(template, recorded, symlinks=True)
    calls = _calls_of(home, recorded, store, push)
    p6 = next(i for i, (_, args) in enumerate(calls) if args[0] == "update-ref")
    assert calls[p6][0] == recorded / "root"  # the root's, the commit point
    kills = [(p6, True)] + [
        (i, after) for i in range(p6 + 1, len(calls)) for after in (False, True)
    ]
    for i, after in kills:
        root = tmp_path / f"remote-{i}-{after}"
        shutil.copytree(template, root, symlinks=True)
        _kill(home, root, store, push, calls, i, after)
        _settle(root, home)
        held = _remote_held(root, git, MARK)
        assert not held, (i, calls[i][1][0], after)
        assert _tips(RemoteSet(root, Git(home))) == _local_tips(store)
        _whole(git, root)
    assert len(kills) > 5  # control: the kills reach into P8's prune

    # control: killed before the root's update-ref, the push is undone and the text stays
    root = tmp_path / "remote-control"
    shutil.copytree(template, root, symlinks=True)
    _kill(home, root, store, push, calls, p6, False)
    assert _settle(root, home) is True
    assert _tips(RemoteSet(root, Git(home))) == before
    held = _remote_held(root, git, MARK)
    assert held
    _whole(git, root)


def test_a_staging_ref_a_dead_writer_left_goes_with_its_objects(
    tmp_path: Path, git: Git, store: RepoSet, remote: RemoteSet
) -> None:
    assert _receive(remote, store, _push_of(store, None))
    before = _tips(remote)
    assert all(before.values())  # none of the three is made by the next push
    text = "a dead writer's claim\n"
    _commit(store, 3, {f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FD1.md": text})
    crashing = CrashingGit(remote.git.home, _Crash(), _crash_on("update-ref", 1))
    with pytest.raises(_Crash):
        _receive(RemoteSet(remote.root, crashing), store, _push_of(store, before[""]))
    held = _remote_held(remote.root, git, text)
    assert held  # control: fetched, every fetch done, before P6
    for repo in ("", PLATFORM):
        assert any(_STAGED_REF.fullmatch(ref) for ref in _refs(git, remote.directory(repo)))
    assert _settle(remote.root, remote.git.home) is True
    for bare in _bare_repositories(remote.root):
        assert _refs(git, bare) == [MAIN]
    held = _remote_held(remote.root, git, text)
    assert not held
    assert _tips(remote) == before
    _whole(git, remote.root)


# --- durability, packs, the check and the identity ---------------------------------------------


def test_the_push_is_synced_before_its_journal_goes(
    tmp_path: Path, store: RepoSet, remote: RemoteSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    log: list[tuple[str, Any]] = []
    real_durable = hivewise_git.repos.durable
    real_replace, real_unlink = os.replace, os.unlink

    def durable(target: int | Path, *, follow: bool = False) -> None:
        if isinstance(target, int):
            log.append(("synced-fd", os.fstat(target).st_ino))
        else:
            log.append(("synced", Path(target)))
        real_durable(target, follow=follow)

    def replace_(source: Any, target: Any, *args: Any, **kwargs: Any) -> None:
        log.append(("renamed", (Path(target), os.lstat(source).st_ino)))
        real_replace(source, target, *args, **kwargs)

    def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        log.append(("unlinked", Path(path)))
        real_unlink(path, *args, **kwargs)

    class LoggingGit(Git):
        def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
            log.append(("git", (repo, args[0])))
            return super().run(repo, *args, **kwargs)

    logged = RemoteSet(remote.root, LoggingGit(remote.git.home))
    monkeypatch.setattr(hivewise_git.repos, "durable", durable)
    monkeypatch.setattr(os, "replace", replace_)
    monkeypatch.setattr(os, "unlink", unlink)
    assert _receive(logged, store, _push_of(store, None))
    monkeypatch.undo()

    renamed = next(
        i
        for i, (kind, value) in enumerate(log)
        if kind == "renamed" and value[0] == remote.root / PUSH
    )
    inode = log[renamed][1][1]
    writes = [
        i for i, (kind, value) in enumerate(log) if kind == "git" and value[1] in ("init", "fetch")
    ]
    root_sync = log.index(("synced", remote.root), renamed)
    assert log.index(("synced-fd", inode)) < renamed < root_sync < min(writes)
    root_move = next(
        i
        for i, (kind, value) in enumerate(log)
        if kind == "git" and value == (remote.directory(""), "update-ref")
    )
    gone = log.index(("unlinked", remote.root / PUSH))
    for repo in REPOS:
        directory = remote.directory(repo)
        packs = [
            i for i, entry in enumerate(log) if entry == ("synced", directory / "objects" / "pack")
        ]
        assert packs and packs[0] < root_move
        moved = max(
            i
            for i, (kind, value) in enumerate(log)
            if kind == "git" and value == (directory, "update-ref")
        )
        for refs, _, _ in os.walk(directory / "refs"):
            synced = [i for i, entry in enumerate(log) if entry == ("synced", Path(refs))]
            assert any(moved < i < gone for i in synced), refs
    assert log.index(("synced", remote.root), gone) > gone


def test_many_pushes_keep_few_packs_at_the_remote(
    git: Git, store: RepoSet, remote: RemoteSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hivewise_git.repos, "PACK_LIMIT", 3)
    assert _receive(remote, store, _push_of(store, None))
    platform = remote.directory(PLATFORM)
    most = 0
    for n in range(8):
        _commit(
            store, 3 + n, {f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5F{n:02d}.md": f"pack {n}\n"}
        )
        assert _receive(remote, store, _push_of(store, remote.tip("")))
        packs = len(list((platform / "objects" / "pack").glob("pack-*.pack")))
        most = max(most, packs)
        assert packs <= 4
        _fsck(git, platform)
    assert most >= 3  # control: the limit was reached, so a repack ran
    assert remote.tip(PLATFORM) == store.tip(PLATFORM)

    monkeypatch.setattr(hivewise_git.repos, "PACK_LIMIT", 0)  # every entry repacks
    crashing = CrashingGit(remote.git.home, GitError("repack", 1), _crash_on("repack", 1))
    _commit(store, 20, {ITEM: "platform claim, edited\n"})
    assert (
        _receive(RemoteSet(remote.root, crashing), store, _push_of(store, remote.tip(""))) is True
    )
    assert crashing.counts["repack"] >= 1  # control: the repack ran and failed
    assert _tips(remote) == _local_tips(store)
    _whole(git, remote.root)


def test_the_check_stands_until_a_push_changes_it(
    store: RepoSet, remote: RemoteSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CHECK1 != CHECK2 and re.fullmatch("[0-9a-f]{64}", CHECK2)
    assert _receive(remote, store, _push_of(store, None))
    assert remote.check() == CHECK1
    recorded: list[tuple[object, object]] = []
    real = hivewise_git.remote.hmac.compare_digest

    def compare(a: Any, b: Any) -> bool:
        recorded.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hivewise_git.remote.hmac, "compare_digest", compare)
    _commit(store, 3, {ITEM: "platform claim, edited\n"})
    assert _receive(remote, store, _push_of(store, remote.tip(""), check=CHECK2))
    assert remote.check() == CHECK2
    _sixty_four(recorded)  # the CHECK2 push's P9
    assert same_check(CHECK1, CHECK1)
    _sixty_four(recorded)
    assert not same_check(CHECK1, CHECK2)
    _sixty_four(recorded)
    monkeypatch.undo()

    for name, good, long in ((CHECK, CHECK2, CHECK2 + "0"), (ID, ID1, ID1 + "0")):
        path = remote.root / name
        read = remote.check if name == CHECK else remote.identity
        assert read() == good  # control
        assert len(f"{long}\n") in (66, 34)
        elsewhere = remote.root.parent / f"{name}-elsewhere"
        elsewhere.write_bytes(f"{good}\n".encode())  # what a followed link would read
        for planted in (b"not a value at all\n", None, f"{long}\n".encode()):
            os.unlink(path)
            if planted is None:
                path.symlink_to(elsewhere)  # a link
            else:
                path.write_bytes(planted)  # other bytes; one byte too many
            with pytest.raises(StoreError) as caught:
                read()
            assert str(caught.value) == REMOTE_DAMAGED
            os.unlink(path)
            path.write_bytes(f"{good}\n".encode())
        assert read() == good


def _sixty_four(recorded: list[tuple[object, object]]) -> None:
    assert len(recorded) == 1
    assert all(isinstance(value, bytes) and len(value) == 64 for value in recorded[0])
    recorded.clear()


def test_an_unsettled_journal_names_the_identity(tmp_path: Path, git: Git, store: RepoSet) -> None:
    home = tmp_path / "remote-home"
    root = _directory(tmp_path / "remote")
    first: list[str] = []

    def at_first(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        if first:
            return False
        first.append(args[0])
        return True

    with pytest.raises(_Crash):
        _receive(
            RemoteSet(root, CrashingGit(home, _Crash(), at_first)), store, _push_of(store, None)
        )
    assert first == ["init"]  # control: P4's first call, after P3
    assert (root / PUSH).is_file()
    assert not os.path.lexists(root / ID)
    other = RemoteSet(root, Git(home))
    assert other.identity() == ID1
    assert _settle(root, home) is True  # undone
    assert other.identity() is None
    assert not os.path.lexists(root / PUSH)
    neither = _directory(tmp_path / "neither")
    assert RemoteSet(neither, Git(home)).identity() is None  # control


def test_a_push_names_the_tips_its_root_pins(store: RepoSet, remote: RemoteSet) -> None:
    older = store.tip(PLATFORM)
    _commit(store, 3, {ITEM: "platform claim, edited\n"})
    assert older is not None and older != store.tip(PLATFORM)  # control: an older commit
    push = _push_of(store, None)
    stale = replace(push, tips={**push.tips, PLATFORM: older})
    with pytest.raises(StoreError) as caught:
        _receive(remote, store, stale)
    assert str(caught.value) == DAMAGED
    assert sorted(os.listdir(remote.root)) == [LOCK]
    assert _receive(remote, store, push)  # control: the push its root pins lands


# --- the journal and the test stub ---------------------------------------------------------------


def test_a_journal_that_does_not_parse_is_damage(
    tmp_path: Path, store: RepoSet, remote: RemoteSet
) -> None:
    good = {
        "root": "1" * 40,
        "base": None,
        "check": CHECK1,
        "id": ID1,
        "repos": {"": {"old": None, "new": "1" * 40, "made": True, "rewrite": False}},
    }
    entry: dict[str, object] = {"old": None, "new": "1" * 40, "made": True, "rewrite": False}
    wrong: list[dict[str, object]] = [
        {key: value for key, value in good.items() if key != "check"},
        {**good, "extra": 1},
        {**good, "id": "a1" * 15},
        {**good, "check": CHECK1[:-1]},
        {**good, "base": "main"},
        {**good, "repos": {"": entry, "records": entry}},
        {**good, "repos": {"": {**entry, "new": None}}},
        {**good, "repos": {"": {**entry, "made": 1}}},
        {**good, "repos": {"": {key: value for key, value in entry.items() if key != "rewrite"}}},
        {**good, "repos": {PLATFORM: entry}},
        {**good, "root": "2" * 40},
    ]
    path = remote.root / PUSH
    path.write_bytes(json.dumps(good).encode())
    assert remote.identity() == ID1  # control: the good journal parses
    for journal in wrong:
        path.write_bytes(json.dumps(journal).encode())
        for read in (remote.identity, remote.settle):
            with pytest.raises(StoreError) as caught:
                read()
            assert str(caught.value) == REMOTE_DAMAGED
        assert path.is_file()
    path.write_bytes(b"{")
    with pytest.raises(StoreError) as caught:
        remote.settle()
    assert str(caught.value) == REMOTE_DAMAGED
    os.unlink(path)
    with remote.held():
        assert remote.settle() is False


def test_fast_stubs_the_syncs_and_git_fsync(
    git: Git, store: RepoSet, remote: RemoteSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "core.fsync=all" in hivewise_git.git.GIT_OPTIONS  # control
    _fast(monkeypatch)
    assert hivewise_git.repos.durable is _no_sync
    assert hivewise_git.store.durable is _no_sync  # ruling PF-10: store.py imports it by name
    assert "core.fsync=all" not in hivewise_git.git.GIT_OPTIONS
    assert "core.fsync=none" in hivewise_git.git.GIT_OPTIONS
    assert "core.fsync=none" in remote.git.upload_pack()
    assert _receive(remote, store, _push_of(store, None))
    assert _tips(remote) == _local_tips(store)
    monkeypatch.undo()
    assert "core.fsync=all" in hivewise_git.git.GIT_OPTIONS
