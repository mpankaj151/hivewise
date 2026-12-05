"""The Store protocol every adapter implements, and its request and result types."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from hivewise_core.errors import ErasedPerson, StoreError
from hivewise_core.records import (
    AuditEvent,
    ConnectorState,
    Dispute,
    KBMeta,
    KeyRecord,
    MessageKind,
    MessageState,
    NeedsReviewChunk,
    Notice,
    OutboxMessage,
    Person,
    Principal,
    SourceState,
    TokenRecord,
    Tombstone,
    TombstoneKind,
    Vote,
)
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import (
    LIVE_STATUSES,
    Author,
    Corroboration,
    Item,
    Kind,
    LinkType,
    MergedSource,
    QuestionState,
    Scope,
    SignedCore,
    Source,
    Status,
    canonical_signed_json,
    normalise_claim,
)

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


ChainKind = Literal["supersedes", "superseded_by"]


class HistoryEntry(BaseModel):
    time: AwareDatetime
    kind: ChainKind | Literal["audit"]
    item_id: str
    action: str | None = None


# The supersede chain history() reports, by link type: the entry kind on the item that holds
# the link, then on the item it points at, each naming the other at the holder's time. A
# same-scope supersession is stored on the newer item as `supersedes`, a cross-scope one on
# the narrower item as `superseded_by`.
SUPERSEDE_CHAIN: dict[LinkType, tuple[ChainKind, ChainKind]] = {
    LinkType.SUPERSEDES: ("supersedes", "superseded_by"),
    LinkType.SUPERSEDED_BY: ("superseded_by", "supersedes"),
}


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


class StoreSnapshot(BaseModel):
    """Everything a store holds but its KB secret and its derived indexes."""

    items: list[Item]  # every row, any status, with every link, by id
    # every merged-source entry id, in the order merge appended them across every target
    merged_order: list[str]
    corroboration_order: list[str]  # every corroboration entry id, in that order
    votes: list[Vote]  # by item id, then principal id
    audit: list[AuditEvent]  # in the order written
    tombstones: list[Tombstone]  # by time, then keyed_hash
    cursors: list[ConnectorState]  # by connector, then scope
    persons: list[Person]  # by person_id
    keys: list[KeyRecord]  # by key_id
    tokens: list[TokenRecord]  # by token_id
    disputes: list[Dispute]  # by opened_at, then id; closed ones too
    notices: list[Notice]  # by created_at, then id; dismissed ones too
    source_states: list[SourceState]  # by name
    messages: list[OutboxMessage]  # by created_at, then id
    needs_review: list[NeedsReviewChunk]  # by created_at, then id
    erased: list[str]  # sorted


# The ids no person may hold in the erased-persons set: `ingest` is stored as `answered_by` by
# auto-close (matching.AUTO_CLOSER), and `server` is the actor of the server's own sweeps.
RESERVED_PERSON_IDS: frozenset[str] = frozenset({"ingest", "server"})

# A KB secret: 32 random bytes as lowercase hex, as every adapter mints it.
KB_SECRET_PATTERN = r"^[0-9a-f]{64}$"

# What restore answers for a store that holds a record, or a call inside a batch.
RESTORE_NEEDS_AN_EMPTY_STORE = "restore takes a store that holds nothing yet"


class Store(Protocol):
    """The spec's store interface as far as M3b needs it.

    Items, candidates and their supporting records, plus the team records: persons, keys,
    tokens, disputes, votes and notices. Questions: an `open_question` item's state changes
    through `update_question`. Every mutating call takes an actor and is audit-logged.
    """

    # Acting for a person. Inside `with store.acting_for(person_id):` every audit row the store
    # writes, its own mutators' and append_audit's alike, carries on_behalf_of=person_id unless
    # the event already names one. acting_for(None) is a no-op block. Blocks do not nest:
    # acting_for inside a block acting for someone raises StoreError, even acting_for(None).
    # The setting is store-wide, so nothing inside a block may yield to another request.
    # Every adapter inherits the rule from ActingFor.
    def acting_for(self, person_id: str | None) -> AbstractContextManager[None]: ...

    # Transactions. Inside `with store.batch():` every mutating call joins one transaction:
    # a clean exit commits all of them, an exception that leaves the block rolls all of them
    # back, and reads inside see the uncommitted writes. Outside a batch each mutating call is
    # its own transaction. Batches do not nest: batch() inside a batch raises StoreError.
    # An error caught inside the block does not undo that call's own partial writes, so let
    # errors leave the block. An audit event written inside a batch that then raises is rolled
    # back with it, so a refusal audit that precedes a raise belongs outside the batch.
    def batch(self) -> AbstractContextManager[None]: ...

    # Items and candidates. put_candidate, and insert for a row it would create, refuse an
    # item carrying links, merged_sources or corroborated_by: those arrive only through link()
    # and merge(). For an id that already has a row, insert ignores the incoming collections
    # and the stored ones stand.
    def put_candidate(self, item: Item) -> None: ...
    def edit_candidate(self, item_id: str, core: SignedCore) -> Item: ...
    def list_candidates(
        self,
        reviewer: str | None,
        *,
        harvester_ids: Sequence[str] = (),
        reader: Reader | None = None,
    ) -> list[Item]:
        """The candidates waiting for a reviewer, each once, by id.

        Every candidate whose author's person is `reviewer` (none of those when it is None),
        and every candidate whose author's harvester id is in `harvester_ids`. A restricted
        `reader` keeps only the harvester_ids branch's rows in scopes it reads, in the query
        itself; the reviewer branch is unchanged by it. `reader=None` applies no scope clause,
        and is for core checks that serve nothing: the server's expiry sweep, a source's
        opt-out discard and its harvest's known-claim check.
        """
        ...

    def list_expired(
        self, harvester_ids: Sequence[str], *, reader: Reader | None = None
    ) -> list[Item]:
        """Every expired item whose author's harvester id is in `harvester_ids`, by id, with
        no cap; none for an empty `harvester_ids`.

        A restricted `reader` keeps only rows in scopes it reads, in the query itself, as
        list_candidates' harvester_ids branch does. `reader=None` applies no scope clause, and
        is for a source's opt-out discard alone; every reviewer-facing caller passes its
        caller's reader.
        """
        ...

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
    def update_question(self, item_id: str, state: QuestionState, *, actor: str) -> Item:
        """Replace the question state of an `open_question` item of any status; return the
        item as stored. NotFound when absent; StoreError for an item of another kind."""
        ...

    # Reads
    def get(self, item_id: str, reader: Reader) -> Item | None: ...
    def search(self, query: SearchQuery, reader: Reader) -> list[SearchHit]: ...
    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
        """Live items in `scopes` nearest the item, never the item itself and never an
        `open_question` (spec Ingest: questions are never merge targets or neighbours)."""
        ...

    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]: ...
    def list_items(
        self, reader: Reader, *, statuses: Collection[Status], scopes: Collection[str] | None = None
    ) -> list[Item]:
        """Every item with one of `statuses` in a scope `reader` reads, and in `scopes` when
        given, by id, with no cap; each as `get` gives it to that reader. The scope filter
        runs in the query. An empty `scopes` or `statuses` lists none. StoreError when a
        restricted reader asks for CANDIDATE or EXPIRED: those are private review queues."""
        ...

    def find_by_content_hash(self, content_hash: str, scope: str) -> list[Item]:
        """Live items in `scope` whose content_hash matches, ascending id."""
        ...

    def list_questions(
        self,
        *,
        scopes: Sequence[str] | None,
        statuses: Collection[Status] = frozenset({Status.ACTIVE}),
    ) -> list[Item]:
        """Every `open_question` item with one of `statuses` in one of `scopes`, by id, with
        no cap.

        scopes=None means every scope; an empty scopes returns [], never every scope. It
        takes no reader: it is for core checks, as links_to is, and every reader-facing
        caller re-reads each question it lists through `get` with its reader.
        """
        ...

    # Erasure
    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport: ...

    # Erasing a person: the lookups and deletes core's forget_person composes, as forget_item
    # composes forget. None takes a reader: they are core's erasure checks, as items_signed_by
    # is. The erased-persons set (rulings R10-1, R10-2): delete_person adds the id, and every
    # write that would store an id in the set raises ErasedPerson inside its own transaction
    # (see refuse_erased), so a refused call writes nothing, not even its audit row.
    def items_of_person(self, person_id: str, *, names: Collection[str] = ()) -> list[Item]:
        """Every item, of any status, by id, with every link: those `authored_by` the person
        (`names` are their speaker names, as given), and those in scope `person:<person_id>`."""
        ...

    def merged_sources_of_person(
        self, person_id: str, *, names: Collection[str] = ()
    ) -> list[tuple[str, MergedSource]]:
        """(target id, entry) of every merged source whose recorded author is `authored_by`
        the person, in the order merge appended them across every target."""
        ...

    def corroborations_of_person(self, person_id: str) -> list[tuple[str, str]]:
        """(target id, entry id) of every corroboration by the person, in merge order."""
        ...

    def votes_of(
        self, principal_ids: Collection[str], *, person_id: str | None = None
    ) -> list[Vote]:
        """Every vote, on any item, whose principal's id is in `principal_ids` or, when
        `person_id` is given, whose principal's person is that person; by item id, then
        principal id. No ids and no person lists none."""
        ...

    def delete_vote(self, item_id: str, principal_id: str, *, actor: str) -> bool:
        """Remove that one vote; whether a row went. Audited `delete_vote` with the item id,
        only when one went."""
        ...

    def delete_notices_to(self, recipient: str, *, actor: str) -> int:
        """Delete every notice addressed to `recipient`, dismissed or not; how many. Audited
        `delete_notices_to` with item_id None and the recipient as related_id, only when one
        went."""
        ...

    def delete_person(self, person_id: str, *, actor: str) -> bool:
        """Remove the person record and, in the same transaction, add the id to the
        erased-persons set; whether a row went (the set gains the id only then). Audited
        `delete_person` with item_id None and the id as related_id, only when one went.
        Nothing else is touched."""
        ...

    def is_erased(self, person_id: str) -> bool:
        """Whether the id is in the erased-persons set: `delete_person` removed it and no
        `put_person` has stored it since. Durable: SQLite and Postgres keep it in the
        `erased_persons` table, the memory store in an `_erased: set[str]` state attribute,
        which `batch` snapshots with the rest."""
        ...

    def erased_person_ids(self) -> list[str]:
        """Every id in the erased-persons set, sorted; read under the store's own authority.
        An operator export carries it (M5b)."""
        ...

    def mark_erased(self, person_ids: Collection[str], *, actor: str) -> int:
        """Add each id that has no stored Person record to the erased-persons set; how many
        were added (an id already in the set, or with a Person record, is left as it is).

        Each id must be one line of 1 to 64 characters with no control or format character
        (`one_line_safe(id) == id`). Otherwise the call raises
        `StoreError("mark_erased refuses an id that is not one line")` before any write,
        naming no id; and `StoreError("mark_erased refuses a reserved id")` for an id in
        RESERVED_PERSON_IDS. Deletes nothing. Audited `mark_erased` with item_id None and the
        id as related_id, once per id added. No restore calls it: `restore` writes the erased
        set itself, last in its own transaction, under the same id rule (`erasable_ids`, run
        by `restore_checks`), and audits it only through the snapshot's own rows.
        """
        ...

    def delete_key(self, key_id: str, *, actor: str) -> bool:
        """Remove the key record; whether a row went. Audited `delete_key` with item_id None
        and the key id as related_id, only when one went."""
        ...

    # Supporting records
    def get_cursor(self, connector: str, scope: str) -> ConnectorState | None: ...
    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState: ...
    def append_audit(self, event: AuditEvent) -> None: ...
    def query_audit(
        self,
        *,
        item_id: str | None = None,
        since: datetime | None = None,
        related_id: str | None = None,
    ) -> list[AuditEvent]:
        """The audit rows, in the order they were written; with `item_id`, `since` or
        `related_id`, only the rows holding that item id, at or after that time, or holding
        that related id."""
        ...

    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone: ...
    def has_tombstone(self, keyed_hash: str) -> Tombstone | None: ...
    def tombstones_since(self, since: datetime) -> list[Tombstone]: ...
    def get_meta(self) -> KBMeta: ...
    def snapshot(self) -> StoreSnapshot:
        """Everything the store holds, read in one transaction under the store's own
        authority, which no write commits inside (BEGIN IMMEDIATE on SQLite, the writer lock
        on Postgres). It takes no reader: only an operator export calls it, and core checks
        that runner."""
        ...

    def restore(self, snapshot: StoreSnapshot, *, actor: str, secret: str | None = None) -> None:
        """Write every record of `snapshot` as given, in one transaction, into a store that
        holds nothing but key records and audit rows (what `kb init` leaves).

        StoreError("restore takes a store that holds nothing yet") when it holds an item, a
        person, a token, a dispute, a vote, a notice, a source state, a message, a
        needs-review chunk, a tombstone, a cursor or an erased id; and inside a batch.
        The emptiness check runs inside the restore's own write transaction (an earlier
        one, before the embedding, may stay as a fail-fast). `restore_checks` runs before
        any write. Items are written with their status,
        valid_to, trust, flags, ingested_at, question state, signature, links (in list
        order), merged sources and corroborations (in `merged_in_order`), each claim embedded
        by this store's embedder before the transaction opens. Tombstones keep their times
        and audit rows theirs and their on_behalf_of, after any row the store already holds.
        A key the store holds under an id the snapshot also holds is replaced. No erased-
        person guard runs: the erased set is written last. With `secret`, the store's KB
        secret becomes it. Then one audit row `restore` (item_id None), stamped by the clock:
        the clock is read once, for that row, after every other record is written and inside
        the transaction. A failure writes nothing."""
        ...

    def counts_by_status(self, reader: Reader | None = None) -> dict[str, int]:
        """How many items, candidates included, have each status, keyed by its value, sorted.

        A status no item has is absent. With a reader, only the items in scopes it reads
        count, and no `candidate` or `expired` one: those are someone's review queue, which
        is private. An unrestricted reader reads every scope; one with no scopes counts none.
        """
        ...

    def close(self) -> None:
        """Release the store's resources. The store is not used after it is closed."""
        ...

    # Persons and keys. put_person upserts. put_key upserts by key_id, but a stored
    # revoked_at, compromised_since or reason stands, and a key never moves to another person
    # or takes another public key (see upserted_key). revoke_key is idempotent: the first
    # revoked_at stands, compromised_since only ever moves earlier, and None never clears a
    # stored compromised_since or reason (see revoked_key). These audit with item_id None.
    # put_person raises ErasedPerson for an id the erased-persons set holds unless `recreate` is
    # True, which stores the person and removes the id from the set in its own transaction
    # (ruling R10-2). Only team.ensure_person passes it, for `[solo]`. Before any of that, and
    # with nothing written or audited, it raises StoreError(BAD_PERSON_ID) for an id the
    # erased set cannot hold (`person_id_problem`, decision 57).
    def put_person(self, person: Person, *, actor: str, recreate: bool = False) -> None: ...
    def get_person(self, person_id: str) -> Person | None: ...
    def list_persons(self) -> list[Person]:
        """Every person, by person_id."""
        ...

    def put_key(self, key: KeyRecord, *, actor: str) -> None: ...
    def get_key(self, key_id: str) -> KeyRecord | None: ...
    def list_keys(self, person_id: str) -> list[KeyRecord]:
        """The person's keys, revoked or not, by enrolled_at and then key_id."""
        ...

    def revoke_key(
        self,
        key_id: str,
        *,
        revoked_at: datetime,
        compromised_since: datetime | None = None,
        reason: str | None = None,
        actor: str,
    ) -> KeyRecord: ...

    # Tokens. put_token upserts by token_id, but a stored revoked_at stands, and a token's
    # kind, person, scopes and secret hash never change while its owner and label may (see
    # upserted_token). revoke_token is idempotent: the first revoked_at stands (see
    # revoked_token). These audit with item_id None and related_id the token id.
    def put_token(self, token: TokenRecord, *, actor: str) -> None: ...
    def get_token(self, token_id: str) -> TokenRecord | None: ...
    def list_tokens(self, person_id: str) -> list[TokenRecord]:
        """Every token the person owns or is bound to, revoked or not, by issued_at and then
        token_id."""
        ...

    def revoke_token(self, token_id: str, *, revoked_at: datetime, actor: str) -> TokenRecord: ...

    # Disputes. open_dispute refuses an id already stored. update_dispute replaces item_ids
    # when given and sets owner when given ("clear" sets it to None). close_dispute refuses a
    # closed dispute, so a ruling is never rewritten (see closed_dispute). These audit with
    # item_id None.
    def open_dispute(self, dispute: Dispute, *, actor: str) -> None: ...
    def update_dispute(
        self,
        dispute_id: str,
        *,
        item_ids: Sequence[str] | None = None,
        owner: str | None | Literal["clear"] = None,
        actor: str,
    ) -> Dispute: ...
    def close_dispute(
        self, dispute_id: str, *, closed_at: datetime, ruling_id: str | None, actor: str
    ) -> Dispute: ...
    def get_dispute(self, dispute_id: str) -> Dispute | None: ...
    def list_disputes(
        self,
        *,
        scopes: Sequence[str] | None = None,
        item_id: str | None = None,
        open_only: bool = True,
    ) -> list[Dispute]:
        """Disputes by opened_at, then id.

        scopes=None means every scope (ingest and admin paths, and the unrestricted solo
        reader); an empty scopes returns [], never every scope. item_id keeps the disputes
        naming that item.
        """
        ...

    # Votes: one per (item_id, principal.id), stamped with the store's clock; a later vote
    # replaces it. record_vote needs the item's row. delete_item and forget drop an item's votes
    # with the row, under their own audit event.
    def record_vote(
        self,
        item_id: str,
        principal: Principal,
        value: Literal["helpful", "wrong"],
        note: str | None = None,
        *,
        flags: Sequence[str] = (),
        actor: str,
    ) -> Vote: ...
    def clear_votes(self, item_id: str, *, actor: str) -> None: ...
    def list_votes(self, item_id: str) -> list[Vote]:
        """The item's votes, by time and then principal id."""
        ...

    def flagged_votes(self, scopes: Sequence[str] | None) -> list[Vote]:
        """Every vote flagged `injection_suspect` whose item is live and in one of `scopes`,
        by item id and then principal id.

        scopes=None means every scope (the unrestricted solo reader); an empty scopes
        returns [], never every scope. It reads every vote, with no cap like a search's k.
        """
        ...

    # Notices. put_notice upserts by id. get_notice ignores dismissal and takes no reader: it
    # is for core authority checks only, as get_key is. These audit with the notice's item_id.
    def put_notice(self, notice: Notice, *, actor: str) -> None: ...
    def get_notice(self, notice_id: str) -> Notice | None: ...
    def list_notices(self, recipient: str, *, include_dismissed: bool = False) -> list[Notice]:
        """The recipient's notices, by created_at and then id."""
        ...

    def dismiss_notice(self, notice_id: str, *, dismissed_at: datetime, actor: str) -> Notice: ...
    def notices_for(self, item_id: str) -> list[Notice]:
        """Every notice naming item_id, dismissed or not and to any recipient, ordered as
        list_notices orders them (created_at, then id).

        A notice with item_id None (a co-contributor notice) never matches. It takes no
        reader: it is for core checks only, as get_notice is.
        """
        ...

    def delete_notices_for(self, item_id: str, *, actor: str) -> int:
        """Delete every notice, dismissed or not, naming item_id; return how many.

        A notice with item_id None (a co-contributor notice) is never touched.
        """
        ...

    # Team sources. put_source_state upserts by name and audits with item_id None. These take
    # no reader: they are for core's source checks and the worker.
    def put_source_state(self, state: SourceState, *, actor: str) -> None: ...
    def get_source_state(self, name: str) -> SourceState | None: ...
    def list_source_states(self) -> list[SourceState]:
        """Every source's state, by name."""
        ...

    # The outbox. put_message upserts by id and audits with the message's item_id and its id as
    # related_id. These take no reader: they are for core's notifier, as notices_for is.
    def put_message(self, message: OutboxMessage, *, actor: str) -> None: ...
    def get_message(self, message_id: str) -> OutboxMessage | None: ...
    def list_messages(
        self,
        *,
        states: Collection[MessageState] | None = None,
        kind: MessageKind | None = None,
        recipient: str | None = None,
        names_item: str | None = None,
        notice_id: str | None = None,
        dispute_id: str | None = None,
        source: str | None = None,
        sent_since: datetime | None = None,
    ) -> list[OutboxMessage]:
        """The messages every given filter holds for, by created_at and then id, with no cap.

        Every filter runs in the query, so a read costs by what it returns: outbox rows are
        never pruned. Each matches a whole value, never a prefix or a pattern.
        `states=None` is every state, and an empty `states` lists none. `recipient` matches a
        message whose recipients hold it; `names_item` one whose item_id is the id or whose
        `included` holds it; `sent_since` one sent at or after the time.
        """
        ...

    def count_messages(self) -> dict[MessageState, int]:
        """How many messages each state holds; a state that holds none is absent. Counted in
        the query, and audited by no row."""
        ...

    def count_message_errors(self) -> dict[str, int]:
        """How many messages hold each `error`, whatever their state; a message with none is
        not counted. Counted in the query, and audited by no row."""
        ...

    # A team source's needs-review bucket. put_needs_review upserts by id; it and
    # delete_needs_review audit with item_id None and the chunk's id as related_id.
    def put_needs_review(self, chunk: NeedsReviewChunk, *, actor: str) -> None: ...
    def list_needs_review(
        self, source: str, *, reader: Reader | None = None
    ) -> list[NeedsReviewChunk]:
        """The source's chunks, of every scope, by created_at and then id.

        A restricted `reader` keeps only chunks whose scope it reads, in the query itself.
        `reader=None` is for core checks that show nothing: a source's opt-in and opt-out and
        its harvest's refetch check; every list a reviewer sees passes the reviewer's reader.
        """
        ...

    def delete_needs_review(self, chunk_id: str, *, actor: str) -> bool:
        """Remove the chunk; whether a row was removed. Audited only when one was."""
        ...

    # Withdrawal. Ingest-internal and unfiltered: none of these takes a reader.
    def links_to(self, item_id: str) -> list[tuple[str, LinkType]]:
        """Every (from_id, type) of a link whose to_id is the item, by from_id and then type."""
        ...

    def delete_item(self, item_id: str, *, actor: str) -> None:
        """Remove the item without a tombstone; NotFound when absent.

        The row goes with its index entries, its links both ways, its merged and corroboration
        entries and its votes.
        """
        ...

    def items_signed_by(self, key_id: str, *, ingested_after: datetime | None = None) -> list[Item]:
        """Items of any status signed by the key, ingested strictly after the time, by id."""
        ...

    def live_items_flagged(self, flag: str) -> list[Item]:
        """Live items whose flags hold the flag, by id."""
        ...

    def merged_entries_by_key(
        self, key_id: str, *, ingested_after: datetime | None = None
    ) -> list[tuple[str, str]]:
        """(target_id, entry_id) of the key's merged sources and then its corroborations.

        Each kind in the order merge appended them across every target, ingested strictly
        after the time. entry_id is the id merge minted, never the merged item's id.
        """
        ...

    def merged_entry(self, item_id: str) -> tuple[str, MergedSource] | None:
        """The target id and the first merged source, in merge order, whose item_id is this id.

        Corroborations never match.
        """
        ...

    @property
    def capabilities(self) -> Capabilities: ...


