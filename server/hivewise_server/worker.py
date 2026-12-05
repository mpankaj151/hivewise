"""`kb worker`: the server's schedule, in a second process over the same store.

Each tick runs the review queue's expiry sweep and the open questions' sweep, harvests each
due team source, and, while a transport is configured, enqueues, recalls and delivers the
notifier's messages (spec Architecture: "`kb server` runs ingest, the team-source
harvester, auth, notifier, and serving"; Data flows: "Team-source harvest. On the server
schedule"). Recalls also run while only `[slack]` is configured, through
`build_recall_transport`, so a kept Slack reply of a withdrawn item is deleted with the
notifier on email or off. Last, with `[fallback]` set, it regenerates the plain-file export
every `[fallback] every_minutes` (spec D10). Every scope `[fallback] scopes` lists lands in
that one tree, so every agent able to read the export reads all of them, and the list holds
only scopes every such agent may read (decision 17, ruling M5b-R4-1b).

It cannot share the server's event loop: the store is used from one thread and stamps
`acting_for` store-wide, and a harvest's model calls take seconds. Every write it makes is a
store call or a batch, which Postgres serialises with the server's under the writer lock.
With `[worker] enabled` the server leaves the two sweeps to it (`resolve_caller`).

One worker runs per store, and the store enforces it (ruling T14-1). `kb worker` is
Postgres-only (`ServerContext.open` refuses every store but Postgres; the memory store is
for tests), and it holds a Postgres session advisory lock (`hivewise_postgres.worker_lock`)
on a connection of its own: a second worker refuses to start, and each tick first checks
that the lock is still held, taking it again after a lost connection, or is skipped. The
server never calls `deliver_due`, `recall_due` or an `enqueue_*`, so no two delivery or
recall runs overlap. Without the lock, two workers would each list a due message.
`_deliver_one` would still send it once, since step 3 skips a message another run attempted
after its listing. But both would harvest a due source, each sending its documents to the
models on a budget of its own, and both would settle the same recall, so a deleted message
could be recorded as undeletable.

One source's failure, or one stage's, stops nothing: each source and each stage runs in its
own `try`. An error is reported as `<stage>:<exception type name>`, never its message, and
logged once as a warning; a harvest error also names its source. SIGTERM, which
`docker stop` sends, stops the loop as Ctrl-C does, so the lock is released and the store
closed.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel

from hivewise_connectors.slack_channel import SlackChannelConnector, build_slack
from hivewise_connectors.team import TEAM_CONNECTORS
from hivewise_core import sources as core_sources
from hivewise_core.config import (
    EmailConfig,
    FallbackConfig,
    SlackConfig,
    SourceConfig,
    build_roles,
    missing_transport_section,
)
from hivewise_core.connectors import Connector
from hivewise_core.errors import ConfigError, RecipientUnreachable, TransportError
from hivewise_core.notifier import (
    Delivery,
    DeliveryReport,
    Rendered,
    Transport,
    deliver_due,
    enqueue_dispute_threads,
    enqueue_notices,
    enqueue_review_queues,
    recall_due,
)
from hivewise_core.portable.fallback import write_fallback
from hivewise_core.privacy.pipeline import PipelineConfig
from hivewise_core.slack import SlackClient, open_slack
from hivewise_core.sources import (
    CONNECTOR_BUILDERS,
    SourceRun,
    harvest_source,
    pause_source,
    stop_unready,
)
from hivewise_core.store import Reader
from hivewise_postgres import open_worker_lock
from hivewise_server.context import ServerContext
from hivewise_server.transports.chain import ChainTransport
from hivewise_server.transports.email import EmailTransport
from hivewise_server.transports.slack import SlackTransport

logger = logging.getLogger(__name__)

ACTOR = "worker"
NOT_ENABLED = "set [worker] enabled = true in kb.toml to run kb worker"
LOCK_HELD = "another kb worker holds the lock"
# The pause of a source whose type no connector builder knows. One whose builder failed is
# paused with its own reason, `config:<the builder's fixed message>` (final review I-2).
UNKNOWN_CONNECTOR = "config:unknown_connector"


class TickReport(BaseModel):
    """What one tick did: each source run, the messages created, the messages settled by a
    recall, the delivery run (None with no transport), the items the plain-file export holds
    (None when the stage did not run or failed) and each failed stage or source, as
    `<stage>:<exception type name>`."""

    harvested: list[SourceRun] = []
    enqueued: int = 0
    recalled: int = 0
    delivered: DeliveryReport | None = None
    fallback_items: int | None = None  # None when the stage did not run
    errors: list[str] = []


@dataclass
class FallbackSchedule:
    """When the `fallback` stage is next due: None is due now. `run_loop` keeps one for
    every tick of its run."""

    due: datetime | None = None


def build_connectors(
    sources: Sequence[SourceConfig],
    *,
    slack: SlackConfig | None = None,
    failures: dict[str, str] | None = None,
) -> dict[str, Connector]:
    """Core's `build_connectors` with the team connectors: a Slack source reads the token
    `slack` (the server's `[slack]`) names unless its own `token_env` names another. Each
    Slack source gets a `SlackClient` of its own, never shared with another source or with
    the transport, since a run resets and spends its client's waits. `failures` receives the
    pause reason of each source whose builder failed."""
    builders: dict[str, Callable[[SourceConfig], Connector]] = {
        **CONNECTOR_BUILDERS,
        **TEAM_CONNECTORS,
        "slack": functools.partial(build_slack, slack=slack),
    }
    return core_sources.build_connectors(sources, builders, failures=failures)


def _public_host(ctx: ServerContext) -> str:
    """The host of `[server] public_url` alone, no port or user info (ruling C5): the right
    side of every email's Message-ID."""
    try:
        host = urlsplit(ctx.public_url).hostname
    except ValueError:
        host = None
    if not host:
        raise ConfigError("[server] public_url has no host")
    return host


def _email_transport(ctx: ServerContext, email: EmailConfig) -> EmailTransport:
    """The email transport. The password variable is read only when there is a login to
    send it with; a login without one is a ConfigError naming the variable, never a value,
    so no message burns its attempts on a missing password."""
    password: str | None = None
    if email.username is not None:
        password = os.environ.get(email.password_env)
        if not password:
            raise ConfigError(f"{email.password_env} is not set")
    return EmailTransport(
        email, ctx.store, domain=_public_host(ctx), password=password, clock=ctx.clock
    )


def build_transport(ctx: ServerContext) -> Transport | None:
    """The notifier's transport: None when `[notifier] transports` is empty, so nothing is
    enqueued or delivered; else a `ChainTransport` of the named transports, in that order.
    Opens no connection. A ConfigError names a section or a variable, never a value.

    The Slack transport gets a `SlackClient` of its own, whose `waits_left` stays 0, so no
    send ever waits out a rate limit. It is opened last, after every check that can fail,
    so a failing build leaves no client open. Its messages carry the confirm buttons exactly
    while `[slack] app` is on, since only the app answers a press."""
    config = ctx.config
    names = config.notifier.transports
    if not names:
        return None
    if len(names) != len(set(names)):
        raise ConfigError("a transport is named twice")
    missing = missing_transport_section(config)
    if missing is not None:
        raise ConfigError(missing)
    built: dict[str, Transport] = {}
    if "email" in names and config.notifier.email is not None:
        built["email"] = _email_transport(ctx, config.notifier.email)
    if "slack" in names and config.slack is not None:
        built["slack"] = SlackTransport(
            open_slack(config.slack), ctx.store, buttons=config.slack.app
        )
    return ChainTransport([built[name] for name in names])


class UnconfiguredSlack:
    """The Slack transport of a worker whose `[slack]` bot token variable is unset. A
    `delete` raises `TransportError`, so a `slack:` RECALL row stays RECALL, with error
    `TransportError:slack:not_configured`, until a worker holding the token deletes it; a
    chain's `delete` would answer False for a name it lacks, writing it UNDELETABLE. A
    `send` raises `RecipientUnreachable`, so a chain falls past it."""

    name = "slack"

    def send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None = None,
    ) -> Delivery:
        raise RecipientUnreachable("slack:not_configured")

    def delete(self, ref: str) -> bool:
        raise TransportError("slack:not_configured")


