"""A person's device keys over HTTP: GET /v1/keys lists them, and POST
/v1/keys/{key_id}/revoke revokes one through compromise_key.

Every handler resolves its caller, then reads its body (its only await), then runs its store
calls inside the caller's one acting block; revoke, which is human-only, refuses anyone but
a person in person first, in an acting block of its own, before its body is read
(`run_path_handler`'s order). Only a human revokes, the key's person or an
admin (spec Identity and scopes > Harvester keys); a key the caller may not revoke answers
exactly as an unknown one does, and core audits the refusal.
"""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hivewise_core.errors import NotFound
from hivewise_core.ingest_context import audit
from hivewise_core.keys import KEY_ID_PATTERN
from hivewise_core.portable.layout import converts_to_utc
from hivewise_core.privacy.redact import redact_line
from hivewise_core.records import KeyRecord
from hivewise_core.withdrawal import compromise_key
from hivewise_server.handlers import human_person, refuse_nul
from hivewise_server.principals import resolve_caller
from hivewise_server.routes import RouteSpec, ctx_of, envelope, json_body

# What a refusal of text holding U+0000 names, on every keys route.
KEYS_API_TEXT = "keys API text"


class RevokeKeyBody(BaseModel):
    """Both fields optional, so `{}` revokes with no compromise time and no reason."""

    model_config = ConfigDict(extra="forbid")

    compromised_since: datetime | None = None
    reason: str | None = None


def _key_shaped(key_id: str) -> str | None:
    """A path's key id when it has the shape key_id_for emits, so no other text a caller put
    in the path reaches the ids-only audit log or the store."""
    return key_id if re.fullmatch(KEY_ID_PATTERN, key_id) else None


async def list_keys(request: Request) -> Response:
    """GET /v1/keys: `{"data": [KeyRecord...]}`, the caller's own keys; `?person_id=` names
    another person's for an admin, and from anyone else any id but their own answers as an
    unknown one does. A bot holds no key. A read: nothing is audited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    named = request.query_params.get("person_id")
    refuse_nul(KEYS_API_TEXT, (named,))
    # Each NotFound names a fixed word, never the query's text, which may be anything pasted.
    with caller.acting(ctx.store):
        if caller.is_bot or caller.person_id is None:
            if named is not None:
                raise NotFound("person")
            keys: list[KeyRecord] = []
        elif named is None or named == caller.person_id:
            keys = ctx.store.list_keys(caller.person_id)
        elif caller.admin:
            keys = ctx.store.list_keys(named)
        else:
            raise NotFound("person")
    return JSONResponse({"data": [key.model_dump(mode="json") for key in keys]})


async def revoke(request: Request) -> Response:
    """POST /v1/keys/{key_id}/revoke: `{"data": CompromiseReport}`, naming only items the
    caller's reader reads, every list (and so every count) computed over those alone.

    Only a human revokes: an agent, a bot and an on-behalf-of caller are `humans_only`,
    audited `refused_revoke_key` (an on-behalf-of caller's row names whom it acted for). Text
    holding U+0000 is refused, and a `compromised_since` without a UTC offset is a
    `ValueError` (never read as UTC), as is one that overflows on conversion to UTC, before
    compromise_key runs. The reason is stored as the deterministic redaction rules and
    [privacy] blocklist leave it, as one line, as `kb key revoke` stores it (`redact_line`).
    An unknown key, and one the caller may not revoke, are 404 alike, and each is audited: an
    unknown one `refused_revoke_key` here (on the key id when it has the key-id shape), an
    unreadable one `refused_revoke` by core.
    """
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    key_id = request.path_params["key_id"]
    # The human check first, in its own acting block (which holds no await), before the body
    # is read, as run_path_handler orders it: anyone but a person in person is humans_only,
    # whatever its body.
    with caller.acting(ctx.store):
        person_id = human_person(ctx, caller, "revoke_key", related_id=_key_shaped(key_id))
    body = await json_body(request, RevokeKeyBody)
    with caller.acting(ctx.store):
        refuse_nul(KEYS_API_TEXT, (key_id, body.reason))
        since = body.compromised_since
        # One that overflows on conversion to UTC is refused alike: no adapter stores it.
        if since is not None and (since.utcoffset() is None or not converts_to_utc(since)):
            raise ValueError("compromised_since needs a UTC offset")
        shaped = _key_shaped(key_id)
        if shaped is None or ctx.store.get_key(shaped) is None:
            # Core raises NotFound unaudited; every refused revocation is audited, and the
            # answer is the one an unreadable key gets.
            audit(
                ctx.store,
                action="refused_revoke_key",
                item_id=None,
                related_id=shaped,
                actor=caller.actor,
                now=ctx.clock(),
            )
            raise NotFound("key")
        reason = redact_line(body.reason, blocklist=ctx.config.privacy.blocklist)
        report = compromise_key(
            ctx.store,
            key_id,
            compromised_since=since,
            reason=reason,
            person_id=person_id,
            context=ctx.ingest_context(),
            actor=caller.actor,
            # The answer names only items the caller reads, and counts only those: a link
            # from a narrower scope, or a scope the key's person has left, never tells an
            # id's existence (the existence-oracle rule).
            reader=caller.reader,
        )
    return envelope(report)


ROUTES: list[RouteSpec] = [
    ("/v1/keys", ["GET"], list_keys),
    ("/v1/keys/{key_id}/revoke", ["POST"], revoke),
]