class ActingFor:
    """The acting_for rule, for every adapter to inherit (see Store.acting_for).

    The adapter sets `self._on_behalf_of = None` in its __init__, so the person a block acts
    for is instance state (a batch that snapshots the instance's attributes covers it), and
    passes every audit event it writes, its own and append_audit's, through `_stamped`.
    """

    _on_behalf_of: str | None

    @contextmanager
    def acting_for(self, person_id: str | None) -> Iterator[None]:
        """Stamp every audit event written inside the block on_behalf_of=person_id."""
        if self._on_behalf_of is not None:
            raise StoreError("acting_for does not nest")
        if person_id is None:
            yield
            return
        self._on_behalf_of = person_id
        try:
            yield
        finally:
            self._on_behalf_of = None

    def _stamped(self, event: AuditEvent) -> AuditEvent:
        """The event as the store writes it: inside a block, one that names no on_behalf_of
        takes the block's person."""
        if event.on_behalf_of is None and self._on_behalf_of is not None:
            return event.replace(on_behalf_of=self._on_behalf_of)
        return event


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


def refuse_review_queue(reader: Reader, statuses: Collection[Status]) -> None:
    """Raise StoreError when a restricted reader asks list_items for a candidate or expired
    status: those are someone's private review queue. The check every adapter runs first."""
    if reader.scopes is not None and not {Status.CANDIDATE, Status.EXPIRED}.isdisjoint(statuses):
        raise StoreError("list_items serves no review queue")


