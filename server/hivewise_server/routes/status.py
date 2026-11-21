"""The team store as the signed-in person reads it: GET /v1/status, the server's part of a
remote `kb status` (spec Architecture > Review: queue depth and expiry counts; Data flows >
Feedback and Topic owners: an admin's contested and unowned lists).

It is a private read, so only a person in person runs it. Every aggregate counts only what
the caller reads: the item counts are the reader's scopes' with no one's review queue, the
queue is the caller's own reviewable queue (their kb_add candidates, the flagged questions
they review and the candidates of the team sources they review) and expired documents, the
question counts are what `kb questions` shows them,
and the lists name only readable ids; the questions without an expert are an admin's list.
The team sources are those GET /v1/sources lists the caller, and the outbox's counts are an
admin's alone: a message row holds ids only, but how many wait is the deployment's health. It
reads each dispute's stored owner and each question's stored expert, and writes nothing.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import review
from hivewise_core.feedback import flagged_notes, unlisted_contested
from hivewise_core.ingest_context import visible_notices
from hivewise_core.questions import question_counts, questions_without_expert
from hivewise_core.records import MessageState
from hivewise_core.wire import OutboxCounts, QueueCounts, TeamStatus
from hivewise_core.withdrawal import orphaned_held
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import reviewable_queue
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_read_handler


def _queue(ctx: ServerContext, caller: Caller, person: str) -> QueueCounts:
    """The caller's reviewable queue (`handlers.reviewable_queue`: their own kb_add
    candidates, the flagged questions they must settle and the candidates of the team
    sources they review), and how many of their expired
    documents there are (`handlers.review_expired`)."""
    documents = reviewable_queue(ctx, caller, person)
    return QueueCounts(
        documents=len(documents),
        candidates=sum(len(document.items) for document in documents),
        flagged=sum(len(document.flagged) for document in documents),
        expired=len(handlers.review_expired(ctx, caller)),
    )


def _outbox(ctx: ServerContext) -> OutboxCounts:
    """How many outbox messages are pending, failed and undeletable, and how many hold each
    error: counted by the store's queries, so no message is read."""
    counts = ctx.store.count_messages()
    return OutboxCounts(
        pending=counts.get(MessageState.PENDING, 0),
        failed=counts.get(MessageState.FAILED, 0),
        undeletable=counts.get(MessageState.UNDELETABLE, 0),
        errors=ctx.store.count_message_errors(),
    )


def _status(ctx: ServerContext, caller: Caller, person: str) -> TeamStatus:
    """The caller's TeamStatus; the admin-only lists are empty for anyone else."""
    reader = caller.reader
    graph = ctx.graph()
    scopes = None if reader.scopes is None else sorted(reader.scopes)
    unowned = [
        dispute.id for dispute in ctx.store.list_disputes(scopes=scopes) if dispute.owner is None
    ]
    contested = (
        unlisted_contested(ctx.store, owners=ctx.owners(), graph=graph, reader=reader)
        if caller.admin
        else []
    )
    orphans = orphaned_held(ctx.store, graph=graph, reader=reader) if caller.admin else []
    unrouted = (
        questions_without_expert(ctx.store, graph=graph, reader=reader) if caller.admin else []
    )
    questions = question_counts(
        ctx.store, person_id=person, reader=reader, context=ctx.ingest_context()
    )
    return TeamStatus(
        person_id=person,
        counts=ctx.store.counts_by_status(reader),
        queue=_queue(ctx, caller, person),
        disputes_without_owner=unowned,
        contested_unlisted=[item.core.id for item in contested],
        flagged_notes=len(flagged_notes(ctx.store, reader=reader)),
        notices=len(visible_notices(ctx.store, person, reader=reader)),
        held=len(review.held(ctx.store, person_id=person, reader=reader)),
        held_orphaned=[item.core.id for item in orphans],
        questions=questions,
        questions_without_expert=[question.core.id for question in unrouted],
        sources=handlers.sources_list(ctx, caller),
        outbox=_outbox(ctx) if caller.admin else OutboxCounts(),
    )


async def team_status(request: Request) -> Response:
    """GET /v1/status: `{"data": TeamStatus}`."""
    return await run_read_handler(request, _status, human_action="status")


ROUTES: list[RouteSpec] = [
    ("/v1/status", ["GET"], team_status),
]
