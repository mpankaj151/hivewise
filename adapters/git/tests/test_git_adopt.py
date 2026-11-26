"""A fetched tip lands as a batch: `RepoSet.commit(onto=...)` (Task 7).

A clone, a pull, a rewrite pull, a commit onto a fetched tip and a drop each go through the
batch journal, so a crash at any git call is whole after `recover()`, and the sync record the
caller hands in lands with the batch (ruling M5b2b-R15-1).
"""

import copy
import json
import os
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.git
import hivewise_git.repos
from hivewise_core.errors import StoreError
from hivewise_core.portable import layout
from hivewise_core.portable.layout import batch_name
from hivewise_core.testing.factories import T0
from hivewise_git.git import LOCAL_STAGED, REMOTE_STAGED, Git
from hivewise_git.repos import (
    DAMAGED,
    JOURNAL,
    LOCAL,
    MAIN,
    PACK_FILE,
    REMOTE_DAMAGED,
    STAGED,
    SYNC,
    Fetched,
    RepoSet,
)
from hivewise_git.testing import (
    CrashingGit,
    _bare,
    _bare_main_of,
    _commits,
    _Crash,
    _crash_on,
    _held,
    _journal,
    _objects,
    _refs,
    _root,
)

NAME1, NAME2, NAME3 = (batch_name(i, "0000abcd") for i in (1, 2, 3))
N1, N2, N3, N4 = (batch_name(i, "0000abcd") for i in (11, 12, 13, 14))
KEY = "records/keys/k1.json"
PLATFORM = "scopes/team/platform"
FINANCE = "scopes/team/finance"
EXTRA = "scopes/team/extra"
ITEM = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"  # test_git_remote.py's, repeated
FINANCE_ITEM = f"{FINANCE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB1.md"
OTHER = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md"  # test_git_rewrite.py's
OURS = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FB2.md"
THEIRS = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FB3.md"
DOOMED = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FB4.md"
LOCAL_FINANCE = f"{FINANCE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB5.md"
EXTRA_ITEM = f"{EXTRA}/items/01ARZ3NDEKTSV4RRFFQ69G5FB6.md"
MARK = "FORGOTTEN zebrafish claim"
TEXT = {
    ITEM: "platform claim\n",
    KEY: '{"key": 1}\n',
    FINANCE_ITEM: "finance claim\n",
    OTHER: "other claim\n",
    OURS: "our claim\n",
    THEIRS: "their claim\n",
    DOOMED: f"{MARK}\n",
    LOCAL_FINANCE: "local finance claim\n",
    EXTRA_ITEM: "extra claim\n",
}


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


def _source(top: Path, git: Git) -> RepoSet:
    """A store at `top / "a"` of three batches: ITEM and KEY; FINANCE_ITEM; OTHER."""
    source = RepoSet(_root(top, "a"), git)
    assert source.commit(NAME1, {ITEM: TEXT[ITEM], KEY: TEXT[KEY]}, [], at=T0)
    assert source.commit(NAME2, {FINANCE_ITEM: TEXT[FINANCE_ITEM]}, [], at=T0)
    assert source.commit(NAME3, {OTHER: TEXT[OTHER]}, [], at=T0)
    return source


@pytest.fixture
def source(tmp_path: Path, git: Git) -> RepoSet:
    return _source(tmp_path, git)


def _rec(source: RepoSet) -> dict[str, object]:
    """REC: a sync record naming the source's root tip as its base."""
    return {
        "base": source.tip(""),
        "check": None,
        "remote": "a1" * 16,
        "blocked": None,
        "last": "ok",
    }


class RecordingGit(Git):
    def __init__(self, home: Path) -> None:
        super().__init__(home)
        self.calls: list[tuple[Path, tuple[str, ...]]] = []

    def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
        self.calls.append((repo, args))
        return super().run(repo, *args, **kwargs)


def _name(repos: RepoSet, directory: Path) -> str:
    return "" if directory == repos.root else directory.relative_to(repos.root).as_posix()


def _tips(repos: RepoSet) -> dict[str, str | None]:
    """Every repository of the set by name, each with its `main`."""
    names = [_name(repos, directory) for directory in repos.repositories()]
    return {name: repos.tip(name) for name in names}


def _pins_true(repos: RepoSet) -> None:
    assert repos.pins() == {name: tip for name, tip in _tips(repos).items() if name}


