import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import hivewise_git.repos
from hivewise_core.errors import ConfigError, EmbedderMismatch, StoreError
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable import layout
from hivewise_core.portable.layout import (
    META,
    TreeMeta,
    batch_name,
    meta_from,
    names_from,
    snapshot_from,
    tree_files,
)
from hivewise_core.records import AuditEvent, Person
from hivewise_core.schema import SCHEMA_VERSION, Scope, Source, Status
from hivewise_core.store import KB_SECRET_PATTERN, SEARCH_MAX, SearchQuery, Store, StoreSnapshot
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import BOB_PERSON, SOLO, T0, FakeClock, make_item
from hivewise_core.testing.portability import seed_everything
from hivewise_git.git import Git, GitError
from hivewise_git.index import INDEX_FAILED
from hivewise_git.repos import DAMAGED, JOURNAL, LOCAL, SECRET, STAGED, RepoSet, _move, _stream
from hivewise_git.store import CANNOT_HOLD, EMBEDDER_MISMATCH, OTHER_LAYOUT, GitStore
from hivewise_git.testing import (
    _HAND_LEFT,
    _LEFTOVERS,
    CrashingGit,
    Plant,
    _commits,
    _Crash,
    _crash_on,
    _idx_less,
    _main_of,
    _no_sync,
    _objects,
    _plant_orphan,
    _save_pack,
)

SCOPE = "scopes/team/platform"
NAME = batch_name(1, "0000abcd")
NOT_A_DIRECTORY = "the git store's path is not a directory"
FINANCE_SCOPE = Scope.parse("team:finance")
HAL = Person(person_id="p8", display_name="Hal")
# The 38 mutating methods of the Store protocol; every other one is a read.
MUTATING = frozenset(
    {
        "put_candidate",
        "edit_candidate",
        "discard_candidate",
        "approve",
        "insert",
        "merge",
        "unmerge",
        "update_state",
        "link",
        "unlink",
        "update_question",
        "forget",
        "delete_vote",
        "delete_notices_to",
        "delete_person",
        "mark_erased",
        "delete_key",
        "set_cursor",
        "append_audit",
        "put_tombstone",
        "put_person",
        "put_key",
        "revoke_key",
        "put_token",
        "revoke_token",
        "open_dispute",
        "update_dispute",
        "close_dispute",
        "record_vote",
        "clear_votes",
        "put_notice",
        "dismiss_notice",
        "delete_notices_for",
        "put_source_state",
        "put_message",
        "put_needs_review",
        "delete_needs_review",
        "delete_item",
    }
)
WRITTEN_OUT = frozenset({"batch", "acting_for", "restore", "close", "capabilities"})


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder(16)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


