"""A team source's opt-in, its review rule, and ingest step 1 for its candidates."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest

from hivewise_core import review
from hivewise_core.config import ModelsConfig, RoleConfig, SourceConfig
from hivewise_core.errors import NotAuthorised, NotFound, StoreError
from hivewise_core.ingest import WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import INGEST_READER, KB_ADD_HARVESTER_ID, IngestContext
from hivewise_core.memory_store import MemoryStore
from hivewise_core.owners import OwnersFile, route
from hivewise_core.records import MessageKind, MessageState, NeedsReviewChunk, OutboxMessage
from hivewise_core.schema import Approval, Author, Item, Scope, Source, Status, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.sources import (
    SOURCE_TEXT_ROLES,
    opt_in,
    opt_out,
    source_digest,
    source_ready,
    sources_reviewed_by,
)
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, FakeClock, make_item
from hivewise_core.testing.questions import question_context
from hivewise_core.testing.sources import MODELS, graph_of, opted_in, source_config, team_store

PLATFORM = Scope(kind="team", id="platform")
UNLINKED = Author(person_id=None, display_name="Priya Shah", harvester_id="source:standup")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    return team_store(clock)


def team_item(
    approver: str | None,
    *,
    author: Author = UNLINKED,
    scope: Scope = PLATFORM,
    claim: str = "Deploys happen on Tuesday.",
) -> Item:
    """A team-source candidate of "standup", approved by `approver` (unapproved when None)."""
    approval = None if approver is None else Approval(approver=approver, approved_at=T0)
    return make_item(
        Status.CANDIDATE,
        author=author,
        scope=scope,
        claim=claim,
        approval=approval,
        sources=[Source(type="meeting", link="meeting://standup/1", excerpt="x", captured_at=T0)],
    )


def chunk(source: str = "standup", *, scope: str = "team:platform") -> NeedsReviewChunk:
    return NeedsReviewChunk(
        id=new_item_id(),
        source=source,
        scope=scope,
        link=f"meeting://{source}/1",
        chunk_index=0,
        text='{"speaker": "S1", "text": "synthetic"}',
        error="CompletionInvalid",
        created_at=T0,
    )


def actions(store: Store, action: str) -> list[tuple[str | None, str | None]]:
    """(item_id, related_id) of every audit row of `action`, in order."""
    return [(e.item_id, e.related_id) for e in store.query_audit() if e.action == action]


def context(
    clock: FakeClock,
    store: Store,
    *,
    sources: list[SourceConfig] | None = None,
    models: ModelsConfig = MODELS,
) -> IngestContext:
    return question_context(
        clock,
        graph=graph_of(store),
        sources=[source_config()] if sources is None else sources,
        models=models,
    )


def set_teams(store: Store, person_id: str, teams: list[str]) -> None:
    person = store.get_person(person_id)
    assert person is not None
    store.put_person(person.replace(teams=teams), actor="seed")


def expired(store: Store, item: Item) -> Item:
    store.put_candidate(item)
    store.update_state(item.core.id, status=Status.EXPIRED, actor="sweep")
    return item


# --- the opt-in --------------------------------------------------------------------------------


def test_only_the_owner_opts_a_source_in(store: MemoryStore, clock: FakeClock) -> None:
    config = source_config()
    state = opt_in(
        store, config, models=MODELS, person_id="p1", graph=graph_of(store), now=T0, actor="p1"
    )
    assert state.opted_in_at == T0
    assert (state.scope, state.owner, state.delegate) == ("team:platform", "p1", "p3")
    assert state.digest == source_digest(config, MODELS)
    assert store.get_source_state("standup") == state
    assert actions(store, "source_opted_in") == [(None, "standup")]
    assert source_ready(config, state, models=MODELS, graph=graph_of(store)) is None

    for person_id in ("p3", "p2"):  # the delegate opts nothing in, nor does a stranger
        before = len(actions(store, "refused_opt_in"))
        with pytest.raises(NotAuthorised):
            opt_in(
                store,
                config,
                models=MODELS,
                person_id=person_id,
                graph=graph_of(store),
                now=T0,
                actor=person_id,
            )
        assert len(actions(store, "refused_opt_in")) == before + 1
    assert actions(store, "refused_opt_in") == [(None, "standup"), (None, "standup")]

    with pytest.raises(StoreError, match="the source changed; read it again"):
        opt_in(
            store,
            config,
            models=MODELS,
            person_id="p1",
            graph=graph_of(store),
            now=clock.tick(hours=1),
            actor="p1",
            digest="0" * 64,
        )
    assert store.get_source_state("standup") == state

    # What voids an opt-in, and what does not.
    assert SOURCE_TEXT_ROLES == ("extract", "redact", "screen", "embed", "classify", "answer")
    base = source_digest(source_config(), MODELS)
    assert source_digest(source_config(every_minutes=5), MODELS) == base
    assert source_digest(source_config(delegate=None), MODELS) != base
    assert source_digest(source_config(), ModelsConfig(answer=RoleConfig(model="other"))) != base
    assert source_digest(source_config(scope="org:acme"), MODELS) != base
    assert source_digest(source_config(options={"channel": "C1"}), MODELS) != base
    assert source_digest(source_config(excerpts=False), MODELS) != base

    def url(base_url: str, **role: Any) -> ModelsConfig:
        return ModelsConfig(answer=RoleConfig(base_url=base_url, **role))

    plain = source_digest(source_config(), url("https://llm.example.test/v1"))
    with_secret = source_digest(source_config(), url("https://a:s3cret@llm.example.test/v1"))
    assert with_secret == plain
    query = source_digest(source_config(), url("https://llm.example.test/v1?key=s3cret#frag"))
    assert query == plain
    assert source_digest(source_config(), url("https://llm.example.test/v1", api_key_env="X")) == (
        plain
    )
    assert (
        source_digest(source_config(), url("https://llm.example.test/v1", max_output_tokens=64))
        == plain
    )
    assert source_digest(source_config(), url("https://other.example.test/v1")) != plain
    assert source_digest(source_config(), url("https://llm.example.test/v2")) != plain
    assert source_digest(source_config(), url("https://llm.example.test:8443/v1")) != plain
    assert source_digest(source_config(), url("http://llm.example.test/v1")) != plain
    # A URL urlsplit cannot read hashes a fixed marker, never its text.
    broken = source_digest(source_config(), url("https://[llm.example.test/v1"))
    bad_port = source_digest(source_config(), url("https://llm.example.test:99999/v1"))
    assert broken == bad_port != plain

    # Opting in again after harvest counts were stored keeps them.
    store.put_source_state(state.replace(documents=4, failures=2, paused="error"), actor="worker")
    again = opt_in(
        store,
        config,
        models=MODELS,
        person_id="p1",
        graph=graph_of(store),
        now=clock.tick(hours=2),
        actor="p1",
        digest=source_digest(config, MODELS),
    )
    assert (again.documents, again.failures, again.paused) == (4, 0, None)
    assert again.opted_in_at == clock.now


def test_the_owner_must_read_the_scope_to_opt_in(store: MemoryStore, clock: FakeClock) -> None:
    set_teams(store, "p1", [])
    with pytest.raises(NotAuthorised):
        opted_in(store)
    assert store.get_source_state("standup") is None
    assert actions(store, "refused_opt_in") == [(None, "standup")]


def test_a_config_change_or_a_lost_scope_makes_a_source_unready(
    store: MemoryStore, clock: FakeClock
) -> None:
    graph = graph_of(store)
    assert source_ready(source_config(), None, models=MODELS, graph=graph) == "not_opted_in"
    state = opted_in(store)
    assert source_ready(source_config(), state, models=MODELS, graph=graph) is None
    moved = source_config(scope="org:acme")
    assert source_ready(moved, state, models=MODELS, graph=graph) == "config_changed"
    withdrawn = state.replace(opted_in_at=None)
    assert source_ready(source_config(), withdrawn, models=MODELS, graph=graph) == "not_opted_in"
    configs = [source_config()]
    assert [s.name for s in sources_reviewed_by(store, "p1", configs=configs, graph=graph)] == [
        "standup"
    ]
    assert sources_reviewed_by(store, "p2", configs=configs, graph=graph) == []

    set_teams(store, "p1", [])
    graph = graph_of(store)
    assert (
        source_ready(source_config(), state, models=MODELS, graph=graph)
        == "owner_cannot_read_scope"
    )
    assert sources_reviewed_by(store, "p1", configs=configs, graph=graph) == []
    assert [s.name for s in sources_reviewed_by(store, "p3", configs=configs, graph=graph)] == [
        "standup"
    ]
    # The config no longer names the delegate, or the source: the stored state still names p3
    # and is still opted in, but gives no reviewer.
    no_delegate = [source_config(delegate=None)]
    assert sources_reviewed_by(store, "p3", configs=no_delegate, graph=graph) == []
    assert sources_reviewed_by(store, "p3", configs=[], graph=graph) == []
    # A state opted out gives no reviewer either.
    set_teams(store, "p1", ["platform"])
    opt_out(store, "standup", person_id="p1", graph=graph_of(store), now=T0, actor="p1")
    assert sources_reviewed_by(store, "p3", configs=configs, graph=graph_of(store)) == []


def test_a_model_role_change_voids_the_opt_in(store: MemoryStore, clock: FakeClock) -> None:
    state = opted_in(store)
    graph = graph_of(store)
    assert source_ready(source_config(), state, models=MODELS, graph=graph) is None
    remote = ModelsConfig(
        extract=RoleConfig(
            provider="openai", model="gpt-synthetic", base_url="https://api.example.test/v1"
        )
    )
    assert source_ready(source_config(), state, models=remote, graph=graph) == "config_changed"
    with pytest.raises(StoreError, match="the source changed; read it again"):
        opt_in(
            store,
            source_config(),
            models=remote,
            person_id="p1",
            graph=graph,
            now=T0,
            actor="p1",
            digest=source_digest(source_config(), MODELS),
        )
    fresh = opt_in(
        store,
        source_config(),
        models=remote,
        person_id="p1",
        graph=graph,
        now=T0,
        actor="p1",
        digest=source_digest(source_config(), remote),
    )
    assert source_ready(source_config(), fresh, models=remote, graph=graph) is None
    assert source_ready(source_config(), fresh, models=MODELS, graph=graph) == "config_changed"


def test_a_fresh_opt_in_under_another_scope_drops_the_old_scopes_chunks(
    store: MemoryStore, clock: FakeClock
) -> None:
    opted_in(store)
    old = chunk()
    store.put_needs_review(old, actor="worker")
    opted_in(store)  # the same scope: the chunk stays
    assert store.list_needs_review("standup") == [old]
    assert actions(store, "delete_needs_review") == []

    moved = source_config(scope="org:acme")
    new = chunk(scope="org:acme")
    other = chunk("allhands")
    store.put_needs_review(new, actor="worker")
    store.put_needs_review(other, actor="worker")
    opted_in(store, moved)
    assert [c.id for c in store.list_needs_review("standup")] == [new.id]
    assert store.list_needs_review("allhands") == [other]
    assert actions(store, "delete_needs_review") == [(None, old.id)]


# --- the opt-out -------------------------------------------------------------------------------


def test_opting_out_discards_the_unwritten_queue(store: MemoryStore, clock: FakeClock) -> None:
    opted_in(store)
    first, second = team_item(None), team_item(None, claim="Rollbacks need two approvals.")
    allhands_author = UNLINKED.model_copy(update={"harvester_id": "source:allhands"})
    allhands = team_item(None, author=allhands_author, claim="Payroll runs monthly.")
    approved = team_item(None, claim="Canaries run first.")
    for item in (first, second, allhands, approved):
        store.put_candidate(item)
    store.approve(approved.core.id, "p1")  # an accept that stopped before the write
    stale = expired(store, team_item(None, claim="Hotfixes skip the queue."))
    current, older = chunk(), chunk(scope="org:acme")
    store.put_needs_review(current, actor="worker")
    store.put_needs_review(older, actor="worker")

    with pytest.raises(NotAuthorised):
        opt_out(store, "standup", person_id="p3", graph=graph_of(store), now=T0, actor="p3")
    assert actions(store, "refused_opt_out") == [(None, "standup")]
    with pytest.raises(NotFound):
        opt_out(store, "nope", person_id="p1", graph=graph_of(store), now=T0, actor="p1")
    # Neither refusal changed anything.
    state = store.get_source_state("standup")
    assert state is not None and state.opted_in_at == T0
    assert len(store.list_candidates(None, harvester_ids=["source:standup"])) == 3

    state = opt_out(store, "standup", person_id="p1", graph=graph_of(store), now=T0, actor="p1")
    assert state.opted_in_at is None and state.next_run is None
    assert store.get_source_state("standup") == state
    assert store.list_candidates(None, harvester_ids=["source:standup"]) == []
    assert [c.core.id for c in store.list_candidates(None, harvester_ids=["source:allhands"])] == [
        allhands.core.id
    ]
    for gone in (first, second, approved, stale):
        assert store.get(gone.core.id, INGEST_READER) is None
    assert store.list_needs_review("standup") == []
    assert actions(store, "source_opted_out") == [(None, "standup")]

    # An admin may opt a source out too.
    opted_in(store)
    store.put_candidate(team_item(None, claim="Deploys need a ticket."))
    root = opt_out(store, "standup", person_id="p0", graph=graph_of(store), now=T0, actor="p0")
    assert root.opted_in_at is None
    assert store.list_candidates(None, harvester_ids=["source:standup"]) == []


class _NoSearch:
    """A store whose `search` finds nothing, delegating everything else."""

    def __init__(self, inner: Store) -> None:
        self._inner = inner

    def search(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_opting_out_discards_every_expired_item_of_the_source(
    store: MemoryStore, clock: FakeClock
) -> None:
    opted_in(store)
    allhands_author = UNLINKED.model_copy(update={"harvester_id": "source:allhands"})
    allhands = expired(store, team_item(None, author=allhands_author, claim="Payroll runs."))
    kb_add_author = Author(person_id="p1", display_name="Alice", harvester_id=KB_ADD_HARVESTER_ID)
    added = expired(store, team_item(None, author=kb_add_author, claim="Builds run nightly."))
    five = [expired(store, team_item(None, claim=f"Claim number {n}.")) for n in range(5)]

    wrapped = cast(Store, _NoSearch(store))
    opt_out(wrapped, "standup", person_id="p1", graph=graph_of(store), now=T0, actor="p1")
    for item in five:
        assert store.get(item.core.id, INGEST_READER) is None
    assert store.get(allhands.core.id, INGEST_READER) is not None
    assert store.get(added.core.id, INGEST_READER) is not None


class _NewOwnerMeanwhile:
    """A store whose first `get_source_state` answers the state as stored, then stores it
    with `owner` opted in at `at`: a new owner's opt-in committed after that read."""

    def __init__(self, inner: Store, *, owner: str, at: Any) -> None:
        self._inner = inner
        self._owner = owner
        self._at = at
        self._raced = False

    def get_source_state(self, name: str) -> Any:
        state = self._inner.get_source_state(name)
        if state is not None and not self._raced:
            self._raced = True
            moved = state.replace(owner=self._owner, opted_in_at=self._at)
            self._inner.put_source_state(moved, actor=self._owner)
        return state

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_an_opt_out_that_loses_a_race_with_a_new_owner_is_refused(
    store: MemoryStore, clock: FakeClock
) -> None:
    opted_in(store)
    queued = team_item(None)
    store.put_candidate(queued)
    replaced_at = T0 + timedelta(hours=1)
    wrapped = cast(Store, _NewOwnerMeanwhile(store, owner="p3", at=replaced_at))

    with pytest.raises(NotAuthorised):
        opt_out(
            wrapped,
            "standup",
            person_id="p1",
            graph=graph_of(store),
            now=T0 + timedelta(hours=2),
            actor="p1",
        )

    state = store.get_source_state("standup")
    assert state is not None
    assert state.owner == "p3"
    assert state.opted_in_at == replaced_at
    assert [c.core.id for c in store.list_candidates(None, harvester_ids=["source:standup"])] == [
        queued.core.id
    ]
    last = store.query_audit()[-1]
    assert (last.action, last.related_id) == ("refused_opt_out", "standup")
    assert actions(store, "source_opted_out") == []

    # An admin's opt-out holds whoever owns the source by then.
    wrapped = cast(Store, _NewOwnerMeanwhile(store, owner="p3", at=replaced_at))
    root = opt_out(
        wrapped,
        "standup",
        person_id="p0",
        graph=graph_of(store),
        now=T0 + timedelta(hours=2),
        actor="p0",
    )
    assert root.opted_in_at is None
    assert root.owner == "p3"
    assert actions(store, "source_opted_out") == [(None, "standup")]
    assert store.list_candidates(None, harvester_ids=["source:standup"]) == []


