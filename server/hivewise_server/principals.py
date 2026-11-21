"""Who is calling: the one resolution of a request to its Caller, the refusals a request can
meet, and the session cookie's one reader.

A caller is a person (an OIDC bearer, or the session cookie), an agent token bound to a
person, or a scope-bound bot with an owner; an agent or a bot may act for another person who
issued its token an on-behalf-of grant. A request carrying an Authorization header is
authenticated by that header alone: a bearer that fails is 401, never the cookie's person.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Literal, NoReturn

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.requests import Request

from hivewise_core.errors import HivewiseError
from hivewise_core.ingest_context import audit
from hivewise_core.records import Person, Principal, TokenRecord
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader, Store
from hivewise_server.context import ServerContext
from hivewise_server.session import SESSION_COOKIE, unseal
from hivewise_server.tokens import read_grant, suspended

ForbiddenReason = Literal[
    "csrf", "token_suspended", "forbidden_scope", "humans_only", "admins_only"
]

# The header an agent or bot sends a person's on-behalf-of grant in, beside its own bearer.
OBO_HEADER = "X-Hivewise-On-Behalf-Of"
# The audit action of a person caller refused the one scope a request asked for
# (`person_caller`'s `only_scope`).
REFUSED_SLACK_SCOPE = "refused_slack_scope"
# The methods a cookie authorises from any origin: they write nothing.
SAFE_METHODS = frozenset({"GET", "HEAD"})


class Unauthenticated(HivewiseError):
    """No caller: no session, and no bearer that authenticates."""

    def __init__(self) -> None:
        super().__init__("unauthenticated")


class OnBehalfOfRejected(Unauthenticated):
    """An on-behalf-of header that is not an unexpired grant to the presenting token from a
    stored person."""

    def __init__(self) -> None:
        HivewiseError.__init__(self, "on_behalf_of_rejected")


class Forbidden(HivewiseError):
    """The caller may not make this request. The message is the reason, a fixed word."""

    def __init__(self, reason: ForbiddenReason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Caller:
    """The one principal a request runs as, resolved once by `resolve_caller`.

    `actor` names the caller in audit rows: the person's id, or `token:<id>` for a token.
    `on_behalf_of` is the person a grant lets the token act for; `acting` stamps every audit
    row a handler writes with it.
    """

    principal: Principal
    person_id: str | None
    reader: Reader
    actor: str
    on_behalf_of: str | None
    token: TokenRecord | None
    admin: bool

    def acting(self, store: Store) -> AbstractContextManager[None]:
        """The block a route runs its handler in, once: acting_for does not nest."""
        return store.acting_for(self.on_behalf_of)

    @property
    def is_human(self) -> bool:
        """A person in person: an OIDC bearer or the session, acting for no one else."""
        return self.token is None and self.on_behalf_of is None

    @property
    def is_bot(self) -> bool:
        """A bot token, with or without on-behalf-of."""
        return self.token is not None and self.token.kind == "bot"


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


def forbid(
    ctx: ServerContext,
    caller: Caller,
    reason: Literal["forbidden_scope", "humans_only", "admins_only"],
    *,
    action: str,
    related_id: str | None = None,
) -> NoReturn:
    """Refuse the caller `action`: audited `refused_<action>`, outside any batch, then
    Forbidden(reason)."""
    audit(
        ctx.store,
        action=f"refused_{action}",
        item_id=None,
        related_id=related_id,
        actor=caller.actor,
        now=ctx.clock(),
    )
    raise Forbidden(reason)


def _refuse(ctx: ServerContext, action: str, *, actor: str, related_id: str | None) -> None:
    """Audit a refused credential, outside any batch, before its raise."""
    audit(
        ctx.store, action=action, item_id=None, related_id=related_id, actor=actor, now=ctx.clock()
    )


def _preamble(ctx: ServerContext) -> None:
    """What every caller's resolution runs first, outside any acting block: refresh the
    owners file, then, unless `[worker] enabled` makes them `kb worker`'s, the review queue's
    expiry sweep and the open questions' sweep."""
    ctx.refresh_owners()
    if not ctx.config.worker.enabled:
        ctx.expire_review_queue()
        ctx.sweep_questions()


def person_caller(ctx: ServerContext, person_id: str, *, only_scope: str | None = None) -> Caller:
    """The stored person `person_id` in person, for a request that proved it is theirs some
    other way than a bearer or the session (a Slack id linked to them): never an admin,
    whatever the person is, and acting for no one else. `resolve_caller`'s preamble runs
    first.

    Unauthenticated when the person is not stored. With `only_scope`, the reader reads that
    one scope alone; when the person cannot read it, the refusal is audited
    REFUSED_SLACK_SCOPE as the person, with no ids, outside any batch, then
    Forbidden("forbidden_scope")."""
    _preamble(ctx)
    if ctx.store.get_person(person_id) is None:
        raise Unauthenticated()
    graph = ctx.graph()
    if only_scope is None:
        reader = graph.reader(person_id)
    elif graph.can_read(person_id, only_scope):
        reader = Reader(person_id=person_id, scopes=frozenset({only_scope}))
    else:
        _refuse(ctx, REFUSED_SLACK_SCOPE, actor=person_id, related_id=None)
        raise Forbidden("forbidden_scope")
    return Caller(
        principal=Principal(id=person_id, person_id=person_id, kind="human"),
        person_id=person_id,
        reader=reader,
        actor=person_id,
        on_behalf_of=None,
        token=None,
        admin=False,
    )


