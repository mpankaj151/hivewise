"""Erasure at the remote (Task 13): a batch that removes something is pruned at the remote when
it is pushed (P8: every ref but `main` deleted, the reflogs expired, `gc --prune=now`), so what
it removed is in no object, reachable or not, of any of the remote's bare repositories, nor in
any byte under the remote; and once another clone pulls, in none of that clone's.

Every probe is a bare boolean, computed first, with a positive control: the text is found where
it stood before the removal. The repositories probed come from the test helpers' own walkers
(`_repositories`, `_bare_repositories`), checked against the code's lists.
"""

import base64
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest

import hivewise_git.repos
from hivewise_core.erasure import forget_person
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable.layout import record_json
from hivewise_core.records import NeedsReviewChunk, Notice, NoticeKind, Person
from hivewise_core.schema import Item, Source, Status, new_item_id
from hivewise_core.testing.erasure import context
from hivewise_core.testing.factories import (
    ALICE_HUMAN,
    BOB,
    BOB_HUMAN,
    SOLO,
    T0,
    FakeClock,
    make_item,
    make_key,
)
from hivewise_core.testing.portability import seed_everything
from hivewise_git.git import REMOTE_STAGED, Git
from hivewise_git.remote import RemoteSet
from hivewise_git.repos import BARE_RULES, LOCAL, RepoSet, Rules
from hivewise_git.store import REMOVERS, GitStore, SyncState
from hivewise_git.testing import (
    CrashingGit,
    _bare_repositories,
    _clones,
    _Crash,
    _crash_on,
    _held,
    _marker_hook,
    _remote_held,
    _repositories,
    _secret_of,
)

MARK = "FORGOTTEN zebrafish claim"
PLATFORM = "scopes/team/platform"
MARKER = "Zebrafish marker 4417 is kept by one record only."
# A public key (base64url, unpadded, of 32 bytes) that only the planted key holds.
KEY_MARKER = base64.urlsafe_b64encode(b"Zebrafish-marker-public-key-0042").rstrip(b"=").decode()
# Every hook a fetch, a ref move, a receive or an update could run in a bare repository.
HOOKS = ("reference-transaction", "pre-receive", "update", "post-receive", "post-update")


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


