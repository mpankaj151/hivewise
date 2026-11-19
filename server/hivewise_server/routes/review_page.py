"""The server's review page for source owners and reviewers: GET /review, and the forms it
posts to POST /review/accept, /review/reject, /review/sources/opt-in, /review/sources/opt-out
and /review/sources/dismiss (spec Architecture > Review: "server web page for source owners").

The page lists the signed-in person's reviewable queue (`handlers.review_list`), drawn by
core's `render_review_page`; then each source they see (`handlers.sources_list`), with, for
its owner, where its text goes and the opt-in or opt-out form; then the needs-review chunks
they review (`handlers.needs_review_list`). It accepts and rejects; it does not edit.

A bearer is not a sign-in: every route reads the session cookie alone and answers a request
carrying an Authorization header 401, audited `refused_review_page`, as `/enrol` does. A form
POST resolves its caller first, so `session_person` refuses one from another origin `csrf`;
then reads the URL-encoded form (the only await); then refuses text holding U+0000 (400
`ValueError`) and a `csrf` field that is not an unexpired `review` value sealed for this
person (403 `csrf`), each audited `refused_review_page` with ids only, outside any batch;
then runs its handler in the caller's one acting block and sends the browser back to
`/review?done=<code>`, whose text is only `DONE_MESSAGES`'. Every response carries
`PAGE_HEADERS`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from hivewise_core.config import EmbedConfig, RoleConfig
from hivewise_core.errors import NotAuthorised, NotFound, StoreError
from hivewise_core.ingest_context import WriteOutcome, audit
from hivewise_core.records import NeedsReviewChunk
from hivewise_core.review import AcceptReport
from hivewise_core.review_page import form_open, hidden_field, render_review_page, safe
from hivewise_core.sources import SOURCE_TEXT_ROLES
from hivewise_core.wire import SourceStatus
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyTooLarge, json_error
from hivewise_server.handlers import (
    AcceptArgs,
    ChunkRefArgs,
    RejectArgs,
    SourceRefArgs,
    holds_nul,
)
from hivewise_server.principals import Caller, resolve_caller, session_person
from hivewise_server.routes import Handler, RouteSpec, ctx_of, read_body
from hivewise_server.routes.enrol import _HEADERS
from hivewise_server.session import seal, unseal

# How long the page's forms may wait for a click.
REVIEW_TTL = timedelta(minutes=60)
# The page runs nothing, loads nothing, posts only here, is never framed or kept. Never
# `no-referrer`: under it a browser sends `Origin: null` on the page's own form POSTs (Fetch,
# "append a request `Origin` header"), which `session_person`'s CSRF rule refuses.
# `same-origin` keeps the page's origin on a same-origin POST and sends no referrer to any
# other origin.
PAGE_HEADERS = {**_HEADERS, "Cache-Control": "no-store", "Referrer-Policy": "same-origin"}
BASE = "/review"
REFUSED = "refused_review_page"
# The roles that see a source's text in the harvest; the rest of SOURCE_TEXT_ROLES read its
# candidates and accepted items later.
_HARVEST_ROLES = ("extract", "redact", "screen")
_LATER_ROLES = tuple(role for role in SOURCE_TEXT_ROLES if role not in _HARVEST_ROLES)
_OPTING_IN = (
    "Opting in lets the server read this source on its schedule. What it extracts waits here "
    "for you or your delegate; nothing is shared until one of you accepts it."
)
_NEEDS_REVIEW = (
    "These chunks could not be extracted. Read them, add what matters with kb add, and "
    "dismiss them."
)
_ACCEPTED = frozenset(
    {WriteOutcome.WRITTEN, WriteOutcome.MERGED, WriteOutcome.NOOP, WriteOutcome.QUEUED}
)
_REFUSED_OUTCOMES = frozenset({WriteOutcome.REJECTED, WriteOutcome.BLOCKED})

# A form's fields as posted, the last value of a field posted twice.
Form = dict[str, str]
# What a form POST does, in the caller's acting block: the `done` code it answers.
Act = Callable[[ServerContext, Caller, Form], str]


def _with_page_headers(handler: Handler) -> Handler:
    """`handler`, answering any exception it raises through the error mapping, with
    `PAGE_HEADERS` on every response."""

    async def endpoint(request: Request) -> Response:
        try:
            response = await handler(request)
        except Exception as exc:
            response = json_error(exc)
        response.headers.update(PAGE_HEADERS)
        return response

    return endpoint


def _refused(ctx: ServerContext, actor: str, error: str, *, status: int) -> JSONResponse:
    """Audit `refused_review_page`, outside any batch, then answer `{"error": error}`."""
    audit(ctx.store, action=REFUSED, item_id=None, related_id=None, actor=actor, now=ctx.clock())
    return JSONResponse({"error": error}, status_code=status)


def _bearer_refused(ctx: ServerContext, request: Request) -> Response | None:
    """The 401 for a request carrying an Authorization header, which never falls back to the
    cookie; None for any other request."""
    if "authorization" not in request.headers:
        return None
    return _refused(ctx, "anonymous", "unauthenticated", status=401)


async def _form(request: Request) -> Form:
    """The posted URL-encoded form; a body that is not UTF-8 posts nothing. A body past
    MAX_BODY_BYTES is BodyTooLarge, unread (`read_body`)."""
    try:
        text = (await read_body(request)).decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    posted = parse_qs(text, keep_blank_values=True)
    return {name: values[-1] for name, values in posted.items()}


def _host(url: str) -> str:
    """The host a role's base URL names: never its user info or port."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return "(unknown host)" if host is None else host


