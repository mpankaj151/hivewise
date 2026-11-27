"""Recovery (Task 12): a clone killed at any git call of a clone, a push, a pull or a rewrite is
whole at its next open.

Each test builds its fixture once, with every store closed, and records the operation's git
calls on a fresh copy of it (`_calls`): every call of the store's own runner (`git`) and of the
remote's (`remote_git`), each given as the reopen's. Then, for each of those calls, before it
and after it, a fresh copy runs the operation again with a `CrashingGit` in that runner's place
firing at that call (`_killed`), and the copy is checked, before any reopen and once every clone
has opened again and synced (`_whole`). Every store runs the real `durable` and the real
`GIT_OPTIONS`.
"""

import os
import re
import shutil
import stat
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.git
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable.layout import BATCH_NAME, META, meta_from, names_from, snapshot_from
from hivewise_core.records import AuditEvent
from hivewise_core.schema import Item, Scope
from hivewise_core.store import StoreSnapshot
from hivewise_core.testing.factories import SOLO, T0, FakeClock, make_item
from hivewise_git.git import Git, GitError
from hivewise_git.remote import PUSH, RemoteSet
from hivewise_git.repos import JOURNAL, LOCAL, MAIN, RepoSet, repo_of
from hivewise_git.store import GitStore, SyncState
from hivewise_git.testing import (
    CrashingGit,
    _bare_main_of,
    _bare_repositories,
    _clones,
    _Crash,
    _crash_on,
    _held,
    _journal,
    _offline,
    _remote_held,
    _secret_of,
)

MARK = "FORGOTTEN zebrafish claim"
RUNNERS = ("git", "remote_git")
PLATFORM = Scope(kind="team", id="platform")
FINANCE = Scope(kind="team", id="finance")  # a scope the fixtures' remotes do not hold yet
ZETA = Scope(kind="team", id="zeta")  # sorts after PLATFORM, so a push stages it last

Calls = list[tuple[str, tuple[str, ...]]]


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder(16)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


class RecordingGit(Git):
    """A recording Git whose calls also go, named by `runner`, into one list shared with the
    other runner, so the two runners' calls keep their order."""

    def __init__(self, home: Path, runner: str, log: Calls) -> None:
        super().__init__(home)
        self.calls: list[tuple[Path, tuple[str, ...]]] = []
        self.runner = runner
        self.log = log

    def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
        self.calls.append((repo, args))
        self.log.append((self.runner, args))
        return super().run(repo, *args, **kwargs)


class HookedGit(Git):
    """A Git that runs `hook(repo, args)` after each of its calls."""

    def __init__(self, home: Path, hook: Callable[[Path, tuple[str, ...]], None]) -> None:
        super().__init__(home)
        self.hook = hook

    def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
        done = super().run(repo, *args, **kwargs)
        self.hook(repo, args)
        return done


def _ingest(store: GitStore, item: Item) -> None:
    """One insert in a batch with an audit row that names no item, which is filed in
    `records/`: so the batch touches the item's scope and `records/`."""
    with store.batch():
        store.insert([item], actor="ingest")
        store.append_audit(
            AuditEvent(time=T0, actor="ingest", on_behalf_of=None, action="ingest", item_id=None)
        )


# --- the operation and its copies ------------------------------------------------------------


@dataclass(frozen=True)
class _Operation:
    """What a test kills: clone `clone` reopened (without its remote when `offline`, so the
    open's own synchronise lands nothing), then `act` on it; with no `act`, the open itself."""

    clone: int
    act: Callable[[GitStore], object] | None = None
    offline: bool = False