def normalised_names(names: Iterable[str]) -> frozenset[str]:
    """Each name as `normalise_claim` gives it: the key `authored_by` compares."""
    return frozenset(normalise_claim(name) for name in names)


def authored_by(author: Author, person_id: str, names: frozenset[str]) -> bool:
    """Whether the recorded author is the person: linked to their id, or unlinked and named by
    one of `names`, which are already normalised. The one rule every adapter applies.

    An author linked to another person is never matched by name.
    """
    if author.person_id is not None:
        return author.person_id == person_id
    return normalise_claim(author.display_name) in names


def persons_named(
    record: Item
    | SignedCore
    | QuestionState
    | KeyRecord
    | TokenRecord
    | Dispute
    | Vote
    | Notice
    | OutboxMessage
    | SourceState
    | None,
) -> frozenset[str]:
    """The person ids the record stores, None values left out; None names none.

    An item gives its core's author, approver and asker, its question state's expert and
    answerer, and every merged entry's and corroboration's person.
    """
    named: list[str | None]
    if record is None:
        named = []
    elif isinstance(record, Item):
        named = [
            *persons_named(record.core),
            *persons_named(record.question_state),
            *(m.author.person_id for m in record.merged_sources),
            *(c.person_id for c in record.corroborated_by),
        ]
    elif isinstance(record, SignedCore):
        named = [
            record.author.person_id,
            None if record.approval is None else record.approval.approver,
            None if record.question is None else record.question.asked_by,
        ]
    elif isinstance(record, QuestionState):
        named = [record.assigned_expert, record.answered_by]
    elif isinstance(record, KeyRecord):
        named = [record.person_id]
    elif isinstance(record, TokenRecord):
        named = [record.owner, record.person_id]
    elif isinstance(record, Dispute):
        named = [record.owner]
    elif isinstance(record, Vote):
        named = [record.principal.person_id]
    elif isinstance(record, Notice):
        named = [record.recipient]
    elif isinstance(record, OutboxMessage):
        # Every recipient a message row is addressed to, but none of an APP_REPLY's: a kept
        # reply's recall row only recalls a post already made, deleted by its transport_ref
        # alone, and its recipient, the asker, is already kept in the reply's audit rows.
        # Refusing it for an erased asker would roll back the withdrawal of someone else's item.
        named = [] if record.kind is MessageKind.APP_REPLY else list(record.recipients)
    else:
        named = [record.owner, record.delegate]
    return frozenset(person_id for person_id in named if person_id is not None)


