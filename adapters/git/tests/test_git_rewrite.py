"""The rewrite (Task 5): a batch that removes something leaves one root commit, and nothing of
what it removed survives anywhere in git."""

import os
import random
import re
import shutil
import time
import zlib
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.repos
from hivewise_core.errors import StoreError
from hivewise_core.portable.layout import batch_name
from hivewise_core.testing.factories import T0
from hivewise_git.git import Git
from hivewise_git.repos import (
    DAMAGED,
    GENERATION,
    HEAD_TEXT,
    JOURNAL,
    LEFTOVER,
    MAIN,
    PACK_FILE,
    STAGED,
    TOP_LEFTOVER,
    RepoSet,
)
from hivewise_git.testing import (
    _FORGOTTEN,
    _HAND_LEFT,
    _LEFTOVERS,
    CrashingGit,
    Plant,
    _commits,
    _Crash,
    _crash_on,
    _head,
    _idx_less,
    _inflated,
    _journal,
    _main_of,
    _message,
    _objects,
    _plant_orphan,
    _refs,
    _root,
    _save_pack,
)

NAME1, NAME2, NAME3 = (batch_name(i, "0000abcd") for i in (1, 2, 3))
KEY = "records/keys/k1.json"
SCOPE = "scopes/team/platform"
CLAIM = f"{SCOPE}/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"
OTHER = f"{SCOPE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md"
FIRST = {KEY: "{}\n", CLAIM: _FORGOTTEN.decode(), OTHER: "other one\n"}
SECOND = {OTHER: "other two\n"}
AFTER = {KEY: "{}\n", OTHER: "other two\n"}  # the files once the claim is removed
IDENTITY = "Hivewise <store@hivewise.invalid>"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZEBRA = b"zebrafish"


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def repos(tmp_path: Path, git: Git) -> RepoSet:
    return RepoSet(_root(tmp_path), git)


def _two_batches(repos: RepoSet) -> Path:
    """Batch 1 writes KEY, CLAIM and OTHER; batch 2 rewrites OTHER. The scope's directory."""
    assert repos.commit(NAME1, FIRST, [], at=T0) is True
    assert repos.commit(NAME2, SECOND, [], at=T0) is True
    return repos.root / SCOPE


def _rewrite(repos: RepoSet) -> bool:
    """Batch 3: CLAIM removed, with the rewrite."""
    return repos.commit(NAME3, {}, [CLAIM], at=T0, rewrite=True)


def _one_root(git: Git, repo: Path) -> str:
    """The repository's `main`, asserted to be its only commit and to have no parent."""
    count = git.run(repo, "rev-list", "--count", MAIN).stdout.decode().strip()
    assert count == "1"
    parents = git.run(repo, "rev-list", "--parents", "-1", MAIN).stdout.decode().split()
    assert len(parents) == 1
    return parents[0]


def _identity(git: Git, repo: Path, commit: str) -> None:
    log = git.run(repo, "log", "-1", "--format=%an <%ae>%x00%cn <%ce>%x00%at", commit)
    author, committer, when = log.stdout.decode().strip().split("\x00")
    assert author == committer == IDENTITY
    assert int(when) == int(T0.timestamp())


def _in_git(repo: Path) -> bool:
    """Whether any file under the repository's `.git` holds the removed text's marker."""
    return any(ZEBRA in p.read_bytes() for p in (repo / ".git").rglob("*") if p.is_file())


def _only_what_gc_makes(repos: RepoSet, repo: Path) -> None:
    dot = repo / ".git"
    assert set(os.listdir(dot)) == {"HEAD", "config", "objects", "refs", "packed-refs"}
    info = dot / "objects" / "info"
    assert not info.exists() or os.listdir(info) == []
    assert all(PACK_FILE.fullmatch(name) for name in os.listdir(dot / "objects" / "pack"))
    assert repos._check_git(repo) is None


def _rewritten(git: Git, root: Path) -> None:
    """After a rewrite of the scope: one ref, one root commit, the files without CLAIM."""
    scope = root / SCOPE
    assert _refs(git, scope) == [MAIN]
    _one_root(git, scope)
    assert RepoSet(root, git).read() == AFTER