def _mirror(git: Git, source: RepoSet, remote_root: Path) -> dict[str, Fetched]:
    """Each repository of `source` fetched into a bare one under `remote_root` (`root`, or the
    scope's own path), then its `main` set to the source's tip by one `update-ref --stdin`."""
    fetched: dict[str, Fetched] = {}
    for directory in source.repositories():
        repo = _name(source, directory)
        tip = source.tip(repo)
        assert tip is not None
        bare = remote_root / "root" if repo == "" else remote_root / repo
        if not (bare / "HEAD").is_file():
            _bare(git, bare)
        if _bare_main_of(bare) != tip:
            git.fetch(bare, directory, f"+refs/heads/main:{REMOTE_STAGED}{tip}", bare=True)
            script = (
                f"start\noption no-deref\nupdate {MAIN} {tip}\n"
                f"delete {REMOTE_STAGED}{tip}\nprepare\ncommit\n"
            )
            git.run(bare, "update-ref", "--stdin", stdin=script.encode(), bare=True)
        fetched[repo] = Fetched(bare, tip)
    return fetched


def _only(onto: Mapping[str, Fetched], *repos: str) -> dict[str, Fetched]:
    return {repo: onto[repo] for repo in repos}


def _clone(tmp_path: Path, name: str, git: Git | None = None) -> RepoSet:
    """A store holding only `local/` (0700)."""
    return RepoSet(_root(tmp_path, name), git or Git(tmp_path / "home"))


def _cloned(tmp_path: Path, name: str, git: Git, onto: Mapping[str, Fetched]) -> RepoSet:
    clone = _clone(tmp_path, name, git)
    assert clone.commit(N1, {}, (), at=T0, onto=onto) is True
    return clone


def _parents(git: Git, repo: Path, commit: str | None) -> list[str]:
    assert commit is not None
    line = git.run(repo, "rev-list", "--parents", "-n", "1", commit).stdout.decode().split()
    return line[1:]


def _packs(repo: Path) -> list[str]:
    pack = repo / ".git" / "objects" / "pack"
    return sorted(n for n in os.listdir(pack) if PACK_FILE.fullmatch(n) and n.endswith(".pack"))


def _fsck(git: Git, repo: Path) -> int:
    return git.run(repo, "fsck", "--strict", ok=range(0, 129)).returncode


def _staged_anywhere(repos: RepoSet, git: Git) -> bool:
    return any(STAGED in _refs(git, directory) for directory in repos.repositories())


def _batch(i: int) -> str:
    return batch_name(i, "0000abcd")


# --- the clone and the pull --------------------------------------------------------------------


def test_a_clone_is_a_batch(tmp_path: Path, git: Git, source: RepoSet) -> None:
    onto = _mirror(git, source, tmp_path / "remote")
    clone = _clone(tmp_path, "b", git)
    assert clone.commit(N1, {}, (), at=T0, onto=onto) is True
    assert clone.read() == source.read()
    assert _tips(clone) == _tips(source)
    assert set(_tips(clone)) == {"", FINANCE, PLATFORM}  # control: three repositories
    assert clone.pins() == source.pins()
    _pins_true(clone)
    for directory in clone.repositories():
        clone._check_git(directory)
        dot = directory / ".git"
        for entry in ("FETCH_HEAD", "index", "logs", "refs/remotes"):
            assert not (dot / entry).exists(), (directory, entry)
        assert _refs(git, directory) == [MAIN]
    assert not (clone.root / JOURNAL).exists()
    assert clone.generation() == 1
    # the same call again lands nothing and fetches nothing
    recording = RecordingGit(git.home)
    again = RepoSet(clone.root, recording)
    assert again.commit(N2, {}, (), at=T0, onto=onto) is False
    assert recording.calls  # control: it read the tips
    assert not any(args[0] == "fetch" for _, args in recording.calls)
    assert again.generation() == 1
    assert not (clone.root / JOURNAL).exists()


def test_a_pull_moves_only_what_changed(tmp_path: Path, git: Git, source: RepoSet) -> None:
    remote = tmp_path / "remote"
    clone = _cloned(tmp_path, "b", git, _mirror(git, source, remote))
    platform = _commits(git, clone.root / PLATFORM)
    assert source.commit(_batch(4), {FINANCE_ITEM: "finance two\n"}, [], at=T0)
    onto = _mirror(git, source, remote)
    recording = RecordingGit(git.home)
    pulled = RepoSet(clone.root, recording)
    assert pulled.commit(N2, {}, (), at=T0, onto=_only(onto, "", FINANCE)) is True
    fetches = [(repo, args) for repo, args in recording.calls if args[0] == "fetch"]
    assert sorted(repo for repo, _ in fetches) == sorted([clone.root, clone.root / FINANCE])
    assert all(args[-1] == LOCAL_STAGED for _, args in fetches)
    assert _commits(git, clone.root / PLATFORM) == platform
    assert clone.read() == source.read()
    assert _tips(clone) == _tips(source)
    _pins_true(clone)
    assert clone.generation() == 2


