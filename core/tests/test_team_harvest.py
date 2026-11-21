"""The server's harvest loop: a team source's run, its health, backoff and budgets."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest

from hivewise_core.config import SourceConfig
from hivewise_core.connectors import Document, FetchResult
from hivewise_core.errors import ConnectorError, HivewiseError, StoreError
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeCompleter, OfflineCompleter
from hivewise_core.privacy import bounds
from hivewise_core.privacy.pipeline import PipelineConfig
from hivewise_core.schema import Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.sources import (
    SourceRun,
    backoff,
    dismiss_needs_review,
    harvest_source,
    needs_review_for,
    opt_out,
    pause_source,
)
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, FakeClock, make_item
from hivewise_core.testing.sources import (
    MODELS,
    FakeConnector,
    RecordingCompleter,
    graph_of,
    meeting,
    opted_in,
    source_config,
    team_roles,
    team_store,
)

A = meeting(("Carol C.", "The deploy window is Tuesday."), link="meeting://standup/1")
B = meeting(("Priya Shah", "Rollbacks need two approvals."), link="meeting://standup/2")
NOW = T0 + timedelta(days=1)
HOUR = timedelta(minutes=60)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    return team_store(clock)


def harvest(store: Store, config: SourceConfig, connector: FakeConnector, **kw: Any) -> SourceRun:
    roles = kw.pop("roles", None) or team_roles()
    return harvest_source(
        store,
        config,
        connector,
        models=MODELS,
        roles=roles,
        pipeline=PipelineConfig(),
        graph=graph_of(store),
        now=NOW,
        **kw,
    )


def cursor_of(store: Store, name: str = "standup", scope: str = "team:platform") -> str | None:
    state = store.get_cursor(f"source:{name}", scope)
    return None if state is None else state.cursor


class Raising:
    """An extract role whose every call raises an error that is no HivewiseError."""

    model_id = "raising-v1"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        raise RuntimeError("boom-503")


class FirstCallHook:
    """An offline extract role that runs `hook` before its first call, and keeps every prompt."""

    model_id = "hooked-v1"

    def __init__(self, hook: Any) -> None:
        self._hook = hook
        self.calls: list[str] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if not self.calls:
            self._hook()
        self.calls.append(prompt)
        return OfflineCompleter().complete_json(prompt, schema)


def test_a_source_is_harvested_into_its_queue(store: MemoryStore) -> None:
    config = source_config()
    opted_in(store, config)
    connector = FakeConnector([A, B])
    run = harvest(store, config, connector)
    assert (run.documents, run.queued, run.skipped_known, run.needs_review, run.stopped) == (
        2,
        2,
        0,
        0,
        None,
    )
    queued = store.list_candidates(None, harvester_ids=["source:standup"])
    assert len(queued) == 2
    for candidate in queued:
        assert candidate.status is Status.CANDIDATE
        assert str(candidate.core.scope) == "team:platform"
        assert candidate.core.approval is None
        assert candidate.core.sources[0].type == "meeting"
    # Carol is linked through her confirmed speaker name; Priya is not.
    assert {c.core.author.person_id for c in queued} == {"p3", None}
    assert cursor_of(store) == "2"
    state = store.get_source_state("standup")
    assert state is not None
    assert (state.documents, state.candidates, state.failures, state.paused) == (2, 2, 0, None)
    assert state.last_ok == NOW and state.next_run == NOW + HOUR
    assert state.spend["extract"] > 0


def test_a_source_that_is_not_ready_fetches_nothing(store: MemoryStore) -> None:
    connector = FakeConnector([A])
    assert harvest(store, source_config(), connector).stopped == "not_opted_in"
    assert connector.calls == [] and store.get_source_state("standup") is None

    opted_in(store)
    moved = source_config(scope="org:acme")
    assert harvest(store, moved, connector).stopped == "config_changed"
    assert connector.calls == []
    state = store.get_source_state("standup")
    assert state is not None and state.paused == "config_changed"
    assert state.last_run is None  # step 6 did not run
    audited = len(store.query_audit())
    assert harvest(store, moved, connector).stopped == "config_changed"
    assert len(store.query_audit()) == audited  # nothing written

    alice = store.get_person("p1")
    assert alice is not None
    store.put_person(alice.replace(teams=[]), actor="seed")
    assert harvest(store, source_config(), connector).stopped == "owner_cannot_read_scope"
    assert connector.calls == []


def test_a_connector_failure_keeps_its_fixed_word(store: MemoryStore) -> None:  # I-2
    lines: list[str] = []
    for n, (message, reason) in enumerate(
        [
            (
                "slack:conversations.history:not_in_channel",
                "source:ConnectorError:slack:conversations.history:not_in_channel",
            ),
            ("meetings:folder", "source:ConnectorError:meetings:folder"),
            # Outside the fixed vocabulary, the type alone is kept.
            ("meetings: cannot read /srv/notes/Priya.md", "source:ConnectorError"),
            ("slack:" + "x" * 200, "source:ConnectorError"),
        ]
    ):
        config = source_config(f"s{n}")
        opted_in(store, config)
        run = harvest(
            store, config, FakeConnector([A], fail=ConnectorError(message)), log=lines.append
        )
        assert run.stopped == reason
        state = store.get_source_state(f"s{n}")
        assert state is not None and state.paused == reason
        assert lines[-1] == f"s{n}: stopped, {reason}"
    leaked = any("Priya" in line or "/srv" in line for line in lines)
    assert not leaked


class Counting:
    """A connector serving `documents` once, then nothing, each batch saying it ignored
    `ignored` items and could not read `retrying` files."""

    name = "fake"

    def __init__(self, documents: list[Document], *, ignored: int, retrying: int) -> None:
        self.documents = documents
        self.ignored = ignored
        self.retrying = retrying

    def fetch_since(self, cursor: str | None, *, now: object, limit: int) -> FetchResult:
        served = self.documents if cursor is None else []
        return FetchResult(
            documents=served,
            next_cursor="1" if served or cursor else None,
            ignored=self.ignored if cursor is None else 0,
            retrying=self.retrying,
        )


def test_a_runs_ignored_and_retrying_counts_are_kept(store: MemoryStore) -> None:  # I-2, M-3
    config = source_config()
    opted_in(store, config)
    run = harvest(store, config, Counting([A], ignored=2, retrying=3))
    assert (run.documents, run.ignored, run.retrying) == (1, 2, 3)  # the most one fetch met
    state = store.get_source_state("standup")
    assert state is not None
    assert (state.last_ignored, state.last_retrying) == (2, 3)
    harvest(store, config, Counting([], ignored=0, retrying=0))
    state = store.get_source_state("standup")
    assert state is not None
    assert (state.last_ignored, state.last_retrying) == (0, 0)  # the last run's, not a sum


def test_a_failing_source_is_paused_with_backoff_and_blocks_no_other(store: MemoryStore) -> None:
    standup, allhands = source_config(), source_config("allhands")
    opted_in(store, standup)
    opted_in(store, allhands)
    broken = FakeConnector([A], fail=ConnectorError("503"))
    fine = FakeConnector([B])
    first = harvest(store, standup, broken)
    assert first.stopped == "source:ConnectorError"
    assert harvest(store, allhands, fine).queued == 1
    state = store.get_source_state("standup")
    assert state is not None
    assert state.failures == 1 and state.paused == "source:ConnectorError"
    assert state.last_ok is None and state.next_run == NOW + timedelta(minutes=120)
    assert store.get_cursor("source:standup", "team:platform") is None

    harvest(store, standup, broken)
    state = store.get_source_state("standup")
    assert state is not None
    assert state.failures == 2 and state.next_run == NOW + timedelta(minutes=240)

    broken.fail = KeyError("x")
    assert harvest(store, standup, broken).stopped == "source:KeyError"
    broken.fail = None
    assert harvest(store, standup, broken).stopped is None
    state = store.get_source_state("standup")
    assert state is not None and state.failures == 0 and state.paused is None

    # A cursor that does not move: its one candidate is queued, and no cursor is stored.
    retro = source_config("retro")
    opted_in(store, retro)
    stuck = harvest(store, retro, FakeConnector([A], stuck=True))
    assert stuck.stopped == "source:cursor-did-not-move"
    assert len(store.list_candidates(None, harvester_ids=["source:retro"])) == 1
    assert cursor_of(store, "retro") is None

    memo = source_config("memo")
    opted_in(store, memo)
    member_doc = Document(connector="fake", link="m://1", kind="memory", text="x", captured_at=T0)
    assert harvest(store, memo, FakeConnector([member_doc])).stopped == "source:not_a_team_document"

    # An exception that is no HivewiseError stops this source alone, by its type name.
    weekly = source_config("weekly")
    opted_in(store, weekly)
    lines: list[str] = []
    run = harvest(
        store,
        weekly,
        FakeConnector([A]),
        roles=team_roles(extract=Raising()),
        log=lines.append,
    )
    assert run.stopped == "error:RuntimeError"
    state = store.get_source_state("weekly")
    assert state is not None
    assert state.failures == 1 and state.paused == "error:RuntimeError"
    assert state.next_run == NOW + timedelta(minutes=120)
    assert cursor_of(store, "weekly") is None
    leaked = any("boom" in line for line in lines)
    assert not leaked

    assert backoff(HOUR, 20) == timedelta(hours=24)


def test_a_refetched_document_queues_nothing_twice(store: MemoryStore) -> None:
    opted_in(store)
    connector = FakeConnector([A, B])
    harvest(store, source_config(), connector)
    store.set_cursor("source:standup", "team:platform", "0")  # a restart that lost the cursor
    again = harvest(store, source_config(), connector)
    assert (again.queued, again.skipped_known) == (0, 2)
    assert len(store.list_candidates(None, harvester_ids=["source:standup"])) == 2

    # A claim already live in the scope.
    store.insert([make_item(Status.ACTIVE, claim="Deploys need a ticket.")], actor="seed")
    d = meeting(("Carol C.", "Deploys need a ticket."), link="meeting://standup/3")
    run = harvest(store, source_config(), FakeConnector([A, B, d]))  # the cursor is "2"
    assert (run.queued, run.skipped_known) == (0, 1)


def test_an_opt_out_during_a_run_stops_it_and_is_not_undone(store: MemoryStore) -> None:
    opted_in(store)
    extract = FirstCallHook(
        lambda: opt_out(
            store, "standup", person_id="p1", graph=graph_of(store), now=NOW, actor="p1"
        )
    )
    run = harvest(store, source_config(), FakeConnector([A, B]), roles=team_roles(extract=extract))
    assert run.stopped == "not_opted_in" and run.queued == 0
    assert len(extract.calls) == 1  # B reached no model
    # A's queue batch checked again.
    assert store.list_candidates(None, harvester_ids=["source:standup"]) == []
    state = store.get_source_state("standup")
    assert state is not None
    assert state.opted_in_at is None  # the end-of-run write did not restore it
    assert state.paused == "not_opted_in" and state.failures == 0 and state.last_run == NOW
    assert state.next_run is None  # as opt_out left it
    assert store.get_cursor("source:standup", "team:platform") is None

    # An opt-out the server commits after the last queue batch (during the final, empty
    # fetch): the run ends with no stop, and its end-of-run write keeps next_run as opt_out
    # left it, never scheduling a source no one has opted in.
    opted_in(store)
    connector = _OptOutOnFetch(store, FakeConnector([A, B]), nth=2)
    run = harvest(store, source_config(), connector)
    assert run.stopped is None and run.queued == 2
    state = store.get_source_state("standup")
    assert state is not None and state.opted_in_at is None
    assert state.next_run is None


class _OptOutOnFetch:
    """A connector that commits the owner's opt-out just before its `nth` fetch answers."""

    name = "fake"

    def __init__(self, store: Store, inner: FakeConnector, *, nth: int) -> None:
        self._store = store
        self._inner = inner
        self._nth = nth
        self._calls = 0

    def fetch_since(self, cursor: str | None, *, now: Any, limit: int) -> Any:
        self._calls += 1
        if self._calls == self._nth:
            opt_out(
                self._store,
                "standup",
                person_id="p1",
                graph=graph_of(self._store),
                now=NOW,
                actor="p1",
            )
        return self._inner.fetch_since(cursor, now=now, limit=limit)


