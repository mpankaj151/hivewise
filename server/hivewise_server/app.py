"""The server application: one Starlette app built from the MCP SDK's MCPServer, so the
streamable HTTP transport at /mcp and the HTTP routes share one process, one lifespan and one
authentication middleware.

/mcp is stateless and answers JSON, so every request stands alone and the in-process test
transport needs no event stream. No OAuth protected-resource metadata is published: an MCP
client is never led to run OAuth and present the person's own access token; members register
agents with tokens of their own.

The middleware verifies a bearer on every route, /mcp and ours alike; a route or a tool
resolves the verified bearer, or the session cookie, to its caller through `resolve_caller`,
which also applies a bot's suspension, an on-behalf-of grant and a revocation since the
verifier ran. The six tools at /mcp and the serving routes call the same `handlers`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.errors import HivewiseError
from hivewise_core.feedback import FeedbackResult
from hivewise_core.ingest_context import audit
from hivewise_core.questions import AskResult
from hivewise_core.schema import Kind
from hivewise_core.serving import ANSWER_K_MAX, AddResult, Answer, Brief, Citation
from hivewise_core.store import SEARCH_MAX
from hivewise_core.tool_args import INSTRUCTIONS, AsOfArg, ProjectArg, ScopeArg
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.errors import json_error, tool_error
from hivewise_server.handlers import (
    AddArgs,
    AnswerArgs,
    AskArgs,
    BriefArgs,
    FeedbackArgs,
    SearchArgs,
)
from hivewise_server.identity import sign_in
from hivewise_server.oidc import OidcError
from hivewise_server.principals import Caller, Unauthenticated, resolve_caller
from hivewise_server.routes import (
    Handler,
    auth,
    cli,
    disputes,
    enrol,
    held,
    items,
    keys,
    notices,
    persons,
    push,
    questions,
    review,
    review_page,
    serving,
    slack,
    sources,
    status,
    tokens,
    tombstones,
)
from hivewise_server.tokens import TOKEN_PREFIX, authenticate_token, parse_token

logger = logging.getLogger("hivewise_server")


class HivewiseTokenVerifier:
    """The bearer middleware's verifier: an agent or bot token, or a person's OIDC token.

    A verified bearer's claims name its kind, which `resolve_caller` reads. A refused bearer
    is audited first, naming at most a stored token's id, never any part of the presented
    text. A bearer the server could not judge, because the store or the issuer's discovery or
    JWKS failed (or a bug), is refused too, but logged by its type or fixed reason word
    instead, never by message or token. Nothing raises: the middleware answers either 401.
    """

    def __init__(self, ctx: ServerContext) -> None:
        self._ctx = ctx

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            if token.startswith(TOKEN_PREFIX):
                return self._agent_or_bot(token)
            return self._person(token)
        except Exception as exc:  # a failing store read or audit write included: never a 500
            logger.warning("bearer not verified: %s", type(exc).__name__)
            return None

    def _agent_or_bot(self, token: str) -> AccessToken | None:
        ctx = self._ctx
        record = authenticate_token(ctx.store, token, now=ctx.clock())
        if record is None:
            parsed = parse_token(token)
            if parsed is not None and ctx.store.get_token(parsed[0]) is not None:
                # Revoked, or a secret whose hash is not the stored one.
                self._refuse("refused_token", actor=f"token:{parsed[0]}", token_id=parsed[0])
            else:
                self._refuse("refused_token", actor="anonymous", token_id=None)
            return None
        return AccessToken(
            token=token,
            client_id=f"token:{record.token_id}",
            scopes=[],
            subject=record.person_id,
            claims={
                "kind": "agent" if record.kind == "person" else "bot",
                "token_id": record.token_id,
            },
        )

    def _person(self, token: str) -> AccessToken | None:
        ctx = self._ctx
        try:
            claims = ctx.oidc.verify(token)
        except OidcError as exc:
            if exc.reason != "token":
                # The issuer's discovery or JWKS is out of reach: no verdict on the bearer.
                logger.warning("bearer not verified: oidc %s", exc.reason)
                return None
            self._refuse("refused_bearer", actor="anonymous", token_id=None)
            return None
        # sign_in refuses nothing verify passed (Claims keeps sub non-empty, so the person
        # record always builds): a failure here is the store's, logged by verify_token. It
        # runs outside any batch, since sign_in runs its own.
        person = sign_in(ctx.store, claims, admin_emails=ctx.server.admin_emails, now=ctx.clock())
        return AccessToken(
            token=token,
            client_id=ctx.oidc.config.client_id,
            scopes=[],
            subject=person.person_id,
            claims={"kind": "person", "person_id": person.person_id},
        )

    def _refuse(self, action: str, *, actor: str, token_id: str | None) -> None:
        """Audit a refused bearer, outside any acting block, before it is answered 401."""
        ctx = self._ctx
        audit(
            ctx.store,
            action=action,
            item_id=None,
            related_id=token_id,
            actor=actor,
            now=ctx.clock(),
        )


def transport_security(
    ctx: ServerContext, *, host: str | None = None, port: int | None = None
) -> TransportSecuritySettings:
    """DNS-rebinding protection for /mcp: the public URL's host and the address `kb server`
    binds are the only Host values (the SDK matches Host exactly and answers 421 otherwise),
    and the public URL is the only Origin."""
    server = ctx.server
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            urlsplit(ctx.public_url).netloc,
            f"{host or server.host}:{port or server.port}",
        ],
        allowed_origins=[ctx.public_url],
    )


@contextmanager
def _refusals() -> Iterator[None]:
    """Report a refused argument or a Hivewise failure to the calling agent as a tool error,
    in `tool_error`'s words: a not-found and a not-authorised alike, a refused argument's
    message, and otherwise only the failure's type.

    Anything else is unexpected: it is logged by its type alone through the
    `hivewise_server` logger, as the HTTP path logs it, and answered `InternalError`, raised
    from None so that the SDK, which logs an unexpected exception with its message and
    traceback, sees only that word."""
    try:
        yield
    except (HivewiseError, ValueError) as exc:
        raise ToolError(tool_error(exc)) from exc
    except Exception as exc:
        logger.error("tool failed: %s", type(exc).__name__)
        raise ToolError("InternalError") from None


def _serve_tools(mcp: MCPServer, server_ctx: ServerContext) -> None:
    """Register the six tools on `mcp`. Each resolves its caller from the request /mcp
    received, then calls its handler inside the caller's one acting block.

    Every tool is `async def` and never awaits: the store sees the event loop's one thread,
    and no other request runs between resolving the caller and leaving its acting block.
    """

    def caller_of(ctx: Context) -> Caller:
        request = ctx.request_context.request
        if not isinstance(request, Request):
            raise Unauthenticated()
        return resolve_caller(request, ctx=server_ctx)

    store = server_ctx.store

    @mcp.tool()
    async def kb_search(
        query: Annotated[str, Field(description="What to search for, in words")],
        scope: ScopeArg = None,
        kinds: Annotated[list[Kind] | None, Field(description="Only items of these kinds")] = None,
        project: ProjectArg = None,
        topics: Annotated[
            list[str] | None, Field(description="Only items tagged with these topics")
        ] = None,
        as_of: AsOfArg = None,
        k: Annotated[int, Field(ge=1, le=SEARCH_MAX, description="How many items")] = 10,
        *,
        ctx: Context,
    ) -> list[Citation]:
        """Search the knowledge base by keyword and meaning: matching items, best first."""
        with _refusals():
            caller = caller_of(ctx)
            args = SearchArgs(
                query=query,
                scope=scope,
                kinds=kinds,
                project=project,
                topics=topics,
                as_of=as_of,
                k=k,
            )
            with caller.acting(store):
                return handlers.search(server_ctx, caller, args)

    @mcp.tool()
    async def kb_answer(
        question: Annotated[str, Field(description="The question to answer")],
        scope: ScopeArg = None,
        as_of: AsOfArg = None,
        k: Annotated[
            int, Field(ge=1, le=ANSWER_K_MAX, description="How many items to answer from")
        ] = 5,
        *,
        ctx: Context,
    ) -> Answer:
        """Answer a question from the knowledge base, citing the items it rests on."""
        # The answer reports an outage in its result and never raises one; only resolving
        # the caller can refuse.
        with _refusals():
            caller = caller_of(ctx)
            args = AnswerArgs(question=question, scope=scope, as_of=as_of, k=k)
            with caller.acting(store):
                return handlers.answer(server_ctx, caller, args)

    @mcp.tool()
    async def kb_brief(
        project: ProjectArg = None,
        scope: ScopeArg = None,
        since: Annotated[
            datetime | None,
            Field(
                description="List decisions ingested since this ISO 8601 time, one without a "
                "zone read as UTC; 14 days ago by default"
            ),
        ] = None,
        *,
        ctx: Context,
    ) -> Brief:
        """Recent decisions, open questions and active disputes, newest first."""
        with _refusals():
            caller = caller_of(ctx)
            args = BriefArgs(project=project, scope=scope, since=since)
            with caller.acting(store):
                return handlers.brief(server_ctx, caller, args)

    @mcp.tool()
    async def kb_add(
        claim: Annotated[str, Field(description="One self-contained claim to remember")],
        source_link: Annotated[
            str, Field(description="Where the claim came from: a URL, file or session")
        ],
        kind: Annotated[
            Kind, Field(description="fact, decision, how-to or preference")
        ] = Kind.FACT,
        project: Annotated[
            str | None,
            Field(
                description="The project the claim is about: a normalised git remote URL or "
                "folder name"
            ),
        ] = None,
        scope: ScopeArg = None,
        *,
        ctx: Context,
    ) -> AddResult:
        """Queue a claim for its owner to review; it is not served until accepted."""
        with _refusals():
            caller = caller_of(ctx)
            args = AddArgs(
                claim=claim, source_link=source_link, kind=kind, project=project, scope=scope
            )
            with caller.acting(store):
                return handlers.add(server_ctx, caller, args)

    @mcp.tool()
    async def kb_ask(
        question: Annotated[str, Field(description="The question, at most 500 characters")],
        where: Annotated[
            str, Field(description="Where it was asked: a URL, a session or a channel")
        ],
        scope: Annotated[
            str | None,
            Field(
                description="The scope to open it in, of the form kind:id; by default your one "
                "team, or a bot's one bound scope"
            ),
        ] = None,
        topics: Annotated[
            list[str] | None,
            Field(description="Up to 8 tags that route it to an expert; inferred when left out"),
        ] = None,
        *,
        ctx: Context,
    ) -> AskResult:
        """Ask the team an open question; it stays open until someone confirms an answer."""
        with _refusals():
            caller = caller_of(ctx)
            args = AskArgs(question=question, where=where, scope=scope, topics=topics)
            with caller.acting(store):
                return handlers.ask(server_ctx, caller, args)

    @mcp.tool()
    async def kb_feedback(
        item_id: Annotated[str, Field(description="The id of the item the vote is on")],
        value: Annotated[
            Literal["helpful", "wrong"], Field(description="Whether the item helped or is wrong")
        ],
        note: Annotated[
            str | None, Field(description="Why, in a sentence; stored redacted with the vote")
        ] = None,
        *,
        ctx: Context,
    ) -> FeedbackResult:
        """Vote an item helpful or wrong; a later vote on the same item replaces this one.

        The vote moves the item's trust. An agent's vote never makes an item contested.
        """
        with _refusals():
            caller = caller_of(ctx)
            args = FeedbackArgs(item_id=item_id, value=value, note=note)
            with caller.acting(store):
                # Whatever calls /mcp is an agent client: a person's vote here is their agent's.
                return handlers.feedback(server_ctx, caller, args, as_agent=True)


def _answering_errors(handler: Handler) -> Handler:
    """`handler`, answering any exception it raises through the error mapping."""

    async def endpoint(request: Request) -> Response:
        try:
            return await handler(request)
        except Exception as exc:
            return json_error(exc)

    return endpoint


def build_app(ctx: ServerContext, *, host: str | None = None, port: int | None = None) -> Starlette:
    """The server's app over `ctx`; `host` and `port` are the address `kb server` binds,
    `[server]`'s by default."""
    mcp = MCPServer(
        "hivewise",
        instructions=INSTRUCTIONS,
        token_verifier=HivewiseTokenVerifier(ctx),
        auth=AuthSettings(issuer_url=AnyHttpUrl(ctx.oidc.config.issuer), resource_server_url=None),
    )
    _serve_tools(mcp, ctx)
    routes = [
        *auth.ROUTES,
        *cli.ROUTES,
        *tokens.ROUTES,
        *serving.ROUTES,
        *review.ROUTES,
        *disputes.ROUTES,
        *questions.ROUTES,
        *items.ROUTES,
        *held.ROUTES,
        *notices.ROUTES,
        *status.ROUTES,
        *tombstones.ROUTES,
        *enrol.ROUTES,
        *keys.ROUTES,
        *push.ROUTES,
        *persons.ROUTES,
        *sources.ROUTES,
        *review_page.ROUTES,
        *slack.ROUTES,
    ]
    for path, methods, handler in routes:
        mcp.custom_route(path, methods=methods)(_answering_errors(handler))
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security(ctx, host=host, port=port),
    )
    app.state.ctx = ctx
    return app
