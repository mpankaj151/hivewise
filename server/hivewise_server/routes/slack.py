"""The Slack app's routes: `/slack/events`, `/slack/commands` and `/slack/interactions`.

Each answers 404 while the app is off. Otherwise it reads the raw body (the only await), and
refuses it 401, audited `refused_slack_request` as `anonymous` with no ids, unless Slack's
signature over it verifies within five minutes of the server's clock (`verified`): until then
nothing is parsed, no other store row is read and no call is made. A verified body is read
by its reader; anything that is not what Slack sends is acknowledged, 200 with an empty body,
and ignored. A request from another workspace is acknowledged and ignored too.

What each request does after its acknowledgement runs in a `background` task.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hivewise_core.ingest_context import audit
from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyTooLarge
from hivewise_server.routes import RouteSpec, ctx_of, read_body
from hivewise_server.slack.app import SlackApp, same_workspace, verified
from hivewise_server.slack.payloads import UrlVerification, read_command, read_event
from hivewise_server.slack.replies import ephemeral, usage

TIMESTAMP_HEADER = "x-slack-request-timestamp"
SIGNATURE_HEADER = "x-slack-signature"

logger = logging.getLogger("hivewise_server")


def background(job: Callable[[], None]) -> BackgroundTask:
    """A task that runs `job` after the acknowledgement is sent. It awaits nothing, so the
    store sees the event loop's one thread; any Exception is logged by its type alone."""

    async def run() -> None:
        try:
            job()
        except Exception as exc:  # the acknowledgement is sent: nothing else can report it
            logger.error("slack job failed: %s", type(exc).__name__)

    return BackgroundTask(run)


def _acknowledged() -> Response:
    """200 with an empty body: received, nothing to show."""
    return Response(status_code=200)


def _refused(ctx: ServerContext) -> Response:
    """A request that is not Slack's: audited as anonymous, outside any batch, then 401."""
    audit(
        ctx.store,
        action="refused_slack_request",
        item_id=None,
        actor="anonymous",
        now=ctx.clock(),
    )
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


async def _slack_body(request: Request) -> tuple[ServerContext, SlackApp, bytes] | Response:
    """The context, the app and the verified raw body; or the answer that ends the request:
    404 while the app is off, 401 for a body too large or not signed by Slack in time."""
    ctx = ctx_of(request)
    app = ctx.slack
    if app is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await read_body(request)
    except BodyTooLarge:
        return _refused(ctx)
    if not verified(
        app.signing_secret,
        timestamp=request.headers.get(TIMESTAMP_HEADER),
        signature=request.headers.get(SIGNATURE_HEADER),
        body=body,
        now=ctx.clock(),
    ):
        return _refused(ctx)
    return ctx, app, body


async def events(request: Request) -> Response:
    """POST /slack/events: Slack's URL check is answered with its challenge."""
    got = await _slack_body(request)
    if isinstance(got, Response):
        return got
    _, _, body = got
    event = read_event(body)
    if isinstance(event, UrlVerification):
        return JSONResponse({"challenge": event.challenge})
    return _acknowledged()


async def commands(request: Request) -> Response:
    """POST /slack/commands: a command from this workspace is shown how to use the app."""
    got = await _slack_body(request)
    if isinstance(got, Response):
        return got
    ctx, app, body = got
    command = read_command(body)
    if command is None or not same_workspace(app, command.team_id):
        return _acknowledged()
    return ephemeral(usage(ctx, app))


async def interactions(request: Request) -> Response:
    """POST /slack/interactions: acknowledged."""
    got = await _slack_body(request)
    if isinstance(got, Response):
        return got
    return _acknowledged()


ROUTES: list[RouteSpec] = [
    ("/slack/events", ["POST"], events),
    ("/slack/commands", ["POST"], commands),
    ("/slack/interactions", ["POST"], interactions),
]