def build_recall_transport(ctx: ServerContext, transport: Transport | None) -> Transport | None:
    """What `recall_due` deletes through: `transport` as given without `[slack]`, or when it
    already holds a transport named `slack`; else `transport`'s own transports (none when it
    is None) followed by a `SlackTransport` of its own client, without buttons, since it
    only deletes. So a kept Slack reply is deleted with the notifier on email or off.

    It never raises for an unset bot token, so a worker that needed no Slack token before
    still starts: the Slack transport is then `UnconfiguredSlack`, and one WARNING names
    the variable, never a value."""
    slack = ctx.config.slack
    if slack is None:
        return transport
    own: tuple[Transport, ...] = ()
    if isinstance(transport, ChainTransport):
        own = transport.transports
    elif transport is not None:
        own = (transport,)
    if any(t.name == SlackTransport.name for t in own):
        return transport
    try:
        client = open_slack(slack)
    except ConfigError:
        logger.warning("slack replies are not recalled until %s is set", slack.bot_token_env)
        return ChainTransport([*own, UnconfiguredSlack()])
    return ChainTransport([*own, SlackTransport(client, ctx.store, buttons=False)])


def _slack_clients(
    connectors: Mapping[str, Connector], transport: Transport | None
) -> list[SlackClient]:
    clients = [c.client for c in connectors.values() if isinstance(c, SlackChannelConnector)]
    chained = transport.transports if isinstance(transport, ChainTransport) else (transport,)
    clients += [t.client for t in chained if isinstance(t, SlackTransport)]
    return clients


