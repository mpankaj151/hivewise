"""The server application: one Starlette app built from the MCP SDK's MCPServer, so the
streamable HTTP transport at /mcp and the HTTP routes share one process, one lifespan and one
authentication middleware.

/mcp is stateless and answers JSON, so every request stands alone and the in-process test
transport needs no event stream. No OAuth protected-resource metadata is published: an MCP
client is never led to run OAuth and present the person's own access token; members register
agents with tokens of their own.

The middleware verifies a bearer on every route, /mcp and ours alike; a route resolves the
verified bearer, or the session cookie, to its caller through `resolve_caller`.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.ingest_context import audit
from hivewise_core.tool_args import INSTRUCTIONS
from hivewise_server.context import ServerContext
from hivewise_server.errors import json_error
from hivewise_server.identity import sign_in
from hivewise_server.oidc import OidcError
from hivewise_server.routes import Handler, auth, tokens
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
    for path, methods, handler in [*auth.ROUTES, *tokens.ROUTES]:
        mcp.custom_route(path, methods=methods)(_answering_errors(handler))
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security(ctx, host=host, port=port),
    )
    app.state.ctx = ctx
    return app