def refuse_erased(
    store: Store, incoming: Iterable[str | None], stored: Iterable[str | None] = ()
) -> None:
    """Raise ErasedPerson when an id of `incoming`, other than None and the ids of `stored`,
    is in the store's erased-persons set (ruling R10-1).

    `stored` is what the record being replaced already holds, read in the same transaction, so
    a write that keeps an id the row held before the erasure passes, but only while that
    record still exists (ruling R10-2): a re-put of a record the erasure deleted finds none
    and is refused. Every guarded write calls it inside its own write transaction, before
    its first write.
    """
    kept = {person_id for person_id in stored if person_id is not None}
    for person_id in dict.fromkeys(incoming):
        if person_id is None or person_id in kept:
            continue
        if store.is_erased(person_id):
            raise ErasedPerson("the write names an erased person")


# The longest id mark_erased takes.
ERASED_ID_MAX = 64


def erasable_ids(person_ids: Collection[str]) -> list[str]:
    """The ids mark_erased adds, each once, in the order given, for every adapter.

    StoreError, naming no id, unless each is one line of 1 to ERASED_ID_MAX characters with
    no control or format character, and none is in RESERVED_PERSON_IDS. A bare string is
    refused too, not read as its characters.
    """
    if isinstance(person_ids, str):
        raise StoreError("mark_erased refuses an id that is not one line")
    for person_id in person_ids:
        if not 1 <= len(person_id) <= ERASED_ID_MAX or one_line_safe(person_id) != person_id:
            raise StoreError("mark_erased refuses an id that is not one line")
        if person_id in RESERVED_PERSON_IDS:
            raise StoreError("mark_erased refuses a reserved id")
    return list(dict.fromkeys(person_ids))


