"""The CLI sign-in handoff: GET /auth/cli and POST /auth/cli/token.

`kb login` keeps a fresh PKCE verifier on the member's machine and prints a link naming its
S256 challenge. The person opens it signed in, and the page shows a sign-in code: their
person id and that challenge, sealed for the purpose "cli" for CLI_CODE_TTL. They paste it
into the terminal, and the CLI posts the code with the verifier, which only it holds; the
exchange answers a session sealed exactly as the browser's, which the CLI sends as the
`hw_session` cookie. A code without its verifier buys nothing, and neither does a verifier
without the person's signed-in browser.

The page takes the browser session alone: a bearer is not a sign-in. The exchange needs no
authentication, the code and its verifier being the proof. Neither the code nor the
verifier is ever logged or audited.
"""

from __future__ import annotations

import hmac
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from hivewise_core.ingest_context import audit
from hivewise_core.records import Person
from hivewise_server.context import ServerContext
from hivewise_server.oidc import s256
from hivewise_server.principals import session_person
from hivewise_server.routes import PAGE_CSP_HEADERS, RouteSpec, ctx_of, json_body
from hivewise_server.routes.enrol import _escape
from hivewise_server.session import seal, unseal

__all__ = ["CHALLENGE_PATTERN", "CLI_CODE_TTL", "ROUTES", "CliTokenBody", "s256"]

# How long the code the page shows may wait to be exchanged.
CLI_CODE_TTL = timedelta(minutes=5)
# An S256 challenge: the unpadded base64url of a SHA-256, 43 characters.
CHALLENGE_PATTERN = r"^[A-Za-z0-9_-]{43}$"

_CLI_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign in kb</title></head>
<body>
<h1>Sign in kb on your machine</h1>
<p>signed in as {name} ({person_id})</p>
<p>Your sign-in code, valid for 5 minutes: <code id="cli-code">{code}</code></p>
<p>paste it into the terminal where you ran kb login: kb login --code {code}</p>
<p>if you did not just run kb login, close this page</p>
</body>
</html>
"""


class CliTokenBody(BaseModel, extra="forbid"):
    """POST /auth/cli/token's body: the page's code and the verifier of its challenge."""

    code: str
    verifier: str


def _page(ctx: ServerContext, person: Person, challenge: str) -> str:
    """The page showing `person` the code sealed to `challenge`, every value escaped."""
    code = seal(
        {"person_id": person.person_id, "challenge": challenge},
        secret=ctx.session_secret,
        now=ctx.clock(),
        ttl=CLI_CODE_TTL,
        purpose="cli",
    )
    values = {"name": person.display_name, "person_id": person.person_id, "code": code}
    return _CLI_PAGE.format(**{name: _escape(value) for name, value in values.items()})


async def cli_page(request: Request) -> Response:
    """GET /auth/cli?challenge=C: the signed-in person's sign-in code for C, valid for
    CLI_CODE_TTL.

    A challenge that is not an S256 output is 400 `ValidationError`, and a request carrying
    an Authorization header 400 `session_only`, the cookie unread. Without a session the
    browser signs in and comes back here. The page runs nothing and is never cached; the
    code is audited `issue_cli_code` for the person, with no part of it or of C.
    """
    ctx = ctx_of(request)
    challenge = request.query_params.get("challenge", "")
    if re.fullmatch(CHALLENGE_PATTERN, challenge) is None:
        return JSONResponse({"error": "ValidationError"}, status_code=400)
    if "authorization" in request.headers:
        return JSONResponse({"error": "session_only"}, status_code=400)
    person = session_person(request, ctx)
    if person is None:
        here = request.url.path + f"?{request.url.query}"
        return RedirectResponse("/auth/login?" + urlencode({"next": here}), status_code=302)
    page = _page(ctx, person, challenge)
    audit(
        ctx.store,
        action="issue_cli_code",
        item_id=None,
        actor=person.person_id,
        related_id=None,
        now=ctx.clock(),
    )
    return HTMLResponse(page, headers={**PAGE_CSP_HEADERS, "Cache-Control": "no-store"})


def _code_person(ctx: ServerContext, body: CliTokenBody) -> Person | None:
    """The stored person `body`'s code names, when it unseals as an unexpired CLI code and
    the verifier's S256 is the challenge sealed in it; else None.

    Text that is not ASCII is no code and no verifier: the seal and the S256 alphabet are
    ASCII, and comparing it would raise.
    """
    if not (body.code.isascii() and body.verifier.isascii()):
        return None
    payload: dict[str, Any] | None = unseal(
        body.code, secret=ctx.session_secret, now=ctx.clock(), purpose="cli"
    )
    if payload is None:
        return None
    person_id, challenge = payload.get("person_id"), payload.get("challenge")
    if not isinstance(person_id, str) or not isinstance(challenge, str):
        return None
    if not hmac.compare_digest(s256(body.verifier).encode(), challenge.encode()):
        return None
    return ctx.store.get_person(person_id)


async def cli_token(request: Request) -> Response:
    """POST /auth/cli/token `{"code", "verifier"}`: a session for the code's person.

    No authentication: the code and its verifier are the proof. A code that does not unseal
    as an unexpired CLI code (any other seal included), a verifier whose S256 is not its
    challenge, or a person no longer stored is audited `refused_cli_sign_in` for no one in
    particular, then 400 `cli_code`. Otherwise the session, sealed exactly as the browser's,
    its expiry, the person and the Origin the session's writes must carry, never cached,
    audited `cli_sign_in`.
    """
    ctx = ctx_of(request)
    body = await json_body(request, CliTokenBody)
    person = _code_person(ctx, body)
    now = ctx.clock()
    if person is None:
        audit(
            ctx.store,
            action="refused_cli_sign_in",
            item_id=None,
            actor="anonymous",
            related_id=None,
            now=now,
        )
        return JSONResponse({"error": "cli_code"}, status_code=400)
    ttl = timedelta(hours=ctx.server.session_hours)
    session = seal(
        {"person_id": person.person_id},
        secret=ctx.session_secret,
        now=now,
        ttl=ttl,
        purpose="session",
    )
    audit(
        ctx.store,
        action="cli_sign_in",
        item_id=None,
        actor=person.person_id,
        related_id=person.person_id,
        now=now,
    )
    # The second the seal's own expiry names, which the server's clock judges.
    expires_at = datetime.fromtimestamp(int((now + ttl).timestamp()), tz=UTC)
    answer = {
        "session": session,
        "expires_at": expires_at.isoformat(),
        "person_id": person.person_id,
        "origin": ctx.public_url,
    }
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


ROUTES: list[RouteSpec] = [
    ("/auth/cli", ["GET"], cli_page),
    ("/auth/cli/token", ["POST"], cli_token),
]
