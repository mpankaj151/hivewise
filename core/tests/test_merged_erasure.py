"""Erasure on a merged id (spec Erasure > A merged id): an item merged into another has no row,
so `kb forget` and `kb retract` on its id remove its merged entries, write tombstones from the
entry's content hash and recorded author, and recompute the target's trust. Who may do either
is `can_erase`'s, over the target with the entry's author as its author."""

from __future__ import annotations

from collections.abc import Iterator, Sequence

import pytest

from hivewise_core.config import Config, build_classifier
from hivewise_core.errors import NotAuthorised, NotFound
from hivewise_core.ingest import WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import IngestContext, tombstoned
from hivewise_core.keys import generate_private_key, public_key_text, sign_items
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.records import (
    Person,
    Tombstone,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import Author, Item, Scope, Source, Status, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import ErasureReport, Store
from hivewise_core.testing.factories import (
    ALICE_PERSON,
    BOB,
    BOB_PERSON,
    SOLO,
    T0,
    FakeClock,
    make_item,
    make_key,
)
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY, compute_trust
from hivewise_core.withdrawal import WithdrawalReport, forget_item, retract
from hivewise_sqlite.store import SqliteStore

CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
DAVE = Author(person_id="p4", display_name="Dave", harvester_id="h4")
CAROL_PERSON = Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme")
DAVE_PERSON = Person(person_id="p4", display_name="Dave", teams=["platform"], org="acme")
EVE_PERSON = Person(person_id="p5", display_name="Eve", admin=True)  # an admin in no team
FRANK_PERSON = Person(person_id="p6", display_name="Frank")  # reads no team and no org
PERSONS = (ALICE_PERSON, BOB_PERSON, CAROL_PERSON, DAVE_PERSON, EVE_PERSON, FRANK_PERSON)
ACME = Scope(kind="org", id="acme")  # every fixture person but Eve and Frank reads it
NOT_ON_THE_LIST = (
    "^not the item's author, an eligible listed expert, the person in its person scope or an admin$"
)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    embedder = FakeEmbedder(dimension=64)
    if request.param == "memory":
        yield MemoryStore(embedder, clock=clock)
        return
    sqlite = SqliteStore(":memory:", embedder, clock=clock)
    yield sqlite
    sqlite.close()


def _context(
    clock: FakeClock, *, persons: Sequence[Person] = PERSONS, experts: Sequence[str] = ()
) -> IngestContext:
    """A context over `persons` on the store's clock, `experts` listed for deploy topics;
    every pair it classifies is unrelated."""
    owners = OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=list(experts))])
    return IngestContext(
        classifier=build_classifier(Config()),
        shortlist_k=10,
        graph=ScopeGraph.from_persons(persons),
        owners=owners,
        now=clock,
    )


def _kept(store: Store, claim: str) -> Item:
    """A live item by Alice in org:acme, on topic deploys."""
    item = make_item(claim=claim, scope=ACME)
    store.insert([item], actor="ingest")
    return _got(store, item.core.id)


def _got(store: Store, item_id: str) -> Item:
    got = store.get(item_id, SOLO)
    assert got is not None
    return got


def _copy(store: Store, target: Item, author: Author) -> Item:
    """The author's own copy of the target's claim, approved by the author and signed by a key
    enrolled for them now, as a member push carries it."""
    candidate = make_item(Status.CANDIDATE, claim=target.core.claim, scope=ACME, author=author)
    store.put_candidate(candidate)
    assert author.person_id is not None
    approved = store.approve(candidate.core.id, author.person_id)
    key = generate_private_key()
    record = make_key(author.person_id, public_key=public_key_text(key))
    store.put_key(record, actor="t")
    [signed] = sign_items([approved], key, record)
    return signed


