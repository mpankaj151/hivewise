import copy
import fcntl
import hmac
import json
import os
import re
import shutil
import signal
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

import hivewise_git.git
import hivewise_git.repos
from hivewise_core.errors import StoreError
from hivewise_core.portable import layout
from hivewise_core.portable.layout import batch_name
from hivewise_core.testing.factories import T0
from hivewise_core.testing.portability import SYNTHETIC_SECRET
from hivewise_git.git import Git, GitError
from hivewise_git.repos import (
    CANNOT_WRITE,
    CONFIG_LINE,
    DAMAGED,
    GENERATION,
    HEAD_TEXT,
    JOURNAL,
    LOCAL,
    MAIN,
    PACK_FILE,
    PACK_LIMIT,
    SECRET,
    SECRET_NEXT,
    STAGED,
    RepoSet,
    _stream,
    durable,
    repo_of,
)
from hivewise_git.testing import (
    _HAND_LEFT,
    _LEFTOVERS,
    CrashingGit,
    Plant,
    _commits,
    _Crash,
    _crash_on,
    _head,
    _idx_less,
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
ITEM = f"{SCOPE}/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"
OTHER_SECRET = "cd" * 32
IDENTITY = "Hivewise <store@hivewise.invalid>"
FIRST = {KEY: "{}\n", ITEM: "claim one\n"}
SECOND = {KEY: '{"k": 2}\n', ITEM: "claim two\n"}
FINANCE = "scopes/team/finance"
FINANCE_ITEM = f"{FINANCE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB1.md"
PINNED = {FINANCE_ITEM: "finance claim\n", KEY: "{}\n"}  # batch 2 of the pins tests


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def repos(tmp_path: Path, git: Git) -> RepoSet:
    return RepoSet(_root(tmp_path), git)


class _Blocked(Exception):
    """A read that blocked. Not an OSError, so no handler of the code under test takes it."""


@contextmanager
def _within(seconds: float) -> Iterator[None]:
    """Fail, rather than hang, a block still running after `seconds`."""

    def expired(signum: int, frame: FrameType | None) -> None:
        raise _Blocked

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _names(git: Git, repo: Path) -> list[str]:
    return git.run(repo, "ls-tree", "-r", "--name-only", MAIN).stdout.decode().split()


def _listing(git: Git, repo: Path, rev: str) -> list[tuple[str, str, str, str]]:
    """Every entry of `ls-tree -r -z <rev>`: its mode, type, object id and path."""
    entries: list[tuple[str, str, str, str]] = []
    for record in git.run(repo, "ls-tree", "-r", "-z", rev).stdout.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            mode, kind, oid = meta.decode().split(" ")
            entries.append((mode, kind, oid, path.decode()))
    return entries


def _state(root: Path, git: Git) -> tuple[dict[str, str], dict[Path, list[str]], int]:
    repos = RepoSet(root, git)
    commits = {repo: _commits(git, repo) for repo in repos.repositories()}
    return repos.read(), commits, repos.generation()


def _bumped(
    state: tuple[dict[str, str], dict[Path, list[str]], int],
) -> tuple[dict[str, str], dict[Path, list[str]], int]:
    """The same files and commits, one generation on (a recovery that ran raises it)."""
    files, commits, generation = state
    return files, commits, generation + 1


def _staged_anywhere(root: Path, git: Git) -> bool:
    return any(STAGED in _refs(git, repo) for repo in RepoSet(root, git).repositories())


def _held(root: Path, git: Git, text: bytes) -> bool:
    return any(text in _objects(git, repo) for repo in RepoSet(root, git).repositories())


def _damaged(action: Callable[[], object]) -> StoreError:
    with pytest.raises(StoreError) as found:
        action()
    assert str(found.value) == DAMAGED
    assert found.value.__cause__ is None
    quoted = "zebrafish" in str(found.value)
    assert not quoted
    return found.value


def _item(i: int) -> str:
    return f"{SCOPE}/items/{i:026d}.md"


def _packs(repo: Path) -> list[str]:
    pack = repo / ".git" / "objects" / "pack"
    return sorted(n for n in os.listdir(pack) if PACK_FILE.fullmatch(n) and n.endswith(".pack"))


def _fsck(git: Git, repo: Path, *args: str) -> int:
    return git.run(repo, "fsck", "--strict", *args, ok=(0, 1, 2, 3, 4, 5, 6, 7, 8)).returncode


def _tree_files(root: Path) -> list[Path]:
    """Every file and directory under records/ and scopes/, less each .git."""
    found: list[Path] = []
    for top in (root / "records", root / "scopes"):
        for directory, dirs, files in os.walk(top):
            dirs[:] = [name for name in dirs if name != ".git"]
            found.append(Path(directory))
            found += [Path(directory, name) for name in files]
    return found


def test_repo_of_maps_every_layout_path() -> None:
    assert repo_of(KEY) == ""
    assert repo_of(ITEM) == SCOPE
    for path in ("manifest.json", "scopes/team", "local/secret", "../x", "/abs", ""):
        with pytest.raises(ValueError):
            repo_of(path)


def test_a_batch_commits_once_in_every_repository_it_touches(repos: RepoSet, git: Git) -> None:
    root = repos.root
    scope = root / SCOPE
    assert repos.commit(NAME1, FIRST, [], at=T0) is True
    assert repos.generation() == 1
    assert repos.repositories() == [root, scope]
    assert len(_commits(git, root)) == len(_commits(git, scope)) == 1
    assert _names(git, root) == ["records/keys/k1.json", "scopes/team/platform"]
    assert _names(git, scope) == ["items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"]
    assert repos.read() == FIRST
    for path in _tree_files(root):  # ruling PF-14: never .git/**
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), path
    first = _commits(git, scope)[0]
    assert repos.commit(NAME2, {ITEM: "claim two\n"}, [], at=T0) is True
    assert len(_commits(git, root)) == 2  # the scope's batch moves its link in the root
    assert len(_commits(git, scope)) == 2
    assert git.run(scope, "rev-parse", f"{MAIN}^").stdout.decode().strip() == first
    parent = set(_listing(git, root, f"{MAIN}^"))
    tip = set(_listing(git, root, MAIN))
    assert parent ^ tip == {
        ("160000", "commit", first, SCOPE),
        ("160000", "commit", _commits(git, scope)[0], SCOPE),
    }
    assert repos.generation() == 2
    before = {repo: _commits(git, repo) for repo in (root, scope)}
    assert repos.commit(NAME3, {}, [], at=T0) is False
    assert repos.generation() == 2
    assert not (root / JOURNAL).exists()
    assert {repo: _commits(git, repo) for repo in (root, scope)} == before


def test_a_commit_holds_one_identity_and_no_text(repos: RepoSet, git: Git) -> None:
    assert repos.commit(NAME1, FIRST, [], at=T0)
    assert repos.commit(NAME2, SECOND, [], at=T0)
    for repo in repos.repositories():
        for commit in _commits(git, repo):
            log = git.run(repo, "log", "-1", "--format=%an <%ae>%x00%cn <%ce>%x00%at", commit)
            author, committer, when = log.stdout.decode().strip().split("\x00")
            assert author == committer == IDENTITY
            assert int(when) == int(T0.timestamp())
            assert re.fullmatch(r"batch [0-9]{12}-[0-9a-f]{8}\n", _message(git, repo, commit))


