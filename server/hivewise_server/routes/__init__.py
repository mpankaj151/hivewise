"""The server's HTTP routes, one module per area, and what they share.

Each module lists its routes in `ROUTES`, which `build_app` registers. A handler is
`async def` and calls the store inline, never awaiting between store calls: the store sees
the event loop's one thread. It reads the context from `request.app.state.ctx`.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import Response

from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyInvalid, ContentTypeError

Handler = Callable[[Request], Awaitable[Response]]
# A route: its path, its methods and its handler.
RouteSpec = tuple[str, list[str], Handler]


def ctx_of(request: Request) -> ServerContext:
    """The context `build_app` put on the app."""
    ctx = request.app.state.ctx
    if not isinstance(ctx, ServerContext):
        raise TypeError("the app has no server context")
    return ctx


async def json_body[M: BaseModel](request: Request, model: type[M]) -> M:
    """The request's JSON body as `model`: the one body reader of every `/v1/*` POST and PATCH.

    A Content-Type other than `application/json` (parameters such as charset allowed) is
    ContentTypeError; a body that is not JSON or does not validate is BodyInvalid, which
    never carries the validator's message.
    """
    media_type = request.headers.get("content-type", "").partition(";")[0]
    if media_type.strip().lower() != "application/json":
        raise ContentTypeError()
    try:
        return model.model_validate(json.loads(await request.body()))
    except ValueError:  # pydantic's ValidationError, JSONDecodeError and UnicodeDecodeError
        raise BodyInvalid() from None
