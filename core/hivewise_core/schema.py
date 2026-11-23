"""The Hivewise item schema: signed core, managed fields, and the hashing rules."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

import rfc8785
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    ValidationError,
    computed_field,
    field_validator,
    model_validator,
)
from ulid import ULID

from hivewise_core.errors import StoreError

SCHEMA_VERSION = 1
EXCERPT_MAX = 280
_TRAILING_PUNCTUATION = ".!?;:,"
_WHITESPACE = re.compile(r"\s+")
# The combining diacritics FTS5's unicode61 drops from a token, from SQLite's
# sqlite3Fts5UnicodeIsdiacritic: U+0300-0304, 0306-030C, 030F, 0311, 031B, 0323-0328,
# 032D-032E and 0330-0331.
_DIACRITICS = frozenset(
    [
        *range(0x300, 0x305),
        *range(0x306, 0x30D),
        0x30F,
        0x311,
        0x31B,
        *range(0x323, 0x329),
        0x32D,
        0x32E,
        0x330,
        0x331,
    ]
)


class Kind(StrEnum):
    FACT = "fact"
    DECISION = "decision"
    HOW_TO = "how-to"
    PREFERENCE = "preference"
    OPEN_QUESTION = "open_question"


# The kinds that hold knowledge: every kind but the question.
KNOWLEDGE_KINDS: frozenset[Kind] = frozenset(
    {Kind.FACT, Kind.DECISION, Kind.HOW_TO, Kind.PREFERENCE}
)


class Status(StrEnum):
    CANDIDATE = "candidate"
    EXPIRED = "expired"
    REMOVED = "removed"
    ACTIVE = "active"
    CONTESTED = "contested"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"
    HELD = "held"
    ANSWERED = "answered"


LIVE_STATUSES: frozenset[Status] = frozenset({Status.ACTIVE, Status.CONTESTED, Status.DISPUTED})
SERVABLE_STATUSES: frozenset[Status] = LIVE_STATUSES


class LinkType(StrEnum):
    SUPERSEDES = "supersedes"
    REFINES = "refines"
    DISPUTES = "disputes"
    ANSWERS = "answers"
    DUPLICATE_OF = "duplicate_of"
    RELATED = "related"
    # A cross-scope link is stored with the narrower end, pointing at the wider one: these
    # say the wider item supersedes or refines the narrower one that holds the link.
    SUPERSEDED_BY = "superseded_by"
    REFINED_BY = "refined_by"
    # Stored on a question, pointing at the wider item that answers it.
    ANSWERED_BY = "answered_by"


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetimes must be timezone-aware")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Scope(_Model):
    kind: Literal["person", "team", "org"]
    id: str = Field(min_length=1)

    def __str__(self) -> str:
        return f"{self.kind}:{self.id}"

    @classmethod
    def parse(cls, text: str) -> Scope:
        kind, sep, ident = text.partition(":")
        if not sep or kind not in ("person", "team", "org"):
            raise ValueError(f"not a scope: {text!r}")
        # An id is one line: no outer whitespace, and no control, format or line-separator
        # character. The rule lives here, not on the model, so a row a store holds still loads.
        if ident != ident.strip() or any(
            unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") for char in ident
        ):
            raise ValueError(f"not a scope: {text!r}")
        return cls(kind=kind, id=ident)  # type: ignore[arg-type]


class Author(_Model):
    person_id: str | None
    display_name: str = Field(min_length=1)
    harvester_id: str = Field(min_length=1)


class Source(_Model):
    type: str = Field(min_length=1)
    link: str = Field(min_length=1)
    excerpt: str | None = Field(default=None, max_length=EXCERPT_MAX)
    captured_at: datetime

    _aware = field_validator("captured_at")(_require_aware)


class Approval(_Model):
    approver: str = Field(min_length=1)
    approved_at: datetime

    _aware = field_validator("approved_at")(_require_aware)


class QuestionCore(_Model):
    asked_by: str = Field(min_length=1)
    asked_at: datetime
    origin_link: str = Field(min_length=1)

    _aware = field_validator("asked_at")(_require_aware)


class SignedCore(_Model):
    """The fields a harvester signs. Immutable after approval."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: str = Field(min_length=26, max_length=26)
    schema_version: int = SCHEMA_VERSION
    kind: Kind
    claim: str = Field(min_length=1)
    topics: list[str] = Field(default_factory=list)
    project: str | None = None
    scope: Scope
    author: Author
    valid_from: datetime
    valid_from_explicit: bool
    sources: list[Source] = Field(min_length=1)
    extraction_confidence: float = Field(ge=0.0, le=1.0)
    approval: Approval | None = None
    question: QuestionCore | None = None

    _aware = field_validator("valid_from")(_require_aware)

    @model_validator(mode="after")
    def _question_matches_kind(self) -> SignedCore:
        if (self.kind == Kind.OPEN_QUESTION) != (self.question is not None):
            raise ValueError("question is required exactly when kind is open_question")
        return self


class Link(_Model):
    type: LinkType
    to_id: str = Field(min_length=26, max_length=26)


class MergedSource(_Model):
    entry_id: str
    item_id: str
    author: Author
    content_hash: str
    signer_key_id: str | None
    ingested_at: datetime
    source: Source

    _aware = field_validator("ingested_at")(_require_aware)


class Corroboration(_Model):
    entry_id: str
    person_id: str
    signer_key_id: str | None
    ingested_at: datetime

    _aware = field_validator("ingested_at")(_require_aware)