class TestGitStore(StoreContract):
    @pytest.fixture
    def store(
        self,
        embedder: FakeEmbedder,
        clock: FakeClock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> Iterator[Store]:
        # Ruling PF-3: the contract checks the store's logic; Tasks 4 and 5 pin the syncs.
        monkeypatch.setattr(hivewise_git.repos, "durable", _no_sync)
        store = GitStore(tmp_path / "kb", embedder, clock=clock)
        yield store
        store.close()


class _Counting(FakeEmbedder):
    """A FakeEmbedder that records every text it embeds."""

    def __init__(self, dimension: int) -> None:
        super().__init__(dimension)
        self.texts: list[str] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return super().embed(texts)


def _opened(tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, **kw: Any) -> GitStore:
    return GitStore(tmp_path / "kb", embedder, clock=clock, **kw)


def _every_object(store_root: Path, git: Git) -> bytes:
    """Every object of every repository of the store, loose or packed, reachable or not."""
    return b"".join(_objects(git, repo) for repo in RepoSet(store_root, git).repositories())


def _hash_tree(top: Path, *, skip: frozenset[str] = frozenset({LOCAL})) -> str:
    """A hash of every entry under `top` (a link as its target text, a file as its mode and
    bytes), less the top-level names in `skip`."""
    digest = hashlib.sha256()

    def visit(path: Path, relative: str) -> None:
        for name in sorted(os.listdir(path)):
            if not relative and name in skip:
                continue
            child, key = path / name, f"{relative}/{name}"
            mode = os.lstat(child).st_mode
            if stat.S_ISLNK(mode):
                digest.update(f"L {key} {os.readlink(child)}\n".encode())
            elif stat.S_ISDIR(mode):
                digest.update(f"D {key}\n".encode())
                visit(child, key)
            else:
                digest.update(f"F {key} {stat.S_IMODE(mode):o}\n".encode())
                digest.update(hashlib.sha256(child.read_bytes()).digest())

    visit(top, "")
    return digest.hexdigest()


def _head_of(repo: Path) -> str | None:
    """The branch tip read from the files; None when there is no `.git` to read it from."""
    try:
        return _main_of(repo)
    except (AssertionError, OSError):
        return None


def _state(root: Path, repos: Sequence[Path]) -> tuple[list[str | None], str]:
    """(each repository's head, a hash of every file under root but local/)."""
    return [_head_of(repo) for repo in repos], _hash_tree(root)


def _probe(git: Git, repo: Path) -> tuple[bytes, bytes]:
    refs = git.run(repo, "for-each-ref").stdout
    return refs, git.run(repo, "cat-file", "--batch-all-objects", "--batch-check").stdout


def _adapter_repo(git: Git, path: Path, files: dict[str, str]) -> Path:
    """A repository made as the adapter makes one, and nothing else: `init` with the
    adapter's flags, one commit on main holding `files` by commit step 2's `fast-import`
    stream and step 5's `update-ref --stdin`, and the files in its working directory."""
    path.mkdir(mode=0o700, parents=True)
    path.chmod(0o700)
    git.run(
        path,
        "init",
        "-q",
        "--template=",
        "--ref-format=files",
        "--initial-branch=main",
        "--object-format=sha1",
    )
    data = {name: text.encode() for name, text in files.items()}
    git.run(path, "fast-import", "--quiet", "--done", stdin=_stream(NAME, T0, None, data, (), ""))
    new = git.run(path, "rev-parse", "--verify", STAGED).stdout.decode().strip()
    git.run(path, "update-ref", "--stdin", stdin=_move(new, None))
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    assert RepoSet(path, git)._check_git(path) is None  # control: the allowlist takes it
    return path


def _damaged(action: Callable[[], object]) -> StoreError:
    with pytest.raises(StoreError) as found:
        action()
    assert str(found.value) == DAMAGED
    assert found.value.__cause__ is None
    quoted = "zebrafish" in str(found.value)
    assert not quoted
    return found.value


def _secret(root: Path) -> str:
    __tracebackhide__ = True
    return (root / SECRET).read_text()


def _audit_files(files: dict[str, str]) -> dict[str, str]:
    return {path: text for path, text in files.items() if "/audit/" in path}


# --- the protocol ----------------------------------------------------------------------------


def test_every_store_method_is_served() -> None:
    names = {name for name in vars(Store) if not name.startswith("_")}
    assert len(names) == 90
    assert all(hasattr(GitStore, name) for name in names)
    wrapped = {name for name in names if hasattr(vars(GitStore)[name], "mutates")}
    assert wrapped == names - WRITTEN_OUT
    mutating = {name for name in wrapped if vars(GitStore)[name].mutates is True}
    assert mutating == MUTATING
    assert all(vars(GitStore)[name].mutates is False for name in wrapped - MUTATING)


# --- reopening -------------------------------------------------------------------------------


def _vector_hits(store: GitStore, items: Sequence[Any]) -> list[str]:
    plain = FakeEmbedder(16)
    found: list[str] = []
    for item in items:
        query = SearchQuery(
            vector=plain.embed([item.core.claim])[0], k=SEARCH_MAX, statuses=set(Status)
        )
        hits = store.search(query, SOLO)
        found.append(next(hit for hit in hits if hit.vector_rank == 1).item.core.id)
    return found


def test_reopen_sees_the_same_store(tmp_path: Path) -> None:
    embedder, clock = _Counting(16), FakeClock()
    store = _opened(tmp_path, embedder, clock)
    seed_everything(store, clock)
    snap = store.snapshot()
    meta = store.get_meta()
    store.close()
    embedder.texts.clear()
    reopened = _opened(tmp_path, embedder, clock)
    assert reopened.snapshot() == snap
    same_meta = reopened.get_meta() == meta
    assert same_meta
    assert embedder.texts == []  # the vector index answered
    claims = [item.core.claim for item in snap.items]
    three = [item for item in snap.items if claims.count(item.core.claim) == 1][:3]
    assert len(three) == 3
    assert _vector_hits(reopened, three) == [item.core.id for item in three]
    reopened.close()
    (tmp_path / "kb" / LOCAL / "vectors.sqlite").unlink()
    again = _opened(tmp_path, embedder, clock)
    assert sorted(embedder.texts) == sorted(claims)
    assert again.snapshot() == snap
    assert _vector_hits(again, three) == [item.core.id for item in three]
    again.close()


def test_the_working_tree_is_the_layout(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    store = _opened(tmp_path, embedder, clock)
    seed_everything(store, clock)
    root = tmp_path / "kb"
    files = RepoSet(root, git).read()
    assert snapshot_from(files) == store.snapshot()
    assert files == tree_files(store.snapshot(), names=names_from(files), meta=meta_from(files))
    assert meta_from(files) == TreeMeta(
        layout=2, embedding_model="fake-hash-v1", embedding_dimension=16,
        schema_version=SCHEMA_VERSION,
    )  # fmt: skip
    homes = {"/".join(path.split("/")[:3]) for path in files if path.startswith("scopes/")}
    assert len(homes) >= 3
    assert all((root / home / ".git").is_dir() for home in homes)
    assert (root / ".git").is_dir()

    def tree(repo: Path) -> list[str]:
        out = git.run(repo, "ls-tree", "-r", "--name-only", "refs/heads/main").stdout
        return out.decode().split()

    in_root = tree(root)
    assert "meta.json" in [path.split("/")[-1] for path in in_root]  # control
    # the root's entries under scopes/ are exactly the homes, each a link to that one's main
    links: dict[str, tuple[str, str]] = {}
    for record in git.run(root, "ls-tree", "-r", "-z", "refs/heads/main").stdout.split(b"\0"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        mode, kind, oid = meta.decode().split(" ")
        path = name.decode()
        if path.startswith("scopes/"):
            links[path] = (mode, oid)
        else:
            assert path.startswith("records/") and (mode, kind) == ("100644", "blob"), path
    mains = {home: _commits(git, root / home)[0] for home in homes}
    assert links == {home: ("160000", mains[home]) for home in homes}
    for home in homes:
        held = tree(root / home)
        assert held  # control
        assert not any(path.startswith("records/") for path in held)
    store.close()


# --- batches ---------------------------------------------------------------------------------


def test_a_batch_is_one_commit_in_each_repository_it_touches(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    store = _opened(tmp_path, embedder, clock)
    root = tmp_path / "kb"
    store.insert([make_item(claim="Platform deploys on Tuesday.")], actor="ingest")
    store.insert(
        [make_item(claim="Finance closes on Friday.", scope=FINANCE_SCOPE)], actor="ingest"
    )
    platform, finance = root / SCOPE, root / "scopes/team/finance"
    repositories = RepoSet(root, git).repositories()
    assert {root, platform, finance} <= set(repositories)
    before = {repo: _commits(git, repo) for repo in repositories}
    item = make_item(claim="Rollbacks need two approvals.")
    with store.batch():
        store.insert([item], actor="ingest")
        store.put_person(BOB_PERSON, actor="admin")
    assert RepoSet(root, git).repositories() == repositories
    after = {repo: _commits(git, repo) for repo in repositories}
    assert after[root][1:] == before[root]
    assert after[platform][1:] == before[platform]
    for repo in set(repositories) - {root, platform}:
        assert after[repo] == before[repo]
    files = RepoSet(root, git).read()
    heads = {repo: _commits(git, repo)[0] for repo in (root, platform, finance)}
    other = make_item(claim="Releases freeze on Fridays.")
    with pytest.raises(RuntimeError), store.batch():
        store.insert([other], actor="ingest")
        raise RuntimeError("cut short")
    assert {repo: _commits(git, repo)[0] for repo in (root, platform, finance)} == heads
    assert RepoSet(root, git).read() == files
    assert store.get(other.core.id, SOLO) is None
    generation = RepoSet(root, git).generation()
    with store.batch():
        pass
    assert {repo: _commits(git, repo)[0] for repo in (root, platform, finance)} == heads
    assert RepoSet(root, git).generation() == generation
    store.close()


def test_a_discarded_candidate_put_back_reopens(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # M5b's required test
    store = _opened(tmp_path, embedder, clock)
    candidate = make_item(Status.CANDIDATE, claim="On-call rotates weekly.")
    store.put_candidate(candidate)
    clock.tick(minutes=1)
    store.discard_candidate(candidate.core.id, actor="p1")
    clock.tick(minutes=1)
    store.put_candidate(candidate)
    expected = store.get(candidate.core.id, SOLO)
    assert expected is not None
    store.close()
    reopened = _opened(tmp_path, embedder, clock)
    assert reopened.get(candidate.core.id, SOLO) == expected
    keys: list[tuple[str, int]] = []
    for path, text in _audit_files(RepoSet(tmp_path / "kb", git).read()).items():
        batch = path.rsplit("/", 1)[1].removesuffix(".jsonl")
        keys += [(batch, json.loads(line)["n"]) for line in text.splitlines()]
    assert len(keys) == len(set(keys)) == len(reopened.query_audit())
    assert len(keys) == 3
    reopened.close()


def test_a_large_restore_keeps_every_audit_file_small(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    rows = [
        AuditEvent(time=T0, actor="seed", on_behalf_of=None, action="note", item_id=None)
        for _ in range(2500)
    ]
    source = StoreSnapshot(
        items=[], merged_order=[], corroboration_order=[], votes=[], audit=rows, tombstones=[],
        cursors=[], persons=[], keys=[], tokens=[], disputes=[], notices=[], source_states=[],
        messages=[], needs_review=[], erased=[],
    )  # fmt: skip
    store = _opened(tmp_path, embedder, clock)
    store.restore(source, actor="op")
    snap = store.snapshot()
    assert len(snap.audit) == 2501
    store.close()
    reopened = _opened(tmp_path, embedder, clock)
    assert reopened.snapshot() == snap
    audit = _audit_files(RepoSet(tmp_path / "kb", git).read())
    assert len(audit) == 3
    assert all(len(text.splitlines()) <= 1000 for text in audit.values())
    reopened.close()


# --- refusals --------------------------------------------------------------------------------


def test_an_embedder_of_another_model_is_refused(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    store = _opened(tmp_path, embedder, clock)
    store.insert([make_item()], actor="ingest")
    store.close()
    index = tmp_path / "kb" / LOCAL / "vectors.sqlite"
    before = index.read_bytes()
    with pytest.raises(EmbedderMismatch) as found:
        _opened(tmp_path, FakeEmbedder(32), clock)
    assert str(found.value) == EMBEDDER_MISMATCH
    assert index.read_bytes() == before
    meta_path = tmp_path / "kb" / META
    meta = json.loads(meta_path.read_text())
    meta["embedding_model"] = "zebrafish" + chr(7) + "model"
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    with pytest.raises(EmbedderMismatch) as found:
        _opened(tmp_path, embedder, clock)
    quoted = "zebrafish" in str(found.value)
    assert not quoted
    assert str(found.value) == EMBEDDER_MISMATCH
    assert index.read_bytes() == before


def test_a_write_the_load_would_refuse_is_refused(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _opened(tmp_path, embedder, clock)
    root = tmp_path / "kb"
    store.insert([make_item()], actor="ingest")
    repos = [root, root / SCOPE]
    before = _state(root, repos)
    early = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14)))
    source = Source(type="session", link="session://1", excerpt="x", captured_at=early)
    candidate = make_item(Status.CANDIDATE, sources=[source])
    with pytest.raises(StoreError) as found:
        store.put_candidate(candidate)
    assert str(found.value) == CANNOT_HOLD
    assert store.get(candidate.core.id, SOLO) is None
    assert _state(root, repos) == before
    store.close()
    _opened(tmp_path, embedder, clock).close()
    # a file over the size cap, on a fresh store
    with monkeypatch.context() as patched:
        patched.setattr(layout, "MAX_FILE_BYTES", 512)
        fresh = tmp_path / "fresh"
        small = GitStore(fresh, embedder, clock=clock)
        heads = _state(fresh, [fresh])
        large = make_item(claim="Deploys happen on Tuesday " + "and again " * 60)
        with pytest.raises(StoreError) as found:
            small.insert([large], actor="ingest")
        assert str(found.value) == CANNOT_HOLD
        assert _state(fresh, [fresh]) == heads
        assert not (fresh / SCOPE).exists()
        assert small.get(large.core.id, SOLO) is None
        small.close()
        GitStore(fresh, embedder, clock=clock).close()
    # an id the erasure holds but no record file names, which the load still takes. put_person
    # now refuses it (decision 57), so the patch stands for a person an older build stored.
    long_id = "p" * 65
    store = _opened(tmp_path, embedder, clock)
    with monkeypatch.context() as patched:
        patched.setattr("hivewise_core.memory_store.person_id_problem", lambda person_id: None)
        store.put_person(Person(person_id=long_id, display_name="Long"), actor="admin")
    assert store.delete_person(long_id, actor="admin")
    store.close()
    reopened = _opened(tmp_path, embedder, clock)
    assert reopened.is_erased(long_id)
    reopened.close()


def test_the_secret_is_a_file_beside_the_repositories(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    store = _opened(tmp_path, embedder, clock)
    root = tmp_path / "kb"
    assert stat.S_IMODE(os.stat(root / SECRET).st_mode) == 0o600
    matches = re.fullmatch(KB_SECRET_PATTERN, _secret(root)) is not None
    assert matches
    same = hmac.compare_digest(_secret(root), store.get_meta().secret)
    assert same
    seed_everything(store, clock)
    objects = _every_object(root, git)
    stone = store.snapshot().tombstones[0].keyed_hash
    control = stone.encode() in objects  # positive control: a keyed hash is in the objects
    assert control
    held = _secret(root).encode() in objects
    assert not held
    texts = RepoSet(root, git).read().values()
    stone_in_tree = any(stone in text for text in texts)  # positive control (ruling PF-7)
    assert stone_in_tree
    in_tree = any(_secret(root) in text for text in texts)
    assert not in_tree
    store.close()


# --- damage ----------------------------------------------------------------------------------


def _refused_open(root: Path, embedder: FakeEmbedder, repos: Sequence[Path]) -> None:
    """The open fails with DAMAGED and changes no head and no file outside local/."""
    before = _state(root, repos)
    _damaged(lambda: GitStore(root, embedder))
    assert _state(root, repos) == before


def test_a_damaged_tree_fails_closed(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # Review Focus 1 and 5
    root = tmp_path / "kb"
    store = _opened(tmp_path, embedder, clock)
    seed_everything(store, clock)
    store.close()
    repos = RepoSet(root, git).repositories()
    scope = root / SCOPE
    assert scope in repos
    canary = tmp_path / "canary"
    canary.write_text("zebrafish")
    item_file = sorted((scope / "items").iterdir())[0]
    person_file = sorted((root / "records" / "persons").iterdir())[0]
    # a file of other text, a link, a stray file, no meta.json, a secret that is not one
    kept = item_file.read_bytes()
    item_file.write_text("zebrafish nonsense\n")
    _refused_open(root, embedder, repos)
    item_file.write_bytes(kept)
    kept = person_file.read_bytes()
    person_file.unlink()
    person_file.symlink_to(canary)
    _refused_open(root, embedder, repos)
    person_file.unlink()
    person_file.write_bytes(kept)
    person_file.chmod(0o600)
    stray = root / "records" / "persons" / "x.txt"
    stray.write_text("zebrafish")
    _refused_open(root, embedder, repos)
    stray.unlink()
    kept = (root / META).read_bytes()
    (root / META).unlink()
    _refused_open(root, embedder, repos)
    (root / META).write_bytes(kept)
    secret = (root / SECRET).read_bytes()
    (root / SECRET).write_text("zebrafish")
    _refused_open(root, embedder, repos)
    (root / SECRET).write_bytes(secret)
    GitStore(root, embedder).close()  # control: the tree is whole again
    # a scope's .git removed; the root's .git removed
    aside = tmp_path / "aside-git"
    for repo in (scope, root):
        os.rename(repo / ".git", aside)
        _refused_open(root, embedder, repos)
        os.rename(aside, repo / ".git")
    # a scope's .git linked, or a gitfile, to an outside repository
    outside = _adapter_repo(git, tmp_path / "outside", {"a.md": "a\n"})
    probe = _probe(git, outside), _hash_tree(outside, skip=frozenset())
    stale = GitStore(root, embedder)
    for plant in ("link", "gitfile", "commondir"):
        if plant == "commondir":
            (scope / ".git" / "commondir").write_text(f"{outside}/.git\n")
        else:
            os.rename(scope / ".git", aside)
            if plant == "link":
                (scope / ".git").symlink_to(outside / ".git")
            else:
                (scope / ".git").write_text(f"gitdir: {outside}/.git\n")
        _refused_open(root, embedder, repos)
        before = _state(root, repos)
        _damaged(lambda s=stale: s.insert([make_item(claim="Written stale.")], actor="ingest"))
        assert _state(root, repos) == before
        assert (_probe(git, outside), _hash_tree(outside, skip=frozenset())) == probe
        if plant == "commondir":
            (scope / ".git" / "commondir").unlink()
        else:
            (scope / ".git").unlink()
            os.rename(aside, scope / ".git")
        stale.close()
        stale = GitStore(root, embedder)  # opened before the next change
    stale.close()
    # the scope directory itself linked to an outside repository's working directory
    copied = f"items/{item_file.name}"
    linked = _adapter_repo(git, tmp_path / "outside-scope", {copied: item_file.read_text()})
    probe = _probe(git, linked), _hash_tree(linked, skip=frozenset())
    stale = GitStore(root, embedder)
    aside_scope = tmp_path / "aside-scope"
    os.rename(scope, aside_scope)
    scope.symlink_to(linked)
    _refused_open(root, embedder, repos)
    before = _state(root, repos)
    _damaged(lambda: stale.insert([make_item(claim="Written stale.")], actor="ingest"))
    assert _state(root, repos) == before
    # the stale write reached nothing outside, on its own
    assert (_probe(git, linked), _hash_tree(linked, skip=frozenset())) == probe
    head = _main_of(linked)
    journal = {
        "phase": "moving",
        "batch": NAME,
        "repos": {SCOPE: {"old": head, "new": head, "made": False}},
        "rewrite": False,
    }
    (root / JOURNAL).write_text(json.dumps(journal))
    _damaged(RepoSet(root, git).recover)
    assert _state(root, repos) == before
    assert (_probe(git, linked), _hash_tree(linked, skip=frozenset())) == probe
    (root / JOURNAL).unlink()
    scope.unlink()
    os.rename(aside_scope, scope)
    stale.close()
    # records/meta.json of another layout
    kept = (root / META).read_bytes()
    meta = json.loads(kept)
    meta["layout"] = 3
    (root / META).write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    before = _state(root, repos)
    with pytest.raises(StoreError) as found:
        GitStore(root, embedder)
    assert str(found.value) == OTHER_LAYOUT
    assert found.value.__cause__ is None
    assert _state(root, repos) == before
    (root / META).write_bytes(kept)
    GitStore(root, embedder).close()  # control
    # a root that is a regular file
    plain = tmp_path / "plain"
    plain.write_text("zebrafish")
    with pytest.raises(StoreError) as found:
        GitStore(plain, embedder)
    assert str(found.value) == NOT_A_DIRECTORY
    assert plain.read_text() == "zebrafish"
    _a_batch_killed_between_its_ref_moves(tmp_path, git, embedder, clock)
    _a_checkout_the_store_did_not_make(tmp_path, git, embedder)


def _a_checkout_the_store_did_not_make(tmp_path: Path, git: Git, embedder: FakeEmbedder) -> None:
    """Review Focus 1: a root that is a checkout on `master` the store did not make."""
    root = tmp_path / "checkout"
    root.mkdir()
    git.run(root, "init", "-q", "--initial-branch=master")
    (root / "README.md").write_text("readme zebrafish\n")
    blob = git.run(root, "hash-object", "-w", "--stdin", stdin=b"readme zebrafish\n").stdout
    entry = b"100644 blob " + blob.strip() + b"\tREADME.md\n"
    tree = git.run(root, "mktree", stdin=entry).stdout.decode().strip()
    commit = git.run(root, "commit-tree", tree, "-m", "readme", at=T0).stdout.decode().strip()
    git.run(root, "update-ref", "refs/heads/master", commit)
    before = _probe(git, root), _hash_tree(root, skip=frozenset())
    assert b"refs/heads/master" in before[0][0]  # control
    _damaged(lambda: GitStore(root, embedder))
    assert (_probe(git, root), _hash_tree(root, skip=frozenset())) == before
    assert not (root / LOCAL).exists()
    (root / LOCAL).mkdir()
    before = _probe(git, root), _hash_tree(root)
    _damaged(lambda: GitStore(root, embedder))
    assert (_probe(git, root), _hash_tree(root)) == before


@pytest.mark.parametrize(
    "plant", [plant for _, plant in _HAND_LEFT], ids=[name for name, _ in _HAND_LEFT]
)
def test_a_damaged_tree_fails_closed_hand_left(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, plant: Plant
) -> None:  # Review Focus 1 and 5; ruling PF-6
    root = tmp_path / "kb"
    store = _opened(tmp_path, embedder, clock)
    store.insert([make_item()], actor="ingest")
    store.close()
    scope = root / SCOPE
    planted = plant(git, scope, _main_of(scope))
    kept = planted.read_bytes()
    _refused_open(root, embedder, [root, scope])
    assert planted.read_bytes() == kept
    assert not (tmp_path / "hook-ran").exists()


def _a_batch_killed_between_its_ref_moves(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    """Review Focus 2: a two-repository batch killed between its ref moves, with what a
    killed git leaves planted in the repository whose ref did not move."""
    root = tmp_path / "killed"
    store = GitStore(root, embedder, clock=clock)
    store.insert([make_item()], actor="ingest")
    store.close()
    scope = root / SCOPE
    saved = _save_pack(git, scope)
    crashing = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 2))
    killed = GitStore(root, embedder, clock=clock, git=crashing)
    item = make_item(claim="Rollbacks need two approvals.")
    with pytest.raises(_Crash), killed.batch():
        killed.insert([item], actor="ingest")
        killed.put_person(HAL, actor="admin")
    killed.close()
    assert (root / JOURNAL).exists()
    for relative, data in _LEFTOVERS:
        (scope / ".git" / relative).write_bytes(data)
    orphan = _plant_orphan(scope, saved, "ab" * 20)
    assert _idx_less(scope) != []  # control
    reopened = GitStore(root, embedder, clock=clock)
    assert reopened.get(item.core.id, SOLO) is not None
    assert reopened.get_person(HAL.person_id) == HAL
    assert not any(os.path.lexists(scope / ".git" / relative) for relative, _ in _LEFTOVERS)
    assert not orphan.exists()
    assert _idx_less(scope) == []
    repos = RepoSet(root, git)
    assert all(repos._check_git(repo) is None for repo in repos.repositories())
    reopened.close()


@pytest.mark.parametrize("linked", ["parent", "root"])
def test_a_linked_root_or_parent_opens(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, linked: str
) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    if linked == "parent":
        (tmp_path / "link").symlink_to(real)
        root = tmp_path / "link" / "kb"
    else:
        (real / "kb").mkdir(mode=0o700)
        root = tmp_path / "kb-link"
        root.symlink_to(real / "kb")
    store = GitStore(root, embedder, clock=clock)
    item = make_item()
    store.insert([item], actor="ingest")
    expected = store.get(item.core.id, SOLO)
    assert expected is not None
    store.close()
    again = GitStore(root, embedder, clock=clock)
    assert again.get(item.core.id, SOLO) == expected
    again.close()
    assert (real / "kb" / SCOPE / ".git").is_dir()


def test_an_old_git_writes_nothing(tmp_path: Path, embedder: FakeEmbedder) -> None:
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho 'git version 2.39.5'\n")
    fake.chmod(0o700)
    old = Git(tmp_path / "home", executable=str(fake))
    with pytest.raises(ConfigError) as found:
        GitStore(tmp_path / "kb", embedder, git=old)
    assert str(found.value) == "the git store needs git 2.54 or newer"
    assert not (tmp_path / "kb").exists()


# --- failures --------------------------------------------------------------------------------


def test_an_index_failure_after_the_commit_keeps_the_batch(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _opened(tmp_path, embedder, clock)
    index = store._index
    assert index is not None
    real = index.replace
    calls: list[int] = []

    def flaky(rows: Any, *, keep: Any) -> None:
        calls.append(1)
        if len(calls) == 2:  # the update after the commit; the first is the drop before it
            raise StoreError(INDEX_FAILED)
        real(rows, keep=keep)

    monkeypatch.setattr(index, "replace", flaky)
    item = make_item()
    store.insert([item], actor="ingest")
    assert len(calls) == 2
    assert store.get(item.core.id, SOLO) is not None
    fresh = _opened(tmp_path, embedder, clock)
    assert fresh.get(item.core.id, SOLO) is not None
    assert store.snapshot() == fresh.snapshot()
    fresh.close()
    monkeypatch.setattr(index, "replace", real)
    store.set_cursor("sessions", "person:p1", "c1")
    fresh = _opened(tmp_path, embedder, clock)
    assert fresh.get(item.core.id, SOLO) is not None
    assert store.snapshot() == fresh.snapshot()
    fresh.close()
    store.close()


def test_a_first_open_that_died_is_made_again(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    root = tmp_path / "kb"
    crashing = CrashingGit(git.home, _Crash(), _crash_on("fast-import", 1))
    with pytest.raises(_Crash):
        GitStore(root, embedder, clock=clock, git=crashing)
    expected = TreeMeta(
        layout=2, embedding_model="fake-hash-v1", embedding_dimension=16,
        schema_version=SCHEMA_VERSION,
    )  # fmt: skip
    GitStore(root, embedder, clock=clock).close()
    assert meta_from(RepoSet(root, git).read()) == expected
    assert not (root / JOURNAL).exists()
    # the fast-import ran, and the process died before the next step
    second = tmp_path / "second"
    crashing = CrashingGit(git.home, _Crash(), _crash_on("fast-import", 1), after=True)
    with pytest.raises(_Crash):
        GitStore(second, embedder, clock=clock, git=crashing)
    refs, objects = _probe(git, second)
    assert STAGED.encode() in refs  # control: the staging ref and its objects are there
    assert objects.strip()
    GitStore(second, embedder, clock=clock).close()
    assert meta_from(RepoSet(second, git).read()) == expected
    matches = re.fullmatch(KB_SECRET_PATTERN, _secret(second)) is not None
    assert matches
    assert not (second / JOURNAL).exists()


def test_a_failed_commit_leaves_the_store_as_the_disk_is(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock
) -> None:
    armed: dict[str, Any] = {}

    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        if not armed or args[0] != armed["command"]:
            return False
        return count - armed["base"] in armed["at"]

    crashing = CrashingGit(tmp_path / "home", GitError("x", 1), when)

    def arm(command: str, *at: int) -> None:
        armed.update(command=command, base=crashing.counts.get(command, 0), at=set(at))

    store = _opened(tmp_path, embedder, clock, git=crashing)
    arm("fast-import", 1)
    with pytest.raises(StoreError):
        store.put_person(BOB_PERSON, actor="admin")
    assert store.get_person("p2") is None
    armed.clear()
    store.put_person(BOB_PERSON, actor="admin")
    fresh = _opened(tmp_path, embedder, clock)
    assert store.snapshot() == fresh.snapshot()
    fresh.close()
    # the batch's second update-ref fails, and so does the one recover() makes inside commit
    store.insert([make_item(claim="Platform deploys on Tuesday.")], actor="ingest")
    arm("update-ref", 2, 3)
    item = make_item(claim="Rollbacks need two approvals.")
    with pytest.raises(StoreError), store.batch():
        store.insert([item], actor="ingest")
        store.put_person(HAL, actor="admin")
    fresh = _opened(tmp_path, embedder, clock)
    assert fresh.get(item.core.id, SOLO) is not None
    assert fresh.get_person(HAL.person_id) == HAL
    assert store.snapshot() == fresh.snapshot()
    fresh.close()
    store.close()


def _branches_are_trees(root: Path, git: Git) -> bool:
    """Whether every repository's branch tip holds exactly the files its working tree holds."""
    repos = RepoSet(root, git)
    files = repos.read()
    for repo in repos.repositories():
        prefix = "records/" if repo == root else f"{repo.relative_to(root)}/"
        if repo == root:  # its links are left out: they are no records/ file
            branch = set(repos._tree(root, ""))
        else:
            out = git.run(repo, "ls-tree", "-r", "--name-only", "refs/heads/main").stdout
            branch = {f"{prefix}{path}" for path in out.decode().split()}
        held = {path for path in files if path.startswith(prefix)}
        if branch != held:
            return False
    return True


def test_a_failed_reload_makes_the_next_write_recover_first(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock
) -> None:  # ruling T7-1
    armed: dict[str, Any] = {}

    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        if not armed or args[0] != armed["command"]:
            return False
        return count - armed["base"] in armed["at"]

    crashing = CrashingGit(tmp_path / "home", GitError("x", 1), when)
    store = _opened(tmp_path, embedder, clock, git=crashing)
    root = tmp_path / "kb"
    store.insert([make_item(claim="Platform deploys on Tuesday.")], actor="ingest")
    # The batch's second update-ref fails, then the commit's own recover(), the batch's
    # reload, and the next write's reload: each fails on its update-ref.
    armed.update(command="update-ref", base=crashing.counts.get("update-ref", 0), at={2, 3, 4, 5})
    item = make_item(claim="Rollbacks need two approvals.")
    with pytest.raises(StoreError), store.batch():
        store.insert([item], actor="ingest")
        store.put_person(HAL, actor="admin")
    assert json.loads((root / JOURNAL).read_text())["phase"] == "moving"  # control
    kept = (root / JOURNAL).read_bytes()
    repos = [root, root / SCOPE]
    before = _state(root, repos)
    other = make_item(claim="Releases freeze on Fridays.")
    with pytest.raises(StoreError):  # its reload fails, so it writes nothing
        store.insert([other], actor="ingest")
    assert (root / JOURNAL).read_bytes() == kept
    assert _state(root, repos) == before
    armed.clear()
    store.insert([other], actor="ingest")  # it recovers first, then commits
    assert not (root / JOURNAL).exists()
    assert _branches_are_trees(root, git)
    fresh = _opened(tmp_path, embedder, clock)
    assert fresh.get(item.core.id, SOLO) is not None
    assert fresh.get_person(HAL.person_id) == HAL
    assert fresh.get(other.core.id, SOLO) is not None
    assert store.snapshot() == fresh.snapshot()
    fresh.close()
    store.close()


def test_an_interrupt_after_the_commit_leaves_memory_as_the_disk_is(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # ruling T7-3
    store = _opened(tmp_path, embedder, clock)
    root = tmp_path / "kb"
    store.insert([make_item(claim="Platform deploys on Tuesday.")], actor="ingest")
    index = store._index
    assert index is not None
    real = index.replace
    calls: list[int] = []

    def interrupted(rows: Any, *, keep: Any) -> None:
        calls.append(1)
        if len(calls) == 2:  # the update after the commit; the first is the drop before it
            raise KeyboardInterrupt
        real(rows, keep=keep)

    monkeypatch.setattr(index, "replace", interrupted)
    item = make_item(claim="Rollbacks need two approvals.")
    with pytest.raises(KeyboardInterrupt):
        store.insert([item], actor="ingest")
    monkeypatch.setattr(index, "replace", real)
    assert len(calls) == 2
    assert store.get(item.core.id, SOLO) is not None
    fresh = _opened(tmp_path, embedder, clock)
    assert fresh.get(item.core.id, SOLO) is not None  # control: the commit stands
    assert store.snapshot() == fresh.snapshot()
    fresh.close()
    store.set_cursor("sessions", "person:p1", "c1")
    assert _branches_are_trees(root, git)
    store.close()
    # A process interrupt inside the commit itself, after one ref moved: memory is rolled back
    # behind the disk, so the store is stale and its next write recovers first.
    crashing = CrashingGit(git.home, _Crash(), _crash_on("update-ref", 2))
    store = _opened(tmp_path, embedder, clock, git=crashing)
    other = make_item(claim="Releases freeze on Fridays.")
    with pytest.raises(_Crash), store.batch():
        store.insert([other], actor="ingest")
        store.put_person(HAL, actor="admin")
    assert (root / JOURNAL).exists()  # control: the batch stands half-moved
    # Memory itself, not a read: since Task 8 a read that finds the journal and gets the lock
    # finishes the batch first, as the write below does.
    assert store._state.get(other.core.id, SOLO) is None
    last = make_item(claim="Builds are cached for a day.")
    store.insert([last], actor="ingest")
    assert not (root / JOURNAL).exists()
    assert _branches_are_trees(root, git)
    fresh = _opened(tmp_path, embedder, clock)
    assert fresh.get(other.core.id, SOLO) is not None
    assert fresh.get(last.core.id, SOLO) is not None
    assert store.snapshot() == fresh.snapshot()
    fresh.close()
    store.close()