def _merged_through_ingest(
    store: Store, target: Item, author: Author, context: IngestContext
) -> Item:
    """The author's copy of the target's claim, ingested: it merges into the target as an
    exact duplicate, so its id has no row, only merged entries."""
    copy = _copy(store, target, author)
    [result] = ingest(store, [copy], actor="t", context=context)
    assert result == WriteResult(
        id=copy.core.id, outcome=WriteOutcome.MERGED, target_id=target.core.id
    )
    assert store.get(copy.core.id, SOLO) is None
    return copy


def _merged(store: Store, target: Item, author: Author) -> str:
    """A merged entry for the author's copy of the target's claim, corroborating it as
    ingest's merge does; the merged item's id."""
    item_id = new_item_id()
    source = Source(
        type="session",
        link=f"https://example.test/{item_id}",
        excerpt=f"{author.display_name} said so",
        captured_at=T0,
    )
    store.merge(
        target.core.id,
        item_id,
        [source],
        author.person_id,
        author=author,
        content_hash=target.content_hash,
        actor="t",
    )
    return item_id


def _stones(store: Store, content_hash: str, author: Author) -> list[Tombstone | None]:
    """The stone, or None, under each of the author's keys and then the author-free one."""
    secret = store.get_meta().secret
    keys: list[str | None] = [*author_keys(author), None]
    return [store.has_tombstone(keyed_hash(secret, content_hash, key)) for key in keys]


def _actions(store: Store, item_id: str) -> list[str]:
    return [event.action for event in store.query_audit(item_id=item_id)]


def _withdrawal(item_id: str, tombstones: int) -> WithdrawalReport:
    """The withdrawal report of an erasure on a merged id: nothing withdrawn, its stones."""
    return WithdrawalReport(
        item_id=item_id,
        unlinked=0,
        disputes_left=[],
        disputes_closed=[],
        restored=[],
        rechecked=[],
        notified=[],
        tombstones=tombstones,
    )


