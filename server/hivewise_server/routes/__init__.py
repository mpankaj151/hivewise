"""The server's HTTP routes, one module per area, and what they share.

Each module lists its routes in `ROUTES`, which `build_app` registers. A handler is
`async def` and calls the store inline, never awaiting between store calls: the store sees
the event loop's one thread. It reads the context from `request.app.state.ctx`. A serving or
review route answers through `run_handler`, which keeps the order every JSON route runs in,
and `envelope`, the `data` envelope every serving answer is in.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyInvalid, ContentTypeError
from hivewise_server.principals import Caller, resolve_caller

Handler = Callable[[Request], Awaitable[Response]]
# A route: its path, its methods and its handler.
RouteSpec = tuple[str, list[str], Handler]
# What a `handlers` function returns: a serving model, or a list of models or of ids.
Result = BaseModel | Sequence[BaseModel] | Sequence[str]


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


def envelope(result: Result, *, status_code: int = 200) -> JSONResponse:
    """`result` as a response: its structured fields inside the `data` envelope, never free
    text an agent might read as instructions."""
    if isinstance(result, BaseModel):
        data: object = result.model_dump(mode="json")
    else:
        data = [
            each.model_dump(mode="json") if isinstance(each, BaseModel) else each for each in result
        ]
    return JSONResponse({"data": data}, status_code=status_code)


async def run_handler[M: BaseModel](
    request: Request,
    model: type[M],
    handler: Callable[[ServerContext, Caller, M], Result],
    *,
    status_code: int = 200,
) -> Response:
    """Answer `request` with `handler`'s result, in the one order every route keeps: resolve
    the caller (its own reads and audits run here), read the body as `model` (the only
    await), then call the handler inside the caller's one acting block, which no await
    interrupts, so no other request runs under its on-behalf-of stamp."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    args = await json_body(request, model)
    with caller.acting(ctx.store):
        result = handler(ctx, caller, args)
    return envelope(result, status_code=status_code)
