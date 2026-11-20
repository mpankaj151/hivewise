"""`kb worker`: the server's schedule in a second process. Each tick runs the sweeps, harvests
each due team source and, with a transport, enqueues, recalls and delivers messages; one
failing source or stage stops nothing. On both stores.

A candidate ages by the time in its ULID id, which the harvest mints from the wall clock, so
this module's `clock` starts at the wall clock's now (`wall_clock`). Every person, transcript
and message here is synthetic; no connector, model API or transport is called.
"""

from __future__ import annotations

import logging
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from hivewise_core import sources
from hivewise_core.config import SourceConfig
from hivewise_core.errors import ConfigError, ConnectorError
from hivewise_core.notifier import enqueue_review_queues
from hivewise_core.records import MessageState, SourceState
from hivewise_core.sources import build_connectors, opt_out
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.sources import FakeConnector, meeting, source_config, team_roles
from hivewise_core.testing.transport import FakeTransport
from hivewise_postgres.testing import fresh_schema, require_dsn
from hivewise_postgres.worker_lock import WorkerLock
from hivewise_server import worker
from hivewise_server.context import ServerContext
from hivewise_server.testing import person_bearer, seed_source_queue, wall_clock, with_source
from hivewise_server.worker import build_transport, run, run_loop, tick

DOC = meeting(("Priya Shah", "Rollbacks need two approvals."), link="meeting://standup/1")
DOC2 = meeting(("Priya Shah", "Deploys need a change ticket."), link="meeting://standup/2")


@pytest.fixture
def clock() -> FakeClock:
    """The wall clock's now, so a harvested candidate is as old as the clock says."""
    return wall_clock()


def _settle_seed(ctx: ServerContext, seeded: Seeded, clock: FakeClock) -> None:
    """Dismiss the seed's notices and close its disputes, so the notify stage has only the
    review queue to announce."""
    for notice in seeded.notices.values():
        ctx.store.dismiss_notice(notice.id, dismissed_at=clock(), actor="t")
    for dispute in seeded.disputes.values():
        ctx.store.close_dispute(dispute.id, closed_at=clock(), ruling_id=None, actor="t")


def _raises(exc: Exception) -> Callable[..., Any]:
    def raising(*args: Any, **kwargs: Any) -> Any:
        raise exc

    return raising


def _state(store: Store, name: str) -> SourceState:
    state = store.get_source_state(name)
    assert state is not None
    return state


def test_a_tick_harvests_due_sources_and_announces_the_queue(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded
) -> None:
    _settle_seed(ctx, seeded, clock)
    with_source(ctx)
    connector = FakeConnector([DOC])
    transport = FakeTransport()

    report = tick(ctx, connectors={"standup": connector}, transport=transport)

    assert report.errors == []
    assert report.harvested[0].queued == 1
    assert report.enqueued == 2
    assert report.delivered is not None and len(report.delivered.sent) == 2
    assert sorted(sent.recipients[0] for sent in transport.sent) == ["p1", "p3"]
    assert {sent.rendered.title for sent in transport.sent} == {"Review is waiting for standup"}

    fetches = len(connector.calls)
    again = tick(ctx, connectors={"standup": connector}, transport=transport)
    assert again.harvested == []  # not due
    assert len(connector.calls) == fetches
    assert len(transport.sent) == 2

    clock.tick(minutes=61)
    later = tick(ctx, connectors={"standup": connector}, transport=transport)
    assert [run.name for run in later.harvested] == ["standup"]
    assert len(connector.calls) > fetches