def close_built(connectors: Mapping[str, Connector], transport: Transport | None) -> None:
    """Close every `SlackClient` the connectors and the transport hold, each one even when
    another's close raises."""
    with contextlib.ExitStack() as stack:
        for client in _slack_clients(connectors, transport):
            stack.callback(client.close)


def _failed(report: TickReport, stage: str, exc: Exception, source: str | None = None) -> None:
    """Record the stage's error by type and log it once as a warning, naming the source of a
    harvest error (a config name, never text)."""
    error = f"{stage}:{type(exc).__name__}"
    report.errors.append(error)
    if source is None:
        logger.warning("worker stage failed: %s", error)
    else:
        logger.warning("worker stage failed: %s, source %s", error, source)


def _sweeps(ctx: ServerContext) -> None:
    ctx.refresh_owners()
    ctx.expire_review_queue()
    ctx.sweep_questions()


def _harvest(
    ctx: ServerContext,
    report: TickReport,
    connectors: Mapping[str, Connector],
    log: Callable[[str], None],
    unbuilt: Mapping[str, str],
) -> None:
    """Run each configured source that is due, each in its own `try`.

    A source with no connector is paused with its builder's reason in `unbuilt`, else as
    `UNKNOWN_CONNECTOR`.

    A source whose stored state holds no opt-in is skipped before any model client is
    built, since no opt-in can be ready. A stored `next_run` after now skips the source too.
    A null `next_run` does not mean it is opted in. A due source that is not ready
    (`source_ready`: its config changed, or its owner cannot read its scope) is paused by
    `stop_unready` before its model roles are built, so it builds no client.
    """
    config = ctx.config
    pipeline = PipelineConfig(
        chunk_chars=config.harvest.chunk_chars,
        low_confidence=config.harvest.low_confidence,
        blocklist=config.privacy.blocklist,
    )
    for source in config.sources:
        try:
            state = ctx.store.get_source_state(source.name)
            if state is None or state.opted_in_at is None:
                continue
            if state.next_run is not None and state.next_run > ctx.clock():
                continue
            connector = connectors.get(source.name)
            if connector is None:
                reason = unbuilt.get(source.name, UNKNOWN_CONNECTOR)
                pause_source(ctx.store, source.name, reason, actor=ACTOR)
                continue
            # Asked before any model client is built: a source that will not run (its
            # config changed, say) is paused as `harvest_source` would pause it, and builds
            # none. `harvest_source` asks again, as the one gate before the fetch.
            unready = stop_unready(
                ctx.store, source, models=config.models, graph=ctx.graph(), actor=ACTOR, log=log
            )
            if unready is not None:
                report.harvested.append(unready)
                continue
            # Built afresh for this source alone, so its spend never reduces another's
            # budget in the same tick.
            roles = build_roles(config)
            run = harvest_source(
                ctx.store,
                source,
                connector,
                models=config.models,
                roles=roles,
                pipeline=pipeline,
                graph=ctx.graph(),
                now=ctx.clock(),
                limit=config.worker.batch_documents,
                actor=ACTOR,
                log=log,
            )
            report.harvested.append(run)
        except Exception as exc:
            _failed(report, "harvest", exc, source.name)


