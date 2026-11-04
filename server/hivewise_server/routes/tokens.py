"""Tokens over HTTP: issue, list, revoke, a bot's new owner, and the on-behalf-of exchange.

Every handler resolves its caller, then reads its body (its only await), then runs its store
calls inside the caller's one acting block. A token's secret hash is never in a response. An
id the caller may not act on answers exactly as an unknown id does, and is audited.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hivewise_core.errors import NotFound
from hivewise_core.ingest_context import audit
from hivewise_core.records import TokenRecord, bot_scopes_valid
from hivewise_core.sanitize import one_line_safe
from hivewise_server.context import ServerContext
from hivewise_server.handlers import holds_nul
from hivewise_server.principals import Caller, forbid, resolve_caller
from hivewise_server.routes import RouteSpec, ctx_of, json_body
from hivewise_server.tokens import TOKEN_ID_PATTERN, issue_token, seal_grant

# A label becomes the display name on a bot's kb_add candidates, which reviewers see and
# classify prompts read: one safe line of at most this many characters.
LABEL_LIMIT = 64


class IssueTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    kind: Literal["person", "bot"]
    scopes: list[str] = []
    owner: str | None = None


class RevokeTokenBody(BaseModel):
    """No fields: the body is `{}`, read so the JSON content-type rule holds."""

    model_config = ConfigDict(extra="forbid")


class UpdateTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: str


class OboBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_id: str = Field(pattern=TOKEN_ID_PATTERN)


def _public(record: TokenRecord) -> dict[str, object]:
    """The record as a response holds it: never its secret hash."""
    dumped: dict[str, object] = record.model_dump(mode="json", exclude={"secret_hash"})
    return dumped


def _audited_id(token_id: str) -> str | None:
    """A path's token id as an audit row may hold it: only an id-shaped one, so no other text
    a caller put in the path reaches the ids-only log."""
    return token_id if re.fullmatch(TOKEN_ID_PATTERN, token_id) else None


def _stored(ctx: ServerContext, token_id: str) -> TokenRecord | None:
    """The token a path names, or None, as for an absent id, when the path text is not of
    the token-id shape (U+0000 included): such text never reaches the store, where a NUL
    would be a StoreError on Postgres."""
    if _audited_id(token_id) is None:
        return None
    return ctx.store.get_token(token_id)


def _refused(ctx: ServerContext, caller: Caller, action: str, token_id: str) -> NotFound:
    """Audit `refused_<action>` on the token id, before the unknown-id answer is raised.
    Neither the row nor the exception holds path text that is not an id."""
    audited = _audited_id(token_id)
    audit(
        ctx.store,
        action=f"refused_{action}",
        item_id=None,
        related_id=audited,
        actor=caller.actor,
        now=ctx.clock(),
    )
    return NotFound(audited or "token")


def _may_revoke(caller: Caller, record: TokenRecord) -> bool:
    """An admin, or the token's owner. A bot caller without on-behalf-of has no person, so it
    owns no token, and a bot record's person (None) never counts: only its owner does."""
    return caller.admin or (caller.person_id is not None and caller.person_id == record.owner)


def _owner_reads_every_scope(ctx: ServerContext, owner: str, scopes: list[str]) -> None:
    graph = ctx.graph()
    if not all(graph.can_read(owner, scope) for scope in scopes):
        raise ValueError("owner cannot read every bound scope")


