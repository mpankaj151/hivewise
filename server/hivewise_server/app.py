"""The server application: one Starlette app built from the MCP SDK's MCPServer, so the
streamable HTTP transport at /mcp and the HTTP routes share one process, one lifespan and one
authentication middleware.

/mcp is stateless and answers JSON, so every request stands alone and the in-process test
transport needs no event stream. No OAuth protected-resource metadata is published: an MCP
client is never led to run OAuth and present the person's own access token; members register
agents with tokens of their own.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.tool_args import INSTRUCTIONS
from hivewise_server.context import ServerContext
from hivewise_server.errors import json_error
from hivewise_server.routes import Handler, auth


class _NoBearer:
    """A token verifier that authenticates no bearer: so far a caller is the session cookie's
    person only."""

    async def verify_token(self, token: str) -> AccessToken | None:
        return None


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
        token_verifier=_NoBearer(),
        auth=AuthSettings(issuer_url=AnyHttpUrl(ctx.oidc.config.issuer), resource_server_url=None),
    )
    for path, methods, handler in auth.ROUTES:
        mcp.custom_route(path, methods=methods)(_answering_errors(handler))
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security(ctx, host=host, port=port),
    )
    app.state.ctx = ctx
    return app