def test_one_failing_source_or_stage_stops_nothing(  # Review Focus 3
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_source(ctx)
    with_source(ctx, source_config("allhands"))
    connectors = {
        "standup": FakeConnector([DOC], fail=ConnectorError("503")),
        "allhands": FakeConnector([DOC2]),
    }

    report = tick(ctx, connectors=connectors, transport=None)

    assert [run.stopped for run in report.harvested] == ["source:ConnectorError", None]
    assert report.errors == []
    assert _state(ctx.store, "standup").paused == "source:ConnectorError"
    assert _state(ctx.store, "allhands").candidates == 1

    # Both due again: standup's backoff is 120 minutes, allhands' interval 60.
    clock.tick(hours=3)
    original = ctx.sweep_questions
    monkeypatch.setattr(ctx, "sweep_questions", _raises(RuntimeError("boom-503")))
    report = tick(ctx, connectors=connectors, transport=None)
    assert report.errors == ["sweeps:RuntimeError"]
    assert [run.name for run in report.harvested] == ["standup", "allhands"]
    # Restored by hand: monkeypatch.undo() would also undo the conftest's HOME and secret.
    monkeypatch.setattr(ctx, "sweep_questions", original)

    # A transport whose send raises, with the allhands queue waiting.
    failing = FakeTransport()
    failing.failures = [RuntimeError("boom-503")]
    report = tick(ctx, connectors=connectors, transport=failing)
    assert report.errors == ["notify:RuntimeError"]
    leaked = any("boom" in error for error in report.errors)
    assert not leaked  # an error names a type, never a message


def test_a_source_whose_state_write_raises_stops_no_other_source(  # Review Focus 3
    ctx: ServerContext,
    clock: FakeClock,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception escaping `harvest_source` (its end-of-run write, say) is that source's
    alone: the next source still runs, the error names the stage and a type, and it is
    logged once, naming the source."""
    with_source(ctx)
    with_source(ctx, source_config("allhands"))
    real = worker.harvest_source

    def harvest(store: Store, config: SourceConfig, *args: Any, **kwargs: Any) -> Any:
        if config.name == "standup":
            raise RuntimeError("boom-503")
        return real(store, config, *args, **kwargs)

    monkeypatch.setattr(worker, "harvest_source", harvest)
    connectors = {"standup": FakeConnector([DOC]), "allhands": FakeConnector([DOC2])}

    with caplog.at_level(logging.INFO, logger="hivewise_server.worker"):
        report = tick(ctx, connectors=connectors, transport=None)

    leaked = any("boom" in record.getMessage() for record in caplog.records)
    assert not leaked
    assert report.errors == ["harvest:RuntimeError"]
    assert [(run.name, run.queued) for run in report.harvested] == [("allhands", 1)]
    assert [r.getMessage() for r in caplog.records if "failed" in r.getMessage()] == [
        "worker stage failed: harvest:RuntimeError, source standup"
    ]
    assert [r.levelno for r in caplog.records if "failed" in r.getMessage()] == [logging.WARNING]


def test_a_failing_harvest_setup_or_enqueue_stops_no_stage(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The harvest's own setup runs inside its stage's `try`, and the messages an enqueue
    wrote before a later one raised are still counted."""
    with_source(ctx)
    monkeypatch.setattr(worker, "PipelineConfig", _raises(RuntimeError("boom-503")))
    monkeypatch.setattr(worker, "enqueue_review_queues", _raises(RuntimeError("boom-503")))

    report = tick(ctx, connectors={}, transport=FakeTransport())

    assert report.errors == ["harvest:RuntimeError", "notify:RuntimeError"]
    written = ctx.store.list_messages()
    assert written  # the seed's notices were enqueued before the review queues raised
    assert report.enqueued == len(written)


def test_a_source_with_no_opt_in_builds_no_model_client(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither a source with no opt-in nor one whose config changed since its opt-in builds
    a model client on a tick (final review M-3); the changed one is still paused as not
    ready, so `kb status` shows why."""
    with_source(ctx, opt_in=False)
    with_source(ctx, source_config("allhands"))
    opt_out(ctx.store, "allhands", person_id="p1", graph=ctx.graph(), now=clock(), actor="p1")
    with_source(ctx, source_config("retro"))
    ctx.config.sources[-1] = source_config("retro", excerpts=False)
    built: list[object] = []
    monkeypatch.setattr(worker, "build_roles", lambda config: built.append(config))
    connectors = {
        "standup": FakeConnector([DOC]),
        "allhands": FakeConnector([DOC2]),
        "retro": FakeConnector([DOC]),
    }

    report = tick(ctx, connectors=connectors, transport=None)

    assert (report.errors, built) == ([], [])
    assert [(run.name, run.stopped) for run in report.harvested] == [("retro", "config_changed")]
    assert all(connector.calls == [] for connector in connectors.values())
    assert _state(ctx.store, "retro").paused == "config_changed"


def test_one_sources_spend_leaves_the_next_sources_budget_whole(  # Review Focus 3
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_source(ctx)
    with_source(ctx, source_config("allhands"))
    connectors = {"standup": FakeConnector([DOC]), "allhands": FakeConnector([DOC2])}
    # A fresh budget on each call; R40 lets a document that starts within budget finish.
    monkeypatch.setattr(worker, "build_roles", lambda config: team_roles(limits={"extract": 1}))

    report = tick(ctx, connectors=connectors, transport=None)

    # standup's document spends past its limit of 1; under one shared budget allhands would
    # stop "budget:extract" with nothing queued.
    assert [run.queued for run in report.harvested] == [1, 1]
    assert [run.stopped for run in report.harvested] == [None, None]
    assert _state(ctx.store, "standup").spend["extract"] > 0
    assert _state(ctx.store, "allhands").spend["extract"] > 0


def test_a_delegate_the_config_no_longer_names_gets_no_review_queue_message(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded
) -> None:
    _settle_seed(ctx, seeded, clock)
    config = with_source(ctx)
    seed_source_queue(ctx, config, DOC)
    queued = enqueue_review_queues(
        ctx.store, configs=ctx.config.sources, graph=ctx.graph(), now=clock(), actor="t"
    )
    assert sorted(message.recipients[0] for message in queued) == ["p1", "p3"]
    [to_p3] = [message for message in queued if message.recipients == ["p3"]]
    # The operator removes the delegate.
    ctx.config.sources[0] = source_config(delegate=None)
    transport = FakeTransport()

    report = tick(ctx, connectors={}, transport=transport)

    assert report.enqueued == 0
    assert [sent.recipients[0] for sent in transport.sent] == ["p1"]  # positive control
    assert report.delivered is not None and report.delivered.cancelled == [to_p3.id]
    stored = ctx.store.get_message(to_p3.id)
    assert stored is not None and stored.state is MessageState.CANCELLED

    clock.tick(hours=25)
    tick(ctx, connectors={}, transport=transport)
    assert [sent.recipients[0] for sent in transport.sent] == ["p1", "p1"]
    assert [message.id for message in ctx.store.list_messages(recipient="p3")] == [to_p3.id]


def test_a_source_without_a_connector_or_a_transport_is_idle(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded
) -> None:
    with_source(ctx)

    report = tick(ctx, connectors={}, transport=None)

    assert report.harvested == []
    assert _state(ctx.store, "standup").paused == "config:unknown_connector"
    assert ctx.store.list_messages() == []
    assert report.delivered is None
    assert build_transport(ctx.config) is None
    assert build_connectors(ctx.config.sources) == {}


def test_build_connectors_leaves_out_a_source_whose_builder_fails(
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = FakeConnector([DOC])

    def failing(config: SourceConfig) -> FakeConnector:
        raise ConfigError("the channel option is not set")

    monkeypatch.setitem(sources.CONNECTOR_BUILDERS, "fake", lambda config: built)
    monkeypatch.setitem(sources.CONNECTOR_BUILDERS, "broken", failing)
    configs = [
        source_config(),
        source_config("allhands", connector="broken"),
        source_config("retro", connector="unknown"),
    ]

    assert build_connectors(configs) == {"standup": built}


def test_the_unknown_connector_pause_never_restores_a_withdrawn_opt_in(  # Review Focus 5
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_source(ctx)
    inner = ctx.store

    class OptOutAfterFirstRead:
        """The store, whose first `get_source_state` answers as stored and then has the
        owner opt the source out, standing for an opt-out committed during the tick."""

        def __init__(self) -> None:
            self.reads = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(inner, name)

        def get_source_state(self, name: str) -> SourceState | None:
            state = inner.get_source_state(name)
            self.reads += 1
            if self.reads == 1:
                opt_out(
                    inner, "standup", person_id="p1", graph=ctx.graph(), now=clock(), actor="p1"
                )
            return state

    wrapper = OptOutAfterFirstRead()
    monkeypatch.setattr(ctx, "store", wrapper)

    report = tick(ctx, connectors={}, transport=None)

    assert report.errors == []
    assert wrapper.reads >= 1
    state = _state(inner, "standup")
    assert state.opted_in_at is None
    assert state.paused == "config:unknown_connector"


def test_the_worker_owns_the_sweeps_when_it_is_enabled(
    client: TestClient,
    ctx: ServerContext,
    issuer: FakeIssuer,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    expire, sweep = ctx.expire_review_queue, ctx.sweep_questions

    def expire_logged() -> list[str]:
        calls.append("expire_review_queue")
        return expire()

    def sweep_logged() -> None:
        calls.append("sweep_questions")
        sweep()

    monkeypatch.setattr(ctx, "expire_review_queue", expire_logged)
    monkeypatch.setattr(ctx, "sweep_questions", sweep_logged)
    headers = person_bearer(issuer, "p1")

    assert client.get("/v1/status", headers=headers).status_code == 200
    assert calls == ["expire_review_queue", "sweep_questions"]

    ctx.config.worker.enabled = True
    calls.clear()
    assert client.get("/v1/status", headers=headers).status_code == 200
    assert calls == []

    tick(ctx, connectors={}, transport=None)
    assert calls == ["expire_review_queue", "sweep_questions"]


def test_run_loop_refuses_a_disabled_worker_and_stops_after_once(
    ctx: ServerContext,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with pytest.raises(ConfigError, match=r"\[worker\] enabled"):
        run_loop(ctx, connectors={}, transport=None, once=True)

    ctx.config.worker.enabled = True
    slept: list[float] = []
    run_loop(ctx, connectors={}, transport=None, once=True, sleep=slept.append)
    assert slept == []

    # A stage error is logged, by type.
    monkeypatch.setattr(ctx, "sweep_questions", _raises(RuntimeError("boom-503")))
    with caplog.at_level(logging.INFO, logger="hivewise_server.worker"):
        run_loop(ctx, connectors={}, transport=None, once=True, sleep=slept.append)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["worker stage failed: sweeps:RuntimeError"]
    leaked = any("boom" in r.getMessage() for r in caplog.records)
    assert not leaked

    # run configures logging before the loop, raising only Hivewise's loggers.
    order: list[object] = []
    monkeypatch.setattr(worker.logging, "basicConfig", lambda **kw: order.append(kw["level"]))
    for name in ("hivewise_server", "hivewise_core"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    monkeypatch.setattr(worker, "run_loop", lambda ctx, **kw: order.append("run_loop"))
    monkeypatch.setattr(worker.ServerContext, "open", lambda directory: ctx)
    monkeypatch.setattr(worker, "open_worker_lock", lambda config: FakeLock())
    monkeypatch.setattr(ctx, "close", lambda: None)

    run(Path("unused"), once=True)

    assert order == [logging.WARNING, "run_loop"]
    assert logging.getLogger("hivewise_server.worker").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("hivewise_core").getEffectiveLevel() == logging.INFO
    for name in ("httpx", "httpcore", "anthropic", "openai"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING, name
    caplog.clear()
    logging.getLogger("hivewise_server.worker").info("tick ok")
    assert any(
        r.name == "hivewise_server.worker"
        and r.levelno == logging.INFO
        and r.getMessage() == "tick ok"
        for r in caplog.records
    )


def test_run_loop_sleeps_between_ticks_until_interrupted(
    ctx: ServerContext, seeded: Seeded
) -> None:
    ctx.config.worker.enabled = True
    ctx.config.worker.tick_seconds = 7
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            raise KeyboardInterrupt

    run_loop(ctx, connectors={}, transport=None, sleep=sleep)

    assert slept == [7, 7]


class FakeLock:
    """A worker lock answering `acquire` and each `ensure` from the lists given, recording
    every call."""

    def __init__(self, *, acquire: bool = True, ensure: tuple[bool, ...] = ()) -> None:
        self.acquires = acquire
        self.ensures = list(ensure)
        self.calls: list[str] = []

    def acquire(self) -> bool:
        self.calls.append("acquire")
        return self.acquires

    def ensure(self) -> bool:
        self.calls.append("ensure")
        return self.ensures.pop(0) if self.ensures else True

    def release(self) -> None:
        self.calls.append("release")


def test_run_loop_refuses_a_held_lock_and_skips_a_tick_whose_lock_is_lost(
    ctx: ServerContext,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx.config.worker.enabled = True
    ticks: list[int] = []
    monkeypatch.setattr(worker, "tick", lambda ctx, **kw: ticks.append(1))

    held = FakeLock(acquire=False)
    with pytest.raises(ConfigError, match="another kb worker holds the lock"):
        run_loop(ctx, connectors={}, transport=None, once=True, lock=held)
    assert (held.calls, ticks) == (["acquire", "release"], [])

    # The second tick's lock is lost and cannot be taken again: it is skipped, with one
    # warning; the third tick runs.
    flaky = FakeLock(ensure=(True, False, True))
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 3:
            raise KeyboardInterrupt

    with caplog.at_level(logging.INFO, logger="hivewise_server.worker"):
        run_loop(ctx, connectors={}, transport=None, sleep=sleep, lock=flaky)

    assert len(ticks) == 2
    assert flaky.calls == ["acquire", "ensure", "ensure", "ensure", "release"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["worker lock not held: tick skipped"]


def test_sigterm_stops_the_worker_and_releases_the_lock_and_the_store(
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM (`docker stop`) takes Ctrl-C's path: the loop ends, the lock is released, the
    store closed and the previous handler put back. A fake `signal.signal` stands in; no
    signal is sent."""
    ctx.config.worker.enabled = True
    handlers: list[tuple[int, Any]] = []

    def fake_signal(signum: int, handler: Any) -> Any:
        handlers.append((signum, handler))
        return "previous"

    lock = FakeLock()
    events: list[str] = []

    def tick_until_terminated(ctx: ServerContext, **kw: Any) -> None:
        events.append("tick")
        [(signum, handler)] = handlers
        handler(signum, None)  # SIGTERM arrives mid-tick
        events.append("unreachable")

    monkeypatch.setattr(worker.signal, "signal", fake_signal)
    monkeypatch.setattr(worker.logging, "basicConfig", lambda **kw: None)
    for name in ("hivewise_server", "hivewise_core"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.getLogger(name).level)
    monkeypatch.setattr(worker.ServerContext, "open", lambda directory: ctx)
    monkeypatch.setattr(worker, "open_worker_lock", lambda config: lock)
    monkeypatch.setattr(worker, "tick", tick_until_terminated)
    monkeypatch.setattr(ctx, "close", lambda: events.append("close"))

    run(Path("unused"))

    assert events == ["tick", "close"]
    assert lock.calls == ["acquire", "ensure", "release"]
    assert [signum for signum, _ in handlers] == [signal.SIGTERM, signal.SIGTERM]
    assert handlers[1][1] == "previous"


def test_a_second_worker_cannot_start_while_the_first_holds_the_lock(
    ctx: ServerContext, seeded: Seeded
) -> None:
    ctx.config.worker.enabled = True
    with fresh_schema(require_dsn()) as dsn:
        first, second = WorkerLock(dsn), WorkerLock(dsn)
        try:
            assert first.acquire()
            with pytest.raises(ConfigError, match="another kb worker holds the lock"):
                run_loop(ctx, connectors={}, transport=None, once=True, lock=second)
            assert not second.held()
            first.release()
            # The first stopped: the next worker starts, and releases the lock when done.
            run_loop(ctx, connectors={}, transport=None, once=True, lock=second)
            assert not second.held()
            assert first.acquire()
        finally:
            first.release()
            second.release()
