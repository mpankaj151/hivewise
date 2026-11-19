"""A person's review of the candidates kb_add queued for them and of the flagged questions
they review: GET /v1/review, POST /v1/review/accept and POST /v1/review/reject; and of those
the server's sweep expired, GET /v1/review/expired and POST /v1/review/requeue.

Only a person in person reviews (an OIDC bearer or the session); an agent, a bot and an
on-behalf-of caller are refused `humans_only`. Only the reviewer's own kb_add candidates and
the flagged questions they review, in scopes they read now, are listed, accepted, rejected,
and, once expired, listed or requeued; see `handlers`.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.review import QueueDocument
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AcceptArgs, RejectArgs, RequeueArgs
from hivewise_server.principals import Caller, resolve_caller
from hivewise_server.routes import RouteSpec, ctx_of, envelope, run_handler, run_read_handler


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


def _expired(ctx: ServerContext, caller: Caller, person: str) -> list[QueueDocument]:
    """`handlers.review_expired`, once `run_read_handler` has found the person in person."""
    return handlers.review_expired(ctx, caller)


async def list_expired(request: Request) -> Response:
    """GET /v1/review/expired: `{"data": [QueueDocument...]}`, the caller's own expired kb_add
    candidates and the expired flagged questions they review, oldest document first."""
    return await run_read_handler(request, _expired, human_action="review_expired")


async def requeue(request: Request) -> Response:
    """POST /v1/review/requeue, body `{"target": ...}`: `{"data": [the ids requeued]}`; a
    target naming none of the caller's expired candidates (`handlers.mine`) answers 404."""
    return await run_handler(
        request, RequeueArgs, handlers.review_requeue, human_action="review_requeue"
    )


ROUTES: list[RouteSpec] = [
    ("/v1/review", ["GET"], list_queue),
    ("/v1/review/accept", ["POST"], accept),
    ("/v1/review/reject", ["POST"], reject),
    ("/v1/review/expired", ["GET"], list_expired),
    ("/v1/review/requeue", ["POST"], requeue),
]
