"""Supporting records that are not items, and the keyed-hash rules."""

from __future__ import annotations

import hashlib
import hmac
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from hivewise_core.schema import Author, normalise_claim


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AuditEvent(_Record):
    """Who did what to which item. Never carries claim text or hashes."""

    time: AwareDatetime
    actor: str
    on_behalf_of: str | None
    action: str
    item_id: str | None
    related_id: str | None = None  # the other end of a link or unlink event


class TombstoneKind(StrEnum):
    FORGET = "forget"
    RETRACTION = "retraction"


class Tombstone(_Record):
    item_id: str
    keyed_hash: str
    kind: TombstoneKind
    time: AwareDatetime


class ConnectorState(_Record):
    connector: str
    scope: str
    cursor: str
    updated_at: AwareDatetime


class KBMeta(_Record):
    embedding_model: str
    embedding_dimension: int
    schema_version: int
    secret: str = Field(repr=False)


def author_keys(author: Author) -> list[str]:
    keys: list[str] = []
    if author.person_id is not None:
        keys.append(f"person:{author.person_id}")
    keys.append(f"name:{normalise_claim(author.display_name)}")
    return keys


def keyed_hash(secret: str, content_hash: str, author_key: str | None) -> str:
    message = content_hash if author_key is None else f"{content_hash}|{author_key}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
