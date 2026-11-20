"""A source owner's view of the team sources: GET /v1/sources, POST /v1/sources/opt-in and
POST /v1/sources/opt-out (spec D24: a team source runs only while its owner's opt-in stands).

Each route is human-only: an agent, a bot and an on-behalf-of caller are refused
`humans_only` before any body is read. A source is listed to its owner and delegate as the
current `[[sources]]` names them, and to an admin; one no config names any more is listed to
its stored owner alone, so they can opt it out. Only the owner opts a source in, naming the
digest of what they read; the owner or an admin opts it out. A name the caller may not act on
answers 404 `{"error": "not found"}`, as an unknown one does, so a delegate or a stranger
learns nothing; a digest that is no longer the source's answers 409. See `handlers`.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.wire import SourceStatus
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import SourceRefArgs
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_handler, run_read_handler


def _list(ctx: ServerContext, caller: Caller, person: str) -> list[SourceStatus]:
    """`handlers.sources_list`, once `run_read_handler` has found the person in person."""
    return handlers.sources_list(ctx, caller)


async def list_sources(request: Request) -> Response:
    """GET /v1/sources: `{"data": [SourceStatus...]}`."""
    return await run_read_handler(request, _list, human_action="sources")


async def opt_in(request: Request) -> Response:
    """POST /v1/sources/opt-in, body `{"name": ..., "digest": ...}`: `{"data": SourceStatus}`."""
    return await run_handler(request, SourceRefArgs, handlers.source_opt_in, human_action="opt_in")


async def opt_out(request: Request) -> Response:
    """POST /v1/sources/opt-out, body `{"name": ...}`: `{"data": SourceStatus}`."""
    return await run_handler(
        request, SourceRefArgs, handlers.source_opt_out, human_action="opt_out"
    )


ROUTES: list[RouteSpec] = [
    ("/v1/sources", ["GET"], list_sources),
    ("/v1/sources/opt-in", ["POST"], opt_in),
    ("/v1/sources/opt-out", ["POST"], opt_out),
]
