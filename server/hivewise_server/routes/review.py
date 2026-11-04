"""A person's review of the candidates kb_add queued for them: GET /v1/review, POST
/v1/review/accept and POST /v1/review/reject.

Only a person in person reviews (an OIDC bearer or the session); an agent, a bot and an
on-behalf-of caller are refused `humans_only`. Only kb_add candidates in scopes the reviewer
reads now are listed, accepted or rejected; see `handlers`.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_server import handlers
from hivewise_server.handlers import AcceptArgs, RejectArgs
from hivewise_server.principals import resolve_caller
from hivewise_server.routes import RouteSpec, ctx_of, envelope, run_handler


async def list_queue(request: Request) -> Response:
    """GET /v1/review: `{"data": [QueueDocument...]}`, oldest document first. It has no body,
    so nothing is awaited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    with caller.acting(ctx.store):
        documents = handlers.review_list(ctx, caller)
    return envelope(documents)


async def accept(request: Request) -> Response:
    """POST /v1/review/accept: `{"data": AcceptReport}`."""
    return await run_handler(request, AcceptArgs, handlers.review_accept)


async def reject(request: Request) -> Response:
    """POST /v1/review/reject: `{"data": [the ids discarded]}`."""
    return await run_handler(request, RejectArgs, handlers.review_reject)


ROUTES: list[RouteSpec] = [
    ("/v1/review", ["GET"], list_queue),
    ("/v1/review/accept", ["POST"], accept),
    ("/v1/review/reject", ["POST"], reject),
]