def _message(**fields: Any) -> OutboxMessage:
    """A NOTICE message to p1 created at T0, with `fields` laid over it."""
    base: dict[str, Any] = {
        "id": new_item_id(),
        "kind": MessageKind.NOTICE,
        "recipients": ["p1"],
        "notice_id": new_item_id(),
        "created_at": T0,
        "not_before": T0,
    }
    return OutboxMessage.build(**(base | fields))


def test_opting_out_recalls_the_messages_of_what_it_deletes(  # ruling J-1
    store: MemoryStore, clock: FakeClock
) -> None:
    opted_in(store)
    stale = expired(store, team_item(None, claim="Hotfixes skip the queue."))
    carried = expired(store, team_item(None, claim="Rollbacks need two approvals."))
    queued = team_item(None, claim="Canaries run first.")
    store.put_candidate(queued)
    sent = {"state": MessageState.SENT, "attempts": 1, "sent_at": T0, "transport_ref": "ref-1"}
    by_id = _message(item_id=stale.core.id, **sent)
    by_included = _message(
        kind=MessageKind.REVIEW_QUEUE,
        notice_id=None,
        source="standup",
        included=[carried.core.id],
        **sent,
    )
    queue = _message(
        kind=MessageKind.REVIEW_QUEUE,
        notice_id=None,
        source="standup",
        included=[queued.core.id],
        **sent,
    )
    unrelated = _message(item_id=new_item_id(), **sent)
    never = _message(item_id=stale.core.id)
    for message in (by_id, by_included, queue, unrelated, never):
        store.put_message(message, actor="t")

    opt_out(store, "standup", person_id="p1", graph=graph_of(store), now=T0, actor="p1")

    def state(message: OutboxMessage) -> MessageState:
        got = store.get_message(message.id)
        assert got is not None
        return got.state

    assert state(by_id) is MessageState.RECALL
    assert state(by_included) is MessageState.RECALL
    assert state(queue) is MessageState.RECALL
    assert state(unrelated) is MessageState.SENT
    assert state(never) is MessageState.CANCELLED
    assert actions(store, "message_cancelled") == [(stale.core.id, never.id)]


