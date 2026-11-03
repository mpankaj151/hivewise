"""Who is calling: the refusals a request can meet, and the session cookie's one reader."""

from __future__ import annotations

from typing import Literal

from starlette.requests import Request

from hivewise_core.errors import HivewiseError
from hivewise_core.ingest_context import audit
from hivewise_core.records import Person
from hivewise_server.context import ServerContext
from hivewise_server.session import SESSION_COOKIE, unseal

ForbiddenReason = Literal[
    "csrf", "token_suspended", "forbidden_scope", "humans_only", "admins_only"
]

# The methods a cookie authorises from any origin: they write nothing.
SAFE_METHODS = frozenset({"GET", "HEAD"})


class Unauthenticated(HivewiseError):
    """No caller: no session, and no bearer that authenticates."""

    def __init__(self) -> None:
        super().__init__("unauthenticated")


class Forbidden(HivewiseError):
    """The caller may not make this request. The message is the reason, a fixed word."""

    def __init__(self, reason: ForbiddenReason) -> None:
        super().__init__(reason)
        self.reason = reason


def session_person(request: Request, ctx: ServerContext) -> Person | None:
    """The person the `hw_session` cookie names: None without a cookie, for one that does not
    unseal as an unexpired session, or for a person no longer stored.

    A valid session on a method other than GET or HEAD whose Origin is not the public URL is
    refused: audited `refused_csrf`, outside any batch, and Forbidden("csrf").
    """
    cookie = request.cookies.get(SESSION_COOKIE)
    if not cookie:
        return None
    session = unseal(cookie, secret=ctx.session_secret, now=ctx.clock(), purpose="session")
    person_id = None if session is None else session.get("person_id")
    if not isinstance(person_id, str):
        return None
    person = ctx.store.get_person(person_id)
    if person is None:
        return None
    if request.method not in SAFE_METHODS and request.headers.get("origin") != ctx.public_url:
        audit(ctx.store, action="refused_csrf", item_id=None, actor=person_id, now=ctx.clock())
        raise Forbidden("csrf")
    return person