def _root_rewritten(repos: RepoSet, git: Git) -> None:
    """Decision 35: the root is rewritten with the scope, to one commit, `rewrite <name>`, whose
    link is the scope's root commit."""
    root = repos.root
    tip = _one_root(git, root)
    assert _message(git, root, tip) == f"rewrite {NAME3}\n"
    assert repos.pins() == {SCOPE: _one_root(git, root / SCOPE)}


def test_a_rewrite_leaves_one_root_commit_and_no_old_object(repos: RepoSet, git: Git) -> None:
    root = repos.root
    scope = _two_batches(repos)
    root_commits = _commits(git, root)
    assert len(root_commits) == 2  # batch 2 moved the scope's link
    assert len(_commits(git, scope)) == 2
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    old = _main_of(scope)
    pinned = bytes.fromhex(old) in _objects(git, root)  # control: the root's link to it
    assert pinned
    assert _rewrite(repos) is True
    held = ZEBRA in _objects(git, scope)
    assert not held
    tip = _one_root(git, scope)
    assert _message(git, scope, tip) == f"rewrite {NAME3}\n"
    _identity(git, scope, tip)
    files = repos.read()
    assert files[OTHER] == "other two\n"
    assert files == AFTER
    _root_rewritten(repos, git)
    pinned = bytes.fromhex(old) in _objects(git, root)
    assert not pinned  # no object of the root still pins the old commit
    assert not (root / JOURNAL).exists()
    assert repos.generation() == 3
    _only_what_gc_makes(repos, scope)
    objects = scope / ".git" / "objects"
    assert not [name for name in os.listdir(objects) if re.fullmatch("[0-9a-f]{2}", name)]
    assert _refs(git, scope) == [MAIN]


def test_packed_history_is_pruned_too(repos: RepoSet, git: Git) -> None:
    scope = _two_batches(repos)
    git.run(scope, "gc", "--quiet")
    assert (scope / ".git" / "packed-refs").exists()
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    assert _rewrite(repos) is True
    held = ZEBRA in _objects(git, scope)
    assert not held
    tip = _one_root(git, scope)
    assert _message(git, scope, tip) == f"rewrite {NAME3}\n"
    _identity(git, scope, tip)
    assert repos.read() == AFTER
    _root_rewritten(repos, git)
    _only_what_gc_makes(repos, scope)
    objects = scope / ".git" / "objects"
    assert not [name for name in os.listdir(objects) if re.fullmatch("[0-9a-f]{2}", name)]


@pytest.mark.parametrize(
    "plant", [plant for _, plant in _HAND_LEFT], ids=[name for name, _ in _HAND_LEFT]
)
def test_nothing_else_pins_a_removed_object_hand_left(
    tmp_path: Path, git: Git, plant: Plant
) -> None:  # ruling PF-6
    root = _root(tmp_path)
    scope = _two_batches(RepoSet(root, git))
    old = _main_of(scope)
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    planted = plant(git, scope, old)
    kept = planted.read_bytes()
    with pytest.raises(StoreError) as refused:
        _rewrite(RepoSet(root, git))
    assert str(refused.value) == DAMAGED
    assert _main_of(scope) == old
    assert not (root / JOURNAL).exists()
    assert planted.read_bytes() == kept
    assert not (tmp_path / "hook-ran").exists()


def _a_raced_root(tmp_path: Path, git: Git, kind: str) -> None:
    """A gc root that is no ref, written between the clean-up's walk and its gc: the rewrite
    is refused after the prune with its journal kept, and finishes at recovery once the root
    is removed by hand (ruling T5-1)."""
    root = _root(tmp_path, f"raced-{kind}")
    scope = _two_batches(RepoSet(root, git))
    dot = scope / ".git"
    old = _head(git, scope)
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    rooted: list[str] = []

    class RootingGit(Git):
        def run(self, repo: Path, *args: str, **kwargs: Any) -> Any:
            window = args == ("for-each-ref", "--format=%(refname)") and repo == scope
            if window and not rooted:
                rooted.append(kind)
                if kind == "index":
                    super().run(scope, "read-tree", f"{old}")
                elif kind == "detached-head":
                    (dot / "HEAD").write_text(f"{old}\n")
                else:
                    log = dot / "logs" / "refs" / "heads" / "main"
                    log.parent.mkdir(parents=True)
                    # dated now, as a hand-run git dates it: gc's own default expiry keeps
                    # it, so only the clean-up's `reflog expire --expire=all` drops it
                    now = int(time.time())
                    log.write_text(f"{'0' * 40} {old} {IDENTITY} {now} +0000\tbatch\n")
            return super().run(repo, *args, **kwargs)

    with pytest.raises(StoreError) as refused:
        _rewrite(RepoSet(root, RootingGit(git.home)))
    assert str(refused.value) == DAMAGED
    assert rooted == [kind]
    assert _journal(root)["rewrite"] is True
    held = ZEBRA in _objects(git, scope)
    # the index and the detached HEAD kept the text; the reflog was expired before the gc
    assert held is (kind != "reflog"), kind
    if kind == "index":
        (dot / "index").unlink()
    elif kind == "detached-head":
        (dot / "HEAD").write_bytes(HEAD_TEXT)
    else:
        shutil.rmtree(dot / "logs")
    assert RepoSet(root, git).recover() is True
    held = ZEBRA in _objects(git, scope)
    assert not held, kind
    assert not (root / JOURNAL).exists()
    _rewritten(git, root)


