"""The round-trip matrix: an operator export of every adapter restored into every adapter,
lossless (spec Milestones > M5: "export then import is lossless between every pair of
adapters"), and no archive of any adapter holds the KB secret.

The source is seeded with one of every record (`seed_everything`) and with the erasures M5's
plan requires the matrix to hold (`seed_erasures`). The target is compared with the source's
snapshot field by field, and then by behaviour: both answer the same reads alike.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from hivewise_core.errors import ErasedPerson
from hivewise_core.ingest_context import INGEST_READER, tombstoned
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Embedder, FakeEmbedder
from hivewise_core.portable.archive import export_store, restore_store
from hivewise_core.schema import Item, Kind, Status
from hivewise_core.store import Reader, SearchQuery, Store
from hivewise_core.testing.factories import FakeClock, make_item, make_key, make_token
from hivewise_core.testing.portability import (
    ErasedSeed,
    assert_restored,
    forgotten_claim,
    seed_erasures,
    seed_everything,
)
from hivewise_core.testing.sources import graph_of
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema, require_dsn
from hivewise_sqlite.store import SqliteStore

# M5b-2 adds "git".
ADAPTERS = ("memory", "sqlite", "postgres")

# A token secret hash no other record holds, for the leak test's positive control.
_CONTROL_HASH = "c4" * 32

# A reader of every scope, who is no person of the seed.
_EVERY_SCOPE = Reader(person_id="x", scopes=None)

# The claim of R, which seed_everything retracts.
_R = "The old VPN is still in use."


@contextmanager
def _opened(name: str, tmp_path: Path, embedder: Embedder, clock: FakeClock) -> Iterator[Store]:
    """An empty store of the adapter `name`, closed afterwards. A Postgres store lives in a
    fresh schema of its own, and skips the test cleanly without HIVEWISE_PG_DSN."""
    store: Store
    if name == "memory":
        store = MemoryStore(embedder, clock=clock)
        try:
            yield store
        finally:
            store.close()
        return
    if name == "sqlite":
        store = SqliteStore(tmp_path / f"{uuid.uuid4().hex}.sqlite", embedder, clock=clock)
        try:
            yield store
        finally:
            store.close()
        return
    with fresh_schema(require_dsn()) as dsn:
        store = PgStore(dsn, embedder, clock=clock)
        try:
            yield store
        finally:
            store.close()


def _seeded(store: Store, clock: FakeClock) -> ErasedSeed:
    seed_everything(store, clock)
    return seed_erasures(store, clock)


def _secret(store: Store) -> str:
    """The store's KB secret."""
    __tracebackhide__ = True
    return store.get_meta().secret


def _export(store: Store, out: Path, clock: FakeClock) -> None:
    export_store(store, out, runner="p0", graph=graph_of(store), now=clock.now)


def _stoned(seed: ErasedSeed) -> list[Item]:
    """An item with each claim, scope and author a tombstone of the seed blocks: F, which
    seed_everything forgets, R, which it retracts, and each of seed_erasures' forgotten."""
    return [forgotten_claim(), make_item(claim=_R), *seed.forgotten]


def _servable(store: Store) -> list[Item]:
    """Every item search serves, by id: `make_item` gives every item the topic `deploys`."""
    hits = store.search(SearchQuery(text="deploys", k=50), _EVERY_SCOPE)
    return sorted((hit.item for hit in hits), key=lambda item: item.core.id)


def _nearest(store: Store, items: list[Item]) -> list[str | None]:
    """For each item, the id of the hit a vector-only search by the item's own claim ranks
    first by vector (not `hits[0]`, which trust may reorder); None when no hit has a vector
    rank of 1. It reads the vectors the store holds, which a restore embeds afresh."""
    embedder = FakeEmbedder(64)
    nearest: list[str | None] = []
    for item in items:
        vector = embedder.embed([item.core.claim])[0]
        hits = store.search(SearchQuery(vector=vector, k=50), _EVERY_SCOPE)
        nearest.append(next((hit.item.core.id for hit in hits if hit.vector_rank == 1), None))
    return nearest


def _behaviour(store: Store, seed: ErasedSeed, servable: list[Item]) -> object:
    """What the store answers to the reads the matrix compares across a restore; `servable`
    are the source's servable items, whose nearest vector hits are compared."""
    p1_key = make_key("p1").key_id
    returned = store.get(seed.returned_id, INGEST_READER)
    hits = store.search(SearchQuery(text="deploys", k=50), _EVERY_SCOPE)
    return (
        store.erased_person_ids(),
        store.list_tokens(seed.erased),
        [store.get(item_id, INGEST_READER) for item_id in seed.kept_ids],
        store.merged_entry(seed.merged_id),
        None if returned is None else returned.status,
        store.merged_entries_by_key(p1_key),
        store.list_questions(scopes=None, statuses=set(Status)),
        {hit.item.core.id for hit in hits},
        [tombstoned(store, item) for item in _stoned(seed)],
        store.is_erased(seed.recreated),
        store.get_person(seed.recreated),
        store.list_keys(seed.recreated),
        _nearest(store, servable),
    )


