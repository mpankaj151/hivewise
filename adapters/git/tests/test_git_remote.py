import errno
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.git
import hivewise_git.lock
import hivewise_git.remote
from hivewise_core.errors import StoreError
from hivewise_core.portable.layout import batch_name
from hivewise_core.testing.factories import T0
from hivewise_git.git import REMOTE_STAGED, ZERO, Git
from hivewise_git.lock import StoreLock
from hivewise_git.remote import LOCK, REMOTE_LOCKED, REMOTE_UNREACHABLE, RemoteSet
from hivewise_git.repos import (
    BARE_RULES,
    LOCAL_RULES,
    MAIN,
    REMOTE_DAMAGED,
    RepoSet,
    _Damaged,
    allowed,
    repo_of,
)
from hivewise_git.testing import (
    _BARE_HAND_LEFT,
    Plant,
    _bare,
    _bare_main_of,
    _bare_repositories,
    _root,
    _within,
)

NAME1, NAME2 = (batch_name(i, "0000abcd") for i in (1, 2))
KEY = "records/keys/k1.json"
PLATFORM = "scopes/team/platform"
FINANCE = "scopes/team/finance"
ITEM = f"{PLATFORM}/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"  # test_git_repos.py's, repeated
FINANCE_ITEM = f"{FINANCE}/items/01ARZ3NDEKTSV4RRFFQ69G5FB1.md"
FIRST = {ITEM: "platform claim\n", KEY: '{"key": 1}\n'}
SECOND = {FINANCE_ITEM: "finance claim\n"}


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def remote_git(tmp_path: Path) -> Git:
    return Git(tmp_path / "remote-home")


@pytest.fixture
def remote(tmp_path: Path, remote_git: Git) -> RemoteSet:
    path = tmp_path / "remote"
    path.mkdir()
    path.chmod(0o700)
    return RemoteSet(path, remote_git)


class RecordingGit(Git):
    def __init__(self, home: Path) -> None:
        super().__init__(home)
        self.calls: list[tuple[Path, tuple[str, ...]]] = []

    def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
        self.calls.append((repo, args))
        return super().run(repo, *args, **kwargs)


def _land(git: Git, bare: Path, tip: str) -> None:
    """One `update-ref --stdin` in the bare repository: `main` to `tip` from nothing, and the
    staging ref the fetch wrote deleted."""
    script = (
        f"start\nupdate {MAIN} {tip} {ZERO}\noption no-deref\n"
        f"delete {REMOTE_STAGED}{tip}\nprepare\ncommit\n"
    )
    git.run(bare, "update-ref", "--stdin", stdin=script.encode(), bare=True)


def _seeded(tmp_path: Path, git: Git, remote: RemoteSet) -> RepoSet:
    """A store of two batches (ITEM and KEY; FINANCE_ITEM), each repository then mirrored into
    the remote by hand, with the remote's own runner."""
    store = RepoSet(_root(tmp_path), git)
    assert store.commit(NAME1, FIRST, [], at=T0)
    assert store.commit(NAME2, SECOND, [], at=T0)
    for repo in ("", FINANCE, PLATFORM):
        tip = store.tip(repo)
        assert tip is not None
        source = store.root if repo == "" else store.root / repo
        bare = _bare(remote.git, remote.directory(repo))
        remote.git.fetch(bare, source, f"+refs/heads/main:{REMOTE_STAGED}{tip}", bare=True)
        _land(remote.git, bare, tip)
    return store


def _blob_id(git: Git, repo: Path, text: str) -> str:
    return git.run(repo, "hash-object", "--stdin", stdin=text.encode()).stdout.decode().strip()


def _refused(action: Callable[[], object], phrase: str) -> None:
    with pytest.raises(StoreError) as caught:
        action()
    assert str(caught.value) == phrase


def _enter(remote: RemoteSet) -> None:
    with remote.held():
        pass


# --- the layout --------------------------------------------------------------------------------


def test_a_remote_maps_the_tree_both_ways(remote: RemoteSet) -> None:
    assert remote.directory("") == remote.root / "root"
    assert remote.directory(PLATFORM) == remote.root / "scopes" / "team" / "platform"
    for wrong in ("records", "scopes/team", "scopes/team/a/b", "scopes/../x", "root", "/x"):
        with pytest.raises(ValueError):
            remote.directory(wrong)
    assert remote.repositories() == []  # an empty remote holds none


# --- the lock ----------------------------------------------------------------------------------