async def issue(request: Request) -> Response:
    """POST /v1/tokens: a person token for the human caller, or a bot an admin binds to team
    or org scopes and an owner who reads each of them. The text is in this response only."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    body = await json_body(request, IssueTokenBody)
    with caller.acting(ctx.store):
        if body.kind == "person":
            if not caller.is_human or caller.person_id is None:
                forbid(ctx, caller, "humans_only", action="issue_token")
            if body.scopes:
                raise ValueError("a person token has no scopes")
            person_id: str | None = caller.person_id
            owner = caller.person_id
        else:
            if not caller.admin:
                forbid(ctx, caller, "admins_only", action="issue_token")
            # Checked before the record's validator, so a bad binding answers 400, not 409.
            if not bot_scopes_valid(body.scopes):
                raise ValueError("bot scopes must be team or org scopes")
            if body.owner is None:
                raise ValueError("a bot token needs an owner")
            _owner_reads_every_scope(ctx, body.owner, body.scopes)
            person_id, owner = None, body.owner
        label = one_line_safe(body.label, limit=LABEL_LIMIT)
        if not label:
            raise ValueError("label is empty")
        text, record = issue_token(
            ctx.store,
            kind=body.kind,
            label=label,
            person_id=person_id,
            scopes=body.scopes,
            owner=owner,
            now=ctx.clock(),
            actor=caller.actor,
        )
    return JSONResponse({"token": text, "record": _public(record)}, status_code=201)


async def list_tokens(request: Request) -> Response:
    """GET /v1/tokens: the caller's own tokens; `?person_id=` names another person's for an
    admin, and from anyone else any id but their own answers as an unknown one does. A bot
    holds no token. A read: nothing is audited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    named = request.query_params.get("person_id")
    # Each NotFound names a fixed word, never the query's text, which may be anything pasted.
    with caller.acting(ctx.store):
        if caller.is_bot or caller.person_id is None:
            if named is not None:
                raise NotFound("person")
            tokens: list[TokenRecord] = []
        elif named is None:
            tokens = ctx.store.list_tokens(caller.person_id)
        elif named == caller.person_id or caller.admin:
            # No person id holds U+0000 (Postgres TEXT cannot store it), so such a name is
            # answered as an absent person's, with no store read.
            tokens = [] if holds_nul((named,)) else ctx.store.list_tokens(named)
        else:
            raise NotFound("person")
    return JSONResponse({"data": [_public(token) for token in tokens]})


async def revoke(request: Request) -> Response:
    """POST /v1/tokens/{token_id}/revoke: by an admin, or by the token's owner (a person
    token's owner is its person). Revoking again changes nothing."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    await json_body(request, RevokeTokenBody)
    token_id = request.path_params["token_id"]
    with caller.acting(ctx.store):
        record = _stored(ctx, token_id)
        if record is None or not _may_revoke(caller, record):
            raise _refused(ctx, caller, "revoke_token", token_id)
        revoked = ctx.store.revoke_token(token_id, revoked_at=ctx.clock(), actor=caller.actor)
    return JSONResponse(_public(revoked))


async def update(request: Request) -> Response:
    """PATCH /v1/tokens/{token_id}: an admin names a bot a new owner, who must read every
    bound scope; this is how a suspended bot resumes. To anyone else it is an unknown id."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    body = await json_body(request, UpdateTokenBody)
    token_id = request.path_params["token_id"]
    with caller.acting(ctx.store):
        record = _stored(ctx, token_id)
        if record is None or not caller.admin:
            raise _refused(ctx, caller, "update_token", token_id)
        if record.kind != "bot":
            raise ValueError("only a bot token has an owner to change")
        _owner_reads_every_scope(ctx, body.owner, record.scopes)
        updated = record.replace(owner=body.owner)
        now = ctx.clock()
        with ctx.store.batch():
            ctx.store.put_token(updated, actor=caller.actor)
            audit(
                ctx.store,
                action="token_owner_changed",
                item_id=None,
                related_id=token_id,
                actor=caller.actor,
                now=now,
            )
    return JSONResponse(_public(updated))


async def issue_obo(request: Request) -> Response:
    """POST /v1/obo: the human caller lets one agent or bot token act for them, with a grant
    shown once and stored nowhere.

    The token record is never read, so every id of the token shape, live, revoked or unknown,
    gets a grant alike and the exchange tells no one whether a token exists; a grant is read
    only beside its own token's valid bearer, so one for a token that cannot authenticate is
    inert.
    """
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    body = await json_body(request, OboBody)
    with caller.acting(ctx.store):
        if not caller.is_human or caller.person_id is None:
            forbid(ctx, caller, "humans_only", action="issue_obo", related_id=body.token_id)
        now, ttl = ctx.clock(), timedelta(minutes=ctx.server.obo_minutes)
        grant = seal_grant(
            caller.person_id, body.token_id, secret=ctx.session_secret, now=now, ttl=ttl
        )
        audit(
            ctx.store,
            action="issue_obo",
            item_id=None,
            related_id=body.token_id,
            actor=caller.person_id,
            now=now,
        )
    # The grant's own expiry: sealed values keep whole seconds.
    expires_at = (now + ttl).replace(microsecond=0).isoformat()
    return JSONResponse({"grant": grant, "expires_at": expires_at}, status_code=201)


ROUTES: list[RouteSpec] = [
    ("/v1/tokens", ["POST"], issue),
    ("/v1/tokens", ["GET"], list_tokens),
    ("/v1/tokens/{token_id}/revoke", ["POST"], revoke),
    ("/v1/tokens/{token_id}", ["PATCH"], update),
    ("/v1/obo", ["POST"], issue_obo),
]
