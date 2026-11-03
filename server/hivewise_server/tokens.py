"""Agent and bot tokens, and on-behalf-of grants.

A token's text is `hwt_<token id>_<secret>`, shown once, in the response that issued it; the
store keeps only the secret's SHA-256. A grant is a value sealed for the purpose "obo", bound
to the person who issued it and to one token; it is shown once and stored nowhere.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal

from hivewise_core.ingest_context import audit
from hivewise_core.records import TokenRecord
from hivewise_core.schema import ITEM_ID_PATTERN, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_server.session import seal, unseal

TOKEN_PREFIX = "hwt_"
# A token id is an item id: 26 Crockford base32 characters.
TOKEN_ID_PATTERN = ITEM_ID_PATTERN
# The secret's entropy in bytes; token_urlsafe spells 32 bytes as 43 characters.
SECRET_BYTES = 32


def _secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def issue_token(
    store: Store,
    *,
    kind: Literal["person", "bot"],
    label: str,
    person_id: str | None,
    scopes: Sequence[str],
    owner: str,
    now: datetime,
    actor: str,
) -> tuple[str, TokenRecord]:
    """Store a new token, audited `issue_token`, and return its text, once, with its record.

    The record's validator enforces the binding: a person token is bound to its owner and
    carries no scopes, a bot is bound to team or org scopes and no person (StoreError
    otherwise, naming only the type).
    """
    secret = secrets.token_urlsafe(SECRET_BYTES)
    token_id = new_item_id()
    record = TokenRecord.build(
        token_id=token_id,
        secret_hash=_secret_hash(secret),
        kind=kind,
        person_id=person_id,
        scopes=list(scopes),
        owner=owner,
        label=label,
        issued_at=now,
    )
    with store.batch():
        store.put_token(record, actor=actor)
        audit(store, action="issue_token", item_id=None, related_id=token_id, actor=actor, now=now)
    return f"{TOKEN_PREFIX}{token_id}_{secret}", record


def parse_token(text: str) -> tuple[str, str] | None:
    """(token id, secret) of a token's text, or None for any other shape.

    The text is the prefix, exactly 26 Crockford base32 characters, `_`, and a non-empty rest
    taken whole as the secret: token_urlsafe emits `_` and `-`, so the text is split on its
    first `_` after the prefix only (an id holds none).
    """
    if not text.startswith(TOKEN_PREFIX):
        return None
    token_id, separator, secret = text.removeprefix(TOKEN_PREFIX).partition("_")
    if re.fullmatch(TOKEN_ID_PATTERN, token_id) is None or not separator or not secret:
        return None
    return token_id, secret


def authenticate_token(store: Store, text: str, *, now: datetime) -> TokenRecord | None:
    """The live record the token text names, or None: for a text of another shape, an id no
    record has, a revoked record, or a secret whose hash is not the stored one.

    Agent tokens do not expire, so `now` bounds nothing: a revocation stands from the moment
    it is stored, whatever time it names.
    """
    parsed = parse_token(text)
    if parsed is None:
        return None
    token_id, secret = parsed
    record = store.get_token(token_id)
    if record is None or record.revoked_at is not None:
        return None
    if not hmac.compare_digest(_secret_hash(secret), record.secret_hash):
        return None
    return record


def suspended(record: TokenRecord, graph: ScopeGraph) -> bool:
    """Whether a bot's owner no longer reads one of its bound scopes; a person token never
    is."""
    return record.kind == "bot" and any(
        not graph.can_read(record.owner, scope) for scope in record.scopes
    )


def seal_grant(
    person_id: str, token_id: str, *, secret: bytes, now: datetime, ttl: timedelta
) -> str:
    """The on-behalf-of grant by which `person_id` lets the token `token_id` act for them."""
    return seal(
        {"person_id": person_id, "token_id": token_id},
        secret=secret,
        now=now,
        ttl=ttl,
        purpose="obo",
    )


def read_grant(text: str, *, secret: bytes, now: datetime) -> tuple[str, str] | None:
    """(person id, token id) of an unexpired grant, or None for anything else: a raw OIDC
    token, a session or enrol value, an expired or tampered grant."""
    body = unseal(text, secret=secret, now=now, purpose="obo")
    if body is None:
        return None
    person_id, token_id = body.get("person_id"), body.get("token_id")
    if not isinstance(person_id, str) or not isinstance(token_id, str):
        return None
    return person_id, token_id
