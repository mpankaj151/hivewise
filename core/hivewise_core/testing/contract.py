"""The adapter contract. Subclass, provide a `store` fixture, and every test runs against it."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest

from hivewise_core.errors import CandidateError, ErasedPerson, NotFound, StoreError
from hivewise_core.ingest_context import audit, tombstoned
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import (
    AuditEvent,
    Identities,
    MessageKind,
    MessageState,
    NeedsReviewChunk,
    Notice,
    NoticeKind,
    OutboxMessage,
    Person,
    Principal,
    SourceState,
    TombstoneKind,
    Vote,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import (
    LIVE_STATUSES,
    Approval,
    Author,
    Corroboration,
    Item,
    Kind,
    Link,
    LinkType,
    MergedSource,
    QuestionCore,
    QuestionState,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import (
    BAD_PERSON_ID,
    ERASED_ID_MAX,
    SEARCH_MAX,
    InsertOutcome,
    Reader,
    SearchQuery,
    Store,
    StoreSnapshot,
    erasable_ids,
    superseded_predecessors,
)
from hivewise_core.testing.factories import (
    ALICE,
    ALICE_HUMAN,
    ALICE_PERSON,
    BOB,
    BOB_HUMAN,
    BOB_PERSON,
    FINANCE,
    PLATFORM,
    SOLO,
    T0,
    FakeClock,
    agent_for,
    make_dispute,
    make_item,
    make_key,
    make_token,
)
from hivewise_core.testing.portability import (
    SYNTHETIC_SECRET,
    assert_restored,
    forgotten_claim,
    restore_under_secret_of,
    same_secret,
    seed_everything,
)


def _notice(recipient: str, kind: NoticeKind, item_id: str | None, **overrides: Any) -> Notice:
    base: dict[str, Any] = dict(
        id=new_item_id(),
        recipient=recipient,
        kind=kind,
        item_id=item_id,
        source_link="session://1",
        excerpt="deploys on tuesday",
        captured_at=T0,
        created_at=T0,
    )
    base.update(overrides)
    return Notice(**base)


def _three_messages(
    item: str, other: str, notice: str, dispute: str
) -> tuple[OutboxMessage, OutboxMessage, OutboxMessage]:
    """m1, a PENDING NOTICE to p1 naming `notice` and `item`, created T0; m2, a SENT
    DISPUTE_THREAD to p1 and p3 naming `dispute`, created T0+1m, sent T0+2m, `included`
    [`other`]; m3, a PENDING REVIEW_QUEUE to p3 from `standup`, created T0+3m."""
    m1 = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.NOTICE,
        recipients=["p1"],
        notice_id=notice,
        item_id=item,
        created_at=T0,
        not_before=T0,
    )
    m2 = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.DISPUTE_THREAD,
        recipients=["p1", "p3"],
        dispute_id=dispute,
        event="opened",
        created_at=T0 + timedelta(minutes=1),
        not_before=T0 + timedelta(minutes=1),
        state=MessageState.SENT,
        sent_at=T0 + timedelta(minutes=2),
        included=[other],
    )
    m3 = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.REVIEW_QUEUE,
        recipients=["p3"],
        source="standup",
        created_at=T0 + timedelta(minutes=3),
        not_before=T0 + timedelta(minutes=3),
    )
    return m1, m2, m3


def _message_ids(messages: Sequence[OutboxMessage]) -> list[str]:
    return [m.id for m in messages]


# --- person erasure: the shared records ------------------------------------------------------

# An unlinked speaker whose display name is one of Alice's speaker names.
UNLINKED = Author(person_id=None, display_name="Alice A.", harvester_id="source:standup")

# The rows _erased_setup makes before the erasure, and the new item the refused writes would
# create, under fixed ids so _erased_write and _erased_state find them in any fresh store.
_BOB_CANDIDATE = new_item_id()
_BOB_QUESTION = new_item_id()
_BOB_ITEM = new_item_id()
_BOB_DISPUTE = new_item_id()
_BOB_BOT = new_item_id()
_BOB_ASKED = new_item_id()
_NEW_ITEM = new_item_id()


def _bobs(status: Status = Status.ACTIVE, **overrides: Any) -> Item:
    """An item Bob wrote and, unless it is a candidate, approved."""
    if status != Status.CANDIDATE:
        overrides.setdefault("approval", Approval(approver="p2", approved_at=T0))
    return make_item(status, author=BOB, **overrides)


def _bobs_question(
    item_id: str, state: QuestionState | None, status: Status = Status.ACTIVE, asker: str = "p2"
) -> Item:
    """An open question Bob wrote, asked by `asker` (Bob by default), in the state given."""
    return _bobs(
        status,
        id=item_id,
        kind=Kind.OPEN_QUESTION,
        claim="When is the deploy window?",
        question=QuestionCore(asked_by=asker, asked_at=T0, origin_link="kb://ask/9"),
    ).replace(question_state=state)


def _erased_setup(store: Store) -> None:
    """Alice's and Bob's persons, and the rows the guarded writes act on, made before Alice is
    erased: Bob's candidate, open question and item, a dispute Bob owns, a bot he owns, and
    a candidate question he asked and approved, which an insert would promote."""
    store.put_person(ALICE_PERSON, actor="t")
    store.put_person(BOB_PERSON, actor="t")
    store.put_candidate(_bobs(Status.CANDIDATE, id=_BOB_CANDIDATE, claim="Bob's queued claim."))
    store.insert(
        [
            _bobs(id=_BOB_ITEM, claim="Bob's claim."),
            _bobs_question(_BOB_QUESTION, QuestionState()),
        ],
        actor="t",
    )
    store.open_dispute(make_dispute([_BOB_ITEM], id=_BOB_DISPUTE, owner="p2"), actor="t")
    store.put_token(
        make_token("bot", None, token_id=_BOB_BOT, owner="p2", scopes=["team:platform"]),
        actor="t",
    )
    store.put_candidate(_bobs_question(_BOB_ASKED, None, Status.CANDIDATE))
    store.approve(_BOB_ASKED, "p2")


def _erased_state(store: Store) -> tuple[object, ...]:
    """Every record a guarded write of _erased_write could change."""
    return (
        [
            store.get(item_id, SOLO)
            for item_id in (_BOB_CANDIDATE, _BOB_QUESTION, _BOB_ITEM, _BOB_ASKED)
        ],
        store.get(_NEW_ITEM, SOLO),
        store.list_votes(_BOB_ITEM),
        store.list_disputes(open_only=False),
        store.list_tokens("p1"),
        store.list_tokens("p2"),
        store.list_keys("p1"),
        store.list_notices("p1", include_dismissed=True),
        store.list_messages(),
        store.list_source_states(),
        store.query_audit(),
    )


def _erased_write(store: Store, write: str, clock: FakeClock) -> None:
    """The guarded write `write` names, each naming p1 (Alice) in its field, over the rows
    _erased_setup made."""
    if write == "put_candidate":
        store.put_candidate(make_item(Status.CANDIDATE, id=_NEW_ITEM, claim="Alice's new claim."))
    elif write == "put_candidate_asker":
        # Bob's unapproved candidate question that Alice asked: only its asker names her.
        store.put_candidate(_bobs_question(_NEW_ITEM, None, Status.CANDIDATE, asker="p1"))
    elif write == "insert_question_state":
        # A new question of Bob's whose state alone names her.
        store.insert([_bobs_question(_NEW_ITEM, QuestionState(assigned_expert="p1"))], actor="t")
    elif write == "insert_promoted":
        # Promoting Bob's approved candidate question with a state that names her.
        asked = store.get(_BOB_ASKED, SOLO)
        assert asked is not None
        promoted = Item(
            core=asked.core, status=Status.ACTIVE, question_state=QuestionState(answered_by="p1")
        )
        store.insert([promoted], actor="t")
    elif write == "edit_candidate":
        stored = store.get(_BOB_CANDIDATE, SOLO)
        assert stored is not None
        store.edit_candidate(_BOB_CANDIDATE, stored.core.model_copy(update={"author": ALICE}))
    elif write == "approve":
        store.approve(_BOB_CANDIDATE, "p1")
    elif write == "insert":
        store.insert([make_item(id=_NEW_ITEM, claim="Alice's new claim.")], actor="t")
    elif write in ("merge_author", "merge_corroborator"):
        author, corroborator = (ALICE, None) if write == "merge_author" else (BOB, "p1")
        dup = make_item(author=author, claim="Bob's claim.")
        store.merge(
            _BOB_ITEM,
            dup.core.id,
            dup.core.sources,
            corroborator,
            author=author,
            content_hash=dup.content_hash,
            actor="t",
        )
    elif write in ("update_question", "update_question_answered_by"):
        question_state = (
            QuestionState(assigned_expert="p1")
            if write == "update_question"
            else QuestionState(answered_by="p1")
        )
        store.update_question(_BOB_QUESTION, question_state, actor="t")
    elif write == "put_key":
        store.put_key(make_key("p1"), actor="t")
    elif write == "put_token_owner":
        bot = store.get_token(_BOB_BOT)
        assert bot is not None
        store.put_token(bot.replace(owner="p1"), actor="t")
    elif write == "put_token_person":
        store.put_token(make_token(person_id="p1"), actor="t")
    elif write == "open_dispute":
        store.open_dispute(make_dispute([_BOB_ITEM], owner="p1"), actor="t")
    elif write == "update_dispute":
        store.update_dispute(_BOB_DISPUTE, owner="p1", actor="t")
    elif write == "record_vote":
        store.record_vote(_BOB_ITEM, ALICE_HUMAN, "wrong", actor="t")
    elif write == "put_notice":
        store.put_notice(_notice("p1", NoticeKind.HELD, _BOB_ITEM), actor="t")
    elif write == "put_message":
        message = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p1"],
            notice_id=new_item_id(),
            item_id=_BOB_ITEM,
            created_at=clock.now,
            not_before=clock.now,
        )
        store.put_message(message, actor="t")
    elif write == "put_source_state":
        state = SourceState.build(
            name="standup", scope="team:platform", owner="p1", digest="d" * 64
        )
        store.put_source_state(state, actor="t")
    else:  # pragma: no cover - a name ERASED_WRITES does not list
        raise AssertionError(write)


# Every guarded write, as _erased_write names it: one per person-naming field of the guard
# table (rulings R10-1, R10-2).
ERASED_WRITES = [
    "put_candidate",
    "put_candidate_asker",
    "edit_candidate",
    "approve",
    "insert",
    "insert_question_state",
    "insert_promoted",
    "merge_author",
    "merge_corroborator",
    "update_question",
    "update_question_answered_by",
    "put_key",
    "put_token_owner",
    "put_token_person",
    "open_dispute",
    "update_dispute",
    "record_vote",
    "put_notice",
    "put_message",
    "put_source_state",
]


def _seeded_source(embedder: FakeEmbedder, clock: FakeClock) -> tuple[MemoryStore, StoreSnapshot]:
    """A memory store seed_everything filled, and its snapshot: the source of every restore
    test, so each adapter is also restored from another adapter's snapshot."""
    source = MemoryStore(embedder, clock=clock)
    seed_everything(source, clock)
    return source, source.snapshot()


def _restore_with_secret(store: Store, snap: StoreSnapshot, secret: str) -> None:
    """Restore the snapshot into the store, setting its KB secret."""
    __tracebackhide__ = True
    store.restore(snap, actor="op", secret=secret)


def _secret_probe(store: Store) -> str:
    """An HMAC under the store's KB secret, never the secret: two stores, or one store at two
    moments, give equal probes exactly when the secret is the same."""
    __tracebackhide__ = True
    return keyed_hash(store.get_meta().secret, "probe", None)


def _by_claim(snap: StoreSnapshot, claim: str) -> Item:
    [item] = [item for item in snap.items if item.core.claim == claim]
    return item


# One write per record kind a store can hold alone, each of which makes a restore refuse it.
# A vote, a link or a merged entry cannot be held without its item, which refuses already.
_HOLD_ONE: dict[str, Callable[[Store], object]] = {
    "person": lambda store: store.put_person(ALICE_PERSON, actor="x"),
    "item": lambda store: store.insert([make_item()], actor="x"),
    "token": lambda store: store.put_token(make_token(), actor="x"),
    "dispute": lambda store: store.open_dispute(make_dispute(), actor="x"),
    "notice": lambda store: store.put_notice(
        _notice("p1", NoticeKind.CO_CONTRIBUTOR, None), actor="x"
    ),
    "source state": lambda store: store.put_source_state(
        SourceState.build(name="standup", scope="team:platform", owner="p1", digest="d" * 64),
        actor="x",
    ),
    "message": lambda store: store.put_message(
        _three_messages(new_item_id(), new_item_id(), new_item_id(), new_item_id())[0],
        actor="x",
    ),
    "needs-review chunk": lambda store: store.put_needs_review(
        NeedsReviewChunk.build(
            id=new_item_id(),
            source="standup",
            scope="team:platform",
            link="meeting://standup/1",
            chunk_index=0,
            text='{"speaker": "S1", "text": "Rollbacks need two approvals."}',
            error="ValidationError",
            created_at=T0,
        ),
        actor="x",
    ),
    "tombstone": lambda store: store.put_tombstone(new_item_id(), "f" * 64, TombstoneKind.FORGET),
    "cursor": lambda store: store.set_cursor("sessions", "person:p1", "c1"),
    "erased id": lambda store: store.mark_erased(["p7"], actor="x"),
}


