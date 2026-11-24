"""`kb worker`: the server's schedule in a second process. Each tick runs the sweeps, harvests
each due team source, with a transport enqueues, recalls and delivers messages, and, when
due, regenerates the plain-file export; one failing source or stage stops nothing. On both
stores.

A candidate ages by the time in its ULID id, which the harvest mints from the wall clock, so
this module's `clock` starts at the wall clock's now (`wall_clock`). Every person, transcript
and message here is synthetic; no connector, model API or transport is called.
"""

from __future__ import annotations

import logging
import os
import re
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from hivewise_connectors.meetings import MeetingsConnector
from hivewise_connectors.slack_channel import SlackChannelConnector
from hivewise_core import sources
from hivewise_core.config import EmailConfig, FallbackConfig, SlackConfig, SourceConfig
from hivewise_core.connectors import Connector
from hivewise_core.errors import ConfigError, ConnectorError, RecipientUnreachable, TransportError
from hivewise_core.ingest_context import source_harvester_id
from hivewise_core.notifier import Rendered, enqueue_review_queues
from hivewise_core.portable.layout import MANIFEST
from hivewise_core.records import MessageKind, MessageState, OutboxMessage, SourceState
from hivewise_core.schema import new_item_id
from hivewise_core.slack import MAX_WAITS, SlackClient
from hivewise_core.sources import build_connectors, opt_out
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.slack import FakeSlack
from hivewise_core.testing.sources import (
    FakeConnector,
    addressed,
    meeting,
    source_config,
    team_roles,
)
from hivewise_core.testing.transport import FakeTransport
from hivewise_harvester.cli import app as cli_app
from hivewise_postgres.testing import fresh_schema, require_dsn
from hivewise_postgres.worker_lock import WorkerLock
from hivewise_server import worker
from hivewise_server.context import ServerContext
from hivewise_server.testing import (
    TEST_ORIGIN,
    FakeSmtp,
    person_bearer,
    seed_source_queue,
    wall_clock,
    with_source,
)
from hivewise_server.transports.chain import ChainTransport
from hivewise_server.transports.email import EmailTransport
from hivewise_server.transports.slack import SlackTransport
from hivewise_server.worker import (
    FallbackSchedule,
    UnconfiguredSlack,
    build_recall_transport,
    build_transport,
    run,
    run_loop,
    tick,
)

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
    assert build_transport(ctx) is None
    assert worker.build_connectors(ctx.config.sources) == {}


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
    # Final review I-2: each source left out, with the reason it is paused for.
    failures: dict[str, str] = {}
    assert build_connectors(configs, failures=failures) == {"standup": built}
    assert failures == {"allhands": "config:ConfigError"}