def _pair(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> tuple[GitStore, GitStore]:
    a, b = _clones(tmp_path, embedder, clock)
    closing.callback(a.close)
    closing.callback(b.close)
    return a, b


def _probed(tmp_path: Path, git: Git) -> None:
    """The probe sets are the code's: each clone's repositories as `RepoSet` names them, and
    the remote's bare repositories as `RemoteSet` names them."""
    for root in (tmp_path / "kb-0", tmp_path / "kb-1"):
        assert _repositories(root) == RepoSet(root, git).repositories()
    remote = RemoteSet(tmp_path / "remote", git)
    named = {remote.directory(repo) for repo in remote.repositories()}
    assert set(_bare_repositories(tmp_path / "remote")) == named
    assert tmp_path / "remote" / "root" in named  # so the remote's probe is never vacuous


def _index_ids(root: Path) -> set[str]:
    connection = sqlite3.connect(f"file:{root / LOCAL / 'vectors.sqlite'}?mode=ro", uri=True)
    try:
        return {row[0] for row in connection.execute("SELECT id FROM vectors")}
    finally:
        connection.close()


def _secret_at_remote(remote: Path, git: Git, root: Path) -> bool:
    """Whether the KB secret of the store at `root` is anywhere at the remote."""
    __tracebackhide__ = True
    return _remote_held(remote, git, _secret_of(root))


# --- a person forgotten ------------------------------------------------------------------


def test_forget_person_leaves_nothing_of_the_person_at_the_remote_or_in_another_clone(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote, kb0, kb1 = tmp_path / "remote", tmp_path / "kb-0", tmp_path / "kb-1"
    a, b = _pair(tmp_path, embedder, clock, closing)
    seed_everything(a, clock)
    assert b.sync() == SyncState(False, None, "ok")
    snap = a.snapshot()
    hers = [item for item in snap.items if item.core.author.person_id == "p1"]
    claims = [item.core.claim for item in hers]
    keys = [key.public_key for key in snap.keys if key.person_id == "p1"]
    alice = next(person for person in snap.persons if person.person_id == "p1")
    excerpts = [
        merged.source.excerpt
        for item in snap.items
        for merged in item.merged_sources
        if merged.author.person_id == "p1"
    ]
    assert claims
    assert keys
    assert excerpts  # the seed folds one entry of hers into B
    # Her key's id and her person id are not probed: audit rows keep ids by design.
    probes = [*claims, *keys, record_json(alice), *excerpts]
    _probed(tmp_path, git)
    in_a = [_held(kb0, git, probe) for probe in probes]
    in_b = [_held(kb1, git, probe) for probe in probes]
    in_remote = [_remote_held(remote, git, probe) for probe in probes]
    # The positive controls: every probe is held in a, in b and at the remote before.
    assert (all(in_a), all(in_b), all(in_remote)) == (True, True, True)
    ids = {item.core.id for item in hers}
    indexed = ids <= _index_ids(kb1)
    assert indexed  # the control: each of her items has a row in b's index

    forget_person(a, "p1", runner="p0", context=context(a, clock), actor="p0")
    assert a.sync_state() == SyncState(False, None, "ok")  # the erasure was pushed
    in_a = [_held(kb0, git, probe) for probe in probes]
    in_remote = [_remote_held(remote, git, probe) for probe in probes]
    assert (any(in_a), any(in_remote)) == (False, False)

    assert b.sync() == SyncState(False, None, "ok")
    in_b = [_held(kb1, git, probe) for probe in probes]
    assert not any(in_b)
    rows = bool(ids & _index_ids(kb1))
    assert not rows
    assert b.is_erased("p1")
    _probed(tmp_path, git)


# --- each removing call ------------------------------------------------------------------


def _vote_item(store: GitStore) -> Item:
    item = make_item(claim="Votes are counted at noon.")
    store.insert([item], actor="ingest")
    return item


def _notice(recipient: str, item_id: str | None, kind: NoticeKind) -> Notice:
    return Notice.build(
        id=new_item_id(),
        recipient=recipient,
        kind=kind,
        item_id=item_id,
        source_link="notice://n1",
        excerpt=MARKER,
        captured_at=T0,
        created_at=T0,
    )


def _case(store: GitStore, call: str) -> tuple[str, Callable[[], object]]:
    """Arrange, in one batch, a record whose text is a marker only that record holds; the
    marker, and the call of `call` that removes it (`test_git_erasure.py`'s, copied)."""
    with store.batch():
        if call in ("forget", "delete_item"):
            item = make_item(claim=MARKER)
            store.insert([item], actor="ingest")
            if call == "forget":
                return MARKER, lambda: store.forget(item.core.id, actor="p1")
            return MARKER, lambda: store.delete_item(item.core.id, actor="p1")
        if call in ("discard_candidate", "edit_candidate"):
            candidate = make_item(Status.CANDIDATE, claim=MARKER)
            store.put_candidate(candidate)
            if call == "discard_candidate":
                return MARKER, lambda: store.discard_candidate(candidate.core.id, actor="p1")
            edited = candidate.core.model_copy(update={"claim": "The edited claim stays."})
            return MARKER, lambda: store.edit_candidate(candidate.core.id, edited)
        if call == "unmerge":
            target = make_item(claim="Merges are undone on request.")
            source = Source(type="session", link="session://u1", excerpt=MARKER, captured_at=T0)
            dup = make_item(claim="A merged copy.", author=BOB, sources=[source])
            store.insert([target], actor="ingest")
            entries = store.merge(
                target.core.id,
                dup.core.id,
                dup.core.sources,
                "p2",
                author=dup.core.author,
                content_hash=dup.content_hash,
                actor="ingest",
            )
            return MARKER, lambda: store.unmerge(target.core.id, entries, actor="p1")
        if call in ("clear_votes", "delete_vote"):
            item = _vote_item(store)
            store.record_vote(item.core.id, ALICE_HUMAN, "wrong", note=MARKER, actor="p1")
            if call == "clear_votes":
                return MARKER, lambda: store.clear_votes(item.core.id, actor="p1")
            # A second vote stays, so the votes file is changed, not deleted.
            store.record_vote(item.core.id, BOB_HUMAN, "helpful", note="kept", actor="p2")
            return MARKER, lambda: store.delete_vote(item.core.id, "p1", actor="p1")
        if call == "delete_notices_for":
            item = _vote_item(store)
            store.put_notice(_notice("p1", item.core.id, NoticeKind.CONTESTED), actor="ingest")
            return MARKER, lambda: store.delete_notices_for(item.core.id, actor="p1")
        if call == "delete_notices_to":
            store.put_notice(_notice("p3", None, NoticeKind.CO_CONTRIBUTOR), actor="ingest")
            return MARKER, lambda: store.delete_notices_to("p3", actor="p0")
        if call == "delete_person":
            store.put_person(Person(person_id="p8", display_name=MARKER), actor="seed")
            return MARKER, lambda: store.delete_person("p8", actor="p0")
        if call == "delete_key":
            key = make_key("p1", public_key=KEY_MARKER)
            store.put_key(key, actor="seed")
            return KEY_MARKER, lambda: store.delete_key(key.key_id, actor="p0")
        if call == "delete_needs_review":
            chunk = NeedsReviewChunk.build(
                id=new_item_id(),
                source="standup",
                scope="team:platform",
                link="meeting://standup/1",
                chunk_index=0,
                text=f'{{"speaker": "S1", "text": "{MARKER}"}}',
                error="ValidationError",
                created_at=T0,
            )
            store.put_needs_review(chunk, actor="worker")
            return MARKER, lambda: store.delete_needs_review(chunk.id, actor="p0")
    raise AssertionError("no case for this call")


@pytest.mark.parametrize("call", sorted(REMOVERS))
def test_every_removing_call_is_pruned_at_the_remote(
    call: str,
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
) -> None:
    remote = tmp_path / "remote"
    a, _ = _pair(tmp_path, embedder, clock, closing)
    marker, remove = _case(a, call)
    found = _remote_held(remote, git, marker)
    assert found  # the control: the arranging batch was pushed
    remove()
    assert a.sync_state() == SyncState(False, None, "ok")  # the removal was pushed
    held = _remote_held(remote, git, marker)
    assert not held


# --- a push killed after its fetches -----------------------------------------------------


def test_a_dead_writers_staging_ref_keeps_no_forgotten_text(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote, kb0, link = tmp_path / "remote", tmp_path / "kb-0", tmp_path / "remote-0"
    a, _ = _pair(tmp_path, embedder, clock, closing)
    a.insert([make_item(claim="Makes the platform repository.")], actor="ingest")
    a.close()
    # P6, the push's first update-ref, follows every one of its fetches; the synced reopen
    # runs none.
    crashing = CrashingGit(kb0 / LOCAL / "home", _Crash(), _crash_on("update-ref", 1))
    a = GitStore(kb0, embedder, clock=clock, remote=link, remote_git=crashing)
    item = make_item(claim=MARK)
    try:
        with pytest.raises(_Crash):
            a.insert([item], actor="ingest")
    finally:
        a.close()
    staged = git.run(remote / PLATFORM, "for-each-ref", "--format=%(refname)", bare=True)
    assert REMOTE_STAGED.encode() in staged.stdout  # the dead writer's staging ref
    found = _remote_held(remote, git, MARK)
    assert found  # the control: its text is in the remote's objects
    a = GitStore(kb0, embedder, clock=clock, remote=link)
    closing.callback(a.close)
    a.forget(item.core.id, actor="p1")
    assert a.sync_state() == SyncState(False, None, "ok")
    held = _remote_held(remote, git, MARK)
    assert not held


# --- hooks -------------------------------------------------------------------------------


def _plant_hooks(git: Git, remote: Path) -> list[Path]:
    """Each of `HOOKS` in every bare repository's `hooks/`, and in one directory every
    repository's config names by `core.hooksPath`; each touches `git.home.parent / "hook-ran"`.
    The repositories planted."""
    marker = git.home.parent / "hook-ran"
    named = git.home.parent / "bare-hooks"
    for name in HOOKS:
        _marker_hook(named / name, marker)
    planted = _bare_repositories(remote)
    for repo in planted:
        for name in HOOKS:
            _marker_hook(repo / "hooks" / name, marker)
        with (repo / "config").open("a") as handle:
            handle.write(f"[core]\n\thooksPath = {named}\n")
    return planted


def test_no_hook_runs_through_a_push_a_rewrite_and_a_pull(
    tmp_path: Path,
    git: Git,
    embedder: FakeEmbedder,
    clock: FakeClock,
    closing: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # Review Focus 2
    remote, marker = tmp_path / "remote", tmp_path / "hook-ran"
    a, b = _pair(tmp_path, embedder, clock, closing)
    x = make_item(claim="Makes the platform repository.")
    a.insert([x], actor="ingest")
    assert b.sync() == SyncState(False, None, "ok")
    planted = _plant_hooks(git, remote)
    assert remote / "root" in planted and remote / PLATFORM in planted
    real = hivewise_git.repos.allowed

    def accepting(directory: Path, rules: Rules = hivewise_git.repos.LOCAL_RULES) -> None:
        if rules is BARE_RULES:
            return  # every remote repository passes, hooks and all
        real(directory, rules)

    monkeypatch.setattr(hivewise_git.repos, "allowed", accepting)
    y = make_item(claim=MARK)
    a.insert([y], actor="ingest")  # a push
    assert a.sync_state() == SyncState(False, None, "ok")
    a.forget(y.core.id, actor="p1")  # a rewrite, pruned at the remote
    assert a.sync_state() == SyncState(False, None, "ok")
    assert b.sync() == SyncState(False, None, "ok")  # a pull of the rewrite
    assert b.get(x.core.id, SOLO) is not None
    assert b.get(y.core.id, SOLO) is None
    b.insert([make_item(claim="Pushed by the second clone.")], actor="ingest")
    assert b.sync_state() == SyncState(False, None, "ok")
    ran = marker.exists()
    assert not ran
    # The control: the walk, unpatched, refuses each hooked repository before any git there.
    monkeypatch.undo()
    state = a.sync()
    assert state is not None and state.last == "damaged"
    ran = marker.exists()
    assert not ran


# --- the KB secret -----------------------------------------------------------------------


def test_the_kb_secret_is_in_no_object_of_the_remote(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote, kb0 = tmp_path / "remote", tmp_path / "kb-0"
    a, b = _pair(tmp_path, embedder, clock, closing)
    seed_everything(a, clock)
    assert b.sync() == SyncState(False, None, "ok")
    b.insert([make_item(claim="Pushed by the second clone.")], actor="ingest")
    found = _remote_held(remote, git, "Deploys are tagged on Monday.")
    assert found  # the control: the probe finds a known claim there
    in_remote = _secret_at_remote(remote, git, kb0)
    assert not in_remote