def test_no_index_no_reflog_and_one_ref(
    repos: RepoSet, git: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert repos.commit(NAME1, FIRST, [], at=T0)
    assert repos.commit(NAME2, SECOND, [], at=T0)
    assert repos.commit(NAME3, {ITEM: "claim three\n"}, [], at=T0)
    for repo in repos.repositories():
        dot = repo / ".git"
        for absent in ("index", "logs", "hivewise-marks", "hooks", "info", "description"):
            assert not os.path.lexists(dot / absent), absent
        assert _refs(git, repo) == [MAIN]
        assert set(os.listdir(dot)) == {"HEAD", "config", "objects", "refs"}
        assert (dot / "HEAD").read_bytes() == HEAD_TEXT
        lines = (dot / "config").read_text().splitlines()
        assert lines and all(CONFIG_LINE.fullmatch(line) for line in lines)
        info = dot / "objects" / "info"
        assert not info.exists() or os.listdir(info) == []
        assert repos._check_git(repo) is None
        assert git.run(repo, "rev-parse", "--show-ref-format").stdout == b"files\n"
    # git 3.0's default ref format, which git 2.45 and later take from GIT_DEFAULT_REF_FORMAT
    real = hivewise_git.git.git_environment

    def reftable(home: Path) -> dict[str, str]:
        return {**real(home), "GIT_DEFAULT_REF_FORMAT": "reftable"}

    monkeypatch.setattr(hivewise_git.git, "git_environment", reftable)
    fresh = RepoSet(_root(tmp_path, "kb2"), git)
    assert fresh.commit(NAME1, FIRST, [], at=T0) is True
    assert len(fresh.repositories()) == 2
    for repo in fresh.repositories():
        assert git.run(repo, "rev-parse", "--show-ref-format").stdout == b"files\n"
        assert not (repo / ".git" / "reftable").exists()
        assert fresh._check_git(repo) is None
    scratch = tmp_path / "scratch"  # positive control: the patch does change git's default
    scratch.mkdir()
    git.run(scratch, "init", "-q", "--template=", "--initial-branch=main", "--object-format=sha1")
    assert git.run(scratch, "rev-parse", "--show-ref-format").stdout == b"reftable\n"


def test_a_delete_removes_the_file_and_its_empty_directory(repos: RepoSet, git: Git) -> None:
    scope = repos.root / SCOPE
    assert repos.commit(NAME1, {ITEM: "claim one\n"}, [], at=T0)
    assert (scope / "items").is_dir()
    assert repos.commit(NAME2, {}, [ITEM], at=T0) is True
    assert ITEM not in repos.read()
    assert not (scope / "items").exists()
    assert (scope / ".git").is_dir()
    assert _names(git, scope) == []
    commits = _commits(git, scope)  # ruling T5-3: a delete always rewrites, to one root commit
    assert len(commits) == 1
    assert _message(git, scope, commits[0]) == f"rewrite {NAME2}\n"


def test_a_failure_while_staging_leaves_nothing(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:  # Review Focus 2
    root = _root(tmp_path)
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    before = _state(root, git)
    batch = {KEY: "zebrafish one\n", ITEM: "zebrafish two\n"}
    crashing = CrashingGit(git.home, GitError("fast-import", 128), _crash_on("fast-import", 2))
    with pytest.raises(GitError):
        RepoSet(root, crashing).commit(NAME2, batch, [], at=T0)
    assert _state(root, git) == before
    assert not (root / JOURNAL).exists()
    assert not _staged_anywhere(root, git)
    held = _held(root, git, b"zebrafish")
    assert not held
    # a failure in step 4: the moving journal cannot be written
    repos = RepoSet(root, git)
    real = repos._write_journal
    calls: list[str] = []

    def failing(journal: Any) -> None:
        calls.append(journal["phase"])
        if len(calls) == 2:
            raise OSError(28, "x", "zebrafish")
        real(journal)

    monkeypatch.setattr(repos, "_write_journal", failing)
    with pytest.raises(StoreError) as found:
        repos.commit(NAME2, batch, [], at=T0)
    assert str(found.value) == CANNOT_WRITE
    assert calls == ["staging", "moving"]
    assert _state(root, git) == before
    assert not (root / JOURNAL).exists()
    assert not _staged_anywhere(root, git)
    held = _held(root, git, b"zebrafish")
    assert not held
    # positive control: the same batch committed holds the text
    assert RepoSet(root, git).commit(NAME2, batch, [], at=T0)
    found_text = _held(root, git, b"zebrafish")
    assert found_text


def test_a_crash_before_the_refs_move_is_rolled_back(
    tmp_path: Path, git: Git
) -> None:  # Review Focus 2
    root = _root(tmp_path)
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    before = _state(root, git)
    batch = {KEY: "zebrafish one\n", ITEM: "zebrafish two\n"}
    crashing = CrashingGit(git.home, _Crash(), _crash_on("fast-import", 2))
    with pytest.raises(_Crash):
        RepoSet(root, crashing).commit(NAME2, batch, [], at=T0)
    assert _journal(root)["phase"] == "staging"
    staged = _held(root, git, b"zebrafish")  # positive control: the root's stage holds it
    assert staged
    assert RepoSet(root, git).recover() is True
    assert _state(root, git) == _bumped(before)  # ruling T4-2: a staging recovery bumps
    assert not (root / JOURNAL).exists()
    assert not _staged_anywhere(root, git)
    held = _held(root, git, b"zebrafish")
    assert not held
    assert RepoSet(root, git).recover() is False
    # an init cut short: the scope's repository is the batch's to make
    for name, by_hand in (("cut", False), ("part-way", True)):
        root = _root(tmp_path, name)
        assert RepoSet(root, git).commit(NAME1, {KEY: "{}\n"}, [], at=T0)
        before = _state(root, git)
        scope = root / SCOPE
        crashing = CrashingGit(
            git.home, _Crash(), lambda n, repo, args, s=scope: args[0] == "init" and repo == s
        )
        with pytest.raises(_Crash):
            RepoSet(root, crashing).commit(NAME2, {KEY: "{}\n", ITEM: "claim\n"}, [], at=T0)
        journal = _journal(root)
        assert journal["phase"] == "staging"
        assert journal["repos"][""]["made"] is False
        assert journal["repos"][SCOPE]["made"] is True
        if by_hand:  # as an init killed part-way leaves it
            (scope / ".git" / "objects").mkdir(parents=True, mode=0o700)
            control = RepoSet(root, git)
            _damaged(lambda r=control, s=scope: r._check_git(s))
        assert RepoSet(root, git).recover() is True
        assert not scope.exists()
        assert _state(root, git) == _bumped(before)
        assert RepoSet(root, git).commit(NAME3, {ITEM: "claim\n"}, [], at=T0) is True
        assert len(_commits(git, scope)) == 1


def _moved(root: Path, git: Git, journal: dict[str, Any]) -> None:
    """Both branches at the batch's commits, the files the batch's, no journal or stage."""
    for repo, entry in journal["repos"].items():
        assert _head(git, root / repo if repo else root) == entry["new"]
    assert RepoSet(root, git).read() == SECOND
    assert not (root / JOURNAL).exists()
    assert not _staged_anywhere(root, git)


def test_a_commit_never_writes_over_a_journal(tmp_path: Path, git: Git) -> None:  # ruling T7-2
    for phase, crash in (("moving", ("update-ref", 2)), ("staging", ("fast-import", 2))):
        root = _root(tmp_path, phase)
        assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
        crashing = CrashingGit(git.home, _Crash(), _crash_on(*crash))
        with pytest.raises(_Crash):
            RepoSet(root, crashing).commit(NAME2, SECOND, [], at=T0)
        assert _journal(root)["phase"] == phase  # control: the batch's journal is left
        kept = (root / JOURNAL).read_bytes()
        heads = (_head(git, root), _head(git, root / SCOPE))
        files = {path: (root / path).read_bytes() for path in FIRST}
        _damaged(lambda r=root: RepoSet(r, git).commit(NAME3, {KEY: '{"k": 3}\n'}, [], at=T0))
        assert (root / JOURNAL).read_bytes() == kept
        assert (_head(git, root), _head(git, root / SCOPE)) == heads
        assert {path: (root / path).read_bytes() for path in FIRST} == files
        assert RepoSet(root, git).recover() is True
        assert RepoSet(root, git).commit(NAME3, {KEY: '{"k": 3}\n'}, [], at=T0) is True
        expected = SECOND if phase == "moving" else FIRST
        assert RepoSet(root, git).read() == {**expected, KEY: '{"k": 3}\n'}


def test_a_crash_between_two_ref_moves_is_rolled_forward(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:  # Review Focus 2
    root = _root(tmp_path, "refs")
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    crashing = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 2))
    with pytest.raises(_Crash):
        RepoSet(root, crashing).commit(NAME2, SECOND, [], at=T0)
    journal = _journal(root)
    assert journal["phase"] == "moving"
    assert _head(git, root) == journal["repos"][""]["new"]
    assert _head(git, root / SCOPE) == journal["repos"][SCOPE]["old"]
    assert RepoSet(root, git).read() == FIRST
    generation = RepoSet(root, git).generation()
    assert RepoSet(root, git).recover() is True
    _moved(root, git, journal)
    assert RepoSet(root, git).generation() == generation + 1
    # a crash while the files are written
    root = _root(tmp_path, "files")
    repos = RepoSet(root, git)
    assert repos.commit(NAME1, FIRST, [], at=T0)
    real = repos._write_file
    calls: list[str] = []

    def crashing_write(path: str, text: str) -> None:
        calls.append(path)
        if len(calls) == 2:
            raise _Crash
        real(path, text)

    monkeypatch.setattr(repos, "_write_file", crashing_write)
    with pytest.raises(_Crash):
        repos.commit(NAME2, SECOND, [], at=T0)
    journal = _journal(root)
    generation = RepoSet(root, git).generation()
    assert RepoSet(root, git).recover() is True
    _moved(root, git, journal)
    assert RepoSet(root, git).generation() == generation + 1
    # a write cut short before its rename
    root = _root(tmp_path, "rename")
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    real_replace = os.replace
    fired: list[str] = []

    def crashing_replace(source: Any, target: Any, **kwargs: Any) -> None:
        relative = os.path.relpath(target, root)
        if not fired and relative.startswith(("records/", "scopes/")):
            fired.append(relative)
            raise _Crash
        real_replace(source, target, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", crashing_replace)
        with pytest.raises(_Crash):
            RepoSet(root, git).commit(NAME2, SECOND, [], at=T0)
    journal = _journal(root)
    left = [path for path in _tree_files(root) if ".tmp-" in path.name]
    assert len(left) == 1
    assert re.fullmatch(r"(k1\.json|01ARZ3NDEKTSV4RRFFQ69G5FAV\.md)\.tmp-[0-9a-f]{8}", left[0].name)
    assert RepoSet(root, git).recover() is True
    assert not left[0].exists()
    _moved(root, git, journal)
    # a partial temporary file beside a target, after a crash on the second update-ref
    root = _root(tmp_path, "partial")
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    crashing = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 2))
    with pytest.raises(_Crash):
        RepoSet(root, crashing).commit(NAME2, SECOND, [], at=T0)
    journal = _journal(root)
    partial = root / "records" / "keys" / "k1.json.tmp-0000abcd"
    partial.write_text('{"partial')
    partial.chmod(0o600)
    assert RepoSet(root, git).recover() is True
    assert not partial.exists()
    _moved(root, git, journal)