class _FailingPut:
    """A store whose `nth` put_candidate raises StoreError, inside its queue batch."""

    def __init__(self, inner: Store, nth: int) -> None:
        self._inner = inner
        self._nth = nth
        self._calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def put_candidate(self, item: Any) -> None:
        self._calls += 1
        if self._calls == self._nth:
            raise StoreError("synthetic outage")
        self._inner.put_candidate(item)


def test_a_queue_failure_mid_batch_resumes_past_the_queued_documents(store: MemoryStore) -> None:
    # Ruling T6-1: a step-4 store: or error: stop at document k > 0 advances past the k
    # documents already queued, so none of them reaches a model again.
    opted_in(store)
    connector = FakeConnector([A, B])
    failing = cast(Store, _FailingPut(store, 2))  # B's candidate fails to queue
    run = harvest(failing, source_config(), connector)
    assert (run.stopped, run.queued) == ("store:StoreError", 1)
    assert cursor_of(store) == "1"
    state = store.get_source_state("standup")
    assert state is not None and state.failures == 1

    connector.calls.clear()
    extract = RecordingCompleter(OfflineCompleter())
    again = harvest(store, source_config(), connector, roles=team_roles(extract=extract))
    assert connector.calls[0] == "1"  # the next run starts at B
    assert (again.queued, again.skipped_known) == (1, 0)
    assert any("two approvals" in p for p in extract.prompts)  # positive control
    resent = any("deploy window" in p for p in extract.prompts)
    assert not resent  # A reached no model again
    assert len(store.list_candidates(None, harvester_ids=["source:standup"])) == 2
    assert cursor_of(store) == "2"