BAD_PERSON_ID = "put_person refuses an id the erased set cannot hold"


def person_id_problem(person_id: str) -> str | None:
    """BAD_PERSON_ID when `erasable_ids` would refuse `person_id`, else None (decision 57).

    Every adapter's put_person runs it first, so every stored person is one delete_person can
    erase and a restore can mark erased again."""
    try:
        erasable_ids([person_id])
    except StoreError:
        return BAD_PERSON_ID
    return None


def _shares_an_id(ids: Iterable[object]) -> bool:
    return any(count > 1 for count in Counter(ids).values())


def restore_checks(snapshot: StoreSnapshot, secret: str | None) -> None:
    """StoreError, with a fixed message naming no value, unless the snapshot can be written:
    `secret` is None or `re.fullmatch(KB_SECRET_PATTERN, secret)` holds; no two items,
    persons, keys, tokens, disputes, notices, messages or chunks share an id; every vote
    names an item the snapshot holds; `erasable_ids(snapshot.erased)` accepts the erased
    ids; no erased id has a Person in the snapshot. The one rule every adapter's restore runs
    first.

    No two records share a key either where a store keeps one per key: votes by item and
    principal, tombstones by keyed_hash, cursors by connector and scope, source states by
    name, merged-source and corroboration entries by entry id (across both kinds), and the
    erased ids. So every adapter refuses such a snapshot alike, before any write, rather than
    keep one of the two or fail on its own constraint."""
    if secret is not None and re.fullmatch(KB_SECRET_PATTERN, secret) is None:
        raise StoreError("restore refuses a KB secret that is not 64 hex digits")
    keyed: list[Iterable[object]] = [
        (item.core.id for item in snapshot.items),
        (person.person_id for person in snapshot.persons),
        (key.key_id for key in snapshot.keys),
        (token.token_id for token in snapshot.tokens),
        (dispute.id for dispute in snapshot.disputes),
        (notice.id for notice in snapshot.notices),
        (message.id for message in snapshot.messages),
        (chunk.id for chunk in snapshot.needs_review),
        ((vote.item_id, vote.principal.id) for vote in snapshot.votes),
        (stone.keyed_hash for stone in snapshot.tombstones),
        ((cursor.connector, cursor.scope) for cursor in snapshot.cursors),
        (state.name for state in snapshot.source_states),
        (
            entry_id
            for item in snapshot.items
            for entry_id in [
                *(entry.entry_id for entry in item.merged_sources),
                *(entry.entry_id for entry in item.corroborated_by),
            ]
        ),
        snapshot.erased,
    ]
    if any(_shares_an_id(ids) for ids in keyed):
        raise StoreError("restore refuses two records under one id")
    held = {item.core.id for item in snapshot.items}
    if any(vote.item_id not in held for vote in snapshot.votes):
        raise StoreError("restore refuses a vote for an item it does not hold")
    erased = erasable_ids(snapshot.erased)
    if not {person.person_id for person in snapshot.persons}.isdisjoint(erased):
        raise StoreError("restore refuses an erased id that has a person record")


