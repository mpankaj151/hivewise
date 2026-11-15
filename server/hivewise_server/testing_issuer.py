"""The fake OIDC issuer over HTTP, for the Docker Compose end-to-end run only: the
compose-e2e job runs it as `python -m hivewise_server.testing_issuer` inside the Compose
network, and `kb server` there signs people in against it.

Test-only. `kb server` never imports this module, and the production Compose file never runs
it: it mints a token or an authorization code for any subject it is asked for.

It imports only `hivewise_core.testing.oidc.FakeIssuer`, the standard library, pydantic,
starlette and uvicorn, all of which the server image installs; never
`hivewise_server.testing`, whose helpers need pytest, which the image leaves out.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

import httpx
import uvicorn
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from hivewise_core.testing.oidc import FakeIssuer

# Request headers the forwarded httpx.Request sets for itself from its URL and content.
_OWN_HEADERS = frozenset({"host", "content-length"})


class GrantBody(BaseModel):
    """POST /grant: whom the authorization code's one id token names, and its nonce."""

    model_config = ConfigDict(extra="forbid")

    sub: str
    nonce: str
    email: str | None = None
    name: str | None = None


class MintBody(BaseModel):
    """POST /mint: whom the id token names."""

    model_config = ConfigDict(extra="forbid")

    sub: str
    email: str | None = None
    name: str | None = None


def _refused() -> JSONResponse:
    return JSONResponse({"error": "ValidationError"}, status_code=400)


def issuer_app(issuer: FakeIssuer) -> Starlette:
    """`issuer` served over HTTP: discovery, the JWKS and the token endpoint, each answered by
    `issuer.handle`, and the test-only POST /grant and POST /mint.

    The request handed to `issuer.handle` is built from `issuer.issuer` and the path (plus the
    query string, method, headers and body), never from the request's own URL, so a request
    under any Host is answered as one to the issuer's own URL.
    """

    async def forward(request: Request) -> Response:
        url = issuer.issuer + request.url.path
        if request.url.query:
            url += f"?{request.url.query}"
        headers = [
            (name, value) for name, value in request.headers.items() if name not in _OWN_HEADERS
        ]
        answer = issuer.handle(
            httpx.Request(request.method, url, headers=headers, content=await request.body())
        )
        return Response(
            answer.content,
            status_code=answer.status_code,
            media_type=answer.headers.get("content-type"),
        )

    async def grant(request: Request) -> Response:
        try:
            body = GrantBody.model_validate_json(await request.body())
        except ValidationError:
            return _refused()
        code = issuer.grant(body.sub, nonce=body.nonce, email=body.email, name=body.name)
        return JSONResponse({"code": code})

    async def mint(request: Request) -> Response:
        try:
            body = MintBody.model_validate_json(await request.body())
        except ValidationError:
            return _refused()
        return JSONResponse({"token": issuer.token(body.sub, email=body.email, name=body.name)})

    return Starlette(
        routes=[
            Route("/.well-known/openid-configuration", forward, methods=["GET"]),
            Route("/jwks", forward, methods=["GET"]),
            Route("/token", forward, methods=["POST"]),
            Route("/grant", grant, methods=["POST"]),
            Route("/mint", mint, methods=["POST"]),
        ]
    )


def main(argv: Sequence[str] | None = None) -> None:
    """Serve a fresh FakeIssuer for `--issuer` and `--client-id` on `--host` and `--port`."""
    parser = argparse.ArgumentParser(
        prog="python -m hivewise_server.testing_issuer",
        description="The fake OIDC issuer the compose-e2e run signs people in with (test-only).",
    )
    parser.add_argument("--issuer", required=True, help="The issuer URL its tokens name")
    parser.add_argument("--client-id", required=True, help="The audience of its id tokens")
    parser.add_argument("--host", default="127.0.0.1", help="Address to listen on")
    parser.add_argument("--port", type=int, default=9000, help="Port to listen on")
    args = parser.parse_args(argv)
    app = issuer_app(FakeIssuer(args.issuer, client_id=args.client_id))
    # No access log: a callback's or a token request's query string is no one's to print.
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
