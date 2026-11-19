"""A person's notices over HTTP: GET /v1/notices lists the ones waiting in the caller's review
queue, and POST /v1/notices/{notice_id}/dismiss dismisses one (spec Erasure: notices wait in
the recipient's review queue until dismissed).

Both are private, so only a person in person runs them, and both are the caller's own: core's
`dismiss` also lets an admin dismiss any notice, a clause for the solo person, so the route
refuses anyone but the notice's recipient first. That refusal is audited `refused_dismiss`
and answers exactly as an absent notice (404). Both routes read a notice only through
`notice_visible`: one about an item the caller can no longer read is not listed, and its
dismissal answers as an absent notice and leaves it undismissed.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.errors import NotFound
from hivewise_core.ingest_context import audit, notice_visible, visible_notices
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
    of anyone else is refused, audited, as an absent one is answered. So is the caller's own
    notice that they may no longer see (`notice_visible`: its item is in a scope they have
    left), which stays undismissed: a request about a notice its recipient is not shown
    answers nothing about it."""
    notice = ctx.store.get_notice(notice_id)
    if notice is None:
        raise NotFound("not found")
    if notice.recipient == person and not notice_visible(ctx.store, notice, reader=caller.reader):
        raise NotFound("not found")
    if notice.recipient != person:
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
