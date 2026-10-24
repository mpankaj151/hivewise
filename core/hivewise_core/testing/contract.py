"""The adapter contract. Subclass, provide a `store` fixture, and every test runs against it."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from hivewise_core.errors import CandidateError, NotFound
from hivewise_core.models import FakeEmbedder
from hivewise_core.schema import Approval, Status
from hivewise_core.store import InsertOutcome, SearchQuery, Store
from hivewise_core.testing.factories import FINANCE, PLATFORM, SOLO, FakeClock, make_item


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

    # --- get and scope isolation --------------------------------------------------

    def test_get_respects_reader_scopes(self, store: Store) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        assert store.get(item.core.id, PLATFORM) is not None
        assert store.get(item.core.id, FINANCE) is None
        assert store.get(item.core.id, SOLO) is not None

    def test_get_unknown_id_is_none(self, store: Store) -> None:
        assert store.get("01ARZ3NDEKTSV4RRFFQ69G5FAV", SOLO) is None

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
