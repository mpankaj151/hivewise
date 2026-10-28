"""The Store protocol every adapter implements, and its request and result types."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from hivewise_core.errors import StoreError
from hivewise_core.records import AuditEvent, ConnectorState, KBMeta, Tombstone, TombstoneKind
from hivewise_core.schema import Author, Item, Kind, LinkType, Scope, SignedCore, Source, Status

Clock = Callable[[], datetime]

# The most hits one search returns: SearchQuery.k's ceiling, for callers that filter after k.
SEARCH_MAX = 1000


class Reader(BaseModel):
    """The principal a read is performed for. scopes=None is unrestricted (solo mode only)."""

    model_config = ConfigDict(frozen=True)

    person_id: str
    scopes: frozenset[str] | None

    def can_read(self, scope: Scope | str) -> bool:
        return self.scopes is None or str(scope) in self.scopes


class SearchQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str | None = None
    vector: list[float] | None = None
    scopes: set[str] | None = None
    statuses: set[Status] | None = None
    kinds: set[Kind] | None = None
    project: str | None = None
    topics: set[str] | None = None
    valid_from: AwareDatetime | None = None
    valid_to: AwareDatetime | None = None
    ingested_from: AwareDatetime | None = None
    ingested_to: AwareDatetime | None = None
    as_of: AwareDatetime | None = None
    k: int = Field(default=10, ge=1, le=SEARCH_MAX)


class SearchHit(BaseModel):
    item: Item
    score: float
    keyword_rank: int | None
    vector_rank: int | None


class HistoryEntry(BaseModel):
    time: AwareDatetime
    kind: Literal["supersedes", "superseded_by", "audit"]
    item_id: str
    action: str | None = None


class InsertOutcome(StrEnum):
    CREATED = "created"
    PROMOTED = "promoted"
    NOOP = "noop"
    REJECTED = "rejected"


class InsertResult(BaseModel):
    id: str
    outcome: InsertOutcome
    reason: str | None = None


class ErasureReport(BaseModel):
    item_id: str
    removed: bool
    tombstones: int
    unlinked: int
    restored: list[str]
    co_contributors: list[str]


class Capabilities(BaseModel):
    vector_search: bool
    row_level_security: bool
    history_rewrite: bool


class Store(Protocol):
    """M1 subset of the spec's store interface.

    M3 extends it with keys, tokens, disputes, votes and questions.
    """

    # Transactions. Inside `with store.batch():` every mutating call joins one transaction:
    # a clean exit commits all of them, an exception that leaves the block rolls all of them
    # back, and reads inside see the uncommitted writes. Outside a batch each mutating call is
    # its own transaction. Batches do not nest: batch() inside a batch raises StoreError.
    def batch(self) -> AbstractContextManager[None]: ...

    # Items and candidates. put_candidate, and insert for a row it would create, refuse an
    # item carrying links, merged_sources or corroborated_by: those arrive only through link()
    # and merge(). For an id that already has a row, insert ignores the incoming collections
    # and the stored ones stand.
    def put_candidate(self, item: Item) -> None: ...
    def edit_candidate(self, item_id: str, core: SignedCore) -> Item: ...
    def list_candidates(self, reviewer: str) -> list[Item]: ...
    def discard_candidate(self, item_id: str, *, actor: str) -> None: ...
    def approve(self, item_id: str, approver: str) -> Item: ...
    def insert(self, items: Sequence[Item], *, actor: str) -> list[InsertResult]: ...

    # Server-managed fields
    def merge(
        self,
        target_id: str,
        item_id: str,
        sources: Sequence[Source],
        corroborator: str | None,
        *,
        author: Author,
        content_hash: str,
        signer_key_id: str | None = None,
        actor: str,
    ) -> list[str]: ...
    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None: ...
    def update_state(
        self,
        item_id: str,
        *,
        status: Status | None = None,
        valid_to: datetime | None | Literal["clear"] = None,
        trust: float | None = None,
        flags: Sequence[str] | None = None,
        audit_action: str = "update_state",
        actor: str,
    ) -> Item: ...
    def link(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None: ...
    def unlink(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None: ...

    # Reads
    def get(self, item_id: str, reader: Reader) -> Item | None: ...
    def search(self, query: SearchQuery, reader: Reader) -> list[SearchHit]: ...
    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]: ...
    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]: ...
    def find_by_content_hash(self, content_hash: str, scope: str) -> list[Item]:
        """Live items in `scope` whose content_hash matches, ascending id."""
        ...

    # Erasure
    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport: ...

    # Supporting records
    def get_cursor(self, connector: str, scope: str) -> ConnectorState | None: ...
    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState: ...
    def append_audit(self, event: AuditEvent) -> None: ...
    def query_audit(
        self, *, item_id: str | None = None, since: datetime | None = None
    ) -> list[AuditEvent]: ...
    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone: ...
    def has_tombstone(self, keyed_hash: str) -> Tombstone | None: ...
    def tombstones_since(self, since: datetime) -> list[Tombstone]: ...
    def get_meta(self) -> KBMeta: ...

    @property
    def capabilities(self) -> Capabilities: ...


def refuse_managed_collections(item: Item, operation: str) -> None:
    """Raise StoreError when an incoming item carries a collection only the store may fill."""
    carried = [
        name
        for name, entries in (
            ("links", item.links),
            ("merged_sources", item.merged_sources),
            ("corroborated_by", item.corroborated_by),
        )
        if entries
    ]
    if carried:
        raise StoreError(
            f"{operation} refuses {item.core.id}: it carries {', '.join(carried)}, "
            "which only link() and merge() may write"
        )
