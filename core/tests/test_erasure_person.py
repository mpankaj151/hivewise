"""Erasing a person (spec Erasure > `kb forget --person <id>`): everything they wrote.

Every item they authored, linked to their id or unlinked under one of their confirmed speaker
names, and every item in their own person scope, is erased with tombstones under every key of
the erasure; a candidate or expired row of theirs goes with none. Their sources merged into
other items leave them, with their corroborations, and each target's trust is recomputed. A
held item their key signed and someone else wrote is declined. Corroborators who read an item
are told. Only the person or an admin may run it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from hivewise_core.erasure import forget_person, resolve_person
from hivewise_core.errors import NotAuthorised, NotFound
from hivewise_core.matching import close_question
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import NoticeKind, Person
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    LinkType,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import Store
from hivewise_core.testing.erasure import SPOKEN, blocked, context, kept
from hivewise_core.testing.factories import ALICE, BOB, SOLO, T0, FakeClock, make_item, make_key
from hivewise_core.testing.questions import make_question
from hivewise_core.testing.scope_leaks import ACME, CAROL
from hivewise_core.testing.sources import speaker_persons
from hivewise_core.trust import compute_trust
from hivewise_sqlite.store import SqliteStore


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    made: Store
    if request.param == "memory":
        made = MemoryStore(FakeEmbedder(16), clock=clock)
    else:
        made = SqliteStore(":memory:", FakeEmbedder(16), clock=clock)
    for person in speaker_persons():
        made.put_person(person, actor="seed")
    yield made
    made.close()


def _got(store: Store, item_id: str) -> Item:
    got = store.get(item_id, SOLO)
    assert got is not None
    return got


def _source(link: str) -> Source:
    return Source(type="session", link=link, excerpt="said so", captured_at=T0)


def test_everything_they_wrote_goes_and_is_blocked(store: Store, clock: FakeClock) -> None:
    a = kept(store, "Carol's platform claim.")
    b = kept(store, "Carol's org claim.", scope=ACME)
    alices = kept(store, "Alice's claim.", author=ALICE)
    done = forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    assert done.forgotten == sorted([a.core.id, b.core.id])
    assert store.get(a.core.id, SOLO) is None and store.get(alices.core.id, SOLO) is not None
    assert blocked(store, "Carol's platform claim.", CAROL)
    assert not blocked(store, "Carol's platform claim.", ALICE)  # another author may add it
    actions = [(e.action, e.item_id, e.related_id) for e in store.query_audit()]
    assert ("forget_person", None, "p3") in actions and ("forget", a.core.id, None) in actions


def test_a_name_matches_only_unlinked_authors(store: Store, clock: FakeClock) -> None:
    # Review Focus 2
    store.put_person(
        Person(person_id="p9", display_name="Carol C.", teams=["platform"], org="acme"),
        actor="seed",
    )
    spoken = kept(store, "Said by an unlinked Carol C.", author=SPOKEN)
    linked = kept(
        store,
        "Said by another Carol C.",
        author=Author(person_id="p9", display_name="Carol C.", harvester_id="h9"),
    )
    kept(store, "Carol's own platform claim.")  # CAROL: linked, display name "Carol"
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert spoken.core.id in done.forgotten and store.get(linked.core.id, SOLO) is not None
    assert blocked(
        store,
        "Said by an unlinked Carol C.",
        Author(person_id=None, display_name="CAROL C.", harvester_id="x"),
    )
    assert blocked(
        store,
        "Said by an unlinked Carol C.",
        Author(person_id="p3", display_name="Renamed", harvester_id="h3"),
    )
    # Her own claim, re-harvested unlinked under her confirmed speaker name by another
    # harvester, is blocked (decision 3).
    assert blocked(
        store,
        "Carol's own platform claim.",
        Author(person_id=None, display_name="Carol C.", harvester_id="source:standup"),
    )
    # Under a Slack profile name she never confirmed, it is not (decision 3's accepted cost).
    assert not blocked(
        store,
        "Carol's own platform claim.",
        Author(person_id=None, display_name="Carol Carter", harvester_id="source:standup"),
    )


def test_their_merged_entries_leave_other_items(store: Store, clock: FakeClock) -> None:
    target = kept(store, "Alice's platform claim.", author=ALICE)
    carols = make_item(claim="Carol's copy, merged.", author=CAROL)
    store.merge(
        target.core.id,
        carols.core.id,
        [_source("https://example.test/carol/1"), _source("https://example.test/carol/2")],
        "p3",
        author=CAROL,
        content_hash=carols.content_hash,
        actor="t",
    )
    bobs = make_item(claim="Bob's copy, merged.", author=BOB)
    store.merge(
        target.core.id,
        bobs.core.id,
        bobs.core.sources,
        "p2",
        author=BOB,
        content_hash=bobs.content_hash,
        actor="t",
    )
    merged = _got(store, target.core.id)
    assert [e.item_id for e in merged.merged_sources] == [carols.core.id] * 2 + [bobs.core.id]
    used = context(store, clock)

    done = forget_person(store, "p3", runner="p0", context=used, actor="p0")

    after = _got(store, target.core.id)
    assert [e.item_id for e in after.merged_sources] == [bobs.core.id]
    assert [c.person_id for c in after.corroborated_by] == ["p2"]
    trust = compute_trust(after, store.list_votes(target.core.id), authority=used.source_authority)
    assert after.trust == trust and trust != merged.trust
    assert done.unmerged == [(target.core.id, carols.core.id)]
    assert blocked(store, "Carol's copy, merged.", CAROL)
    forgot = [(e.item_id, e.related_id) for e in store.query_audit() if e.action == "forget_merged"]
    assert forgot == [(carols.core.id, target.core.id)]
    assert done.tombstones == 3  # one set: person:p3, name:carol, and her speaker name


def test_their_speaker_name_entries_leave_other_items(store: Store, clock: FakeClock) -> None:
    target = kept(store, "Alice's platform claim.", author=ALICE)
    spoken = make_item(claim="Said in standup, restated.", author=SPOKEN)
    store.merge(
        target.core.id,
        spoken.core.id,
        spoken.core.sources,
        None,
        author=SPOKEN,
        content_hash=spoken.content_hash,
        signer_key_id=None,
        actor="t",
    )
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    after = store.get(target.core.id, SOLO)
    assert after is not None and spoken.core.id not in [e.item_id for e in after.merged_sources]
    assert (target.core.id, spoken.core.id) in done.unmerged
    assert blocked(store, "Said in standup, restated.", SPOKEN)


def test_their_own_entries_merged_into_their_rows_stay_blocked(
    store: Store, clock: FakeClock
) -> None:
    a = kept(store, "Carol's platform claim.")
    b = make_item(claim="Carol's restatement, in other words.", author=CAROL)
    store.merge(
        a.core.id,
        b.core.id,
        b.core.sources,
        None,
        author=CAROL,
        content_hash=b.content_hash,
        signer_key_id=None,
        actor="t",
    )
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert blocked(store, "Carol's restatement, in other words.", CAROL)
    assert done.merged_forgotten == [(a.core.id, b.core.id)]
    actions = [(e.action, e.item_id, e.related_id) for e in store.query_audit()]
    assert ("forget_merged", b.core.id, a.core.id) in actions


def test_an_item_written_after_the_plan_is_erased_and_listed(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept(store, "Carol's platform claim.")
    late = make_item(claim="Pushed between the plan and the batch.", author=CAROL)
    pending = [late]
    real = store.batch

    @contextmanager
    def batch() -> Iterator[None]:
        # A push that commits after forget_person resolved her and before its batch starts.
        while pending:
            store.insert([pending.pop()], actor="push")
        with real():
            yield

    monkeypatch.setattr(store, "batch", batch)
    done = forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    assert store.get(late.core.id, SOLO) is None
    assert blocked(store, "Pushed between the plan and the batch.", CAROL)
    assert late.core.id in done.forgotten and done.found_in_batch == [late.core.id]


def test_candidates_and_expired_rows_go_without_a_stone(store: Store, clock: FakeClock) -> None:
    candidate = kept(store, "Carol's candidate, never approved.", status=Status.CANDIDATE)
    expired = kept(store, "Carol's expired candidate.", status=Status.EXPIRED)
    done = forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    assert done.discarded == sorted([candidate.core.id, expired.core.id])
    assert (done.forgotten, done.tombstones) == ([], 0)
    for item in (candidate, expired):
        assert store.get(item.core.id, SOLO) is None
        assert not blocked(store, item.core.claim, CAROL)


def test_held_items_follow_who_wrote_them(store: Store, clock: FakeClock) -> None:
    key = make_key("p3")
    store.put_key(key, actor="seed")

    def held(claim: str, author: Author) -> Item:
        item = make_item(
            Status.HELD,
            claim=claim,
            author=author,
            approval=Approval(approver="p3", approved_at=T0),
        ).replace(signer_key_id=key.key_id)
        store.insert([item], actor="seed")
        return item

    hers = held("Carol's held claim.", CAROL)
    alices = held("Alice's held claim, approved on Carol's device.", ALICE)
    done = forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    assert done.forgotten == [hers.core.id] and done.declined == [alices.core.id]
    assert store.get(hers.core.id, SOLO) is None and store.get(alices.core.id, SOLO) is None
    assert blocked(store, hers.core.claim, CAROL)
    assert not blocked(store, alices.core.claim, ALICE)


def test_their_own_scope_is_emptied(store: Store, clock: FakeClock) -> None:
    carols_own = Scope.parse("person:p3")
    bobs = kept(store, "Bob's note in Carol's own scope.", author=BOB, scope=carols_own)
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert bobs.core.id in done.forgotten and store.get(bobs.core.id, SOLO) is None


def test_corroborators_are_notified_and_may_add_their_own(store: Store, clock: FakeClock) -> None:
    hers = kept(store, "Carol's platform claim.")
    alices = make_item(claim="Carol's platform claim.", author=ALICE)
    link = "https://example.test/alice/said-so"
    store.merge(
        hers.core.id,
        alices.core.id,
        [_source(link)],
        "p1",
        author=ALICE,
        content_hash=alices.content_hash,
        actor="t",
    )
    done = forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    assert done.notified == ["p1"]
    [notice] = store.list_notices("p1")
    assert (notice.kind, notice.item_id, notice.source_link) == (
        NoticeKind.CO_CONTRIBUTOR,
        None,
        link,
    )
    assert not blocked(store, "Carol's platform claim.", ALICE)


def test_what_they_superseded_and_answered_is_undone(store: Store, clock: FakeClock) -> None:
    older = kept(store, "Deploys happen on Mondays.", author=ALICE, status=Status.SUPERSEDED)
    hers = kept(store, "Deploys happen on Tuesdays.")
    store.link(hers.core.id, LinkType.SUPERSEDES, older.core.id, actor="t")
    question = make_question("When do deploys happen?", asker=ALICE, status=Status.ACTIVE)
    store.insert([question], actor="t")
    used = context(store, clock)
    with store.batch():
        close_question(
            store,
            _got(store, question.core.id),
            _got(store, hers.core.id),
            confirmer="p1",
            context=used,
            actor="p1",
        )
    assert _got(store, question.core.id).status is Status.ANSWERED
    clock.tick(hours=1)

    done = forget_person(store, "p3", runner="p3", context=used, actor="p3")

    assert _got(store, older.core.id).status is Status.ACTIVE and older.core.id in done.restored
    assert _got(store, question.core.id).status is Status.ACTIVE


def test_only_the_person_or_an_admin_may(store: Store, clock: FakeClock) -> None:
    hers = kept(store, "Carol's platform claim.")
    with pytest.raises(NotAuthorised):
        forget_person(store, "p3", runner="p1", context=context(store, clock), actor="p1")
    last = store.query_audit()[-1]
    assert (last.action, last.actor, last.related_id) == ("refused_forget_person", "p1", "p3")
    with pytest.raises(NotAuthorised):  # an unknown id, from someone with no authority
        forget_person(store, "ghost", runner="p1", context=context(store, clock), actor="p1")
    assert store.query_audit()[-1].related_id is None  # caller text never reaches the log
    audited = len(store.query_audit())
    with pytest.raises(NotFound):
        forget_person(store, "ghost", runner="p0", context=context(store, clock), actor="p0")
    assert len(store.query_audit()) == audited  # NotFound is unaudited
    # Nothing of p3's changed.
    assert _got(store, hers.core.id) == hers
    assert store.get_person("p3") is not None
    assert all(e.action != "forget_person" for e in store.query_audit())


def test_a_notice_never_goes_to_the_person_erased(store: Store, clock: FakeClock) -> None:
    # An admin erases Carol; Bob's note in her own scope carries her merged entry and her
    # corroboration. With her out of the graph she reads no scope, her own included.
    bobs = kept(
        store, "Bob's note in Carol's own scope.", author=BOB, scope=Scope.parse("person:p3")
    )
    carols = make_item(claim="Bob's note in Carol's own scope.", author=CAROL)
    store.merge(
        bobs.core.id,
        carols.core.id,
        [_source("https://example.test/carol/own")],
        "p3",
        author=CAROL,
        content_hash=carols.content_hash,
        actor="t",
    )
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert bobs.core.id in done.forgotten
    assert "p3" not in done.notified and store.list_notices("p3", include_dismissed=True) == []


def test_restored_never_lists_a_row_the_erasure_removed(store: Store, clock: FakeClock) -> None:
    first, second = sorted([new_item_id(), new_item_id()])
    # B supersedes A, both Carol's, and B sorts first: B's withdrawal restores A, which the
    # next step forgets.
    older = make_item(
        Status.SUPERSEDED, claim="Deploys happen on Mondays.", author=CAROL, id=second
    )
    newer = make_item(claim="Deploys happen on Tuesdays.", author=CAROL, id=first)
    store.insert([older, newer], actor="seed")
    store.link(newer.core.id, LinkType.SUPERSEDES, older.core.id, actor="t")
    done = forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    assert done.forgotten == [first, second]
    assert done.restored == []


def test_a_stale_plan_erases_what_the_batch_finds(store: Store, clock: FakeClock) -> None:
    target = kept(store, "Alice's platform claim.", author=ALICE)
    carols = make_item(claim="Carol's copy, merged.", author=CAROL)
    entry_ids = store.merge(
        target.core.id,
        carols.core.id,
        carols.core.sources,
        "p3",
        author=CAROL,
        content_hash=carols.content_hash,
        actor="t",
    )
    key = make_key("p3")
    store.put_key(key, actor="seed")
    alices = make_item(
        Status.HELD,
        claim="Alice's held claim, approved on Carol's device.",
        author=ALICE,
        approval=Approval(approver="p3", approved_at=T0),
    ).replace(signer_key_id=key.key_id)
    store.insert([alices], actor="seed")
    carol = store.get_person("p3")
    assert carol is not None
    plan = resolve_person(store, carol)
    assert [e.item_id for _, e in plan.merged] == [carols.core.id]
    assert [i.core.id for i in plan.held_signed] == [alices.core.id]
    # Between the plan and the batch: her entry leaves the target, the held item is declined
    # elsewhere, and a push of hers lands.
    store.unmerge(target.core.id, entry_ids, actor="t")
    store.delete_item(alices.core.id, actor="t")
    late = kept(store, "Pushed after the plan was read.")

    done = forget_person(
        store, "p3", runner="p3", context=context(store, clock), actor="p3", plan=plan
    )

    assert (done.unmerged, done.declined) == ([], [])
    assert done.found_in_batch == [late.core.id] and done.forgotten == [late.core.id]
    forgot = [e for e in store.query_audit() if e.action == "forget_merged"]
    assert forgot == []


def test_a_two_source_item_merged_into_their_row_is_stoned_once(
    store: Store, clock: FakeClock
) -> None:
    a = kept(store, "Carol's platform claim.")
    b = make_item(claim="Carol's restatement, from two places.", author=CAROL)
    store.merge(
        a.core.id,
        b.core.id,
        [_source("https://example.test/carol/a"), _source("https://example.test/carol/b")],
        None,
        author=CAROL,
        content_hash=b.content_hash,
        actor="t",
    )
    assert [e.item_id for e in _got(store, a.core.id).merged_sources] == [b.core.id] * 2
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert done.merged_forgotten == [(a.core.id, b.core.id)]
    forgot = [(e.item_id, e.related_id) for e in store.query_audit() if e.action == "forget_merged"]
    assert forgot == [(b.core.id, a.core.id)]
    # Each claim: person:p3 and name:carol (the forget's own), and her speaker name "Carol C."
    assert done.tombstones == 6
    for claim in ("Carol's platform claim.", "Carol's restatement, from two places."):
        assert blocked(store, claim, CAROL)
        assert blocked(
            store, claim, Author(person_id=None, display_name="Carol C.", harvester_id="x")
        )