class _OptOutOnPersons:
    """A store that commits the owner's opt-out just before its `nth` list_persons answers."""

    def __init__(self, inner: Store, nth: int) -> None:
        self._inner = inner
        self._nth = nth
        self._calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def list_persons(self) -> Any:
        self._calls += 1
        if self._calls == self._nth:
            opt_out(
                self._inner,
                "standup",
                person_id="p1",
                graph=graph_of(self._inner),
                now=NOW,
                actor="p1",
            )
        return self._inner.list_persons()


def test_an_opt_out_between_documents_reaches_no_further_model_call(store: MemoryStore) -> None:
    opted_in(store)
    # list_persons: the step-1 graph (1), A's pipeline check (2), A's queue batch (3), then
    # B's pipeline check (4), which the opt-out precedes.
    racing = cast(Store, _OptOutOnPersons(store, 4))
    extract = RecordingCompleter(OfflineCompleter())
    run = harvest(racing, source_config(), FakeConnector([A, B]), roles=team_roles(extract=extract))
    assert run.stopped == "not_opted_in" and run.queued == 1
    assert len(extract.prompts) == 1  # B reached no model
    state = store.get_source_state("standup")
    assert state is not None and state.opted_in_at is None and state.failures == 0


def test_a_lost_scope_during_a_run_stops_it(store: MemoryStore) -> None:
    opted_in(store)

    def leave() -> None:
        alice = store.get_person("p1")
        assert alice is not None
        store.put_person(alice.replace(teams=[]), actor="seed")

    extract = FirstCallHook(leave)
    # The `graph` argument is built before the run, with p1 in team:platform.
    run = harvest(store, source_config(), FakeConnector([A, B]), roles=team_roles(extract=extract))
    assert run.stopped == "owner_cannot_read_scope" and run.queued == 0
    assert len(extract.calls) == 1  # B reached no model
    # A's queue batch read membership again.
    assert store.list_candidates(None, harvester_ids=["source:standup"]) == []
    state = store.get_source_state("standup")
    assert state is not None
    assert state.paused == "owner_cannot_read_scope" and state.failures == 0
    assert store.get_cursor("source:standup", "team:platform") is None