@dataclass
class _Lab:
    """A test's fixture directory, and what every copy of it is opened with."""

    tmp_path: Path
    fixture: Path
    embedder: FakeEmbedder
    clock: FakeClock
    runs: Iterator[int] = field(default_factory=lambda: count(1))
    last: GitStore | None = None  # the store of the latest `run`, closed

    def copy(self) -> Path:
        """A fresh copy of the fixture, its links kept, so each clone's relative link names
        the copy's own remote."""
        top = self.tmp_path / f"run-{next(self.runs)}"
        shutil.copytree(self.fixture, top, symlinks=True)
        return top

    def open(self, top: Path, index: int, **runners: Git) -> GitStore:
        """Clone `index` of the copy `top` reopened at its copied path, with its link as its
        remote; a store with no commit yet passes the first clone's secret."""
        __tracebackhide__ = True
        root = top / f"kb-{index}"
        secret = None if os.path.lexists(root / META) else _secret_of(top / "kb-0")
        return GitStore(
            root,
            self.embedder,
            clock=self.clock,
            remote=top / f"remote-{index}",
            clone_secret=secret,
            **runners,
        )

    def run(
        self, top: Path, op: _Operation, opened: Callable[[], None] = lambda: None, **runners: Git
    ) -> GitStore:
        """The operation on the copy `top`, `opened` called between the reopen and the act (not
        at all when the open is the operation); the store, closed however the operation ends."""
        if op.offline:
            with _offline(top, op.clone):
                store = self.open(top, op.clone, **runners)
        else:
            store = self.open(top, op.clone, **runners)
        self.last = store
        try:
            if op.act is not None:
                opened()
                op.act(store)
        finally:
            store.close()
        return store


def _lab(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    build: Callable[[list[GitStore]], None],
    count_: int = 2,
) -> _Lab:
    """The fixture: `testing._clones` under `tmp_path / "fixture"`, then `build` on its stores,
    then every store closed."""
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    stores = _clones(fixture, embedder, clock, count=count_)
    try:
        build(stores)
    finally:
        for store in stores:
            store.close()
    return _Lab(tmp_path, fixture, embedder, clock)


def _shown(top: Path, args: tuple[str, ...]) -> tuple[str, ...]:
    """A call's arguments as two runs of one operation share them: the copy's own path shown
    as `<top>`, each batch name as `<batch>` and each object id as `<oid>` (a batch draws its
    nonce afresh, so its commits differ from run to run)."""
    shown = []
    for arg in args:
        arg = re.sub(BATCH_NAME, "<batch>", arg.replace(str(top), "<top>"))
        shown.append(re.sub(r"[0-9a-f]{40}", "<oid>", arg))
    return tuple(shown)


def _calls(lab: _Lab, op: _Operation) -> tuple[Calls, dict[str, Counter[str]]]:
    """The (runner, args) of every git call the operation makes, and for each runner the
    Counter of the subcommands it ran before the operation (the reopen's calls; empty when the
    operation is the open itself), from a run with recording Gits as both git and remote_git
    of the reopen, on a fresh copy of the fixture."""
    top = lab.copy()
    log: Calls = []
    home = top / f"kb-{op.clone}" / LOCAL / "home"
    runners = {name: RecordingGit(home, name, log) for name in RUNNERS}
    start = [0]

    def opened() -> None:
        start[0] = len(log)

    lab.run(top, op, opened, git=runners["git"], remote_git=runners["remote_git"])
    before = {
        name: Counter(args[0] for runner, args in log[: start[0]] if runner == name)
        for name in RUNNERS
    }
    calls = [(runner, _shown(top, args)) for runner, args in log[start[0] :]]
    shutil.rmtree(top)
    return calls, before


def _kills(calls: Calls, runners: tuple[str, ...] = RUNNERS) -> Iterator[tuple[str, int, bool]]:
    """Every (runner, index, after) of `calls`: each call of `runners`, before it and after."""
    for index, (runner, _) in enumerate(calls):
        if runner in runners:
            for after in (False, True):
                yield runner, index, after