def test_a_known_connector_that_does_not_build_is_paused_with_its_word(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:  # final review I-2
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    configs = [
        source_config("chat", connector="slack", options={"channel": "C0PLATFORM"}),
        source_config("bad", connector="slack", options={"channel": "general"}),
        source_config("notes", connector="meetings", options={"folder": "relative"}),
        source_config("retro", connector="unknown"),
    ]
    failures: dict[str, str] = {}
    assert worker.build_connectors(configs, failures=failures) == {}
    assert failures == {
        "chat": "config:slack:token_unset",
        "bad": "config:slack:channel",
        "notes": "config:meetings:folder",
    }
    for config in configs:
        with_source(ctx, config)
    report = tick(ctx, connectors={}, transport=None, unbuilt=failures)
    assert report.errors == []
    assert _state(ctx.store, "chat").paused == "config:slack:token_unset"
    assert _state(ctx.store, "bad").paused == "config:slack:channel"
    assert _state(ctx.store, "notes").paused == "config:meetings:folder"
    assert _state(ctx.store, "retro").paused == "config:unknown_connector"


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


# --- M4c: the team connectors and the notifier's transports --------------------------------

VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n<v Priya Shah>Rollbacks need two approvals.</v>\n"


def _meetings_folder(tmp_path: Path) -> Path:
    """A folder of one meeting file, beside (never above) the server's own directory."""
    folder = tmp_path / "meetings"
    folder.mkdir()
    (folder / "a.vtt").write_text(VTT)
    return folder


def _review_queue(store: Store, person_id: str, source: str = "standup") -> OutboxMessage:
    [message] = store.list_messages(
        kind=MessageKind.REVIEW_QUEUE, recipient=person_id, source=source
    )
    return message


def _fake_slack_http(monkeypatch: pytest.MonkeyPatch, fake: FakeSlack) -> list[httpx.Client]:
    """Every `httpx.Client()` made from here on answers as `fake`, and is recorded, so the
    clients `open_slack` builds for the worker can be checked without a socket."""
    real_client = httpx.Client
    made: list[httpx.Client] = []

    def client(*args: Any, **kwargs: Any) -> httpx.Client:
        made.append(real_client(transport=httpx.MockTransport(fake.handler)))
        return made[-1]

    monkeypatch.setattr(httpx, "Client", client)
    return made


def test_build_transport_follows_the_config(
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("HIVEWISE_SMTP_PASSWORD", raising=False)
    ctx.config.slack = SlackConfig()
    ctx.config.notifier.transports = ["slack"]
    with pytest.raises(ConfigError, match="^HIVEWISE_SLACK_BOT_TOKEN is not set$"):
        build_transport(ctx)

    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    transport = build_transport(ctx)
    assert isinstance(transport, ChainTransport)
    assert transport.name == "chain"
    assert [t.name for t in transport.transports] == ["slack"]
    [slack] = transport.transports
    assert isinstance(slack, SlackTransport) and slack.buttons is False
    assert slack.client.waits_left == 0
    worker.close_built({}, transport)

    ctx.config.notifier.email = EmailConfig(
        host="smtp.example.test", sender="kb@example.test", username="kb"
    )
    ctx.config.notifier.transports = ["slack", "email"]
    for unset in (None, ""):
        if unset is None:
            monkeypatch.delenv("HIVEWISE_SMTP_PASSWORD", raising=False)
        else:
            monkeypatch.setenv("HIVEWISE_SMTP_PASSWORD", unset)
        with pytest.raises(ConfigError, match="^HIVEWISE_SMTP_PASSWORD is not set$"):
            build_transport(ctx)

    password = "pw-synthetic-7c1d"
    monkeypatch.setenv("HIVEWISE_SMTP_PASSWORD", password)
    transport = build_transport(ctx)
    assert isinstance(transport, ChainTransport)
    assert [t.name for t in transport.transports] == ["slack", "email"]
    told = password in repr(transport.transports[1])
    assert not told
    worker.close_built({}, transport)

    # The configured order is kept.
    ctx.config.notifier.transports = ["email", "slack"]
    transport = build_transport(ctx)
    assert isinstance(transport, ChainTransport)
    assert [t.name for t in transport.transports] == ["email", "slack"]
    worker.close_built({}, transport)

    ctx.config.notifier.transports = []
    assert build_transport(ctx) is None


def test_the_worker_sends_buttons_only_while_the_app_is_on(
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    ctx.config.notifier.transports = ["slack"]
    for app, buttons in ((True, True), (False, False)):
        ctx.config.slack = SlackConfig(app=app)
        transport = build_transport(ctx)
        assert isinstance(transport, ChainTransport)
        [slack] = transport.transports
        assert isinstance(slack, SlackTransport) and slack.buttons is buttons
        worker.close_built({}, transport)


def test_the_smtp_password_is_read_only_for_a_login(
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a username the password variable is never read, so no message burns its
    attempts on a missing password; with one, a missing password stops the worker first."""
    monkeypatch.delenv("HIVEWISE_SMTP_PASSWORD", raising=False)
    ctx.config.notifier.email = EmailConfig(host="smtp.example.test", sender="kb@example.test")
    ctx.config.notifier.transports = ["email"]
    read: list[str] = []
    real_get = worker.os.environ.get

    def recorded_get(name: str, default: Any = None) -> Any:
        read.append(name)
        return real_get(name, default)

    monkeypatch.setattr(worker.os.environ, "get", recorded_get)
    transport = build_transport(ctx)
    assert isinstance(transport, ChainTransport)
    [email] = transport.transports
    assert isinstance(email, EmailTransport)
    assert "HIVEWISE_SMTP_PASSWORD" not in read

    ctx.config.notifier.email = EmailConfig(
        host="smtp.example.test",
        sender="kb@example.test",
        username="kb",
        password_env="TEAM_SMTP_SECRET",
    )
    with pytest.raises(ConfigError) as info:
        build_transport(ctx)
    assert str(info.value) == "TEAM_SMTP_SECRET is not set"
    assert read[-1] == "TEAM_SMTP_SECRET"


def test_the_email_domain_is_the_public_urls_host_alone(  # ruling C5
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.config.notifier.email = EmailConfig(host="smtp.example.test", sender="kb@example.test")
    ctx.config.notifier.transports = ["email"]
    for public_url, domain in (
        ("http://localhost:8787", "localhost"),
        ("https://ops:pw-synthetic@KB.Example.Test:8443/base/", "kb.example.test"),
        (TEST_ORIGIN, "testserver"),
    ):
        monkeypatch.setattr(ctx.server, "public_url", public_url)
        transport = build_transport(ctx)
        assert isinstance(transport, ChainTransport)
        [email] = transport.transports
        assert isinstance(email, EmailTransport) and email.domain == domain

    for no_host in ("file:///srv/kb", "http://:8787"):
        monkeypatch.setattr(ctx.server, "public_url", no_host)
        with pytest.raises(ConfigError) as info:
            build_transport(ctx)
        assert str(info.value) == "[server] public_url has no host"


def test_a_transport_named_without_its_section_is_a_config_error(
    ctx: ServerContext, seeded: Seeded
) -> None:
    """A config changed after it was loaded is checked again, with the loader's words."""
    ctx.config.slack = SlackConfig()
    ctx.config.notifier.transports = ["slack", "slack"]
    with pytest.raises(ConfigError, match="^a transport is named twice$"):
        build_transport(ctx)
    ctx.config.slack = None
    ctx.config.notifier.transports = ["slack"]
    with pytest.raises(
        ConfigError, match=r"^\[notifier\] transports names slack without \[slack\]$"
    ):
        build_transport(ctx)
    ctx.config.notifier.email = None
    ctx.config.notifier.transports = ["email"]
    with pytest.raises(
        ConfigError, match=r"^\[notifier\] transports names email without \[notifier\.email\]$"
    ):
        build_transport(ctx)


def test_the_worker_builds_the_team_connectors(
    ctx: ServerContext, seeded: Seeded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    configs = [
        source_config(connector="meetings", options={"folder": str(tmp_path)}),
        source_config("chat", connector="slack", options={"channel": "C0PLATFORM"}),
        source_config("retro", connector="unknown"),
        source_config("notes", connector="meetings", options={}),
    ]

    built = worker.build_connectors(configs)
    assert set(built) == {"standup", "chat"}
    assert (built["standup"].name, built["chat"].name) == ("meetings", "slack")
    assert isinstance(built["standup"], MeetingsConnector)
    assert isinstance(built["chat"], SlackChannelConnector)
    worker.close_built(built, None)

    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN")
    monkeypatch.setenv("OTHER", FakeSlack.token)
    other = worker.build_connectors(configs, slack=SlackConfig(bot_token_env="OTHER"))
    assert set(other) == {"standup", "chat"}
    worker.close_built(other, None)
    assert set(worker.build_connectors(configs)) == {"standup"}


def test_the_transport_has_its_own_slack_client_and_never_waits(
    ctx: ServerContext, seeded: Seeded, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Slack connector resets and spends its client's `waits_left` on every run; the
    transport's client is never one of the connectors', so a send on a rate limit never
    sleeps (it is the outbox's retry), however the harvest went."""
    fake = FakeSlack()
    fake.add_user("U1", "Alice Example")
    fake.channels["C0PLATFORM"] = []
    addressed(ctx.store, "p1", slack="U1")
    made = _fake_slack_http(monkeypatch, fake)
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    ctx.config.slack = SlackConfig()
    ctx.config.notifier.transports = ["slack"]
    configs = [
        source_config("chat", connector="slack", options={"channel": "C0PLATFORM"}),
        source_config("chat2", connector="slack", options={"channel": "C0PLATFORM"}),
    ]

    connectors = worker.build_connectors(configs, slack=ctx.config.slack)
    transport = build_transport(ctx)
    assert isinstance(transport, ChainTransport)
    [slack] = transport.transports
    assert isinstance(slack, SlackTransport)
    clients = [c.client for c in connectors.values() if isinstance(c, SlackChannelConnector)]
    assert len(clients) == 2
    assert all(slack.client is not client for client in clients)
    assert len({id(client) for client in [*clients, slack.client]}) == 3
    assert len(made) == 3

    # A harvest run grants its client waits; the transport's client is left with none.
    connectors["chat"].fetch_since(None, now=clock(), limit=1)
    assert clients[0].waits_left == MAX_WAITS
    assert slack.client.waits_left == 0

    fake.fail["conversations.open"] = [httpx.Response(429, headers={"Retry-After": "0"})]
    before = len(fake.calls)
    with pytest.raises(TransportError, match="slack:ratelimited") as info:
        transport.send(["p1"], Rendered(title="t", lines=["x"]), key=new_item_id())
    assert not isinstance(info.value, RecipientUnreachable)
    # One call: never a wait and a second try.
    assert [method for method, _ in fake.calls[before:]] == ["conversations.open"]

    worker.close_built(connectors, transport)
    assert all(client.is_closed for client in made)


def test_run_closes_every_slack_client_it_built(
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connectors' and the transport's clients are closed when the run ends, and the
    connectors' are when building the transport fails."""
    fake = FakeSlack()
    made = _fake_slack_http(monkeypatch, fake)
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    monkeypatch.delenv("HIVEWISE_SMTP_PASSWORD", raising=False)
    ctx.config.worker.enabled = True
    ctx.config.slack = SlackConfig()
    ctx.config.notifier.transports = ["slack"]
    ctx.config.sources.append(
        source_config("chat", connector="slack", options={"channel": "C0PLATFORM"})
    )
    ctx.config.sources.append(
        source_config("bad", connector="slack", options={"channel": "general"})
    )
    handed: list[dict[str, Any]] = []
    monkeypatch.setattr(worker.logging, "basicConfig", lambda **kw: None)
    for name in ("hivewise_server", "hivewise_core"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.getLogger(name).level)
    monkeypatch.setattr(worker.ServerContext, "open", lambda directory: ctx)
    monkeypatch.setattr(worker, "open_worker_lock", lambda config: FakeLock())
    monkeypatch.setattr(worker, "tick", lambda ctx, **kw: handed.append(kw))
    monkeypatch.setattr(ctx, "close", lambda: None)

    run(Path("unused"), once=True)

    [kw] = handed
    assert set(kw["connectors"]) == {"chat"}
    assert kw["unbuilt"] == {"bad": "config:slack:channel"}  # final review I-2
    assert isinstance(kw["transport"], ChainTransport)
    assert kw["recall"] is kw["transport"]  # it holds slack: no second client
    assert len(made) == 2
    assert all(client.is_closed for client in made)

    # The transport cannot be built: the connector's client, built first, is closed too,
    # and the transport's Slack client is never opened.
    ctx.config.notifier.email = EmailConfig(
        host="smtp.example.test", sender="kb@example.test", username="kb"
    )
    ctx.config.notifier.transports = ["slack", "email"]
    with pytest.raises(ConfigError, match="^HIVEWISE_SMTP_PASSWORD is not set$"):
        run(Path("unused"), once=True)
    assert len(handed) == 1
    assert len(made) == 3
    assert all(client.is_closed for client in made)


def test_a_close_that_raises_still_restores_the_handler_and_closes_the_store(
    ctx: ServerContext, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of `run`'s three closing steps runs whatever the one before raised."""
    fake = FakeSlack()
    _fake_slack_http(monkeypatch, fake)
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    ctx.config.worker.enabled = True
    ctx.config.slack = SlackConfig()
    ctx.config.sources.append(
        source_config("chat", connector="slack", options={"channel": "C0PLATFORM"})
    )
    handlers: list[tuple[int, Any]] = []

    def fake_signal(signum: int, handler: Any) -> Any:
        handlers.append((signum, handler))
        return "previous"

    def failing_close(self: SlackClient) -> None:
        raise RuntimeError("close-boom")

    closed: list[str] = []
    monkeypatch.setattr(worker.signal, "signal", fake_signal)
    monkeypatch.setattr(worker.logging, "basicConfig", lambda **kw: None)
    for name in ("hivewise_server", "hivewise_core"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.getLogger(name).level)
    monkeypatch.setattr(worker.ServerContext, "open", lambda directory: ctx)
    monkeypatch.setattr(worker, "open_worker_lock", lambda config: FakeLock())
    monkeypatch.setattr(worker, "tick", lambda ctx, **kw: None)
    monkeypatch.setattr(ctx, "close", lambda: closed.append("close"))
    monkeypatch.setattr(SlackClient, "close", failing_close)

    with pytest.raises(RuntimeError, match="close-boom"):
        run(Path("unused"), once=True)

    assert [handler for _, handler in handlers][1:] == ["previous"]
    assert closed == ["close"]


def test_a_tick_harvests_a_meetings_folder_and_announces_its_queue_in_slack(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, tmp_path: Path
) -> None:
    folder = _meetings_folder(tmp_path)
    with_source(ctx, source_config(connector="meetings", options={"folder": str(folder)}))
    fake = FakeSlack()
    fake.add_user("U1", "Alice Example")
    addressed(ctx.store, "p1", slack="U1")
    _settle_seed(ctx, seeded, clock)

    report = tick(
        ctx,
        connectors=worker.build_connectors(ctx.config.sources),
        transport=ChainTransport([SlackTransport(fake.client(), ctx.store)]),
    )

    assert report.errors == []
    assert [(run.name, run.queued) for run in report.harvested] == [("standup", 1)]
    [candidate] = ctx.store.list_candidates(None, harvester_ids=[source_harvester_id("standup")])
    assert candidate.core.claim == "Rollbacks need two approvals."
    assert candidate.core.author.display_name == "Priya Shah"
    assert candidate.core.author.person_id is None
    assert candidate.core.sources[0].type == "meeting"
    assert re.fullmatch(r"meeting://standup/[0-9a-f]{16}\.vtt", candidate.core.sources[0].link)
    [posted] = fake.posted
    assert posted.params["text"].startswith("Review is waiting for standup")
    to_p1 = _review_queue(ctx.store, "p1")
    assert to_p1.state is MessageState.SENT
    assert to_p1.transport_ref is not None and to_p1.transport_ref.startswith("slack:D")
    to_p3 = _review_queue(ctx.store, "p3")  # the delegate, unlinked
    # Final review I-2: the error keeps its fixed word.
    assert (to_p3.state, to_p3.error) == (
        MessageState.FAILED,
        "RecipientUnreachable:slack:no_address",
    )


def test_a_transport_outage_leaves_the_message_pending_and_the_harvest_running(  # Review Focus 5
    ctx: ServerContext,
    clock: FakeClock,
    seeded: Seeded,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    folder = _meetings_folder(tmp_path)
    with_source(ctx, source_config(connector="meetings", options={"folder": str(folder)}))
    with_source(ctx, source_config("chat", connector="slack", options={"channel": "C0PLATFORM"}))
    fake = FakeSlack()
    fake.add_user("U1", "Alice Example")
    addressed(ctx.store, "p1", slack="U1")
    _settle_seed(ctx, seeded, clock)
    fake.fail["conversations.history"] = [httpx.ConnectError("boom-detail")]
    fake.fail["conversations.open"] = [httpx.ConnectTimeout("boom-detail")]
    connectors: dict[str, Connector] = {
        "standup": MeetingsConnector("standup", str(folder)),
        "chat": SlackChannelConnector(fake.client(), "C0PLATFORM"),
    }
    transport = ChainTransport([SlackTransport(fake.client(), ctx.store)])

    report = tick(ctx, connectors=connectors, transport=transport)

    assert report.errors == []
    runs = {run.name: run for run in report.harvested}
    assert runs["standup"].queued == 1
    failed = "source:ConnectorError:slack:conversations.history:ConnectError"
    assert runs["chat"].stopped == failed  # final review I-2
    chat = _state(ctx.store, "chat")
    assert (chat.paused, chat.failures) == (failed, 1)
    pending = _review_queue(ctx.store, "p1")
    assert (pending.state, pending.attempts, pending.error) == (
        MessageState.PENDING,
        1,
        "TransportError:slack:ConnectTimeout",
    )
    assert pending.not_before > clock()

    clock.tick(minutes=5)
    tick(ctx, connectors=connectors, transport=transport)
    assert _review_queue(ctx.store, "p1").state is MessageState.SENT

    told = fake.token in caplog.text or "boom-detail" in caplog.text
    assert not told


# --- M5a: kept Slack replies are recalled whenever [slack] is configured -------------------

RECALL_WARNING = "slack replies are not recalled until HIVEWISE_SLACK_BOT_TOKEN is set"


def _kept_reply(store: Store, slack: FakeSlack, clock: FakeClock) -> OutboxMessage:
    """A reply the app posted in C0PLATFORM, then recalled: its APP_REPLY row in RECALL,
    as a withdrawal writes it. The post's call is cleared from `slack.calls`."""
    client = slack.client()
    posted = client.call("chat.postMessage", channel="C0PLATFORM", text="Deploys need a ticket.")
    client.close()
    slack.calls.clear()
    message = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.APP_REPLY,
        recipients=["p1"],
        item_id=new_item_id(),
        state=MessageState.RECALL,
        created_at=clock(),
        not_before=clock(),
        transport_ref=f"slack:{posted['channel']}:{posted['ts']}",
    )
    store.put_message(message, actor="t")
    return message


def _email_chain(ctx: ServerContext, smtp: FakeSmtp, clock: FakeClock) -> ChainTransport:
    """The notifier on email alone, over `smtp`, with `[notifier.email]` set to match."""
    email = EmailConfig(host="smtp.example.test", sender="kb@example.test")
    ctx.config.notifier.email = email
    ctx.config.notifier.transports = ["email"]
    transport = EmailTransport(
        email, ctx.store, domain="kb.example.test", connect=smtp.connect, clock=clock
    )
    return ChainTransport([transport])


def _with_slack_config(
    ctx: ServerContext, slack: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`[slack]` configured, its token set, and every client `open_slack` builds answering
    as `slack`."""
    ctx.config.slack = SlackConfig()
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    _fake_slack_http(monkeypatch, slack)


def test_a_kept_reply_is_deleted_with_the_notifier_off(
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = _kept_reply(store, slack, clock)
    _with_slack_config(ctx, slack, monkeypatch)
    assert ctx.config.notifier.transports == []
    assert build_transport(ctx) is None
    recall = build_recall_transport(ctx, None)

    report = tick(ctx, connectors={}, transport=None, recall=recall)

    assert report.errors == []
    assert report.recalled == 1
    recalled = store.get_message(message.id)
    assert recalled is not None and recalled.state is MessageState.DELETED
    [posted] = slack.posted
    assert slack.deleted == [(posted.channel, posted.ts)]
    assert report.enqueued == 0 and report.delivered is None
    worker.close_built({}, recall)


def test_an_email_only_notifier_still_deletes_slack_replies(
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    clock: FakeClock,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recall chain is [email, slack]; a notice still goes out through email alone. Bob,
    linked in Slack with no email, could be reached through the recall chain only: his
    notice is never sent, and nothing is posted."""
    for dispute in seeded.disputes.values():
        store.close_dispute(dispute.id, closed_at=clock(), ruling_id=None, actor="t")
    addressed(store, "p1", slack="U1", email="alice@example.test")
    addressed(store, "p2", slack="U2")
    message = _kept_reply(store, slack, clock)
    _with_slack_config(ctx, slack, monkeypatch)
    smtp = FakeSmtp()
    email_chain = _email_chain(ctx, smtp, clock)
    recall = build_recall_transport(ctx, email_chain)
    assert isinstance(recall, ChainTransport)
    assert [t.name for t in recall.transports] == ["email", "slack"]
    assert recall.transports[0] is email_chain.transports[0]
    built = recall.transports[1]
    assert isinstance(built, SlackTransport) and built.buttons is False

    report = tick(ctx, connectors={}, transport=email_chain, recall=recall)

    assert report.errors == []
    assert report.recalled == 1
    recalled = store.get_message(message.id)
    assert recalled is not None and recalled.state is MessageState.DELETED
    [posted] = slack.posted
    assert slack.deleted == [(posted.channel, posted.ts)]
    assert [method for method, _ in slack.calls] == ["chat.delete"]
    assert report.delivered is not None and len(report.delivered.sent) == 1
    [to_alice] = store.list_messages(notice_id=seeded.notices["p1"].id)
    assert to_alice.state is MessageState.SENT
    assert to_alice.transport_ref is not None and to_alice.transport_ref.startswith("email:")
    assert len(smtp.sent) == 1
    [to_bob] = store.list_messages(notice_id=seeded.notices["p2"].id)
    assert to_bob.state is not MessageState.SENT
    worker.close_built({}, recall)


def test_a_chain_that_holds_slack_is_returned_as_it_is(
    ctx: ServerContext, slack: FakeSlack, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    email_chain = _email_chain(ctx, FakeSmtp(), clock)
    assert build_recall_transport(ctx, None) is None  # no [slack]
    assert build_recall_transport(ctx, email_chain) is email_chain

    _with_slack_config(ctx, slack, monkeypatch)
    ctx.config.notifier.transports = ["email", "slack"]
    transport = build_transport(ctx)
    assert isinstance(transport, ChainTransport)
    assert build_recall_transport(ctx, transport) is transport
    worker.close_built({}, transport)


def test_no_token_means_a_stand_in_and_one_warning(
    ctx: ServerContext,
    slack: FakeSlack,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx.config.slack = SlackConfig()  # the config is set; only the variable is missing
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)

    with caplog.at_level(logging.INFO, logger="hivewise_server.worker"):
        recall = build_recall_transport(ctx, None)

    assert isinstance(recall, ChainTransport)
    [stand_in] = recall.transports
    assert isinstance(stand_in, UnconfiguredSlack) and stand_in.name == "slack"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [RECALL_WARNING]
    with pytest.raises(TransportError, match="^slack:not_configured$") as deleting:
        stand_in.delete("C0PLATFORM:1800000000.000001")
    assert not isinstance(deleting.value, RecipientUnreachable)
    with pytest.raises(RecipientUnreachable, match="^slack:not_configured$"):
        stand_in.send(["p1"], Rendered(title="t", lines=["x"]), key=new_item_id())

    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    _fake_slack_http(monkeypatch, slack)
    recall = build_recall_transport(ctx, None)
    assert isinstance(recall, ChainTransport)
    [built] = recall.transports
    assert isinstance(built, SlackTransport) and built.buttons is False
    worker.close_built({}, recall)


def test_a_missing_token_leaves_a_kept_reply_pending_until_it_is_set(
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = _kept_reply(store, slack, clock)
    ctx.config.slack = SlackConfig()
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    email_chain = _email_chain(ctx, FakeSmtp(), clock)

    recall = build_recall_transport(ctx, email_chain)
    assert isinstance(recall, ChainTransport)
    assert [type(t) for t in recall.transports] == [EmailTransport, UnconfiguredSlack]
    report = tick(ctx, connectors={}, transport=email_chain, recall=recall)

    assert report.errors == []
    assert report.recalled == 0
    pending = store.get_message(message.id)
    assert pending is not None
    assert (pending.state, pending.error) == (
        MessageState.RECALL,
        "TransportError:slack:not_configured",
    )
    assert slack.deleted == [] and slack.calls == []

    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    _fake_slack_http(monkeypatch, slack)
    recall = build_recall_transport(ctx, email_chain)
    report = tick(ctx, connectors={}, transport=email_chain, recall=recall)

    assert report.recalled == 1
    deleted = store.get_message(message.id)
    assert deleted is not None and deleted.state is MessageState.DELETED
    [posted] = slack.posted
    assert slack.deleted == [(posted.channel, posted.ts)]
    worker.close_built({}, recall)


def test_a_recall_that_keeps_failing_is_written_once_not_every_tick(
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Final review I-1: an unchanged `error` writes nothing, so a worker with no bot token
    adds no audit row per tick."""
    message = _kept_reply(store, slack, clock)
    ctx.config.slack = SlackConfig()
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    recall = build_recall_transport(ctx, None)
    before = len(store.query_audit(related_id=message.id))

    for _ in range(2):
        report = tick(ctx, connectors={}, transport=None, recall=recall)
        assert report.errors == [] and report.recalled == 0

    rows = store.query_audit(related_id=message.id)[before:]
    assert [row.action for row in rows] == ["put_message"]
    pending = store.get_message(message.id)
    assert pending is not None
    assert (pending.state, pending.error) == (
        MessageState.RECALL,
        "TransportError:slack:not_configured",
    )
    worker.close_built({}, recall)


def test_run_builds_the_recall_transport_and_closes_its_client(
    ctx: ServerContext, slack: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `[slack]` and the notifier off, `run` hands `tick` a recall transport of its own
    and closes its Slack client when the run ends."""
    made = _fake_slack_http(monkeypatch, slack)
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token)
    ctx.config.worker.enabled = True
    ctx.config.slack = SlackConfig()
    handed: list[dict[str, Any]] = []
    monkeypatch.setattr(worker.logging, "basicConfig", lambda **kw: None)
    for name in ("hivewise_server", "hivewise_core"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.getLogger(name).level)
    monkeypatch.setattr(worker.ServerContext, "open", lambda directory: ctx)
    monkeypatch.setattr(worker, "open_worker_lock", lambda config: FakeLock())
    monkeypatch.setattr(worker, "tick", lambda ctx, **kw: handed.append(kw))
    monkeypatch.setattr(ctx, "close", lambda: None)

    run(Path("unused"), once=True)

    [kw] = handed
    assert kw["transport"] is None
    recall = kw["recall"]
    assert isinstance(recall, ChainTransport)
    [built] = recall.transports
    assert isinstance(built, SlackTransport)
    assert len(made) == 1 and made[0].is_closed


def _with_fallback(ctx: ServerContext, tmp_path: Path, scopes: list[str] | None = None) -> Path:
    """`[fallback]` set to write `plain`, relative to the server's directory (which is
    `tmp_path / "server"`), for `scopes` (platform alone by default); the directory it
    resolves to."""
    ctx.config.fallback = FallbackConfig(dir="plain", scopes=scopes or ["team:platform"])
    assert ctx.directory == tmp_path / "server"
    return tmp_path / "server" / "plain"


def _bytes(root: Path) -> bytes:
    """Every file under `root`, joined."""
    return b"".join(path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file())


def test_a_tick_writes_the_plain_file_export_when_due(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, tmp_path: Path
) -> None:
    out = _with_fallback(ctx, tmp_path)
    schedule = FallbackSchedule()
    rows = len(ctx.store.query_audit())

    report = tick(ctx, connectors={}, transport=None, fallback=schedule)

    assert report.errors == []
    held = _bytes(out)
    found = seeded.items["team:platform"].core.claim.encode() in held
    assert found
    others = [seeded.items[scope].core.claim for scope in ("team:finance", "org:acme")]
    others += [item.core.claim for item in seeded.members["finance"]]
    leaked = any(claim.encode() in held for claim in others)
    assert not leaked
    assert report.fallback_items == 2
    stamp = (out / MANIFEST).stat().st_mtime_ns

    # Not due yet: the stage does not run.
    assert tick(ctx, connectors={}, transport=None, fallback=schedule).fallback_items is None

    clock.tick(minutes=61)
    again = tick(ctx, connectors={}, transport=None, fallback=schedule)
    assert again.errors == []
    assert again.fallback_items == 2
    assert (out / MANIFEST).stat().st_mtime_ns == stamp
    assert len(ctx.store.query_audit()) == rows


def test_a_tick_without_the_section_or_the_schedule_writes_nothing(
    ctx: ServerContext, clock: FakeClock, seeded: Seeded, tmp_path: Path
) -> None:
    assert ctx.config.fallback is None
    report = tick(ctx, connectors={}, transport=None, fallback=FallbackSchedule())
    assert (report.errors, report.fallback_items) == ([], None)

    out = _with_fallback(ctx, tmp_path)
    report = tick(ctx, connectors={}, transport=None, fallback=None)
    assert (report.errors, report.fallback_items) == ([], None)
    assert not os.path.lexists(out)
    assert sorted(entry.name for entry in ctx.directory.iterdir()) == ["kb.toml"]


def test_a_failing_export_stops_no_stage_and_waits_its_interval(
    ctx: ServerContext,
    clock: FakeClock,
    seeded: Seeded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    taken = tmp_path / "taken"
    taken.write_text("not an export\n")
    ctx.config.fallback = FallbackConfig(dir=str(taken), scopes=["team:platform"])
    swept: list[str] = []
    monkeypatch.setattr(ctx, "sweep_questions", lambda: swept.append("swept"))
    schedule = FallbackSchedule()

    with caplog.at_level(logging.WARNING, logger="hivewise_server.worker"):
        report = tick(ctx, connectors={}, transport=None, fallback=schedule)

    assert report.errors == ["fallback:PortableError"]
    assert report.fallback_items is None
    assert swept == ["swept"]
    assert taken.read_text() == "not an export\n"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["worker stage failed: fallback:PortableError"]

    # Not retried within its interval, and the other stages still run.
    again = tick(ctx, connectors={}, transport=None, fallback=schedule)
    assert (again.errors, again.fallback_items) == ([], None)
    assert swept == ["swept", "swept"]

    clock.tick(minutes=61)
    later = tick(ctx, connectors={}, transport=None, fallback=schedule)
    assert later.errors == ["fallback:PortableError"]
    assert swept == ["swept", "swept", "swept"]


def test_run_loop_passes_one_schedule_to_every_tick(
    ctx: ServerContext, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.config.worker.enabled = True
    _with_fallback(ctx, tmp_path)
    handed: list[object] = []
    monkeypatch.setattr(worker, "tick", lambda ctx, **kw: handed.append(kw["fallback"]))

    def sleep(seconds: float) -> None:
        if len(handed) == 2:
            raise KeyboardInterrupt

    run_loop(ctx, connectors={}, transport=None, sleep=sleep)

    first, second = handed
    assert isinstance(first, FallbackSchedule)
    assert second is first


def test_kb_worker_help_names_the_worker_section() -> None:
    # Rich reads an unescaped `[worker]` as markup and drops it from the help.
    result = CliRunner().invoke(cli_app, ["worker", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "Needs [worker] enabled." in " ".join(result.output.split())