class StoreContract:
    @pytest.fixture
    def embedder(self) -> FakeEmbedder:
        return FakeEmbedder(dimension=64)

    @pytest.fixture
    def clock(self) -> FakeClock:
        return FakeClock()

    @pytest.fixture
    def store(
        self, embedder: FakeEmbedder, clock: FakeClock
    ) -> Store:  # pragma: no cover - overridden
        raise NotImplementedError("adapter test module must override the store fixture")

    # --- candidates and approval -------------------------------------------------

    def test_candidate_round_trip_edit_and_approve(self, store: Store, clock: FakeClock) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        assert [c.core.id for c in store.list_candidates("p1")] == [cand.core.id]
        edited = store.edit_candidate(
            cand.core.id, cand.core.model_copy(update={"claim": "Deploys happen on Wednesday."})
        )
        assert edited.core.claim == "Deploys happen on Wednesday."
        assert edited.core.id == cand.core.id
        clock.tick(minutes=5)
        approved = store.approve(cand.core.id, "p1")
        assert approved.core.approval == Approval(approver="p1", approved_at=clock.now)
        assert approved.status == Status.CANDIDATE
        assert store.get(cand.core.id, PLATFORM) is not None

    def test_put_candidate_rejects_non_candidates_and_approved_cores(self, store: Store) -> None:
        with pytest.raises(CandidateError):
            store.put_candidate(make_item(Status.ACTIVE))
        with pytest.raises(CandidateError):
            store.put_candidate(
                make_item(
                    Status.CANDIDATE,
                    approval=Approval(approver="p1", approved_at=make_item().core.valid_from),
                )
            )

    def test_edit_after_approve_is_refused(self, store: Store) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        store.approve(cand.core.id, "p1")
        with pytest.raises(CandidateError):
            store.edit_candidate(cand.core.id, cand.core.model_copy(update={"claim": "changed"}))

    def test_edit_candidate_refuses_a_core_carrying_an_approval(
        self, store: Store, clock: FakeClock
    ) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        approval = Approval(approver="p1", approved_at=clock.now)
        with pytest.raises(CandidateError):
            store.edit_candidate(cand.core.id, cand.core.model_copy(update={"approval": approval}))
        stored = store.get(cand.core.id, SOLO)
        assert stored is not None and stored.core == cand.core

    def test_discard_candidate_removes_it_and_audits(self, store: Store) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        store.discard_candidate(cand.core.id, actor="p1")
        assert store.list_candidates("p1") == []
        assert store.get(cand.core.id, SOLO) is None
        assert [e.action for e in store.query_audit(item_id=cand.core.id)] == [
            "put_candidate",
            "discard_candidate",
        ]
        with pytest.raises(NotFound):
            store.discard_candidate(cand.core.id, actor="p1")

    def test_candidates_are_not_searchable(self, store: Store) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        assert store.search(SearchQuery(text="deploys"), SOLO) == []

    def test_put_candidate_keeps_flags(self, store: Store) -> None:
        item = make_item(Status.CANDIDATE).model_copy(update={"flags": ["injection_suspect"]})
        store.put_candidate(item)
        [got] = store.list_candidates("p1")
        assert got.flags == ["injection_suspect"]

    def test_candidate_expires_and_requeues(self, store: Store) -> None:
        item = make_item(Status.CANDIDATE)
        store.put_candidate(item)
        store.update_state(item.core.id, status=Status.EXPIRED, actor="review")
        assert store.list_candidates("p1") == []
        assert (
            store.search(SearchQuery(statuses={Status.EXPIRED}), PLATFORM)[0].item.core.id
            == item.core.id
        )
        store.update_state(item.core.id, status=Status.CANDIDATE, actor="review")
        assert [i.core.id for i in store.list_candidates("p1")] == [item.core.id]
        store.approve(item.core.id, "p1")

    # --- insert ------------------------------------------------------------------

    def test_insert_creates_and_stamps_ingested_at(self, store: Store, clock: FakeClock) -> None:
        item = make_item()
        [result] = store.insert([item], actor="ingest")
        assert result.outcome == InsertOutcome.CREATED
        stored = store.get(item.core.id, PLATFORM)
        assert (
            stored is not None
            and stored.ingested_at == clock.now
            and stored.status == Status.ACTIVE
        )

    def test_insert_promotes_an_approved_candidate_in_place(
        self, store: Store, clock: FakeClock
    ) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        approved = store.approve(cand.core.id, "p1")
        clock.tick(hours=1)
        [result] = store.insert(
            [approved.model_copy(update={"status": Status.ACTIVE})], actor="ingest"
        )
        assert result.outcome == InsertOutcome.PROMOTED
        stored = store.get(cand.core.id, PLATFORM)
        assert (
            stored is not None
            and stored.status == Status.ACTIVE
            and stored.ingested_at == clock.now
        )
        assert store.list_candidates("p1") == []

    def test_insert_resend_is_noop_and_changed_core_is_rejected(
        self, store: Store, clock: FakeClock
    ) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        first = store.get(item.core.id, PLATFORM)
        clock.tick(days=1)
        [again] = store.insert([item], actor="ingest")
        assert again.outcome == InsertOutcome.NOOP
        changed = item.model_copy(
            update={"core": item.core.model_copy(update={"claim": "Deploys happen on Friday."})}
        )
        [rejected] = store.insert([changed], actor="ingest")
        assert rejected.outcome == InsertOutcome.REJECTED and rejected.reason == "id_conflict"
        assert store.get(item.core.id, PLATFORM) == first

    def test_insert_repeated_id_in_one_batch_never_overwrites(self, store: Store) -> None:
        a = make_item()
        results = store.insert([a, a], actor="ingest")
        assert [r.outcome for r in results] == [InsertOutcome.CREATED, InsertOutcome.NOOP]
        b = make_item()
        b_changed = b.model_copy(
            update={"core": b.core.model_copy(update={"claim": "Deploys happen on Friday."})}
        )
        results = store.insert([b, b_changed], actor="ingest")
        assert [r.outcome for r in results] == [InsertOutcome.CREATED, InsertOutcome.REJECTED]
        assert results[1].reason == "id_conflict"
        stored = store.get(b.core.id, SOLO)
        assert stored is not None and stored.core == b.core

    def test_insert_does_not_promote_an_unapproved_candidate(self, store: Store) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        [result] = store.insert([cand.model_copy(update={"status": Status.ACTIVE})], actor="ingest")
        assert result.outcome == InsertOutcome.REJECTED
        assert result.reason == "unapproved_candidate"
        stored = store.get(cand.core.id, SOLO)
        assert stored is not None
        assert stored.status == Status.CANDIDATE and stored.core.approval is None

    def test_insert_refuses_candidate_status(self, store: Store) -> None:
        with pytest.raises(CandidateError):
            store.insert([make_item(Status.CANDIDATE)], actor="ingest")

    def test_insert_batch_is_atomic_for_writes(self, store: Store) -> None:
        a, b = make_item(), make_item(claim="Retention is 30 days.")
        results = store.insert([a, b], actor="ingest")
        assert [r.outcome for r in results] == [InsertOutcome.CREATED, InsertOutcome.CREATED]
        assert [e.action for e in store.query_audit(item_id=a.core.id)] == ["insert"]
        active, cand = make_item(claim="Backups run nightly."), make_item(Status.CANDIDATE)
        with pytest.raises(CandidateError):
            store.insert([active, cand], actor="ingest")
        assert store.get(active.core.id, SOLO) is None
        assert store.query_audit(item_id=active.core.id) == []

    def test_insert_writes_nothing_when_embedding_fails(
        self, store: Store, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Patch the instance the store was built with. Counting texts, not calls, makes the
        # failure fire on the second item whether an adapter embeds per item or per batch.
        real_embed = embedder.embed
        embedded = 0

        def embed_then_fail(texts: Sequence[str]) -> list[list[float]]:
            nonlocal embedded
            embedded += len(texts)
            if embedded >= 2:
                raise RuntimeError("embedder unavailable")
            return real_embed(texts)

        monkeypatch.setattr(embedder, "embed", embed_then_fail)
        a, b = make_item(), make_item(claim="Retention is 30 days.")
        with pytest.raises(RuntimeError):
            store.insert([a, b], actor="ingest")
        for item in (a, b):
            assert store.get(item.core.id, SOLO) is None
            assert store.query_audit(item_id=item.core.id) == []

    def test_insert_and_put_candidate_refuse_managed_collections(self, store: Store) -> None:
        # Links arrive only through link(), merges and corroborations only through merge().
        # The refusal covers put_candidate and rows insert would create; for an existing row
        # the incoming copy's collections are ignored and the stored ones stand.
        other = make_item(author=BOB, claim="Retention is 30 days.")
        managed: list[dict[str, object]] = [
            {"links": [Link(type=LinkType.RELATED, to_id=other.core.id)]},
            {
                "merged_sources": [
                    MergedSource(
                        entry_id="m1",
                        item_id=other.core.id,
                        author=BOB,
                        content_hash=other.content_hash,
                        signer_key_id=None,
                        ingested_at=T0,
                        source=other.core.sources[0],
                    )
                ]
            },
            {
                "corroborated_by": [
                    Corroboration(entry_id="c1", person_id="p2", signer_key_id=None, ingested_at=T0)
                ]
            },
        ]
        for update in managed:
            fine = make_item(claim="Backups run nightly.")
            carrying = make_item().replace(**update)
            with pytest.raises(StoreError):
                store.insert([fine, carrying], actor="ingest")
            candidate = make_item(Status.CANDIDATE).replace(**update)
            with pytest.raises(StoreError):
                store.put_candidate(candidate)
            for item in (fine, carrying, candidate):
                assert store.get(item.core.id, SOLO) is None
                assert store.query_audit(item_id=item.core.id) == []
        assert store.list_candidates("p1") == []

        # A stored item read back with its links and resent is a no-op, not a refusal.
        stored, target, stray = (
            make_item(claim="Backups run nightly."),
            make_item(claim="Restores are tested monthly."),
            make_item(claim="Snapshots are kept for a week."),
        )
        store.insert([stored, target, stray], actor="ingest")
        store.link(stored.core.id, LinkType.RELATED, target.core.id, actor="ingest")
        read_back = store.get(stored.core.id, SOLO)
        assert read_back is not None and read_back.links
        [resent] = store.insert([read_back], actor="ingest")
        assert resent.outcome == InsertOutcome.NOOP
        again = store.get(stored.core.id, SOLO)
        assert again is not None and again.links == read_back.links

        # A candidate linked before promotion is promoted with its stored links intact, and a
        # link only the incoming copy carries is ignored.
        cand = make_item(Status.CANDIDATE, claim="Deploys freeze in December.")
        store.put_candidate(cand)
        store.approve(cand.core.id, "p1")
        store.link(cand.core.id, LinkType.RELATED, target.core.id, actor="ingest")
        linked = store.get(cand.core.id, SOLO)
        assert linked is not None
        incoming = linked.replace(
            status=Status.ACTIVE,
            links=[*linked.links, Link(type=LinkType.RELATED, to_id=stray.core.id)],
        )
        [promoted] = store.insert([incoming], actor="ingest")
        assert promoted.outcome == InsertOutcome.PROMOTED
        after = store.get(cand.core.id, SOLO)
        assert after is not None and after.status == Status.ACTIVE
        assert after.links == [Link(type=LinkType.RELATED, to_id=target.core.id)]

    # --- get and scope isolation --------------------------------------------------

    def test_get_respects_reader_scopes(self, store: Store) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        assert store.get(item.core.id, PLATFORM) is not None
        assert store.get(item.core.id, FINANCE) is None
        assert store.get(item.core.id, SOLO) is not None

    def test_get_unknown_id_is_none(self, store: Store) -> None:
        assert store.get("01ARZ3NDEKTSV4RRFFQ69G5FAV", SOLO) is None

    def test_find_by_content_hash_returns_live_items_in_scope(self, store: Store) -> None:
        a = make_item(claim="Deploys happen on Tuesday.")
        b = make_item(claim="deploys happen on tuesday", scope=Scope(kind="team", id="finance"))
        gone = make_item(claim="Deploys happen on Tuesday.", status=Status.SUPERSEDED)
        store.insert([a, b, gone], actor="t")
        found = store.find_by_content_hash(a.content_hash, "team:platform")
        assert [i.core.id for i in found] == [a.core.id]
        assert [i.core.id for i in store.find_by_content_hash(b.content_hash, "team:finance")] == [
            b.core.id
        ]
        assert store.find_by_content_hash("f" * 64, "team:platform") == []
        assert store.find_by_content_hash(a.content_hash, "team:finance") == []

    def test_search_respects_reader_scopes_even_on_exact_match(self, store: Store) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        assert [
            h.item.core.id for h in store.search(SearchQuery(text=item.core.claim), PLATFORM)
        ] == [item.core.id]
        assert store.search(SearchQuery(text=item.core.claim), FINANCE) == []

    def test_exact_ties_rank_in_ascending_id_order(self, store: Store) -> None:
        low, high = sorted([make_item(), make_item()], key=lambda i: i.core.id)
        store.insert([high, low], actor="ingest")
        hits = store.search(SearchQuery(text=low.core.claim), SOLO)
        assert [h.item.core.id for h in hits] == [low.core.id, high.core.id]
        assert hits[0].keyword_rank == 1 and hits[0].vector_rank == 1

    def test_search_default_statuses_are_servable_only(self, store: Store) -> None:
        shown = [make_item(Status.ACTIVE), make_item(Status.CONTESTED), make_item(Status.DISPUTED)]
        hidden = [
            make_item(s) for s in (Status.SUPERSEDED, Status.RETRACTED, Status.HELD, Status.EXPIRED)
        ]
        store.insert(shown + hidden, actor="ingest")
        ids = {h.item.core.id for h in store.search(SearchQuery(text="deploys", k=50), SOLO)}
        assert ids == {i.core.id for i in shown}
        explicit = store.search(
            SearchQuery(text="deploys", statuses={Status.RETRACTED}, k=50), SOLO
        )
        assert {h.item.core.id for h in explicit} == {hidden[1].core.id}

    # --- links, state and history -------------------------------------------------

    def test_link_and_unlink(self, store: Store) -> None:
        a, b = make_item(), make_item(claim="Deploys moved to Wednesday.")
        store.insert([a, b], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        got = store.get(b.core.id, PLATFORM)
        assert got is not None and got.links == [Link(type=LinkType.SUPERSEDES, to_id=a.core.id)]
        store.unlink(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="withdrawal")
        store.unlink(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="withdrawal")
        got = store.get(b.core.id, PLATFORM)
        assert got is not None and got.links == []

    def test_link_rejects_unknown_end_and_self(self, store: Store) -> None:
        a = make_item()
        store.insert([a], actor="ingest")
        with pytest.raises(NotFound):
            store.link(a.core.id, LinkType.RELATED, "01ARZ3NDEKTSV4RRFFQ69G5FAV", actor="x")
        with pytest.raises(StoreError):
            store.link(a.core.id, LinkType.SUPERSEDES, a.core.id, actor="x")

    def test_update_state_changes_only_managed_fields(self, store: Store, clock: FakeClock) -> None:
        a = make_item()
        store.insert([a], actor="ingest")
        later = clock.tick(days=30)
        updated = store.update_state(
            a.core.id,
            status=Status.SUPERSEDED,
            valid_to=later,
            trust=0.9,
            flags=["wider_conflict"],
            actor="ingest",
        )
        assert (updated.status, updated.valid_to, updated.trust, updated.flags) == (
            Status.SUPERSEDED,
            later,
            0.9,
            ["wider_conflict"],
        )
        assert updated.core == a.core
        cleared = store.update_state(a.core.id, valid_to="clear", actor="withdrawal")
        assert cleared.valid_to is None and cleared.status == Status.SUPERSEDED
        with pytest.raises(StoreError):
            store.update_state(a.core.id, trust=1.5, actor="x")
        with pytest.raises(StoreError):
            store.update_state(a.core.id, valid_to=a.core.valid_from.replace(year=2020), actor="x")
        assert [e.action for e in store.query_audit(item_id=a.core.id)] == [
            "insert",
            "update_state",
            "update_state",
        ]

    def test_update_state_records_the_given_audit_action(self, store: Store) -> None:
        item = make_item(Status.CANDIDATE)
        store.put_candidate(item)
        store.update_state(item.core.id, status=Status.EXPIRED, actor="a")
        store.update_state(item.core.id, status=Status.CANDIDATE, audit_action="requeue", actor="a")
        assert [e.action for e in store.query_audit(item_id=item.core.id)][-2:] == [
            "update_state",
            "requeue",
        ]

    def test_history_walks_the_supersede_chain_both_ways(
        self, store: Store, clock: FakeClock
    ) -> None:
        a = make_item(claim="Deploys happen on Friday.")
        store.insert([a], actor="ingest")
        clock.tick(days=1)
        b = make_item(claim="Deploys happen on Tuesday.")
        store.insert([b], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.update_state(a.core.id, status=Status.SUPERSEDED, valid_to=clock.now, actor="ingest")
        clock.tick(days=1)
        c = make_item(claim="Deploys happen on Wednesday.")
        store.insert([c], actor="ingest")
        store.link(c.core.id, LinkType.SUPERSEDES, b.core.id, actor="ingest")
        entries = store.history(b.core.id, PLATFORM)
        kinds = [(e.kind, e.item_id) for e in entries if e.kind != "audit"]
        assert kinds == [("supersedes", a.core.id), ("superseded_by", c.core.id)]
        assert [e.time for e in entries] == sorted(e.time for e in entries)
        assert {e.action for e in entries if e.kind == "audit"} >= {"insert", "link:supersedes"}

    def test_history_and_get_hide_unreadable_link_ends(self, store: Store) -> None:
        org = make_item(scope=Scope(kind="org", id="acme"), claim="Retention is 90 days.")
        team = make_item(
            scope=Scope(kind="team", id="finance"),
            author=BOB,
            claim="Retention is 90 days for finance.",
        )
        store.insert([org, team], actor="ingest")
        store.link(team.core.id, LinkType.REFINES, org.core.id, actor="ingest")
        store.link(org.core.id, LinkType.SUPERSEDES, team.core.id, actor="ingest")
        seen_by_platform = store.get(org.core.id, PLATFORM)
        assert seen_by_platform is not None and seen_by_platform.links == []
        seen_by_finance = store.get(org.core.id, FINANCE)
        assert seen_by_finance is not None and len(seen_by_finance.links) == 1
        assert [e for e in store.history(org.core.id, PLATFORM) if e.kind != "audit"] == []
        assert [e.item_id for e in store.history(org.core.id, FINANCE) if e.kind != "audit"] == [
            team.core.id
        ]
        with pytest.raises(NotFound):
            store.history(team.core.id, PLATFORM)

    def test_history_hides_link_audit_entries_for_unreadable_ends(self, store: Store) -> None:
        org = make_item(scope=Scope(kind="org", id="acme"), claim="Retention is 90 days.")
        team = make_item(
            scope=Scope(kind="team", id="finance"),
            author=BOB,
            claim="Retention is 90 days for finance.",
        )
        store.insert([org, team], actor="ingest")
        store.link(team.core.id, LinkType.REFINES, org.core.id, actor="ingest")
        store.link(org.core.id, LinkType.SUPERSEDES, team.core.id, actor="ingest")

        def link_audit(reader: Reader) -> list[str]:
            return [
                e.action
                for e in store.history(org.core.id, reader)
                if e.kind == "audit"
                and e.action is not None
                and e.action.startswith(("link:", "unlink:"))
            ]

        assert link_audit(PLATFORM) == []
        assert "link:supersedes" in link_audit(FINANCE)
        store.unlink(org.core.id, LinkType.SUPERSEDES, team.core.id, actor="withdrawal")
        assert link_audit(PLATFORM) == []
        assert "unlink:supersedes" in link_audit(FINANCE)

    def test_history_reports_a_superseded_by_link_at_both_ends(
        self, store: Store, clock: FakeClock
    ) -> None:
        # A cross-scope supersession is stored on the narrower item as superseded_by. The
        # wider item's history shows the chain both ways: what it supersedes in its own scope
        # and across scopes, and what supersedes it.
        org = Scope(kind="org", id="acme")
        older = make_item(scope=org, author=BOB, claim="Retention is 30 days.")
        store.insert([older], actor="ingest")
        clock.tick(days=1)
        narrower = make_item(claim="Retention is 60 days.")  # team:platform, by Alice
        store.insert([narrower], actor="ingest")
        clock.tick(days=1)
        wider = make_item(scope=org, author=BOB, claim="Retention is 90 days.")
        store.insert([wider], actor="ingest")
        clock.tick(days=1)
        newest = make_item(scope=org, author=BOB, claim="Retention is 120 days.")
        store.insert([newest], actor="ingest")
        store.link(wider.core.id, LinkType.SUPERSEDES, older.core.id, actor="ingest")
        store.link(narrower.core.id, LinkType.SUPERSEDED_BY, wider.core.id, actor="ingest")
        store.link(newest.core.id, LinkType.SUPERSEDES, wider.core.id, actor="ingest")
        times = {
            item.core.id: T0 + timedelta(days=n)
            for n, item in enumerate((older, narrower, wider, newest))
        }

        def chain(item: Item, reader: Reader) -> list[tuple[str, str, datetime]]:
            return [
                (e.kind, e.item_id, e.time)
                for e in store.history(item.core.id, reader)
                if e.kind != "audit"
            ]

        # The narrower item reports the link it holds, at its own time.
        assert chain(narrower, PLATFORM) == [
            ("superseded_by", wider.core.id, times[narrower.core.id])
        ]
        # The wider item reports it as a supersedes entry naming the narrower item, at the
        # narrower item's time: both entries of one link carry the same time.
        assert chain(wider, PLATFORM) == [
            ("supersedes", narrower.core.id, times[narrower.core.id]),
            ("supersedes", older.core.id, times[wider.core.id]),
            ("superseded_by", newest.core.id, times[newest.core.id]),
        ]
        # A reader of the wider scope who cannot read the narrower one never sees it.
        assert chain(wider, FINANCE) == [
            ("supersedes", older.core.id, times[wider.core.id]),
            ("superseded_by", newest.core.id, times[newest.core.id]),
        ]
        with pytest.raises(NotFound):
            store.history(narrower.core.id, FINANCE)
        # history() reads the supersede chain only: neither refines nor refined_by.
        store.link(narrower.core.id, LinkType.REFINED_BY, newest.core.id, actor="ingest")
        store.link(older.core.id, LinkType.REFINES, newest.core.id, actor="ingest")
        assert [e for e, _, _ in chain(newest, PLATFORM)] == ["supersedes"]
        assert chain(narrower, PLATFORM) == [
            ("superseded_by", wider.core.id, times[narrower.core.id])
        ]

    # --- search ----------------------------------------------------------------------

    CLAIMS = [
        "Deploys happen on Tuesday.",
        "Retention for finance tables is 90 days.",
        "The staging database is refreshed every Sunday night.",
        "Use the shared VPN profile for warehouse access.",
        "Alerts page the on-call engineer through the primary channel.",
        "Feature flags are cleaned up within two sprints of launch.",
        "The design review happens on Thursday afternoons.",
        "Secrets rotate every ninety days.",
        "Customer exports are rate limited to one per hour.",
        "Backups are verified by a restore drill each quarter.",
        "The mobile team owns the push notification service.",
        "Invoices are generated on the first business day of the month.",
        "Load tests run against the canary cluster only.",
        "New hires get repository access on their first day.",
        "Incident reviews are blameless and published internally.",
        "The search index rebuilds nightly at two in the morning.",
        "Payment retries stop after three attempts.",
        "Translations are frozen one week before release.",
        "The data warehouse uses UTC for every timestamp.",
        "Support tickets older than thirty days are archived.",
    ]

    def _seed(self, store: Store) -> list[Item]:
        items = [make_item(claim=c, topics=[c.split()[0].lower()]) for c in self.CLAIMS]
        store.insert(items, actor="ingest")
        return items

    def test_exact_text_query_ranks_the_item_first(self, store: Store) -> None:
        items = self._seed(store)
        for target in items:
            hits = store.search(SearchQuery(text=target.core.claim, k=5), SOLO)
            ids = [h.item.core.id for h in hits]
            assert ids.index(target.core.id) < 3, target.core.claim
            assert ids[0] == target.core.id, target.core.claim
            assert hits[0].keyword_rank == 1 and hits[0].vector_rank == 1

    def test_vector_only_query(self, store: Store, embedder: FakeEmbedder) -> None:
        items = self._seed(store)
        [vector] = embedder.embed(["secrets rotate every ninety days"])
        hits = store.search(SearchQuery(vector=vector, k=3), SOLO)
        assert hits[0].item.core.id == items[7].core.id
        assert hits[0].keyword_rank is None and hits[0].vector_rank == 1

    def test_no_query_returns_newest_first(self, store: Store, clock: FakeClock) -> None:
        a = make_item(claim="First.")
        store.insert([a], actor="ingest")
        clock.tick(hours=1)
        b = make_item(claim="Second.")
        store.insert([b], actor="ingest")
        assert [h.item.core.id for h in store.search(SearchQuery(k=2), SOLO)] == [
            b.core.id,
            a.core.id,
        ]
        # One batch shares an ingested_at; browse order then falls back to ascending id.
        clock.tick(hours=1)
        low, high = sorted(
            [make_item(claim="Third."), make_item(claim="Fourth.")], key=lambda i: i.core.id
        )
        store.insert([high, low], actor="ingest")
        assert [h.item.core.id for h in store.search(SearchQuery(k=4), SOLO)] == [
            low.core.id,
            high.core.id,
            b.core.id,
            a.core.id,
        ]

    def test_filters_are_conjunctive(self, store: Store) -> None:
        a = make_item(
            kind=Kind.DECISION, project="git@github.com:acme/api", topics=["deploys", "release"]
        )
        b = make_item(
            kind=Kind.FACT,
            project="git@github.com:acme/api",
            topics=["deploys"],
            claim="Deploys need two approvals.",
        )
        c = make_item(
            kind=Kind.DECISION,
            project="git@github.com:acme/web",
            topics=["release"],
            claim="Deploys ship on Tuesday for web.",
        )
        store.insert([a, b, c], actor="ingest")
        q = SearchQuery(
            text="deploys", kinds={Kind.DECISION}, project="git@github.com:acme/api", k=10
        )
        assert [h.item.core.id for h in store.search(q, SOLO)] == [a.core.id]
        assert {
            h.item.core.id
            for h in store.search(SearchQuery(text="deploys", topics={"release"}, k=10), SOLO)
        } == {a.core.id, c.core.id}
        assert {
            h.item.core.id
            for h in store.search(SearchQuery(text="deploys", scopes={"team:platform"}, k=10), SOLO)
        } == {a.core.id, b.core.id, c.core.id}
        assert store.search(SearchQuery(text="deploys", scopes={"team:finance"}, k=10), SOLO) == []

    def test_date_filters(self, store: Store, clock: FakeClock) -> None:
        early = make_item(
            valid_from=clock.now - timedelta(days=100), claim="Deploys were on Friday."
        )
        store.insert([early], actor="ingest")
        clock.tick(days=10)
        late = make_item(valid_from=clock.now, claim="Deploys are on Tuesday.")
        store.insert([late], actor="ingest")
        assert [
            h.item.core.id
            for h in store.search(
                SearchQuery(text="deploys", valid_from=clock.now - timedelta(days=1)), SOLO
            )
        ] == [late.core.id]
        assert [
            h.item.core.id
            for h in store.search(
                SearchQuery(text="deploys", valid_to=clock.now - timedelta(days=50)), SOLO
            )
        ] == [early.core.id]
        assert [
            h.item.core.id
            for h in store.search(SearchQuery(text="deploys", ingested_from=clock.now), SOLO)
        ] == [late.core.id]
        assert [
            h.item.core.id
            for h in store.search(
                SearchQuery(text="deploys", ingested_to=clock.now - timedelta(days=1)), SOLO
            )
        ] == [early.core.id]

    def test_as_of_returns_what_was_true_then(self, store: Store) -> None:
        march = make_item(
            valid_from=make_item().core.valid_from.replace(month=3),
            claim="Deploys happen on Friday.",
        )
        june = make_item(
            valid_from=make_item().core.valid_from.replace(month=6),
            claim="Deploys happen on Tuesday.",
        )
        store.insert([march, june], actor="ingest")
        store.link(june.core.id, LinkType.SUPERSEDES, march.core.id, actor="ingest")
        store.update_state(
            march.core.id, status=Status.SUPERSEDED, valid_to=june.core.valid_from, actor="ingest"
        )
        may = june.core.valid_from.replace(month=5)
        july = june.core.valid_from.replace(month=7)
        assert [
            h.item.core.id for h in store.search(SearchQuery(text="deploys", as_of=may), SOLO)
        ] == [march.core.id]
        assert [
            h.item.core.id for h in store.search(SearchQuery(text="deploys", as_of=july), SOLO)
        ] == [june.core.id]
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys"), SOLO)] == [
            june.core.id
        ]

    def test_keyword_search_matches_through_unicode_normalisation(self, store: Store) -> None:
        # Index and query text must share normalise_claim: casefold maps "ß" to "ss" and NFKC
        # expands the U+FB01 "fi" ligature.
        street = make_item(claim="Die Straße ist lang.")
        cache = make_item(claim="We use the \ufb01le cache.")
        store.insert([street, cache], actor="ingest")
        for text, target in (("strasse", street), ("straße", street), ("file", cache)):
            hits = store.search(SearchQuery(text=text), SOLO)
            assert hits and hits[0].item.core.id == target.core.id, text
            assert hits[0].keyword_rank == 1, text

    def test_keyword_search_treats_percent_signs_as_text(self, store: Store) -> None:
        # A query's words are data, never placeholders: "%s" binds nothing on any adapter. Two
        # words, so an adapter that joins one keyword query per word joins two.
        item = make_item(claim="Deploys reach 50% of hosts; the log prints %s.")
        store.insert([item], actor="t")
        hits = store.search(SearchQuery(text="50% %s"), SOLO)
        assert [h.item.core.id for h in hits] == [item.core.id]
        assert hits[0].keyword_rank == 1

    def test_keyword_search_splits_hostnames_and_folds_diacritics(self, store: Store) -> None:
        # Keyword search follows FTS5's unicode61 tokenizer on every adapter: a hostname is
        # its words, and a diacritic folds away.
        item = make_item(claim="Deploys go through deploy.internal.example.com from the caf\u00e9")
        store.insert([item], actor="t")
        for text in ("example", "cafe"):
            hits = store.search(SearchQuery(text=text), SOLO)
            assert hits and hits[0].item.core.id == item.core.id, text
            assert hits[0].keyword_rank == 1, text

    def test_keyword_search_matches_a_punctuated_word_as_a_phrase(self, store: Store) -> None:
        # SQLite quotes each word of a query as an FTS5 phrase, so a word with punctuation in
        # it matches its parts in order, never one part alone. Every adapter does the same.
        mail = make_item(claim="Mail alice@example.com for access")
        docs = make_item(claim="Docs live at docs.example.org")
        store.insert([mail, docs], actor="t")

        def keyword_hits(text: str) -> set[str]:
            hits = store.search(SearchQuery(text=text, k=10), SOLO)
            return {h.item.core.id for h in hits if h.keyword_rank is not None}

        assert keyword_hits("example") == {mail.core.id, docs.core.id}
        assert keyword_hits("alice@example.com") == {mail.core.id}
        assert keyword_hits("example.org") == {docs.core.id}

    def test_k_limits_results(self, store: Store) -> None:
        self._seed(store)
        assert len(store.search(SearchQuery(text="the", k=4), SOLO)) <= 4

    def test_neighbours_exclude_self_and_respect_scopes_and_status(self, store: Store) -> None:
        a = make_item(claim="Deploys happen on Tuesday.")
        b = make_item(claim="Deploys happen on Tuesday for the platform team.")
        c = make_item(
            claim="Deploys happen on Tuesday.", scope=Scope(kind="team", id="finance"), author=BOB
        )
        d = make_item(Status.SUPERSEDED, claim="Deploys happen on Tuesday, superseded.")
        e = make_item(Status.DISPUTED, claim="Deploys happen on Tuesday, disputed.")
        store.insert([a, b, c, d, e], actor="ingest")
        ids = [h.item.core.id for h in store.neighbours(a, 10, ["team:platform"])]
        assert a.core.id not in ids and c.core.id not in ids and d.core.id not in ids
        assert set(ids) == {b.core.id, e.core.id}
        ids = [h.item.core.id for h in store.neighbours(a, 10, ["team:platform", "team:finance"])]
        assert ids[0] == c.core.id
        assert set(ids) == {b.core.id, c.core.id, e.core.id}

    def test_browse_respects_scopes_statuses_and_k(self, store: Store, clock: FakeClock) -> None:
        platform = [
            make_item(claim="Deploys happen on Tuesday."),
            make_item(claim="Retention is 30 days."),
            make_item(claim="Backups run nightly."),
        ]
        store.insert(platform, actor="ingest")
        # The excluded items are newest, so a store that cuts to k before filtering comes up short.
        clock.tick(hours=1)
        finance = make_item(
            scope=Scope(kind="team", id="finance"), author=BOB, claim="Invoices go out monthly."
        )
        superseded = make_item(Status.SUPERSEDED, claim="Deploys happen on Friday.")
        store.insert([finance, superseded], actor="ingest")
        platform_ids = sorted(i.core.id for i in platform)
        hits = store.search(SearchQuery(k=2), PLATFORM)
        assert [h.item.core.id for h in hits] == platform_ids[:2]
        assert all(
            str(h.item.core.scope) == "team:platform" and h.item.status == Status.ACTIVE
            for h in hits
        )
        assert [h.item.core.id for h in store.search(SearchQuery(k=10), PLATFORM)] == platform_ids
        assert {h.item.core.id for h in store.search(SearchQuery(k=10), SOLO)} == {
            *platform_ids,
            finance.core.id,
        }

    def test_scope_filter_runs_before_top_k(self, store: Store) -> None:
        # Every hit ties, so ascending id decides; the platform item gets the highest id and
        # would fall outside a top-1 cut taken before the scope filter.
        ids = sorted(new_item_id() for _ in range(7))
        claim = "Retention is 90 days."
        finance = [
            make_item(id=i, scope=Scope(kind="team", id="finance"), author=BOB, claim=claim)
            for i in ids[:6]
        ]
        platform = make_item(id=ids[6], claim=claim)
        store.insert([*finance, platform], actor="ingest")
        query = SearchQuery(text=claim, k=1)
        assert [h.item.core.id for h in store.search(query, PLATFORM)] == [platform.core.id]
        [finance_hit] = store.search(query, FINANCE)
        assert finance_hit.item.core.id in {i.core.id for i in finance}

    def test_search_hides_unreadable_link_ends(self, store: Store) -> None:
        org = make_item(scope=Scope(kind="org", id="acme"), claim="Retention is 90 days.")
        team = make_item(
            scope=Scope(kind="team", id="finance"),
            author=BOB,
            claim="Retention is 90 days for finance.",
        )
        store.insert([org, team], actor="ingest")
        store.link(org.core.id, LinkType.RELATED, team.core.id, actor="ingest")
        query = SearchQuery(text=org.core.claim)
        [platform_hit] = [h for h in store.search(query, PLATFORM) if h.item.core.id == org.core.id]
        assert platform_hit.item.links == []
        [finance_hit] = [h for h in store.search(query, FINANCE) if h.item.core.id == org.core.id]
        assert finance_hit.item.links == [Link(type=LinkType.RELATED, to_id=team.core.id)]

    # --- merge -----------------------------------------------------------------------

    def test_merge_appends_once_per_item_id(self, store: Store, clock: FakeClock) -> None:
        target = make_item()
        dup = make_item(
            author=BOB,
            sources=[
                Source(
                    type="slack",
                    link="slack://m/9",
                    excerpt="deploys tuesday",
                    captured_at=clock.now,
                )
            ],
        )
        store.insert([target], actor="ingest")
        clock.tick(minutes=1)
        entries = store.merge(
            target.core.id,
            dup.core.id,
            dup.core.sources,
            "p2",
            author=dup.core.author,
            content_hash=dup.content_hash,
            actor="ingest",
        )
        assert len(entries) == 2
        got = store.get(target.core.id, SOLO)
        assert got is not None
        assert [m.item_id for m in got.merged_sources] == [dup.core.id]
        assert (
            got.merged_sources[0].author == BOB
            and got.merged_sources[0].content_hash == dup.content_hash
        )
        assert (
            got.merged_sources[0].ingested_at == clock.now
            and got.merged_sources[0].source == dup.core.sources[0]
        )
        assert [c.person_id for c in got.corroborated_by] == ["p2"]
        assert (
            store.merge(
                target.core.id,
                dup.core.id,
                dup.core.sources,
                "p2",
                author=dup.core.author,
                content_hash=dup.content_hash,
                actor="ingest",
            )
            == []
        )
        again = store.get(target.core.id, SOLO)
        assert (
            again is not None and len(again.merged_sources) == 1 and len(again.corroborated_by) == 1
        )

    def test_merge_without_corroborator_and_unmerge(self, store: Store) -> None:
        target, dup = (
            make_item(),
            make_item(author=Author(person_id=None, display_name="Carol", harvester_id="h3")),
        )
        store.insert([target], actor="ingest")
        entries = store.merge(
            target.core.id,
            dup.core.id,
            dup.core.sources,
            None,
            author=dup.core.author,
            content_hash=dup.content_hash,
            actor="ingest",
        )
        assert len(entries) == 1
        store.unmerge(target.core.id, entries, actor="erasure")
        got = store.get(target.core.id, SOLO)
        assert got is not None and got.merged_sources == [] and got.corroborated_by == []

    def test_merge_shows_in_history(self, store: Store) -> None:
        # The merged duplicate never gets a row, so its merge event must not be filtered out.
        target, dup = make_item(), make_item(author=BOB)
        store.insert([target], actor="ingest")
        store.merge(
            target.core.id,
            dup.core.id,
            dup.core.sources,
            "p2",
            author=BOB,
            content_hash=dup.content_hash,
            actor="ingest",
        )
        assert "merge" in [
            e.action for e in store.history(target.core.id, SOLO) if e.kind == "audit"
        ]

    # --- erasure -----------------------------------------------------------------------

    def test_forget_removes_every_trace_and_tombstones_the_author(
        self, store: Store, embedder: FakeEmbedder
    ) -> None:
        a = make_item(claim="Deploys happen on Friday.")
        b = make_item(claim="Deploys happen on Tuesday.")
        other = make_item(claim="Unrelated fact about retention.")
        store.insert([a, b, other], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.link(other.core.id, LinkType.RELATED, b.core.id, actor="ingest")
        store.update_state(
            a.core.id, status=Status.SUPERSEDED, valid_to=b.core.valid_from, actor="ingest"
        )
        dup = make_item(author=BOB, claim="Deploys happen on Tuesday.")
        store.merge(
            b.core.id,
            dup.core.id,
            dup.core.sources,
            "p2",
            author=BOB,
            content_hash=dup.content_hash,
            actor="ingest",
        )

        report = store.forget(b.core.id, actor="p1")

        assert report.removed and report.item_id == b.core.id
        assert report.restored == [a.core.id] and report.co_contributors == ["p2"]
        assert report.unlinked == 2 and report.tombstones == len(author_keys(b.core.author))
        assert store.get(b.core.id, SOLO) is None
        assert all(
            h.item.core.id != b.core.id
            for h in store.search(SearchQuery(text=b.core.claim, k=5), SOLO)
        )
        [vec] = embedder.embed([b.core.claim])
        assert all(
            h.item.core.id != b.core.id for h in store.search(SearchQuery(vector=vec, k=5), SOLO)
        )
        restored = store.get(a.core.id, SOLO)
        assert (
            restored is not None and restored.status == Status.ACTIVE and restored.valid_to is None
        )
        still = store.get(other.core.id, SOLO)
        assert still is not None and still.links == []
        secret = store.get_meta().secret
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, "person:p1")) is not None
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, "name:alice")) is not None
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, "person:p2")) is None
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, None)) is None
        assert [e.action for e in store.query_audit(item_id=b.core.id)][-1] == "forget"
        with pytest.raises(NotFound):
            store.forget(b.core.id, actor="p1")

    def test_forget_everyone_writes_the_author_free_tombstone(self, store: Store) -> None:
        a = make_item()
        store.insert([a], actor="ingest")
        report = store.forget(a.core.id, actor="admin", everyone=True)
        assert report.tombstones == len(author_keys(a.core.author)) + 1
        assert (
            store.has_tombstone(keyed_hash(store.get_meta().secret, a.content_hash, None))
            is not None
        )

    def test_forget_keeps_a_predecessor_superseded_when_another_live_item_supersedes_it(
        self, store: Store
    ) -> None:
        a, b, c = (
            make_item(claim="Friday."),
            make_item(claim="Tuesday."),
            make_item(claim="Wednesday."),
        )
        store.insert([a, b, c], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.link(c.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.update_state(
            a.core.id, status=Status.SUPERSEDED, valid_to=b.core.valid_from, actor="ingest"
        )
        report = store.forget(b.core.id, actor="p1")
        assert report.restored == []
        kept = store.get(a.core.id, SOLO)
        assert kept is not None and kept.status == Status.SUPERSEDED

    def test_superseded_predecessors_reads_both_link_encodings(self, store: Store) -> None:
        # w supersedes in its own scope through its supersedes links, and across scopes the
        # narrower items name it through superseded_by links. What supersedes w, and any other
        # link, is no predecessor.
        w = make_item(claim="Retention is 90 days.")  # team:platform
        old1, both, old2 = (make_item(claim=f"Retention is {n} days.") for n in (10, 20, 30))
        mine = Scope(kind="person", id="p1")
        n1, n2 = (make_item(scope=mine, claim=f"Retention is {n} days for me.") for n in (5, 6))
        wider = make_item(scope=Scope(kind="org", id="acme"), claim="Retention is a year.")
        newer = make_item(claim="Retention is 120 days.")
        related = make_item(scope=mine, claim="Retention matters to me.")
        store.insert([w, old1, both, old2, n1, n2, wider, newer, related], actor="ingest")
        for target in (old1, both, old2):
            store.link(w.core.id, LinkType.SUPERSEDES, target.core.id, actor="ingest")
        for holder in (n2, both, n1):
            store.link(holder.core.id, LinkType.SUPERSEDED_BY, w.core.id, actor="ingest")
        store.link(w.core.id, LinkType.SUPERSEDED_BY, wider.core.id, actor="ingest")
        store.link(newer.core.id, LinkType.SUPERSEDES, w.core.id, actor="ingest")
        store.link(related.core.id, LinkType.DUPLICATE_OF, w.core.id, actor="ingest")
        store.link(w.core.id, LinkType.REFINES, related.core.id, actor="ingest")

        held = store.get(w.core.id, SOLO)
        assert held is not None
        # Its supersedes targets in link order, then the superseded_by holders in links_to
        # order (by id), each once.
        assert superseded_predecessors(store, held) == [
            old1.core.id,
            both.core.id,
            old2.core.id,
            *sorted([n1.core.id, n2.core.id]),
        ]
        lone = store.get(newer.core.id, SOLO)
        assert lone is not None and superseded_predecessors(store, lone) == [w.core.id]
        bare = store.get(related.core.id, SOLO)
        assert bare is not None and superseded_predecessors(store, bare) == []

    @pytest.mark.parametrize("first", ["same-scope", "wider"])
    def test_forget_restores_a_predecessor_only_when_no_live_item_supersedes_it(
        self, store: Store, first: str
    ) -> None:
        # n is superseded twice: in its own scope by w1 (supersedes, stored on w1) and across
        # scopes by the wider w2 (superseded_by, stored on n). Forgetting either superseder
        # leaves n superseded while the other lives; forgetting the second restores it.
        n = make_item(claim="Retention is 30 days.")
        w1 = make_item(claim="Retention is 60 days.")
        w2 = make_item(scope=Scope(kind="org", id="acme"), claim="Retention is 90 days.")
        store.insert([n, w1, w2], actor="ingest")
        store.link(w1.core.id, LinkType.SUPERSEDES, n.core.id, actor="ingest")
        store.link(n.core.id, LinkType.SUPERSEDED_BY, w2.core.id, actor="ingest")
        ends = T0 + timedelta(days=1)
        store.update_state(n.core.id, status=Status.SUPERSEDED, valid_to=ends, actor="ingest")
        order = [w1, w2] if first == "same-scope" else [w2, w1]

        report = store.forget(order[0].core.id, actor="p1")
        assert report.restored == []
        kept = store.get(n.core.id, SOLO)
        assert kept is not None and (kept.status, kept.valid_to) == (Status.SUPERSEDED, ends)

        report = store.forget(order[1].core.id, actor="p1")
        assert report.restored == [n.core.id]
        restored = store.get(n.core.id, SOLO)
        assert restored is not None
        assert (restored.status, restored.valid_to, restored.links) == (Status.ACTIVE, None, [])

    def test_forget_leaves_a_predecessor_whose_other_superseder_is_not_live(
        self, store: Store
    ) -> None:
        # A superseder that is itself superseded (or otherwise not live) holds nothing down.
        n = make_item(claim="Retention is 30 days.")
        w1 = make_item(claim="Retention is 60 days.")
        w2 = make_item(scope=Scope(kind="org", id="acme"), claim="Retention is 90 days.")
        store.insert([n, w1, w2], actor="ingest")
        store.link(w1.core.id, LinkType.SUPERSEDES, n.core.id, actor="ingest")
        store.link(n.core.id, LinkType.SUPERSEDED_BY, w2.core.id, actor="ingest")
        store.update_state(n.core.id, status=Status.SUPERSEDED, actor="ingest")
        store.update_state(w2.core.id, status=Status.RETRACTED, actor="ingest")
        assert store.forget(w1.core.id, actor="p1").restored == [n.core.id]

    # --- batches -------------------------------------------------------------------------

    def test_batch_commits_together_and_rolls_back_together(self, store: Store) -> None:
        a, b = make_item(), make_item(claim="Retention is 30 days.")
        with store.batch():
            store.insert([a], actor="t")
            store.insert([b], actor="t")
            # Reads inside the batch see its uncommitted writes.
            assert store.get(a.core.id, SOLO) is not None
            store.link(a.core.id, LinkType.RELATED, b.core.id, actor="t")
        assert store.get(a.core.id, SOLO) is not None and store.get(b.core.id, SOLO) is not None
        linked = store.get(a.core.id, SOLO)
        assert linked is not None and linked.links == [Link(type=LinkType.RELATED, to_id=b.core.id)]
        c = make_item(claim="Backups run nightly.")
        with pytest.raises(StoreError), store.batch():
            store.insert([c], actor="t")
            # NotFound is a StoreError.
            store.link(c.core.id, LinkType.RELATED, "01ARZ3NDEKTSV4RRFFQ69G5FAV", actor="t")
        assert store.get(c.core.id, SOLO) is None and store.query_audit(item_id=c.core.id) == []
        with pytest.raises(StoreError, match="nest"), store.batch(), store.batch():
            pass
        # The refused nested batch left none open, so the next batch commits.
        with store.batch():
            store.insert([c], actor="t")
        assert store.get(c.core.id, SOLO) is not None

    # --- questions and candidate queues by harvester -------------------------------------

    def test_list_candidates_by_reviewer_and_by_harvester(self, store: Store) -> None:
        def ids(items: Sequence[Item]) -> list[str]:
            return [item.core.id for item in items]

        alice = make_item(Status.CANDIDATE, claim="Alice's queued claim.")
        bob = make_item(
            Status.CANDIDATE,
            claim="When is the deploy window?",
            author=Author(person_id="p2", display_name="Bob", harvester_id="kb-ask"),
        )
        standup = make_item(
            Status.CANDIDATE,
            claim="Standup says the deploy window moved.",
            author=Author(person_id=None, display_name="Standup", harvester_id="source:standup"),
        )
        for candidate in (alice, bob, standup):
            store.put_candidate(candidate)

        assert ids(store.list_candidates("p1")) == [alice.core.id]
        assert ids(store.list_candidates("p1", harvester_ids=["kb-ask"])) == sorted(
            [alice.core.id, bob.core.id]
        )
        assert ids(store.list_candidates(None, harvester_ids=["source:standup"])) == [
            standup.core.id
        ]
        assert store.list_candidates(None) == []

        # The positive control first: a reader of team:platform reaches bob's question.
        assert bob.core.id in ids(
            store.list_candidates(None, harvester_ids=["kb-ask"], reader=PLATFORM)
        )
        # A reader of another team reaches none of it by harvester id.
        assert store.list_candidates(None, harvester_ids=["kb-ask"], reader=FINANCE) == []
        # The reviewer branch is not scoped by the reader.
        assert ids(store.list_candidates("p1", harvester_ids=["kb-ask"], reader=FINANCE)) == [
            alice.core.id
        ]

        # A candidate matching both ways is listed once, and an active item never.
        both = make_item(
            Status.CANDIDATE,
            claim="Alice asks who owns the deploy window.",
            author=Author(person_id="p1", display_name="Alice", harvester_id="kb-ask"),
        )
        store.put_candidate(both)
        active = make_item(
            claim="The deploy window is owned by platform.",
            author=Author(person_id="p2", display_name="Bob", harvester_id="kb-ask"),
        )
        store.insert([active], actor="ingest")
        assert ids(store.list_candidates("p1", harvester_ids=["kb-ask"])) == sorted(
            [alice.core.id, bob.core.id, both.core.id]
        )

    def test_update_question_replaces_the_state_and_refuses_other_kinds(
        self, store: Store, clock: FakeClock
    ) -> None:
        question = make_item(
            kind=Kind.OPEN_QUESTION,
            claim="When is the deploy window?",
            question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="kb://ask/1"),
        )
        answer = make_item(claim="The deploy window is Tuesday.")
        store.insert([question, answer], actor="ingest")
        store.link(question.core.id, LinkType.RELATED, answer.core.id, actor="ingest")
        before = store.get(question.core.id, SOLO)
        assert before is not None

        clock.tick(minutes=5)
        state = QuestionState(assigned_expert="p3", proposed_answers=[answer.core.id])
        updated = store.update_question(question.core.id, state, actor="t")
        assert updated.question_state is not None
        assert updated.question_state.assigned_expert == "p3"
        stored = store.get(question.core.id, SOLO)
        assert stored is not None and stored.question_state == updated.question_state == state
        assert stored.core == before.core and stored.status == before.status == Status.ACTIVE
        assert stored.links == before.links == [Link(type=LinkType.RELATED, to_id=answer.core.id)]
        last = store.query_audit(item_id=question.core.id)[-1]
        assert (last.action, last.item_id) == ("update_question", question.core.id)

        # A candidate question is updated alike.
        candidate = make_item(
            Status.CANDIDATE,
            kind=Kind.OPEN_QUESTION,
            claim="Who owns the deploy window?",
            question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="kb://ask/2"),
        )
        store.put_candidate(candidate)
        flagged = QuestionState(assigned_expert="p3")
        queued = store.update_question(candidate.core.id, flagged, actor="t")
        assert queued.status == Status.CANDIDATE and queued.question_state == flagged
        stored_candidate = store.get(candidate.core.id, SOLO)
        assert stored_candidate is not None and stored_candidate.question_state == flagged

        # Another kind is refused, and an absent id is not found.
        with pytest.raises(StoreError, match="update_question takes an open_question item"):
            store.update_question(answer.core.id, state, actor="t")
        unchanged = store.get(answer.core.id, SOLO)
        assert unchanged is not None and unchanged.question_state is None
        with pytest.raises(NotFound):
            store.update_question(new_item_id(), state, actor="t")

        # It joins a batch: a raise after the update leaves the stored state as before.
        with pytest.raises(RuntimeError), store.batch():
            store.update_question(question.core.id, QuestionState(), actor="t")
            raise RuntimeError("roll back")
        rolled_back = store.get(question.core.id, SOLO)
        assert rolled_back is not None and rolled_back.question_state == state

    def test_list_questions_filters_by_scope_and_status_without_a_reader(
        self, store: Store
    ) -> None:
        def question(status: Status, claim: str, scope: str = "team:platform") -> Item:
            return make_item(
                status,
                kind=Kind.OPEN_QUESTION,
                claim=claim,
                scope=Scope.parse(scope),
                author=ALICE if scope == "team:platform" else BOB,
                question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="kb://ask/1"),
            )

        platform = question(Status.ACTIVE, "When is the platform deploy window?")
        finance = question(Status.ACTIVE, "When is the finance close?", "team:finance")
        answered = question(Status.ANSWERED, "Who owns the deploy window?")
        candidate = question(Status.CANDIDATE, "Who approves the deploy window?")
        fact = make_item(claim="The deploy window is Tuesday.")
        store.insert([platform, finance, answered, fact], actor="ingest")
        store.put_candidate(candidate)

        def ids(items: Sequence[Item]) -> list[str]:
            return [item.core.id for item in items]

        assert ids(store.list_questions(scopes=["team:platform"])) == [platform.core.id]
        assert ids(store.list_questions(scopes=None)) == sorted([platform.core.id, finance.core.id])
        assert store.list_questions(scopes=[]) == []
        both = store.list_questions(
            scopes=["team:platform"], statuses={Status.ANSWERED, Status.CANDIDATE}
        )
        assert ids(both) == sorted([answered.core.id, candidate.core.id])
        everything = store.list_questions(
            scopes=None, statuses={Status.ACTIVE, Status.ANSWERED, Status.CANDIDATE}
        )
        assert fact.core.id not in ids(everything) and len(everything) == 4

    def test_neighbours_never_return_a_question(self, store: Store) -> None:
        fact = make_item(claim="The deploy window is Tuesday.")
        asked = make_item(
            kind=Kind.OPEN_QUESTION,
            claim="When is the deploy window?",
            question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="kb://ask/1"),
        )
        store.insert([fact, asked], actor="ingest")
        probe = make_item(claim="The deploy window is Tuesday morning.")
        hits = store.neighbours(probe, 10, ["team:platform"])
        # The positive control first: the fact about the deploy window is a neighbour.
        assert fact.core.id in {hit.item.core.id for hit in hits}
        assert all(hit.item.core.kind is not Kind.OPEN_QUESTION for hit in hits)

    # --- supporting records ------------------------------------------------------------

    def test_cursors_round_trip(self, store: Store, clock: FakeClock) -> None:
        assert store.get_cursor("sessions", "person:p1") is None
        state = store.set_cursor("sessions", "person:p1", "2026-10-01T09:00:00Z|abc")
        assert state.cursor == "2026-10-01T09:00:00Z|abc" and state.updated_at == clock.now
        clock.tick(hours=1)
        store.set_cursor("sessions", "person:p1", "next")
        got = store.get_cursor("sessions", "person:p1")
        assert got is not None and got.cursor == "next" and got.updated_at == clock.now

    def test_tombstones_api(self, store: Store, clock: FakeClock) -> None:
        t0 = clock.now
        first = store.put_tombstone("01ARZ3NDEKTSV4RRFFQ69G5FAV", "k1", TombstoneKind.RETRACTION)
        clock.tick(days=1)
        store.put_tombstone("01ARZ3NDEKTSV4RRFFQ69G5FAW", "k2", TombstoneKind.FORGET)
        assert store.has_tombstone("k1") == first
        assert [t.keyed_hash for t in store.tombstones_since(t0 + timedelta(hours=1))] == ["k2"]

    def test_meta_reports_embedder_and_secret(self, store: Store, embedder: FakeEmbedder) -> None:
        meta = store.get_meta()
        assert (
            meta.embedding_model == embedder.model_id
            and meta.embedding_dimension == embedder.dimension
        )
        assert meta.schema_version == 1 and len(meta.secret) >= 32

    def test_capabilities_are_reported(self, store: Store) -> None:
        caps = store.capabilities
        assert isinstance(caps.vector_search, bool)

    # --- persons and keys ------------------------------------------------------------------

    def test_persons_round_trip_and_upsert(self, store: Store) -> None:
        assert store.get_person("p1") is None and store.list_persons() == []
        store.put_person(BOB_PERSON, actor="admin")
        store.put_person(ALICE_PERSON, actor="admin")
        assert store.get_person("p1") == ALICE_PERSON and store.get_person("p2") == BOB_PERSON
        assert store.list_persons() == [ALICE_PERSON, BOB_PERSON]
        linked = Person(
            person_id="p1",
            display_name="Alice Smith",
            identities=Identities(git_email="alice@example.com", speaker_names=["Alice S"]),
            teams=["platform", "data"],
            org="acme",
            admin=True,
        )
        store.put_person(linked, actor="admin")
        assert store.get_person("p1") == linked
        assert store.list_persons() == [linked, BOB_PERSON]
        assert store.get_person("p3") is None

    def test_keys_enrol_list_and_revoke_once(self, store: Store, clock: FakeClock) -> None:
        key = make_key("p1")
        store.put_key(key, actor="p1")
        assert store.get_key(key.key_id) == key and store.get_key("nope") is None
        # One person's keys, by enrolled_at and then key_id.
        newer = make_key("p1", key_id="k-newer", enrolled_at=T0 + timedelta(days=2))
        tie_low, tie_high = (
            make_key("p1", key_id=f"k-tie-{n}", enrolled_at=T0 + timedelta(days=1)) for n in (1, 2)
        )
        for each in (newer, tie_high, make_key("p2", key_id="k-bob"), tie_low):
            store.put_key(each, actor="p1")
        assert store.list_keys("p1") == [key, tie_low, tie_high, newer]
        assert [k.key_id for k in store.list_keys("p2")] == ["k-bob"]
        assert store.list_keys("p3") == []
        relabelled = newer.model_copy(update={"device_label": "laptop"})
        store.put_key(relabelled, actor="p1")
        assert store.get_key("k-newer") == relabelled and len(store.list_keys("p1")) == 4

        first = store.revoke_key(key.key_id, revoked_at=clock.now, reason="lost", actor="p1")
        assert (first.revoked_at, first.compromised_since, first.reason) == (
            clock.now,
            None,
            "lost",
        )
        assert store.get_key(key.key_id) == first
        clock.tick(days=1)
        again = store.revoke_key(
            key.key_id, revoked_at=clock.now, compromised_since=T0, actor="admin"
        )
        assert again.revoked_at == first.revoked_at and again.compromised_since == T0
        assert again.reason == "lost"
        later = store.revoke_key(
            key.key_id,
            revoked_at=clock.now,
            compromised_since=T0 + timedelta(hours=1),
            actor="admin",
        )
        stored = store.get_key(key.key_id)
        assert later.compromised_since == T0
        assert stored is not None and stored.compromised_since == T0
        earlier = store.revoke_key(
            key.key_id,
            revoked_at=clock.now,
            compromised_since=T0 - timedelta(hours=1),
            reason="stolen",
            actor="admin",
        )
        assert earlier.compromised_since == T0 - timedelta(hours=1)
        assert earlier.revoked_at == first.revoked_at and earlier.reason == "stolen"
        # None clears neither the compromise time nor the reason.
        kept = store.revoke_key(key.key_id, revoked_at=clock.now, actor="p1")
        assert kept.compromised_since == T0 - timedelta(hours=1) and kept.reason == "stolen"
        assert store.get_key(key.key_id) == kept and store.list_keys("p1")[0] == kept
        # A first revoke that names a compromise time stores it.
        fresh = store.revoke_key(
            tie_low.key_id, revoked_at=clock.now, compromised_since=T0, actor="admin"
        )
        assert (fresh.revoked_at, fresh.compromised_since, fresh.reason) == (clock.now, T0, None)
        with pytest.raises(NotFound):
            store.revoke_key("nope", revoked_at=clock.now, actor="p1")

        # A re-put never undoes or moves a revocation: the stored revocation fields stand and
        # only the other fields are replaced.
        store.put_key(key.model_copy(update={"device_label": "phone"}), actor="p1")
        reput = kept.model_copy(update={"device_label": "phone"})
        assert store.get_key(key.key_id) == reput
        store.put_key(
            reput.model_copy(
                update={
                    "revoked_at": clock.now + timedelta(days=1),
                    "compromised_since": T0 + timedelta(days=5),
                    "reason": "found",
                }
            ),
            actor="p1",
        )
        assert store.get_key(key.key_id) == reput
        # A key with no revocation stored takes the incoming one, as any upserted field.
        retired = tie_high.model_copy(update={"revoked_at": clock.now, "reason": "retired"})
        store.put_key(retired, actor="p1")
        assert store.get_key(tie_high.key_id) == retired
        # A key never moves to another person, revoked or not; the refusal writes nothing.
        audited = len(store.query_audit())
        for stored_key in (reput, relabelled):
            with pytest.raises(StoreError, match=r"^put_key cannot move a key to another person$"):
                store.put_key(stored_key.model_copy(update={"person_id": "p2"}), actor="admin")
        assert store.get_key(key.key_id) == reput and store.get_key("k-newer") == relabelled
        assert [k.key_id for k in store.list_keys("p2")] == ["k-bob"]
        assert len(store.query_audit()) == audited

    def test_put_key_never_swaps_the_public_key_behind_a_key_id(self, store: Store) -> None:
        key = make_key("p1")
        store.put_key(key, actor="p1")
        revoked = store.revoke_key(key.key_id, revoked_at=T0, actor="p1")
        other = make_key("p1", key_id="k-other")
        store.put_key(other, actor="p1")
        audited = len(store.query_audit())
        swapped = "B" * 43  # another 32 bytes, base64url unpadded
        for stored_key in (revoked, other):
            # The refusal names no key material, and writes nothing.
            with pytest.raises(StoreError, match=r"^put_key cannot change a key's public key$"):
                store.put_key(stored_key.model_copy(update={"public_key": swapped}), actor="p1")
        assert store.get_key(key.key_id) == revoked and store.get_key("k-other") == other
        assert len(store.query_audit()) == audited

    # --- tokens --------------------------------------------------------------------------------

    def test_tokens_round_trip_list_and_revoke_once(self, store: Store, clock: FakeClock) -> None:
        mine = make_token()
        bot = make_token(
            "bot", None, owner="p1", scopes=["team:platform"], issued_at=T0 + timedelta(hours=1)
        )
        other = make_token(person_id="p2")
        for token in (bot, other, mine):
            store.put_token(token, actor="t")
        assert store.get_token(mine.token_id) == mine and store.get_token(bot.token_id) == bot
        assert store.get_token(new_item_id()) is None
        # Every token the person owns or is bound to, by issued_at then token_id; p2's is not.
        assert [t.token_id for t in store.list_tokens("p1")] == [mine.token_id, bot.token_id]
        assert store.list_tokens("p2") == [other] and store.list_tokens("p3") == []
        # Tokens issued at one time list by token_id, whatever order they were put in.
        ties = sorted([make_token(), make_token()], key=lambda t: t.token_id, reverse=True)
        for token in ties:
            store.put_token(token, actor="t")
        at_t0 = sorted([mine, *ties], key=lambda t: t.token_id)
        assert store.list_tokens("p1") == [*at_t0, bot]

        first = store.revoke_token(mine.token_id, revoked_at=clock.now, actor="p1")
        assert first == mine.replace(revoked_at=clock.now)
        assert store.get_token(mine.token_id) == first
        clock.tick(hours=1)
        again = store.revoke_token(mine.token_id, revoked_at=clock.now, actor="p1")
        assert again.revoked_at == first.revoked_at and store.get_token(mine.token_id) == first
        # A revoked token is still listed.
        assert first in store.list_tokens("p1")
        # A re-put keeps the revocation and takes the label; a bot takes a new owner.
        store.put_token(mine.replace(label="renamed"), actor="t")
        assert store.get_token(mine.token_id) == first.replace(label="renamed")
        store.put_token(bot.replace(owner="p2"), actor="admin")
        assert store.get_token(bot.token_id) == bot.replace(owner="p2")
        assert bot.replace(owner="p2") in store.list_tokens("p2")
        assert bot.token_id not in {t.token_id for t in store.list_tokens("p1")}
        # The binding and the secret never change; the refusals write nothing.
        audited = len(store.query_audit())
        with pytest.raises(StoreError):
            store.put_token(mine.replace(secret_hash="1" * 64), actor="t")
        with pytest.raises(StoreError):
            store.put_token(bot.replace(scopes=["team:finance"]), actor="t")
        assert store.get_token(mine.token_id) == first.replace(label="renamed")
        assert store.get_token(bot.token_id) == bot.replace(owner="p2")
        assert len(store.query_audit()) == audited
        with pytest.raises(NotFound):
            store.revoke_token("01NOSUCHTOKEN00000000000AA", revoked_at=clock.now, actor="t")

        events = [e for e in store.query_audit() if e.related_id == mine.token_id]
        assert [(e.actor, e.action, e.item_id) for e in events] == [
            ("t", "put_token", None),
            ("p1", "revoke_token", None),
            ("p1", "revoke_token", None),
            ("t", "put_token", None),
        ]

    # --- disputes ----------------------------------------------------------------------------

    def test_disputes_open_update_close_and_list_by_scope_and_item(
        self, store: Store, clock: FakeClock
    ) -> None:
        a, b, c = (new_item_id() for _ in range(3))
        low, high, last = sorted(new_item_id() for _ in range(3))
        platform = make_dispute([a, b], id=high, scope="team:platform", owner="p1", opened_at=T0)
        org = make_dispute([b, c], id=low, scope="org:acme", owner=None, opened_at=T0)
        finance = make_dispute(
            [c, a], id=last, scope="team:finance", owner="p2", opened_at=T0 - timedelta(hours=1)
        )
        for each in (platform, org, finance):
            store.open_dispute(each, actor="ingest")
        assert store.get_dispute(platform.id) == platform
        assert store.get_dispute(new_item_id()) is None
        # By opened_at, then id.
        assert store.list_disputes() == [finance, org, platform]
        assert store.list_disputes(scopes=["team:platform", "org:acme"]) == [org, platform]
        assert store.list_disputes(scopes=["team:finance"]) == [finance]
        assert store.list_disputes(scopes=["person:p1"]) == []
        # An empty scope list is a reader who can read nothing, never every scope.
        assert store.list_disputes(scopes=[]) == []
        assert store.list_disputes(scopes=[], item_id=a, open_only=False) == []
        assert store.list_disputes(item_id=a) == [finance, platform]
        assert store.list_disputes(item_id=a, scopes=["team:platform"]) == [platform]
        assert store.list_disputes(item_id=new_item_id()) == []
        with pytest.raises(StoreError):
            store.open_dispute(platform, actor="ingest")

        joined = store.update_dispute(platform.id, item_ids=[a, b, c], actor="ingest")
        assert joined.item_ids == [a, b, c] and joined.owner == "p1"
        assert store.get_dispute(platform.id) == joined
        assert store.list_disputes(item_id=c) == [finance, org, joined]
        rerouted = store.update_dispute(platform.id, owner="p3", actor="ingest")
        assert rerouted.owner == "p3" and rerouted.item_ids == [a, b, c]
        cleared = store.update_dispute(platform.id, owner="clear", actor="ingest")
        assert cleared.owner is None and cleared.item_ids == [a, b, c]
        left = store.update_dispute(platform.id, item_ids=[b, c], actor="withdrawal")
        assert left.item_ids == [b, c] and left.owner is None
        assert store.list_disputes(item_id=a) == [finance]
        with pytest.raises(StoreError):
            store.update_dispute(platform.id, item_ids=[], actor="withdrawal")
        assert store.get_dispute(platform.id) == left
        with pytest.raises(NotFound):
            store.update_dispute(new_item_id(), owner="p1", actor="ingest")

        ruling = new_item_id()
        clock.tick(hours=2)
        closed = store.close_dispute(org.id, closed_at=clock.now, ruling_id=ruling, actor="p1")
        assert (closed.closed_at, closed.ruling_id) == (clock.now, ruling)
        assert closed.model_copy(update={"closed_at": None, "ruling_id": None}) == org
        assert store.get_dispute(org.id) == closed
        # A second close never rewrites the ruling, and writes and audits nothing.
        audited = len(store.query_audit())
        with pytest.raises(StoreError, match="already closed"):
            store.close_dispute(org.id, closed_at=clock.now, ruling_id=new_item_id(), actor="p2")
        assert store.get_dispute(org.id) == closed and len(store.query_audit()) == audited
        assert store.list_disputes() == [finance, left]
        assert store.list_disputes(open_only=False) == [finance, closed, left]
        assert store.list_disputes(item_id=b) == [left]
        assert store.list_disputes(item_id=b, open_only=False) == [closed, left]
        unruled = store.close_dispute(
            finance.id, closed_at=clock.now, ruling_id=None, actor="withdrawal"
        )
        assert unruled.ruling_id is None and unruled.closed_at == clock.now
        assert store.list_disputes(scopes=["team:finance"]) == []
        with pytest.raises(NotFound):
            store.close_dispute(new_item_id(), closed_at=clock.now, ruling_id=None, actor="p1")

    # --- votes -------------------------------------------------------------------------------

    def test_votes_replace_per_principal_and_clear(self, store: Store, clock: FakeClock) -> None:
        item, other = make_item(), make_item(claim="Retention is 30 days.")
        store.insert([item, other], actor="ingest")
        assert store.list_votes(item.core.id) == []
        first = store.record_vote(item.core.id, ALICE_HUMAN, "wrong", "stale", actor="p1")
        assert first == Vote(
            item_id=item.core.id, principal=ALICE_HUMAN, value="wrong", note="stale", time=T0
        )
        agent = store.record_vote(
            item.core.id, agent_for("p1"), "wrong", flags=["injection_suspect"], actor="agent:p1"
        )
        assert agent.flags == ["injection_suspect"] and agent.note is None
        bob = store.record_vote(item.core.id, BOB_HUMAN, "helpful", actor="p2")
        store.record_vote(other.core.id, BOB_HUMAN, "wrong", actor="p2")
        assert store.list_votes(item.core.id) == [agent, first, bob]
        clock.tick(minutes=5)
        replaced = store.record_vote(item.core.id, ALICE_HUMAN, "helpful", actor="p1")
        assert (replaced.value, replaced.note, replaced.time) == ("helpful", None, clock.now)
        # One vote per principal id, by time and then principal id: Alice's second vote
        # replaces her first, and her agent's vote is its own.
        assert store.list_votes(item.core.id) == [agent, bob, replaced]
        store.clear_votes(item.core.id, actor="p1")
        assert store.list_votes(item.core.id) == []
        assert [v.principal for v in store.list_votes(other.core.id)] == [BOB_HUMAN]
        with pytest.raises(NotFound):
            store.record_vote(new_item_id(), ALICE_HUMAN, "wrong", actor="p1")

    def test_flagged_votes_are_the_flagged_votes_on_live_items_in_the_scopes(
        self, store: Store
    ) -> None:
        platform = make_item()  # team:platform
        finance = make_item(
            claim="Invoices close on the 5th.", scope=Scope(kind="team", id="finance"), author=BOB
        )
        gone = make_item(Status.SUPERSEDED, claim="Deploys happen on Monday.")
        store.insert([platform, finance, gone], actor="ingest")
        flags = ["injection_suspect"]
        bobs = store.record_vote(platform.core.id, BOB_HUMAN, "wrong", "x", flags=flags, actor="p2")
        agents = store.record_vote(
            platform.core.id, agent_for("p1"), "wrong", flags=flags, actor="agent:p1"
        )
        store.record_vote(platform.core.id, ALICE_HUMAN, "helpful", "fine", actor="p1")
        theirs = store.record_vote(finance.core.id, BOB_HUMAN, "wrong", flags=flags, actor="p2")
        store.record_vote(gone.core.id, ALICE_HUMAN, "wrong", flags=flags, actor="p1")

        # A flagged vote in a readable scope, by item id and then principal id; an unflagged
        # vote, one on an item in another scope and one on an item no longer live are not.
        assert store.flagged_votes(["person:p1", "team:platform"]) == [agents, bobs]
        assert store.flagged_votes(["team:finance"]) == [theirs]
        everyone = sorted([agents, bobs, theirs], key=lambda v: (v.item_id, v.principal.id))
        assert store.flagged_votes(None) == everyone
        assert store.flagged_votes([]) == []

    def test_an_invalid_vote_is_refused_naming_only_the_type(self, store: Store) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        kept = store.record_vote(item.core.id, ALICE_HUMAN, "wrong", actor="p1")
        audited = len(store.query_audit())
        bad_value: Any = "maybe"
        with pytest.raises(StoreError) as refused:
            store.record_vote(item.core.id, ALICE_HUMAN, bad_value, actor="p1")
        # The message names the record and exception types, never the input.
        assert str(refused.value) == "invalid Vote: ValidationError"
        assert store.list_votes(item.core.id) == [kept]
        assert len(store.query_audit()) == audited

    # --- notices ------------------------------------------------------------------------------

    def test_notices_list_per_recipient_and_dismiss(self, store: Store, clock: FakeClock) -> None:
        a, b = new_item_id(), new_item_id()
        low, high = sorted(new_item_id() for _ in range(2))
        held = _notice("p1", NoticeKind.HELD, a, id=high)
        wider = _notice("p1", NoticeKind.WIDER_CONFLICT, b, id=low)
        merged = _notice("p1", NoticeKind.CO_CONTRIBUTOR, None, created_at=T0 + timedelta(hours=1))
        bobs = _notice("p2", NoticeKind.CONTESTED, a)
        for each in (merged, held, bobs, wider):
            store.put_notice(each, actor="ingest")
        # One recipient's notices, by created_at and then id.
        assert store.list_notices("p1") == [wider, held, merged]
        assert store.list_notices("p2") == [bobs] and store.list_notices("p3") == []
        assert store.get_notice(held.id) == held and store.get_notice(merged.id) == merged
        assert store.get_notice("01NOSUCHNOTICE0000000000AA") is None
        clock.tick(hours=2)
        dismissed = store.dismiss_notice(held.id, dismissed_at=clock.now, actor="p1")
        assert dismissed == held.model_copy(update={"dismissed_at": clock.now})
        assert store.get_notice(held.id) == dismissed
        assert store.list_notices("p1") == [wider, merged]
        assert store.list_notices("p1", include_dismissed=True) == [wider, dismissed, merged]
        assert store.list_notices("p2") == [bobs]
        moved = bobs.model_copy(update={"excerpt": "deploys moved"})
        store.put_notice(moved, actor="ingest")
        assert store.list_notices("p2") == [moved]
        with pytest.raises(NotFound):
            store.dismiss_notice("01NOSUCHNOTICE0000000000AA", dismissed_at=clock.now, actor="p1")

    def test_delete_notices_for_removes_only_that_items_notices(
        self, store: Store, clock: FakeClock
    ) -> None:
        a, b = new_item_id(), new_item_id()
        named = _notice("p1", NoticeKind.WIDER_CONFLICT, a)
        named_dismissed = _notice("p1", NoticeKind.HELD, a)
        other = _notice("p1", NoticeKind.CONTESTED, b)
        merged = _notice("p1", NoticeKind.CO_CONTRIBUTOR, None, created_at=T0 + timedelta(hours=1))
        for each in (named, named_dismissed, other, merged):
            store.put_notice(each, actor="ingest")
        store.dismiss_notice(named_dismissed.id, dismissed_at=clock.now, actor="p1")
        assert store.delete_notices_for(a, actor="t") == 2
        assert store.list_notices("p1", include_dismissed=True) == [other, merged]
        assert store.get_notice(named.id) is None and store.get_notice(named_dismissed.id) is None
        assert store.delete_notices_for(a, actor="t") == 0
        # Every recipient's notices naming the item go; a co-contributor notice never does.
        bobs = _notice("p2", NoticeKind.CONTESTED, b)
        store.put_notice(bobs, actor="ingest")
        assert store.delete_notices_for(b, actor="t") == 2
        assert store.list_notices("p1", include_dismissed=True) == [merged]
        assert store.list_notices("p2", include_dismissed=True) == []

    def test_notices_for_lists_one_items_notices_to_every_recipient(
        self, store: Store, clock: FakeClock
    ) -> None:
        a, b = new_item_id(), new_item_id()
        alices = _notice("p1", NoticeKind.WIDER_CONFLICT, a, created_at=T0 + timedelta(hours=2))
        bobs = _notice("p2", NoticeKind.CONTESTED, a, created_at=T0 + timedelta(hours=1))
        held = _notice("p2", NoticeKind.HELD, a, created_at=T0 + timedelta(hours=3))
        other = _notice("p1", NoticeKind.CONTESTED, b)
        merged = _notice("p1", NoticeKind.CO_CONTRIBUTOR, None)
        for each in (alices, bobs, held, other, merged):
            store.put_notice(each, actor="ingest")
        dismissed = store.dismiss_notice(held.id, dismissed_at=clock.now, actor="p2")
        audited = len(store.query_audit())

        # Every recipient's, dismissed or not, by created_at as list_notices orders them; a
        # co-contributor notice (item_id None) never matches.
        assert store.notices_for(a) == [bobs, alices, dismissed]
        assert store.notices_for(b) == [other]
        assert store.notices_for(new_item_id()) == []
        assert len(store.query_audit()) == audited  # a read: nothing is audited

    # --- source states, the outbox and the needs-review bucket ----------------------------

    def test_source_states_upsert_and_list_by_name(self, store: Store, clock: FakeClock) -> None:
        assert store.get_source_state("standup") is None and store.list_source_states() == []
        a = SourceState.build(name="standup", scope="team:platform", owner="p1", digest="d" * 64)
        b = a.replace(name="allhands")
        store.put_source_state(a, actor="t")
        store.put_source_state(b, actor="t")
        assert [s.name for s in store.list_source_states()] == ["allhands", "standup"]

        ran = a.replace(opted_in_at=T0, documents=3, spend={"extract": 12})
        store.put_source_state(ran, actor="t")
        assert store.get_source_state("standup") == ran
        assert len(store.list_source_states()) == 2
        last = store.query_audit()[-1]
        assert (last.action, last.item_id) == ("put_source_state", None)

        # A put inside a batch that fails is rolled back with it.
        with pytest.raises(RuntimeError), store.batch():
            store.put_source_state(ran.replace(documents=9), actor="t")
            raise RuntimeError("abort")
        assert store.get_source_state("standup") == ran

    def test_messages_upsert_and_list_by_every_filter(self, store: Store, clock: FakeClock) -> None:
        ids = _message_ids
        item, other, notice, dispute = (new_item_id() for _ in range(4))
        m1, m2, m3 = _three_messages(item, other, notice, dispute)
        # Put out of order: the listing orders them, not the puts.
        for message in (m3, m1, m2):
            store.put_message(message, actor="t")

        assert store.get_message(m1.id) == m1 and store.get_message(m2.id) == m2
        assert store.get_message(new_item_id()) is None
        assert ids(store.list_messages()) == [m1.id, m2.id, m3.id]
        assert ids(store.list_messages(states={MessageState.PENDING})) == [m1.id, m3.id]
        assert store.list_messages(states=set()) == []
        assert ids(store.list_messages(recipient="p3")) == [m2.id, m3.id]
        assert ids(store.list_messages(names_item=item)) == [m1.id]
        assert ids(store.list_messages(names_item=other)) == [m2.id]
        assert ids(store.list_messages(notice_id=notice)) == [m1.id]
        assert ids(store.list_messages(dispute_id=dispute)) == [m2.id]
        assert ids(store.list_messages(source="standup")) == [m3.id]
        assert ids(store.list_messages(sent_since=T0 + timedelta(minutes=2))) == [m2.id]
        assert store.list_messages(sent_since=T0 + timedelta(minutes=3)) == []
        assert ids(store.list_messages(states={MessageState.SENT}, recipient="p1")) == [m2.id]
        assert store.list_messages(states={MessageState.PENDING}, dispute_id=dispute) == []

        store.put_message(m1.replace(state=MessageState.CANCELLED), actor="t")
        stored = store.get_message(m1.id)
        assert stored is not None and stored.state is MessageState.CANCELLED
        assert len(store.list_messages()) == 3
        assert ids(store.list_messages(states={MessageState.PENDING})) == [m3.id]
        last = store.query_audit()[-1]
        assert (last.action, last.item_id, last.related_id) == ("put_message", item, m1.id)

    def test_messages_list_by_kind_and_by_filters_together(
        self, store: Store, clock: FakeClock
    ) -> None:
        ids = _message_ids
        item, other, notice, dispute = (new_item_id() for _ in range(4))
        m1, m2, m3 = _three_messages(item, other, notice, dispute)
        m4 = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p3"],
            notice_id=new_item_id(),
            item_id=other,
            created_at=T0 + timedelta(minutes=4),
            not_before=T0 + timedelta(minutes=4),
            state=MessageState.SENT,
            sent_at=T0 + timedelta(minutes=5),
        )
        for message in (m4, m3, m1, m2):
            store.put_message(message, actor="t")

        assert ids(store.list_messages(kind=MessageKind.DISPUTE_THREAD)) == [m2.id]
        assert ids(store.list_messages(kind=MessageKind.NOTICE)) == [m1.id, m4.id]
        assert ids(store.list_messages(kind=MessageKind.NOTICE, recipient="p3")) == [m4.id]
        # Once in `included`, once as the item_id.
        assert ids(store.list_messages(names_item=other)) == [m2.id, m4.id]
        sent_late = store.list_messages(
            recipient="p3", states={MessageState.SENT}, sent_since=T0 + timedelta(minutes=3)
        )
        assert ids(sent_late) == [m4.id]
        sent_threads = store.list_messages(
            states={MessageState.SENT}, kind=MessageKind.DISPUTE_THREAD
        )
        assert ids(sent_threads) == [m2.id]
        # Every filter matches a whole value, never a prefix or a pattern.
        assert store.list_messages(recipient="p") == []
        assert store.list_messages(recipient="p1%") == []
        assert store.list_messages(names_item=other[:-1]) == []
        assert store.list_messages(source="stand%") == []

    def test_messages_are_counted_by_state(self, store: Store, clock: FakeClock) -> None:
        assert store.count_messages() == {}
        m1, m2, m3 = _three_messages(*(new_item_id() for _ in range(4)))
        for message in (m1, m3, m2):
            store.put_message(message, actor="t")
        assert store.count_messages() == {MessageState.PENDING: 2, MessageState.SENT: 1}

        before = len(store.query_audit())
        store.count_messages()
        assert len(store.query_audit()) == before

        store.put_message(m1.replace(state=MessageState.CANCELLED), actor="t")
        assert store.count_messages() == {
            MessageState.PENDING: 1,
            MessageState.SENT: 1,
            MessageState.CANCELLED: 1,
        }

    def test_messages_are_counted_by_error(self, store: Store, clock: FakeClock) -> None:
        # Final review I-2: what `kb status` shows of why messages fail, counted in the query.
        assert store.count_message_errors() == {}
        m1, m2, m3 = _three_messages(*(new_item_id() for _ in range(4)))
        unreachable = "RecipientUnreachable:slack:no_address"
        store.put_message(m1.replace(error=unreachable, attempts=1), actor="t")
        store.put_message(m2, actor="t")
        store.put_message(m3.replace(state=MessageState.FAILED, error=unreachable), actor="t")
        assert store.count_message_errors() == {unreachable: 2}
        before = len(store.query_audit())
        store.count_message_errors()
        assert len(store.query_audit()) == before
        store.put_message(
            m1.replace(error="TransportError:smtp:SMTPAuthenticationError"), actor="t"
        )
        assert store.count_message_errors() == {
            unreachable: 1,
            "TransportError:smtp:SMTPAuthenticationError": 1,
        }

    def test_needs_review_chunks_are_kept_by_source(self, store: Store, clock: FakeClock) -> None:
        def chunk(
            source: str, created_at: datetime, scope: str = "team:platform"
        ) -> NeedsReviewChunk:
            return NeedsReviewChunk.build(
                id=new_item_id(),
                source=source,
                scope=scope,
                link=f"meeting://{source}/1",
                chunk_index=0,
                text='{"speaker": "S1", "text": "Rollbacks need two approvals."}',
                error="ValidationError",
                created_at=created_at,
            )

        assert store.list_needs_review("standup") == []
        a = chunk("standup", T0)
        b = chunk("standup", T0 + timedelta(minutes=1))
        c = chunk("allhands", T0)
        for each in (b, a, c):
            store.put_needs_review(each, actor="t")
        assert [x.id for x in store.list_needs_review("standup")] == [a.id, b.id]
        assert store.list_needs_review("standup")[0] == a
        last = store.query_audit()[-1]
        assert (last.action, last.item_id, last.related_id) == ("put_needs_review", None, c.id)

        assert store.delete_needs_review(a.id, actor="t") is True
        assert store.delete_needs_review(a.id, actor="t") is False
        assert [x.id for x in store.list_needs_review("standup")] == [b.id]
        deletes = [e for e in store.query_audit() if e.action == "delete_needs_review"]
        assert [(e.item_id, e.related_id) for e in deletes] == [(None, a.id)]

        d = chunk("standup", T0 + timedelta(minutes=2), scope="team:finance")
        store.put_needs_review(d, actor="t")
        # With no reader, every scope.
        assert [x.id for x in store.list_needs_review("standup")] == [b.id, d.id]
        # The positive control first: a reader of team:platform reaches its chunk.
        assert [x.id for x in store.list_needs_review("standup", reader=PLATFORM)] == [b.id]
        assert [x.id for x in store.list_needs_review("standup", reader=FINANCE)] == [d.id]
        assert [x.id for x in store.list_needs_review("standup", reader=SOLO)] == [b.id, d.id]

    def test_expired_items_are_listed_by_harvester_id(self, store: Store, clock: FakeClock) -> None:
        def by(harvester_id: str, claim: str, status: Status = Status.CANDIDATE) -> Item:
            author = Author(person_id=None, display_name="standup", harvester_id=harvester_id)
            return make_item(status, claim=claim, author=author)

        e1 = by("source:standup", "Rollbacks need two approvals.")
        e2 = by("source:standup", "The deploy window is Tuesday.")
        e3 = by("source:allhands", "The offsite is in March.")
        e4 = make_item(
            Status.CANDIDATE,
            claim="Retention is 30 days.",
            author=Author(person_id="p1", display_name="Alice", harvester_id="kb-add"),
        )
        c1 = by("source:standup", "Backups run nightly.")
        for candidate in (e1, e2, e3, e4, c1):
            store.put_candidate(candidate)
        for expired in (e1, e2, e3, e4):
            store.update_state(expired.core.id, status=Status.EXPIRED, actor="t")
        a1 = by("source:standup", "The cache TTL is 60 seconds.", Status.ACTIVE)
        store.insert([a1], actor="ingest")

        def ids(items: Sequence[Item]) -> list[str]:
            return [i.core.id for i in items]

        # No other harvester's row, no candidate and no active row.
        assert ids(store.list_expired(["source:standup"])) == sorted([e1.core.id, e2.core.id])
        assert ids(store.list_expired(["source:standup", "source:allhands"])) == sorted(
            [e1.core.id, e2.core.id, e3.core.id]
        )
        assert store.list_expired([]) == []
        assert all(i.status is Status.EXPIRED for i in store.list_expired(["source:standup"]))
        # Every row is in team:platform. The positive control first.
        assert ids(store.list_expired(["source:standup"], reader=PLATFORM)) == sorted(
            [e1.core.id, e2.core.id]
        )
        assert store.list_expired(["source:standup"], reader=FINANCE) == []

    # --- withdrawal lookups -------------------------------------------------------------------

    def test_links_to_delete_item_and_lookups_by_key(
        self, store: Store, clock: FakeClock, embedder: FakeEmbedder
    ) -> None:
        a = make_item(claim="Deploys happen on Friday.").replace(signer_key_id="k1")
        b = make_item(claim="Deploys happen on Tuesday.")
        c = make_item(claim="Retention is 30 days.")
        d = make_item(claim="Backups run nightly.")
        store.insert([a, b, c, d], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.link(c.core.id, LinkType.RELATED, a.core.id, actor="ingest")
        store.link(c.core.id, LinkType.DISPUTES, a.core.id, actor="ingest")
        store.link(a.core.id, LinkType.RELATED, d.core.id, actor="ingest")
        # Every link into the item, by from_id and then type.
        assert store.links_to(a.core.id) == sorted(
            [
                (b.core.id, LinkType.SUPERSEDES),
                (c.core.id, LinkType.RELATED),
                (c.core.id, LinkType.DISPUTES),
            ]
        )
        assert store.links_to(d.core.id) == [(a.core.id, LinkType.RELATED)]
        assert store.links_to(b.core.id) == [] and store.links_to(new_item_id()) == []

        cand = make_item(author=BOB, claim="Deploys happen on Friday.")
        merged_id, corroboration_id = store.merge(
            a.core.id,
            cand.core.id,
            cand.core.sources,
            "p2",
            author=BOB,
            content_hash=cand.content_hash,
            signer_key_id="k2",
            actor="ingest",
        )
        target = store.get(a.core.id, SOLO)
        assert target is not None and target.merged_sources[0].entry_id == merged_id
        assert store.merged_entry(cand.core.id) == (a.core.id, target.merged_sources[0])
        assert store.merged_entry(a.core.id) is None
        assert merged_id != cand.core.id
        assert store.merged_entries_by_key("k2") == [
            (a.core.id, merged_id),
            (a.core.id, corroboration_id),
        ]
        store.record_vote(a.core.id, ALICE_HUMAN, "helpful", actor="p1")

        # items_signed_by: any status, by id, ingested strictly after the given time.
        clock.tick(hours=1)
        held = make_item(Status.HELD, claim="Invoices go out monthly.").replace(signer_key_id="k1")
        elsewhere = make_item(claim="Alerts page the on-call engineer.").replace(signer_key_id="k2")
        store.insert([held, elsewhere], actor="ingest")
        assert [i.core.id for i in store.items_signed_by("k1")] == sorted([a.core.id, held.core.id])
        assert store.items_signed_by("k1", ingested_after=T0) == [store.get(held.core.id, SOLO)]
        assert store.items_signed_by("k1", ingested_after=clock.now) == []
        assert store.items_signed_by("k9") == []

        # live_items_flagged: live statuses only, by id.
        flagged = [
            make_item(status, claim=f"Flagged while {status}.").replace(flags=flags)
            for status, flags in (
                (Status.ACTIVE, ["low_confidence", "disagreement"]),
                (Status.CONTESTED, ["disagreement"]),
                (Status.DISPUTED, ["disagreement"]),
                (Status.SUPERSEDED, ["disagreement"]),
                (Status.HELD, ["disagreement"]),
            )
        ]
        store.insert(flagged, actor="ingest")
        assert [i.core.id for i in store.live_items_flagged("disagreement")] == sorted(
            i.core.id for i in flagged[:3]
        )
        assert [i.core.id for i in store.live_items_flagged("low_confidence")] == [
            flagged[0].core.id
        ]
        assert store.live_items_flagged("wider_conflict") == []

        # delete_item: no row, no links either way, no merged entries, no votes, no tombstone.
        clock.tick(minutes=1)
        store.delete_item(a.core.id, actor="withdrawal")
        assert store.get(a.core.id, SOLO) is None
        assert store.links_to(a.core.id) == [] and store.links_to(d.core.id) == []
        for kept in (b, c):
            got = store.get(kept.core.id, SOLO)
            assert got is not None and got.links == []
        assert store.merged_entry(cand.core.id) is None
        assert store.merged_entries_by_key("k2") == []
        assert store.list_votes(a.core.id) == []
        assert [i.core.id for i in store.items_signed_by("k1")] == [held.core.id]
        assert all(
            h.item.core.id != a.core.id
            for h in store.search(SearchQuery(text=a.core.claim, k=50), SOLO)
        )
        [vec] = embedder.embed([a.core.claim])
        assert all(
            h.item.core.id != a.core.id for h in store.search(SearchQuery(vector=vec, k=50), SOLO)
        )
        secret = store.get_meta().secret
        for author_key in [*author_keys(a.core.author), None]:
            assert store.has_tombstone(keyed_hash(secret, a.content_hash, author_key)) is None
        assert store.tombstones_since(T0 - timedelta(days=1)) == []
        assert [e.action for e in store.query_audit(item_id=a.core.id)][-1] == "delete_item"
        with pytest.raises(NotFound):
            store.delete_item(a.core.id, actor="withdrawal")
        # A reinserted id starts with no votes, and forget drops votes with the row too.
        store.insert([a], actor="ingest")
        assert store.get(a.core.id, SOLO) is not None and store.list_votes(a.core.id) == []
        store.record_vote(b.core.id, BOB_HUMAN, "wrong", actor="p2")
        store.forget(b.core.id, actor="p1")
        assert store.list_votes(b.core.id) == []

    def test_merged_entries_by_key_and_merged_entry_follow_merge_order(
        self, store: Store, clock: FakeClock
    ) -> None:
        first, second = make_item(), make_item(claim="Retention is 30 days.")
        store.insert([first, second], actor="ingest")

        def merge_copy(target: Item, key: str | None, corroborator: str | None) -> list[str]:
            dup = make_item(author=BOB, claim=target.core.claim)
            return store.merge(
                target.core.id,
                dup.core.id,
                dup.core.sources,
                corroborator,
                author=BOB,
                content_hash=dup.content_hash,
                signer_key_id=key,
                actor="ingest",
            )

        # In one tick, into the later row first: merge order is not row order.
        m_second, c_second = merge_copy(second, "k1", "p2")
        m_first, c_first = merge_copy(first, "k1", "p2")
        [unsigned] = merge_copy(first, None, None)
        [other_key] = merge_copy(first, "k2", None)
        clock.tick(minutes=1)
        m_late, c_late = merge_copy(second, "k1", "p3")
        # Merged sources first, then corroborations, each in the order merge appended them.
        assert store.merged_entries_by_key("k1") == [
            (second.core.id, m_second),
            (first.core.id, m_first),
            (second.core.id, m_late),
            (second.core.id, c_second),
            (first.core.id, c_first),
            (second.core.id, c_late),
        ]
        assert store.merged_entries_by_key("k1", ingested_after=T0) == [
            (second.core.id, m_late),
            (second.core.id, c_late),
        ]
        assert store.merged_entries_by_key("k1", ingested_after=clock.now) == []
        assert store.merged_entries_by_key("k2") == [(first.core.id, other_key)]
        assert unsigned not in {entry for _, entry in store.merged_entries_by_key("k1")}
        store.unmerge(second.core.id, [m_second, c_second], actor="withdrawal")
        assert store.merged_entries_by_key("k1") == [
            (first.core.id, m_first),
            (second.core.id, m_late),
            (first.core.id, c_first),
            (second.core.id, c_late),
        ]

        # A many-source item has one entry per source; merged_entry is its first.
        two = make_item(
            author=BOB,
            claim=first.core.claim,
            sources=[
                Source(type="slack", link="slack://m/1", excerpt="one", captured_at=T0),
                Source(type="slack", link="slack://m/2", excerpt="two", captured_at=T0),
            ],
        )
        entries = store.merge(
            first.core.id,
            two.core.id,
            two.core.sources,
            "p2",
            author=BOB,
            content_hash=two.content_hash,
            actor="ingest",
        )
        assert len(entries) == 3
        found = store.merged_entry(two.core.id)
        assert found is not None
        target_id, entry = found
        assert (target_id, entry.entry_id, entry.item_id) == (
            first.core.id,
            entries[0],
            two.core.id,
        )
        assert entry.source == two.core.sources[0] and entry.author == BOB
        assert store.merged_entry(new_item_id()) is None

    # --- person erasure ---------------------------------------------------------------------

    def test_items_of_person_finds_authored_named_and_own_scope_rows(
        self, store: Store, clock: FakeClock
    ) -> None:
        mine = make_item()  # ALICE, team:platform
        queued = make_item(Status.CANDIDATE, claim="A queued claim.")  # ALICE's candidate
        spoken = make_item(claim="Said in standup.", author=UNLINKED)
        namesake = make_item(
            claim="A namesake's.",
            author=Author(person_id="p9", display_name="Alice A.", harvester_id="h9"),
        )
        in_my_scope = make_item(
            claim="In my scope.", scope=Scope(kind="person", id="p1"), author=BOB
        )
        bobs = make_item(claim="Bob's.", author=BOB)
        store.put_candidate(queued)
        store.insert([mine, spoken, namesake, in_my_scope, bobs], actor="t")
        # The names are normalised as claims are; a namesake linked to another person never
        # matches by name.
        found = [i.core.id for i in store.items_of_person("p1", names=["ALICE  a."])]
        assert found == sorted([mine.core.id, queued.core.id, spoken.core.id, in_my_scope.core.id])
        assert [i.core.id for i in store.items_of_person("p1")] == sorted(
            [mine.core.id, queued.core.id, in_my_scope.core.id]
        )
        assert store.items_of_person("nobody") == []
        # Each item as stored, with every link.
        store.link(mine.core.id, LinkType.RELATED, bobs.core.id, actor="t")
        [first] = [i for i in store.items_of_person("p1") if i.core.id == mine.core.id]
        assert first == store.get(mine.core.id, SOLO)
        assert first.links == [Link(type=LinkType.RELATED, to_id=bobs.core.id)]

    def test_items_of_person_has_no_cap(self, store: Store) -> None:
        # More than SearchQuery's default k of 10.
        items = [make_item(claim=f"Alice's claim number {n}.") for n in range(12)]
        store.insert(items, actor="t")
        assert [i.core.id for i in store.items_of_person("p1")] == sorted(i.core.id for i in items)

    def test_merged_sources_and_corroborations_of_person(
        self, store: Store, clock: FakeClock
    ) -> None:
        first, second = _bobs(), _bobs(claim="Retention is 30 days.")
        store.insert([first, second], actor="t")

        def merge(target: Item, author: Author, corroborator: str | None) -> list[str]:
            dup = make_item(author=author, claim=target.core.claim)
            return store.merge(
                target.core.id,
                dup.core.id,
                dup.core.sources,
                corroborator,
                author=author,
                content_hash=dup.content_hash,
                actor="t",
            )

        carol = Author(person_id="p3", display_name="Carol", harvester_id="h3")
        alices_first, alice_corroborates_first = merge(first, ALICE, "p1")
        alices_second, alice_corroborates_second = merge(second, ALICE, "p1")
        merge(second, carol, "p3")
        [unlinked] = merge(first, UNLINKED, None)  # merged last, into the first target

        def entry(target: Item, entry_id: str) -> tuple[str, MergedSource]:
            got = store.get(target.core.id, SOLO)
            assert got is not None
            [found] = [m for m in got.merged_sources if m.entry_id == entry_id]
            return target.core.id, found

        assert store.merged_sources_of_person("p1") == [
            entry(first, alices_first),
            entry(second, alices_second),
        ]
        # The unlinked entry joins by name, in its merge position, not its target's.
        assert store.merged_sources_of_person("p1", names=["Alice A."]) == [
            entry(first, alices_first),
            entry(second, alices_second),
            entry(first, unlinked),
        ]
        assert store.merged_sources_of_person("p9", names=["alice a"]) == [entry(first, unlinked)]
        assert store.merged_sources_of_person("nobody") == []
        assert store.corroborations_of_person("p1") == [
            (first.core.id, alice_corroborates_first),
            (second.core.id, alice_corroborates_second),
        ]
        assert store.corroborations_of_person("nobody") == []

    def test_votes_of_and_delete_vote(self, store: Store, clock: FakeClock) -> None:
        item, other = make_item(), make_item(claim="Retention is 30 days.")
        store.insert([item, other], actor="t")
        bot = Principal(id="bot:TOK", person_id=None, kind="agent")
        votes = {
            principal.id: store.record_vote(item.core.id, principal, "wrong", actor="t")
            for principal in (ALICE_HUMAN, agent_for("p1"), bot, BOB_HUMAN)
        }
        elsewhere = store.record_vote(other.core.id, ALICE_HUMAN, "helpful", actor="t")
        # By principal id, or by the principal's person; by item id, then principal id.
        on_item = [votes["agent:p1"], votes["bot:TOK"], votes["p1"]]
        expected = sorted([*on_item, elsewhere], key=lambda v: (v.item_id, v.principal.id))
        assert store.votes_of(["bot:TOK"], person_id="p1") == expected
        assert store.votes_of(["bot:TOK"]) == [votes["bot:TOK"]]
        assert store.votes_of([], person_id="p2") == [votes["p2"]]
        assert store.votes_of([]) == [] and store.votes_of(["nobody"]) == []

        before = len(store.query_audit())
        assert store.delete_vote(item.core.id, "bot:TOK", actor="t") is True
        assert store.delete_vote(item.core.id, "bot:TOK", actor="t") is False
        assert votes["bot:TOK"] not in store.list_votes(item.core.id)
        assert len(store.list_votes(item.core.id)) == 3
        assert store.list_votes(other.core.id) == [elsewhere]
        events = store.query_audit()[before:]
        assert [(e.actor, e.action, e.item_id, e.related_id) for e in events] == [
            ("t", "delete_vote", item.core.id, None)
        ]

    def test_delete_notices_to_delete_person_and_delete_key(
        self, store: Store, clock: FakeClock
    ) -> None:
        store.put_person(ALICE_PERSON, actor="t")
        store.put_person(BOB_PERSON, actor="t")
        held = _notice("p1", NoticeKind.HELD, new_item_id())
        merged = _notice("p1", NoticeKind.CO_CONTRIBUTOR, None)
        bobs = _notice("p2", NoticeKind.CONTESTED, new_item_id())
        for notice in (held, merged, bobs):
            store.put_notice(notice, actor="t")
        store.dismiss_notice(held.id, dismissed_at=clock.now, actor="p1")
        key = make_key("p1")
        store.put_key(key, actor="p1")
        before = len(store.query_audit())

        assert store.delete_notices_to("p1", actor="t") == 2
        # A delete that removes nothing writes no audit row, so no id reaches the log.
        assert store.delete_notices_to("p1", actor="t") == 0
        assert store.delete_notices_to("nobody", actor="t") == 0
        assert store.list_notices("p1", include_dismissed=True) == []
        assert store.list_notices("p2") == [bobs]

        assert store.delete_person("p1", actor="t") is True
        assert store.delete_person("p1", actor="t") is False
        assert store.get_person("p1") is None and store.list_persons() == [BOB_PERSON]
        assert store.is_erased("p1") and not store.is_erased("p2")
        assert store.delete_person("ghost", actor="t") is False
        assert not store.is_erased("ghost")
        # Nothing else is touched: the key stays until delete_key removes it.
        assert store.get_key(key.key_id) == key

        assert store.delete_key(key.key_id, actor="t") is True
        assert store.delete_key(key.key_id, actor="t") is False
        assert store.get_key(key.key_id) is None and store.list_keys("p1") == []

        events = store.query_audit()[before:]
        assert [(e.actor, e.action, e.item_id, e.related_id) for e in events] == [
            ("t", "delete_notices_to", None, "p1"),
            ("t", "delete_person", None, "p1"),
            ("t", "delete_key", None, key.key_id),
        ]

    def test_query_audit_filters_by_related_id(self, store: Store, clock: FakeClock) -> None:
        a, b = new_item_id(), new_item_id()
        for item_id, related in ((a, "C1:1"), (b, "C1:1"), (a, "C1:2")):
            clock.tick(minutes=1)
            audit(
                store,
                action="slack_answer",
                item_id=item_id,
                actor="t",
                now=clock.now,
                related_id=related,
            )
        rows = store.query_audit()[-3:]
        assert [(e.item_id, e.related_id) for e in rows] == [(a, "C1:1"), (b, "C1:1"), (a, "C1:2")]
        assert store.query_audit(related_id="C1:1") == rows[:2]
        assert store.query_audit(related_id="none") == []
        assert store.query_audit(item_id=a, related_id="C1:2") == [rows[2]]
        assert store.query_audit(item_id=b, related_id="C1:2") == []
        assert store.query_audit(related_id="C1:1", since=rows[1].time) == [rows[1]]

    def test_person_deletes_roll_back_with_their_batch(
        self, store: Store, clock: FakeClock
    ) -> None:
        item = make_item()
        store.insert([item], actor="t")
        store.put_person(ALICE_PERSON, actor="t")
        vote = store.record_vote(item.core.id, ALICE_HUMAN, "wrong", actor="p1")
        notice = _notice("p1", NoticeKind.HELD, item.core.id)
        store.put_notice(notice, actor="t")
        key = make_key("p1")
        store.put_key(key, actor="p1")
        audited = store.query_audit()
        with pytest.raises(RuntimeError), store.batch():
            assert store.delete_vote(item.core.id, "p1", actor="t")
            assert store.delete_notices_to("p1", actor="t") == 1
            assert store.delete_person("p1", actor="t")
            assert store.delete_key(key.key_id, actor="t")
            raise RuntimeError("roll back")
        assert store.list_votes(item.core.id) == [vote]
        assert store.list_notices("p1") == [notice]
        assert store.get_person("p1") == ALICE_PERSON
        assert store.get_key(key.key_id) == key
        assert store.query_audit() == audited
        assert not store.is_erased("p1") and store.erased_person_ids() == []

    @pytest.mark.parametrize("write", ERASED_WRITES)
    def test_a_write_naming_an_erased_person_is_refused(
        self, store: Store, clock: FakeClock, write: str
    ) -> None:  # ruling R10-1
        _erased_setup(store)
        store.delete_person("p1", actor="t")
        assert store.is_erased("p1")
        before = _erased_state(store)
        with pytest.raises(ErasedPerson) as refused:
            _erased_write(store, write, clock)
        # The message is fixed and names no one.
        assert str(refused.value) == "the write names an erased person"
        # The refused call wrote nothing, its audit row neither.
        assert store.query_audit()[-1].action == "delete_person"
        assert _erased_state(store) == before
        # Inside a batch alike.
        with pytest.raises(ErasedPerson), store.batch():
            _erased_write(store, write, clock)
        assert _erased_state(store) == before

    def test_a_write_keeping_an_erased_persons_stored_id_passes(
        self, store: Store, clock: FakeClock
    ) -> None:  # ruling R10-2
        store.put_person(ALICE_PERSON, actor="t")
        message = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p1"],
            notice_id=new_item_id(),
            created_at=T0,
            not_before=T0,
            state=MessageState.SENT,
            sent_at=T0,
            attempts=1,
        )
        store.put_message(message, actor="t")
        assigned = QuestionState(assigned_expert="p1")
        question = _bobs_question(new_item_id(), assigned)
        store.insert([question], actor="t")
        source = SourceState.build(
            name="standup", scope="team:platform", owner="p1", digest="d" * 64
        )
        store.put_source_state(source, actor="t")
        store.delete_person("p1", actor="t")
        clock.tick(minutes=5)

        recalled = message.replace(state=MessageState.RECALL)
        store.put_message(recalled, actor="t")
        assert store.get_message(message.id) == recalled
        escalated = assigned.model_copy(update={"escalations": [clock.now]})
        store.update_question(question.core.id, escalated, actor="t")
        stored = store.get(question.core.id, SOLO)
        assert stored is not None and stored.question_state == escalated
        digested = source.replace(digest="e" * 64)
        store.put_source_state(digested, actor="t")
        assert store.get_source_state("standup") == digested
        # A new message to them is a new write, refused.
        with pytest.raises(ErasedPerson):
            store.put_message(message.replace(id=new_item_id()), actor="t")

    def test_a_re_put_of_a_record_the_erasure_deleted_is_refused(
        self, store: Store, clock: FakeClock
    ) -> None:  # ruling R10-2
        store.put_person(ALICE_PERSON, actor="t")
        key = make_key("p1")
        store.put_key(key, actor="p1")
        with store.batch():  # as forget_person's batch does
            store.delete_key(key.key_id, actor="t")
            store.delete_person("p1", actor="t")
        with pytest.raises(ErasedPerson):
            store.put_key(key, actor="p1")
        assert store.get_key(key.key_id) is None

    def test_put_person_without_recreate_is_refused(
        self, store: Store, clock: FakeClock
    ) -> None:  # ruling R10-2
        store.put_person(ALICE_PERSON, actor="t")
        store.delete_person("p1", actor="t")
        audited = len(store.query_audit())
        with pytest.raises(ErasedPerson):
            store.put_person(ALICE_PERSON, actor="t")
        assert store.get_person("p1") is None and store.is_erased("p1")
        assert len(store.query_audit()) == audited

    def test_put_person_re_creates_an_erased_person(self, store: Store, clock: FakeClock) -> None:
        store.put_person(ALICE_PERSON, actor="t")
        store.delete_person("p1", actor="t")
        store.put_person(ALICE_PERSON, actor="t", recreate=True)
        assert store.get_person("p1") == ALICE_PERSON and not store.is_erased("p1")
        last = store.query_audit()[-1]
        assert (last.actor, last.action, last.item_id, last.related_id) == (
            "t",
            "put_person",
            None,
            None,
        )
        key = make_key("p1")
        store.put_key(key, actor="p1")
        assert store.get_key(key.key_id) == key
        candidate = make_item(Status.CANDIDATE)
        store.put_candidate(candidate)
        assert store.get(candidate.core.id, SOLO) is not None
        assert not store.is_erased("nobody")
        # recreate on an id never erased stores it as a plain put does.
        store.put_person(BOB_PERSON, actor="t", recreate=True)
        assert store.get_person("p2") == BOB_PERSON

    @pytest.mark.parametrize("person_id", ["p" * 65, "two\nlines", "tab\there", "ingest", "server"])
    def test_put_person_refuses_an_id_the_erased_set_cannot_hold(
        self, store: Store, person_id: str
    ) -> None:  # decision 57
        before = len(store.query_audit())
        with pytest.raises(StoreError) as e:
            store.put_person(Person.build(person_id=person_id, display_name="X"), actor="p0")
        assert str(e.value) == BAD_PERSON_ID
        assert store.get_person(person_id) is None
        assert len(store.query_audit()) == before

    def test_the_longest_person_id_is_stored_erased_and_marked(self, store: Store) -> None:
        longest = "p" * ERASED_ID_MAX
        store.put_person(Person.build(person_id=longest, display_name="X"), actor="p0")
        assert store.delete_person(longest, actor="p0") is True
        assert store.erased_person_ids() == [longest]
        assert erasable_ids(store.erased_person_ids()) == [longest]  # so a restore accepts it

    def test_erased_person_ids_lists_the_set_and_mark_erased_restores_it(
        self, store: Store, clock: FakeClock
    ) -> None:
        # On the fresh store, an operator restore marks ids that have no Person record.
        assert store.erased_person_ids() == []
        assert store.mark_erased(["p3", "p1"], actor="t") == 2
        assert store.mark_erased(["p3", "p1"], actor="t") == 0
        assert store.erased_person_ids() == ["p1", "p3"]
        with pytest.raises(ErasedPerson):
            store.put_key(make_key("p1"), actor="t")
        # An id with a Person record is left as it is.
        store.put_person(BOB_PERSON, actor="t")
        assert store.mark_erased(["p2"], actor="t") == 0
        assert not store.is_erased("p2")
        events = [(e.actor, e.action, e.item_id, e.related_id) for e in store.query_audit()]
        assert sorted(e for e in events if e[1] == "mark_erased") == [
            ("t", "mark_erased", None, "p1"),
            ("t", "mark_erased", None, "p3"),
        ]
        # An id that is not one line is refused before any write, naming no id.
        audited = len(store.query_audit())
        refused = r"^mark_erased refuses an id that is not one line$"
        for bad in ("a\nb", "", "x" * 65, "a\u202eb", "p5\x00", " p5"):
            with pytest.raises(StoreError, match=refused):
                store.mark_erased(["p5", bad], actor="t")
        # A bare string is refused, never read as one id per character.
        with pytest.raises(StoreError, match=refused):
            store.mark_erased("p5", actor="t")
        assert store.erased_person_ids() == ["p1", "p3"] and not store.is_erased("p5")
        assert len(store.query_audit()) == audited
        assert store.mark_erased(["x" * 64], actor="t") == 1

        # delete_person adds to the set, and put_person with recreate takes the id out again.
        store.put_person(ALICE_PERSON, actor="t", recreate=True)
        assert store.erased_person_ids() == ["p3", "x" * 64]
        store.delete_person("p1", actor="t")
        assert store.erased_person_ids() == ["p1", "p3", "x" * 64]
        store.put_person(ALICE_PERSON, actor="t", recreate=True)
        assert store.erased_person_ids() == ["p3", "x" * 64]

    # --- team records: audit and batches ------------------------------------------------------

    def test_every_new_mutator_is_audited(self, store: Store, clock: FakeClock) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        i = item.core.id
        key = make_key("p1")
        dispute = make_dispute([i])
        notice = _notice("p1", NoticeKind.HELD, i)
        merged = _notice("p2", NoticeKind.CO_CONTRIBUTOR, None)
        before = len(store.query_audit())
        clock.tick(minutes=1)
        store.put_person(ALICE_PERSON, actor="admin")
        store.put_key(key, actor="p1")
        store.revoke_key(key.key_id, revoked_at=clock.now, actor="p1")
        store.open_dispute(dispute, actor="ingest")
        store.update_dispute(dispute.id, owner="clear", actor="ingest")
        store.close_dispute(dispute.id, closed_at=clock.now, ruling_id=None, actor="p1")
        store.record_vote(i, ALICE_HUMAN, "wrong", actor="p1")
        store.clear_votes(i, actor="p1")
        store.put_notice(notice, actor="ingest")
        store.put_notice(merged, actor="erasure")
        store.dismiss_notice(notice.id, dismissed_at=clock.now, actor="p1")
        store.delete_notices_for(i, actor="withdrawal")
        store.delete_item(i, actor="withdrawal")
        events = store.query_audit()[before:]
        # A key's enrolment and revocation rows name the key, as a token's name the token.
        k = key.key_id
        assert [(e.actor, e.action, e.item_id, e.related_id) for e in events] == [
            ("admin", "put_person", None, None),
            ("p1", "put_key", None, k),
            ("p1", "revoke_key", None, k),
            ("ingest", "open_dispute", None, None),
            ("ingest", "update_dispute", None, None),
            ("p1", "close_dispute", None, None),
            ("p1", "record_vote", i, None),
            ("p1", "clear_votes", i, None),
            ("ingest", "put_notice", i, None),
            ("erasure", "put_notice", None, None),
            ("p1", "dismiss_notice", i, None),
            ("withdrawal", "delete_notices_for", i, None),
            ("withdrawal", "delete_item", i, None),
        ]
        assert all(e.time == clock.now for e in events)

    def test_batch_rollback_undoes_every_team_record_write(
        self, store: Store, clock: FakeClock
    ) -> None:
        item, other = make_item(), make_item(claim="Retention is 30 days.")
        store.insert([item, other], actor="ingest")
        store.link(other.core.id, LinkType.RELATED, item.core.id, actor="ingest")
        store.put_person(ALICE_PERSON, actor="admin")
        key = make_key("p1")
        store.put_key(key, actor="p1")
        dispute = make_dispute([item.core.id])
        store.open_dispute(dispute, actor="ingest")
        vote = store.record_vote(item.core.id, ALICE_HUMAN, "helpful", actor="p1")
        notice = _notice("p1", NoticeKind.HELD, item.core.id)
        store.put_notice(notice, actor="ingest")
        token = make_token()
        store.put_token(token, actor="p1")
        audit = store.query_audit()
        clock.tick(hours=1)
        with pytest.raises(RuntimeError), store.batch():
            store.put_token(make_token(person_id="p2"), actor="p2")
            store.put_token(token.replace(label="renamed"), actor="p1")
            store.revoke_token(token.token_id, revoked_at=clock.now, actor="p1")
            store.put_person(BOB_PERSON, actor="admin")
            store.put_person(ALICE_PERSON.model_copy(update={"admin": True}), actor="admin")
            store.put_key(make_key("p2", key_id="k-bob"), actor="p2")
            store.revoke_key(key.key_id, revoked_at=clock.now, compromised_since=T0, actor="p1")
            store.open_dispute(make_dispute([other.core.id]), actor="ingest")
            store.update_dispute(
                dispute.id, item_ids=[item.core.id, other.core.id], owner="clear", actor="ingest"
            )
            store.close_dispute(dispute.id, closed_at=clock.now, ruling_id=None, actor="p1")
            store.record_vote(item.core.id, ALICE_HUMAN, "wrong", actor="p1")
            store.record_vote(item.core.id, BOB_HUMAN, "wrong", actor="p2")
            store.put_notice(_notice("p2", NoticeKind.CO_CONTRIBUTOR, None), actor="erasure")
            store.dismiss_notice(notice.id, dismissed_at=clock.now, actor="p1")
            store.delete_notices_for(item.core.id, actor="withdrawal")
            store.clear_votes(item.core.id, actor="p1")
            store.delete_item(item.core.id, actor="withdrawal")
            raise RuntimeError("roll back")
        assert store.list_persons() == [ALICE_PERSON]
        assert store.list_keys("p1") == [key] and store.list_keys("p2") == []
        assert store.list_disputes(open_only=False) == [dispute]
        assert store.list_disputes(item_id=other.core.id, open_only=False) == []
        assert store.list_votes(item.core.id) == [vote]
        assert store.list_notices("p1", include_dismissed=True) == [notice]
        assert store.list_notices("p2", include_dismissed=True) == []
        restored = store.get(item.core.id, SOLO)
        assert restored is not None and restored.core == item.core
        assert store.links_to(item.core.id) == [(other.core.id, LinkType.RELATED)]
        hits = store.search(SearchQuery(text=item.core.claim), SOLO)
        assert hits and hits[0].item.core.id == item.core.id
        assert store.list_tokens("p1") == [token] and store.list_tokens("p2") == []
        assert store.query_audit() == audit

    # --- acting for a person, close and counts -------------------------------------------------

    def test_acting_for_stamps_every_audit_row_in_the_block(self, store: Store) -> None:
        item, other = make_item(), make_item(claim="Retention is 30 days.")
        token = make_token()

        def event(action: str, on_behalf_of: str | None = None) -> AuditEvent:
            return AuditEvent(
                time=T0,
                actor="agent:t",
                on_behalf_of=on_behalf_of,
                action=action,
                item_id=item.core.id,
            )

        with store.acting_for("p9"):
            store.insert([item], actor="agent:t")
            store.append_audit(event("x"))
            store.append_audit(event("y", on_behalf_of="p8"))
            store.put_token(token, actor="agent:t")
        assert [(e.action, e.on_behalf_of) for e in store.query_audit(item_id=item.core.id)] == [
            ("insert", "p9"),
            ("x", "p9"),
            ("y", "p8"),
        ]
        assert [
            (e.action, e.on_behalf_of)
            for e in store.query_audit()
            if e.related_id == token.token_id
        ] == [("put_token", "p9")]
        # Outside the block nothing is stamped.
        store.insert([other], actor="t")
        store.link(item.core.id, LinkType.RELATED, other.core.id, actor="t")
        store.append_audit(event("z"))
        # Blocks do not nest, and a refused block leaves the store acting for no one.
        nests = r"^acting_for does not nest$"
        with pytest.raises(StoreError, match=nests), store.acting_for("p9"), store.acting_for("p7"):
            pass  # pragma: no cover - never entered
        # Inside a block for someone, even a block for no one is refused.
        with pytest.raises(StoreError, match=nests), store.acting_for("p9"), store.acting_for(None):
            pass  # pragma: no cover - never entered
        store.revoke_token(token.token_id, revoked_at=T0, actor="t")
        # A block for no one is a no-op.
        with store.acting_for(None):
            store.append_audit(event("w"))
        after = store.query_audit()[-5:]
        assert [(e.action, e.on_behalf_of) for e in after] == [
            ("insert", None),
            ("link:related", None),
            ("z", None),
            ("revoke_token", None),
            ("w", None),
        ]

    def test_close_and_counts_by_status(self, store: Store) -> None:
        assert store.counts_by_status() == {}
        store.insert([make_item()], actor="ingest")
        store.put_candidate(make_item(Status.CANDIDATE))
        assert store.counts_by_status() == {"active": 1, "candidate": 1}
        store.insert([make_item(), make_item(Status.SUPERSEDED)], actor="ingest")
        assert store.counts_by_status() == {"active": 2, "candidate": 1, "superseded": 1}
        # The fixture's store is not used after it is closed.
        store.close()

    def test_counts_by_status_for_a_reader_counts_only_its_scopes(
        self, store: Store
    ) -> None:  # Review Focus 3
        finance = Scope(kind="team", id="finance")
        store.insert(
            [make_item(), make_item(scope=finance), make_item(Status.HELD)], actor="ingest"
        )
        store.put_candidate(make_item(Status.CANDIDATE))
        stale = make_item(Status.CANDIDATE)
        store.put_candidate(stale)
        store.update_state(stale.core.id, status=Status.EXPIRED, actor="review")

        # The positive control: with no reader every row counts, the queue's included.
        assert store.counts_by_status() == {"active": 2, "candidate": 1, "expired": 1, "held": 1}
        # A reader counts only its scopes, and never a candidate or an expired row: those are
        # another person's review queue.
        platform = Reader(person_id="p1", scopes=frozenset({"team:platform"}))
        assert store.counts_by_status(platform) == {"active": 1, "held": 1}
        finance_reader = Reader(person_id="p2", scopes=frozenset({"team:finance"}))
        assert store.counts_by_status(finance_reader) == {"active": 1}
        assert store.counts_by_status(Reader(person_id="x", scopes=frozenset())) == {}
        # An unrestricted reader reads every scope, still without the queue's statuses.
        assert store.counts_by_status(Reader(person_id="solo", scopes=None)) == {
            "active": 2,
            "held": 1,
        }

    # --- portability ---------------------------------------------------------------------------

    def test_snapshot_holds_every_record_in_its_order(self, store: Store, clock: FakeClock) -> None:
        ids = seed_everything(store, clock)
        snap = store.snapshot()

        # Every field but the audit log lists the ids the seed wrote, in the seed's order.
        assert set(ids) == set(StoreSnapshot.model_fields) - {"audit"}
        assert all(ids.values())
        listed = {
            "items": [item.core.id for item in snap.items],
            "merged_order": snap.merged_order,
            "corroboration_order": snap.corroboration_order,
            "votes": [f"{vote.item_id}/{vote.principal.id}" for vote in snap.votes],
            "tombstones": [stone.keyed_hash for stone in snap.tombstones],
            "cursors": [f"{cursor.connector}/{cursor.scope}" for cursor in snap.cursors],
            "persons": [person.person_id for person in snap.persons],
            "keys": [key.key_id for key in snap.keys],
            "tokens": [token.token_id for token in snap.tokens],
            "disputes": [dispute.id for dispute in snap.disputes],
            "notices": [notice.id for notice in snap.notices],
            "source_states": [state.name for state in snap.source_states],
            "messages": [message.id for message in snap.messages],
            "needs_review": [chunk.id for chunk in snap.needs_review],
            "erased": snap.erased,
        }
        assert listed == ids
        assert snap.erased == ["p9"]

        # The merge order is the order of the three merge calls, B's, A's and B's, which no
        # order of the targets' ids and their own lists gives.
        by_claim = {item.core.claim: item.core.id for item in snap.items}
        a, b = by_claim["Deploys are tagged on Monday."], by_claim["Rollbacks need a ticket."]
        target_of = {
            entry.entry_id: (item.core.id, n)
            for item in snap.items
            for n, entry in enumerate(item.merged_sources)
        }
        assert [target_of[entry][0] for entry in snap.merged_order] == [b, a, b]
        assert snap.merged_order != sorted(snap.merged_order, key=lambda e: target_of[e])
        corroborations = {c.entry_id for item in snap.items for c in item.corroborated_by}
        assert len(snap.corroboration_order) == 2
        assert set(snap.corroboration_order) == corroborations

        assert snap.audit == store.query_audit()

        # Every other record as the store's public readers give it, field for field.
        assert snap.persons == store.list_persons()
        assert snap.keys == [store.get_key(key.key_id) for key in snap.keys]
        assert snap.keys == sorted(
            (key for person_id in ("p1", "p2") for key in store.list_keys(person_id)),
            key=lambda k: k.key_id,
        )
        assert snap.tokens == [store.get_token(token.token_id) for token in snap.tokens]
        assert snap.disputes == store.list_disputes(open_only=False)
        recipients = sorted({notice.recipient for notice in snap.notices})
        assert snap.notices == sorted(
            (
                notice
                for recipient in recipients
                for notice in store.list_notices(recipient, include_dismissed=True)
            ),
            key=lambda n: (n.created_at, n.id),
        )
        assert snap.source_states == store.list_source_states()
        assert snap.messages == store.list_messages()
        assert snap.needs_review == store.list_needs_review("standup")
        assert snap.cursors == [store.get_cursor(c.connector, c.scope) for c in snap.cursors]
        assert snap.tombstones == sorted(
            store.tombstones_since(T0), key=lambda t: (t.time, t.keyed_hash)
        )
        assert snap.tombstones == [store.has_tombstone(t.keyed_hash) for t in snap.tombstones]
        assert snap.votes == sorted(
            (vote for item in snap.items for vote in store.list_votes(item.core.id)),
            key=lambda v: (v.item_id, v.principal.id),
        )
        assert snap.erased == store.erased_person_ids()

        # Every item as an unrestricted get gives it: links, merged entries, corroborations
        # and question state included, each held by some item.
        unrestricted = Reader(person_id="store", scopes=None)
        for item in snap.items:
            assert item == store.get(item.core.id, unrestricted)
        assert any(item.links for item in snap.items)
        assert any(item.merged_sources for item in snap.items)
        assert any(item.corroborated_by for item in snap.items)
        assert any(item.question_state is not None for item in snap.items)

        # The KB secret is not in it; a keyed hash under it is, the probe's positive control.
        dump = snap.model_dump_json()
        found = snap.tombstones[0].keyed_hash in dump
        assert found
        leaked = store.get_meta().secret in dump
        assert not leaked

    def test_snapshot_writes_nothing(self, store: Store, clock: FakeClock) -> None:
        seed_everything(store, clock)
        before = len(store.query_audit())
        clock.tick(minutes=1)
        first = store.snapshot()
        assert len(store.query_audit()) == before
        assert store.snapshot() == first

    def test_list_items_is_reader_filtered_and_uncapped(
        self, store: Store, clock: FakeClock
    ) -> None:
        finance = Scope(kind="team", id="finance")
        many = [make_item(claim=f"Platform fact number {n}.") for n in range(1005)]
        store.insert(many, actor="ingest")
        ledger = make_item(claim="The ledger closes monthly.", scope=finance, author=BOB)
        budget = make_item(claim="Budgets are set yearly.", scope=finance, author=BOB)
        held = make_item(Status.HELD, claim="Held platform claim.")
        linker = make_item(claim="Platform deploys follow the ledger.")
        store.insert([ledger, budget, held, linker], actor="ingest")
        store.link(linker.core.id, LinkType.RELATED, ledger.core.id, actor="ingest")

        live = store.list_items(PLATFORM, statuses=LIVE_STATUSES)
        listed = [item.core.id for item in live]
        # The positive control: more than one search's ceiling, so no cap applies.
        assert len(live) > SEARCH_MAX
        assert listed == sorted(item.core.id for item in [*many, linker])
        assert {str(item.core.scope) for item in live} == {"team:platform"}
        assert held.core.id not in listed

        # Each item as get gives it to the reader: the platform reader does not read the
        # finance end of the link, and an unrestricted reader does.
        [seen] = [item for item in live if item.core.id == linker.core.id]
        assert seen.links == []
        everyone = Reader(person_id="x", scopes=None)
        [whole] = [
            item
            for item in store.list_items(everyone, statuses=LIVE_STATUSES)
            if item.core.id == linker.core.id
        ]
        assert whole.links == [Link(type=LinkType.RELATED, to_id=ledger.core.id)]

        assert store.list_items(PLATFORM, statuses=LIVE_STATUSES, scopes=["team:finance"]) == []
        assert store.list_items(PLATFORM, statuses=LIVE_STATUSES, scopes=[]) == []
        assert store.list_items(PLATFORM, statuses=[]) == []
        # The held one is platform's.
        assert store.list_items(FINANCE, statuses={Status.HELD}) == []
        # The positive control of those: finance lists its own, and platform its held one.
        own = store.list_items(FINANCE, statuses=LIVE_STATUSES, scopes=["team:finance"])
        assert [item.core.id for item in own] == sorted([ledger.core.id, budget.core.id])
        held_listed = store.list_items(PLATFORM, statuses={Status.HELD})
        assert [item.core.id for item in held_listed] == [held.core.id]

    def test_list_items_serves_no_review_queue_to_a_restricted_reader(self, store: Store) -> None:
        # Two candidates first, so the unrestricted listing below has something to list.
        first = make_item(Status.CANDIDATE, claim="On-call rotates weekly.")
        second = make_item(
            Status.CANDIDATE, claim="The ledger closes monthly.", scope=Scope.parse("team:finance")
        )
        store.put_candidate(first)
        store.put_candidate(second)

        refused = r"^list_items serves no review queue$"
        for statuses in ({Status.CANDIDATE}, {Status.EXPIRED}, {Status.ACTIVE, Status.CANDIDATE}):
            with pytest.raises(StoreError, match=refused):
                store.list_items(PLATFORM, statuses=statuses)
        listed = store.list_items(SOLO, statuses={Status.CANDIDATE})
        assert [item.core.id for item in listed] == sorted([first.core.id, second.core.id])

    # Each restore test's source is a MemoryStore(embedder, clock=clock) that seed_everything
    # filled, so every adapter is also restored from another adapter's snapshot.

    def test_restore_writes_every_record_as_given(
        self, store: Store, embedder: FakeEmbedder, clock: FakeClock
    ) -> None:
        source, snap = _seeded_source(embedder, clock)
        seeded_until = clock.now
        probe = _secret_probe(store)
        clock.tick(days=30)
        store.restore(snap, actor="op")
        assert_restored(snap, store)
        [row] = store.query_audit()[-1:]
        assert (row.actor, row.on_behalf_of, row.item_id, row.time) == ("op", None, None, clock.now)

        # The managed collections arrived (M1's carry): B's two merged sources and its one
        # corroboration, and its links, exactly as the snapshot holds them.
        unrestricted = Reader(person_id="x", scopes=None)
        a = _by_claim(snap, "Deploys are tagged on Monday.")
        b = _by_claim(snap, "Rollbacks need a ticket.")
        restored_b = store.get(b.core.id, unrestricted)
        assert restored_b is not None
        assert (len(restored_b.merged_sources), len(restored_b.corroborated_by)) == (2, 1)
        assert restored_b.links == [Link(type=LinkType.RELATED, to_id=a.core.id)]
        assert restored_b == b

        # Nothing was re-stamped: every ingested_at and every tombstone time is the seed's,
        # before the tick.
        restored = store.snapshot()
        stamped = [item.ingested_at for item in restored.items if item.ingested_at is not None]
        assert stamped and all(time <= seeded_until for time in stamped)
        assert restored.tombstones
        assert all(stone.time <= seeded_until for stone in restored.tombstones)

        # The merge order arrived: the key's entries list as they do in the source.
        [alice_key] = [key for key in snap.keys if key.person_id == "p1"]
        entries = store.merged_entries_by_key(alice_key.key_id)
        assert entries and entries == source.merged_entries_by_key(alice_key.key_id)

        # The indexes were built.
        hits = store.search(SearchQuery(text=a.core.claim), unrestricted)
        assert hits and hits[0].item.core.id == a.core.id

        # The erased set arrived, and the guard holds for it.
        assert store.is_erased("p9")
        with pytest.raises(ErasedPerson):
            store.put_key(make_key("p9", public_key="Q" * 43), actor="x")
        # The records the erasure kept arrived: E still names p9 as its approver.
        e = store.get(_by_claim(snap, "Staging is rebuilt nightly.").core.id, unrestricted)
        assert e is not None and e.core.approval is not None
        assert e.core.approval.approver == "p9"

        # No secret was given, so the store keeps its own.
        kept = _secret_probe(store) == probe
        assert kept

    def test_restore_takes_the_kb_secret(
        self, store: Store, embedder: FakeEmbedder, clock: FakeClock
    ) -> None:
        source, snap = _seeded_source(embedder, clock)
        restore_under_secret_of(store, snap, source)
        blocked = tombstoned(store, forgotten_claim())
        assert blocked
        same = same_secret(store, source)
        assert same
        # The control, so the probe is not vacuous: the same snapshot restored with no
        # secret holds stones that block nothing.
        control = MemoryStore(embedder, clock=clock)
        control.restore(snap, actor="op")
        assert not tombstoned(control, forgotten_claim())

    def test_restore_keeps_what_kb_init_leaves(
        self, store: Store, embedder: FakeEmbedder, clock: FakeClock
    ) -> None:
        _, snap = _seeded_source(embedder, clock)
        # Both keys are put before the one restore, each writing one audit row.
        own = make_key("solo", public_key="I" * 43)
        store.put_key(own, actor="solo")
        [seeded] = [key for key in snap.keys if key.person_id == "p1"]
        clash = seeded.model_copy(update={"device_label": "another device"})
        store.put_key(clash, actor="solo")
        held = store.query_audit()
        assert [(e.action, e.related_id) for e in held] == [
            ("put_key", own.key_id),
            ("put_key", clash.key_id),
        ]
        store.restore(snap, actor="op")
        assert_restored(snap, store, before=2, extra_keys=[own])
        # The rows the store held come first, and the key under the clashing id is the
        # snapshot's.
        assert store.query_audit()[:2] == held
        assert store.get_key(seeded.key_id) == seeded != clash

    @pytest.mark.parametrize("kind", sorted(_HOLD_ONE))
    def test_restore_refuses_a_store_that_holds_a_record(
        self, store: Store, embedder: FakeEmbedder, clock: FakeClock, kind: str
    ) -> None:
        _, snap = _seeded_source(embedder, clock)
        empty = store.snapshot()
        _HOLD_ONE[kind](store)
        before = store.snapshot()
        # The positive control: the one write made the store hold something beyond what
        # `kb init` leaves (key records and audit rows).
        assert before.model_copy(update={"audit": empty.audit, "keys": empty.keys}) != empty
        with pytest.raises(StoreError, match=r"^restore takes a store that holds nothing yet$"):
            store.restore(snap, actor="op")
        assert store.snapshot() == before

    def test_restore_refuses_a_second_restore(
        self, store: Store, embedder: FakeEmbedder, clock: FakeClock
    ) -> None:  # Review Focus 2
        _, snap = _seeded_source(embedder, clock)
        store.restore(snap, actor="op")
        after = store.snapshot()
        with pytest.raises(StoreError, match=r"^restore takes a store that holds nothing yet$"):
            store.restore(snap, actor="op")
        assert store.snapshot() == after

    def test_restore_is_refused_inside_a_batch(
        self, store: Store, embedder: FakeEmbedder, clock: FakeClock
    ) -> None:
        _, snap = _seeded_source(embedder, clock)
        empty = store.snapshot()
        refused = r"^restore takes a store that holds nothing yet$"
        with pytest.raises(StoreError, match=refused), store.batch():
            store.restore(snap, actor="op")
        assert store.snapshot() == empty

    def test_restore_refuses_a_write_that_lands_while_it_embeds(
        self,
        store: Store,
        embedder: FakeEmbedder,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, snap = _seeded_source(embedder, clock)
        empty = store.snapshot()
        real = embedder.embed
        landed: list[bool] = []

        def embed(texts: Sequence[str]) -> list[list[float]]:
            # Another writer's put lands while the restore embeds, before its transaction.
            if not landed:
                landed.append(True)
                store.put_person(ALICE_PERSON, actor="x")
            return real(texts)

        monkeypatch.setattr(embedder, "embed", embed)
        with pytest.raises(StoreError, match=r"^restore takes a store that holds nothing yet$"):
            store.restore(snap, actor="op")
        assert landed
        after = store.snapshot()
        assert [(e.actor, e.action) for e in after.audit] == [("x", "put_person")]
        assert after == empty.model_copy(update={"persons": [ALICE_PERSON], "audit": after.audit})

    def test_restore_is_all_or_nothing(
        self,
        store: Store,
        embedder: FakeEmbedder,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, snap = _seeded_source(embedder, clock)
        empty = store.snapshot()
        probe = _secret_probe(store)
        first, last = snap.items[0], snap.items[-1]
        twin = last.model_copy(update={"core": last.core.model_copy(update={"id": first.core.id})})
        stray = snap.votes[0].model_copy(update={"item_id": new_item_id()})
        # Each refused by restore_checks, before any write.
        refused = [
            (
                snap.model_copy(update={"items": [*snap.items, twin]}),
                r"^restore refuses two records under one id$",
            ),
            (
                snap.model_copy(update={"votes": [*snap.votes, stray]}),
                r"^restore refuses a vote for an item it does not hold$",
            ),
            (
                snap.model_copy(update={"erased": [*snap.erased, "ingest"]}),
                r"^mark_erased refuses a reserved id$",
            ),
            (
                snap.model_copy(update={"erased": [*snap.erased, "x" * 300]}),
                r"^mark_erased refuses an id that is not one line$",
            ),
        ]
        for bad, message in refused:
            with pytest.raises(StoreError, match=message):
                store.restore(bad, actor="op")
            assert store.snapshot() == empty

        # A secret of 63 hex digits is refused naming no value.
        short = SYNTHETIC_SECRET[:63]
        with pytest.raises(StoreError) as caught:
            _restore_with_secret(store, snap, short)
        text = str(caught.value)
        leaked = short in text
        assert not leaked
        assert text == "restore refuses a KB secret that is not 64 hex digits"
        # So is a valid one with a trailing newline.
        with pytest.raises(StoreError, match=r"^restore refuses a KB secret"):
            store.restore(snap, actor="op", secret=SYNTHETIC_SECRET + "\n")
        assert store.snapshot() == empty

        # A failure inside the write phase, after records were written: the clock is read
        # last, for the restore row.
        def broken(self: FakeClock) -> datetime:
            raise RuntimeError("the clock failed")

        monkeypatch.setattr(FakeClock, "__call__", broken)
        with pytest.raises(RuntimeError, match=r"^the clock failed$"):
            _restore_with_secret(store, snap, SYNTHETIC_SECRET)
        monkeypatch.undo()
        assert store.snapshot() == empty
        kept = _secret_probe(store) == probe
        assert kept

    def test_restore_refuses_two_records_under_one_key(
        self, store: Store, embedder: FakeEmbedder, clock: FakeClock
    ) -> None:
        _, snap = _seeded_source(embedder, clock)
        empty = store.snapshot()
        b = _by_claim(snap, "Rollbacks need a ticket.")
        merged, corroboration = b.merged_sources[0], b.corroborated_by[0]

        def with_b(**update: object) -> StoreSnapshot:
            # The snapshot with B's entries replaced.
            twin = b.model_copy(update=update)
            items = [twin if item.core.id == b.core.id else item for item in snap.items]
            return snap.model_copy(update={"items": items})

        # Each a key a store keeps one record under; restore_checks refuses each alike on
        # every adapter, before any write, rather than keep one or fail on a constraint.
        doubled = {
            "vote": snap.model_copy(update={"votes": [*snap.votes, snap.votes[0]]}),
            "tombstone": snap.model_copy(
                update={"tombstones": [*snap.tombstones, snap.tombstones[0]]}
            ),
            "cursor": snap.model_copy(update={"cursors": [*snap.cursors, snap.cursors[0]]}),
            "source state": snap.model_copy(
                update={"source_states": [*snap.source_states, snap.source_states[0]]}
            ),
            "merged entry": with_b(merged_sources=[*b.merged_sources, merged]),
            "entry of both kinds": with_b(
                corroborated_by=[
                    corroboration.model_copy(update={"entry_id": merged.entry_id}),
                    *b.corroborated_by[1:],
                ]
            ),
            "erased id": snap.model_copy(update={"erased": [*snap.erased, *snap.erased]}),
        }
        for kind, bad in doubled.items():
            with pytest.raises(StoreError, match=r"^restore refuses two records under one id$"):
                store.restore(bad, actor="op")
            assert store.snapshot() == empty, kind
        # The control: the snapshot itself restores.
        store.restore(snap, actor="op")
        assert_restored(snap, store)

    def test_mark_erased_refuses_a_reserved_id(self, store: Store) -> None:
        for person_ids in (["ingest"], ["p9", "server"]):
            with pytest.raises(StoreError, match=r"^mark_erased refuses a reserved id$"):
                store.mark_erased(person_ids, actor="t")
        assert store.erased_person_ids() == []