def _in_entry_order[Entry: (MergedSource, Corroboration)](
    found: Iterable[tuple[str, int, Entry]], order: Sequence[str]
) -> list[tuple[str, Entry]]:
    """(target id, entry) of each (target id, list position, entry), the entries `order` names
    first, in its order, and then the rest, by target id and list position."""
    position = {entry_id: n for n, entry_id in enumerate(order)}

    def key(entry: tuple[str, int, Entry]) -> tuple[int, int, str, int]:
        target_id, index, record = entry
        named = position.get(record.entry_id)
        return (0, named, "", 0) if named is not None else (1, 0, target_id, index)

    return [(target_id, record) for target_id, _, record in sorted(found, key=key)]


def merged_in_order(
    snapshot: StoreSnapshot,
) -> tuple[list[tuple[str, MergedSource]], list[tuple[str, Corroboration]]]:
    """(target id, entry) of every merged source, in `merged_order`, and of every
    corroboration, in `corroboration_order`; an entry its order does not name follows, by
    target id and list position."""
    merged = _in_entry_order(
        (
            (item.core.id, n, entry)
            for item in snapshot.items
            for n, entry in enumerate(item.merged_sources)
        ),
        snapshot.merged_order,
    )
    corroborations = _in_entry_order(
        (
            (item.core.id, n, entry)
            for item in snapshot.items
            for n, entry in enumerate(item.corroborated_by)
        ),
        snapshot.corroboration_order,
    )
    return merged, corroborations