# --- ingest step 1 -----------------------------------------------------------------------------


def _refused(store: Store, clock: FakeClock, item: Item, reason: str, **context_kw: Any) -> None:
    [result] = ingest(store, [item], actor="p1", context=context(clock, store, **context_kw))
    assert (result.outcome, result.reason) == (WriteOutcome.REJECTED, reason)
    assert actions(store, f"reject_{reason}").count((item.core.id, None)) == 1
    assert store.get(item.core.id, INGEST_READER) is None


def test_step_one_refuses_a_team_source_item_outside_its_opt_in(  # Review Focus 5
    store: MemoryStore, clock: FakeClock
) -> None:
    _refused(store, clock, team_item("p1"), "source_not_opted_in")
    opted_in(store)
    opt_out(store, "standup", person_id="p1", graph=graph_of(store), now=T0, actor="p1")
    _refused(store, clock, team_item("p1"), "source_not_opted_in")

    moved = source_config(scope="org:acme")
    opted_in(store, moved)
    _refused(store, clock, team_item("p1"), "scope_not_configured", sources=[moved])

    opted_in(store)
    _refused(store, clock, team_item("p2"), "approver_not_source_reviewer")
    alone = source_config(delegate=None)
    opted_in(store, alone)
    carol = Author(person_id="p3", display_name="Carol", harvester_id="source:standup")
    # The linked speaker is the author, never the reviewer.
    _refused(
        store, clock, team_item("p3", author=carol), "approver_not_source_reviewer", sources=[alone]
    )

    opted_in(store)
    set_teams(store, "p1", [])
    _refused(store, clock, team_item("p1"), "approver_cannot_read_scope")
    # The delegate still reads the scope, but the owner who opted in no longer does.
    _refused(store, clock, team_item("p3"), "opt_in_not_current")
    set_teams(store, "p1", ["platform"])

    # The stored state still names the delegate; the current config no longer does.
    opted_in(store)
    dropped = source_config(delegate=None)
    _refused(store, clock, team_item("p3"), "opt_in_not_current", sources=[dropped])

    opted_in(store)
    other = ModelsConfig(classify=RoleConfig(model="other"))
    _refused(store, clock, team_item("p1"), "opt_in_not_current", models=other)
    opted_in(store)
    _refused(store, clock, team_item("p1"), "opt_in_not_current", sources=[])

    # Positive controls: the owner and the delegate each write one, unsigned.
    opted_in(store)
    first = team_item("p1")
    [written] = ingest(store, [first], actor="p1", context=context(clock, store))
    assert written.outcome is WriteOutcome.WRITTEN
    stored = store.get(first.core.id, INGEST_READER)
    assert stored is not None and stored.status is Status.ACTIVE
    assert (stored.signature, stored.signer_key_id, stored.trust) == (None, None, 0.7)
    delegated = team_item("p3", claim="Rollbacks need two approvals.")
    [by_delegate] = ingest(store, [delegated], actor="p3", context=context(clock, store))
    assert by_delegate.outcome is WriteOutcome.WRITTEN