def test_a_bad_stream_leaves_no_crash_report(tmp_path: Path, git: Git) -> None:
    bad = b"blob\nmark :1\ndata 15\nzebrafish blob\n\nnonsense\n"  # a blob, then a bad command
    repo = tmp_path / "control"
    repo.mkdir()
    git.run(repo, "init", "-q", "--template=", "--initial-branch=main", "--object-format=sha1")
    with pytest.raises(GitError):
        git.run(repo, "fast-import", "--quiet", "--done", stdin=bad)
    found = any(p.name.startswith("fast_import_crash") for p in (repo / ".git").iterdir())
    assert found
    in_objects = b"zebrafish" in _objects(git, repo)
    assert in_objects
    root = _root(tmp_path)
    assert RepoSet(root, git).commit(NAME1, {ITEM: "claim\n"}, [], at=T0) is True
    crashing = CrashingGit(git.home, None, lambda n, r, args: args[0] == "fast-import", stdin=bad)
    repos = RepoSet(root, crashing)
    with pytest.raises(GitError):
        repos.commit(NAME2, {ITEM: "zebrafish claim\n"}, [], at=T0)
    scope = root / SCOPE
    assert (scope / ".git").is_dir()
    assert len(_commits(git, scope)) == 1
    non_empty = repos.repositories() != []
    assert non_empty
    left = any(p.name.startswith("fast_import_crash") for p in root.rglob("*"))
    assert not left
    held = any(b"zebrafish" in _objects(git, r) for r in repos.repositories())
    assert not held
    for r in repos.repositories():
        assert not (r / ".git" / "hivewise-marks").exists()


def _init(git: Git, repo: Path, *, branch: str = "main", allowlisted: bool = True) -> None:
    repo.mkdir(parents=True)
    plain = ["--template=", "--ref-format=files", "--object-format=sha1"] if allowlisted else []
    git.run(repo, "init", "-q", f"--initial-branch={branch}", *plain)


def _empty_commit(git: Git, repo: Path) -> str:
    tree = git.run(repo, "mktree", stdin=b"").stdout.decode().strip()
    return git.run(repo, "commit-tree", tree, "-m", "x", at=T0).stdout.decode().strip()


def _probe(git: Git, repo: Path) -> tuple[bytes, bytes]:
    refs = git.run(repo, "for-each-ref").stdout
    return refs, git.run(repo, "cat-file", "--batch-all-objects", "--batch-check").stdout


def test_a_repository_the_store_did_not_make_is_refused(
    tmp_path: Path, git: Git
) -> None:  # Review Focus 1
    for name in ("master", "tagged"):
        root = _root(tmp_path, name)
        scope = root / SCOPE
        if name == "master":
            _init(git, scope, branch="master", allowlisted=False)
            git.run(scope, "update-ref", "refs/heads/master", _empty_commit(git, scope))
        else:
            _init(git, scope)
            git.run(scope, "update-ref", "refs/tags/t", _empty_commit(git, scope))
        before = _probe(git, scope)
        repos = RepoSet(root, git)
        _damaged(lambda r=repos: r.commit(NAME1, {ITEM: "claim\n"}, [], at=T0))
        assert _probe(git, scope) == before
        assert not (root / JOURNAL).exists()
        assert not (root / ".git").exists()
        _damaged(repos.read)
        _damaged(repos.repositories)
        assert repos.generation() == 0
    # an unborn main beside one object, in a .git the allowlist accepts
    root = _root(tmp_path, "object")
    scope = root / SCOPE
    _init(git, scope)
    git.run(scope, "hash-object", "-w", "--stdin", stdin=b"planted\n")
    before = _probe(git, scope)
    assert len(before[1].splitlines()) == 1
    repos = RepoSet(root, git)
    assert repos._check_git(scope) is None  # control: the walk accepts it
    assert before[0] == b""
    _damaged(lambda: repos.commit(NAME1, {ITEM: "claim\n"}, [], at=T0))
    assert _probe(git, scope) == before
    assert not (root / JOURNAL).exists()
    # a scope .git the store's own init made, and nothing else
    root = _root(tmp_path, "inited")
    _init(git, root / SCOPE)
    assert RepoSet(root, git).commit(NAME1, {ITEM: "claim\n"}, [], at=T0) is True
    root = _root(tmp_path, "root")
    repos = RepoSet(root, git)
    assert repos.unborn("") is True
    assert repos.commit(NAME1, {KEY: "{}\n"}, [], at=T0)
    assert repos.unborn("") is False