def insert_outcome(
    stored: Item | None, incoming: Item, *, earlier: Item | None = None
) -> tuple[InsertOutcome, str | None]:
    """The outcome insert gives an item, for every adapter.

    `earlier` is the item an earlier item of the same insert call staged under this id (the
    one it created or promoted), and it decides first, whatever is stored: NOOP when the
    signed cores' canonical bytes match, else REJECTED `id_conflict`, so a batch never
    overwrites its own write. Otherwise, against the stored row: CREATED for an id with no
    row; REJECTED `id_conflict` when the canonical bytes differ; NOOP when the stored row is
    not a candidate (a resend); REJECTED `unapproved_candidate` for a stored candidate with no
    approval; else PROMOTED.
    """
    if earlier is not None:
        if canonical_signed_json(earlier.core) == canonical_signed_json(incoming.core):
            return InsertOutcome.NOOP, None
        return InsertOutcome.REJECTED, "id_conflict"
    if stored is None:
        return InsertOutcome.CREATED, None
    if canonical_signed_json(stored.core) != canonical_signed_json(incoming.core):
        return InsertOutcome.REJECTED, "id_conflict"
    if stored.status != Status.CANDIDATE:
        return InsertOutcome.NOOP, None
    if stored.core.approval is None:
        return InsertOutcome.REJECTED, "unapproved_candidate"
    return InsertOutcome.PROMOTED, None


def superseded_predecessors(store: Store, item: Item) -> list[str]:
    """The ids of the items `item` superseded, under both link encodings, each once.

    In its own scope, the targets of its `supersedes` links, in link order; across scopes,
    the narrower items whose `superseded_by` links point at it, in `links_to` order. Pass
    the item as an unfiltered read gives it, with every link. The partner of
    `still_superseded`: whoever withdraws an item gathers these first, and restores each
    that is no longer superseded.
    """
    own_scope = [link.to_id for link in item.links if link.type is LinkType.SUPERSEDES]
    across = [
        from_id for from_id, kind in store.links_to(item.core.id) if kind is LinkType.SUPERSEDED_BY
    ]
    return list(dict.fromkeys([*own_scope, *across]))


def still_superseded(store: Store, item_id: str) -> bool:
    """Whether a live item still supersedes the item (spec Status lifecycle).

    True when a live item links `supersedes` to it (a same-scope supersession, stored on
    the newer item), or it links `superseded_by` to a live item (a cross-scope one, stored
    on the narrower item). The one rule every adapter's `forget` and withdrawal apply
    before a superseded item returns to active. Store-internal, so its reads are unfiltered.
    """
    unfiltered = Reader(person_id="store", scopes=None)

    def live(other_id: str) -> bool:
        other = store.get(other_id, unfiltered)
        return other is not None and other.status in LIVE_STATUSES

    incoming = store.links_to(item_id)
    if any(kind is LinkType.SUPERSEDES and live(from_id) for from_id, kind in incoming):
        return True
    item = store.get(item_id, unfiltered)
    return item is not None and any(
        link.type is LinkType.SUPERSEDED_BY and live(link.to_id) for link in item.links
    )