def test_a_void_opt_in_sends_nothing_to_classify(store: MemoryStore, clock: FakeClock) -> None:
    opted_in(store)
    kept = team_item("p1")
    ingest(store, [kept], actor="p1", context=context(clock, store))
    other = ModelsConfig(classify=RoleConfig(model="other"))
    late = context(clock, store, models=other)
    item = team_item("p1", claim="Deploys happen on Wednesday.")
    [result] = ingest(store, [item], actor="p1", context=late)
    assert result.reason == "opt_in_not_current"
    assert late.classifier.completer.calls == []  # type: ignore[attr-defined]


def test_an_unlinked_authors_items_merge_and_never_route(
    store: MemoryStore, clock: FakeClock
) -> None:
    opted_in(store)
    first = team_item("p1", claim="The deploy window is Tuesday.")
    [written] = ingest(store, [first], actor="p1", context=context(clock, store))
    assert written.outcome is WriteOutcome.WRITTEN
    sam = Author(person_id=None, display_name="Sam Lee", harvester_id="source:standup")
    second = team_item("p1", author=sam, claim="The deploy window is Tuesday.")
    [merged] = ingest(store, [second], actor="p1", context=context(clock, store))
    assert merged == WriteResult(
        id=second.core.id, outcome=WriteOutcome.MERGED, target_id=first.core.id
    )
    stored = store.get(first.core.id, INGEST_READER)
    assert stored is not None
    assert [entry.author.display_name for entry in stored.merged_sources] == ["Sam Lee"]
    assert stored.corroborated_by == []
    routing = route(
        topics=["deploys"],
        scope="team:platform",
        item_scopes=["team:platform"],
        owners=OwnersFile.empty(),
        graph=graph_of(store),
        store=store,
    )
    # Two readers and no linked author: an unlinked speaker is never the top author.
    assert routing.owner is None