def _role_line(role: str, settings: EmbedConfig | RoleConfig) -> str:
    if settings.provider == "fake":
        line = f"{role}: offline rules, no text leaves the server"
    else:
        line = f"{role}: {settings.provider} model {settings.model} at {_host(settings.base_url)}"
    return f"<li>{safe(line)}</li>"


def _roles(ctx: ServerContext, roles: tuple[str, ...]) -> str:
    models = ctx.config.models
    lines = "\n".join(_role_line(role, getattr(models, role)) for role in roles)
    return f"<ul>\n{lines}\n</ul>"


def _state_line(status: SourceStatus) -> str:
    """The first that applies; a removed source's is answered before this is asked."""
    if not status.opted_in:
        return "not opted in"
    if status.ready == "config_changed":
        return "needs a new opt-in"
    if status.ready is not None:
        return f"not ready: {status.ready}"
    if status.paused is not None:
        return f"paused: {status.paused}"
    return "opted in"


def _source_form(status: SourceStatus, csrf: str, *, opt_in: bool) -> list[str]:
    if opt_in:
        return [
            form_open(f"{BASE}/sources/opt-in"),
            hidden_field("source", status.name),
            hidden_field("digest", status.digest),
            hidden_field("csrf", csrf),
            '<p><button type="submit">Opt in</button></p>',
            "</form>",
        ]
    return [
        form_open(f"{BASE}/sources/opt-out"),
        hidden_field("source", status.name),
        hidden_field("csrf", csrf),
        '<p><button type="submit">Opt out</button></p>',
        "</form>",
    ]


def _what_opting_in_means(ctx: ServerContext, status: SourceStatus) -> list[str]:
    excerpts = "Excerpts are kept with each item." if status.excerpts else "Excerpts are not kept."
    if status.options:
        options = "\n".join(
            f"<li>{safe(key)}: {safe(status.options[key])}</li>" for key in sorted(status.options)
        )
        reads = ["<p>It reads:</p>", f"<ul>\n{options}\n</ul>"]
    else:
        reads = ["<p>It reads: what the connector is configured with.</p>"]
    return [
        f"<p>{_OPTING_IN}</p>",
        "<p>After deterministic redaction, text from this source is sent to:</p>",
        _roles(ctx, _HARVEST_ROLES),
        "<p>Its candidates and accepted items are also read by:</p>",
        _roles(ctx, _LATER_ROLES),
        f"<p>{excerpts}</p>",
        *reads,
    ]