def test_no_fetch_names_main(tmp_path: Path, source: RepoSet) -> None:
    git = RecordingGit(tmp_path / "home")
    remote = tmp_path / "remote"
    clone = _cloned(tmp_path, "b", git, _mirror(Git(git.home), source, remote))
    assert source.commit(_batch(4), {FINANCE_ITEM: "finance two\n"}, [], at=T0)
    onto = _mirror(Git(git.home), source, remote)
    assert clone.commit(N2, {}, (), at=T0, onto=_only(onto, "", FINANCE)) is True
    fetches = [args for _, args in git.calls if args[0] == "fetch"]
    assert len(fetches) == 5  # control: three in the clone, two in the pull
    assert all(args[-1] == LOCAL_STAGED for args in fetches)
    named = [arg for args in fetches for arg in args if arg.endswith(f":{MAIN}")]
    assert named == []
    assert not any("--update-head-ok" in args for args in fetches)


def test_a_fetched_tip_that_is_not_the_pin_is_refused(
    tmp_path: Path, git: Git, source: RepoSet
) -> None:
    remote = tmp_path / "remote"
    clone = _cloned(tmp_path, "b", git, _mirror(git, source, remote))
    assert source.commit(_batch(4), {FINANCE_ITEM: "finance two\n"}, [], at=T0)
    older = source.tip("")
    assert source.commit(_batch(5), {FINANCE_ITEM: "finance three\n"}, [], at=T0)
    onto = _mirror(git, source, remote)
    assert older is not None and older != onto[""].tip and older != clone.tip("")
    before = (
        clone.read(),
        _tips(clone),
        {directory: _objects(git, directory) for directory in clone.repositories()},
    )
    wrong = {"": Fetched(onto[""].source, older), FINANCE: onto[FINANCE]}
    with pytest.raises(StoreError) as caught:
        clone.commit(N2, {}, (), at=T0, onto=wrong)
    assert str(caught.value) == REMOTE_DAMAGED
    after = (
        clone.read(),
        _tips(clone),
        {directory: _objects(git, directory) for directory in clone.repositories()},
    )
    assert after == before
    assert not (clone.root / JOURNAL).exists()
    assert not _staged_anywhere(clone, git)
    # control: the same remote with the right tip lands
    assert clone.commit(N2, {}, (), at=T0, onto=_only(onto, "", FINANCE)) is True
    assert clone.read() == source.read()


def test_a_pulled_rewrite_prunes_the_clone(tmp_path: Path, git: Git, source: RepoSet) -> None:
    remote = tmp_path / "remote"
    assert source.commit(_batch(4), {DOOMED: TEXT[DOOMED]}, [], at=T0)
    clone = _cloned(tmp_path, "b", git, _mirror(git, source, remote))
    held = _held(clone.root, git, MARK)
    assert held  # control: the clone holds the text
    assert source.commit(_batch(5), {}, [DOOMED], at=T0)  # a rewrite
    onto = _mirror(git, source, remote)
    assert clone.commit(N2, {}, (), at=T0, rewrite=True, onto=_only(onto, "", PLATFORM))
    held = _held(clone.root, git, MARK)
    assert not held
    assert len(_commits(git, clone.root)) == 1
    assert len(_commits(git, clone.root / PLATFORM)) == 1
    assert clone.read() == source.read()
    _pins_true(clone)


# --- a commit onto a fetched tip ---------------------------------------------------------------


def test_a_commit_onto_a_fetched_tip_carries_ours(
    tmp_path: Path, git: Git, source: RepoSet
) -> None:
    remote = tmp_path / "remote"
    clone = _cloned(tmp_path, "b", git, _mirror(git, source, remote))
    assert clone.commit(N2, {OURS: TEXT[OURS]}, [], at=T0)
    assert source.commit(_batch(4), {THEIRS: TEXT[THEIRS]}, [ITEM], at=T0)
    onto = _mirror(git, source, remote)
    assert clone.commit(N3, {OURS: TEXT[OURS]}, (), at=T0, onto=_only(onto, "", PLATFORM))
    assert clone.read() == {**source.read(), OURS: TEXT[OURS]}
    assert (clone.root / THEIRS).is_file()
    assert not (clone.root / ITEM).exists()
    assert _parents(git, clone.root / PLATFORM, clone.tip(PLATFORM)) == [source.tip(PLATFORM)]
    assert _parents(git, clone.root, clone.tip("")) == [source.tip("")]
    _pins_true(clone)
    # a scope only the clone moved stays linked at its own tip
    second = _cloned(tmp_path, "c", git, onto)
    assert second.commit(N2, {LOCAL_FINANCE: TEXT[LOCAL_FINANCE]}, [], at=T0)
    f1 = second.tip(FINANCE)
    assert f1 is not None and f1 != source.tip(FINANCE)
    assert source.commit(_batch(5), {OURS: "their other claim\n"}, [], at=T0)
    onto = _mirror(git, source, remote)
    assert second.commit(N3, {}, (), at=T0, onto=_only(onto, "", PLATFORM)) is True
    _pins_true(second)
    assert second.pins()[FINANCE] == f1
    assert second.tip(PLATFORM) == source.tip(PLATFORM)
    assert _parents(git, second.root, second.tip("")) == [source.tip("")]


