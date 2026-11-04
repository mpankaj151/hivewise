"""Browser sign-in, the OIDC authorization-code flow with PKCE, and the session it leaves:
/healthz, /auth/login, /auth/callback, /auth/logout and /me.

Both cookies are HttpOnly, SameSite=Lax and Path=/, and Secure when the public URL is
https. The session cookie is the person id, sealed for the purpose "session".
"""

from __future__ import annotations

import hmac
import re
import secrets
import shlex
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from hivewise_core.ingest_context import audit
from hivewise_core.records import Person
from hivewise_server.context import ServerContext
from hivewise_server.errors import logger
from hivewise_server.identity import sign_in
from hivewise_server.oidc import OidcError, pkce_pair
from hivewise_server.principals import Caller, Unauthenticated, resolve_caller, session_person
from hivewise_server.routes import RouteSpec, ctx_of
from hivewise_server.session import OIDC_COOKIE, SESSION_COOKIE, seal, unseal

# How long a sign-in may take, from /auth/login to the callback.
LOGIN_TTL = timedelta(minutes=10)
# Where a sign-in lands without a local `next`.
DEFAULT_NEXT = "/me"
# The person id /healthz looks up: not a ULID, so no person holds it.
_HEALTH_PROBE_ID = "healthz"
# "/" not followed by "/" or "\": a browser resolves `Location: ///evil.test` against the
# server's origin as https://evil.test/, though urlsplit reads its netloc as empty.
_LOCAL_PATH = re.compile(r"/(?![/\\])")


def _local_next(value: str | None) -> str:
    """`value` when it is a local path, else DEFAULT_NEXT.

    A local path starts as _LOCAL_PATH says, holds no backslash and no control character (a
    browser drops a tab or newline, so `/<tab>/evil.test` would be `//evil.test`), and has no
    scheme or netloc.
    """
    if not value or not _LOCAL_PATH.match(value) or "\\" in value:
        return DEFAULT_NEXT
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return DEFAULT_NEXT
    parts = urlsplit(value)
    return DEFAULT_NEXT if parts.scheme or parts.netloc else value


def _callback_url(ctx: ServerContext) -> str:
    return f"{ctx.public_url}/auth/callback"


def _set_cookie(
    response: Response, ctx: ServerContext, name: str, value: str, ttl: timedelta
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=int(ttl.total_seconds()),
        path="/",
        secure=ctx.public_url.startswith("https://"),
        httponly=True,
        samesite="lax",
    )


def _clear_cookie(response: Response, ctx: ServerContext, name: str) -> None:
    response.delete_cookie(
        name, path="/", secure=ctx.public_url.startswith("https://"), httponly=True, samesite="lax"
    )


def _refused_sign_in(ctx: ServerContext, error: str) -> JSONResponse:
    """A refused callback, audited `refused_sign_in` for no one in particular."""
    audit(ctx.store, action="refused_sign_in", item_id=None, actor="anonymous", now=ctx.clock())
    return JSONResponse({"error": error}, status_code=400)


def _login_state(request: Request, ctx: ServerContext) -> dict[str, str] | None:
    """The sign-in's sealed state, nonce, verifier and next path, when the hw_oidc cookie
    unseals unexpired and the callback carries its state; else None."""
    cookie = request.cookies.get(OIDC_COOKIE)
    state = request.query_params.get("state")
    if not cookie or not state:
        return None
    sealed = unseal(cookie, secret=ctx.session_secret, now=ctx.clock(), purpose="oidc")
    if sealed is None:
        return None
    values = {key: sealed.get(key) for key in ("state", "nonce", "verifier", "next")}
    login = {key: value for key, value in values.items() if isinstance(value, str)}
    if len(login) != len(values):
        return None
    if not hmac.compare_digest(state.encode("utf-8"), login["state"].encode("utf-8")):
        return None
    return login


async def healthz(request: Request) -> Response:
    """Health: no authentication, and one cheap store read, so a store the server cannot
    reach (a lost Postgres connection among them) is seen by a supervisor.

    The read is a primary-key lookup of an id no person holds: `get_meta` would not do,
    since every adapter answers it from memory. 200 `{"ok": true}` when the read answers;
    503 `{"error": "unavailable"}` when it raises anything, logged by the failure's type
    alone. Nothing is audited.
    """
    ctx = ctx_of(request)
    try:
        ctx.store.get_person(_HEALTH_PROBE_ID)
    except Exception as exc:
        logger.warning("healthz: store read failed: %s", type(exc).__name__)
        return JSONResponse({"error": "unavailable"}, status_code=503)
    return JSONResponse({"ok": True})