def resolve_caller(request: Request, *, ctx: ServerContext) -> Caller:
    """The request's one Caller. Its reads and audits run here, before any acting block.

    The owners file is refreshed first, then the review queue's expiry sweep runs when it is
    due (`expire_review_queue`), then the open questions' sweep (`sweep_questions`), both
    outside any acting block. With `[worker] enabled` the two sweeps are `kb worker`'s alone,
    so the schedule has one owner; the owners file is still refreshed here, since a request
    must route by the file as it is. A user the bearer middleware authenticated is the
    kind its verified claims name; any other request carrying an Authorization header is
    Unauthenticated, never the cookie's person; else the session cookie names a person.
    """
    _preamble(ctx)
    graph = ctx.graph()
    user = request.scope.get("user")
    if isinstance(user, AuthenticatedUser):
        claims = user.access_token.claims or {}
        kind, person_id, token_id = (claims.get(k) for k in ("kind", "person_id", "token_id"))
        if kind == "person" and isinstance(person_id, str):
            if ctx.store.get_person(person_id) is None:
                raise Unauthenticated()
            return _human(request, ctx, graph, person_id)
        if kind in ("agent", "bot") and isinstance(token_id, str):
            return _token_caller(request, ctx, graph, token_id)
        raise Unauthenticated()
    authorization = request.headers.get("authorization")
    if authorization is not None:
        if not authorization.lower().startswith("bearer "):
            # The bearer middleware read no token, so it audited none.
            _refuse(ctx, "refused_bearer", actor="anonymous", related_id=None)
        raise Unauthenticated()
    person = session_person(request, ctx)
    if person is None:
        raise Unauthenticated()
    return _human(request, ctx, graph, person.person_id)


def _human(request: Request, ctx: ServerContext, graph: ScopeGraph, person_id: str) -> Caller:
    """The person `person_id` in person; an on-behalf-of header beside them is a bad
    request."""
    if OBO_HEADER in request.headers:
        _refuse(ctx, "refused_on_behalf_of", actor=person_id, related_id=None)
        raise ValueError("on-behalf-of needs an agent or bot bearer")
    return Caller(
        principal=Principal(id=person_id, person_id=person_id, kind="human"),
        person_id=person_id,
        reader=graph.reader(person_id),
        actor=person_id,
        on_behalf_of=None,
        token=None,
        admin=graph.is_admin(person_id),
    )


def _token_caller(request: Request, ctx: ServerContext, graph: ScopeGraph, token_id: str) -> Caller:
    """The agent or bot the verified token `token_id` is, read again so a revocation since
    the verifier is seen; acting for the person whose grant it presents, if any."""
    actor = f"token:{token_id}"
    record = ctx.store.get_token(token_id)
    if record is None or record.revoked_at is not None:
        _refuse(ctx, "refused_token", actor=actor, related_id=token_id)
        raise Unauthenticated()
    if record.kind == "bot":
        if suspended(record, graph):
            _refuse(ctx, "refused_suspended_token", actor=actor, related_id=token_id)
            raise Forbidden("token_suspended")
        principal_id = f"bot:{token_id}"
    else:
        principal_id = f"agent:{token_id}"
    header = request.headers.get(OBO_HEADER)
    if header is None:
        if record.person_id is None:  # a bot: bound to its scopes, not to a person
            reader = Reader(person_id=principal_id, scopes=frozenset(record.scopes))
        else:
            reader = graph.reader(record.person_id)
        return Caller(
            principal=Principal(id=principal_id, person_id=record.person_id, kind="agent"),
            person_id=record.person_id,
            reader=reader,
            actor=actor,
            on_behalf_of=None,
            token=record,
            admin=False,  # an agent never carries its person's admin rights
        )
    grant = read_grant(header, secret=ctx.session_secret, now=ctx.clock())
    if grant is None or grant[1] != token_id or ctx.store.get_person(grant[0]) is None:
        _refuse(ctx, "refused_on_behalf_of", actor=actor, related_id=token_id)
        raise OnBehalfOfRejected()
    person_id = grant[0]
    if record.kind == "bot":
        # Only the bound scopes the person reads: never a person scope.
        scopes = frozenset(s for s in record.scopes if graph.can_read(person_id, s))
        reader = Reader(person_id=person_id, scopes=scopes)
    else:
        reader = graph.reader(person_id)
    # Every on-behalf-of request is audit-logged, reads included.
    audit(
        ctx.store,
        action="on_behalf_of",
        item_id=None,
        related_id=token_id,
        actor=actor,
        on_behalf_of=person_id,
        now=ctx.clock(),
    )
    return Caller(
        principal=Principal(id=principal_id, person_id=person_id, kind="agent"),
        person_id=person_id,
        reader=reader,
        actor=actor,
        on_behalf_of=person_id,
        token=record,
        admin=False,
    )