def test_a_rewrite_onto_a_fetched_tip_roots_only_what_it_writes(
    tmp_path: Path, git: Git, source: RepoSet
) -> None:
    remote = tmp_path / "remote"
    clone = _cloned(tmp_path, "b", git, _mirror(git, source, remote))
    assert clone.commit(N2, {OURS: TEXT[OURS]}, [], at=T0)
    assert source.commit(_batch(4), {THEIRS: TEXT[THEIRS]}, [ITEM], at=T0)
    assert source.commit(_batch(5), {FINANCE_ITEM: "finance two\n"}, [], at=T0)
    onto = _mirror(git, source, remote)
    assert clone.tip(FINANCE) != source.tip(FINANCE)  # control: finance is fetched
    assert clone.commit(N3, {OURS: TEXT[OURS]}, (), at=T0, rewrite=True, onto=onto)
    assert _parents(git, clone.root / PLATFORM, clone.tip(PLATFORM)) == []
    assert _parents(git, clone.root, clone.tip("")) == []
    assert clone.tip(FINANCE) == source.tip(FINANCE)
    assert _commits(git, clone.root / FINANCE) == _commits(git, source.root / FINANCE)
    assert len(_commits(git, clone.root / FINANCE)) == 2
    assert clone.read() == {**source.read(), OURS: TEXT[OURS]}
    _pins_true(clone)


# --- a drop ------------------------------------------------------------------------------------