# --- an accept -----------------------------------------------------------------------------------


def test_an_accept_under_a_void_opt_in_keeps_the_candidate(  # Review Focus 5
    store: MemoryStore, clock: FakeClock
) -> None:
    opted_in(store)
    candidate = team_item(None)
    store.put_candidate(candidate)
    # Approved earlier and pending write (an accept that stopped before the write): the
    # consent check runs before the approval branch, so it is held back too.
    pending = team_item(None, claim="Rollbacks need two approvals.")
    store.put_candidate(pending)
    store.approve(pending.core.id, "p1")
    graph: ScopeGraph = graph_of(store)

    def call(models: ModelsConfig) -> review.AcceptReport:
        return review.accept(
            store,
            [candidate.core.id, pending.core.id],
            reviewer="p1",
            approver="p1",
            actor="p1",
            include_flagged=False,
            context=question_context(clock, graph=graph, sources=[source_config()], models=models),
            harvester_ids=["source:standup"],
            reader=graph.reader("p1"),
        )

    report = call(ModelsConfig(classify=RoleConfig(model="other")))
    assert report.not_current == [candidate.core.id, pending.core.id] and report.written == []
    row = store.get(candidate.core.id, INGEST_READER)
    assert row is not None and row.status is Status.CANDIDATE and row.core.approval is None
    held = store.get(pending.core.id, INGEST_READER)
    assert held is not None and held.status is Status.CANDIDATE
    assert held.core.approval is not None and held.core.approval.approver == "p1"
    assert actions(store, "discard_candidate") == []

    opted_in(store)
    report = call(MODELS)
    assert [(r.id, r.outcome) for r in report.written] == [
        (candidate.core.id, WriteOutcome.WRITTEN),
        (pending.core.id, WriteOutcome.WRITTEN),
    ]
    assert report.not_current == []