def _killed(
    lab: _Lab,
    op: _Operation,
    recorded: tuple[Calls, dict[str, Counter[str]]],
    runner: str,
    index: int,
    after: bool,
    error: BaseException | None = None,
) -> Path:
    """The operation on a fresh copy with a `CrashingGit(error)` (`_Crash` by default) as
    `runner`, given as the reopen's git= or remote_git=, firing before (or `after`) the call of
    that runner that `calls` lists at `index`, counted as the Global Constraints' shorthand
    says: that runner's calls of the same subcommand in `calls[: index + 1]`, plus its count
    before the operation. With `_Crash` the operation must raise it; with any other error it
    must return. The copy; `lab.last` is the store, closed."""
    calls, before = recorded
    command = calls[index][1][0]
    k = before[runner][command] + sum(
        1 for name, args in calls[: index + 1] if name == runner and args[0] == command
    )
    top = lab.copy()
    pick = _crash_on(command, k)
    fired: list[tuple[str, ...]] = []

    def when(n: int, repo: Path, args: tuple[str, ...]) -> bool:
        picked = pick(n, repo, args)
        if picked:
            fired.append(_shown(top, args))
        return picked

    home = top / f"kb-{op.clone}" / LOCAL / "home"
    crashing = CrashingGit(home, error if error is not None else _Crash(), when, after=after)
    reopened: list[dict[str, int]] = []

    def opened() -> None:
        reopened.append(dict(crashing.counts))

    kw: dict[str, Git] = {runner: crashing}
    if error is None:
        with pytest.raises(_Crash):
            lab.run(top, op, opened, **kw)
    else:
        lab.run(top, op, opened, **kw)
    # The kill fell on the very call `calls` lists, the reopen having made the calls it did.
    assert fired == [calls[index][1]]
    if op.act is not None:
        assert reopened == [dict(before[runner])]
    return top


# --- reading a copy ----------------------------------------------------------------------------


def _phase(root: Path) -> str | None:
    if not os.path.lexists(root / JOURNAL):
        return None
    phase: str = _journal(root)["phase"]
    return phase


def _stood(root: Path, git: Git, before: str | None) -> bool:
    """Read from the killed clone's directory after the kill and before any reopen: its
    journal's phase is "moving", or there is none and the root's tip is not `before`."""
    phase = _phase(root)
    if phase is not None:
        return phase == "moving"
    return RepoSet(root, git).tip("") != before


def _scope_tips(repos: RepoSet) -> dict[str, str | None]:
    """Each scope repository of the store by name, with its `main`."""
    named = [
        directory.relative_to(repos.root).as_posix()
        for directory in repos.repositories()
        if directory != repos.root
    ]
    return {name: repos.tip(name) for name in sorted(named)}


def _remote_tree(remote: Path, git: Git) -> dict[str, str]:
    """The remote's whole tree: the files of its root's `main` and of each scope it pins,
    read inside the remote's lock; {} with no root."""
    found = RemoteSet(remote, git)
    files: dict[str, str] = {}
    with found.held():
        root = found.tip("")
        if root is None:
            return files
        for repo, tip in sorted({"": root, **found.pins(root)}.items()):
            ids = found.tree_ids(repo, tip)
            texts = found.texts(repo, sorted(set(ids.values())))
            files.update({path: texts[oid] for path, oid in ids.items()})
    return files


def _unnamed(files: dict[str, str]) -> set[tuple[str, str]]:
    """Each file as (path, text), its batch name in the path shown as `<batch>`: a batch run
    again on another copy draws another nonce for its audit file's name."""
    return {(re.sub(BATCH_NAME, "<batch>", path), text) for path, text in files.items()}


def _holds(files: dict[str, str], batch: dict[str, str]) -> bool:
    """Whether `files` hold the batch: every one of its files or none, never part of it."""
    held = _unnamed(batch) & _unnamed(files)
    assert held in (set(), _unnamed(batch)), "part of a batch"
    return bool(held)


def _no_fetch_head(top: Path) -> bool:
    return not any("FETCH_HEAD" in names for _, _, names in os.walk(top))


