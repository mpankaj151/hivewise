"""The team store as the signed-in person reads it: GET /v1/status, the server's part of a
remote `kb status` (spec Architecture > Review: queue depth and expiry counts; Data flows >
Feedback and Topic owners: an admin's contested and unowned lists).

It is a private read, so only a person in person runs it. Every aggregate counts only what
the caller reads: the item counts are the reader's scopes' with no one's review queue, the
queue is the caller's own reviewable kb_add queue and expired documents, and the lists name
only readable ids. It reads each dispute's stored owner and writes nothing.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import review
from hivewise_core.feedback import flagged_notes, unlisted_contested
from hivewise_core.wire import QueueCounts, TeamStatus
from hivewise_core.withdrawal import orphaned_held
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import reviewable
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_read_handler


def _queue(ctx: ServerContext, caller: Caller, person: str) -> QueueCounts:
    """The caller's reviewable kb_add queue, and how many of their own expired documents
    there are (`handlers.review_expired`)."""
    documents = review.queue(ctx.store, reviewer=person, only=reviewable(caller))
    return QueueCounts(
        documents=len(documents),
        candidates=sum(len(document.items) for document in documents),
        flagged=sum(len(document.flagged) for document in documents),
        expired=len(handlers.review_expired(ctx, caller)),
    )


def _status(ctx: ServerContext, caller: Caller, person: str) -> TeamStatus:
    """The caller's TeamStatus; the admin-only lists are empty for anyone else."""
    reader = caller.reader
    scopes = None if reader.scopes is None else sorted(reader.scopes)
    unowned = [
        dispute.id for dispute in ctx.store.list_disputes(scopes=scopes) if dispute.owner is None
    ]
    contested = (
        unlisted_contested(ctx.store, owners=ctx.owners(), graph=ctx.graph(), reader=reader)
        if caller.admin
        else []
    )
    orphans = orphaned_held(ctx.store, graph=ctx.graph(), reader=reader) if caller.admin else []
    return TeamStatus(
        person_id=person,
        counts=ctx.store.counts_by_status(reader),
        queue=_queue(ctx, caller, person),
        disputes_without_owner=unowned,
        contested_unlisted=[item.core.id for item in contested],
        flagged_notes=len(flagged_notes(ctx.store, reader=reader)),
        notices=len(ctx.store.list_notices(person)),
        held=len(review.held(ctx.store, person_id=person, reader=reader)),
        held_orphaned=[item.core.id for item in orphans],
    )


async def team_status(request: Request) -> Response:
    """GET /v1/status: `{"data": TeamStatus}`."""
    return await run_read_handler(request, _status, human_action="status")


ROUTES: list[RouteSpec] = [
    ("/v1/status", ["GET"], team_status),
]