class _Racing:
    """A store whose first get_source_state answers, then commits the owner's opt-out."""

    def __init__(self, inner: Store) -> None:
        self._inner = inner
        self._raced = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_source_state(self, name: str) -> Any:
        answer = self._inner.get_source_state(name)
        if not self._raced:
            self._raced = True
            opt_out(
                self._inner,
                "standup",
                person_id="p1",
                graph=graph_of(self._inner),
                now=NOW,
                actor="p1",
            )
        return answer


def test_a_pause_write_never_restores_a_withdrawn_opt_in(store: MemoryStore) -> None:
    opted_in(store)
    racing = cast(Store, _Racing(store))
    run = harvest_source(
        racing,
        source_config(scope="org:acme"),
        FakeConnector([A]),
        models=MODELS,
        roles=team_roles(),
        pipeline=PipelineConfig(),
        graph=graph_of(store),
        now=NOW,
    )
    assert run.stopped == "config_changed"
    state = store.get_source_state("standup")
    assert state is not None
    assert state.opted_in_at is None and state.paused == "config_changed"
    assert pause_source(store, "absent", "x", actor="t") is None
    assert store.get_source_state("absent") is None


def test_a_spent_budget_stops_the_run_without_a_failure(store: MemoryStore) -> None:
    opted_in(store)
    run = harvest(
        store, source_config(), FakeConnector([A, B]), roles=team_roles(limits={"extract": 0})
    )
    assert run.stopped == "budget:extract" and run.documents == 0
    state = store.get_source_state("standup")
    assert state is not None
    assert state.failures == 0 and state.paused == "budget:extract"
    assert state.next_run == NOW + HOUR
    assert store.get_cursor("source:standup", "team:platform") is None


