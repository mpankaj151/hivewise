"""The Slack app's routes: `/slack/events`, `/slack/commands` and `/slack/interactions`.

Each answers 404 while the app is off. Otherwise it reads the raw body (the only await), and
refuses it 401, audited `refused_slack_request` as `anonymous` with no ids and logged as the
one WARNING line `slack request refused (<route>)`, unless Slack's signature over it verifies
within five minutes of the server's clock (`verified`): until then nothing is parsed, no
other store row is read and no call is made. A verified body is read by its reader; anything
that is not what Slack sends is acknowledged, 200 with an empty body, and ignored. A request
from another workspace is acknowledged and ignored too.

A person's mention of the app is acknowledged once per event id and answered afterwards,
in its thread only when the channel rule allows (`answer_mention`).

A pressed button is acknowledged and acted on afterwards, as the person the presser's
Slack id is linked to then (`act`).

What each request does after its acknowledgement runs in a `background` task, wrapped in
`reporting`, so a job that raises tells the person `FAILED`. A command holding a link code
anywhere (`/kb link <code>` among them) and the usage text are answered in the HTTP response
instead: linking is one store batch. A question is acknowledged with `LOOKING` and answered
privately afterwards, as the person the typist's Slack id is linked to then.

GET `/slack/link` is the signed-in page that shows a member their link code.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from urllib.parse import urlencode

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from hivewise_core.identities import person_for_slack_user, slack_address
from hivewise_core.ingest_context import audit
from hivewise_core.questions import QUESTION_MAX
from hivewise_core.records import Person
from hivewise_core.sanitize import one_line_safe
from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyTooLarge
from hivewise_server.principals import session_person
from hivewise_server.routes import PAGE_CSP_HEADERS, RouteSpec, ctx_of, read_body
from hivewise_server.routes.enrol import _escape
from hivewise_server.slack.answering import act, answer_command, answer_mention
from hivewise_server.slack.app import SlackApp, same_workspace, verified
from hivewise_server.slack.link import Codes, codes_in, issue_code, redeem_codes, redeemed_text
from hivewise_server.slack.payloads import (
    Command,
    UrlVerification,
    read_block_action,
    read_command,
    read_event,
)
from hivewise_server.slack.replies import (
    CODE_REFUSED,
    FAILED,
    LOOKING,
    TOO_LONG,
    UNUSABLE,
    ephemeral,
    not_linked,
    plain,
    post_private,
    usage,
)

TIMESTAMP_HEADER = "x-slack-request-timestamp"
SIGNATURE_HEADER = "x-slack-signature"
EVENTS = "/slack/events"
COMMANDS = "/slack/commands"
INTERACTIONS = "/slack/interactions"

logger = logging.getLogger("hivewise_server")

_LINK_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Link your Slack account</title></head>
<body>
<h1>Link your Slack account</h1>
<p>signed in as {name} ({person_id})</p>
<p>{linked}</p>
<p>Your link code, valid for 10 minutes: <code id="slack-code">{code}</code></p>
<p>in Slack, type: {command} link {code}</p>
<p>if you did not open this page to link Slack, close it</p>
</body>
</html>
"""


def background(job: Callable[[], None]) -> BackgroundTask:
    """A task that runs `job` after the acknowledgement is sent. It awaits nothing, so the
    store sees the event loop's one thread; any Exception is logged by its type alone."""

    async def run() -> None:
        try:
            job()
        except Exception as exc:  # the acknowledgement is sent: nothing else can report it
            logger.error("slack job failed: %s", type(exc).__name__)

    return BackgroundTask(run)


def reporting(
    app: SlackApp, *, user: str, channel: str, job: Callable[[], None]
) -> Callable[[], None]:
    """`job`, which on any Exception first tells `user` privately in `channel` that it failed
    (`FAILED`), then raises it again for `background` to log by its type."""

    def run() -> None:
        try:
            job()
        except Exception:
            post_private(app, user=user, channel=channel, message=plain(FAILED))
            raise

    return run


