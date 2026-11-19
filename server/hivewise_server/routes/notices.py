"""A person's notices over HTTP: GET /v1/notices lists the ones waiting in the caller's review
queue, and POST /v1/notices/{notice_id}/dismiss dismisses one (spec Erasure: notices wait in
the recipient's review queue until dismissed).

Both are private, so only a person in person runs them, and both are the caller's own: core's
`dismiss` also lets an admin dismiss any notice, a clause for the solo person, so the route
refuses anyone but the notice's recipient first. That refusal is audited `refused_dismiss`
and answers exactly as an absent notice (404).
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.errors import NotFound
from hivewise_core.ingest_context import audit, visible_notices
from hivewise_core.records import Notice
from hivewise_core.withdrawal import dismiss
from hivewise_server.context import ServerContext
from hivewise_server.handlers import EmptyArgs
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_path_handler, run_read_handler


def _notices(ctx: ServerContext, caller: Caller, person: str) -> list[Notice]:
    """The person's undismissed notices they may still see (`visible_notices`), by
    created_at and then id."""
    return visible_notices(ctx.store, person, reader=caller.reader)


async def list_notices(request: Request) -> Response:
    """GET /v1/notices: `{"data": [Notice...]}`."""
    return await run_read_handler(request, _notices, human_action="list_notices")


def _dismiss(
    ctx: ServerContext, caller: Caller, person: str, notice_id: str, args: EmptyArgs
) -> Notice:
    """Dismiss the notice as `person`, its recipient; the notice as stored. A stored notice
    of anyone else is refused, audited, as an absent one is answered."""
    notice = ctx.store.get_notice(notice_id)
    if notice is not None and notice.recipient != person:
        audit(
            ctx.store,
            action="refused_dismiss",
            item_id=notice_id,
            actor=caller.actor,
            now=ctx.clock(),
        )
        raise NotFound("not found")
    return dismiss(
        ctx.store, notice_id, person_id=person, context=ctx.ingest_context(), actor=caller.actor
    )


async def dismiss_notice(request: Request) -> Response:
    """POST /v1/notices/{notice_id}/dismiss, body `{}`: `{"data": Notice}`."""
    return await run_path_handler(
        request, EmptyArgs, _dismiss, param="notice_id", human_action="dismiss"
    )


ROUTES: list[RouteSpec] = [
    ("/v1/notices", ["GET"], list_notices),
    ("/v1/notices/{notice_id}/dismiss", ["POST"], dismiss_notice),
]
