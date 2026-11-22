"""Erasing a person (spec Erasure > `kb forget --person <id>`): everything they wrote.

Every item they authored, linked to their id or unlinked under one of their confirmed speaker
names, and every item in their own person scope, is erased with tombstones under every key of
the erasure; a candidate or expired row of theirs goes with none. Their sources merged into
other items leave them, with their corroborations, and each target's trust is recomputed. A
held item their key signed and someone else wrote is declined. Corroborators who read an item
are told. Only the person or an admin may run it.

Their Person record, keys, tokens, votes, notices and direct messages go in the same batch,
and the questions and disputes they held are routed again after it. A write that read them
before the erasure and commits after it writes nothing of theirs and routes nothing to them
(Review Focus 1, ruling R10-1).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import NoReturn

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hivewise_core import erasure
from hivewise_core.classify import ClassifyRole
from hivewise_core.connectors import Document, Segment
from hivewise_core.disputes import RulingOutcome, rule
from hivewise_core.erasure import forget_person, resolve_person
from hivewise_core.errors import ErasedPerson, NotAuthorised, NotFound, StoreError
from hivewise_core.feedback import kb_feedback
from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import erased_person, notice_for_item
from hivewise_core.keys import generate_private_key, public_key_text, sign_items
from hivewise_core.matching import close_question
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import (
    Completer,
    FakeCompleter,
    FakeEmbedder,
    OfflineCompleter,
    TokenBudget,
)
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT, PipelineConfig
from hivewise_core.questions import kb_ask
from hivewise_core.records import (
    MessageKind,
    MessageState,
    NoticeKind,
    OutboxMessage,
    Person,
    Principal,
    SourceState,
)
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    LinkType,
    QuestionState,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.serving import AddResult, kb_add
from hivewise_core.sources import harvest_source
from hivewise_core.store import Reader, Store
from hivewise_core.testing.erasure import (
    SPOKEN,
    Contradicting,
    ErasingCompleter,
    blocked,
    context,
    kept,
    snapshot,
)
from hivewise_core.testing.factories import (
    ALICE,
    BOB,
    BOB_HUMAN,
    SOLO,
    T0,
    FakeClock,
    agent_for,
    make_dispute,
    make_item,
    make_key,
    make_token,
)
from hivewise_core.testing.questions import (
    QUESTION_LINK,
    TEAM_PLATFORM,
    Scripted,
    make_question,
    question_context,
)
from hivewise_core.testing.scope_leaks import ACME, CAROL
from hivewise_core.testing.sources import (
    MODELS,
    FakeConnector,
    graph_of,
    meeting,
    opted_in,
    source_config,
    speaker_persons,
    team_roles,
)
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


# --- the person's record, keys, tokens, votes, notices and duties -----------------------------

# A fifth person in team:platform, and the deploys experts in order: Carol, then her.
EVE = Person(person_id="p5", display_name="Eve", teams=["platform"], org="acme")
OWNERS = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p3", "p5"])])
CAROL_HUMAN = Principal(id="p3", person_id="p3", kind="human")


def _key(store: Store, person_id: str) -> tuple[Ed25519PrivateKey, str]:
    """A fresh key of the person, enrolled; (its private key, its id)."""
    private = generate_private_key()
    record = make_key(person_id, public_key=public_key_text(private))
    store.put_key(record, actor="seed")
    return private, record.key_id


def _token(store: Store, kind: str, owner: str) -> str:
    """A token of `owner`, stored: a person token bound to them, or a bot they own; its id."""
    token = (
        make_token("person", owner) if kind == "person" else make_token("bot", None, owner=owner)
    )
    store.put_token(token, actor="seed")
    return token.token_id


def _deploys_dispute(store: Store, owner: str) -> str:
    """An open platform dispute over two stored ALICE items on "deploys", owned by `owner`
    (ruling PF-3: a reroute reads its members' topics); its id."""
    a = kept(store, "Deploys go out on Tuesdays.", author=ALICE)
    b = kept(store, "Deploys go out on Wednesdays.", author=ALICE)
    dispute = make_dispute([a.core.id, b.core.id], owner=owner)
    store.open_dispute(dispute, actor="seed")
    return dispute.id


def _assigned_question(store: Store, expert: str) -> str:
    """An open platform question ALICE asked on "deploys", assigned to `expert`; its id."""
    question = make_question(
        "When is the deploy window?",
        asker=ALICE,
        status=Status.ACTIVE,
        question_state=QuestionState(assigned_expert=expert),
    )
    store.insert([question], actor="seed")
    return question.core.id


def _erase(
    store: Store, clock: FakeClock, owners: OwnersFile | None = None
) -> Callable[[], object]:
    """An admin's erasure of Carol, in the context read when it runs."""
    return lambda: forget_person(
        store, "p3", runner="p0", context=context(store, clock, owners=owners), actor="p0"
    )


def _audited(store: Store) -> list[tuple[str, str | None, str | None]]:
    return [(e.action, e.item_id, e.related_id) for e in store.query_audit()]


def test_the_person_record_keys_and_tokens_go(store: Store, clock: FakeClock) -> None:
    keys = [_key(store, "p3")[1], _key(store, "p3")[1]]
    tokens = [_token(store, "person", "p3"), _token(store, "bot", "p3")]
    _, alices_key = _key(store, "p1")
    alices_token = _token(store, "person", "p1")
    alices = (store.list_keys("p1"), store.get_token(alices_token))
    clock.tick(hours=1)

    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")

    assert store.get_person("p3") is None and store.list_keys("p3") == []
    for token_id in tokens:
        token = store.get_token(token_id)
        assert token is not None and token.revoked_at == clock.now
    assert (store.list_keys("p1"), store.get_token(alices_token)) == alices
    assert [key.key_id for key in alices[0]] == [alices_key]
    assert sorted(done.keys) == sorted(keys) and sorted(done.tokens) == sorted(tokens)
    assert ("delete_person", None, "p3") in _audited(store)


def test_their_votes_go_and_trust_is_recomputed(store: Store, clock: FakeClock) -> None:
    item = kept(store, "Alice's platform claim.", author=ALICE)
    token, bot = _token(store, "person", "p3"), _token(store, "bot", "p3")
    voters = [
        CAROL_HUMAN,
        agent_for("p3"),
        Principal(id=f"agent:{token}", person_id="p3", kind="agent"),
        Principal(id=f"bot:{bot}", person_id=None, kind="agent"),
        BOB_HUMAN,
    ]
    for voter in voters:
        store.record_vote(item.core.id, voter, "wrong", None, actor="seed")
    used = context(store, clock)
    every = compute_trust(item, store.list_votes(item.core.id), authority=used.source_authority)
    store.update_state(item.core.id, status=Status.CONTESTED, trust=every, actor="seed")

    done = forget_person(store, "p3", runner="p0", context=used, actor="p0")

    votes = store.list_votes(item.core.id)
    assert [vote.principal for vote in votes] == [BOB_HUMAN]
    after = _got(store, item.core.id)
    assert after.trust == compute_trust(after, votes, authority=used.source_authority)
    assert after.trust != every
    assert after.status is Status.CONTESTED and done.votes == 4


def test_notices_and_direct_messages_to_them_go(store: Store, clock: FakeClock) -> None:
    item = kept(store, "Alice's platform claim.", author=ALICE)
    to_carol = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p3", now=T0)
    dismissed = notice_for_item(item, kind=NoticeKind.HELD, recipient="p3", now=T0)
    to_alice = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p1", now=T0)
    for notice in (to_carol, dismissed, to_alice):
        store.put_notice(notice, actor="seed")
    store.dismiss_notice(dismissed.id, dismissed_at=T0, actor="seed")

    def message(recipient: str, *, sent: bool, **fields: object) -> OutboxMessage:
        made = OutboxMessage(
            id=new_item_id(),
            recipients=[recipient],
            created_at=T0,
            not_before=T0,
            **(
                {"state": MessageState.SENT, "attempts": 1, "sent_at": T0, "transport_ref": "r"}
                if sent
                else {}
            ),
            **fields,  # type: ignore[arg-type]
        )
        store.put_message(made, actor="seed")
        return made

    noticed = dict(kind=MessageKind.NOTICE, notice_id=to_carol.id, item_id=item.core.id)
    ruled = dict(kind=MessageKind.DISPUTE_THREAD, dispute_id=new_item_id(), event="ruled")
    failed = dict(state=MessageState.FAILED, attempts=1, error="TransportError")
    carols = [
        message("p3", sent=True, **noticed),
        message("p3", sent=False, **noticed),
        message("p3", sent=True, **ruled),
        message("p3", sent=True, kind=MessageKind.REVIEW_QUEUE, source="standup"),
        message("p3", sent=False, **noticed, **failed),  # tried once: it may have arrived
    ]
    alices = message("p1", sent=True, **ruled)
    # A dispute's group thread holding her is the notifier's to settle (decision 6).
    group = OutboxMessage(
        id=new_item_id(),
        kind=MessageKind.DISPUTE_THREAD,
        dispute_id=new_item_id(),
        event="opened",
        recipients=["p3", "p1"],
        created_at=T0,
        not_before=T0,
        state=MessageState.SENT,
        attempts=1,
        sent_at=T0,
        transport_ref="thread",
    )
    store.put_message(group, actor="seed")
    alices_notices = store.list_notices("p1", include_dismissed=True)

    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")

    assert store.list_notices("p3", include_dismissed=True) == []
    states = []
    for sent in carols:
        got = store.get_message(sent.id)
        assert got is not None
        states.append(got.state)
    assert states == [
        MessageState.RECALL,
        MessageState.CANCELLED,
        MessageState.RECALL,
        MessageState.RECALL,
        MessageState.UNDELETABLE,
    ]
    assert store.get_message(alices.id) == alices
    assert store.get_message(group.id) == group
    assert store.list_notices("p1", include_dismissed=True) == alices_notices
    assert done.notices == 2 and sorted(done.retired) == sorted(m.id for m in carols)


def test_questions_and_disputes_they_held_are_rerouted(store: Store, clock: FakeClock) -> None:
    store.put_person(EVE, actor="seed")
    question_id = _assigned_question(store, "p3")
    dispute_id = _deploys_dispute(store, "p3")

    done = forget_person(
        store, "p3", runner="p0", context=context(store, clock, owners=OWNERS), actor="p0"
    )

    state = _got(store, question_id).question_state
    assert state is not None and state.assigned_expert == "p5"
    dispute = store.get_dispute(dispute_id)
    assert dispute is not None and dispute.owner == "p5"
    assert (done.questions_rerouted, done.disputes_rerouted) == ([question_id], [dispute_id])
    assert not done.reroute_deferred


def test_a_failed_reroute_still_returns_the_erasure(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.put_person(EVE, actor="seed")
    question_id = _assigned_question(store, "p3")
    _deploys_dispute(store, "p3")

    def down(*args: object, **kwargs: object) -> NoReturn:
        raise StoreError("x")

    monkeypatch.setattr(erasure, "reroute_open_disputes", down)
    done = forget_person(
        store, "p3", runner="p0", context=context(store, clock, owners=OWNERS), actor="p0"
    )
    assert done.reroute_deferred and store.get_person("p3") is None
    assert ("reroute_deferred", None, "p3") in _audited(store)
    assert done.questions_rerouted == [question_id] and done.disputes_rerouted == []


def _contested_notices(store: Store, recipient: str) -> list[str]:
    """The item ids of the recipient's undismissed `contested` notices."""
    return [
        n.item_id or "" for n in store.list_notices(recipient) if n.kind is NoticeKind.CONTESTED
    ]


def test_the_next_owner_is_told_of_what_they_held_contested(  # final review M-1
    store: Store, clock: FakeClock
) -> None:
    """Carol owns `deploys` and holds contested notices; after her erasure Eve, next in the
    owners file, gets one for each item still contested, and no second one where she already
    holds one. A notice about an item no longer contested passes to no one."""
    store.put_person(EVE, actor="seed")
    contested = kept(store, "Deploys go out on Tuesdays.", author=ALICE, status=Status.CONTESTED)
    known = kept(store, "Deploys go out at noon.", author=ALICE, status=Status.CONTESTED)
    settled = kept(store, "Deploys freeze on Fridays.", author=ALICE)
    for item in (contested, known, settled):
        notice = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p3", now=T0)
        store.put_notice(notice, actor="seed")
    evens = notice_for_item(known, kind=NoticeKind.CONTESTED, recipient="p5", now=T0)
    store.put_notice(evens, actor="seed")
    assert _contested_notices(store, "p5") == [known.core.id]

    forget_person(
        store, "p3", runner="p0", context=context(store, clock, owners=OWNERS), actor="p0"
    )

    assert sorted(_contested_notices(store, "p5")) == sorted([contested.core.id, known.core.id])
    assert _got(store, contested.core.id).status is Status.CONTESTED
    assert store.list_notices("p3", include_dismissed=True) == []


def test_a_failed_contested_notice_is_audited_not_raised(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.put_person(EVE, actor="seed")
    contested = kept(store, "Deploys go out on Tuesdays.", author=ALICE, status=Status.CONTESTED)
    notice = notice_for_item(contested, kind=NoticeKind.CONTESTED, recipient="p3", now=T0)
    store.put_notice(notice, actor="seed")

    def down(*args: object, **kwargs: object) -> NoReturn:
        raise StoreError("x")

    monkeypatch.setattr(erasure, "notify_contested_owner", down)
    done = forget_person(
        store, "p3", runner="p0", context=context(store, clock, owners=OWNERS), actor="p0"
    )
    assert store.get_person("p3") is None and not done.reroute_deferred
    assert ("contested_notice_deferred", contested.core.id, None) in _audited(store)
    assert _contested_notices(store, "p5") == []


def test_sources_they_own_are_listed_and_left(store: Store, clock: FakeClock) -> None:
    store.put_source_state(
        SourceState(name="standup", scope="team:platform", owner="p3", digest="0" * 64),
        actor="seed",
    )
    before = store.get_source_state("standup")
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert done.sources_owned == ["standup"]
    assert store.get_source_state("standup") == before


def test_a_configured_source_never_opted_in_is_listed_too(  # final review M-5
    store: Store, clock: FakeClock
) -> None:
    """A `[[sources]]` table naming Carol as delegate, with no stored state, is listed once;
    one with a stored state is not listed twice, and one naming someone else not at all."""
    store.put_source_state(
        SourceState(name="standup", scope="team:platform", owner="p3", digest="0" * 64),
        actor="seed",
    )
    configured = [
        source_config("standup", owner="p3", delegate=None),
        source_config("retro"),  # owner p1, delegate p3, never opted in
        source_config("planning", delegate="p2"),
    ]
    used = dataclasses.replace(context(store, clock), sources=configured)
    assert store.get_source_state("retro") is None

    done = forget_person(store, "p3", runner="p0", context=used, actor="p0")

    assert done.sources_owned == ["standup", "retro"]


@pytest.mark.parametrize("raising", ["delete_person", "revoke_token"])
def test_a_failure_inside_the_batch_leaves_everything(  # Review Focus 3
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, raising: str
) -> None:
    kept(store, "Carol's platform claim.")
    kept(store, "Carol's org claim.", scope=ACME)
    alices = kept(store, "Alice's platform claim.", author=ALICE)
    _key(store, "p3")
    _token(store, "person", "p3")
    store.record_vote(alices.core.id, CAROL_HUMAN, "wrong", None, actor="seed")
    notice = notice_for_item(alices, kind=NoticeKind.CONTESTED, recipient="p3", now=T0)
    store.put_notice(notice, actor="seed")
    store.put_message(
        OutboxMessage(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            notice_id=notice.id,
            item_id=alices.core.id,
            recipients=["p3"],
            created_at=T0,
            not_before=T0,
            state=MessageState.SENT,
            attempts=1,
            sent_at=T0,
            transport_ref="r",
        ),
        actor="seed",
    )
    before = snapshot(store)

    def raises_runtime_error(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("down")

    monkeypatch.setattr(store, raising, raises_runtime_error)
    with pytest.raises(RuntimeError):
        forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert snapshot(store) == before
    monkeypatch.undo()
    forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert store.get_person("p3") is None


def test_a_second_run_finds_no_one(store: Store, clock: FakeClock) -> None:
    kept(store, "Carol's platform claim.")
    forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    for runner in ("p0", "p3"):
        with pytest.raises(NotFound):
            forget_person(store, "p3", runner=runner, context=context(store, clock), actor=runner)


def test_the_audit_log_holds_ids_only(store: Store, clock: FakeClock) -> None:
    kept(store, "Carol's platform claim.")
    kept(store, "Said in standup by an unlinked Carol C.", author=SPOKEN)
    target = kept(store, "Alice's platform claim.", author=ALICE)
    carols = make_item(claim="Carol's copy, merged.", author=CAROL)
    store.merge(
        target.core.id,
        carols.core.id,
        [_source("session://carol/1")],
        "p3",
        author=CAROL,
        content_hash=carols.content_hash,
        actor="t",
    )
    _key(store, "p3")
    _token(store, "person", "p3")
    forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    texts = [
        field
        for e in store.query_audit()
        for field in (e.actor, e.action, e.item_id or "", e.related_id or "", e.on_behalf_of or "")
    ]
    words = ("Carol", "carol c.", "platform claim", "session://")
    leaked = any(word in text for text in texts for word in words)
    assert not leaked


# --- writes in flight (Review Focus 1) ---------------------------------------------------------
# Each hook runs the erasure once, between the path's first read and its write, as its model
# call would let it.


def test_erased_person_reads_the_erased_set(store: Store, clock: FakeClock) -> None:
    assert not erased_person(store, "p3") and not erased_person(store, None)
    assert not erased_person(store, "ghost")
    forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert erased_person(store, "p3")
    store.put_person(
        Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme"),
        actor="seed",
        recreate=True,
    )
    assert not erased_person(store, "p3")  # re-created under the same id


@pytest.mark.parametrize("kind", ["meeting", "slack"])
def test_a_harvest_that_read_them_before_the_erasure_queues_nothing_of_theirs(
    store: Store, clock: FakeClock, kind: str
) -> None:
    config = source_config()
    opted_in(store, config)
    said = "The deploy window is Tuesday."
    document = (
        meeting(("Carol C.", said))  # linked to p3 by her speaker name
        if kind == "meeting"
        else Document(  # p3 links no Slack id: the author is unlinked "Carol C."
            connector="fake",
            link="slack://C1/2026-10-01",
            kind="slack",
            text="",
            segments=[Segment(speaker="Carol C.", text=said, slack_user="U0CAROL")],
            captured_at=T0,
        )
    )
    run = harvest_source(
        store,
        config,
        FakeConnector([document]),
        models=MODELS,
        roles=team_roles(extract=ErasingCompleter(OfflineCompleter(), _erase(store, clock))),
        pipeline=PipelineConfig(),
        graph=graph_of(store),
        now=T0 + timedelta(days=1),
    )
    assert (run.queued, run.ignored, run.stopped) == (0, 1, None)
    assert store.list_candidates(None, harvester_ids=["source:standup"]) == []
    assert store.items_of_person("p3", names=["Carol C."]) == []


_TEAM_PATHS = ("team_source", "duplicate", "team_source_by_name", "duplicate_by_name")


def _approved(candidate: Item, approver: str) -> Item:
    approval = Approval(approver=approver, approved_at=T0)
    return candidate.replace(core=candidate.core.model_copy(update={"approval": approval}))


def _in_flight(store: Store, path: str) -> tuple[Item, Scripted]:
    """The approved item `path` ingests, put as its candidate where the path queues one, and
    the classify script that sends it to its last batch (or its duplicate merge)."""
    claim = "Deploys happen on Tuesday."
    if path == "member_push":
        private, key_id = _key(store, "p3")
        item = make_item(
            Status.CANDIDATE,
            claim=claim,
            author=CAROL,
            approval=Approval(approver="p3", approved_at=T0),
        )
        record = store.get_key(key_id)
        assert record is not None
        [signed] = sign_items([item], private, record)
        return signed, Scripted()
    if path == "question":
        flagged = make_question(
            "Who approves the deploys freeze?",
            asker=CAROL,
            approved=False,
            flags=[INJECTION_SUSPECT],
            question_state=QuestionState(assigned_expert="p1"),
        )
        store.put_candidate(flagged)
        return _approved(flagged, "p1"), Scripted()
    author = CAROL if path in ("team_source", "duplicate") else SPOKEN
    queued = make_item(
        Status.CANDIDATE,
        claim=claim,
        author=author.model_copy(update={"harvester_id": "source:standup"}),
        sources=[Source(type="meeting", link="meeting://standup/1", excerpt="x", captured_at=T0)],
    )
    store.put_candidate(queued)
    approved = _approved(queued, "p1")
    neighbour = "Deploys go out on Tuesdays."
    duplicates = [(claim, neighbour)] if path.startswith("duplicate") else []
    return approved, Scripted(duplicates=duplicates)


@pytest.mark.parametrize(
    "path, reason",
    [
        ("member_push", "unknown_key"),  # signed by p3's key on a member's push
        ("team_source", "erased_person"),  # a "standup" candidate authored CAROL
        ("duplicate", "erased_person"),  # that candidate, a duplicate of ALICE's neighbour
        ("question", "erased_person"),  # a flagged question p3 asked, approved by p1
        ("team_source_by_name", "candidate_gone"),  # a "standup" candidate authored SPOKEN
        ("duplicate_by_name", "candidate_gone"),  # that one, a duplicate of ALICE's neighbour
    ],
)
def test_an_ingest_that_passed_step_1_before_the_erasure_writes_nothing_of_theirs(
    store: Store, clock: FakeClock, path: str, reason: str
) -> None:
    # A live neighbour (for "question", an open question ALICE asked), so the classify role
    # is called between the batches.
    if path == "question":
        store.insert([make_question(asker=ALICE, status=Status.ACTIVE)], actor="seed")
    else:
        kept(store, "Deploys go out on Tuesdays.", author=ALICE)
    team = path in _TEAM_PATHS
    if team:
        opted_in(store)
    item, scripted = _in_flight(store, path)
    overrides: dict[str, object] = {}
    if team:
        overrides = {"sources": [source_config()], "models": MODELS}
    elif path == "member_push":
        overrides = {"server_side": False}
    classifier = ClassifyRole(
        ErasingCompleter(scripted, _erase(store, clock)), TokenBudget("classify", None)
    )
    used = question_context(clock, graph=graph_of(store), classifier=classifier, **overrides)

    [result] = ingest(store, [item], actor="t", context=used)

    assert (result.outcome, result.reason) == (WriteOutcome.REJECTED, reason)
    assert store.items_of_person("p3", names=["Carol C."]) == []
    assert store.merged_sources_of_person("p3", names=["Carol C."]) == []
    assert store.corroborations_of_person("p3") == []
    assert (f"reject_{reason}", item.core.id, None) in _audited(store)


@pytest.mark.parametrize("principal", ["human", "bot"])
def test_a_vote_screened_before_the_erasure_is_not_recorded(
    store: Store, clock: FakeClock, principal: str
) -> None:
    item = kept(store, "Alice's platform claim.", author=ALICE)
    bot = _token(store, "bot", "p3")
    if principal == "human":
        voter, reader = CAROL_HUMAN, graph_of(store).reader("p3")
    else:
        voter = Principal(id=f"bot:{bot}", person_id=None, kind="agent")
        reader = Reader(person_id=voter.id, scopes=frozenset({"team:platform"}))
    with pytest.raises(NotFound):
        kb_feedback(
            store,
            item_id=item.core.id,
            principal=voter,
            value="wrong",
            note="Looks stale.",
            reader=reader,
            screen_completer=ErasingCompleter(OfflineCompleter(), _erase(store, clock)),
            screen_budget=TokenBudget("screen", None),
            blocklist=[],
            context=context(store, clock),
            actor=voter.id,
        )
    assert all(vote.principal.id != voter.id for vote in store.list_votes(item.core.id))
    last = store.query_audit()[-1]
    assert (last.action, last.item_id) == ("refused_feedback", item.core.id)


def test_a_kb_add_screened_before_the_erasure_queues_nothing(
    store: Store, clock: FakeClock
) -> None:
    added = kb_add(
        store,
        claim="Deploys happen on Tuesday.",
        source_link="https://example.test/carol/add",
        scope=TEAM_PLATFORM,
        author=CAROL,
        screen_completer=ErasingCompleter(OfflineCompleter(), _erase(store, clock)),
        screen_budget=TokenBudget("screen", None),
        blocklist=[],
    )
    assert added == AddResult(id=None, outcome="blocked", flagged=False)
    assert store.items_of_person("p3") == []


# The round-10 paths (ruling R10-1): each routes to Carol, or notifies her, from a graph read
# before the erasure. Eve (p5) is the next deploys expert, and the erasure's own reroutes read
# the same owners file.


@pytest.mark.parametrize("path", ["question", "dispute"])
def test_a_question_or_dispute_routed_before_the_erasure_names_someone_else(
    store: Store, clock: FakeClock, path: str
) -> None:
    store.put_person(EVE, actor="seed")
    erase = _erase(store, clock, OWNERS)
    if path == "question":
        store.insert([make_question(asker=ALICE, status=Status.ACTIVE)], actor="seed")
        item = make_question("Who owns the deploy freeze?", asker=ALICE)
        completer: Completer = ErasingCompleter(Scripted(), erase)
    else:
        kept(store, "Deploys go out on Tuesdays.", author=ALICE)
        item = make_item(
            Status.CANDIDATE,
            claim="Deploys go out on Wednesdays.",
            approval=Approval(approver="p1", approved_at=T0),
        )
        completer = ErasingCompleter(Contradicting(), erase)
    used = question_context(
        clock,
        graph=graph_of(store),
        owners=OWNERS,
        classifier=ClassifyRole(completer, TokenBudget("classify", None)),
    )

    [result] = ingest(store, [item], actor="t", context=used)

    assert result.outcome is WriteOutcome.WRITTEN
    if path == "question":
        state = _got(store, result.id).question_state
        assert state is not None and state.assigned_expert == "p5"
        assigned = [
            n
            for n in store.list_notices("p5")
            if (n.kind, n.item_id) == (NoticeKind.QUESTION_ASSIGNED, result.id)
        ]
        assert len(assigned) == 1
    else:
        [dispute] = store.list_disputes(item_id=result.id, open_only=True)
        assert dispute.owner == "p5"
    assert store.list_notices("p3", include_dismissed=True) == []


def test_a_contest_after_the_erasure_notifies_no_one_erased(store: Store, clock: FakeClock) -> None:
    store.put_person(EVE, actor="seed")
    item = kept(store, "Alice's platform claim.", author=ALICE)
    used = dataclasses.replace(context(store, clock, owners=OWNERS), contested_threshold=1)
    alice = Principal(id="p1", person_id="p1", kind="human")
    result = kb_feedback(
        store,
        item_id=item.core.id,
        principal=alice,
        value="wrong",
        note="Looks stale.",
        reader=graph_of(store).reader("p1"),
        screen_completer=ErasingCompleter(OfflineCompleter(), _erase(store, clock, OWNERS)),
        screen_budget=TokenBudget("screen", None),
        blocklist=[],
        context=used,
        actor="p1",
    )
    assert result.contested
    assert [vote.principal for vote in store.list_votes(item.core.id)] == [alice]
    assert _got(store, item.core.id).status is Status.CONTESTED
    assert store.list_notices("p3", include_dismissed=True) == []
    # Routed past Carol, erased during the screen, to Eve (final review M-1, Task 6's race).
    assert _contested_notices(store, "p5") == [item.core.id]


@pytest.mark.parametrize("erased", ["asker", "reviewer"])
def test_a_kb_ask_screened_before_the_erasure_queues_nothing(
    store: Store, clock: FakeClock, erased: str
) -> None:
    store.put_person(EVE, actor="seed")
    flags = FakeCompleter([{"flagged": True, "reason": "addresses an AI"}])
    if erased == "reviewer":
        asked = kb_ask(
            store,
            question="Who approves the deploys freeze?",
            where=QUESTION_LINK,
            scope=TEAM_PLATFORM,
            topics=["deploys"],
            asker=ALICE,
            reader=graph_of(store).reader("p1"),
            screen_completer=ErasingCompleter(flags, _erase(store, clock, OWNERS)),
            screen_budget=TokenBudget("screen", None),
            blocklist=[],
            context=context(store, clock, owners=OWNERS),
            actor="p1",
        )
        assert (asked.outcome, asked.flagged) == ("queued", True) and asked.id is not None
        state = _got(store, asked.id).question_state
        assert state is not None and state.assigned_expert == "p5"
        assert store.list_notices("p3", include_dismissed=True) == []
        return
    with pytest.raises(ErasedPerson):
        kb_ask(
            store,
            question="When is the deploy window?",
            where=QUESTION_LINK,
            scope=TEAM_PLATFORM,
            topics=["deploys"],
            asker=CAROL,
            reader=graph_of(store).reader("p3"),
            screen_completer=ErasingCompleter(flags, _erase(store, clock)),
            screen_budget=TokenBudget("screen", None),
            blocklist=[],
            context=context(store, clock),
            actor="p3",
        )
    assert store.items_of_person("p3") == []


def test_a_ruling_checked_before_the_erasure_is_not_written(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.put_person(EVE, actor="seed")
    dispute_id = _deploys_dispute(store, "p3")
    erase = _erase(store, clock, OWNERS)
    real = store.batch
    fired = False

    @contextmanager
    def batch() -> Iterator[None]:
        # The first batch is rule's: the erasure lands just before it opens, and its own
        # batches pass straight through.
        nonlocal fired
        if not fired:
            fired = True
            erase()
        with real():
            yield

    monkeypatch.setattr(store, "batch", batch)
    with pytest.raises(ErasedPerson):
        rule(
            store,
            dispute_id,
            outcome=RulingOutcome.REPLACE,
            owner="p3",
            claim="Deploys are on Wednesday.",
            context=context(store, clock, owners=OWNERS),
            blocklist=[],
            actor="p3",
        )
    assert store.items_of_person("p3") == []
    dispute = store.get_dispute(dispute_id)
    assert dispute is not None and dispute.closed_at is None and dispute.owner == "p5"