def _source(ctx: ServerContext, caller: Caller, status: SourceStatus, csrf: str) -> str:
    owner = caller.person_id is not None and status.owner == caller.person_id
    parts = ["<section>", f"<h2>Source {safe(status.name)}</h2>"]
    if status.connector == "(removed)":
        parts.append("<p>removed from kb.toml</p>")
        if owner:
            parts += _source_form(status, csrf, opt_in=False)
        return "\n".join([*parts, "</section>"])
    parts += [
        f"<p>scope: {safe(status.scope)}</p>",
        f"<p>connector: {safe(status.connector)}</p>",
        f"<p>delegate: {safe(status.delegate or 'none')}</p>",
        f"<p>{safe(_state_line(status))}</p>",
    ]
    if owner:
        parts += _what_opting_in_means(ctx, status)
        opt_in = not status.opted_in or status.ready == "config_changed"
        parts += _source_form(status, csrf, opt_in=opt_in)
    return "\n".join([*parts, "</section>"])


def _sources_section(ctx: ServerContext, caller: Caller, csrf: str) -> str:
    statuses = handlers.sources_list(ctx, caller)
    return "\n".join(_source(ctx, caller, status, csrf) for status in statuses)


def _chunk(chunk: NeedsReviewChunk, csrf: str) -> str:
    flagged = ["<p>flagged</p>"] if chunk.flagged else []
    return "\n".join(
        [
            "<li>",
            f"<p>source: {safe(chunk.source)}</p>",
            f"<p>link: {safe(chunk.link)}</p>",
            f"<p>chunk: {safe(str(chunk.chunk_index))}</p>",
            *flagged,
            f"<p>{safe(chunk.text)}</p>",
            form_open(f"{BASE}/sources/dismiss"),
            hidden_field("chunk", chunk.id),
            hidden_field("csrf", csrf),
            '<p><button type="submit">Dismiss</button></p>',
            "</form>",
            "</li>",
        ]
    )


def _needs_review_section(ctx: ServerContext, caller: Caller, csrf: str) -> str:
    chunks = handlers.needs_review_list(ctx, caller)
    if not chunks:
        return ""
    items = "\n".join(_chunk(chunk, csrf) for chunk in chunks)
    return f"<section>\n<p>{_NEEDS_REVIEW}</p>\n<ul>\n{items}\n</ul>\n</section>"


async def review_page(request: Request) -> Response:
    """GET /review?done=: the signed-in person's review page; without a session, the
    browser is sent to sign in and come back."""
    ctx = ctx_of(request)
    refused = _bearer_refused(ctx, request)
    if refused is not None:
        return refused
    if session_person(request, ctx) is None:
        return RedirectResponse("/auth/login?" + urlencode({"next": BASE}), status_code=302)
    caller = resolve_caller(request, ctx=ctx)
    with caller.acting(ctx.store):
        csrf = seal(
            {"person_id": caller.person_id},
            secret=ctx.session_secret,
            now=ctx.clock(),
            ttl=REVIEW_TTL,
            purpose="review",
        )
        page = render_review_page(
            handlers.review_list(ctx, caller),
            csrf=csrf,
            base=BASE,
            heading="Review",
            done=request.query_params.get("done"),
            sections=[
                _sources_section(ctx, caller, csrf),
                _needs_review_section(ctx, caller, csrf),
            ],
        )
    return HTMLResponse(page)