def test_a_dropped_repository_goes_with_its_files(
    tmp_path: Path, git: Git, source: RepoSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote"
    onto = _mirror(git, source, remote)
    clone = _cloned(tmp_path, "b", git, onto)
    assert clone.commit(N2, {EXTRA_ITEM: TEXT[EXTRA_ITEM]}, [], at=T0)
    assert (clone.root / EXTRA / ".git").is_dir()  # control
    before = (clone.read(), _tips(clone))
    refused: list[Callable[[], object]] = [
        lambda: clone.commit(N4, {}, (), at=T0, drop=[EXTRA]),
        lambda: clone.commit(N4, {}, (), at=T0, onto=onto, drop=[""]),
        lambda: clone.commit(N4, {}, (), at=T0, onto=onto, drop=[PLATFORM]),
        lambda: clone.commit(N4, {EXTRA_ITEM: "x\n"}, (), at=T0, onto=onto, drop=[EXTRA]),
        lambda: clone.commit(N4, {}, [EXTRA_ITEM], at=T0, onto=onto, drop=[EXTRA]),
    ]
    for action in refused:
        with pytest.raises(ValueError):
            action()
        assert (clone.read(), _tips(clone)) == before
        assert not (clone.root / JOURNAL).exists()
    assert clone.commit(N4, {}, (), at=T0, rewrite=True, onto=onto, drop=[EXTRA]) is True
    assert not (clone.root / EXTRA).exists()
    assert (clone.root / FINANCE).is_dir()
    assert clone.read() == source.read()
    assert clone.pins() == source.pins()
    _pins_true(clone)
    listed = git.run(clone.root, "ls-tree", "-r", "--name-only", MAIN).stdout.decode().split()
    assert EXTRA not in listed
    assert not (clone.root / JOURNAL).exists()
    # a dropped repository whose .git a killed roll-forward already removed is not damage
    clone = _cloned(tmp_path, "c", git, onto)
    assert clone.commit(N2, {EXTRA_ITEM: TEXT[EXTRA_ITEM]}, [], at=T0)
    real_rmtree = shutil.rmtree

    def killed_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        real_rmtree(path, *args, **kwargs)
        raise _Crash

    with monkeypatch.context() as patched:
        patched.setattr(shutil, "rmtree", killed_rmtree)
        with pytest.raises(_Crash):
            clone.commit(N4, {}, (), at=T0, onto=onto, drop=[EXTRA])
    assert _journal(clone.root)["phase"] == "moving"
    assert not (clone.root / EXTRA / ".git").exists()
    left = clone.root / EXTRA / "items" / "01ARZ3NDEKTSV4RRFFQ69G5FB7.md"
    left.parent.mkdir(parents=True, exist_ok=True)
    left.write_text("left over\n")
    (clone.root / EXTRA / "empty").mkdir()
    assert RepoSet(clone.root, git).recover() is True
    fresh = RepoSet(clone.root, git)
    assert not (clone.root / EXTRA).exists()
    assert fresh.read() == source.read()
    _pins_true(fresh)
    assert not (clone.root / JOURNAL).exists()


def test_a_moving_entry_with_no_new_and_no_drop_is_damage(
    tmp_path: Path, git: Git, source: RepoSet
) -> None:  # ruling PF-4
    onto = _mirror(git, source, tmp_path / "remote")
    clone = _cloned(tmp_path, "b", git, onto)
    assert clone.commit(N2, {EXTRA_ITEM: TEXT[EXTRA_ITEM]}, [], at=T0)
    before = (clone.read(), _tips(clone))
    entry = {"old": clone.tip(EXTRA), "new": None, "made": False}
    for drop in ({}, {"drop": False}):
        journal = {
            "phase": "moving",
            "batch": N3,
            "repos": {EXTRA: {**entry, **drop}},
            "rewrite": False,
            "sync": None,
        }
        clone._write_journal(journal)
        with pytest.raises(StoreError) as caught:
            RepoSet(clone.root, git).recover()
        assert str(caught.value) == DAMAGED
        assert (clone.root / EXTRA / ".git").is_dir()
        (clone.root / JOURNAL).unlink()
        assert (clone.read(), _tips(clone)) == before
    # control: the same entry marked as a drop is one
    clone._write_journal(
        {
            "phase": "moving",
            "batch": N3,
            "repos": {EXTRA: {**entry, "drop": True}},
            "rewrite": False,
            "sync": None,
        }
    )
    assert RepoSet(clone.root, git).recover() is True
    assert not (clone.root / EXTRA).exists()


# --- what a remote holds is untrusted (ruling T7-1) ------------------------------------------

PLANTED = "01ARZ3NDEKTSV4RRFFQ69G5FB8.md"
FINE = "01ARZ3NDEKTSV4RRFFQ69G5FB9.md"
CAP = 4096  # layout.MAX_FILE_BYTES in these tests (a .git config must still fit)
BAD_DATA = {
    "not-utf8": b"\xff\xfe PLANTED claim\n",
    "oversize": b"PLANTED " + b"x" * (CAP - 7),
    "refused": b"REFUSED PLANTED claim\n",
}


def _plant(git: Git, bare: Path, parent: str, name: str, data: bytes) -> str:
    """With plain git in the bare repository: a commit on `main` from `parent` adding
    `items/<name>` holding `data`; the new tip."""
    message = b"planted\n"
    stream = (
        b"commit refs/heads/main\nmark :1\n"
        b"committer Hivewise <store@hivewise.invalid> 0 +0000\n"
        + b"data %d\n" % len(message)
        + message
        + f"from {parent}\nM 100644 inline items/{name}\n".encode()
        + b"data %d\n" % len(data)
        + data
        + b"\ndone\n"
    )
    git.run(bare, "fast-import", "--quiet", "--done", "--force", stdin=stream, bare=True)
    tip = _bare_main_of(bare)
    assert tip is not None and tip != parent
    return tip


@pytest.mark.parametrize("kind", sorted(BAD_DATA))
def test_a_fetched_file_the_store_cannot_hold_is_refused(
    tmp_path: Path, git: Git, source: RepoSet, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(layout, "MAX_FILE_BYTES", CAP)
    checked: list[dict[str, str]] = []

    def file_check(files: Mapping[str, str]) -> None:
        checked.append(dict(files))
        if any("REFUSED" in text for text in files.values()):
            raise ValueError("not a record file")

    onto = _mirror(git, source, tmp_path / "remote")
    root = _root(tmp_path, "b")
    clone = RepoSet(root, git, file_check=file_check)
    assert clone.commit(N1, {}, (), at=T0, onto=onto) is True
    cloned = list(checked)
    bare, parent = onto[PLATFORM].source, onto[PLATFORM].tip
    data = BAD_DATA[kind]
    assert len(data) > CAP if kind == "oversize" else len(data) <= CAP
    planted = _plant(git, bare, parent, PLANTED, data)
    before = (clone.read(), _tips(clone))
    with pytest.raises(StoreError) as caught:
        clone.commit(N2, {}, (), at=T0, onto={PLATFORM: Fetched(bare, planted)})
    assert str(caught.value) == REMOTE_DAMAGED
    quoted = "PLANTED" in str(caught.value)
    assert not quoted
    assert not (root / JOURNAL).exists()
    assert not _staged_anywhere(clone, git)
    assert (clone.read(), _tips(clone)) == before
    held = any(b"PLANTED" in _objects(git, directory) for directory in clone.repositories())
    assert not held  # the fetched objects were pruned
    assert RepoSet(root, git).recover() is False
    fresh = RepoSet(root, git, file_check=file_check)
    assert fresh.read() == before[0]
    assert _tips(fresh) == before[1]
    _pins_true(fresh)
    # control: a file the store can hold, at the cap, lands from the same remote, and only
    # the file the tip brings is checked
    fine = b"fine claim " + b"y" * (CAP - 12) + b"\n"
    assert len(fine) == CAP
    tip = _plant(git, bare, parent, FINE, fine)
    assert fresh.commit(N3, {}, (), at=T0, onto={PLATFORM: Fetched(bare, tip)}) is True
    assert checked[-1] == {f"{PLATFORM}/items/{FINE}": fine.decode()}
    assert {path for files in cloned for path in files} == set(source.read())  # every file
    assert fresh.read() == {**before[0], f"{PLATFORM}/items/{FINE}": fine.decode()}
    _pins_true(fresh)


# --- compaction --------------------------------------------------------------------------------


def test_many_pulls_keep_few_packs_in_the_clone(
    tmp_path: Path, git: Git, source: RepoSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hivewise_git.repos, "PACK_LIMIT", 3)
    remote = tmp_path / "remote"
    clone = _cloned(tmp_path, "b", git, _mirror(git, source, remote))
    for i in range(8):
        path = f"{PLATFORM}/items/{i:026d}.md"
        assert source.commit(_batch(30 + i), {path: f"claim {i}\n"}, [], at=T0)
        onto = _mirror(git, source, remote)
        assert clone.commit(_batch(50 + i), {}, (), at=T0, onto=_only(onto, "", PLATFORM))
        for directory in (clone.root, clone.root / PLATFORM):
            assert len(_packs(directory)) <= 3, (i, directory)
            assert _fsck(git, directory) == 0
    assert clone.read() == source.read()
    _pins_true(clone)


# --- a crash at any call -----------------------------------------------------------------------

Scenario = tuple[Path, Callable[[RepoSet], bool]]


def _scenario(tmp_path: Path, git: Git, kind: str) -> Scenario:
    """A template store (never committed in again) and the commit to run on a copy of it."""
    top = tmp_path / kind
    top.mkdir()
    source = _source(top, git)
    remote = top / "remote"
    if kind == "clone":
        onto = _mirror(git, source, remote)
        return _root(top, "t"), lambda repos: repos.commit(N1, {}, (), at=T0, onto=onto)
    if kind == "rewrite-pull":
        assert source.commit(_batch(4), {DOOMED: TEXT[DOOMED]}, [], at=T0)
    template = _cloned(top, "t", git, _mirror(git, source, remote))
    if kind == "pull":
        assert source.commit(_batch(5), {FINANCE_ITEM: "finance two\n"}, [], at=T0)
        onto = _only(_mirror(git, source, remote), "", FINANCE)
        return template.root, lambda repos: repos.commit(N2, {}, (), at=T0, onto=onto)
    if kind == "rewrite-pull":
        assert source.commit(_batch(5), {}, [DOOMED], at=T0)
        onto = _only(_mirror(git, source, remote), "", PLATFORM)
        return template.root, lambda repos: repos.commit(N2, {}, (), at=T0, rewrite=True, onto=onto)
    if kind == "onto":
        assert template.commit(N2, {OURS: TEXT[OURS]}, [], at=T0)
        assert source.commit(_batch(5), {THEIRS: TEXT[THEIRS]}, [ITEM], at=T0)
        onto = _only(_mirror(git, source, remote), "", PLATFORM)
        return template.root, lambda repos: repos.commit(
            N3, {OURS: TEXT[OURS]}, (), at=T0, onto=onto
        )
    assert kind == "drop"
    assert template.commit(N2, {EXTRA_ITEM: TEXT[EXTRA_ITEM]}, [], at=T0)
    onto = _mirror(git, source, remote)
    return template.root, lambda repos: repos.commit(
        N4, {}, (), at=T0, rewrite=True, onto=onto, drop=[EXTRA]
    )


def _state(root: Path, git: Git) -> tuple[dict[str, str], dict[str, str | None]]:
    repos = RepoSet(root, git)
    return repos.read(), _tips(repos)


def _whole(root: Path, git: Git) -> None:
    """After a recovery: the pins true, no staging ref, every .git passes, no journal."""
    repos = RepoSet(root, git)
    assert repos.pins() == {name: tip for name, tip in _tips(repos).items() if name}
    for directory in repos.repositories():
        assert STAGED not in _refs(git, directory), directory
        repos._check_git(directory)
    assert not (root / JOURNAL).exists()


@pytest.mark.parametrize("kind", ["clone", "pull", "rewrite-pull", "onto", "drop"])
def test_a_crash_at_any_call_of_an_adoption_is_whole(tmp_path: Path, git: Git, kind: str) -> None:
    template, commit = _scenario(tmp_path, git, kind)
    before = _state(template, git)
    recorded = tmp_path / "recorded"
    shutil.copytree(template, recorded, symlinks=True)
    recording = RecordingGit(git.home)
    assert commit(RepoSet(recorded, recording)) is True
    after = _state(recorded, git)
    assert after != before  # control
    calls = recording.calls
    assert len(calls) > 5  # control
    outcomes: set[bool] = set()
    for i in range(len(calls)):
        cmd = calls[i][1][0]
        k = sum(1 for _, args in calls[: i + 1] if args[0] == cmd)
        for after_call in (False, True):
            root = tmp_path / f"kb-{i}-{after_call}"
            shutil.copytree(template, root, symlinks=True)
            crashing = CrashingGit(git.home, _Crash(), _crash_on(cmd, k), after=after_call)
            with pytest.raises(_Crash):
                commit(RepoSet(root, crashing))
            RepoSet(root, Git(git.home)).recover()
            state = _state(root, git)
            assert state in (before, after), (i, after_call, cmd)
            if kind == "clone" and state == before:
                assert os.listdir(root) == [LOCAL], (i, after_call)
            _whole(root, git)
            outcomes.add(state == after)
            shutil.rmtree(root)
    assert outcomes == {True, False}


# --- durability --------------------------------------------------------------------------------


def test_an_adoption_is_synced_before_its_journal_goes(
    tmp_path: Path, git: Git, source: RepoSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    onto = _mirror(git, source, tmp_path / "remote")
    events: list[tuple[str, object, object]] = []
    real_durable = hivewise_git.repos.durable

    def recording_durable(target: int | Path, *, follow: bool = False) -> None:
        inode = os.fstat(target).st_ino if isinstance(target, int) else os.lstat(target).st_ino
        events.append(("sync", inode, None))
        real_durable(target, follow=follow)

    real_unlink = os.unlink

    def recording_unlink(path: Any, *, dir_fd: int | None = None) -> None:
        events.append(("unlink", str(path), None))
        real_unlink(path, dir_fd=dir_fd)

    real_replace = os.replace

    def recording_replace(src: Any, dst: Any, **kwargs: Any) -> None:
        real_replace(src, dst, **kwargs)
        events.append(("replace", str(dst), None))

    class Recording(Git):
        def run(self, repo: Path, *args: str, **kwargs: Any) -> Any:
            events.append(("git", args[0], repo))
            return super().run(repo, *args, **kwargs)

    root = _root(tmp_path, "b")
    clone = RepoSet(root, Recording(git.home))
    real_journal = clone._write_journal

    def journal(value: Any) -> None:
        events.append(("journal", value["phase"], None))
        real_journal(value)

    monkeypatch.setattr(clone, "_write_journal", journal)
    monkeypatch.setattr(hivewise_git.repos, "durable", recording_durable)
    monkeypatch.setattr(os, "unlink", recording_unlink)
    monkeypatch.setattr(os, "replace", recording_replace)
    rec = _rec(source)
    assert clone.commit(N1, {}, (), at=T0, onto=onto, sync_record=rec) is True
    monkeypatch.undo()

    def sync(path: Path) -> tuple[str, object, object]:
        return ("sync", os.lstat(path).st_ino, None)

    s = events.index(("journal", "staging", None))
    m = events.index(("journal", "moving", None))
    j = events.index(("unlink", str(root / JOURNAL), None))
    first_init = next(i for i, event in enumerate(events) if event[:2] == ("git", "init"))
    assert s < first_init < m < j
    assert sync(root / LOCAL) in events[s:first_init]
    directories = [root, root / FINANCE, root / PLATFORM]
    for directory in directories:
        init = events.index(("git", "init", directory))
        fetch = events.index(("git", "fetch", directory))
        assert init < fetch
        for path in (directory / ".git" / "HEAD", directory / ".git" / "config"):
            assert sync(path) in events[init:fetch], path
        for path in (directory / ".git", directory):
            assert sync(path) in events[init:fetch], path
        assert sync(directory / ".git" / "objects" / "pack") in events[fetch:m], directory
    for path in (root / "scopes", root / "scopes" / "team"):
        assert sync(path) in events[:m], path
    tree: list[Path] = []
    for top in (root / "records", root / "scopes"):
        for walked, names, files in os.walk(top):
            names[:] = [name for name in names if name != ".git"]
            tree.append(Path(walked))
            tree += [Path(walked, name) for name in files]
    assert len(tree) > 8  # control
    made = {root / "scopes", root / "scopes" / "team", root / FINANCE, root / PLATFORM}
    for path in tree:
        assert sync(path) in events[:j], path
        if path not in made:  # written by the roll-forward, after the moving journal
            assert sync(path) in events[m:j], path
    r = events.index(("replace", str(root / SYNC), None))
    assert m < r < j
    assert sync(root / LOCAL) in events[r:j]


# --- the sync record (ruling M5b2b-R15-1) ------------------------------------------------------


def _stood(root: Path, git: Git, before: str | None) -> bool:
    """Whether the killed commit stood: a `moving` journal, or none and the root's tip moved."""
    if (root / JOURNAL).exists():
        return bool(_journal(root)["phase"] == "moving")
    return RepoSet(root, git).tip("") != before


def test_a_commit_carries_its_sync_record_through_recovery(
    tmp_path: Path, git: Git, source: RepoSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    onto = _mirror(git, source, tmp_path / "remote")
    rec = _rec(source)
    clone = _clone(tmp_path, "b", git)
    journals: list[dict[str, Any]] = []
    real_journal = clone._write_journal

    def journal(value: Any) -> None:
        journals.append(copy.deepcopy(dict(value)))
        real_journal(value)

    monkeypatch.setattr(clone, "_write_journal", journal)
    assert clone.commit(N1, {}, (), at=T0, onto=onto, sync_record=rec) is True
    assert json.loads((clone.root / SYNC).read_text()) == rec
    assert [value["phase"] for value in journals] == ["staging", "moving"]
    assert all(value["sync"] == rec for value in journals)
    assert ((clone.root / SYNC).stat().st_mode & 0o777) == 0o600
    # a crash at any call of the clone
    template = _root(tmp_path, "t")
    recorded = tmp_path / "recorded"
    shutil.copytree(template, recorded, symlinks=True)
    recording = RecordingGit(git.home)
    assert RepoSet(recorded, recording).commit(N1, {}, (), at=T0, onto=onto, sync_record=rec)
    calls = recording.calls
    outcomes: set[bool] = set()
    for i in range(len(calls)):
        cmd = calls[i][1][0]
        k = sum(1 for _, args in calls[: i + 1] if args[0] == cmd)
        for after in (False, True):
            root = tmp_path / f"kb-{i}-{after}"
            shutil.copytree(template, root, symlinks=True)
            crashing = CrashingGit(git.home, _Crash(), _crash_on(cmd, k), after=after)
            with pytest.raises(_Crash):
                RepoSet(root, crashing).commit(N1, {}, (), at=T0, onto=onto, sync_record=rec)
            stood = _stood(root, git, None)
            RepoSet(root, Git(git.home)).recover()
            if stood:
                assert json.loads((root / SYNC).read_text()) == rec, (i, after)
            else:
                assert not (root / SYNC).exists(), (i, after)
            outcomes.add(stood)
            shutil.rmtree(root)
    assert outcomes == {True, False}
    # a kill in the record's own write leaves the moving journal, and recovery writes it
    root = _root(tmp_path, "w")
    real_write = hivewise_git.repos.write_sync_record
    fired: list[bool] = []

    def killed_once(at: Path, record: Mapping[str, object]) -> None:
        if not fired:
            fired.append(True)
            raise _Crash
        real_write(at, record)

    with monkeypatch.context() as patched:
        patched.setattr(hivewise_git.repos, "write_sync_record", killed_once)
        with pytest.raises(_Crash):
            RepoSet(root, git).commit(N1, {}, (), at=T0, onto=onto, sync_record=rec)
        assert _journal(root)["phase"] == "moving"
        assert not (root / SYNC).exists()
        assert RepoSet(root, git).recover() is True
    assert json.loads((root / SYNC).read_text()) == rec
    assert fired == [True]
    # nothing to land: the record is still written, and the commit is False
    rec2 = {**rec, "last": "failed"}
    assert rec2 != rec
    assert RepoSet(root, git).commit(N2, {}, (), at=T0, onto=onto, sync_record=rec2) is False
    assert json.loads((root / SYNC).read_text()) == rec2
    assert not (root / JOURNAL).exists()
    # sync_record without onto
    with pytest.raises(ValueError):
        RepoSet(root, git).commit(N2, {KEY: "{}\n"}, (), at=T0, sync_record=rec)
    assert json.loads((root / SYNC).read_text()) == rec2


def test_a_journal_without_its_sync_key_still_recovers(tmp_path: Path, git: Git) -> None:
    def killed(name: str) -> Path:
        """A store whose second batch was killed after its moving journal."""
        root = _root(tmp_path, name)
        assert RepoSet(root, git).commit(NAME1, {ITEM: TEXT[ITEM]}, [], at=T0)
        crashing = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 1))
        with pytest.raises(_Crash):
            RepoSet(root, crashing).commit(NAME2, {KEY: TEXT[KEY]}, [], at=T0)
        assert _journal(root)["phase"] == "moving"
        return root

    # M5b-2a's four-key form, each entry without "drop"
    root = killed("old")
    journal = _journal(root)
    del journal["sync"]
    for entry in journal["repos"].values():
        entry.pop("drop", None)
    assert set(journal) == {"phase", "batch", "repos", "rewrite"}
    RepoSet(root, git)._write_journal(journal)
    assert RepoSet(root, git).recover() is True
    assert RepoSet(root, git).read() == {ITEM: TEXT[ITEM], KEY: TEXT[KEY]}
    assert not (root / SYNC).exists()
    assert not (root / JOURNAL).exists()
    # a "sync" that is not an object
    for n, value in enumerate(([], "ok", 1)):
        root = killed(f"bad-{n}")
        journal = _journal(root)
        journal["sync"] = value
        RepoSet(root, git)._write_journal(journal)
        with pytest.raises(StoreError) as caught:
            RepoSet(root, git).recover()
        assert str(caught.value) == DAMAGED
        assert not (root / SYNC).exists()