def _notify(
    ctx: ServerContext, report: TickReport, transport: Transport, recall: Transport
) -> None:
    """Enqueue every message due, recall what was withdrawn through `recall`, then deliver
    through `transport`. Review-queue recipients follow the current `[[sources]]`, as review
    rights do. Each enqueue is counted as it returns, so the messages a later failing call
    leaves written are counted."""
    store, configs = ctx.store, ctx.config.sources
    report.enqueued += len(enqueue_notices(store, now=ctx.clock(), actor=ACTOR))
    report.enqueued += len(
        enqueue_dispute_threads(store, graph=ctx.graph(), now=ctx.clock(), actor=ACTOR)
    )
    report.enqueued += len(
        enqueue_review_queues(
            store, configs=configs, graph=ctx.graph(), now=ctx.clock(), actor=ACTOR
        )
    )
    report.recalled = len(recall_due(store, recall, now=ctx.clock(), actor=ACTOR))
    report.delivered = deliver_due(
        store,
        transport,
        settings=ctx.config.notifier,
        configs=configs,
        public_url=ctx.public_url,
        now=ctx.clock(),
        actor=ACTOR,
    )


def _fallback(
    ctx: ServerContext, report: TickReport, fallback: FallbackConfig, schedule: FallbackSchedule
) -> None:
    """Regenerate the plain-file export at `[fallback] dir` (relative to the server's
    directory unless absolute) for `[fallback] scopes`, under a reader of those scopes alone,
    and count the items it holds. The next run is due `every_minutes` after this one, also
    when it fails, so a failing export is tried once per interval.

    Every scope `[fallback] scopes` lists lands in one tree, so every agent able to read the
    export reads all of them: the list holds only scopes every such agent may read (decision
    17, ruling M5b-R4-1b).

    It writes no store row, and `write_fallback` writes no file when nothing changed.
    Regenerations by workers are serialised by the worker lock: one worker runs per store,
    and it runs one stage at a time. A hand-run `kb export --plain` into the same directory is
    not, and may remove a worker's partial tree mid-build (docs/reference.md, The worker). A
    regeneration interrupted mid-swap (SIGTERM) leaves a tree beside the export, which the
    next tick's `write_fallback` removes."""
    now = ctx.clock()
    schedule.due = now + timedelta(minutes=fallback.every_minutes)
    out = Path(fallback.dir)
    if not out.is_absolute():
        out = ctx.directory / out
    reader = Reader(person_id="fallback", scopes=frozenset(fallback.scopes))
    written = write_fallback(ctx.store, out, reader=reader, scopes=fallback.scopes, now=now)
    report.fallback_items = sum(written.scopes.values())


def tick(
    ctx: ServerContext,
    *,
    connectors: Mapping[str, Connector],
    transport: Transport | None,
    log: Callable[[str], None] = logger.info,
    unbuilt: Mapping[str, str] | None = None,
    recall: Transport | None = None,
    fallback: FallbackSchedule | None = None,
) -> TickReport:
    """One pass of the schedule: the sweeps, the harvest, then, only with a transport, the
    notifier, which recalls through `recall` when given, else through `transport`, and
    last the plain-file export (`_fallback`), only with `[fallback]` set and a `fallback`
    schedule that is due. Each stage runs in its own `try`; an exception is added to
    `errors` by its type and logged once, and the next stage runs. It never raises. With no
    transport nothing is enqueued, so no backlog builds while the notifier is off, but a
    `recall` (`build_recall_transport`) still runs `recall_due` alone, as the `recall`
    stage. Nothing is enqueued or delivered through `recall`. `log` takes the harvest's INFO
    lines; `unbuilt` is `build_connectors`' `failures`."""
    report = TickReport()
    try:
        _sweeps(ctx)
    except Exception as exc:
        _failed(report, "sweeps", exc)
    try:
        _harvest(ctx, report, connectors, log, unbuilt or {})
    except Exception as exc:
        _failed(report, "harvest", exc)
    if transport is not None:
        try:
            _notify(ctx, report, transport, recall or transport)
        except Exception as exc:
            _failed(report, "notify", exc)
    elif recall is not None:
        try:
            report.recalled = len(recall_due(ctx.store, recall, now=ctx.clock(), actor=ACTOR))
        except Exception as exc:
            _failed(report, "recall", exc)
    settings = ctx.config.fallback
    if settings is not None and fallback is not None:
        try:
            if fallback.due is None or fallback.due <= ctx.clock():
                _fallback(ctx, report, settings, fallback)
        except Exception as exc:
            _failed(report, "fallback", exc)
    return report