def _leaks(secret: str, stored: bytes, names: str) -> list[bool]:
    """Whether the archive's bytes, then its relative file names, hold the KB secret in any
    form: as stored (lowercase hex), uppercase hex, raw bytes, base64 and base64url (each
    unpadded, so a padded copy is found too). Each is a bare boolean."""
    __tracebackhide__ = True
    raw = bytes.fromhex(secret)
    forms = [
        secret.encode(),
        secret.upper().encode(),
        raw,
        base64.b64encode(raw).rstrip(b"="),
        base64.urlsafe_b64encode(raw).rstrip(b"="),
    ]
    named = names.encode()
    return [form in stored for form in forms] + [form in named for form in forms]


@pytest.mark.parametrize("source_name", ADAPTERS)
@pytest.mark.parametrize("target_name", ADAPTERS)
def test_export_then_import_is_lossless(source_name: str, target_name: str, tmp_path: Path) -> None:
    clock = FakeClock()
    with (
        _opened(source_name, tmp_path, FakeEmbedder(64), clock) as source,
        _opened(target_name, tmp_path, FakeEmbedder(64), clock) as target,
    ):
        seed = _seeded(source, clock)
        snap = source.snapshot()
        _export(source, tmp_path / "a", clock)
        restore_store(target, tmp_path / "a", secret=_secret(source), actor="op")

        assert_restored(snap, target)
        servable = _servable(source)
        assert _behaviour(target, seed, servable) == _behaviour(source, seed, servable)
        # The probes find what the seed wrote, so the comparison above is not of empty reads.
        assert target.erased_person_ids() == sorted(["p9", seed.erased])
        assert [token.revoked_at is not None for token in target.list_tokens(seed.erased)] == [
            True,
            True,
        ]
        kept = {
            item.core.kind: item
            for item in (target.get(item_id, INGEST_READER) for item_id in seed.kept_ids)
            if item is not None
        }
        # The records Erin's erasure kept still name her: K's approval, QE's answer, the
        # dispute she owned and the source she is the delegate of.
        k, qe = kept[Kind.FACT], kept[Kind.OPEN_QUESTION]
        assert k.core.approval is not None and k.core.approval.approver == seed.erased
        assert qe.question_state is not None and qe.question_state.answered_by == seed.erased
        assert seed.erased in [dispute.owner for dispute in target.snapshot().disputes]
        retro = target.get_source_state("retro")
        assert retro is not None and retro.delegate == seed.erased
        assert target.merged_entry(seed.merged_id) is not None
        assert target.merged_entries_by_key(make_key("p1").key_id) != []
        assert servable != []
        # Each servable item is its own nearest vector hit, so the vector probe can fail.
        assert _nearest(target, servable) == [item.core.id for item in servable]
        returned = target.get(seed.returned_id, INGEST_READER)
        assert returned is not None and returned.status is Status.CANDIDATE
        assert all(tombstoned(target, item) for item in _stoned(seed))
        assert not target.is_erased(seed.recreated)
        assert target.get_person(seed.recreated) is not None
        assert [key.public_key for key in target.list_keys(seed.recreated)] == ["Q" * 43]

        # The erased-person guard holds on the target, and the re-created person is not erased.
        with pytest.raises(ErasedPerson):
            target.put_key(make_key(seed.erased, public_key="I" * 43), actor="op")
        target.put_key(make_key(seed.recreated, public_key="M" * 43), actor="op")


@pytest.mark.parametrize("source_name", ADAPTERS)
def test_an_archive_holds_no_secret_of_any_adapter(source_name: str, tmp_path: Path) -> None:
    clock = FakeClock()
    with _opened(source_name, tmp_path, FakeEmbedder(64), clock) as source:
        _seeded(source, clock)
        source.put_token(make_token(secret_hash=_CONTROL_HASH), actor="seed")
        _export(source, tmp_path / "a", clock)
        root = tmp_path / "a"
        paths = sorted(root.rglob("*"))
        stored = b"".join(path.read_bytes() for path in paths if path.is_file())
        names = "\n".join(str(path.relative_to(root)) for path in paths)
        leaks = _leaks(_secret(source), stored, names)
    found = _CONTROL_HASH.encode() in stored
    assert found
    assert leaks == [False] * 10