def _whole(lab: _Lab, top: Path, git: Git) -> StoreSnapshot:
    """Asserted after every kill: every clone opened again and synced; then every clone's tree
    parses and its root pins each scope at its tip; the remote's root pins every scope at that
    scope's `main`, no bare repository holds a ref but `main`, there is no `push.json`, no
    journal in any clone and no FETCH_HEAD anywhere; and a new clone of the remote opens with
    the first clone's snapshot, which is returned."""
    clones = sorted(int(path.name[3:]) for path in top.glob("kb-*") if path.name[3:].isdigit())
    stores: list[GitStore] = []
    try:
        for index in clones:
            stores.append(lab.open(top, index))
        for store in stores:
            assert store.sync() == SyncState(False, None, "ok")
        first = stores[0].snapshot()
        for store in stores[1:]:
            assert store.snapshot() == first
    finally:
        for store in stores:
            store.close()
    for index in clones:
        repos = RepoSet(top / f"kb-{index}", git)
        files = repos.read()
        assert meta_from(files) is not None
        snapshot_from(files)
        names_from(files)
        assert repos.pins() == _scope_tips(repos)
        assert not os.path.lexists(top / f"kb-{index}" / JOURNAL)
    remote = top / "remote"
    bare = _bare_repositories(remote)
    root = _bare_main_of(remote / "root")
    assert root is not None
    found = RemoteSet(remote, git)
    with found.held():
        pins = found.pins(root)
    assert pins == {
        path.relative_to(remote).as_posix(): _bare_main_of(path)
        for path in bare
        if path != remote / "root"
    }
    for path in bare:
        refs = git.run(path, "for-each-ref", "--format=%(refname)", bare=True).stdout.split()
        assert refs == [MAIN.encode()]
    assert not os.path.lexists(remote / PUSH)
    assert _no_fetch_head(top)
    fresh = GitStore(
        top / "kb-new",
        lab.embedder,
        clock=lab.clock,
        remote=remote,
        clone_secret=_secret_of(top / "kb-0"),
    )
    try:
        assert fresh.snapshot() == first
    finally:
        fresh.close()
    return first


def _written(lab: _Lab, op: _Operation) -> dict[str, str]:
    """The control run: the operation on a fresh copy with no kill, and every file it wrote in
    its clone's tree, by path, with its text."""
    top = lab.copy()
    repos = RepoSet(top / f"kb-{op.clone}", Git(top / "written-home"))
    before = repos.read()
    lab.run(top, op)
    after = repos.read()
    shutil.rmtree(top)
    return {path: text for path, text in after.items() if before.get(path) != text}


# --- the tests ---------------------------------------------------------------------------------


