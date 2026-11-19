"""`kb worker`: the server's schedule, in a second process over the same store.

Each tick runs the review queue's expiry sweep and the open questions' sweep, harvests each
due team source, and, while a transport is configured, enqueues, recalls and delivers the
notifier's messages (spec Architecture: "`kb server` runs ingest, the team-source
harvester, auth, notifier, and serving"; Data flows: "Team-source harvest. On the server
schedule").

It cannot share the server's event loop: the store is used from one thread and stamps
`acting_for` store-wide, and a harvest's model calls take seconds. Every write it makes is a
store call or a batch, which Postgres serialises with the server's under the writer lock.
With `[worker] enabled` the server leaves the two sweeps to it (`resolve_caller`).

One worker runs per deployment, and nothing else delivers: `deliver_due` and `recall_due`
are called only here, never by the server, and one worker's ticks run one after another, so
no two delivery or recall runs overlap. Were a second worker started by mistake, each
notifier write still reads its message again in its own batch and never writes over a state
another run set (rulings T11-1, T13-1), and the transport is given the message id as its
idempotency key, so a message is at worst sent twice under one key, never lost.

One source's failure, or one stage's, stops nothing: each source and each stage runs in its
own `try`, and an error is reported as `<stage>:<exception type name>`, never its message.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from pydantic import BaseModel

from hivewise_core.config import Config, build_roles
from hivewise_core.connectors import Connector
from hivewise_core.errors import ConfigError
from hivewise_core.notifier import (
    DeliveryReport,
    Transport,
    deliver_due,
    enqueue_dispute_threads,
    enqueue_notices,
    enqueue_review_queues,
    recall_due,
)
from hivewise_core.privacy.pipeline import PipelineConfig
from hivewise_core.sources import SourceRun, build_connectors, harvest_source, pause_source
from hivewise_server.context import ServerContext

logger = logging.getLogger(__name__)

ACTOR = "worker"
NOT_ENABLED = "set [worker] enabled = true in kb.toml to run kb worker"
# The pause of a source no connector builder made: its type is unknown, or its builder failed.
UNKNOWN_CONNECTOR = "config:unknown_connector"


class TickReport(BaseModel):
    """What one tick did: each source run, the messages created, the messages settled by a
    recall, the delivery run (None with no transport) and each failed stage or source, as
    `<stage>:<exception type name>`."""

    harvested: list[SourceRun] = []
    enqueued: int = 0
    recalled: int = 0
    delivered: DeliveryReport | None = None
    errors: list[str] = []


def build_transport(config: Config) -> Transport | None:
    """The notifier's transport for `config`. None: no transport type exists until M4c, so
    nothing is enqueued or delivered."""
    return None


def _failed(report: TickReport, stage: str, exc: Exception, log: Callable[[str], None]) -> None:
    error = f"{stage}:{type(exc).__name__}"
    report.errors.append(error)
    log(f"stage failed: {error}")


def _sweeps(ctx: ServerContext) -> None:
    ctx.refresh_owners()
    ctx.expire_review_queue()
    ctx.sweep_questions()


def _harvest(
    ctx: ServerContext,
    report: TickReport,
    connectors: Mapping[str, Connector],
    log: Callable[[str], None],
) -> None:
    """Run each configured source that is due, each in its own `try`.

    A stored `next_run` after now skips the source. A null one does not mean it is opted in:
    `harvest_source` asks `source_ready` first and only pauses a source that is not ready.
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
            if state is not None and state.next_run is not None and state.next_run > ctx.clock():
                continue
            connector = connectors.get(source.name)
            if connector is None:
                pause_source(ctx.store, source.name, UNKNOWN_CONNECTOR, actor=ACTOR)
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
            _failed(report, "harvest", exc, log)


def _notify(ctx: ServerContext, report: TickReport, transport: Transport) -> None:
    """Enqueue every message due, recall what was withdrawn, then deliver. Review-queue
    recipients follow the current `[[sources]]`, as review rights do."""
    store, configs = ctx.store, ctx.config.sources
    created = enqueue_notices(store, now=ctx.clock(), actor=ACTOR)
    created += enqueue_dispute_threads(store, graph=ctx.graph(), now=ctx.clock(), actor=ACTOR)
    created += enqueue_review_queues(
        store, configs=configs, graph=ctx.graph(), now=ctx.clock(), actor=ACTOR
    )
    report.enqueued = len(created)
    report.recalled = len(recall_due(store, transport, now=ctx.clock(), actor=ACTOR))
    report.delivered = deliver_due(
        store,
        transport,
        settings=ctx.config.notifier,
        configs=configs,
        public_url=ctx.public_url,
        now=ctx.clock(),
        actor=ACTOR,
    )


def tick(
    ctx: ServerContext,
    *,
    connectors: Mapping[str, Connector],
    transport: Transport | None,
    log: Callable[[str], None] = logger.info,
) -> TickReport:
    """One pass of the schedule: the sweeps, the harvest, then, only with a transport, the
    notifier. Each stage runs in its own `try`; an exception is logged by its type, added to
    `errors`, and the next stage runs. It never raises. With no transport nothing is
    enqueued, so no backlog builds while the notifier is off."""
    report = TickReport()
    try:
        _sweeps(ctx)
    except Exception as exc:
        _failed(report, "sweeps", exc, log)
    _harvest(ctx, report, connectors, log)
    if transport is not None:
        try:
            _notify(ctx, report, transport)
        except Exception as exc:
            _failed(report, "notify", exc, log)
    return report


def run_loop(
    ctx: ServerContext,
    *,
    connectors: Mapping[str, Connector],
    transport: Transport | None,
    once: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Tick, then sleep `[worker] tick_seconds`, until `once` or a KeyboardInterrupt. Each
    tick's errors are logged as warnings, so a stage that fails on every tick is seen.
    `ConfigError` unless `[worker] enabled`."""
    if not ctx.config.worker.enabled:
        raise ConfigError(NOT_ENABLED)
    try:
        while True:
            report = tick(ctx, connectors=connectors, transport=transport)
            for error in report.errors:
                logger.warning("worker stage failed: %s", error)
            if once:
                return
            sleep(ctx.config.worker.tick_seconds)
    except KeyboardInterrupt:
        return


def run(directory: Path, *, once: bool = False) -> None:
    """Run the schedule of the server whose kb.toml is in `directory`, then close its store.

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
    try:
        run_loop(
            ctx,
            connectors=build_connectors(ctx.config.sources),
            transport=build_transport(ctx.config),
            once=once,
        )
    finally:
        ctx.close()
