"""The server's HTTP routes, one module per area, and what they share.

Each module lists its routes in `ROUTES`, which `build_app` registers. A handler is
`async def` and calls the store inline, never awaiting between store calls: the store sees
the event loop's one thread. It reads the context from `request.app.state.ctx`. A serving or
review route answers through `run_handler`, which keeps the order every JSON route runs in,
and `envelope`, the `data` envelope every serving answer is in.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Sequence

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyInvalid, BodyTooLarge, ContentTypeError
from hivewise_server.principals import Caller, resolve_caller

Handler = Callable[[Request], Awaitable[Response]]
# A route: its path, its methods and its handler.
RouteSpec = tuple[str, list[str], Handler]
# What a `handlers` function returns: a serving model, or a list of models or of ids.
Result = BaseModel | Sequence[BaseModel] | Sequence[str]
# How deep a request body's objects and arrays may nest. A push batch, the deepest body any
# route reads, nests six; a deeper body is refused before any route logic, so nothing that
# recurses (validation, RFC 8785 canonicalisation) ever meets one, and its answer is the
# same whatever it names.
MAX_JSON_DEPTH = 32
# How many bytes a request body may hold. A push batch is the largest body any route reads:
# one document's accepted items, about 0.8 KB each and under 8 KB for a generous one (a
# thousand-character claim, ten sources with long links and full excerpts), so even 200
# generous items (1.6 MB) stay well under it. Any larger body is refused unread.
MAX_BODY_BYTES = 4 * 1024 * 1024


def nesting_depth(value: object) -> int:
    """How deep `value`'s objects and arrays nest: 0 for a scalar, 1 for `{}` or `[]`.
    Walked without recursion, stacking containers only, so no depth makes it fail and a
    wide flat body costs it nothing per value."""
    if not isinstance(value, dict | list):
        return 0
    deepest = 0
    stack: list[tuple[dict[object, object] | list[object], int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        deepest = max(deepest, depth)
        children: Iterable[object] = current.values() if isinstance(current, dict) else current
        stack.extend((child, depth + 1) for child in children if isinstance(child, dict | list))
    return deepest


async def read_body(request: Request) -> bytes:
    """The request's body, refused BodyTooLarge past MAX_BODY_BYTES: by a Content-Length
    that states more, before anything is read, and otherwise as soon as the stream passes
    the limit, so no more of it is read."""
    stated = request.headers.get("content-length", "").strip()
    if stated.isdigit() and int(stated) > MAX_BODY_BYTES:
        raise BodyTooLarge()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise BodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def ctx_of(request: Request) -> ServerContext:
    """The context `build_app` put on the app."""
    ctx = request.app.state.ctx
    if not isinstance(ctx, ServerContext):
        raise TypeError("the app has no server context")
    return ctx


async def json_body[M: BaseModel](request: Request, model: type[M]) -> M:
    """The request's JSON body as `model`: the one body reader of every `/v1/*` POST and PATCH.

    A Content-Type other than `application/json` (parameters such as charset allowed) is
    ContentTypeError; a body past MAX_BODY_BYTES is BodyTooLarge, unread (`read_body`); a
    body that is not JSON, nests deeper than MAX_JSON_DEPTH (the parser's own limit
    included) or does not validate is BodyInvalid, which never carries the validator's
    message.
    """
    media_type = request.headers.get("content-type", "").partition(";")[0]
    if media_type.strip().lower() != "application/json":
        raise ContentTypeError()
    raw = await read_body(request)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError included
        raise BodyInvalid() from None
    if nesting_depth(data) > MAX_JSON_DEPTH:
        raise BodyInvalid()
    try:
        return model.model_validate(data)
    except ValueError:  # pydantic's ValidationError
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