def test_nothing_else_pins_a_removed_object(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # cleaned: what a killed git leaves, cleared by the rewrite clean-up itself (ruling PF-2)
    root = _root(tmp_path, "cleaned")
    scope = _two_batches(RepoSet(root, git))
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    saved = _save_pack(git, scope)
    assert (scope / ".git" / "packed-refs").exists()
    pack = scope / ".git" / "objects" / "pack"
    packs = [name for name in os.listdir(pack) if name.endswith(".pack")]
    assert len(packs) == 1
    holds = ZEBRA in _inflated(pack / packs[0])  # the pack that holds the removed blob
    assert holds
    for relative, data in _LEFTOVERS:
        # the locks would fail step 5 and so reach the rewrite only through _recover()
        if relative not in ("refs/heads/main.lock", "packed-refs.lock"):
            (scope / ".git" / relative).write_bytes(data)
    keep = pack / f"{packs[0][:45]}.keep"
    keep.write_bytes(b"")
    orphan = _plant_orphan(scope, saved, "ab" * 20)
    assert orphan.exists()
    inflates = ZEBRA in _inflated(orphan)  # positive control
    assert inflates
    assert _idx_less(scope) != []
    planted = _in_git(scope)  # positive control (ruling PF-7)
    assert planted
    repos = RepoSet(root, git)
    real_recover = repos._recover
    recovered: list[object] = []

    def spy() -> Any:
        recovered.append(True)
        return real_recover()

    monkeypatch.setattr(repos, "_recover", spy)
    assert _rewrite(repos) is True
    assert recovered == []
    assert not orphan.exists()
    assert not keep.exists()
    assert _idx_less(scope) == []
    held = ZEBRA in _objects(git, scope)
    assert not held
    in_git = _in_git(scope)
    assert not in_git
    for path in (scope / ".git").rglob("*"):
        name = path.name
        assert not name.endswith((".keep", ".lock")), name
        assert not name.startswith("tmp_") and name != "gc.pid", name
        assert not (LEFTOVER.fullmatch(name) or TOP_LEFTOVER.fullmatch(name)), name
    _rewritten(git, root)
    # raced: a hand-run git writes refs between the clean-up's check and its gc
    root = _root(tmp_path, "raced")
    scope = _two_batches(RepoSet(root, git))
    old = _head(git, scope)
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    raced: list[Path] = []

    class RacingGit(Git):
        def run(self, repo: Path, *args: str, **kwargs: Any) -> Any:
            if args == ("for-each-ref", "--format=%(refname)") and repo == scope and not raced:
                raced.append(repo)
                refs = scope / ".git" / "refs"
                (refs / "tags" / "t").write_text(f"{old}\n")
                (refs / "remotes" / "origin").mkdir(parents=True)
                (refs / "remotes" / "origin" / "HEAD").write_text(f"ref: {MAIN}\n")
            return super().run(repo, *args, **kwargs)

    assert _rewrite(RepoSet(root, RacingGit(git.home))) is True
    assert raced == [scope]  # the race happened
    held = ZEBRA in _objects(git, scope)
    assert not held
    assert RepoSet(root, git)._check_git(scope) is None
    assert set(os.listdir(scope / ".git" / "refs")) <= {"heads", "tags", "hivewise"}
    _rewritten(git, root)
    # raced roots that are no ref (ruling T5-1): refused after the prune, the journal kept
    for kind in ("index", "detached-head", "reflog"):
        _a_raced_root(tmp_path, git, kind)


_CASES = [
    "crash",
    "locks",
    "gc-pid",
    "crash-in-recovery",
    "packed-refs-new",
    "killed-repack",
    "rebase-merge",
]


@pytest.mark.parametrize("case", _CASES)
def test_an_interrupted_rewrite_finishes_at_recovery(tmp_path: Path, git: Git, case: str) -> None:
    root = _root(tmp_path)
    scope = _two_batches(RepoSet(root, git))
    old = _head(git, scope)
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    saved = _save_pack(git, scope) if case == "killed-repack" else {}
    crashing = CrashingGit(git.home, _Crash(), _crash_on("gc", 1))
    with pytest.raises(_Crash):
        _rewrite(RepoSet(root, crashing))
    journal = _journal(root)
    assert journal["phase"] == "moving"
    assert journal["rewrite"] is True
    left = ZEBRA in _objects(git, scope)  # the crash came before the prune
    assert left
    dot = scope / ".git"
    if case == "locks":
        (dot / "packed-refs.lock").write_bytes(b"")
        (dot / "refs" / "heads" / "main.lock").write_bytes(b"")
    elif case == "gc-pid":  # a live pid on this host, as a killed gc leaves it
        (dot / "gc.pid").write_bytes(dict(_LEFTOVERS)["gc.pid"])
    elif case == "crash-in-recovery":
        again = CrashingGit(git.home, _Crash(), _crash_on("gc", 1))
        with pytest.raises(_Crash):
            RepoSet(root, again).recover()
        assert (root / JOURNAL).exists()
    elif case == "packed-refs-new":
        head = b"# pack-refs with: peeled fully-peeled sorted \n"
        (dot / "packed-refs.new").write_bytes(head + f"{old} refs/tags/x\n".encode())
    elif case == "killed-repack":
        git.run(scope, "gc", "--quiet")  # the new pack the killed repack wrote
        orphan = _plant_orphan(scope, saved)  # the old .pack and .rev, their .idx gone
        inflates = ZEBRA in _inflated(orphan)  # positive control
        assert inflates
    elif case == "rebase-merge":
        rebase = dot / "rebase-merge"
        rebase.mkdir()
        (rebase / "orig-head").write_text(f"{old}\n")
        with pytest.raises(StoreError) as refused:
            RepoSet(root, git).recover()
        assert str(refused.value) == DAMAGED
        assert (root / JOURNAL).exists()
        assert (rebase / "orig-head").exists()
        shutil.rmtree(rebase)  # whoever added it removes it
    assert RepoSet(root, git).recover() is True
    held = ZEBRA in _objects(git, scope)
    assert not held
    _one_root(git, scope)
    assert not (root / JOURNAL).exists()
    assert RepoSet(root, git).read() == AFTER
    assert RepoSet(root, git)._check_git(scope) is None
    if case == "locks":
        assert not [path for path in dot.rglob("*.lock")]
    if case == "packed-refs-new":
        assert not (dot / "packed-refs.new").exists()
    if case == "killed-repack":
        assert not orphan.exists()
        assert _idx_less(scope) == []
    assert RepoSet(root, git).recover() is False


def test_a_rewrite_is_synced_before_the_journal_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # ruling M5b2-R12-1
    events: list[tuple[str, object]] = []
    real_durable = hivewise_git.repos.durable
    real_unlink = os.unlink

    def recording_durable(target: int | Path, *, follow: bool = False) -> None:
        inode = os.fstat(target).st_ino if isinstance(target, int) else os.lstat(target).st_ino
        events.append(("sync", inode))
        real_durable(target, follow=follow)

    def recording_unlink(path: Any, *, dir_fd: int | None = None) -> None:
        events.append(("unlink", str(path)))
        real_unlink(path, dir_fd=dir_fd)

    class RecordingGit(Git):
        def run(self, repo: Path, *args: str, **kwargs: Any) -> Any:
            events.append(("git", args[0]))
            return super().run(repo, *args, **kwargs)

    monkeypatch.setattr(hivewise_git.repos, "durable", recording_durable)
    monkeypatch.setattr(os, "unlink", recording_unlink)
    root = _root(tmp_path)
    repos = RepoSet(root, RecordingGit(tmp_path / "home"))
    scope = _two_batches(repos)
    events.clear()
    assert _rewrite(repos) is True
    g = max(i for i, event in enumerate(events) if event == ("git", "gc"))
    j = events.index(("unlink", str(root / JOURNAL)))
    assert g < j
    for path in (".git", ".git/refs/heads", ".git/objects/pack"):
        assert ("sync", os.lstat(scope / path).st_ino) in events[g:j], path
    # the clean-up comes before step 8: the generation's sync follows the gc
    generation = events.index(("sync", os.lstat(root / GENERATION).st_ino))
    assert g < generation < j


def test_a_rewrite_of_a_repository_left_empty(repos: RepoSet, git: Git) -> None:
    root = repos.root
    scope = root / SCOPE
    assert repos.commit(NAME1, {KEY: "{}\n", CLAIM: _FORGOTTEN.decode()}, [], at=T0)
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    assert repos.commit(NAME2, {}, [CLAIM], at=T0, rewrite=True) is True
    tip = _one_root(git, scope)
    assert git.run(scope, "rev-parse", f"{tip}^{{tree}}").stdout.decode().strip() == EMPTY_TREE
    assert _message(git, scope, tip) == f"rewrite {NAME2}\n"
    assert not any(path.startswith(f"{SCOPE}/") for path in repos.read())
    assert repos.read() == {KEY: "{}\n"}
    held = ZEBRA in _objects(git, scope)
    assert not held
    _only_what_gc_makes(repos, scope)
    assert repos.commit(NAME3, {OTHER: "other one\n"}, [], at=T0) is True
    commits = _commits(git, scope)
    assert len(commits) == 2
    assert commits[1] == tip
    assert git.run(scope, "rev-parse", f"{MAIN}^").stdout.decode().strip() == tip
    assert repos.read() == {KEY: "{}\n", OTHER: "other one\n"}


def test_a_roll_forward_drops_a_staging_ref_beside_a_moved_branch(tmp_path: Path, git: Git) -> None:
    # carried from the Task 4 review: a branch already at `new` keeps no staging ref
    root = _root(tmp_path)
    assert RepoSet(root, git).commit(NAME1, {KEY: "{}\n", OTHER: "other one\n"}, [], at=T0)
    crashing = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 2))
    with pytest.raises(_Crash):
        RepoSet(root, crashing).commit(NAME2, {KEY: '{"k": 2}\n', **SECOND}, [], at=T0)
    journal = _journal(root)
    assert journal["phase"] == "moving"
    new = journal["repos"][""]["new"]
    assert _head(git, root) == new  # the root's branch moved before the crash
    git.run(root, "update-ref", STAGED, new)  # a staging ref the torn move left
    assert STAGED in _refs(git, root)  # positive control
    assert RepoSet(root, git).recover() is True
    for repo in RepoSet(root, git).repositories():
        assert _refs(git, repo) == [MAIN], repo
    assert _head(git, root) == new
    assert RepoSet(root, git).read() == {KEY: '{"k": 2}\n', OTHER: "other two\n"}