async def login(request: Request) -> Response:
    """Send the browser to the issuer, keeping the sign-in's state, nonce, PKCE verifier and
    local `next` path in a sealed cookie for the callback."""
    ctx = ctx_of(request)
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    verifier, challenge = pkce_pair()
    location = ctx.oidc.authorization_url(
        redirect_uri=_callback_url(ctx), state=state, nonce=nonce, code_challenge=challenge
    )
    login_state = {
        "state": state,
        "nonce": nonce,
        "verifier": verifier,
        "next": _local_next(request.query_params.get("next")),
    }
    sealed = seal(
        login_state, secret=ctx.session_secret, now=ctx.clock(), ttl=LOGIN_TTL, purpose="oidc"
    )
    response = RedirectResponse(location, status_code=302)
    _set_cookie(response, ctx, OIDC_COOKIE, sealed, LOGIN_TTL)
    return response


async def callback(request: Request) -> Response:
    """Exchange the issuer's code for the person's verified claims, sign them in, and land on
    the sign-in's `next` path with the session cookie set.

    A missing, stale or different state is `oidc_state`, and a failed exchange `oidc_<reason>`;
    each is a 400 audited `refused_sign_in`, and neither names the code or a token.
    """
    ctx = ctx_of(request)
    login_state = _login_state(request, ctx)
    if login_state is None:
        # The login cookie stays: a forged callback cannot cancel a sign-in in flight.
        return _refused_sign_in(ctx, "oidc_state")
    try:
        claims = ctx.oidc.exchange_code(
            request.query_params.get("code", ""),
            redirect_uri=_callback_url(ctx),
            code_verifier=login_state["verifier"],
            nonce=login_state["nonce"],
        )
    except OidcError as exc:
        refusal = _refused_sign_in(ctx, f"oidc_{exc.reason}")
        _clear_cookie(refusal, ctx, OIDC_COOKIE)  # this sign-in is over
        return refusal
    # Outside any batch: sign_in runs its own.
    person = sign_in(ctx.store, claims, admin_emails=ctx.server.admin_emails, now=ctx.clock())
    ttl = timedelta(hours=ctx.server.session_hours)
    session = seal(
        {"person_id": person.person_id},
        secret=ctx.session_secret,
        now=ctx.clock(),
        ttl=ttl,
        purpose="session",
    )
    response = RedirectResponse(_local_next(login_state["next"]), status_code=303)
    _set_cookie(response, ctx, SESSION_COOKIE, session, ttl)
    _clear_cookie(response, ctx, OIDC_COOKIE)
    return response


async def logout(request: Request) -> Response:
    """Clear the session cookie. A cookie write: from another origin it is refused."""
    ctx = ctx_of(request)
    session_person(request, ctx)
    response = Response(status_code=204)
    _clear_cookie(response, ctx, SESSION_COOKIE)
    return response


async def me(request: Request) -> Response:
    """Who the caller is and the scopes they read.

    A person also sees whether they are an admin and the `kb enrol` line that makes a
    member's approvals and pushed items name them; an agent sees the person it acts as, and
    no admin rights; a bot sees its record, never a person, with or without on-behalf-of.
    """
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    with caller.acting(ctx.store):
        answer = _who(ctx, caller)
    return JSONResponse(answer)


def _who(ctx: ServerContext, caller: Caller) -> dict[str, Any]:
    """/me's answer for `caller`."""
    scopes = sorted(caller.reader.scopes or ())
    if caller.is_bot and caller.token is not None:
        bot = caller.token.model_dump(mode="json", exclude={"secret_hash"})
        return {"person": None, "bot": bot, "scopes": scopes}
    person = None if caller.person_id is None else ctx.store.get_person(caller.person_id)
    if person is None:
        raise Unauthenticated()
    answer = {"person": person.model_dump(mode="json"), "scopes": scopes, "admin": caller.admin}
    if caller.is_human:
        answer["enrol_command"] = enrol_command(ctx, person)
    return answer


def enrol_command(ctx: ServerContext, person: Person) -> str:
    """The `kb enrol` line that makes a member's install name `person`, each value
    shell-quoted: /me and the enrol page show it."""
    return " ".join(
        [
            "kb enrol",
            shlex.quote(ctx.public_url),
            "--person-id",
            shlex.quote(person.person_id),
            "--display-name",
            shlex.quote(person.display_name),
        ]
    )


ROUTES: list[RouteSpec] = [
    ("/healthz", ["GET"], healthz),
    ("/auth/login", ["GET"], login),
    ("/auth/callback", ["GET"], callback),
    ("/auth/logout", ["POST"], logout),
    ("/me", ["GET"], me),
]