def test_a_model_outage_pauses_the_source_and_keeps_the_batch_for_next_time(
    store: MemoryStore,
) -> None:
    opted_in(store)
    answer = {
        "items": [
            {
                "kind": "fact",
                "claim": "The deploy window is Tuesday.",
                "topics": [],
                "project": None,
                "valid_from": None,
                "confidence": 0.6,
                "excerpt": "The deploy window is Tuesday.",
                "speaker": "S1",
            }
        ]
    }
    extract = FakeCompleter([answer])  # B's call raises HivewiseError: no answers left
    run = harvest(store, source_config(), FakeConnector([A, B]), roles=team_roles(extract=extract))
    assert run.stopped == "model:HivewiseError" and run.queued == 1
    state = store.get_source_state("standup")
    assert state is not None and state.failures == 1
    assert cursor_of(store) == "1"  # R47: past A, which was queued

    again = harvest(store, source_config(), FakeConnector([A, B]))
    assert (again.queued, again.skipped_known) == (1, 0)
    assert cursor_of(store) == "2"


def test_a_budget_stop_mid_batch_resumes_past_the_queued_documents(store: MemoryStore) -> None:
    c = meeting(("Carol C.", "Standups start at nine."), link="meeting://standup/3")
    opted_in(store)
    connector = FakeConnector([A, B, c])
    # A starts within budget and runs to completion; B finds it spent.
    run = harvest(store, source_config(), connector, roles=team_roles(limits={"extract": 1}))
    assert (run.stopped, run.queued) == ("budget:extract", 1)
    assert cursor_of(store) == "1"
    state = store.get_source_state("standup")
    assert state is not None and state.failures == 0

    connector.calls.clear()
    extract = RecordingCompleter(OfflineCompleter())
    again = harvest(store, source_config(), connector, roles=team_roles(extract=extract))
    assert connector.calls[0] == "1"  # the next run starts at B
    assert again.queued == 2 and again.skipped_known == 0
    assert any("two approvals" in p for p in extract.prompts)  # positive control
    resent = any("deploy window" in p for p in extract.prompts)
    assert not resent  # A reached no model again
    assert cursor_of(store) == "3"


def test_an_extraction_failure_goes_to_the_needs_review_bucket(store: MemoryStore) -> None:
    named = meeting(
        ("Carol C.", "The deploy window is Tuesday, Carol C. confirmed."),
        link="meeting://standup/9",
    )
    opted_in(store)

    def failing() -> FakeCompleter:
        return FakeCompleter([{"items": "no"}, {"items": "no"}])

    lines: list[str] = []
    run = harvest(
        store,
        source_config(),
        FakeConnector([named]),
        roles=team_roles(extract=failing()),
        log=lines.append,
    )
    assert (run.needs_review, run.queued, run.stopped) == (1, 0, None)
    state = store.get_source_state("standup")
    assert state is not None and state.needs_review == 1
    assert cursor_of(store) == "1"
    [chunk] = store.list_needs_review("standup")
    assert chunk.link == named.link and chunk.chunk_index == 0 and chunk.created_at == NOW
    assert "deploy window is Tuesday" in chunk.text  # positive control
    assert "[REDACTED:name]" in chunk.text
    leaked = "Carol" in chunk.text
    assert not leaked  # names masked before the bucket
    leaked = any("deploy window" in line for line in lines)
    assert not leaked
    assert any(line.startswith("needs review: ") for line in lines)

    # The same failing document refetched keeps one chunk.
    store.set_cursor("source:standup", "team:platform", "0")
    harvest(store, source_config(), FakeConnector([named]), roles=team_roles(extract=failing()))
    assert len(store.list_needs_review("standup")) == 1

    configs = [source_config()]

    def graph() -> ScopeGraph:
        return graph_of(store)

    assert needs_review_for(store, "p3", configs=configs, graph=graph()) == [chunk]
    assert needs_review_for(store, "p2", configs=configs, graph=graph()) == []

    # The config no longer names the delegate.
    undelegated = [source_config(delegate=None)]
    assert needs_review_for(store, "p3", configs=undelegated, graph=graph()) == []
    assert (
        dismiss_needs_review(
            store, chunk.id, person_id="p3", configs=undelegated, graph=graph(), actor="p3"
        )
        is False
    )
    assert (
        dismiss_needs_review(
            store, chunk.id, person_id="p2", configs=configs, graph=graph(), actor="p2"
        )
        is False
    )
    assert store.list_needs_review("standup") == [chunk]

    # The operator moves the source and names a new delegate; the owner has not opted in again.
    moved = source_config(scope="org:acme", delegate="p2")
    assert needs_review_for(store, "p1", configs=[moved], graph=graph()) == []
    assert needs_review_for(store, "p2", configs=[moved], graph=graph()) == []
    assert (
        dismiss_needs_review(
            store, chunk.id, person_id="p1", configs=[moved], graph=graph(), actor="p1"
        )
        is False
    )
    assert store.list_needs_review("standup") == [chunk]  # still stored, hidden

    # The owner opts in again: the opt-in deletes the old-scope chunk.
    opted_in(store, moved)
    assert store.list_needs_review("standup") == []
    assert needs_review_for(store, "p2", configs=[moved], graph=graph()) == []
    assert needs_review_for(store, "p1", configs=[moved], graph=graph()) == []

    # Positive control: harvested under the new scope, whose cursor is its own.
    harvest(store, moved, FakeConnector([named]), roles=team_roles(extract=failing()))
    [new] = needs_review_for(store, "p2", configs=[moved], graph=graph())
    assert new.scope == "org:acme" and new.id != chunk.id
    assert (
        dismiss_needs_review(
            store, new.id, person_id="p1", configs=[moved], graph=graph(), actor="p1"
        )
        is True
    )
    assert store.list_needs_review("standup") == []


