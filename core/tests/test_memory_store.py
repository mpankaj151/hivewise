import copy
from collections.abc import Sequence

import pytest

from hivewise_core.errors import StoreError
from hivewise_core.memory_store import MemoryStore, _state_of
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import AuditEvent
from hivewise_core.schema import Status
from hivewise_core.store import SEARCH_MAX, SearchQuery, Store, StoreSnapshot
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import ALICE_PERSON, SOLO, FakeClock, make_item, make_key
from hivewise_core.testing.portability import seed_everything

# MemoryStore attributes that are configuration, not state a batch must restore.
NOT_STATE = {"_embedder", "_clock", "_meta", "_in_batch"}


class TestMemoryStore(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> Store:
        return MemoryStore(embedder, clock=clock)


def test_batch_rollback_restores_every_state_attribute() -> None:
    # Every attribute but the configuration is store state. One the batch snapshot misses,
    # including one a later change adds, keeps its in-batch value here and fails the test.
    store = MemoryStore(FakeEmbedder(dimension=8), clock=FakeClock())
    state = sorted(set(vars(store)) - NOT_STATE)
    assert {
        "_rows",
        "_audit",
        "_persons",
        "_keys",
        "_tokens",
        "_disputes",
        "_votes",
        "_notices",
        "_on_behalf_of",
    } <= set(state)
    before = {name: copy.deepcopy(getattr(store, name)) for name in state}
    with pytest.raises(RuntimeError), store.batch():
        for name in state:
            setattr(store, name, object())
        raise RuntimeError("roll back")
    assert {name: getattr(store, name) for name in state} == before


def _rollback_store() -> tuple[MemoryStore, str, str]:
    """A memory store holding an inserted item and a candidate; their ids."""
    store = MemoryStore(FakeEmbedder(dimension=8), clock=FakeClock())
    kept = make_item(claim="Queues drain at noon.")
    candidate = make_item(Status.CANDIDATE, claim="Logs rotate hourly.")
    store.insert([kept], actor="ingest")
    store.put_candidate(candidate)
    return store, kept.core.id, candidate.core.id


def test_a_failed_batch_rolls_back_every_row_vectors_included() -> None:  # ruling FW-1
    store, kept, candidate = _rollback_store()
    snapshot, vectors = store.snapshot(), store.vectors()
    edited = store.get(candidate, SOLO)
    assert edited is not None
    with pytest.raises(RuntimeError), store.batch():
        store.edit_candidate(candidate, edited.core.model_copy(update={"claim": "Logs rotate."}))
        store.insert([make_item(claim="Builds are cached for a day.")], actor="ingest")
        store.delete_item(kept, actor="p1")
        assert store.vectors() != vectors  # control: the batch changed rows and vectors
        raise RuntimeError("roll back")
    assert store.snapshot() == snapshot
    assert store.vectors() == vectors


def test_a_batch_shares_each_vector_and_copies_each_row() -> None:  # ruling FW-1
    store, kept, candidate = _rollback_store()
    rows = dict(store._rows)
    held = {item_id: row.vector for item_id, row in rows.items()}
    edited = store.get(candidate, SOLO)
    assert edited is not None
    with pytest.raises(RuntimeError), store.batch():
        store.edit_candidate(candidate, edited.core.model_copy(update={"claim": "Logs rotate."}))
        assert store._rows[candidate].vector is not held[candidate]  # control: a new vector
        raise RuntimeError("roll back")
    # The rolled-back rows are copies, each holding the very vector it held before.
    assert all(store._rows[item_id] is not rows[item_id] for item_id in rows)
    assert store._rows.keys() == held.keys()
    assert all(store._rows[item_id].vector is held[item_id] for item_id in held)
    with store.batch():  # a batch that stands keeps its rows, and so its vectors
        store.insert([make_item(claim="Builds are cached for a day.")], actor="ingest")
    assert store._rows[kept].vector is held[kept]


# --- load_state --------------------------------------------------------------------------


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


class _Counting(FakeEmbedder):
    """A FakeEmbedder that records every list of texts `embed` is given."""

    def __init__(self, dimension: int = 64) -> None:
        super().__init__(dimension)
        self.calls: list[list[str]] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return super().embed(texts)


def _seeded(
    clock: FakeClock, embedder: FakeEmbedder | None = None
) -> tuple[MemoryStore, StoreSnapshot]:
    """A memory store seed_everything filled, and its snapshot."""
    source = MemoryStore(embedder or FakeEmbedder(16), clock=clock)
    seed_everything(source, clock)
    return source, source.snapshot()


def _held(clock: FakeClock) -> MemoryStore:
    """A memory store holding two inserted items, a person and a key record seed_everything
    does not write (its key_id is another public key's)."""
    target = MemoryStore(FakeEmbedder(16), clock=clock)
    target.insert(
        [make_item(claim="Queues drain at noon."), make_item(claim="Logs rotate hourly.")],
        actor="ingest",
    )
    target.put_person(ALICE_PERSON, actor="op")
    target.put_key(make_key("p1", public_key="Q" * 43), actor="op")
    return target


def test_one_builder_fills_every_state_attribute(clock: FakeClock) -> None:
    # restore and load_state assign every snapshot-derived attribute from _state_of, so a
    # container added to the store later and not to _state_of keeps a populated store's
    # stale records in load_state: this fails first.
    store = MemoryStore(FakeEmbedder(16), clock=clock)
    state = set(vars(store)) - NOT_STATE - {"_on_behalf_of"}
    _, snap = _seeded(clock)
    vector_of = {item.core.id: [0.0] * 16 for item in snap.items}
    assert set(_state_of(snap, vector_of)) == state


def test_load_state_replaces_everything_and_audits_nothing(clock: FakeClock) -> None:
    source, snap = _seeded(clock)
    target = _held(clock)
    held = target.snapshot()
    assert held.items and held.audit and held.persons and held.keys
    assert {key.key_id for key in held.keys}.isdisjoint(key.key_id for key in snap.keys)

    embedded = target.load_state(snap, meta=source.get_meta(), vectors={})

    # So no audit row was added, and none of the target's is left.
    assert target.snapshot() == snap
    assert embedded == sorted(item.core.id for item in snap.items)
    same = target.get_meta() == source.get_meta()
    assert same
    key_id = next(key.key_id for key in snap.keys if key.person_id == "p1")
    assert source.merged_entries_by_key(key_id)
    assert target.merged_entries_by_key(key_id) == source.merged_entries_by_key(key_id)
    assert source.merged_sources_of_person("p2")
    assert target.merged_sources_of_person("p2") == source.merged_sources_of_person("p2")
    known = source.vectors()
    for item in snap.items:
        # statuses=set(Status): the default serves SERVABLE_STATUSES only. vector_rank, never
        # hits[0], which trust and recency reorder.
        hits = target.search(
            SearchQuery(vector=known[item.core.id], k=SEARCH_MAX, statuses=set(Status)), SOLO
        )
        top = next(hit for hit in hits if hit.vector_rank == 1)
        assert top.item.core.id == item.core.id


def test_load_state_embeds_only_what_it_is_not_given(clock: FakeClock) -> None:
    source, snap = _seeded(clock, _Counting(16))
    known = source.vectors()
    left, pinned = snap.items[0], snap.items[1]
    axis = [1.0] + [0.0] * 15
    given = {item_id: vector for item_id, vector in known.items() if item_id != left.core.id}
    given[pinned.core.id] = axis
    embedder = _Counting(16)
    target = MemoryStore(embedder, clock=clock)

    assert target.load_state(snap, meta=source.get_meta(), vectors=given) == [left.core.id]
    assert embedder.calls == [[left.core.claim]]
    assert target.vectors() == {**given, left.core.id: known[left.core.id]}
    # A vector given is used as it is.
    hits = target.search(SearchQuery(vector=axis, k=SEARCH_MAX, statuses=set(Status)), SOLO)
    assert next(hit for hit in hits if hit.vector_rank == 1).item.core.id == pinned.core.id


def test_load_state_keeps_the_acting_person_and_refuses_a_batch(clock: FakeClock) -> None:
    source, snap = _seeded(clock)
    meta = source.get_meta()
    target = _held(clock)
    with target.acting_for("p9"):
        target.load_state(snap, meta=meta, vectors={})
        target.append_audit(
            AuditEvent(
                time=clock.now, actor="op", on_behalf_of=None, action="seed_note", item_id=None
            )
        )
    assert target.query_audit()[-1].on_behalf_of == "p9"

    target.load_state(snap, meta=meta, vectors={})
    with (
        target.batch(),
        pytest.raises(StoreError, match="^load_state does not run inside a batch$"),
    ):
        target.load_state(snap, meta=meta, vectors={})
    assert target.snapshot() == snap

    twice = snap.model_copy(update={"items": [*snap.items, snap.items[0]]})
    with pytest.raises(StoreError, match="^restore refuses two records under one id$"):
        target.load_state(twice, meta=meta, vectors={})
    assert target.snapshot() == snap

    # delete_person erases any id a Person had, so erasable_ids does not run.
    long_id = "p" * 65
    target.load_state(
        snap.model_copy(update={"erased": [*snap.erased, long_id]}), meta=meta, vectors={}
    )
    assert target.is_erased(long_id)
    target.load_state(snap, meta=meta, vectors={})
    with pytest.raises(StoreError, match="^restore refuses two records under one id$"):
        target.load_state(snap.model_copy(update={"erased": ["p9", "p9"]}), meta=meta, vectors={})
    with pytest.raises(StoreError, match="^restore refuses an erased id that has a person record$"):
        target.load_state(
            snap.model_copy(update={"erased": [*snap.erased, "p1"]}), meta=meta, vectors={}
        )
    assert target.snapshot() == snap

    vectors = target.vectors()
    assert set(vectors) == {item.core.id for item in snap.items}
    assert all(len(vector) == 16 for vector in vectors.values())