def _acknowledged() -> Response:
    """200 with an empty body: received, nothing to show."""
    return Response(status_code=200)


def _refused(ctx: ServerContext, route: str) -> Response:
    """A request that is not Slack's: audited as anonymous, outside any batch, and logged as
    one fixed WARNING line naming `route` (a route path of ROUTES, never the request's) and no
    header, body, signature or timestamp value (ruling T14-1); then 401."""
    audit(
        ctx.store,
        action="refused_slack_request",
        item_id=None,
        actor="anonymous",
        now=ctx.clock(),
    )
    logger.warning("slack request refused (%s)", route)
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


async def _slack_body(
    request: Request, route: str
) -> tuple[ServerContext, SlackApp, bytes] | Response:
    """The context, the app and the verified raw body of a request to `route`; or the answer
    that ends the request: 404 while the app is off, 401 for a body too large or not signed
    by Slack in time."""
    ctx = ctx_of(request)
    app = ctx.slack
    if app is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await read_body(request)
    except BodyTooLarge:
        return _refused(ctx, route)
    if not verified(
        app.signing_secret,
        timestamp=request.headers.get(TIMESTAMP_HEADER),
        signature=request.headers.get(SIGNATURE_HEADER),
        body=body,
        now=ctx.clock(),
    ):
        return _refused(ctx, route)
    return ctx, app, body


async def events(request: Request) -> Response:
    """POST /slack/events: Slack's URL check is answered with its challenge. A person's
    mention of the app from this workspace, delivered for the first time (`first_delivery`
    of its event id; the retry headers are not read), is acknowledged and answered
    afterwards (`answer_mention`); a repeat, or another workspace's, is acknowledged and
    nothing runs."""
    got = await _slack_body(request, EVENTS)
    if isinstance(got, Response):
        return got
    ctx, app, body = got
    event = read_event(body)
    if isinstance(event, UrlVerification):
        return JSONResponse({"challenge": event.challenge})
    if event is None or not same_workspace(app, event.team_id):
        return _acknowledged()
    if not app.first_delivery(event.event_id):
        return _acknowledged()
    mention = event
    job = functools.partial(answer_mention, ctx, app, mention)
    reported = reporting(app, user=mention.user, channel=mention.channel, job=job)
    return Response(status_code=200, background=background(reported))


def _redeemed(ctx: ServerContext, command: Command, found: Codes) -> Response:
    """A command holding a sealed value's MAC anywhere, among any words (rulings T8-2 and
    FR-1): every code in it redeemed for the Slack user who typed it (`redeem_codes`), and
    what that did, in the response. The text is never asked, so no code reaches a model,
    button, log or audit row."""
    return ephemeral(redeemed_text(ctx, redeem_codes(ctx, found, command.user_id)))


def _link(ctx: ServerContext) -> Response:
    """`link` with no link code in the text: refused without redeeming anything, audited
    `refused_link_slack` as `anonymous` with no ids, outside any batch."""
    audit(
        ctx.store,
        action="refused_link_slack",
        item_id=None,
        actor="anonymous",
        now=ctx.clock(),
    )
    return ephemeral(CODE_REFUSED.format(url=ctx.public_url))