class ScheduleLock(Protocol):
    """What `run_loop` needs of the worker lock (`hivewise_postgres.WorkerLock`)."""

    def acquire(self) -> bool: ...
    def ensure(self) -> bool: ...
    def release(self) -> None: ...


def run_loop(
    ctx: ServerContext,
    *,
    connectors: Mapping[str, Connector],
    transport: Transport | None,
    once: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    lock: ScheduleLock | None = None,
    unbuilt: Mapping[str, str] | None = None,
    recall: Transport | None = None,
) -> None:
    """Tick, then sleep `[worker] tick_seconds`, until `once` or a KeyboardInterrupt (which
    SIGTERM raises under `run`). `ConfigError` unless `[worker] enabled`. Each tick gets
    `recall`, the recall transport, and the one `FallbackSchedule` this run keeps.

    With a `lock`, it is taken first (`ConfigError` when another worker holds it) and
    released however the loop ends. Each tick first checks that it is still held, taking it
    again when it is not; a tick that cannot take it is skipped with one warning.
    """
    if not ctx.config.worker.enabled:
        raise ConfigError(NOT_ENABLED)
    schedule = FallbackSchedule()
    try:
        if lock is not None and not lock.acquire():
            raise ConfigError(LOCK_HELD)
        while True:
            if lock is None or lock.ensure():
                tick(
                    ctx,
                    connectors=connectors,
                    transport=transport,
                    unbuilt=unbuilt,
                    recall=recall,
                    fallback=schedule,
                )
            else:
                logger.warning("worker lock not held: tick skipped")
            if once:
                return
            sleep(ctx.config.worker.tick_seconds)
    except KeyboardInterrupt:
        return
    finally:
        if lock is not None:
            lock.release()


def _interrupt(signum: int, frame: FrameType | None) -> None:
    """SIGTERM's handler: stop as Ctrl-C does."""
    raise KeyboardInterrupt


def run(directory: Path, *, once: bool = False) -> None:
    """Run the schedule of the server whose kb.toml is in `directory` under the worker lock,
    then release the lock, close every Slack client its connectors, transport and recall
    transport hold, and close the store, on SIGTERM too, and when building the transport
    fails.

    The root logger stays at WARNING, and only Hivewise's server and core loggers are raised
    to INFO, so the INFO lines of `tick` and `harvest_source` (both written to this module's
    logger) and the stage warnings reach the terminal. Never INFO at the root: httpx 0.28.1
    logs every request's URL at INFO (`_client.py:1025`), and `str(httpx.URL)` prints its user
    info and password, which a `[models.*] base_url` may hold. The worker pushes nothing, so
    `hivewise_harvester`'s loggers are left alone.
    """
    logging.basicConfig(
        level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    logging.getLogger("hivewise_server").setLevel(logging.INFO)
    logging.getLogger("hivewise_core").setLevel(logging.INFO)
    ctx = ServerContext.open(directory)
    previous = signal.signal(signal.SIGTERM, _interrupt)
    connectors: dict[str, Connector] = {}
    transport: Transport | None = None
    unbuilt: dict[str, str] = {}
    recall: Transport | None = None
    try:
        connectors = build_connectors(ctx.config.sources, slack=ctx.config.slack, failures=unbuilt)
        transport = build_transport(ctx)
        recall = build_recall_transport(ctx, transport)
        run_loop(
            ctx,
            connectors=connectors,
            transport=transport,
            once=once,
            lock=open_worker_lock(ctx.config),
            unbuilt=unbuilt,
            recall=recall,
        )
    finally:
        # Each step runs whatever the one before raised: callbacks run last-in, first-out.
        with contextlib.ExitStack() as closing:
            closing.callback(ctx.close)
            closing.callback(signal.signal, signal.SIGTERM, previous)
            closing.callback(close_built, connectors, transport)
            if recall is not transport:
                # A chain of its own: the only Slack client it holds is its own, since a
                # transport that held one is used as it is.
                closing.callback(close_built, {}, recall)
