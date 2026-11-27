"""A diverged clone (Task 10): its unpushed backlog is merged onto the remote's tip, checked
against the store's rules, and pushed; or the clone is made read-only until `kb store
reclone` (U2b-1).

Two clones from `testing._clones`; one is made to diverge with `testing._offline`, writing
while its remote is gone while the other writes and pushes. The rebase merges whole files
(decision 25), checks the merged state by the six rules of decision 26, and commits it onto the
remote's tips through the batch journal, its sync record riding in that journal (ruling
M5b2b-R15-1). A blocked clone still takes the export's own audit row (ruling M5b2b-R3-1).
"""

import json
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.git
import hivewise_git.repos
import hivewise_git.store
from hivewise_core.errors import StoreError
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable import layout
from hivewise_core.portable.archive import export_store
from hivewise_core.portable.layout import scope_dir
from hivewise_core.records import (
    AuditEvent,
    Dispute,
    Notice,
    NoticeKind,
    Person,
    Principal,
    TombstoneKind,
    keyed_hash,
)
from hivewise_core.schema import Item, Scope, Source, Status, content_hash, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.testing.factories import ALICE, SOLO, T0, FakeClock, make_item, make_key
from hivewise_git.git import Git, GitError
from hivewise_git.repos import CANNOT_WRITE, JOURNAL, LOCAL, MAIN, RepoSet
from hivewise_git.store import DIVERGED, GitStore, SyncState
from hivewise_git.sync import Sync, SyncFile, read_sync
from hivewise_git.testing import (
    CrashingGit,
    _bare_main_of,
    _bare_repositories,
    _clones,
    _Crash,
    _crash_on,
    _held,
    _objects,
    _offline,
    _refs,
    _remote_held,
    _secret_of,
)

MARK = "FORGOTTEN zebrafish claim"
PLATFORM = "scopes/team/platform"
PLANTED = "items/01ARZ3NDEKTSV4RRFFQ69G5FZZ.md"  # a path of the layout, holding no record
KEPT = "The kept text stays."
CLAIM = "Zebrafish key 7731 signs the deploy notes."  # a claim no other record holds
HAL = Person(person_id="p8", display_name="Hal")
IVY = Person(person_id="p7", display_name="Ivy")
CAROL = Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme")
ADMIN = Person(person_id="p0", display_name="Ada", admin=True)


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


def _pair(
    top: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack, **kw: Any
) -> tuple[GitStore, GitStore]:
    top.mkdir(exist_ok=True)
    a, b = _clones(top, embedder, clock, **kw)
    closing.callback(a.close)
    closing.callback(b.close)
    return a, b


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


def _diverge(
    top: Path,
    a: GitStore,
    b: GitStore,
    ours: Callable[[GitStore], object],
    theirs: Callable[[GitStore], object],
) -> None:
    """`ours(b)` with b's remote gone, then `theirs(a)`, which pushes."""
    with _offline(top, 1):
        ours(b)
    theirs(a)