async def _posted(request: Request, act: Act) -> Response:
    """Answer one of the page's form POSTs with `act`, in the order the module docstring
    gives."""
    ctx = ctx_of(request)
    refused = _bearer_refused(ctx, request)
    if refused is not None:
        return refused
    caller = resolve_caller(request, ctx=ctx)
    try:
        form = await _form(request)
    except BodyTooLarge:
        return _refused(ctx, caller.actor, "body_too_large", status=413)
    if holds_nul([*form, *form.values()]):
        return _refused(ctx, caller.actor, "ValueError", status=400)
    sealed = unseal(
        form.get("csrf", ""), secret=ctx.session_secret, now=ctx.clock(), purpose="review"
    )
    if sealed is None or caller.person_id is None or sealed.get("person_id") != caller.person_id:
        return _refused(ctx, caller.actor, "csrf", status=403)
    with caller.acting(ctx.store):
        done = act(ctx, caller, form)
    return RedirectResponse(f"{BASE}?" + urlencode({"done": done}), status_code=303)


def accepted_code(report: AcceptReport) -> str:
    """The `done` code of an accept: `accepted` when anything was written or merged, else
    why not, the first that applies."""
    outcomes = [result.outcome for result in report.written]
    if any(outcome in _ACCEPTED for outcome in outcomes):
        return "accepted"
    refused = [result for result in report.written if result.outcome in _REFUSED_OUTCOMES]
    if refused:
        if all(result.reason == "tombstone" for result in refused):
            return "refused_tombstone"
        return "refused"
    if report.skipped_flagged:
        return "skipped_flagged"
    if report.not_current:
        return "not_current"
    if report.stopped is not None:
        return "stopped"
    return "not_found"


def _accept(ctx: ServerContext, caller: Caller, form: Form) -> str:
    args = AcceptArgs(targets=[form.get("document", "")], include_flagged="include_flagged" in form)
    return accepted_code(handlers.review_accept(ctx, caller, args))


def _reject(ctx: ServerContext, caller: Caller, form: Form) -> str:
    discarded = handlers.review_reject(ctx, caller, RejectArgs(item_ids=[form.get("item", "")]))
    return "rejected" if discarded else "not_found"


def _source_act(
    ctx: ServerContext,
    caller: Caller,
    fields: dict[str, str],
    act: Callable[[ServerContext, Caller, SourceRefArgs], SourceStatus],
    done: str,
) -> str:
    """`done` once `act` has run on `fields` as `SourceRefArgs`; `not_found` for fields the
    args refuse, a source the caller may not act on and an unknown one alike; `changed` for
    any other store refusal, such as a digest that is no longer the source's."""
    try:
        act(ctx, caller, SourceRefArgs.model_validate(fields))
    except (ValidationError, NotFound, NotAuthorised):
        return "not_found"
    except StoreError:
        return "changed"
    return done


def _opt_in(ctx: ServerContext, caller: Caller, form: Form) -> str:
    # A digest left out is "", which no digest is: the args refuse it.
    fields = {"name": form.get("source", ""), "digest": form.get("digest", "")}
    return _source_act(ctx, caller, fields, handlers.source_opt_in, "opted_in")


def _opt_out(ctx: ServerContext, caller: Caller, form: Form) -> str:
    fields = {"name": form.get("source", "")}
    return _source_act(ctx, caller, fields, handlers.source_opt_out, "opted_out")


def _dismiss(ctx: ServerContext, caller: Caller, form: Form) -> str:
    try:
        args = ChunkRefArgs(chunk=form.get("chunk", ""))
    except ValidationError:
        return "not_found"
    return "dismissed" if handlers.needs_review_dismiss(ctx, caller, args) else "not_found"


def _route(act: Act) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        return await _posted(request, act)

    return endpoint


ROUTES: list[RouteSpec] = [
    (path, methods, _with_page_headers(handler))
    for path, methods, handler in [
        (BASE, ["GET"], review_page),
        (f"{BASE}/accept", ["POST"], _route(_accept)),
        (f"{BASE}/reject", ["POST"], _route(_reject)),
        (f"{BASE}/sources/opt-in", ["POST"], _route(_opt_in)),
        (f"{BASE}/sources/opt-out", ["POST"], _route(_opt_out)),
        (f"{BASE}/sources/dismiss", ["POST"], _route(_dismiss)),
    ]
]
