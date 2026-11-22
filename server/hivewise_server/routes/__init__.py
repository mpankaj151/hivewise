"""The server's HTTP routes, one module per area, and what they share.

Each module lists its routes in `ROUTES`, which `build_app` registers. A handler is
`async def` and calls the store inline, never awaiting between store calls: the store sees
the event loop's one thread. It reads the context from `request.app.state.ctx`. A serving or
review route answers through `run_handler`, which keeps the order every JSON route runs in,
and `envelope`, the `data` envelope every serving answer is in. A human-only POST on one id
in its path answers through `run_path_handler`, which refuses a non-human first and answers a
malformed path id as an absent one (`path_id`); a human-only GET answers through
`run_read_handler`, which refuses a non-human the same way, and one on an item id in its path
through `run_path_read_handler`. The cookie-only HTML pages share `PAGE_CSP_HEADERS`,
`bearer_refused` and `read_form`.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Awaitable, Callable, Iterable, Sequence
from urllib.parse import parse_qs

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hivewise_core.errors import NotFound
from hivewise_core.ingest_context import audit
from hivewise_core.review_page import PAGE_CSP
from hivewise_core.schema import ITEM_ID_PATTERN
from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyInvalid, BodyTooLarge, ContentTypeError
from hivewise_server.handlers import human_person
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
# How many JSON values (objects, arrays and scalars alike; an object's keys are not values)
# a request body may hold. The largest legitimate body is a push batch: a member queues at
# most 200 items a batch (the harvester's PUSH_BATCH_ITEMS), and 200 generous items (a
# thousand-character claim, eight topics, ten sources) hold about 18,400 values, a plain
# item about 40. So 200,000 is over ten times a member's fullest batch, and twice the
# 92,000 values of MAX_PUSH_ITEMS generous items, a body past MAX_BODY_BYTES anyway. A body
# of empty objects or zeros as wide as MAX_BODY_BYTES allows holds over a million, and is
# refused before validation, canonicalisation or any key is read.
MAX_JSON_NODES = 200_000
# The cookie-only HTML pages (/enrol, /cli, /review) run nothing, load nothing, post only to
# this server and are never framed: core's one `PAGE_CSP`, which the local page shares.
PAGE_CSP_HEADERS = {"Content-Security-Policy": PAGE_CSP}


def json_shape(value: object, *, node_limit: int = MAX_JSON_NODES) -> tuple[int, int]:
    """(depth, values): how deep `value`'s objects and arrays nest (0 for a scalar, 1 for
    `{}` or `[]`), and how many JSON values it holds, every container and scalar counted
    once (an object's keys are names, not values).

    Walked without recursion and stacking containers only: a container's children are
    counted by its length, so no scalar ever gets a stack entry, no depth makes the walk fail
    and a wide flat body costs it one step. The walk stops once the count passes
    `node_limit`, answering the count so far (and the depth seen so far), so a body past the
    limit costs no more than the limit's worth of containers.
    """
    if not isinstance(value, dict | list):
        return 0, 1
    deepest, values = 0, 1
    stack: list[tuple[dict[object, object] | list[object], int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        deepest = max(deepest, depth)
        values += len(current)
        if values > node_limit:
            break
        children: Iterable[object] = current.values() if isinstance(current, dict) else current
        stack.extend((child, depth + 1) for child in children if isinstance(child, dict | list))
    return deepest, values


def nesting_depth(value: object) -> int:
    """How deep `value`'s objects and arrays nest: 0 for a scalar, 1 for `{}` or `[]`
    (`json_shape`'s depth, with no limit on the values walked)."""
    depth, _ = json_shape(value, node_limit=sys.maxsize)
    return depth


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


async def read_form(request: Request) -> dict[str, str]:
    """The posted URL-encoded form of a cookie-only HTML route: each field's last value, a
    field posted twice read as the query's are. A body that is not UTF-8 posts nothing; a
    body past MAX_BODY_BYTES is BodyTooLarge, unread (`read_body`)."""
    try:
        text = (await read_body(request)).decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    posted = parse_qs(text, keep_blank_values=True)
    return {name: values[-1] for name, values in posted.items()}


def bearer_refused(
    ctx: ServerContext, request: Request, *, action: str, related_id: str | None = None
) -> Response | None:
    """For a cookie-only HTML route, the 401 a request carrying an Authorization header is
    answered, which never falls back to the cookie: audited `action` as `anonymous` with
    `related_id`, outside any batch. None for any other request."""
    if "authorization" not in request.headers:
        return None
    audit(
        ctx.store,
        action=action,
        item_id=None,
        related_id=related_id,
        actor="anonymous",
        now=ctx.clock(),
    )
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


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
    included), holds more than MAX_JSON_NODES values or does not validate is BodyInvalid,
    which never carries the validator's message. Both limits are checked in one bounded walk
    (`json_shape`) before validation, so no route logic meets a body past either.
    """
    media_type = request.headers.get("content-type", "").partition(";")[0]
    if media_type.strip().lower() != "application/json":
        raise ContentTypeError()
    raw = await read_body(request)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError included
        raise BodyInvalid() from None
    depth, values = json_shape(data)
    if depth > MAX_JSON_DEPTH or values > MAX_JSON_NODES:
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


def _id_shaped(request: Request, name: str) -> str | None:
    """The path parameter `name` when it has an item id's shape (`ITEM_ID_PATTERN`), else
    None, so no other text a caller put in the path reaches the ids-only audit log."""
    value = request.path_params.get(name)
    if isinstance(value, str) and re.fullmatch(ITEM_ID_PATTERN, value):
        return value
    return None


def path_id(request: Request, name: str) -> str:
    """The path parameter `name`, an item, dispute or token id; NotFound for anything else
    (the answer an absent id gets), raised before any store call."""
    value = _id_shaped(request, name)
    if value is None:
        raise NotFound("not found")
    return value


def _human(ctx: ServerContext, caller: Caller, action: str, related_id: str | None) -> str:
    """`human_person` in its own acting block, which holds no await, so a refusal's audit row
    carries the caller's on-behalf-of stamp."""
    with caller.acting(ctx.store):
        return human_person(ctx, caller, action, related_id=related_id)


async def run_handler[M: BaseModel](
    request: Request,
    model: type[M],
    handler: Callable[[ServerContext, Caller, M], Result],
    *,
    status_code: int = 200,
    human_action: str | None = None,
) -> Response:
    """Answer `request` with `handler`'s result, in the one order every route keeps: resolve
    the caller (its own reads and audits run here), read the body as `model` (the only
    await), then call the handler inside the caller's one acting block, which no await
    interrupts, so no other request runs under its on-behalf-of stamp.

    With `human_action`, the route is human-only: anyone but a person in person is refused
    `humans_only` (audited `refused_<human_action>`) right after the caller is resolved,
    before the body is read."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    if human_action is not None:
        _human(ctx, caller, human_action, None)
    args = await json_body(request, model)
    with caller.acting(ctx.store):
        result = handler(ctx, caller, args)
    return envelope(result, status_code=status_code)


async def run_read_handler(
    request: Request,
    handler: Callable[[ServerContext, Caller, str], Result],
    *,
    human_action: str,
) -> Response:
    """Answer a human-only GET with `handler(ctx, caller, person)`'s result: resolve the
    caller; refuse anyone but a person in person `humans_only`, audited
    `refused_<human_action>`, in its own acting block; then call the handler in the caller's
    one acting block. A GET has no body, so nothing is awaited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    person = _human(ctx, caller, human_action, None)
    with caller.acting(ctx.store):
        result = handler(ctx, caller, person)
    return envelope(result)


async def run_path_handler[M: BaseModel](
    request: Request,
    model: type[M],
    handler: Callable[[ServerContext, Caller, str, str, M], Result],
    *,
    param: str,
    human_action: str,
    status_code: int = 200,
) -> Response:
    """Answer a human-only POST on the id in path parameter `param` with `handler`'s result,
    in a fixed order: resolve the caller; refuse anyone but a person in person `humans_only`,
    audited `refused_<human_action>` naming the path id only when it has an id's shape, in
    its own acting block; answer a path id without that shape as an absent one (`path_id`);
    read the body as `model` (the only await); then call `handler(ctx, caller, person, id,
    args)` in the caller's one acting block. A handler makes no human check of its own."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    person = _human(ctx, caller, human_action, _id_shaped(request, param))
    target = path_id(request, param)
    args = await json_body(request, model)
    with caller.acting(ctx.store):
        result = handler(ctx, caller, person, target, args)
    return envelope(result, status_code=status_code)


async def run_path_read_handler(
    request: Request,
    handler: Callable[[ServerContext, Caller, str, str], Result],
    *,
    param: str,
    human_action: str,
) -> Response:
    """Answer a human-only GET on the item id in path parameter `param` with
    `handler(ctx, caller, person, id)`'s result, in `run_path_handler`'s order without a body:
    resolve the caller; refuse anyone but a person in person `humans_only`, audited
    `refused_<human_action>` naming the path id only when it has an item id's shape, in its
    own acting block; answer a path id without that shape as an absent one (`path_id`); then
    call the handler in the caller's one acting block. A GET has no body, so nothing is
    awaited. `path_id` admits an item id's shape only, so a person id is no `param` here."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    person = _human(ctx, caller, human_action, _id_shaped(request, param))
    target = path_id(request, param)
    with caller.acting(ctx.store):
        result = handler(ctx, caller, person, target)
    return envelope(result)