def test_the_fake_connector_reads_its_cursor_as_an_index() -> None:
    connector = FakeConnector([A, B])
    first = connector.fetch_since(None, now=NOW, limit=1)
    assert [d.link for d in first.documents] == [A.link] and first.next_cursor == "1"
    rest = connector.fetch_since("1", now=NOW, limit=5)
    assert [d.link for d in rest.documents] == [B.link] and rest.next_cursor == "2"
    empty = connector.fetch_since("2", now=NOW, limit=5)
    assert empty.documents == [] and empty.next_cursor == "2"
    with pytest.raises(ValueError):
        connector.fetch_since("abc", now=NOW, limit=1)
    connector.fail = HivewiseError("x")
    with pytest.raises(HivewiseError):
        connector.fetch_since(None, now=NOW, limit=1)
    assert connector.calls == [None, "1", "2", "abc", None]


def test_a_document_core_refuses_is_passed_not_stopped(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:  # ruling RF3-1, Review Focus 2
    monkeypatch.setattr(bounds, "MAX_SEGMENTS", 2)
    said = "Rollbacks need two approvals before the release branch is cut."
    big = meeting(
        ("Priya Shah", said), ("Carol C.", said), ("Priya Shah", said), link="meeting://standup/big"
    )
    following = meeting(
        ("Carol C.", "Hotfixes are cut from the release branch, never from main."),
        link="meeting://standup/next",
    )
    connector = FakeConnector([big, following])
    config = source_config()
    opted_in(store, config)
    logged: list[str] = []
    run = harvest(store, config, connector, log=logged.append)
    assert run.stopped is None and run.documents == 1 and run.ignored == 1
    assert cursor_of(store) == "2"
    assert "standup: passed a document, DocumentTooLarge" in logged
    told = any(w in line for line in logged for w in ("Rollbacks", "big", "Priya"))
    assert not told  # ruling RF3-5: the type alone
    named = any(big.link in event.model_dump_json() for event in store.query_audit())
    assert not named

    again = harvest(store, config, connector)
    assert again.documents == 0 and again.ignored == 0
    assert connector.calls[-1] == "2"  # not served again: the cursor is past it


def test_a_connectors_ignored_items_are_counted_in_the_run(store: MemoryStore) -> None:  # RF5-2
    class Ignoring(FakeConnector):
        def fetch_since(self, cursor: str | None, *, now: Any, limit: int) -> FetchResult:
            result = super().fetch_since(cursor, now=now, limit=limit)
            return result.model_copy(update={"ignored": 2 if result.documents else 0})

    config = source_config()
    opted_in(store, config)
    run = harvest(store, config, Ignoring([A, B]))
    assert run.stopped is None and run.documents == 2 and run.ignored == 2