def test_a_relative_root_commits_where_it_is(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kb" / "local").mkdir(parents=True, mode=0o700)
    assert RepoSet(Path("kb"), git).commit(NAME1, {KEY: "{}\n"}, [], at=T0) is True
    assert (tmp_path / "kb" / ".git").is_dir()
    assert (tmp_path / "kb" / "kb").exists() is False


def test_a_batch_leaves_no_loose_object(repos: RepoSet, git: Git) -> None:
    assert repos.commit(NAME1, FIRST, [], at=T0)
    many = {f"{SCOPE}/items/{i:026d}.md": f"claim {i}\n" for i in range(50)}
    assert repos.commit(NAME2, many, [], at=T0)
    assert len(_packs(repos.root / SCOPE)) == 2  # one a batch
    assert repos.commit(NAME3, {}, [ITEM], at=T0)  # a delete: rewritten, and its gc repacks
    for repo in repos.repositories():
        objects = repo / ".git" / "objects"
        assert not [name for name in os.listdir(objects) if re.fullmatch("[0-9a-f]{2}", name)]
        counted = git.run(repo, "count-objects", "-v").stdout.decode().splitlines()
        assert "count: 0" in counted
        assert all(PACK_FILE.fullmatch(name) for name in os.listdir(objects / "pack"))
        assert _fsck(git, repo, "--no-dangling") == 0
    assert len(_packs(repos.root / SCOPE)) == 1


def test_many_batches_keep_few_packs(repos: RepoSet, git: Git) -> None:  # ruling M5b2-R18-1
    scope = repos.root / SCOPE
    counts: list[int] = []
    for i in range(1, 61):
        assert repos.commit(batch_name(i, "0000abcd"), {_item(i): f"claim {i}\n"}, [], at=T0)
        counts.append(len(_packs(scope)))
    assert max(counts) <= 50
    assert counts[50] == 1  # batch 51, the first over the limit, repacked
    assert counts[59] == 10
    assert repos.read() == {_item(i): f"claim {i}\n" for i in range(1, 61)}
    commits = _commits(git, scope)
    assert len(commits) == 60
    assert _message(git, scope, commits[0]) == f"batch {batch_name(60, '0000abcd')}\n"
    assert _fsck(git, scope) == 0
    assert "count: 0" in git.run(scope, "count-objects", "-v").stdout.decode().splitlines()
    assert repos._check_git(scope) is None
    assert set(os.listdir(scope / ".git")) == {"HEAD", "config", "objects", "refs"}
    assert all(PACK_FILE.fullmatch(name) for name in os.listdir(scope / ".git/objects/pack"))
    info = scope / ".git" / "objects" / "info"
    assert not info.exists() or os.listdir(info) == []
    assert PACK_LIMIT == 50


@pytest.mark.parametrize("case", ["before", "after", "part-way"])
def test_a_killed_compaction_reopens_whole(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:  # ruling M5b2-R18-1
    monkeypatch.setattr(hivewise_git.repos, "PACK_LIMIT", 2)
    root = _root(tmp_path)
    scope = root / SCOPE
    plain = RepoSet(root, git)
    assert plain.commit(NAME1, {_item(1): "claim 1\n"}, [], at=T0)
    assert plain.commit(NAME2, {_item(2): "claim 2\n"}, [], at=T0)
    assert len(_packs(scope)) == 2
    expected = RepoSet(root, git).read()
    tip = _head(git, scope)
    pack = scope / ".git" / "objects" / "pack"
    saved = (pack / _packs(scope)[0]).read_bytes()
    # ruling PF-1: the root joins the batch and repacks first, so the crash keys on the scope
    crashing = CrashingGit(
        git.home,
        _Crash(),
        lambda n, repo, args: args[0] == "repack" and repo == scope,
        after=case == "after",
    )
    with pytest.raises(_Crash):
        RepoSet(root, crashing).commit(NAME3, {_item(3): "claim 3\n"}, [], at=T0)
    planted = [
        "tmp_pack_0000ab",
        "tmp_idx_0000ab",
        "tmp_rev_0000ab",
        f".tmp-4242-pack-{'cd' * 20}.pack",
    ]
    if case == "part-way":
        for name in planted:
            (pack / name).write_bytes(b"partial\n")
        (pack / f"pack-{'ab' * 20}.pack").write_bytes(saved)  # an old pack whose .idx went
        planted.append(f"pack-{'ab' * 20}.pack")
    fresh = RepoSet(root, git)
    assert not (root / JOURNAL).exists()
    assert fresh.recover() is False
    assert fresh.read() == {**expected, _item(3): "claim 3\n"}
    head = _head(git, scope)
    assert head is not None
    assert _message(git, scope, head) == f"batch {NAME3}\n"
    assert git.run(scope, "rev-parse", f"{MAIN}^").stdout.decode().strip() == tip
    assert fresh._check_git(scope) is None
    assert _fsck(git, scope) == 0
    assert fresh.commit(batch_name(4, "0000abcd"), {_item(4): "claim 4\n"}, [], at=T0) is True
    assert len(_packs(scope)) == (2 if case == "after" else 1)
    if case == "part-way":
        assert not any((pack / name).exists() for name in planted)
    assert all(PACK_FILE.fullmatch(name) for name in os.listdir(pack))
    assert _fsck(git, scope) == 0
    assert fresh.read() == {_item(i): f"claim {i}\n" for i in range(1, 5)}


@pytest.mark.parametrize(
    "error", [GitError("repack", None), StoreError(CANNOT_WRITE)], ids=["git", "store"]
)
def test_a_failed_compaction_leaves_the_batch_standing(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch, error: StoreError
) -> None:  # ruling FW-3
    monkeypatch.setattr(hivewise_git.repos, "PACK_LIMIT", 2)
    root = _root(tmp_path)
    scope = root / SCOPE
    plain = RepoSet(root, git)
    assert plain.commit(NAME1, {_item(1): "claim 1\n"}, [], at=T0)
    assert plain.commit(NAME2, {_item(2): "claim 2\n"}, [], at=T0)
    tip = _head(git, scope)
    repacks: list[int] = []

    def when(n: int, repo: Path, args: tuple[str, ...]) -> bool:
        # ruling PF-1: the root joins the batch and repacks first; the failure is the scope's
        if args[0] != "repack" or repo != scope:
            return False
        repacks.append(n)
        return len(repacks) == 1

    failing = CrashingGit(git.home, error, when)
    repos = RepoSet(root, failing)
    assert repos.commit(NAME3, {_item(3): "claim 3\n"}, [], at=T0) is True
    assert len(repacks) == 1  # control: the scope's compaction ran, and failed
    assert len(_packs(scope)) == 3  # over the limit, as the failed repack left it
    assert not (root / JOURNAL).exists()
    head = _head(git, scope)
    assert head is not None
    assert _message(git, scope, head) == f"batch {NAME3}\n"
    assert git.run(scope, "rev-parse", f"{MAIN}^").stdout.decode().strip() == tip
    expected = {_item(i): f"claim {i}\n" for i in range(1, 4)}
    assert repos.read() == expected
    assert RepoSet(root, git).read() == expected
    assert repos._check_git(scope) is None
    assert _fsck(git, scope) == 0
    # The next batch in that repository repacks it.
    assert repos.commit(batch_name(4, "0000abcd"), {_item(4): "claim 4\n"}, [], at=T0) is True
    assert len(repacks) == 2
    assert len(_packs(scope)) == 1
    assert _fsck(git, scope) == 0
    assert repos.read() == {**expected, _item(4): "claim 4\n"}


def test_every_file_is_synced_before_the_journal_goes(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, object]] = []
    real_durable = hivewise_git.repos.durable

    def recording_durable(target: int | Path, *, follow: bool = False) -> None:
        inode = os.fstat(target).st_ino if isinstance(target, int) else os.lstat(target).st_ino
        events.append(("sync", inode))
        real_durable(target, follow=follow)

    real_unlink = os.unlink

    def recording_unlink(path: Any, *, dir_fd: int | None = None) -> None:
        events.append(("unlink", str(path)))
        real_unlink(path, dir_fd=dir_fd)

    class RecordingGit(Git):
        def run(self, repo: Path, *args: str, **kwargs: Any) -> Any:
            events.append(("git", args[0]))
            return super().run(repo, *args, **kwargs)

    monkeypatch.setattr(hivewise_git.repos, "durable", recording_durable)
    monkeypatch.setattr(os, "unlink", recording_unlink)

    def recorded(root: Path) -> RepoSet:
        repos = RepoSet(root, RecordingGit(git.home))
        real_journal = repos._write_journal

        def journal(value: Any) -> None:
            events.append(("journal", value["phase"]))
            real_journal(value)

        monkeypatch.setattr(repos, "_write_journal", journal)
        return repos

    def sync(root: Path, path: str) -> tuple[str, int]:
        return ("sync", os.lstat(root / path if path else root).st_ino)

    root = _root(tmp_path)
    repos = recorded(root)
    assert repos.commit(NAME1, FIRST, [], at=T0, secret=SYNTHETIC_SECRET)
    j = events.index(("unlink", str(root / JOURNAL)))
    synced = {value for kind, value in events[:j] if kind == "sync"}
    for path in (KEY, ITEM, "records/keys", f"{SCOPE}/items", GENERATION, LOCAL):
        assert sync(root, path)[1] in synced, path
    m = events.index(("journal", "moving"))
    first_file = min(events.index(sync(root, KEY)), events.index(sync(root, ITEM)))
    for repo in ("", SCOPE):
        dot = f"{repo}/.git" if repo else ".git"
        for path in (f"{dot}/objects/pack", f"{dot}/objects", f"{dot}/HEAD", f"{dot}/config", repo):
            assert sync(root, path) in events[:m], path
        for path in (f"{dot}/refs/heads", dot):
            assert sync(root, path) in events[m:first_file], path
    # the ordering invariant (ruling M5b2-R12-1)
    s = events.index(("journal", "staging"))
    f = next(i for i in range(s + 1, len(events)) if events[i][0] == "git")
    assert sync(root, LOCAL) in events[s:f]
    u = events.index(("git", "update-ref"))
    assert m < u
    assert sync(root, LOCAL) in events[m:u]
    assert sync(root, SECRET) in events[:m]
    last = max(i for i, event in enumerate(events) if event[0] == "git")
    for path in (SCOPE, "records", ""):  # the parents of items/, records/keys/ and records/
        assert sync(root, path) in events[last:j], path
    # step 3: each directory step 2 made, and its parent, durable before the moving journal
    for path in ("scopes/team", "scopes", ""):
        assert sync(root, path) in events[:m], path
    # step 8: local/ durable after the generation's rename (which also makes step 7's rename of
    # local/secret.next durable) and before the journal goes
    g = events.index(sync(root, GENERATION))
    assert sync(root, LOCAL) in events[g + 1 : j]
    assert sync(root, LOCAL) in events[j + 1 :]
    # a loose-object directory present at the batch is synced
    scope = root / SCOPE
    loose = git.run(scope, "hash-object", "-w", "--stdin", stdin=b"loose object\n")
    fan_out = f"{SCOPE}/.git/objects/{loose.stdout.decode().strip()[:2]}"
    events.clear()
    other = f"{SCOPE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md"
    assert repos.commit(NAME2, {other: "claim two\n"}, [], at=T0)
    m2 = events.index(("journal", "moving"))
    assert sync(root, fan_out) in events[:m2]
    # a first open's batch, which writes only KEY
    root = _root(tmp_path, "kb2")
    events.clear()
    assert recorded(root).commit(NAME1, {KEY: "{}\n"}, [], at=T0)
    m = events.index(("journal", "moving"))
    for path in (".git/HEAD", ".git/config", ""):
        assert sync(root, path) in events[:m], path


def test_durable_flushes_the_drive_where_it_can(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[object, ...]] = []

    def fsync(fd: int) -> None:
        calls.append(("fsync", os.fstat(fd).st_ino))

    def fake_fcntl(fd: int, cmd: int, arg: int = 0) -> int:
        calls.append(("fcntl", os.fstat(fd).st_ino, cmd))
        return 0

    monkeypatch.setattr(hivewise_git.repos.os, "fsync", fsync)
    monkeypatch.setattr(hivewise_git.repos.fcntl, "fcntl", fake_fcntl)
    p = tmp_path / "f"
    p.write_text("x")
    with monkeypatch.context() as m:
        m.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
        durable(p)
        assert calls == [("fcntl", os.lstat(p).st_ino, 51)]
        calls.clear()
        durable(tmp_path)
        assert calls == [("fcntl", os.lstat(tmp_path).st_ino, 51)]
    calls.clear()
    with monkeypatch.context() as m:
        m.delattr(fcntl, "F_FULLFSYNC", raising=False)
        durable(p)
        assert calls == [("fsync", os.lstat(p).st_ino)]
    calls.clear()
    fd = os.open(p, os.O_RDONLY)
    try:
        durable(fd)
        assert [call[1] for call in calls] == [os.lstat(p).st_ino]
        os.fstat(fd)  # still open
    finally:
        os.close(fd)
    q = tmp_path / "q"
    q.symlink_to(p)
    with pytest.raises(OSError):
        durable(q)
    d = tmp_path / "d"
    d.mkdir()
    link = tmp_path / "l"
    link.symlink_to(d)
    with pytest.raises(OSError):
        durable(link)
    calls.clear()
    durable(link, follow=True)
    assert [call[1] for call in calls] == [os.lstat(d).st_ino]


@pytest.mark.parametrize("phase", ["staging", "moving"])
def test_recovery_makes_the_tree_equal_to_the_tip(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:  # Review Focus 2
    root = _root(tmp_path)
    scope = root / SCOPE
    repos = RepoSet(root, git)
    assert repos.commit(NAME1, FIRST, [], at=T0)
    journals: dict[str, dict[str, Any]] = {}
    real = repos._write_journal

    def keep(journal: Any) -> None:
        journals[journal["phase"]] = copy.deepcopy(dict(journal))
        real(journal)

    monkeypatch.setattr(repos, "_write_journal", keep)
    assert repos.commit(NAME2, {}, [ITEM], at=T0) is True
    tip = _head(git, scope)
    # the state a lost journal rename leaves: the refs moved, the tree stale
    (root / ITEM).parent.mkdir(mode=0o700)
    (root / ITEM).write_text("FORGOTTEN zebrafish claim\n")
    (root / ITEM).chmod(0o600)
    RepoSet(root, git)._write_journal(journals[phase])
    generation = RepoSet(root, git).generation()
    stale = ITEM in RepoSet(root, git).read()
    assert stale
    fresh = RepoSet(root, git)
    assert fresh.recover() is True
    assert ITEM not in fresh.read()
    assert not (root / ITEM).exists()
    assert not (root / ITEM).parent.exists()
    assert not (root / JOURNAL).exists()
    assert _head(git, scope) == tip
    assert fresh.generation() == generation + 1
    assert fresh.recover() is False


def test_a_staging_recovery_raises_the_generation_even_with_nothing_to_match(
    tmp_path: Path, git: Git
) -> None:  # ruling T4-2
    # a recovery killed after its match and before its bump leaves the tree equal to the tip;
    # run again, it changes no file, and must still raise the generation a reader watches
    root = _root(tmp_path)
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    files = RepoSet(root, git).read()
    heads = {repo: _head(git, repo) for repo in RepoSet(root, git).repositories()}
    journal = {
        "phase": "staging",
        "batch": NAME2,
        "repos": {repo: {"old": None, "new": None, "made": False} for repo in ("", SCOPE)},
        "rewrite": False,
    }
    RepoSet(root, git)._write_journal(journal)
    generation = RepoSet(root, git).generation()
    fresh = RepoSet(root, git)
    assert fresh.recover() is True
    assert fresh.read() == files  # nothing to match
    assert {repo: _head(git, repo) for repo in fresh.repositories()} == heads
    assert fresh.generation() == generation + 1
    assert not (root / JOURNAL).exists()
    assert fresh.recover() is False
    assert fresh.generation() == generation + 1


def test_a_file_error_quotes_no_path(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    repos = RepoSet(root, git)

    def failing(path: str, text: str) -> None:
        raise OSError(28, "x", "scopes/team/platform/items/zebrafish.md")

    monkeypatch.setattr(repos, "_write_file", failing)
    with pytest.raises(StoreError) as found:
        repos.commit(NAME1, {ITEM: "claim\n"}, [], at=T0)
    e = found.value
    assert str(e) == CANNOT_WRITE
    quoted = "zebrafish" in str(e) or "zebrafish" in repr(e)
    assert not quoted
    assert e.__cause__ is None
    assert e.__context__ is None
    assert RepoSet(root, git).recover() is True
    assert RepoSet(root, git).read()[ITEM] == "claim\n"


def _secret_of(root: Path) -> str:
    __tracebackhide__ = True
    return (root / SECRET).read_text()


def test_a_new_secret_lands_with_its_batch(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    assert RepoSet(root, git).commit(NAME1, {KEY: "{}\n"}, [], at=T0, secret=SYNTHETIC_SECRET)
    same = hmac.compare_digest(_secret_of(root), SYNTHETIC_SECRET)
    assert same
    assert stat.S_IMODE(os.lstat(root / SECRET).st_mode) == 0o600
    assert not (root / SECRET_NEXT).exists()
    # a crash before the refs move, after step 3
    repos = RepoSet(root, git)
    real = repos._write_journal
    calls: list[str] = []

    def crashing(journal: Any) -> None:
        calls.append(journal["phase"])
        if len(calls) == 2:
            raise _Crash
        real(journal)

    monkeypatch.setattr(repos, "_write_journal", crashing)
    with pytest.raises(_Crash):
        repos.commit(NAME2, {KEY: '{"k": 2}\n'}, [], at=T0, secret=OTHER_SECRET)
    assert (root / SECRET_NEXT).exists()
    assert _journal(root)["phase"] == "staging"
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

    with monkeypatch.context() as patched:
        patched.setattr(hivewise_git.repos, "durable", recording_durable)
        patched.setattr(os, "unlink", recording_unlink)
        assert RepoSet(root, git).recover() is True
    # ruling T4-1: the next secret's removal is durable before the journal's
    gone = events.index(("unlink", str(root / SECRET_NEXT)))
    unjournalled = events.index(("unlink", str(root / JOURNAL)))
    assert ("sync", os.lstat(root / LOCAL).st_ino) in events[gone + 1 : unjournalled]
    assert not (root / SECRET_NEXT).exists()
    kept = hmac.compare_digest(_secret_of(root), SYNTHETIC_SECRET)
    assert kept
    # a crash after the refs move
    crashing_git = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 1))
    with pytest.raises(_Crash):
        RepoSet(root, crashing_git).commit(
            NAME2, {KEY: '{"k": 2}\n'}, [], at=T0, secret=OTHER_SECRET
        )
    assert RepoSet(root, git).recover() is True
    moved = hmac.compare_digest(_secret_of(root), OTHER_SECRET)
    assert moved
    found = OTHER_SECRET.encode() in (root / SECRET).read_bytes()  # positive control
    assert found
    in_objects = any(
        secret.encode() in _objects(git, repo)
        for secret in (SYNTHETIC_SECRET, OTHER_SECRET)
        for repo in RepoSet(root, git).repositories()
    )
    assert not in_objects
    assert RepoSet(root, git).commit(NAME3, {}, [], at=T0, secret=SYNTHETIC_SECRET) is True
    back = hmac.compare_digest(_secret_of(root), SYNTHETIC_SECRET)
    assert back


def test_a_damaged_tree_is_a_fixed_phrase(
    tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:  # Review Focus 5
    root = _root(tmp_path)
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    canary = tmp_path / "canary"
    canary.write_text("zebrafish")
    stray = root / "records" / "keys" / "x.json"
    stray.symlink_to(canary)
    _damaged(RepoSet(root, git).read)
    stray.unlink()
    os.mkfifo(stray)
    with _within(5):
        _damaged(RepoSet(root, git).read)
    stray.unlink()
    stray.write_bytes(b"\xff\xfe")
    _damaged(RepoSet(root, git).read)
    stray.unlink()
    # a file over the cap; the cap leaves room for the .git files the walk reads
    with monkeypatch.context() as patched:
        patched.setattr(layout, "MAX_FILE_BYTES", 256)
        assert RepoSet(root, git).read() == FIRST  # control: the cap alone refuses nothing
        stray.write_bytes(b"a" * 257)
        _damaged(RepoSet(root, git).read)
    stray.unlink()
    # a linked scope directory
    scope = root / SCOPE
    outside = tmp_path / "outside-scope"
    shutil.copytree(scope, outside, symlinks=True)
    shutil.rmtree(scope)
    scope.symlink_to(outside)
    _damaged(RepoSet(root, git).read)
    _damaged(RepoSet(root, git).repositories)
    scope.unlink()
    os.rename(outside, scope)
    files = RepoSet(root, git).read()
    assert files == FIRST
    assert not any(".git" in path.split("/") or path.startswith("local/") for path in files)
    # a journal that does not parse
    (root / JOURNAL).write_text("zebrafish nonsense")
    _damaged(RepoSet(root, git).recover)
    # a journal naming a repository outside the store
    outside = tmp_path / "outside"
    _init(git, outside)
    git.run(outside, "update-ref", MAIN, _empty_commit(git, outside))
    before = {p: p.read_bytes() for p in (outside / ".git").rglob("*") if p.is_file()}
    journal = {
        "phase": "staging",
        "batch": NAME1,
        "repos": {"scopes/team/../../../outside": {"old": None, "new": None, "made": True}},
        "rewrite": False,
    }
    (root / JOURNAL).write_text(json.dumps(journal))
    _damaged(RepoSet(root, git).recover)
    assert {p: p.read_bytes() for p in (outside / ".git").rglob("*") if p.is_file()} == before
    (root / JOURNAL).unlink()
    # what a killed git leaves, in the repository whose ref did not move
    root = _root(tmp_path, "left")
    scope = root / SCOPE
    assert RepoSet(root, git).commit(NAME1, FIRST, [], at=T0)
    saved = _save_pack(git, scope)
    crashing = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 2))
    with pytest.raises(_Crash):
        RepoSet(root, crashing).commit(NAME2, SECOND, [], at=T0)
    journal = _journal(root)
    assert _head(git, scope) == journal["repos"][SCOPE]["old"]
    for relative, data in _LEFTOVERS:
        (scope / ".git" / relative).write_bytes(data)
    orphan = _plant_orphan(scope, saved, "ab" * 20)
    assert _idx_less(scope) != []
    repositories = RepoSet(root, git).repositories()

    def in_git() -> bool:
        return any(
            b"zebrafish" in p.read_bytes()
            for r in repositories
            for p in (r / ".git").rglob("*")
            if p.is_file()
        )

    planted = in_git()  # positive control
    assert planted
    assert RepoSet(root, git).read() == FIRST
    assert RepoSet(root, git).recover() is True
    for repo, entry in journal["repos"].items():
        assert _head(git, root / repo if repo else root) == entry["new"]
    assert not any(os.path.lexists(scope / ".git" / relative) for relative, _ in _LEFTOVERS)
    assert not orphan.exists()
    assert all(_idx_less(r) == [] for r in repositories)
    left = in_git()
    assert not left


@pytest.mark.parametrize(
    "plant", [plant for _, plant in _HAND_LEFT], ids=[name for name, _ in _HAND_LEFT]
)
def test_a_damaged_tree_is_a_fixed_phrase_hand_left(
    tmp_path: Path, git: Git, plant: Plant
) -> None:  # Review Focus 1 and 5; ruling PF-6
    root = _root(tmp_path)
    scope = root / SCOPE
    first = RepoSet(root, git)
    assert first.commit(NAME1, FIRST, [], at=T0)
    heads = (_main_of(root), _main_of(scope))
    files = RepoSet(root, git).read()
    assert files == FIRST
    planted = plant(git, scope, heads[1])
    kept = planted.read_bytes()
    for action in (RepoSet(root, git).read, RepoSet(root, git).repositories):
        _damaged(action)
    _damaged(lambda: first.commit(NAME2, {ITEM: "claim two\n"}, [], at=T0))
    assert (_main_of(root), _main_of(scope)) == heads
    assert not (root / JOURNAL).exists()
    assert planted.read_bytes() == kept
    assert not (tmp_path / "hook-ran").exists()


# --- pins: the root records each scope's commit (U2-1) ---------------------------------------


def _scope_names(repos: RepoSet) -> list[str]:
    """Every scope repository's name, as `repo_of` gives it."""
    return [str(repo.relative_to(repos.root)) for repo in repos.repositories()[1:]]


def _pins_hold(repos: RepoSet, git: Git) -> None:
    """The invariant: the root pins every scope repository at its tip, as git links only."""
    root = repos.root
    scopes = _scope_names(repos)
    assert scopes  # control: there is a scope to pin
    assert repos.pins() == {name: repos.tip(name) for name in scopes}
    listed = _listing(git, root, MAIN)
    assert sorted(path for _, _, _, path in listed if path.startswith("scopes/")) == scopes
    for mode, kind, _, path in listed:
        if path.startswith("scopes/"):
            assert (mode, kind) == ("160000", "commit"), path
        else:
            assert (mode, kind) == ("100644", "blob"), path
    raw = git.run(root, "ls-tree", "-r", "-z", MAIN).stdout.split(b"\0")
    assert all(record.startswith(b"160000 commit ") for record in raw if b"\tscopes/" in record)
    assert all(path.startswith("records/") for path in repos._files_of(""))
    assert repos._match_tip(root) is False
    assert _fsck(git, root) == 0


def test_the_root_pins_every_scope_after_every_batch(repos: RepoSet, git: Git) -> None:
    root = repos.root
    assert repos.pins() == {}  # no .git yet
    assert repos.commit(NAME1, {ITEM: "claim one\n"}, [], at=T0) is True
    _pins_hold(repos, git)
    assert len(_commits(git, root)) == 1  # a commit in the root, which wrote no records/ file
    assert repos._files_of("") == {}
    assert repos.pins() == {SCOPE: _head(git, root / SCOPE)}
    assert repos.commit(NAME2, PINNED, [], at=T0) is True
    _pins_hold(repos, git)
    assert set(repos.pins()) == {FINANCE, SCOPE}
    assert repos.commit(NAME3, {}, [ITEM], at=T0) is True  # a rewrite
    _pins_hold(repos, git)
    assert len(_commits(git, root)) == 1
    assert _message(git, root, _commits(git, root)[0]) == f"rewrite {NAME3}\n"
    assert repos.read() == PINNED


def test_a_crash_at_any_call_keeps_the_pins_true(tmp_path: Path, git: Git) -> None:
    class RecordingGit(Git):
        def __init__(self, home: Path) -> None:
            super().__init__(home)
            self.calls: list[tuple[Path, tuple[str, ...]]] = []

        def run(self, repo: Path, *args: str, **kwargs: Any) -> Any:
            self.calls.append((repo, args))
            return super().run(repo, *args, **kwargs)

    def batch_one(name: str) -> Path:
        root = _root(tmp_path, name)
        assert RepoSet(root, git).commit(NAME1, {ITEM: "claim one\n"}, [], at=T0)
        return root

    recording = RecordingGit(git.home)
    assert RepoSet(batch_one("recorded"), recording).commit(NAME2, PINNED, [], at=T0)
    calls = recording.calls
    assert len(calls) > 5  # control
    outcomes: set[bool] = set()
    for i in range(len(calls)):
        cmd = calls[i][1][0]
        k = sum(1 for _, args in calls[: i + 1] if args[0] == cmd)
        for after in (False, True):
            root = batch_one(f"kb-{i}-{after}")
            crashing = CrashingGit(git.home, _Crash(), _crash_on(cmd, k), after=after)
            with pytest.raises(_Crash):
                RepoSet(root, crashing).commit(NAME2, PINNED, [], at=T0)
            RepoSet(root, Git(git.home)).recover()
            fresh = RepoSet(root, git)
            assert fresh.pins() == {name: fresh.tip(name) for name in _scope_names(fresh)}
            for repo in fresh.repositories():
                assert fresh._match_tip(repo) is False, (i, after, repo)
            files = fresh.read()
            present = {path in files for path in PINNED}
            assert len(present) == 1, (i, after)  # both there or both absent
            outcomes |= present
            assert not (root / JOURNAL).exists()
    assert outcomes == {True, False}


def _unlink(git: Git, root: Path) -> None:
    """Replace the root's main by a commit holding no link, as M5b-2a made it: its top level
    less `scopes`, which holds every link (mktree takes one level only)."""
    old = _head(git, root)
    assert old is not None
    top = git.run(root, "ls-tree", "-z", MAIN).stdout.split(b"\0")
    kept = b"".join(record + b"\0" for record in top if record and record[-7:] != b"\tscopes")
    tree = git.run(root, "mktree", "-z", stdin=kept).stdout.decode().strip()
    commit = git.run(root, "commit-tree", tree, "-p", old, "-m", "unlinked", at=T0)
    git.run(root, "update-ref", MAIN, commit.stdout.decode().strip(), old)


def test_a_store_made_before_pins_gains_its_links_at_its_next_batch(
    repos: RepoSet, git: Git
) -> None:
    root, platform, finance = repos.root, repos.root / SCOPE, repos.root / FINANCE
    assert repos.commit(NAME1, {ITEM: "claim one\n"}, [], at=T0)
    assert repos.commit(NAME2, PINNED, [], at=T0)
    _unlink(git, root)
    assert _names(git, root) == [KEY]  # only records
    assert repos.pins() == {}  # control: an M5b-2a root
    finance_tip = _head(git, finance)
    other = f"{SCOPE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md"
    assert repos.commit(NAME3, {other: "claim two\n"}, [], at=T0) is True
    assert repos.pins() == {SCOPE: _head(git, platform), FINANCE: finance_tip}
    _pins_hold(repos, git)
    _unlink(git, root)
    assert repos.pins() == {}
    commits = {repo: _commits(git, repo) for repo in (root, platform, finance)}
    assert repos.commit(batch_name(9, "0000abcd"), {}, (), at=T0) is True  # the links alone
    assert _commits(git, root)[1:] == commits[root]  # exactly one commit more
    assert _commits(git, platform) == commits[platform]
    assert _commits(git, finance) == commits[finance]
    assert repos.pins() == {SCOPE: _head(git, platform), FINANCE: finance_tip}
    _pins_hold(repos, git)
    linked = {repo: _commits(git, repo) for repo in (root, platform, finance)}
    generation = repos.generation()
    assert repos.commit(batch_name(10, "0000abcd"), {}, (), at=T0) is False
    assert {repo: _commits(git, repo) for repo in (root, platform, finance)} == linked
    assert repos.generation() == generation


def _plant_tip(git: Git, repo: Path, stream: bytes) -> None:
    """Run a stream through fast-import and move `main` to the commit it staged."""
    git.run(repo, "fast-import", "--quiet", "--done", "--force", stdin=stream)
    staged = git.run(repo, "rev-parse", STAGED).stdout.decode().strip()
    git.run(repo, "update-ref", MAIN, staged)
    git.run(repo, "update-ref", "--no-deref", "-d", STAGED)


def test_a_link_anywhere_else_is_damage(tmp_path: Path, git: Git) -> None:
    root = _root(tmp_path)
    scope = root / SCOPE
    repos = RepoSet(root, git)
    assert repos.commit(NAME1, FIRST, [], at=T0)
    assert repos._match_tip(root) is False  # control: a linked root is no damage
    commit = _head(git, scope)
    assert commit is not None
    assert repos.pins() == {SCOPE: commit}
    old = _head(git, root)
    _plant_tip(git, root, _stream(NAME2, T0, old, {}, (), "", links={"records/x": commit}))
    assert ("160000", "commit", commit, "records/x") in _listing(git, root, MAIN)  # control
    _damaged(lambda: repos._match_tip(root))
    _damaged(repos.pins)
    for path in ("scopes/team", f"{SCOPE}/items", "scopes/team/.x/y"):  # not scopes/<kind>/<n>
        assert old is not None
        git.run(root, "update-ref", MAIN, old)
        _plant_tip(git, root, _stream(NAME2, T0, old, {}, (), "", links={path: commit}))
        _damaged(lambda: repos._match_tip(root))
        _damaged(repos.pins)
    # a link in a scope repository
    assert old is not None
    git.run(root, "update-ref", MAIN, old)
    assert repos._match_tip(root) is False
    link = {f"{SCOPE}/items/x": commit}
    _plant_tip(git, scope, _stream(NAME2, T0, commit, {}, (), SCOPE, links=link))
    assert ("160000", "commit", commit, "items/x") in _listing(git, scope, MAIN)  # control
    _damaged(lambda: repos._match_tip(scope))
    git.run(scope, "update-ref", MAIN, commit)
    assert repos._match_tip(scope) is False
    # a 120000 entry in the root, refused as before
    stream = _stream(NAME2, T0, old, {"records/y": b"target"}, (), "")
    assert stream.count(b"M 100644 ") == 1
    _plant_tip(git, root, stream.replace(b"M 100644 ", b"M 120000 "))
    assert ("120000", "blob") in [entry[:2] for entry in _listing(git, root, MAIN)]  # control
    _damaged(lambda: repos._match_tip(root))
    _damaged(repos.pins)


def test_descends_is_true_only_for_an_ancestor(repos: RepoSet, git: Git) -> None:
    assert repos.commit(NAME1, {ITEM: "claim one\n"}, [], at=T0)
    a = repos.tip(SCOPE)
    other = f"{SCOPE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md"
    assert repos.commit(NAME2, {other: "claim two\n"}, [], at=T0)
    b = repos.tip(SCOPE)
    assert a is not None and b is not None and a != b
    assert repos.descends(SCOPE, a, b) is True
    assert repos.descends(SCOPE, a, a) is True
    assert repos.descends(SCOPE, b, a) is False
    assert repos.commit(NAME3, {}, [ITEM], at=T0) is True  # a rewrite
    c = repos.tip(SCOPE)
    assert c is not None and c not in (a, b)
    gone = git.run(repos.root / SCOPE, "cat-file", "-e", a, ok=(0, 1, 128)).returncode
    assert gone != 0  # control: a's object is gone, so merge-base exits 128
    assert repos.descends(SCOPE, a, c) is False
    assert repos.descends(SCOPE, c, a) is False
    assert repos.tip(SCOPE) == c == _head(git, repos.root / SCOPE)
    assert repos.tip("") == _head(git, repos.root)
    assert repos.tip("scopes/team/nowhere") is None


def test_rewrote_since_reads_the_backlog(repos: RepoSet, git: Git) -> None:  # Task 10
    assert repos.commit(NAME1, {ITEM: "claim one\n"}, [], at=T0)
    t1 = repos.tip("")
    assert repos.commit(NAME2, dict(PINNED), [], at=T0)  # an item in scopes/team/finance
    t2 = repos.tip("")
    assert t1 is not None and t2 is not None and t1 != t2
    assert repos.rewrote_since(t1) is False
    assert repos.rewrote_since(t2) is False
    # A base the walk never reaches: it ends at batch 1's parentless "batch <name>" commit.
    assert _message(git, repos.root, _commits(git, repos.root)[-1]) == f"batch {NAME1}\n"
    assert repos.rewrote_since("ab" * 20) is True
    # Batch 3 rewrites and deletes nothing: the shape of delete_vote's and edit_candidate's.
    platform = f"{SCOPE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md"
    assert repos.commit(NAME3, {platform: "claim three\n"}, [], at=T0, rewrite=True)
    t3 = repos.tip("")
    assert t3 is not None
    assert _message(git, repos.root, t3) == f"rewrite {NAME3}\n"  # control: a root commit
    assert repos.rewrote_since(t2) is True
    name4 = batch_name(4, "0000abcd")
    assert repos.commit(name4, {KEY: '{"k": 4}\n'}, [], at=T0)  # a plain write on top
    assert repos.rewrote_since(t3) is False
    assert repos.rewrote_since(t2) is True

    class RecordingGit(Git):
        def __init__(self, home: Path) -> None:
            super().__init__(home)
            self.calls: list[tuple[Path, tuple[str, ...]]] = []

        def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
            self.calls.append((repo, args))
            return super().run(repo, *args, **kwargs)

    for base, expected in ((t3, False), (t2, True), ("ab" * 20, True)):
        recording = RecordingGit(git.home)
        assert RepoSet(repos.root, recording).rewrote_since(base) is expected
        assert len(recording.calls) == 1  # exactly one git command
        assert recording.calls[0][0] == repos.root and recording.calls[0][1][0] == "rev-list"