def upserted_key(stored: KeyRecord | None, incoming: KeyRecord) -> KeyRecord:
    """The record put_key stores, for every adapter.

    A new key_id stores the incoming record. A stored one takes the incoming fields, except
    that a stored revoked_at, compromised_since or reason stands, so a put never undoes or
    moves a revocation; and a key never moves to another person, nor takes another public
    key, so no re-put swaps the key material behind a trusted id (StoreError either way).
    """
    if stored is None:
        return incoming
    if incoming.person_id != stored.person_id:
        raise StoreError("put_key cannot move a key to another person")
    if incoming.public_key != stored.public_key:
        raise StoreError("put_key cannot change a key's public key")
    return incoming.replace(
        revoked_at=incoming.revoked_at if stored.revoked_at is None else stored.revoked_at,
        compromised_since=(
            incoming.compromised_since
            if stored.compromised_since is None
            else stored.compromised_since
        ),
        reason=incoming.reason if stored.reason is None else stored.reason,
    )


def revoked_key(
    key: KeyRecord,
    *,
    revoked_at: datetime,
    compromised_since: datetime | None,
    reason: str | None,
) -> KeyRecord:
    """The key after one more revoke_key call, for every adapter.

    The first revoked_at stands. compromised_since becomes the earlier of the stored and the
    given time, and a given reason replaces the stored one; None never clears either.
    """
    since = key.compromised_since
    if compromised_since is not None:
        since = compromised_since if since is None else min(since, compromised_since)
    return key.replace(
        revoked_at=revoked_at if key.revoked_at is None else key.revoked_at,
        compromised_since=since,
        reason=key.reason if reason is None else reason,
    )


def upserted_token(stored: TokenRecord | None, incoming: TokenRecord) -> TokenRecord:
    """The record put_token stores, for every adapter.

    A new token_id stores the incoming record. A stored one takes the incoming fields, except
    that a stored revoked_at stands, so a put never undoes or moves a revocation. A token's
    binding (its kind, person and scopes) and its secret never change, so no re-put widens what
    a token reads or swaps the secret behind a trusted id (StoreError either way); its owner and
    label may, so an admin can name a bot a new owner.
    """
    if stored is None:
        return incoming
    if (incoming.kind, incoming.person_id, incoming.scopes) != (
        stored.kind,
        stored.person_id,
        stored.scopes,
    ):
        raise StoreError("put_token cannot rebind a token")
    if incoming.secret_hash != stored.secret_hash:
        raise StoreError("put_token cannot change a token's secret")
    if stored.revoked_at is None:
        return incoming
    return incoming.replace(revoked_at=stored.revoked_at)


def revoked_token(token: TokenRecord, *, revoked_at: datetime) -> TokenRecord:
    """The token after one more revoke_token call, for every adapter. The first revoked_at
    stands."""
    if token.revoked_at is not None:
        return token
    return token.replace(revoked_at=revoked_at)


def updated_dispute(
    dispute: Dispute,
    *,
    item_ids: Sequence[str] | None,
    owner: str | None | Literal["clear"],
) -> Dispute:
    """The dispute after update_dispute, for every adapter. StoreError if it becomes invalid."""
    update: dict[str, object] = {}
    if item_ids is not None:
        update["item_ids"] = list(item_ids)
    if owner == "clear":
        update["owner"] = None
    elif owner is not None:
        update["owner"] = owner
    return dispute.replace(**update)


def closed_dispute(dispute: Dispute, *, closed_at: datetime, ruling_id: str | None) -> Dispute:
    """The dispute after close_dispute, for every adapter.

    StoreError for a dispute already closed, so its ruling is never rewritten.
    """
    if dispute.closed_at is not None:
        raise StoreError(f"dispute {dispute.id} is already closed")
    return dispute.replace(closed_at=closed_at, ruling_id=ruling_id)


def message_matches(
    message: OutboxMessage,
    *,
    states: Collection[MessageState] | None = None,
    kind: MessageKind | None = None,
    recipient: str | None = None,
    names_item: str | None = None,
    notice_id: str | None = None,
    dispute_id: str | None = None,
    source: str | None = None,
    sent_since: datetime | None = None,
) -> bool:
    """Whether every given filter of list_messages holds for the message: the memory store's
    one rule, which each adapter's query states in SQL."""
    sent = message.sent_at
    return (
        (states is None or message.state in states)
        and (kind is None or message.kind == kind)
        and (recipient is None or recipient in message.recipients)
        and (names_item is None or message.item_id == names_item or names_item in message.included)
        and (notice_id is None or message.notice_id == notice_id)
        and (dispute_id is None or message.dispute_id == dispute_id)
        and (source is None or message.source == source)
        and (sent_since is None or (sent is not None and sent >= sent_since))
    )


def in_message_order(messages: Iterable[OutboxMessage]) -> list[OutboxMessage]:
    """By created_at, then id: the order list_messages returns."""
    return sorted(messages, key=lambda m: (m.created_at, m.id))


def in_chunk_order(chunks: Iterable[NeedsReviewChunk]) -> list[NeedsReviewChunk]:
    """By created_at, then id: the order list_needs_review returns."""
    return sorted(chunks, key=lambda c: (c.created_at, c.id))