def test_an_overwrite_without_rewrite_keeps_its_history(repos: RepoSet, git: Git) -> None:
    # control for the rewrite: an overwrite, unflagged, removes nothing and keeps the history
    scope = _two_batches(repos)
    assert repos.commit(NAME3, {CLAIM: "claim rewritten\n"}, [], at=T0) is True
    assert len(_commits(git, scope)) == 3
    kept = ZEBRA in _objects(git, scope)
    assert kept
    assert repos.read() == {**AFTER, CLAIM: "claim rewritten\n"}


def test_a_delete_always_rewrites(repos: RepoSet, git: Git) -> None:  # ruling T5-3
    scope = _two_batches(repos)
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    assert repos.commit(NAME3, {}, [CLAIM], at=T0, rewrite=False) is True
    held = ZEBRA in _objects(git, scope)
    assert not held
    tip = _one_root(git, scope)
    assert _message(git, scope, tip) == f"rewrite {NAME3}\n"
    assert _refs(git, scope) == [MAIN]
    assert repos.read() == AFTER


def test_the_clean_up_checks_the_git_before_its_first_git_call(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:  # ruling M5b2-R10-1: again at the start of every rewrite clean-up
    root = _root(tmp_path)
    scope = _two_batches(RepoSet(root, git))
    old = _head(git, scope)
    found = ZEBRA in _objects(git, scope)  # positive control
    assert found
    calls: list[tuple[Path, tuple[str, ...]]] = []

    class RecordingGit(Git):
        def run(self, repo: Path, *args: str, **kwargs: Any) -> Any:
            calls.append((repo, args))
            return super().run(repo, *args, **kwargs)

    repos = RepoSet(root, RecordingGit(git.home))
    real_promote = repos._promote_secret
    rebase = scope / ".git" / "rebase-merge"

    def planting() -> None:  # step 7: after step 6's walk, before the clean-up's
        rebase.mkdir()
        (rebase / "orig-head").write_text(f"{old}\n")
        calls.clear()
        real_promote()

    monkeypatch.setattr(repos, "_promote_secret", planting)
    with pytest.raises(StoreError) as refused:
        _rewrite(repos)
    assert str(refused.value) == DAMAGED
    # ruling PF-1: the root joins the batch and is cleaned up first, so the check is per
    # repository: neither the scope's clean-up nor the recovery it fell back on ran git there
    assert [args for repo, args in calls if repo == root]  # control: the recording works
    assert [args for repo, args in calls if repo == scope] == []
    assert _journal(root)["rewrite"] is True
    assert (rebase / "orig-head").exists()
    held = ZEBRA in _objects(git, scope)  # the text stays until the rewrite finishes
    assert held
    shutil.rmtree(rebase)  # whoever added it removes it
    assert RepoSet(root, git).recover() is True
    held = ZEBRA in _objects(git, scope)
    assert not held
    assert not (root / JOURNAL).exists()
    _rewritten(git, root)


def test_a_journal_without_its_rewrite_key_is_refused(tmp_path: Path, git: Git) -> None:
    # ruling T5-2: a journal that lost `rewrite` would finish a removal without the prune
    root = _root(tmp_path)
    scope = _two_batches(RepoSet(root, git))
    crashing = CrashingGit(git.home, _Crash(), _crash_on("gc", 1))
    with pytest.raises(_Crash):
        _rewrite(RepoSet(root, crashing))
    journal = _journal(root)
    assert journal["rewrite"] is True
    left = ZEBRA in _objects(git, scope)  # positive control: the crash came before the prune
    assert left
    del journal["rewrite"]
    RepoSet(root, git)._write_journal(journal)
    with pytest.raises(StoreError) as refused:
        RepoSet(root, git).recover()
    assert str(refused.value) == DAMAGED
    assert (root / JOURNAL).exists()
    left = ZEBRA in _objects(git, scope)
    assert left
    RepoSet(root, git)._write_journal({**journal, "rewrite": True})
    assert RepoSet(root, git).recover() is True
    held = ZEBRA in _objects(git, scope)
    assert not held
    _rewritten(git, root)


def _inflated_at_every_offset(path: Path) -> bytes:
    """`_inflated` as it was before the header gate (final review I-4): every offset tried,
    each on a copy of the file's tail. The reference the gated one must equal."""
    data = path.read_bytes()
    found: list[bytes] = []
    for i in range(len(data)):
        try:
            found.append(zlib.decompressobj().decompress(data[i:]))
        except zlib.error:
            continue
    return b"".join(found)


def test_inflated_is_what_every_offset_inflates(tmp_path: Path, git: Git) -> None:
    rng = random.Random(7)
    parts: list[bytes] = []
    for n in range(24):
        parts.append(rng.randbytes(rng.randint(1, 300)))  # noise between the streams
        text = f"record {n} zebrafish claim {n} ".encode() * rng.randint(1, 30)
        parts.append(zlib.compress(text, n % 10))  # every level: each header form zlib writes
        if n % 4 == 0:
            parts.append(zlib.compress(text)[: rng.randint(2, 20)])  # a stream cut short
        if n % 5 == 0:
            parts.append(bytes([0x78, 0xBB]) + rng.randbytes(40))  # a header asking a dictionary
    sample = tmp_path / "sample"
    sample.write_bytes(b"".join(parts))
    root = _root(tmp_path)
    scope = _two_batches(RepoSet(root, git))
    saved = _save_pack(git, scope)  # a real pack, as `_held` meets one
    packs = [sample, *(tmp_path / name for name in saved if name.endswith(".pack"))]
    for name, data in saved.items():
        (tmp_path / name).write_bytes(data)
    assert len(packs) == 2
    for path in packs:
        expected = _inflated_at_every_offset(path)
        assert ZEBRA in expected  # the control: the sample and the pack inflate the mark
        assert _inflated(path) == expected