def test_an_unreachable_remote_is_a_fixed_phrase(
    tmp_path: Path, remote_git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing"
    regular = tmp_path / "regular"
    regular.write_bytes(b"")
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    control = str(tmp_path) in str(missing)
    assert control  # the probe below finds the path when it is there
    for root in (missing, regular, dangling):
        remote = RemoteSet(root, remote_git)
        assert remote.reachable() is False
        with pytest.raises(StoreError) as caught:
            _enter(remote)
        quoted = str(tmp_path) in str(caught.value)
        assert not quoted
        assert str(caught.value) == REMOTE_UNREACHABLE
        assert remote.lock_fd() is None and remote.git.hold is None
    assert not os.path.lexists(tmp_path / "nowhere")
    assert regular.read_bytes() == b""

    # A root that is a link to a directory, with no lock file yet, and the real `durable`.
    target = tmp_path / "share"
    target.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(target)
    linked = RemoteSet(link, remote_git)
    assert linked.root == link
    assert linked.reachable() is True
    assert not os.path.lexists(target / LOCK)
    _enter(linked)
    _enter(linked)
    assert stat.S_ISREG(os.lstat(target / LOCK).st_mode)

    def no_locks(fd: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, f"no locks at {tmp_path}")

    monkeypatch.setattr(hivewise_git.lock.fcntl, "flock", no_locks)
    with pytest.raises(StoreError) as caught:
        _enter(linked)
    quoted = str(tmp_path) in str(caught.value)
    assert not quoted
    assert str(caught.value) == REMOTE_UNREACHABLE
    assert linked.lock_fd() is None and linked.git.hold is None


def test_reachable_is_false_for_a_path_the_system_refuses(remote_git: Git) -> None:
    # A NUL in the path: `os.stat` raises ValueError, not OSError (M-4).
    refused = RemoteSet(Path("/srv/kb\x00"), remote_git)
    with pytest.raises(ValueError):
        os.stat(refused.root)  # the control: the system refuses the path with a ValueError
    assert refused.reachable() is False
    with pytest.raises(StoreError) as caught:
        _enter(refused)
    assert str(caught.value) == REMOTE_UNREACHABLE


def test_a_link_at_the_remotes_lock_is_damage(tmp_path: Path, remote: RemoteSet) -> None:
    # Ruling PF-11: a link where the lock file belongs fails closed.
    target = tmp_path / "elsewhere"
    target.write_bytes(b"kept\n")
    target.chmod(0o755)  # not the lock's 0600, so a chmod through a link would show
    directory = tmp_path / "a-directory"
    directory.mkdir()
    lock = remote.root / LOCK

    def symlink_to(path: Path) -> Callable[[], None]:
        return lambda: lock.symlink_to(path)

    for plant in (
        symlink_to(target),
        symlink_to(tmp_path / "never"),
        symlink_to(directory),
        lambda: os.link(target, lock),
    ):
        plant()
        _refused(lambda: _enter(remote), REMOTE_DAMAGED)
        assert remote.lock_fd() is None and remote.git.hold is None
        assert target.read_bytes() == b"kept\n"
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o755  # ruling T5-1: nothing changed
        assert not os.path.lexists(tmp_path / "never")
        assert os.listdir(directory) == []
        os.unlink(lock)
    _enter(remote)  # control: with the link gone the lock is taken
    assert stat.S_ISREG(os.lstat(lock).st_mode)


def test_the_remotes_lock_excludes_another_clone(
    tmp_path: Path, remote: RemoteSet, git: Git
) -> None:
    other = RemoteSet(remote.root, Git(tmp_path / "other-home"), lock_timeout=0)
    with _within(10):
        with remote.held():
            fd = remote.lock_fd()
            assert fd is not None and remote.git.hold == fd
            with pytest.raises(StoreError) as caught:
                _enter(other)
            assert str(caught.value) == REMOTE_LOCKED
            assert other.lock_fd() is None and other.git.hold is None
        with other.held():
            outer = other.lock_fd()
            with other.held():
                assert other.lock_fd() == outer is not None
            assert other.lock_fd() == outer
    mode = os.lstat(remote.root / LOCK).st_mode
    assert stat.S_ISREG(mode) and stat.S_IMODE(mode) == 0o600
    assert remote.lock_fd() is None and remote.git.hold is None
    assert other.lock_fd() is None and other.git.hold is None


def test_each_held_block_locks_the_directory_there_now(
    tmp_path: Path, remote: RemoteSet
) -> None:  # Review Focus 1
    _enter(remote)
    gone = tmp_path / "gone"
    os.rename(remote.root, gone)
    remote.root.mkdir(mode=0o700)
    old = StoreLock(gone / LOCK, timeout=0)
    try:
        with old.exclusive(), _within(10):
            _enter(remote)  # the old directory's holder does not block it
        assert os.listdir(remote.root) == [LOCK]
    finally:
        old.close()
    shutil.rmtree(remote.root)
    _refused(lambda: _enter(remote), REMOTE_UNREACHABLE)
    assert not os.path.lexists(remote.root)


def test_a_lock_timeout_is_read_when_the_lock_is_taken(
    tmp_path: Path, remote: RemoteSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hivewise_git.remote, "REMOTE_LOCK_TIMEOUT", 0.0)
    holder = RemoteSet(remote.root, Git(tmp_path / "holder-home"))
    with holder.held(), _within(5):
        _refused(lambda: _enter(remote), REMOTE_LOCKED)


def test_every_git_in_the_remote_holds_the_remotes_lock(
    tmp_path: Path, remote: RemoteSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bare(remote.git, remote.directory(""))  # so tip("") runs rev-parse
    seen: list[tuple[str, tuple[int, ...]]] = []
    real = hivewise_git.git.subprocess.Popen

    def recording(argv: list[str], **kwargs: Any) -> Any:
        command = next(arg for arg in argv[1:] if not arg.startswith("-") and "=" not in arg)
        seen.append((command, tuple(kwargs["pass_fds"])))
        return real(argv, **kwargs)

    spare = os.open(tmp_path / "spare", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        remote.git.also_hold = spare
        with remote.held():
            fd = remote.lock_fd()
            assert fd is not None and remote.git.hold == fd
            assert os.fstat(fd).st_ino == os.lstat(remote.root / LOCK).st_ino
            monkeypatch.setattr(hivewise_git.git.subprocess, "Popen", recording)
            assert remote.tip("") is None  # unborn
            monkeypatch.undo()
        assert seen == [("rev-parse", (fd, spare))]
    finally:
        remote.git.also_hold = None
        os.close(spare)
    assert remote.lock_fd() is None and remote.git.hold is None


# --- reads -------------------------------------------------------------------------------------


def test_tips_pins_and_files_read_the_remote(tmp_path: Path, git: Git, remote: RemoteSet) -> None:
    store = _seeded(tmp_path, git, remote)
    repositories = remote.repositories()
    assert repositories == ["", FINANCE, PLATFORM]
    files = store.read()
    for repo in repositories:
        tip = remote.tip(repo)
        assert tip is not None and tip == store.tip(repo)
        assert _bare_main_of(remote.directory(repo)) == tip
        expected = {
            path: _blob_id(git, store.root, text)
            for path, text in files.items()
            if repo_of(path) == repo
        }
        assert expected  # control: each repository holds a file
        assert remote.tree_ids(repo, tip) == expected
    root_tip = remote.tip("")
    assert root_tip is not None
    assert remote.pins(root_tip) == store.pins()
    assert set(store.pins()) == {FINANCE, PLATFORM}
    platform = remote.tip(PLATFORM)
    assert platform is not None
    item = remote.tree_ids(PLATFORM, platform)[ITEM]
    assert remote.texts(PLATFORM, [item]) == {item: FIRST[ITEM]}
    newest, oldest = git.run(store.root, "rev-list", MAIN).stdout.decode().split()
    unknown = "1" * 40
    for old, new in ((oldest, newest), (newest, oldest), (newest, newest), (unknown, newest)):
        assert remote.descends("", old, new) == store.descends("", old, new)
    assert remote.descends("", oldest, newest) is True
    assert remote.descends("", newest, oldest) is False
    assert remote.descends("", unknown, newest) is False
    for wrong in ("main", "-h", f"{newest}\n"):
        with pytest.raises(ValueError):
            remote.descends("", wrong, newest)
        with pytest.raises(ValueError):
            remote.tree_ids("", wrong)
        with pytest.raises(ValueError):
            remote.pins(wrong)
        with pytest.raises(ValueError):
            remote.texts("", [wrong])
    assert remote.tip("scopes/team/nowhere") is None
    assert remote.descends("scopes/team/nowhere", oldest, newest) is False
    walked = _bare_repositories(remote.root)
    assert len(walked) == 3
    assert {remote.directory(repo) for repo in repositories} == set(walked)


@pytest.mark.parametrize(
    ("case", "plant"), _BARE_HAND_LEFT, ids=[case for case, _ in _BARE_HAND_LEFT]
)
def test_a_remote_the_adapter_did_not_make_is_refused_hand_left(
    tmp_path: Path, git: Git, remote: RemoteSet, case: str, plant: Plant
) -> None:  # Review Focus 2
    _seeded(tmp_path, git, remote)
    platform = remote.directory(PLATFORM)
    tip = _bare_main_of(platform)
    root_tip = _bare_main_of(remote.directory(""))
    assert tip is not None and root_tip is not None
    blob = remote.tree_ids(PLATFORM, tip)[ITEM]
    planted = plant(remote.git, platform, tip)
    assert os.path.lexists(planted)  # control: the entry is there
    recording = RecordingGit(remote.git.home)
    checked = RemoteSet(remote.root, recording)
    actions: list[Callable[[], object]] = [
        lambda: checked.tip(PLATFORM),
        lambda: checked.descends(PLATFORM, tip, tip),
        lambda: checked.tree_ids(PLATFORM, tip),
        lambda: checked.texts(PLATFORM, [blob]),
        checked.repositories,
    ]
    for action in actions:
        _refused(action, REMOTE_DAMAGED)
    assert recording.calls == []
    assert not (tmp_path / "hook-ran").exists()
    assert checked.tip("") == root_tip


def test_a_bare_repository_keeps_its_own_rules(tmp_path: Path, git: Git, remote: RemoteSet) -> None:
    fresh = _bare(git, tmp_path / "fresh")
    assert allowed(fresh, BARE_RULES) is None
    with pytest.raises(_Damaged):
        allowed(fresh, LOCAL_RULES)
    store = _seeded(tmp_path, git, remote)
    tip = store.tip(PLATFORM)
    assert tip is not None
    bare = _bare(git, tmp_path / "bare")
    git.fetch(bare, store.root / PLATFORM, f"+refs/heads/main:{REMOTE_STAGED}{tip}", bare=True)
    assert (bare / f"{REMOTE_STAGED}{tip}").is_file()  # control: the fetch's staging ref
    assert allowed(bare, BARE_RULES) is None
    _land(git, bare, tip)
    assert (bare / MAIN).is_file()
    assert allowed(bare, BARE_RULES) is None
    git.run(bare, "gc", "--prune=now", "--quiet", bare=True)
    assert (bare / "packed-refs").is_file() and not (bare / MAIN).exists()  # control: packed
    assert (bare / "refs" / "hivewise").is_dir()  # control: gc leaves it, empty
    assert allowed(bare, BARE_RULES) is None
    assert _bare_main_of(bare) == tip
    with pytest.raises(_Damaged):
        allowed(bare, LOCAL_RULES)
    assert allowed(store.root / ".git", LOCAL_RULES) is None  # control
    with pytest.raises(_Damaged):
        allowed(store.root / ".git", BARE_RULES)
    # A remote's repository after its own gc: the remote still reads.
    platform = remote.directory(PLATFORM)
    git.run(platform, "gc", "--prune=now", "--quiet", bare=True)
    assert (platform / "packed-refs").is_file()
    assert remote.tip(PLATFORM) == tip
    assert remote.repositories() == ["", FINANCE, PLATFORM]


@pytest.mark.parametrize(
    ("linked", "repo"),
    [
        ("scopes", PLATFORM),
        ("scopes/team", PLATFORM),
        ("scopes/team/platform", PLATFORM),
        ("root", ""),
    ],
)
def test_a_link_inside_the_remote_is_refused(
    tmp_path: Path, git: Git, remote: RemoteSet, linked: str, repo: str
) -> None:
    _seeded(tmp_path, git, remote)
    tip = _bare_main_of(remote.directory(repo))
    assert tip is not None
    through = tmp_path / "remote-link"
    through.symlink_to(remote.root)
    assert RemoteSet(through, remote.git).tip(repo) == tip  # control: the root may be a link
    moved = tmp_path / "moved"
    os.rename(remote.root / linked, moved)
    (remote.root / linked).symlink_to(moved)
    assert _bare_repositories(moved) and all(  # control: a whole bare repository behind it
        allowed(found, BARE_RULES) is None for found in _bare_repositories(moved)
    )
    recording = RecordingGit(remote.git.home)
    checked = RemoteSet(remote.root, recording)
    _refused(lambda: checked.tip(repo), REMOTE_DAMAGED)
    _refused(checked.repositories, REMOTE_DAMAGED)
    assert recording.calls == []
