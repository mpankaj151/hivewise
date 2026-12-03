"""Erasure on the git store (decision 8): every batch that removes something rewrites the
history of each repository it touched, so what it removed is in no commit, tree, blob, pack or
reflog afterwards, and in no row of the vector index."""

import base64
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest

import hivewise_git.repos
from hivewise_core.erasure import forget_person
from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import tombstoned
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable.layout import record_json
from hivewise_core.records import NeedsReviewChunk, Notice, NoticeKind, Person, TombstoneKind
from hivewise_core.schema import Item, Scope, Source, Status, new_item_id
from hivewise_core.store import SEARCH_MAX, Capabilities, SearchQuery, Store
from hivewise_core.testing.erasure import ErasureContract, context
from hivewise_core.testing.factories import (
    ALICE,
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
from hivewise_core.wire import ERASURE_SURFACES
from hivewise_git.git import Git
from hivewise_git.index import INDEX_FAILED, claim_tag
from hivewise_git.repos import LOCAL
from hivewise_git.store import REMOVERS, GitStore
from hivewise_git.testing import (
    CrashingGit,
    _after_moves,
    _commits,
    _corrupt_page,
    _Crash,
    _forms,
    _head,
    _held,
    _journal,
    _no_sync,
    _objects,
    _repositories,
)

PLATFORM = "scopes/team/platform"
FINANCE = Scope.parse("team:finance")
# Decision 8's twelve removing calls, pinned here rather than read from REMOVERS, so a name
# dropped from REMOVERS keeps its case, which then fails.
REMOVING_CALLS = (
    "clear_votes",
    "delete_item",
    "delete_key",
    "delete_needs_review",
    "delete_notices_for",
    "delete_notices_to",
    "delete_person",
    "delete_vote",
    "discard_candidate",
    "edit_candidate",
    "forget",
    "unmerge",
)
MARKER = "Zebrafish marker 4417 is kept by one record only."
# A public key (base64url, unpadded, of 32 bytes) that only the planted key holds.
KEY_MARKER = base64.urlsafe_b64encode(b"Zebrafish-marker-public-key-0042").rstrip(b"=").decode()


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


class TestErasureGit(ErasureContract):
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


@contextmanager
def _opened(tmp_path: Path, clock: FakeClock, git: Git | None = None) -> Iterator[GitStore]:
    store = GitStore(tmp_path / "kb", FakeEmbedder(16), clock=clock, git=git)
    try:
        yield store
    finally:
        store.close()


def _item_of(store: Store, claim: str) -> Item:
    return next(item for item in store.snapshot().items if item.core.claim == claim)


def _index_bytes(root: Path) -> bytes:
    """The vector index's bytes, with any journal SQLite left beside it."""
    local = root / LOCAL
    return b"".join(
        path.read_bytes() for path in sorted(local.iterdir()) if path.name.startswith("vectors")
    )


def _in_objects(git: Git, repo: Path, text: str) -> bool:
    """Whether any of `_forms(text)` is in an object of `repo`, loose or packed: the objects
    probe alone, not met by a working-tree file."""
    objects = _objects(git, repo)
    return any(form in objects for form in _forms(text))


def _parents(git: Git, repo: Path, commit: str) -> int:
    text = git.run(repo, "cat-file", "commit", commit).stdout.decode()
    header = text.split("\n\n", 1)[0]
    return sum(1 for line in header.splitlines() if line.startswith("parent "))


def test_forget_leaves_the_claim_in_no_object(tmp_path: Path, git: Git) -> None:
    clock = FakeClock()
    root = tmp_path / "kb"
    with _opened(tmp_path, clock) as store:
        seed_everything(store, clock)
        a = _item_of(store, "Deploys are tagged on Monday.")
        b = _item_of(store, "Rollbacks need a ticket.")
        found = _held(root, git, a.core.claim)  # positive control (ruling PF-7)
        assert found
        in_objects = _in_objects(git, root / PLATFORM, a.core.claim)  # the objects probe works
        assert in_objects
        store.forget(a.core.id, actor="p1")
        held = _held(root, git, a.core.claim)
        assert not held
        platform = root / PLATFORM
        commits = _commits(git, platform)
        assert len(commits) == 1
        assert _parents(git, platform, commits[0]) == 0
        served = store.get(b.core.id, SOLO)
        assert served is not None
        assert served.core.claim == "Rollbacks need a ticket."
        stones = store.snapshot().tombstones
        assert any(s.kind is TombstoneKind.FORGET and s.item_id == a.core.id for s in stones)


def test_a_forget_cut_short_after_its_refs_move_leaves_no_vector(tmp_path: Path) -> None:
    clock = FakeClock()
    root = tmp_path / "kb"
    crashing = CrashingGit(tmp_path / "home", None, lambda n, repo, args: False)
    with _opened(tmp_path, clock, git=crashing) as store:
        seed_everything(store, clock)
        secret = store.get_meta().secret
        a = _item_of(store, "Deploys are tagged on Monday.")
        tag = claim_tag(secret, a.core.claim).encode()
        found = tag in _index_bytes(root)  # positive control (ruling PF-7)
        assert found
        crashing.error, crashing.when = _Crash(), _after_moves()
        with pytest.raises(_Crash):
            store.forget(a.core.id, actor="p1")
        assert _journal(root)["phase"] == "moving"  # the crash came after the refs moved
        left = tag in _index_bytes(root)
        assert not left

        crashing.error = None  # the next write finishes the forget, then puts the candidate
        c = make_item(Status.CANDIDATE, claim="Pagers are tested every Friday.")
        store.put_candidate(c)
        assert store.get(a.core.id, SOLO) is None  # the batch stood, and recovery finished it
        before = claim_tag(secret, c.core.claim).encode()
        found = before in _index_bytes(root)  # positive control (ruling PF-7)
        assert found
        crashing.error, crashing.when = _Crash(), _after_moves()
        edited = c.core.model_copy(update={"claim": "Pagers are tested every Thursday."})
        with pytest.raises(_Crash):
            store.edit_candidate(c.core.id, edited)
        assert _journal(root)["phase"] == "moving"  # the crash came after the refs moved
        left = before in _index_bytes(root)
        assert not left
    with _opened(tmp_path, clock) as reopened:
        assert reopened.get(a.core.id, SOLO) is None
        served = reopened.get(c.core.id, SOLO)
        assert served is not None
        assert served.core.claim == "Pagers are tested every Thursday."


def test_forget_person_leaves_nothing_of_the_person(tmp_path: Path, git: Git) -> None:
    clock = FakeClock()
    root = tmp_path / "kb"
    with _opened(tmp_path, clock) as store:
        seed_everything(store, clock)
        snap = store.snapshot()
        claims = [item.core.claim for item in snap.items if item.core.author.person_id == "p1"]
        keys = [key.public_key for key in snap.keys if key.person_id == "p1"]
        alice = next(person for person in snap.persons if person.person_id == "p1")
        assert claims
        assert keys
        # Her key's id and her person id are not probed: audit rows keep ids by design. Her
        # partial survivals are probed too: the merged entry she authored, by its excerpt and
        # by its claim (an entry keeps no claim text, only the claim's content hash), and the
        # excerpt of the notice addressed to her.
        entries = [
            entry
            for item in snap.items
            for entry in item.merged_sources
            if entry.author.person_id == "p1"
        ]
        assert [entry.source.excerpt for entry in entries] == ["merged excerpt 3"]
        survivals = ["merged excerpt 3", entries[0].content_hash, "notice excerpt 1"]
        probes = [*claims, *keys, record_json(alice), *survivals]
        missing = [probe for probe in probes if not _held(root, git, probe)]
        assert not missing  # positive control (ruling PF-7): every probe is held before
        secret = store.get_meta().secret
        tags = [claim_tag(secret, claim).encode() for claim in claims]
        index = _index_bytes(root)
        unindexed = [tag for tag in tags if tag not in index]
        assert not unindexed  # positive control: each of her claims is in the index before
        forget_person(store, "p1", runner="p0", context=context(store, clock), actor="p0")
        held = [probe for probe in probes if _held(root, git, probe)]
        assert not held
        index = _index_bytes(root)
        indexed = [tag for tag in tags if tag in index]
        assert not indexed
    with _opened(tmp_path, clock) as reopened:
        assert reopened.is_erased("p1")


def test_a_tombstone_still_blocks_after_a_reopen(tmp_path: Path) -> None:
    clock = FakeClock()
    claim = "Zebrafish tanks are cleaned on Tuesdays."
    with _opened(tmp_path, clock) as store:
        item = make_item(claim=claim, author=ALICE)
        store.insert([item], actor="ingest")
        store.forget(item.core.id, actor="p1")
    with _opened(tmp_path, clock) as reopened:
        blocked = tombstoned(reopened, make_item(claim=claim, author=ALICE))
        assert blocked
        # The control: another author's copy of the claim is not blocked.
        other = tombstoned(reopened, make_item(claim=claim, author=BOB))
        assert not other


class _Counting(FakeEmbedder):
    """A FakeEmbedder that records every text it embeds."""

    def __init__(self, dimension: int = 16) -> None:
        super().__init__(dimension)
        self.texts: list[str] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return super().embed(texts)


def test_a_corrupt_index_is_rebuilt_by_the_next_write(tmp_path: Path, git: Git) -> None:
    # Ruling FW-2: a vector index found corrupt under an open store is rebuilt by its next
    # write, under the exclusive lock, so a forget is never refused for it.
    clock = FakeClock()
    root = tmp_path / "kb"
    index_path = root / LOCAL / "vectors.sqlite"
    x = make_item(claim=MARKER)
    y = make_item(claim="Rollbacks need two approvals.")
    with _opened(tmp_path, clock) as store:
        store.insert([x, y], actor="ingest")
        secret = store.get_meta().secret
        tag_x, tag_y = (claim_tag(secret, item.core.claim).encode() for item in (x, y))
        index = _index_bytes(root)
        indexed = tag_x in index and tag_y in index
        assert indexed  # positive control: both rows are in the index before
        in_objects = _in_objects(git, root / PLATFORM, MARKER)
        assert in_objects  # positive control: the objects probe finds the claim
        _corrupt_page(index_path)
        assert store._index is not None
        with pytest.raises(StoreError) as refused:  # control: the open index is corrupt
            store._index.replace({}, keep=set())
        assert str(refused.value) == INDEX_FAILED
        store.forget(x.core.id, actor="p1")
        assert store._state.get(x.core.id, SOLO) is None  # memory
        assert store.get(x.core.id, SOLO) is None
        held = _held(root, git, MARKER)  # every object, file and index byte of the store
        assert not held
        index = _index_bytes(root)
        dropped = tag_x not in index
        assert dropped
        assert tag_y in index  # refilled from memory
        z = make_item(claim="Pagers are tested every Friday.")
        store.insert([z], actor="ingest")  # the rebuilt index takes the next write's rows
        assert claim_tag(secret, z.core.claim).encode() in _index_bytes(root)
    counting = _Counting(16)
    reopened = GitStore(root, counting, clock=clock)
    try:
        assert counting.texts == []  # every vector came from the index
        assert reopened.get(x.core.id, SOLO) is None
        vector = FakeEmbedder(16).embed([y.core.claim])[0]
        query = SearchQuery(vector=vector, k=SEARCH_MAX, statuses=set(Status))
        hits = reopened.search(query, SOLO)
        assert [hit.item.core.id for hit in hits if hit.vector_rank == 1] == [y.core.id]
    finally:
        reopened.close()


def _vote_item(store: Store) -> Item:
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
    marker, and the call of `call` that removes it."""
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


def test_the_removers_are_decision_8s_twelve() -> None:
    assert len(REMOVERS) == 12
    assert sorted(REMOVERS) == list(REMOVING_CALLS)


@pytest.mark.parametrize("call", REMOVING_CALLS)
def test_every_removing_call_rewrites(tmp_path: Path, git: Git, call: str) -> None:
    root = tmp_path / "kb"
    with _opened(tmp_path, FakeClock()) as store:
        marker, remove = _case(store, call)
        found = _held(root, git, marker)  # positive control (ruling PF-7)
        assert found
        in_objects = any(_in_objects(git, repo, marker) for repo in _repositories(root))
        assert in_objects  # the objects probe works, not only the working-tree file
        remove()
        held = _held(root, git, marker)
        assert not held


def test_a_removal_inside_a_batch_rewrites_at_its_end(tmp_path: Path, git: Git) -> None:
    root = tmp_path / "kb"
    with _opened(tmp_path, FakeClock()) as store:
        y = make_item(Status.CANDIDATE, claim=MARKER)
        x = make_item(claim="Invoices are paid on Fridays.", scope=FINANCE, author=BOB)
        store.put_candidate(y)
        born = make_item(claim="The finance repository is born first.", scope=FINANCE)
        store.insert([born], actor="ingest")
        found = _held(root, git, y.core.claim)  # positive control (ruling PF-7)
        assert found
        in_objects = _in_objects(git, root / PLATFORM, y.core.claim)  # the objects probe works
        assert in_objects
        heads = {repo: _head(git, repo) for repo in _repositories(root)}
        with store.batch():
            store.insert([x], actor="ingest")
            store.discard_candidate(y.core.id, actor="p1")
        held = _held(root, git, y.core.claim)
        assert not held
        served = store.get(x.core.id, SOLO)
        assert served is not None
        touched = [repo for repo in _repositories(root) if _head(git, repo) != heads.get(repo)]
        assert root / PLATFORM in touched  # where y was
        assert root / "scopes/team/finance" in touched  # where x went, and nothing was removed
        assert {repo: len(_commits(git, repo)) for repo in touched} == dict.fromkeys(touched, 1)


def test_a_batch_that_removes_nothing_keeps_its_history(tmp_path: Path, git: Git) -> None:
    root = tmp_path / "kb"
    with _opened(tmp_path, FakeClock()) as store:
        candidate = make_item(Status.CANDIDATE, claim="Budgets close in March.", scope=FINANCE)
        store.put_candidate(candidate)
        store.discard_candidate(candidate.core.id, actor="p2")  # a removing call, its own batch
        for n in range(3):
            store.insert([make_item(claim=f"Platform fact number {n}.")], actor="ingest")
        platform = root / PLATFORM
        commits = _commits(git, platform)  # newest first
        assert len(commits) >= 3
        assert [_parents(git, platform, commit) for commit in commits] == [1] * (
            len(commits) - 1
        ) + [0]


def test_the_git_store_reports_its_rewrite(tmp_path: Path) -> None:
    store = GitStore(tmp_path / "kb", FakeEmbedder(16))
    try:
        assert store.capabilities == Capabilities(
            vector_search=True, row_level_security=False, history_rewrite=True
        )
    finally:
        store.close()
    assert ERASURE_SURFACES["git_history"] == "rewritten_every_clone_must_reclone"
    assert list(ERASURE_SURFACES)[-1] == "git_history"