def _recorded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, tuple[str, ...]]]:
    """Every git any runner runs from now on, by repository and arguments."""
    calls: list[tuple[Path, tuple[str, ...]]] = []
    real = Git.run

    def run(self: Git, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
        calls.append((repo, args))
        return real(self, repo, *args, **kwargs)

    monkeypatch.setattr(Git, "run", run)
    return calls


def _in_remote(top: Path, calls: list[tuple[Path, tuple[str, ...]]]) -> list[tuple[str, ...]]:
    """The calls run in a repository of the remote at `top / "remote"` (through any link)."""
    return [args for repo, args in calls if str(repo).startswith(str(top / "remote"))]


def _standings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every standing a `Sync` takes from now on."""
    seen: list[str] = []
    real = Sync.standing

    def standing(self: Sync) -> Any:
        found = real(self)
        seen.append(found)
        return found

    monkeypatch.setattr(Sync, "standing", standing)
    return seen


def _sources() -> list[Source]:
    return [Source(type="session", link="session://7", excerpt="merged", captured_at=T0)]


def _merge(store: GitStore, target: Item, name: str, claim: str) -> None:
    store.merge(
        target.core.id,
        name,
        _sources(),
        None,
        author=ALICE,
        content_hash=content_hash(claim, target.core.scope),
        actor="ingest",
    )


def _state(root: Path, git: Git) -> tuple[dict[str, str], dict[str, bytes], dict[str, list[str]]]:
    """The store's files, and each repository's objects and refs."""
    repos = RepoSet(root, git)
    objects = {str(r): _objects(git, r) for r in repos.repositories()}
    refs = {str(r): _refs(git, r) for r in repos.repositories()}
    return repos.read(), objects, refs


def _index_ids(root: Path) -> set[str]:
    connection = sqlite3.connect(f"file:{root / LOCAL / 'vectors.sqlite'}?mode=ro", uri=True)
    try:
        return {row[0] for row in connection.execute("SELECT id FROM vectors")}
    finally:
        connection.close()


def _bare_commits(git: Git, repo: Path) -> list[str]:
    return git.run(repo, "rev-list", MAIN, bare=True).stdout.decode().split()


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
    `path` with `text`, and a root commit pinning it (test_git_clones.py's recipe)."""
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


# --- the required test ----------------------------------------------------------------------


def _merged_offline(
    top: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> tuple[GitStore, GitStore, dict[str, Item]]:
    """Two clones holding targets T1 and T2; b, offline, inserts y and puts HAL in one batch
    and merges into T2; a inserts x and puts IVY in one batch and merges into T1, each pushed."""
    a, b = _pair(top, embedder, clock, closing)
    t1, t2 = make_item(claim="The first target."), make_item(claim="The second target.")
    a.insert([t1, t2], actor="ingest")
    b.sync()
    x, y = make_item(claim="The first clone's item."), make_item(claim="The second clone's item.")

    def ours(store: GitStore) -> None:
        with store.batch():
            store.insert([y], actor="ingest")
            store.put_person(HAL, actor="p0")
        _merge(store, t2, "b-merged", "The second clone merged this.")

    def theirs(store: GitStore) -> None:
        with store.batch():
            store.insert([x], actor="ingest")
            store.put_person(IVY, actor="p0")
        _merge(store, t1, "a-merged", "The first clone merged this.")

    _diverge(top, a, b, ours, theirs)
    return a, b, {"t1": t1, "t2": t2, "x": x, "y": y}


def _landed(store: GitStore, items: dict[str, Item]) -> None:
    for name in ("x", "y"):
        assert store.get(items[name].core.id, SOLO) is not None
    assert store.get_person("p8") == HAL and store.get_person("p7") == IVY
    t1, t2 = (store.get(items[n].core.id, SOLO) for n in ("t1", "t2"))
    assert t1 is not None and [m.item_id for m in t1.merged_sources] == ["a-merged"]
    assert t2 is not None and [m.item_id for m in t2.merged_sources] == ["b-merged"]


def test_two_clones_that_each_merged_offline_both_land(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = tmp_path / "remote"
    a, b, items = _merged_offline(tmp_path, embedder, clock, closing)
    theirs = _bare_main_of(remote / "root")
    standings = _standings(monkeypatch)
    assert b.sync() == SyncState(False, None, "ok")
    # Refused as a non-fast-forward (diverged), rebased, and the standing taken again.
    assert standings == ["diverged", "ahead"]
    monkeypatch.undo()
    a.sync()
    assert a.snapshot() == b.snapshot()
    _landed(a, items)
    _landed(b, items)
    assert _remote_tips(remote) == _tips(tmp_path / "kb-0") == _tips(tmp_path / "kb-1")
    parent = git.run(remote / "root", "rev-parse", f"{MAIN}^", bare=True).stdout.decode().strip()
    assert parent == theirs  # b's commit's parent at the remote is a's last commit


def test_audit_rows_of_two_clones_keep_one_order(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    a, b, _ = _merged_offline(tmp_path, embedder, clock, closing)
    b.sync()
    a.sync()
    rows = list(a.query_audit())
    assert rows == list(b.query_audit())
    assert any(row.action == "merge" for row in rows)  # control: both merges are there
    (tmp_path / "remote-2").symlink_to("remote")
    c = GitStore(
        tmp_path / "kb-2",
        embedder,
        clock=clock,
        remote=tmp_path / "remote-2",
        clone_secret=_secret_of(tmp_path / "kb-0"),
    )
    closing.callback(c.close)
    assert list(c.query_audit()) == rows


def test_a_scope_only_this_clone_holds_rebases_with_no_write(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # Task 10's `landing`: a repository the remote's root does not pin keeps ours
    remote, kb1, ops = tmp_path / "remote", tmp_path / "kb-1", "scopes/team/ops"
    a, b = _pair(tmp_path, embedder, clock, closing)
    a.insert([make_item(claim="Seed item.")], actor="ingest")
    b.sync()
    only_b = make_item(claim="Only b's scope holds this.", scope=Scope(kind="team", id="ops"))
    x = make_item(claim="a's item.")
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.insert([only_b], actor="ingest"),
        lambda s: s.insert([x], actor="ingest"),
    )
    assert ops not in _remote_tips(remote)  # the control: the remote has no such scope
    assert ops in RepoSet(kb1, git).pins()
    commits: list[tuple[list[str], list[str], list[str]]] = []
    real = RepoSet.commit

    def commit(self: RepoSet, name: str, writes: Any, deletes: Any, **kw: Any) -> bool:
        if kw.get("onto"):
            commits.append((sorted(writes), list(deletes), sorted(kw["onto"])))
        return real(self, name, writes, deletes, **kw)

    monkeypatch.setattr(RepoSet, "commit", commit)
    assert b.sync() == SyncState(False, None, "ok")
    monkeypatch.undo()
    # The rebase's one commit onto the fetched tips: nothing to write or delete, since what
    # lands is theirs where the remote's root pins a repository and ours elsewhere.
    assert commits == [([], [], ["", "scopes/team/platform"])]
    assert ops in RepoSet(kb1, git).pins()  # the root links the new scope
    a.sync()
    assert a.get(only_b.core.id, SOLO) is not None
    assert b.get(x.core.id, SOLO) is not None
    assert a.snapshot() == b.snapshot()
    assert _remote_tips(remote) == _tips(tmp_path / "kb-0") == _tips(kb1)
    assert ops in _remote_tips(remote)


# --- the conflict ---------------------------------------------------------------------------


def _trusted(top: Path, a: GitStore, b: GitStore) -> Item:
    """One item on both clones, then each sets its trust to its own value, b offline."""
    item = make_item(claim="Both clones change this record.")
    a.insert([item], actor="ingest")
    b.sync()
    _diverge(
        top,
        a,
        b,
        lambda s: s.update_state(item.core.id, trust=0.2, actor="p0"),
        lambda s: s.update_state(item.core.id, trust=0.9, actor="p0"),
    )
    return item


def test_one_record_changed_on_both_sides_blocks_and_drops_nothing(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, kb1 = tmp_path / "remote", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    item = _trusted(tmp_path, a, b)
    at_remote = _remote_tips(remote)
    assert at_remote == _tips(tmp_path / "kb-0")
    assert b.sync() == SyncState(True, "conflict", "ok")
    assert _remote_tips(remote) == at_remote  # the remote's tips are a's
    held = b.get(item.core.id, SOLO)
    assert held is not None and held.trust == 0.2  # b's value: nothing dropped
    before = _tips(kb1)
    with pytest.raises(StoreError) as refused:
        b.insert([make_item(claim="Refused while blocked.")], actor="ingest")
    assert str(refused.value) == DIVERGED
    assert _tips(kb1) == before
    assert b.snapshot().items  # reads work
    calls = _recorded(monkeypatch)
    assert b.sync() == SyncState(True, "conflict", "ok")
    assert _in_remote(tmp_path, calls) == []  # a second sync runs no git in the remote
    monkeypatch.undo()

    # The write's own synchronise, on a fresh pair split the same way.
    top = tmp_path / "w"
    a, b = _pair(top, embedder, clock, closing)
    _trusted(top, a, b)
    before = _tips(top / "kb-1")
    with pytest.raises(StoreError) as refused:
        b.insert([make_item(claim="Refused by its own synchronise.")], actor="ingest")
    assert str(refused.value) == DIVERGED
    assert read_sync(top / "kb-1").blocked == "conflict"
    assert _tips(top / "kb-1") == before


def test_a_vote_on_one_item_from_each_clone_conflicts(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # decision 25's cost, pinned
    a, b = _pair(tmp_path, embedder, clock, closing)
    v = make_item(claim="Both clones vote on this item.")
    a.insert([v], actor="ingest")
    b.sync()
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.record_vote(
            v.core.id, Principal(id="p1", person_id="p1", kind="human"), "helpful", actor="p1"
        ),
        lambda s: s.record_vote(
            v.core.id, Principal(id="p2", person_id="p2", kind="human"), "wrong", actor="p2"
        ),
    )
    assert b.sync() == SyncState(True, "conflict", "ok")


@pytest.mark.parametrize("case", ["conflict", "stale"])
def test_a_write_whose_block_cannot_be_recorded_commits_nothing(
    tmp_path: Path,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:  # final review I-2: the `blocked` mark is never dropped before a write
    kb1 = tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    if case == "conflict":
        _trusted(tmp_path, a, b)
    else:
        f, _ = _forgotten(tmp_path, a, b)
        _diverge(
            tmp_path,
            a,
            b,
            lambda s: s.insert([make_item(claim="Unpushed under a rewrite.")], actor="ingest"),
            lambda s: s.forget(f.core.id, actor="p1"),
        )
    real = hivewise_git.store.write_sync
    refused_marks: list[str] = []

    def failing(root: Path, state: SyncFile) -> None:
        if state.blocked is not None:  # only the mark fails: ENOSPC on its temporary file
            refused_marks.append(state.blocked)
            raise StoreError(CANNOT_WRITE)
        real(root, state)

    monkeypatch.setattr(hivewise_git.store, "write_sync", failing)
    before = _tips(kb1)
    z = make_item(claim="Never committed on a clone that must be read-only.")
    with pytest.raises(StoreError) as refused:
        b.insert([z], actor="ingest")
    assert refused_marks == [case]  # the control: the mark was tried, and failed
    assert str(refused.value) == DIVERGED
    assert _tips(kb1) == before
    assert b.get(z.core.id, SOLO) is None
    assert read_sync(kb1).blocked is None
    monkeypatch.undo()
    assert b.sync().blocked == case  # once the file can be written, the next sync marks it


# --- the export row a blocked clone takes (ruling M5b2b-R3-1) -------------------------------


def test_a_blocked_clone_takes_only_its_export_row(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, kb1 = tmp_path / "remote", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    a.put_person(ADMIN, actor="p0")
    b.sync()
    _trusted(tmp_path, a, b)
    assert b.sync() == SyncState(True, "conflict", "ok")
    before, files = _tips(kb1), RepoSet(kb1, git).read()
    at_remote = _remote_tips(remote)
    graph = ScopeGraph.from_persons(b.list_persons())
    assert graph.is_admin(ADMIN.person_id)  # control: the runner may export
    export_store(b, tmp_path / "A", runner=ADMIN.person_id, graph=graph, now=clock())
    assert (tmp_path / "A").exists()
    after = _tips(kb1)
    assert after[""] != before[""]  # the root moved
    assert {n: t for n, t in after.items() if n} == {n: t for n, t in before.items() if n}
    now = RepoSet(kb1, git).read()
    added = set(now) - set(files)
    assert {path: text for path, text in now.items() if path not in added} == files
    (path,) = added
    assert path.startswith("records/audit/") and path.endswith(".jsonl")
    (line,) = now[path].splitlines()
    assert json.loads(line)["event"]["action"] == "export"
    assert _remote_tips(remote) == at_remote  # never pushed
    assert b.sync_state() == SyncState(True, "conflict", "ok")
    calls = _recorded(monkeypatch)
    assert b.sync() == SyncState(True, "conflict", "ok")
    assert _in_remote(tmp_path, calls) == []
    monkeypatch.undo()

    def refused_export() -> None:
        b.append_audit(
            AuditEvent(
                time=clock(), actor="p0", on_behalf_of=None, action="refused_export", item_id=None
            )
        )

    def inside_a_batch() -> None:
        with b.batch():
            b.append_audit(
                AuditEvent(
                    time=clock(), actor="p0", on_behalf_of=None, action="export", item_id=None
                )
            )

    def insert() -> None:
        b.insert([make_item(claim="Refused while blocked.")], actor="ingest")

    for write in (refused_export, inside_a_batch, insert):
        held = _tips(kb1)
        with pytest.raises(StoreError) as refused:
            write()
        assert str(refused.value) == DIVERGED
        assert _tips(kb1) == held


def test_a_blocked_store_opens_without_a_commit(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # the carry: _link() runs at the open before rule 1's check and never commits
    kb1 = tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    _trusted(tmp_path, a, b)
    assert b.sync() == SyncState(True, "conflict", "ok")
    b.close()
    # A root whose pins are not its scopes' tips, so a linking batch would commit.
    old = git.run(kb1, "rev-parse", MAIN).stdout.decode().strip()
    top = git.run(kb1, "ls-tree", "-z", MAIN).stdout.split(b"\0")
    kept = b"".join(record + b"\0" for record in top if record and record[-7:] != b"\tscopes")
    tree = git.run(kb1, "mktree", "-z", stdin=kept).stdout.decode().strip()
    commit = git.run(kb1, "commit-tree", tree, "-p", old, "-m", "unlinked", at=T0)
    git.run(kb1, "update-ref", MAIN, commit.stdout.decode().strip(), old)
    assert RepoSet(kb1, git).pins() == {}  # control: the pins are stale
    before = _tips(kb1)
    calls = _recorded(monkeypatch)
    c = GitStore(kb1, embedder, clock=clock, remote=tmp_path / "remote-1")
    closing.callback(c.close)
    assert [args for _, args in calls if args[0] in ("fast-import", "update-ref")] == []
    assert _in_remote(tmp_path, calls) == []
    assert _tips(kb1) == before
    assert c.sync_state() == SyncState(True, "conflict", "ok")


# --- the rules ------------------------------------------------------------------------------


def test_an_item_signed_by_a_key_compromised_elsewhere_never_reaches_the_remote(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote = tmp_path / "remote"
    a, b = _pair(tmp_path, embedder, clock, closing)
    key = make_key("p1", public_key="Q" * 43)
    a.put_key(key, actor="p0")
    b.sync()
    assert b.get_key(key.key_id) is not None
    z = make_item(claim=CLAIM).replace(signature="c2lnbmVk", signer_key_id=key.key_id)

    def ours(store: GitStore) -> None:
        clock.now = T0 + timedelta(hours=1, minutes=30)
        store.insert([z], actor="ingest")
        held = store.get(z.core.id, SOLO)
        assert held is not None and held.status is Status.ACTIVE

    def theirs(store: GitStore) -> None:
        store.revoke_key(
            key.key_id,
            revoked_at=T0 + timedelta(hours=2),
            compromised_since=T0 + timedelta(hours=1),
            actor="p0",
        )

    _diverge(tmp_path, a, b, ours, theirs)
    state = b.sync()
    at_remote = _remote_held(remote, git, CLAIM)
    assert not at_remote
    assert _held(tmp_path / "kb-1", git, CLAIM)  # control: the text the probe looks for
    assert state == SyncState(True, "rules", "ok")
    a.sync()
    assert a.get(z.core.id, SOLO) is None
    (tmp_path / "remote-2").symlink_to("remote")
    c = GitStore(
        tmp_path / "kb-2",
        embedder,
        clock=clock,
        remote=tmp_path / "remote-2",
        clone_secret=_secret_of(tmp_path / "kb-0"),
    )
    closing.callback(c.close)
    assert c.get(z.core.id, SOLO) is None


def test_a_record_for_a_person_erased_offline_is_refused(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote = tmp_path / "remote"
    a, b = _pair(tmp_path, embedder, clock, closing)
    a.put_person(CAROL, actor="p0")
    b.sync()
    assert b.get_person("p3") == CAROL

    def ours(store: GitStore) -> None:
        assert store.delete_person("p3", actor="p0") is True
        assert store.is_erased("p3")

    def theirs(store: GitStore) -> None:
        notice = Notice(
            id=new_item_id(),
            recipient="p3",
            kind=NoticeKind.HELD,
            item_id=None,
            source_link=None,
            captured_at=None,
            created_at=clock(),
        )
        store.put_notice(notice, actor="p0")

    _diverge(tmp_path, a, b, ours, theirs)
    at_remote = _remote_tips(remote)
    assert b.sync() == SyncState(True, "rules", "ok")
    assert b.list_notices("p3") == []
    assert _remote_tips(remote) == at_remote


def _forgotten(top: Path, a: GitStore, b: GitStore) -> tuple[Item, Item]:
    f, t = make_item(claim=MARK), make_item(claim="The item that stays.")
    a.insert([f, t], actor="ingest")
    b.sync()
    return f, t


def _dispute(clock: FakeClock, item: Item) -> Dispute:
    return Dispute(
        id=new_item_id(),
        scope=str(item.core.scope),
        item_ids=[item.core.id],
        owner="p1",
        opened_at=clock(),
    )


def test_a_dispute_about_an_item_forgotten_offline_is_refused(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # ruling M5b2b-R4-1
    remote = tmp_path / "remote"
    a, b = _pair(tmp_path, embedder, clock, closing)
    f, _ = _forgotten(tmp_path, a, b)
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.forget(f.core.id, actor="p1"),
        lambda s: s.open_dispute(_dispute(clock, f), actor="p1"),
    )
    at_remote = _remote_tips(remote)
    assert b.sync() == SyncState(True, "rules", "ok")
    assert _remote_tips(remote) == at_remote
    assert b.get(f.core.id, SOLO) is None
    # Control, on a fresh pair: a's dispute names T. Step 3 accepts a dispute naming an id
    # the merged state lacks, so only the rule refuses the one above.
    top = tmp_path / "c"
    a, b = _pair(top, embedder, clock, closing)
    f, t = _forgotten(top, a, b)
    _diverge(
        top,
        a,
        b,
        lambda s: s.forget(f.core.id, actor="p1"),
        lambda s: s.open_dispute(_dispute(clock, t), actor="p1"),
    )
    assert b.sync() == SyncState(False, None, "ok")


def test_a_vote_on_an_item_forgotten_offline_is_refused(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # step 3's refusal
    remote, kb1 = tmp_path / "remote", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    f, _ = _forgotten(tmp_path, a, b)
    principal = Principal(id="p2", person_id="p2", kind="human")
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.forget(f.core.id, actor="p1"),
        lambda s: s.record_vote(f.core.id, principal, "helpful", actor="p2"),
    )
    at_remote = _remote_tips(remote)
    # merge_files keeps a's new votes file for F, and step 3's load_state refuses "a vote
    # for an item it does not hold".
    assert b.sync() == SyncState(True, "rules", "ok")
    assert _remote_tips(remote) == at_remote
    assert read_sync(kb1).blocked == "rules"
    with pytest.raises(StoreError) as refused:
        b.insert([make_item(claim="Refused while blocked.")], actor="ingest")
    assert str(refused.value) == DIVERGED


def test_a_claim_retracted_elsewhere_is_refused(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote = tmp_path / "remote"
    a, b = _pair(tmp_path, embedder, clock, closing)
    c = make_item(claim="A claim retracted on the other clone.")
    secret = _secret_of(tmp_path / "kb-0")

    def theirs(store: GitStore) -> None:
        clock.now = T0 + timedelta(hours=1)  # Tombstone.time is the store's clock
        stone = keyed_hash(secret, c.content_hash, "person:p1")
        store.put_tombstone(c.core.id, stone, TombstoneKind.RETRACTION)

    _diverge(tmp_path, a, b, lambda s: s.insert([c], actor="ingest"), theirs)
    assert b.sync() == SyncState(True, "rules", "ok")
    at_remote = _remote_held(remote, git, c.core.claim)
    assert not at_remote
    assert _held(tmp_path / "kb-1", git, c.core.claim)  # control


def test_an_approver_removed_elsewhere_is_refused(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote = tmp_path / "remote"
    a, b = _pair(tmp_path, embedder, clock, closing)
    candidate = make_item(Status.CANDIDATE, claim="A candidate Carol approves offline.")
    a.put_person(CAROL, actor="p0")
    a.put_candidate(candidate)
    b.sync()

    def ours(store: GitStore) -> None:
        approved = store.approve(candidate.core.id, "p3")
        store.insert([approved.replace(status=Status.ACTIVE)], actor="ingest")

    def theirs(store: GitStore) -> None:
        store.put_person(CAROL.model_copy(update={"teams": []}), actor="p0")

    _diverge(tmp_path, a, b, ours, theirs)
    at_remote = _remote_tips(remote)
    assert b.sync() == SyncState(True, "rules", "ok")
    assert _remote_tips(remote) == at_remote


# --- removals -------------------------------------------------------------------------------


def test_an_offline_forget_is_rebased_as_a_rewrite_and_pruned_everywhere(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote, kb0, kb1 = tmp_path / "remote", tmp_path / "kb-0", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    f, _ = _forgotten(tmp_path, a, b)
    in_a, in_b, in_remote = (
        _held(kb0, git, MARK),
        _held(kb1, git, MARK),
        _remote_held(remote, git, MARK),
    )
    assert in_a and in_b and in_remote  # three controls
    x = make_item(claim="Inserted while the other clone forgot.")
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.forget(f.core.id, actor="p1"),
        lambda s: s.insert([x], actor="ingest"),
    )
    assert b.sync() == SyncState(False, None, "ok")
    # Step 5's fetch of a's tip brought MARK's blob back into b; only the rewrite clean-up
    # removes it again.
    held = _held(kb1, git, MARK)
    assert not held
    at_remote = _remote_held(remote, git, MARK)
    assert not at_remote
    a.sync()
    held = _held(kb0, git, MARK)
    assert not held
    assert f.core.id not in _index_ids(kb0)
    secret = _secret_of(kb0)
    stone = keyed_hash(secret, f.content_hash, "person:p1")
    for store in (a, b):
        assert store.get(x.core.id, SOLO) is not None
        assert store.has_tombstone(stone) is not None
    assert len(_bare_commits(git, remote / "root")) == 1


@pytest.mark.parametrize("call", ["delete_vote", "edit_candidate"])
def test_an_offline_removal_that_deletes_no_file_is_rebased_as_a_rewrite(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
    call: str,
) -> None:
    # The two of decision 8's twelve REMOVERS whose batch changes a file and deletes none, so
    # only step 5's rule makes this rebase a rewrite.
    remote, kb0, kb1 = tmp_path / "remote", tmp_path / "kb-0", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    v = make_item(claim="An item with two votes.")
    c = make_item(Status.CANDIDATE, claim=MARK)
    if call == "delete_vote":
        a.insert([v], actor="ingest")
        a.record_vote(
            v.core.id,
            Principal(id="p1", person_id="p1", kind="human"),
            "wrong",
            note=MARK,
            actor="p1",
        )
        a.record_vote(
            v.core.id,
            Principal(id="p2", person_id="p2", kind="human"),
            "helpful",
            note=KEPT,
            actor="p2",
        )
    else:
        a.put_candidate(c)
    b.sync()
    in_a, in_b, in_remote = (
        _held(kb0, git, MARK),
        _held(kb1, git, MARK),
        _remote_held(remote, git, MARK),
    )
    assert in_a and in_b and in_remote
    commits: list[dict[str, Any]] = []
    real = hivewise_git.repos.RepoSet.commit

    def commit(self: RepoSet, name: str, writes: Any, deletes: Any, **kw: Any) -> bool:
        commits.append(
            {"deletes": list(deletes), "rewrite": kw.get("rewrite", False), "onto": kw.get("onto")}
        )
        return real(self, name, writes, deletes, **kw)

    monkeypatch.setattr(hivewise_git.repos.RepoSet, "commit", commit)

    def ours(store: GitStore) -> None:
        if call == "delete_vote":
            assert store.delete_vote(v.core.id, "p1", actor="p1") is True
        else:
            store.edit_candidate(c.core.id, c.core.model_copy(update={"claim": KEPT}))
        assert commits[-1]["deletes"] == [] and commits[-1]["rewrite"] is True  # T5-3 cannot fire

    x = make_item(claim="Inserted while the other clone removed text.")
    _diverge(tmp_path, a, b, ours, lambda s: s.insert([x], actor="ingest"))
    del commits[:]
    assert b.sync() == SyncState(False, None, "ok")
    monkeypatch.undo()
    held = _held(kb1, git, MARK)
    at_remote = _remote_held(remote, git, MARK)
    assert (held, at_remote) == (False, False)
    (rebase,) = [entry for entry in commits if entry["onto"]]
    assert rebase["deletes"] == [] and rebase["rewrite"] is True
    a.sync()
    held = _held(kb0, git, MARK)
    assert not held
    assert _remote_held(remote, git, KEPT) and _held(kb0, git, KEPT)  # the rebase landed
    for store in (a, b):
        assert store.get(x.core.id, SOLO) is not None
    assert _remote_tips(remote) == _tips(kb0) == _tips(kb1)


def test_a_rebase_files_each_record_in_its_home(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # ruling M5b-R7-2
    remote, kb1 = tmp_path / "remote", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    f, _ = _forgotten(tmp_path, a, b)
    row = AuditEvent(
        time=clock(), actor="p2", on_behalf_of=None, action="refused_forget", item_id=f.core.id
    )
    _diverge(
        tmp_path, a, b, lambda s: s.forget(f.core.id, actor="p1"), lambda s: s.append_audit(row)
    )
    # Control: a filed the row in F's scope directory, where a still holds F.
    home = f"scopes/{scope_dir(str(f.core.scope))}/audit/"
    in_a = RepoSet(tmp_path / "kb-0", git).read()
    assert any(p.startswith(home) and '"refused_forget"' in t for p, t in in_a.items())
    assert b.sync() == SyncState(False, None, "ok")
    files = RepoSet(kb1, git).read()
    found = [p for p, t in files.items() if '"refused_forget"' in t]
    assert len(found) == 1 and found[0].startswith("scopes/person/p2/audit/")
    assert not any(p.startswith(home) and f.core.id in t for p, t in files.items())
    assert _remote_tips(remote) == _tips(kb1)


# --- what is not rebased --------------------------------------------------------------------


def test_a_remote_rewritten_under_unpushed_work_is_stale(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    kb1 = tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    f, _ = _forgotten(tmp_path, a, b)
    y = make_item(claim="Unpushed when the remote was rewritten.")
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.insert([y], actor="ingest"),
        lambda s: s.forget(f.core.id, actor="p1"),
    )
    repos = RepoSet(kb1, git)
    before = {str(r): _objects(git, r) for r in repos.repositories()}
    assert b.sync() == SyncState(True, "stale", "ok")
    assert {str(r): _objects(git, r) for r in RepoSet(kb1, git).repositories()} == before


@pytest.mark.parametrize("case", ["conflict", "rules"])
def test_a_refused_rebase_fetches_nothing(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    kb1 = tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    if case == "conflict":
        _trusted(tmp_path, a, b)
    else:
        f, _ = _forgotten(tmp_path, a, b)
        _diverge(
            tmp_path,
            a,
            b,
            lambda s: s.forget(f.core.id, actor="p1"),
            lambda s: s.open_dispute(_dispute(clock, f), actor="p1"),
        )
    before = _state(kb1, git)
    calls = _recorded(monkeypatch)
    assert b.sync() == SyncState(True, case, "ok")
    assert [args for _, args in calls if args[0] == "fetch"] == []
    monkeypatch.undo()
    assert _state(kb1, git) == before


def test_a_remote_file_that_is_no_record_is_refused_at_the_rebase(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # ruling T7-1: what the replay reads from the remote is untrusted
    remote, kb1 = tmp_path / "remote", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    x, y = make_item(claim="Pushed by the first clone."), make_item(claim="Unpushed on the second.")
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.insert([y], actor="ingest"),
        lambda s: s.insert([x], actor="ingest"),
    )
    # Small, UTF-8, and at a path of the layout, but it parses as no record.
    _plant_in_platform(git, remote, PLANTED, "not a record\n")
    before, at_remote = _state(kb1, git), _remote_tips(remote)
    calls = _recorded(monkeypatch)
    checked: list[str] = []
    real_check = layout.check_files

    def check_files(files: Any) -> None:
        checked.extend(files)
        real_check(files)

    monkeypatch.setattr(layout, "check_files", check_files)
    # A damaged remote is the remote's error: never a block (Review Focus 1), nothing written.
    assert b.sync() == SyncState(True, None, "damaged")
    assert [args for _, args in calls if args[0] == "fetch"] == []
    # The per-file rule refused it (T7-1), before the tree was loaded whole (ruling T10-1).
    assert f"{PLATFORM}/{PLANTED}" in checked
    monkeypatch.undo()
    assert _state(kb1, git) == before
    assert _remote_tips(remote) == at_remote
    assert b.get(y.core.id, SOLO) is not None


def test_a_remote_tip_that_does_not_load_is_damage_not_a_block(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # ruling T10-1: theirs' tree failing the store's load is the remote's damage
    remote, kb0, kb1 = tmp_path / "remote", tmp_path / "kb-0", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    t = make_item(claim="An item with a vote, so the remote holds a votes directory.")
    a.insert([t], actor="ingest")
    a.record_vote(
        t.core.id, Principal(id="p1", person_id="p1", kind="human"), "helpful", actor="p1"
    )
    b.sync()
    x, y = make_item(claim="Pushed by the first clone."), make_item(claim="Unpushed on the second.")
    _diverge(
        tmp_path,
        a,
        b,
        lambda s: s.insert([y], actor="ingest"),
        lambda s: s.insert([x], actor="ingest"),
    )
    # A record file that passes every per-file check but dangles: a vote for an item the
    # remote's tree does not hold, written as the store writes a votes file.
    ghost = new_item_id()
    voted = RepoSet(kb0, git).read()[f"{PLATFORM}/votes/{t.core.id}.json"]
    layout.check_files({f"{PLATFORM}/votes/{ghost}.json": voted.replace(t.core.id, ghost)})
    good = _remote_tips(remote)
    _plant_in_platform(git, remote, f"votes/{ghost}.json", voted.replace(t.core.id, ghost))
    before = _state(kb1, git)
    assert b.sync() == SyncState(True, None, "damaged")  # no block, the store goes on
    assert read_sync(kb1).blocked is None
    assert _state(kb1, git) == before
    assert b.get(y.core.id, SOLO) is not None
    # The remote repaired with plain git: each main back where it was; the next sync rebases.
    for name in ("", PLATFORM):
        repo = remote / ("root" if name == "" else name)
        old = good[name]
        assert old is not None
        git.run(repo, "update-ref", MAIN, old, bare=True)
    assert b.sync() == SyncState(False, None, "ok")
    assert b.get(x.core.id, SOLO) is not None and b.get(y.core.id, SOLO) is not None
    assert _remote_tips(remote) == _tips(kb1)


# --- failures and kills ---------------------------------------------------------------------


def _armed_fetch(home: Path, armed: list[bool]) -> CrashingGit:
    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        if args[0] == "fetch" and armed[0]:
            armed[0] = False
            return True
        return False

    return CrashingGit(home, GitError("fetch", 128), when)


def test_a_rebase_that_fails_is_tried_again(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    kb1 = tmp_path / "kb-1"
    _, b, _ = _merged_offline(tmp_path, embedder, clock, closing)
    b.close()
    armed = [False]
    with _offline(tmp_path, 1):  # so the open does not rebase
        b = GitStore(
            kb1,
            embedder,
            clock=clock,
            remote=tmp_path / "remote-1",
            git=_armed_fetch(kb1 / LOCAL / "home", armed),
        )
    closing.callback(b.close)
    base = read_sync(kb1).base
    before = _tips(kb1)
    objects = {str(r): _objects(git, r) for r in RepoSet(kb1, git).repositories()}
    armed[0] = True
    assert b.sync() == SyncState(True, None, "failed")
    assert not armed[0]  # control: the fetch was the one refused
    assert _tips(kb1) == before
    assert {str(r): _objects(git, r) for r in RepoSet(kb1, git).repositories()} == objects
    record = read_sync(kb1)
    assert record.blocked is None and record.base == base
    armed[0] = True
    with pytest.raises(GitError) as raised:
        b.insert([make_item(claim="Refused by the failed rebase.")], actor="ingest")
    assert raised.value.command == "fetch" and raised.value.returncode == 128
    assert _tips(kb1) == before
    assert b.sync() == SyncState(False, None, "ok")
    assert _remote_tips(tmp_path / "remote") == _tips(kb1)


def _stood(root: Path, git: Git, before: str | None) -> bool:
    """Whether the killed commit stood: a `moving` journal, or none and the root moved."""
    journal = root / JOURNAL
    if journal.exists():
        phase: str = json.loads(journal.read_text())["phase"]
        return phase == "moving"
    return RepoSet(root, git).tip("") != before


def test_a_killed_rebase_is_whole_at_the_next_open(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # ruling M5b2b-R15-1
    template = tmp_path / "template"
    with ExitStack() as closing:
        a, b, items = _merged_offline(template, embedder, clock, closing)
    in_commit = [False]
    real = hivewise_git.repos.RepoSet.commit

    def commit(self: RepoSet, *args: Any, **kw: Any) -> bool:
        if kw.get("onto") is None:
            return real(self, *args, **kw)
        in_commit[0] = True
        try:
            return real(self, *args, **kw)
        finally:
            in_commit[0] = False

    monkeypatch.setattr(hivewise_git.repos.RepoSet, "commit", commit)

    class Flagging(Git):
        def __init__(self, home: Path) -> None:
            super().__init__(home)
            self.calls: list[tuple[tuple[str, ...], bool]] = []

        def run(self, repo: Path, *args: str, **kwargs: Any) -> hivewise_git.git.Done:
            self.calls.append((args, in_commit[0]))
            return super().run(repo, *args, **kwargs)

    def copy(n: int) -> Path:
        top = tmp_path / f"run-{n}"
        shutil.copytree(template, top, symlinks=True)
        return top

    def reopen(top: Path, runner: Git) -> GitStore:
        with _offline(top, 1):  # so the open does not rebase
            return GitStore(
                top / "kb-1", embedder, clock=clock, remote=top / "remote-1", git=runner
            )

    top = copy(0)
    recording = Flagging(top / "kb-1" / LOCAL / "home")
    store = reopen(top, recording)
    try:
        assert store.sync() == SyncState(False, None, "ok")
    finally:
        store.close()
    calls = [args for args, _ in recording.calls]
    step5 = [i for i, (_, flagged) in enumerate(recording.calls) if flagged]
    assert len(step5) > 10  # control: the commit's calls were recorded
    firsts: set[str] = set()
    n = 0
    for i in step5:
        cmd = calls[i][0]
        k = sum(1 for args in calls[: i + 1] if args[0] == cmd)
        for after in (False, True):
            n += 1
            top = copy(n)
            kb1 = top / "kb-1"
            crashing = CrashingGit(kb1 / LOCAL / "home", _Crash(), _crash_on(cmd, k), after=after)
            store = reopen(top, crashing)
            before = RepoSet(kb1, git).tip("")
            try:
                with pytest.raises(_Crash):
                    store.sync()
            finally:
                store.close()
            stood = _stood(kb1, git, before)
            seen = _standings(monkeypatch)
            again = GitStore(kb1, embedder, clock=clock, remote=top / "remote-1")
            try:
                assert seen[0] == ("ahead" if stood else "diverged"), (i, after)
                firsts.add(seen[0])
                assert again.sync() == SyncState(False, None, "ok")
                _landed(again, items)
                assert _remote_tips(top / "remote") == _tips(kb1)
            finally:
                again.close()
                monkeypatch.setattr(Sync, "standing", _real_standing)
    assert firsts == {"ahead", "diverged"}


_real_standing = Sync.standing