async def commands(request: Request) -> Response:
    """POST /slack/commands, from this workspace, in this order, every decision taken from
    the cleaned text (`one_line_safe`): raw or cleaned text holding a sealed value's MAC
    anywhere (`codes_in`) links the typist with every code in it and is never asked; text
    holding U+0000 is UNUSABLE; a first word,
    compared casefolded, `link` with no code is refused; no text or `help` shows how to
    use the app; a typist whose Slack id is linked to no one is told how to link and nothing
    else; a question past QUESTION_MAX characters is TOO_LONG; any other is acknowledged
    LOOKING and answered privately afterwards (`answer_command`), as the person the typist's
    Slack id is linked to when that job runs."""
    got = await _slack_body(request, COMMANDS)
    if isinstance(got, Response):
        return got
    ctx, app, body = got
    command = read_command(body)
    if command is None or not same_workspace(app, command.team_id):
        return _acknowledged()
    question = one_line_safe(command.text)
    found = codes_in(ctx, command.text, question)
    if found.seen:
        return _redeemed(ctx, command, found)
    if "\x00" in command.text:
        return ephemeral(UNUSABLE)
    first = question.split(" ")[0].casefold()
    if first == "link":
        return _link(ctx)
    if not question or first == "help":
        return ephemeral(usage(ctx, app))
    person = person_for_slack_user(ctx.store.list_persons(), command.user_id)
    if person is None:
        return ephemeral(not_linked(ctx, app))
    if len(question) > QUESTION_MAX:
        return ephemeral(TOO_LONG)
    # The job reads the typist's link again when it runs (ruling T7-2): this check only
    # answers an unlinked typist at once.
    job = functools.partial(
        answer_command,
        ctx,
        app,
        slack_user=command.user_id,
        channel=command.channel_id,
        question=question,
    )
    reported = reporting(app, user=command.user_id, channel=command.channel_id, job=job)
    return ephemeral(LOOKING, background=background(reported))


async def interactions(request: Request) -> Response:
    """POST /slack/interactions: a pressed button from this workspace is acknowledged, 200
    with an empty body, and acted on afterwards for the person the presser's Slack id is
    linked to then (`act`); anything else is acknowledged and nothing runs."""
    got = await _slack_body(request, INTERACTIONS)
    if isinstance(got, Response):
        return got
    ctx, app, body = got
    pressed = read_block_action(body)
    if pressed is None or not same_workspace(app, pressed.team_id):
        return _acknowledged()
    job = functools.partial(act, ctx, app, pressed)
    reported = reporting(app, user=pressed.user, channel=pressed.channel, job=job)
    return Response(status_code=200, background=background(reported))


def _link_page(ctx: ServerContext, app: SlackApp, person: Person) -> str:
    """The page showing `person` a new link code and their linked Slack account, every value
    escaped."""
    address = slack_address(person)
    linked_at = person.identities.slack_linked_at
    if address is None or linked_at is None:
        linked = "linked Slack account: none"
    else:
        linked = f"linked Slack account: {address} since {linked_at.isoformat()}"
    values = {
        "name": person.display_name,
        "person_id": person.person_id,
        "linked": linked,
        "code": issue_code(ctx, person),
        "command": app.config.command,
    }
    return _LINK_PAGE.format(**{name: _escape(value) for name, value in values.items()})


async def link_page(request: Request) -> Response:
    """GET /slack/link: the signed-in person's link code, valid for SLACK_CODE_TTL.

    404 while the app is off. A request carrying an Authorization header is 400
    `session_only`, the cookie unread: a bearer is not a sign-in. Without a session the
    browser signs in and comes back here. The page runs nothing and is never cached; the code
    is audited `issue_slack_code` for the person, with no part of it.
    """
    ctx = ctx_of(request)
    app = ctx.slack
    if app is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if "authorization" in request.headers:
        return JSONResponse({"error": "session_only"}, status_code=400)
    person = session_person(request, ctx)
    if person is None:
        return RedirectResponse(
            "/auth/login?" + urlencode({"next": "/slack/link"}), status_code=302
        )
    page = _link_page(ctx, app, person)
    audit(
        ctx.store,
        action="issue_slack_code",
        item_id=None,
        actor=person.person_id,
        related_id=None,
        now=ctx.clock(),
    )
    return HTMLResponse(page, headers={**PAGE_CSP_HEADERS, "Cache-Control": "no-store"})


ROUTES: list[RouteSpec] = [
    (EVENTS, ["POST"], events),
    (COMMANDS, ["POST"], commands),
    (INTERACTIONS, ["POST"], interactions),
    ("/slack/link", ["GET"], link_page),
]