class QuestionState(_Model):
    assigned_expert: str | None = None
    escalations: list[datetime] = Field(default_factory=list)
    proposed_answers: list[str] = Field(default_factory=list)
    answered_by: str | None = None
    closed_at: datetime | None = None

    @field_validator("escalations")
    @classmethod
    def _aware_escalations(cls, value: list[datetime]) -> list[datetime]:
        return [_require_aware(each) for each in value]

    @field_validator("closed_at")
    @classmethod
    def _aware_optional(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _require_aware(value)


class Item(BaseModel):
    """A signed core plus the server-managed fields."""

    model_config = ConfigDict(extra="forbid")

    core: SignedCore
    signature: str | None = None
    signer_key_id: str | None = None
    status: Status
    valid_to: datetime | None = None
    links: list[Link] = Field(default_factory=list)
    merged_sources: list[MergedSource] = Field(default_factory=list)
    corroborated_by: list[Corroboration] = Field(default_factory=list)
    trust: float = Field(default=0.5, ge=0.0, le=1.0)
    flags: list[str] = Field(default_factory=list)
    ingested_at: datetime | None = None
    question_state: QuestionState | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def content_hash(self) -> str:
        return content_hash(self.core.claim, self.core.scope)

    @field_validator("valid_to", "ingested_at")
    @classmethod
    def _aware_optional(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _require_aware(value)

    @model_validator(mode="wrap")
    @classmethod
    def _claimed_content_hash(cls, data: Any, handler: ModelWrapValidatorHandler[Item]) -> Item:
        """Accept the computed content_hash a dump carries, and refuse one that does not match."""
        if not (isinstance(data, dict) and "content_hash" in data):
            return handler(data)
        rest = dict(data)
        claimed = rest.pop("content_hash")
        item = handler(rest)
        if claimed != item.content_hash:
            raise ValueError("content_hash does not match the claim and scope")
        return item

    @model_validator(mode="after")
    def _consistent(self) -> Item:
        if self.valid_to is not None and self.valid_to < self.core.valid_from:
            raise ValueError("valid_to must not precede valid_from")
        for link in self.links:
            if link.to_id == self.core.id:
                raise ValueError("an item cannot link to itself")
        return self

    def replace(self, **update: Any) -> Item:
        """A revalidated copy with managed fields changed. Signed fields are never touched here."""
        data = self.model_dump(exclude={"content_hash"})
        data.update(update)
        try:
            return Item.model_validate(data)
        except ValidationError as exc:
            raise StoreError(str(exc)) from exc


def normalise_claim(claim: str) -> str:
    text = unicodedata.normalize("NFKC", claim).casefold()
    text = _WHITESPACE.sub(" ", text).strip()
    return text.rstrip(_TRAILING_PUNCTUATION).rstrip()


def _folded(char: str) -> str:
    """unicode61's default remove_diacritics=1 for one token character: a letter that is an
    ASCII letter with one diacritic becomes that letter; one with two diacritics, and every
    letter of another script, is kept."""
    parts = unicodedata.normalize("NFD", char)
    if (
        len(parts) == 2
        and parts[0].isascii()
        and parts[0].isalpha()
        and ord(parts[1]) in _DIACRITICS
    ):
        return parts[0]
    return char


def search_tokens(text: str) -> list[str]:
    """The words keyword search indexes and matches, by the rules of SQLite FTS5's unicode61
    tokenizer with its defaults, the reference, applied to `normalise_claim(text)`.

    Letters (L*), numbers (N*) and private-use characters (Co) are token characters, and
    every other character separates, so a hostname, path, email or version is its words.
    Diacritics fold from Latin letters only: a letter that is an ASCII letter with one
    diacritic becomes that letter ("café" is "cafe"), while a letter with two diacritics
    ("ệ") and every letter of another script ("й", "が", "ά") is kept. A standalone
    combining diacritic of unicode61's set is dropped from its token; any other combining
    mark separates. An adapter whose own tokenizer differs indexes and queries these words.
    """
    words: list[str] = []
    word: list[str] = []
    for char in normalise_claim(text):
        if ord(char) in _DIACRITICS:
            continue
        category = unicodedata.category(char)
        if category[0] in ("L", "N") or category == "Co":
            word.append(_folded(char))
        elif word:
            words.append("".join(word))
            word = []
    if word:
        words.append("".join(word))
    return words


def search_phrases(text: str) -> list[list[str]]:
    """The phrases a keyword query matches, any one of them: the `search_tokens` of each
    space-separated word of `normalise_claim(text)`, in order, for each word that has any.

    SQLite's adapter quotes each such word, its double quotes dropped, as one FTS5 phrase, so
    a word with punctuation in it ("alice@example.com") matches its tokens as a contiguous
    run and never one token alone.
    """
    return [
        tokens
        for word in normalise_claim(text).split()
        if (tokens := search_tokens(word.replace('"', "")))
    ]


def content_hash(claim: str, scope: Scope) -> str:
    payload = f"{normalise_claim(claim)}\n{scope}".encode()
    return hashlib.sha256(payload).hexdigest()


def canonical_signed_json(core: SignedCore) -> bytes:
    data: bytes = rfc8785.dumps(core.model_dump(mode="json"))
    return data


# The shape new_item_id emits: 26 Crockford base32 characters, upper case. Every check of an
# id's shape, a token id's included, matches this one pattern.
ITEM_ID_PATTERN = r"^[0-9A-HJKMNP-TV-Z]{26}$"


def new_item_id() -> str:
    return str(ULID())


def item_json_schema() -> dict[str, Any]:
    return SignedCore.model_json_schema(mode="serialization")