def test_forget_on_a_merged_id_unmerges_tombstones_the_entry_author_and_recomputes_trust(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    target = _kept(store, "Deploys freeze on Fridays.")
    bobs = _merged_through_ingest(store, target, BOB, context)
    merged = _got(store, target.core.id)
    assert [m.item_id for m in merged.merged_sources] == [bobs.core.id]
    assert [c.person_id for c in merged.corroborated_by] == ["p2"]
    assert merged.trust == 0.6  # a session source and one corroborating person
    clock.tick(hours=1)

    erasure, withdrawal = forget_item(
        store, bobs.core.id, person_id="p2", everyone=False, context=context, actor="p2"
    )

    assert erasure == ErasureReport(
        item_id=bobs.core.id,
        removed=False,
        tombstones=2,
        unlinked=0,
        restored=[],
        co_contributors=[],
    )
    assert withdrawal == _withdrawal(bobs.core.id, 2)
    after = _got(store, target.core.id)
    assert (after.merged_sources, after.corroborated_by) == ([], [])
    assert after.trust == compute_trust(after, [], authority=DEFAULT_SOURCE_AUTHORITY) == 0.5
    *by_key, author_free = _stones(store, bobs.content_hash, BOB)
    assert author_keys(BOB) == ["person:p2", "name:bob"]
    for stone in by_key:
        assert stone is not None
        assert (stone.item_id, stone.kind, stone.time) == (
            bobs.core.id,
            TombstoneKind.FORGET,
            clock.now,
        )
    assert author_free is None
    last = store.query_audit(item_id=bobs.core.id)[-1]
    assert (last.action, last.related_id, last.actor) == ("forget_merged", target.core.id, "p2")

    # Bob's claim cannot come back; Alice's copy is untouched and still hers to keep.
    again = _copy(store, target, BOB)
    [blocked] = ingest(store, [again], actor="t", context=context)
    assert blocked.outcome is WriteOutcome.BLOCKED
    kept = _got(store, target.core.id)
    assert (kept.core, kept.status, kept.merged_sources) == (target.core, Status.ACTIVE, [])
    assert not tombstoned(store, kept)


def test_retract_on_a_merged_id_writes_retraction_stones_and_never_weakens_a_forget(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    first = _kept(store, "Deploys freeze on Fridays.")
    second = _kept(store, "Deploys need two approvals.")
    bobs = _merged_through_ingest(store, first, BOB, context)
    later = _merged_through_ingest(store, second, BOB, context)
    secret = store.get_meta().secret
    person_key = keyed_hash(secret, later.content_hash, "person:p2")
    forgot = store.put_tombstone(new_item_id(), person_key, TombstoneKind.FORGET)
    clock.tick(hours=1)

    report = retract(store, bobs.core.id, person_id="p2", context=context, actor="p2")

    assert report == _withdrawal(bobs.core.id, 2)
    *by_key, author_free = _stones(store, bobs.content_hash, BOB)
    for stone in by_key:
        assert stone is not None
        assert (stone.item_id, stone.kind, stone.time) == (
            bobs.core.id,
            TombstoneKind.RETRACTION,
            clock.now,
        )
    assert author_free is None
    after = _got(store, first.core.id)
    assert (after.status, after.merged_sources, after.corroborated_by, after.trust) == (
        Status.ACTIVE,
        [],
        [],
        0.5,
    )
    last = store.query_audit(item_id=bobs.core.id)[-1]
    assert (last.action, last.related_id) == ("retract_merged", first.core.id)

    # A forget stone already standing under Bob's person key stays one: only the name key's
    # retraction is written.
    clock.tick(hours=1)
    report = retract(store, later.core.id, person_id="p2", context=context, actor="p2")

    assert report == _withdrawal(later.core.id, 1)
    assert store.has_tombstone(person_key) == forgot  # kind, time and item id unchanged
    name_stone = store.has_tombstone(keyed_hash(secret, later.content_hash, "name:bob"))
    assert name_stone is not None
    assert (name_stone.item_id, name_stone.kind, name_stone.time) == (
        later.core.id,
        TombstoneKind.RETRACTION,
        clock.now,
    )
    assert _got(store, second.core.id).merged_sources == []


def test_erasing_a_merged_id_needs_authority_and_keeps_the_other_persons_entries(
    store: Store, clock: FakeClock
) -> None:
    # Frank (p6) is listed for deploys but cannot read org:acme; Eve (p5) is an admin.
    context = _context(clock, experts=["p6"])
    target = _kept(store, "Deploys freeze on Fridays.")
    bobs = _merged(store, target, BOB)
    daves = _merged(store, target, DAVE)
    before = _got(store, target.core.id)
    clock.tick(hours=1)

    # Carol is neither the entry's author, a listed expert nor an admin; Frank is an expert
    # who cannot read the target's scope.
    for person_id in ("p3", "p6"):
        with pytest.raises(NotAuthorised, match=NOT_ON_THE_LIST):
            forget_item(
                store, bobs, person_id=person_id, everyone=False, context=context, actor=person_id
            )
        with pytest.raises(NotAuthorised, match=NOT_ON_THE_LIST):
            retract(store, bobs, person_id=person_id, context=context, actor=person_id)
    assert _actions(store, bobs) == ["refused_forget", "refused_retract"] * 2
    assert _got(store, target.core.id) == before
    assert _stones(store, target.content_hash, BOB) == [None, None, None]

    erasure, withdrawal = forget_item(
        store, bobs, person_id="p5", everyone=False, context=context, actor="p5"
    )

    assert (erasure.tombstones, withdrawal.tombstones) == (2, 2)
    after = _got(store, target.core.id)
    assert [m.item_id for m in after.merged_sources] == [daves]
    assert [c.person_id for c in after.corroborated_by] == ["p4"]
    assert after.trust == 0.6  # Dave still corroborates it
    assert _stones(store, target.content_hash, DAVE) == [None, None, None]
    assert _actions(store, daves) == []


def test_forget_everyone_on_a_merged_id_writes_the_author_free_stone(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    target = _kept(store, "Deploys freeze on Fridays.")
    bobs = _merged(store, target, BOB)
    clock.tick(hours=1)

    # The entry's author may forget it, but not for everyone.
    with pytest.raises(
        NotAuthorised, match="^only an eligible listed expert or an admin may forget for everyone$"
    ):
        forget_item(store, bobs, person_id="p2", everyone=True, context=context, actor="p2")
    assert _actions(store, bobs) == ["refused_forget"]
    assert _stones(store, target.content_hash, BOB) == [None, None, None]
    assert len(_got(store, target.core.id).merged_sources) == 1

    erasure, withdrawal = forget_item(
        store, bobs, person_id="p5", everyone=True, context=context, actor="p5"
    )

    assert (erasure.tombstones, withdrawal.tombstones) == (3, 3)
    for stone in _stones(store, target.content_hash, BOB):
        assert stone is not None
        assert (stone.item_id, stone.kind, stone.time) == (bobs, TombstoneKind.FORGET, clock.now)
    assert _got(store, target.core.id).merged_sources == []
    # The author-free stone blocks the claim in that scope for every author, Carol included.
    carols = make_item(claim=target.core.claim, scope=ACME, author=CAROL)
    assert _stones(store, carols.content_hash, CAROL)[:2] == [None, None]
    assert tombstoned(store, carols)


def test_a_person_with_two_merged_entries_stops_corroborating_only_when_both_are_erased(
    store: Store, clock: FakeClock
) -> None:
    context = _context(clock)
    target = _kept(store, "Deploys freeze on Fridays.")
    m1 = _merged(store, target, BOB)
    m2 = _merged(store, target, BOB)
    # Each merge mints its own corroboration.
    assert [c.person_id for c in _got(store, target.core.id).corroborated_by] == ["p2", "p2"]

    forget_item(store, m1, person_id="p2", everyone=False, context=context, actor="p2")

    after_first = _got(store, target.core.id)
    assert [m.item_id for m in after_first.merged_sources] == [m2]
    assert [c.person_id for c in after_first.corroborated_by] == ["p2", "p2"]

    forget_item(store, m2, person_id="p2", everyone=False, context=context, actor="p2")

    after_second = _got(store, target.core.id)
    assert after_second.merged_sources == []
    assert all(c.person_id != "p2" for c in after_second.corroborated_by)
    assert after_first.trust - after_second.trust == pytest.approx(0.1)


def test_an_id_with_neither_a_row_nor_an_entry_is_not_found(store: Store, clock: FakeClock) -> None:
    context = _context(clock)
    target = _kept(store, "Deploys freeze on Fridays.")
    bobs = _merged(store, target, BOB)
    absent = new_item_id()

    # Not found even for an admin forgetting for everyone, and nothing is audited or written.
    with pytest.raises(NotFound):
        forget_item(store, absent, person_id="p5", everyone=True, context=context, actor="p5")
    with pytest.raises(NotFound):
        retract(store, absent, person_id="p5", context=context, actor="p5")
    assert _actions(store, absent) == []
    assert store.tombstones_since(T0) == []

    # A merged id erased once has no entry left, so it is not found the second time.
    forget_item(store, bobs, person_id="p2", everyone=False, context=context, actor="p2")
    erased = _got(store, target.core.id)
    actions = _actions(store, bobs)
    stones = store.tombstones_since(T0)
    clock.tick(hours=1)
    with pytest.raises(NotFound):
        forget_item(store, bobs, person_id="p2", everyone=False, context=context, actor="p2")
    with pytest.raises(NotFound):
        retract(store, bobs, person_id="p2", context=context, actor="p2")
    assert _actions(store, bobs) == actions
    assert store.tombstones_since(T0) == stones
    assert _got(store, target.core.id) == erased
