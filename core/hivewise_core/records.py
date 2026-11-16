"""Supporting records that are not items, and the keyed-hash rules."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Sequence
from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from hivewise_core.errors import StoreError
from hivewise_core.schema import EXCERPT_MAX, ITEM_ID_PATTERN, Author, Scope, normalise_claim


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    @classmethod
    def build(cls, **fields: Any) -> Self:
        """A validated record; StoreError naming only the type, never an input, if invalid."""
        try:
            return cls.model_validate(fields)
        except ValidationError as exc:
            raise StoreError(f"invalid {cls.__name__}: {type(exc).__name__}") from exc

    def replace(self, **update: Any) -> Self:
        """A revalidated copy with fields changed, through build."""
        return self.build(**{**self.model_dump(), **update})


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


# --- team records --------------------------------------------------------------------------


class Identities(_Record):
    """A person's linked identities. Speaker names are linked only once confirmed."""

    oidc_subject: str | None = None
    slack_user_id: str | None = None
    git_email: str | None = None
    speaker_names: list[str] = Field(default_factory=list)


class Person(_Record):
    """A person. `admin_demoted` records that an admin took `admin` away, so a sign-in with
    an email `[server] admin_emails` lists never grants it back; granting it clears it."""

    person_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    identities: Identities = Field(default_factory=Identities)
    teams: list[str] = Field(default_factory=list)
    org: str | None = None
    admin: bool = False
    admin_demoted: bool = False


class KeyRecord(_Record):
    """An enrolled device key. public_key is base64url, no padding, of the 32 raw bytes."""

    key_id: str
    person_id: str
    device_label: str
    public_key: str
    enrolled_at: AwareDatetime
    revoked_at: AwareDatetime | None = None
    compromised_since: AwareDatetime | None = None
    reason: str | None = None


def bot_scopes_valid(scopes: Sequence[str]) -> bool:
    """Whether scopes may bind a bot token: at least one, and each a team or org scope.

    A bot never reads a person scope, so neither a person scope nor `*` nor any text that is
    not a scope may bind one.
    """
    if not scopes:
        return False
    for text in scopes:
        try:
            scope = Scope.parse(text)
        except ValueError:
            return False
        if scope.kind not in ("team", "org"):
            return False
    return True


class TokenRecord(_Record):
    """An issued agent or bot token. The secret itself is never stored, only its SHA-256.

    A person token is bound to its person, who owns it, and carries no scopes. A bot token is
    bound to a fixed list of team and org scopes, never a person, and has an owner.
    """

    token_id: str = Field(pattern=ITEM_ID_PATTERN)
    secret_hash: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    kind: Literal["person", "bot"]
    person_id: str | None = None
    scopes: list[str] = Field(default_factory=list)
    owner: str = Field(min_length=1)
    label: str = Field(min_length=1)
    issued_at: AwareDatetime
    revoked_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _bound_to_a_person_or_scopes(self) -> TokenRecord:
        if self.kind == "person":
            if self.person_id is None or self.scopes or self.owner != self.person_id:
                raise ValueError("a person token is bound to its owner and carries no scopes")
        elif self.person_id is not None or not bot_scopes_valid(self.scopes):
            raise ValueError("a bot token is bound to team or org scopes and no person")
        return self


class Dispute(_Record):
    id: str = Field(min_length=26, max_length=26)
    scope: str
    item_ids: list[str] = Field(min_length=1)
    owner: str | None
    opened_at: AwareDatetime
    closed_at: AwareDatetime | None = None
    ruling_id: str | None = None


class Principal(_Record):
    """Who acts: a person, or an agent acting for one."""

    id: str
    person_id: str | None
    kind: Literal["human", "agent"]


class Vote(_Record):
    item_id: str
    principal: Principal
    value: Literal["helpful", "wrong"]
    note: str | None
    flags: list[str] = Field(default_factory=list)
    time: AwareDatetime


class NoticeKind(StrEnum):
    WIDER_CONFLICT = "wider_conflict"
    CO_CONTRIBUTOR = "co_contributor"
    HELD = "held"
    CONTESTED = "contested"
    # Each of the question notices names the question in item_id.
    QUESTION_ASSIGNED = "question_assigned"
    ANSWER_PROPOSED = "answer_proposed"
    QUESTION_ANSWERED = "question_answered"


class Notice(_Record):
    """A message for one person's review queue.

    A CO_CONTRIBUTOR notice carries item_id=None and only the recipient's own merged entry's
    source link, excerpt and captured_at, never the removed item's claim.
    """

    id: str = Field(min_length=26, max_length=26)
    recipient: str
    kind: NoticeKind
    item_id: str | None
    source_link: str | None
    excerpt: str | None = Field(default=None, max_length=EXCERPT_MAX)
    captured_at: AwareDatetime | None
    created_at: AwareDatetime
    dismissed_at: AwareDatetime | None = None


def author_keys(author: Author) -> list[str]:
    keys: list[str] = []
    if author.person_id is not None:
        keys.append(f"person:{author.person_id}")
    keys.append(f"name:{normalise_claim(author.display_name)}")
    return keys


def forget_keys(author: Author, *, everyone: bool) -> list[str | None]:
    """The keys a forget writes its tombstones under, for every adapter and for withdrawal:
    the author's keys, and the author-free key (None) when the forget is for everyone."""
    keys: list[str | None] = [*author_keys(author)]
    if everyone:
        keys.append(None)
    return keys


def keyed_hash(secret: str, content_hash: str, author_key: str | None) -> str:
    message = content_hash if author_key is None else f"{content_hash}|{author_key}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