def test_a_clone_killed_at_any_step_is_a_whole_clone_or_none(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    def build(stores: list[GitStore]) -> None:
        stores[0].insert([make_item(claim="A claim the second directory clones.")], actor="ingest")

    lab = _lab(tmp_path, embedder, clock, build, count_=1)
    os.symlink("remote", lab.fixture / "remote-1")
    op = _Operation(clone=1)  # opening a second directory on the seeded remote
    tree = _remote_tree(lab.fixture / "remote", git)
    assert {repo_of(path) for path in tree} == {"", "scopes/team/platform"}  # the control
    recorded = _calls(lab, op)
    assert recorded[1] == {name: Counter() for name in RUNNERS}
    assert {runner for runner, _ in recorded[0]} == set(RUNNERS)
    outcomes: set[bool] = set()
    for runner, index, after in _kills(recorded[0]):
        top = _killed(lab, op, recorded, runner, index, after)
        kb1 = top / "kb-1"
        phase = _phase(kb1)
        landed = phase == "moving"
        if phase is None:
            files = RepoSet(kb1, git).read()
            assert files in ({}, tree)  # nothing landed, or a whole clone
            landed = files == tree
        log: Calls = []
        reopen = RecordingGit(kb1 / LOCAL / "home", "git", log)
        lab.open(top, 1, git=reopen).close()
        # The reopen is the whole clone, or clones again.
        assert any(args[0] == "fetch" for _, args in log) is not landed
        outcomes.add(landed)
        _whole(lab, top, git)
        shutil.rmtree(top)
    assert outcomes == {True, False}


def _push_fixture(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, git: Git
) -> tuple[_Lab, _Operation, dict[str, str], str | None]:
    """Two clones of one remote, both holding an item of PLATFORM; the operation is the first
    clone's insert of one item of FINANCE, which touches that scope and `records/`, its push
    included. With the batch's files (the control run's) and the first clone's root."""

    def build(stores: list[GitStore]) -> None:
        stores[0].insert([make_item(claim="Both clones hold this claim.")], actor="ingest")
        assert stores[1].sync() == SyncState(False, None, "ok")

    lab = _lab(tmp_path, embedder, clock, build)
    y = make_item(claim="The batch a push carries.", scope=FINANCE)
    op = _Operation(clone=0, act=lambda store: _ingest(store, y))
    batch = _written(lab, op)
    assert {repo_of(path) for path in batch} == {"", "scopes/team/finance"}  # the control
    return lab, op, batch, RepoSet(lab.fixture / "kb-0", git).tip("")


def test_a_push_killed_at_any_step_is_whole_after_the_next_sync(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    lab, op, batch, before = _push_fixture(tmp_path, embedder, clock, git)
    recorded = _calls(lab, op)
    assert {runner for runner, _ in recorded[0]} == set(RUNNERS)
    outcomes: set[bool] = set()
    for runner, index, after in _kills(recorded[0]):
        top = _killed(lab, op, recorded, runner, index, after)
        stood = _stood(top / "kb-0", git, before)
        if _phase(top / "kb-0") is None:
            assert _holds(RepoSet(top / "kb-0", git).read(), batch) is stood
        outcomes.add(stood)
        b = lab.open(top, 1)  # the second clone's sync comes first
        try:
            b.sync()
        finally:
            b.close()
        _holds(RepoSet(top / "kb-1", git).read(), batch)
        _whole(lab, top, git)  # the killed clone reopens, and each clone syncs
        for index_ in (0, 1):
            assert _holds(RepoSet(top / f"kb-{index_}", git).read(), batch) is stood
        assert _holds(_remote_tree(top / "remote", git), batch) is stood
        shutil.rmtree(top)
    assert outcomes == {True, False}


def test_a_push_that_fails_at_any_step_is_whole_after_the_next_sync(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # Review Focus 5
    lab, op, batch, _ = _push_fixture(tmp_path, embedder, clock, git)
    recorded = _calls(lab, op)
    outcomes: set[bool] = set()
    for runner, index, after in _kills(recorded[0], ("remote_git",)):
        command = recorded[0][index][1][0]
        top = _killed(lab, op, recorded, runner, index, after, GitError(command, 128))
        a = lab.last
        assert a is not None
        mine = RepoSet(top / "kb-0", git).tip("")
        assert _holds(RepoSet(top / "kb-0", git).read(), batch)  # the insert stands
        pushed = _bare_main_of(top / "remote" / "root") == mine
        state = a.sync_state()
        assert pushed or state == SyncState(True, None, "failed")
        outcomes.add(pushed)
        _whole(lab, top, git)
        for index_ in (0, 1):
            assert _holds(RepoSet(top / f"kb-{index_}", git).read(), batch)
        shutil.rmtree(top)
    assert outcomes == {True, False}


@pytest.mark.parametrize("cut", ["a_scope_directory_read_only", "the_remote_read_only_after_p6"])
def test_a_push_that_meets_an_os_error_is_all_or_nothing_after_settle(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, cut: str
) -> None:  # Review Focus 5; T6's review carry: an OSError, not a GitError, mid-push
    lab, _, _, _ = _push_fixture(tmp_path, embedder, clock, git)
    top = lab.copy()
    remote = top / "remote"
    old = _bare_main_of(remote / "root")
    y1 = make_item(claim="The push's first scope lands in staging.", scope=PLATFORM)
    y2 = make_item(claim="The push's last scope cannot be made.", scope=ZETA)
    if cut == "a_scope_directory_read_only":
        # P4 makes `scopes/team/zeta` after it has fetched `scopes/team/platform`.
        target = remote / "scopes" / "team"
        runner: Git = Git(top / "kb-0" / LOCAL / "home")
    else:
        target = remote
        fired: list[bool] = []

        def p6(repo: Path, args: tuple[str, ...]) -> None:
            if not fired and repo == top / "remote-0" / "root" and args[:1] == ("update-ref",):
                fired.append(True)  # the root's main has moved: the commit point
                target.chmod(0o500)

        runner = HookedGit(top / "kb-0" / LOCAL / "home", p6)
    a = lab.open(top, 0, remote_git=runner)
    try:
        if cut == "a_scope_directory_read_only":
            target.chmod(0o500)
        a.insert([y1, y2], actor="ingest")
    finally:
        target.chmod(0o700)
        a.close()
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    mine = RepoSet(top / "kb-0", git).tip("")
    assert a.sync_state() == SyncState(True, None, "failed")  # the write stands, unpushed
    if cut == "a_scope_directory_read_only":
        assert not os.path.lexists(remote / PUSH)  # undone at once, inside the push
    else:
        assert fired
        assert os.path.lexists(remote / PUSH)  # the root moved, so the journal is left
    found = RemoteSet(remote, git)
    with found.held():
        found.settle()
    assert not os.path.lexists(remote / PUSH)
    root = _bare_main_of(remote / "root")
    if cut == "a_scope_directory_read_only":
        assert root == old  # none of the push
        assert not os.path.lexists(remote / "scopes" / "team" / "zeta")
    else:
        assert root == mine  # the whole push
        with found.held():
            pins = found.pins(mine)
        assert pins == RepoSet(top / "kb-0", git).pins()
        for scope, pin in pins.items():
            assert _bare_main_of(remote / scope) == pin
    for path in _bare_repositories(remote):
        refs = git.run(path, "for-each-ref", "--format=%(refname)", bare=True).stdout.split()
        assert refs == [MAIN.encode()]
    a = lab.open(top, 0)  # the next open's standing: pushed, or found already pushed
    try:
        assert a.sync_state() == SyncState(False, None, "ok")
    finally:
        a.close()
    first = _whole(lab, top, git)  # the other clone reads a whole state
    ids = {item.core.id for item in first.items}
    assert {y1.core.id, y2.core.id} <= ids


def _pull_fixture(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, git: Git
) -> tuple[_Lab, _Operation, dict[str, str], str | None]:
    """Two clones holding an item of PLATFORM, then the first clone's insert of an item of
    FINANCE, which the second lacks; the operation is the second clone's sync(), reopened
    without its remote. With the files the pull writes and the second clone's root."""

    def build(stores: list[GitStore]) -> None:
        stores[0].insert([make_item(claim="Both clones hold this claim.")], actor="ingest")
        assert stores[1].sync() == SyncState(False, None, "ok")
        stores[1].close()
        _ingest(stores[0], make_item(claim="The batch a pull lands.", scope=FINANCE))

    lab = _lab(tmp_path, embedder, clock, build)
    op = _Operation(clone=1, act=lambda store: store.sync(), offline=True)
    pulled = _written(lab, op)
    assert {repo_of(path) for path in pulled} == {"", "scopes/team/finance"}  # the control
    return lab, op, pulled, RepoSet(lab.fixture / "kb-1", git).tip("")


def test_a_pull_killed_at_any_step_is_whole(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    lab, op, pulled, before = _pull_fixture(tmp_path, embedder, clock, git)
    recorded = _calls(lab, op)
    assert recorded[1]["remote_git"] == Counter()  # the reopen ran nothing in the remote
    assert {runner for runner, _ in recorded[0]} == set(RUNNERS)
    outcomes: set[bool] = set()
    for runner, index, after in _kills(recorded[0]):
        top = _killed(lab, op, recorded, runner, index, after)
        stood = _stood(top / "kb-1", git, before)
        if _phase(top / "kb-1") is None:
            assert _holds(RepoSet(top / "kb-1", git).read(), pulled) is stood
        outcomes.add(stood)
        _whole(lab, top, git)
        assert _holds(RepoSet(top / "kb-1", git).read(), pulled)
        shutil.rmtree(top)
    assert outcomes == {True, False}


def _rewrite_fixture(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, git: Git, *, forgotten: bool
) -> tuple[_Lab, Item]:
    """Two clones and their remote holding item x, whose claim is MARK (three controls); with
    `forgotten`, the first clone has then forgotten it, pushed, and the second has not pulled."""
    x = make_item(claim=MARK)

    def build(stores: list[GitStore]) -> None:
        stores[0].insert([x, make_item(claim="A claim the forget leaves.")], actor="ingest")
        assert stores[1].sync() == SyncState(False, None, "ok")
        if forgotten:
            stores[1].close()
            stores[0].forget(x.core.id, actor="p1")

    lab = _lab(tmp_path, embedder, clock, build)
    fixture = lab.fixture
    held = [_held(fixture / f"kb-{i}", git, MARK) for i in (0, 1)]
    remote_held = _remote_held(fixture / "remote", git, MARK)
    if forgotten:
        assert held == [False, True]
        assert not remote_held
    else:
        assert held == [True, True]  # the three controls
        assert remote_held
    return lab, x


def _nowhere(top: Path, git: Git) -> bool:
    """Whether MARK is in no numbered clone of the copy (`kb-<n>`) and not at its remote.
    `kb-new` is left out: `_whole` clones it from the remote just before, and nothing writes
    to it after, so all it holds came from the remote, which `_remote_held` reads whole."""
    return not any(_held(path, git, MARK) for path in top.glob("kb-[0-9]*")) and not _remote_held(
        top / "remote", git, MARK
    )


def test_a_rewrite_killed_at_any_step_leaves_the_text_nowhere_in_the_end(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    lab, x = _rewrite_fixture(tmp_path, embedder, clock, git, forgotten=False)
    before = RepoSet(lab.fixture / "kb-0", git).tip("")
    op = _Operation(clone=0, act=lambda store: store.forget(x.core.id, actor="p1"))
    recorded = _calls(lab, op)
    outcomes: set[bool] = set()
    for runner, index, after in _kills(recorded[0]):
        top = _killed(lab, op, recorded, runner, index, after)
        stood = _stood(top / "kb-0", git, before)
        outcomes.add(stood)
        _whole(lab, top, git)  # every clone reopened and synced
        if stood:
            assert _nowhere(top, git)
        else:
            held = [_held(top / f"kb-{i}", git, MARK) for i in (0, 1)]
            assert held == [True, True]
            assert _remote_held(top / "remote", git, MARK)
            a = lab.open(top, 0)  # the forget repeated on the killed clone
            try:
                a.forget(x.core.id, actor="p1")
            finally:
                a.close()
            b = lab.open(top, 1)  # and the other synced
            try:
                assert b.sync() == SyncState(False, None, "ok")
                assert b.get(x.core.id, SOLO) is None
            finally:
                b.close()
            shutil.rmtree(top / "kb-new")
            assert _nowhere(top, git)
        shutil.rmtree(top)
    assert outcomes == {True, False}


def test_a_pulled_rewrite_killed_at_any_step_leaves_the_text_nowhere(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    lab, x = _rewrite_fixture(tmp_path, embedder, clock, git, forgotten=True)
    before = RepoSet(lab.fixture / "kb-1", git).tip("")
    op = _Operation(clone=1, act=lambda store: store.sync(), offline=True)
    recorded = _calls(lab, op)
    outcomes: set[bool] = set()
    for runner, index, after in _kills(recorded[0]):
        top = _killed(lab, op, recorded, runner, index, after)
        outcomes.add(_stood(top / "kb-1", git, before))
        first = _whole(lab, top, git)
        assert x.core.id not in {item.core.id for item in first.items}
        assert _nowhere(top, git)
        shutil.rmtree(top)
    assert outcomes == {True, False}
