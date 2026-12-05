"""Postgres implementation of the Hivewise Store: tsvector keywords, pgvector vectors, RRF
fusion, and row-level security under every query. A port of the SQLite adapter, method for
method; where the two could differ, this one follows SQLite's results.

The role: the connection migrates as the DSN's user, grants the store's role (`[store]
app_role`, hivewise_app by default) on its schema, and then runs as that role, which owns
nothing, so every statement from the first query on is under the policies of 0001_init.sql
and 0002_sources_outbox.sql, on a superuser DSN too.

Transactions: the connection is autocommit, and `_tx()` is `self._conn.transaction()`. Every
public method, the reads included, runs inside one, because the scope setting the policies
read is transaction-local. A `_tx()` inside another becomes a savepoint, so a failure inside a
nested call propagates and the outer transaction rolls everything back. `batch()` holds one
`_tx()` for its block and sets `_in_batch`, so a nested `batch()` is refused; the mutators
inside it join its transaction through those savepoints.

The writer lock: the outermost `_tx(write=True)`, every mutator's and `batch()`'s, takes
`pg_advisory_xact_lock(HIVEWISE_WRITE_LOCK)` before its first read and holds it to commit or
rollback. Writers on different connections serialise as SQLite's BEGIN IMMEDIATE makes them,
so a read-then-write rule (merge's already-merged check, close_dispute's closed check,
revoke_key, put_key, put_token, insert's deciding pass) never races. A wait is left to
Postgres's own lock semantics. Reads take no lock, but for `snapshot`, which runs under
`_tx(write=True)` and writes nothing, so no write commits between its reads. Mutators never
run inside a read's transaction, so the outermost transaction of a write is always a write.

The scope setting: `_scoped(reader)` sets `hivewise.scopes` for the transaction, to '*' for no
reader or an unrestricted one and to the reader's scopes joined by chr(31) otherwise, and
restores the previous value afterwards. `_tx()` enters `_scoped(None)` first, so every
mutator, and every read but the eight below, runs as the store's own authority, after
core's checks, and passes the `_write` policies. `get`, `search`, `history`,
`counts_by_status`, `list_items`, `list_expired` and `list_needs_review` given a reader, and
`list_candidates`' harvester_ids branch, run their queries inside `_scoped(reader)` and
keep the same scope filters in Python and in SQL that
the SQLite adapter runs: row-level security enforces the reader's scopes a second time,
never instead, and catches a filter the Python forgot.

Errors: every psycopg.Error leaving a `_tx()` becomes StoreError("postgres: <type>"), naming
neither the SQL nor the values, which a driver message can quote.

A lost connection: a Postgres restart, a failover or a dropped TCP connection fails the call
that meets it with its StoreError, and nothing is retried. The next call's outermost `_tx()`
reopens the connection in the store's own session settings (UTC, the pinned search path, SET
ROLE to the store's role) before it begins; a connection lost inside a batch fails the batch.

The embedder never runs while the write lock is held on the common path, as in the SQLite
adapter: `put_candidate`, `edit_candidate` and `restore` embed before `_tx()`, and `insert`
plans its batch once in a read transaction to embed the claims it would create, then plans
again under the lock to decide. Inside a batch the planning pass runs under the batch's lock.

Erasure: a forgotten row is deleted with its index entries (its items_vec row by the foreign
key's cascade), but no secure_delete equivalent exists: its text can remain in dead tuples
until VACUUM reclaims them.

Thread use: one connection, used by one thread at a time.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import psycopg
from pgvector import Vector
from psycopg import pq, sql

from hivewise_core.errors import CandidateError, ErasedPerson, NotFound, StoreError
from hivewise_core.models import Embedder
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.ranking import boost, reciprocal_rank_fusion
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
    forget_keys,
    keyed_hash,
)
from hivewise_core.schema import (
    LIVE_STATUSES,
    SERVABLE_STATUSES,
    Approval,
    Author,
    Corroboration,
    Item,
    Kind,
    Link,
    LinkType,
    MergedSource,
    QuestionState,
    SignedCore,
    Source,
    Status,
    search_phrases,
)
from hivewise_core.store import (
    RESTORE_NEEDS_AN_EMPTY_STORE,
    SUPERSEDE_CHAIN,
    ActingFor,
    Capabilities,
    Clock,
    ErasureReport,
    HistoryEntry,
    InsertOutcome,
    InsertResult,
    Reader,
    SearchHit,
    SearchQuery,
    Store,
    StoreSnapshot,
    authored_by,
    closed_dispute,
    erasable_ids,
    in_chunk_order,
    in_message_order,
    insert_outcome,
    merged_in_order,
    normalised_names,
    person_id_problem,
    persons_named,
    refuse_erased,
    refuse_managed_collections,
    refuse_review_queue,
    restore_checks,
    revoked_key,
    revoked_token,
    still_superseded,
    superseded_predecessors,
    updated_dispute,
    upserted_key,
    upserted_token,
)
from hivewise_postgres.connection import (
    APP_ROLE,
    HIVEWISE_WRITE_LOCK,
    apply_migrations,
    ensure_meta,
    grant_app_role,
    open_connection,
    refuse_bypassing,
    set_role,
)
from hivewise_postgres.rows import item_to_params, row_to_item

# The separator of the reader's scopes in hivewise.scopes; the policies split on chr(31).
_SCOPE_SEPARATOR = chr(31)

_Row = dict[str, Any]

_INSERT_ITEM = """
INSERT INTO items (id, core_json, canonical, content_hash, signature, signer_key_id, status, kind,
  scope, project, claim, topics_json, author_person_id, valid_from, valid_to, trust, flags_json,
  ingested_at, question_state_json, search_text)
VALUES (%(id)s, %(core_json)s::jsonb, %(canonical)s, %(content_hash)s, %(signature)s,
  %(signer_key_id)s, %(status)s, %(kind)s, %(scope)s, %(project)s, %(claim)s,
  %(topics_json)s::jsonb, %(author_person_id)s, %(valid_from)s, %(valid_to)s, %(trust)s,
  %(flags_json)s::jsonb, %(ingested_at)s, %(question_state_json)s::jsonb, %(search_text)s)
ON CONFLICT (id) DO UPDATE SET
  core_json = excluded.core_json, canonical = excluded.canonical,
  content_hash = excluded.content_hash, signature = excluded.signature,
  signer_key_id = excluded.signer_key_id, status = excluded.status, kind = excluded.kind,
  scope = excluded.scope, project = excluded.project, claim = excluded.claim,
  topics_json = excluded.topics_json, author_person_id = excluded.author_person_id,
  valid_from = excluded.valid_from, valid_to = excluded.valid_to, trust = excluded.trust,
  flags_json = excluded.flags_json, ingested_at = excluded.ingested_at,
  question_state_json = excluded.question_state_json, search_text = excluded.search_text
"""

# The notices naming one item, for notices_for and delete_notices_for alike. item_id is not a
# column; a co-contributor notice's is JSON null, ->> gives SQL NULL, and it never matches.
_NOTICE_NAMES_ITEM = "record_json ->> 'item_id' = %s"

# Every table restore needs empty: all but meta, keys and audit (what `kb init` leaves), and
# items_vec, which follows items.
_RESTORE_EMPTY = (
    "items",
    "links",
    "merged_sources",
    "corroborations",
    "persons",
    "tokens",
    "disputes",
    "dispute_items",
    "votes",
    "notices",
    "source_states",
    "outbox",
    "needs_review",
    "tombstones",
    "cursors",
    "erased_persons",
)
_HOLDS_RECORDS = (
    "SELECT " + " OR ".join(f"EXISTS (SELECT 1 FROM {t})" for t in _RESTORE_EMPTY) + " AS held"
)


def _in_notice_order(rows: Iterable[_Row]) -> list[Notice]:
    """The rows' notices by created_at, then id: the order every notice listing returns."""
    return sorted(
        (Notice.model_validate(r["record_json"]) for r in rows),
        key=lambda n: (n.created_at, n.id),
    )


@dataclass
class _InsertPlan:
    """What one pass of insert decided for its batch, before anything is written."""

    results: list[InsertResult] = field(default_factory=list)
    created: dict[str, Item] = field(default_factory=dict)
    promoted: list[Item] = field(default_factory=list)
    actions: list[tuple[str, str]] = field(default_factory=list)


class PgStore(ActingFor):
    def __init__(
        self,
        dsn: str,
        embedder: Embedder,
        *,
        clock: Clock | None = None,
        app_role: str = APP_ROLE,
    ) -> None:
        self._conn = open_connection(dsn)
        try:
            # Before anything is written: a role a DBA made bypass row security is refused
            # with no migration run, no grant given and no secret written.
            refuse_bypassing(self._conn, app_role)
            apply_migrations(self._conn)
            # Before ensure_meta writes the secret: 0001_init.sql grants hivewise_app SELECT
            # on meta, and a deployment of its own role must have taken that away first.
            grant_app_role(self._conn, app_role)
            self._meta: KBMeta = ensure_meta(self._conn, embedder, app_role=app_role)
            set_role(self._conn, app_role)
        except BaseException:
            self._conn.close()
            raise
        # The role every statement runs as, again after a reopen.
        self._app_role = app_role
        # Kept only to reopen a broken connection; never logged or shown.
        self._dsn = dsn
        self._embedder = embedder
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self._in_batch = False
        # How many _tx blocks are open: a broken connection is reopened only at depth 0.
        self._depth = 0
        # The person an acting_for block acts for (see ActingFor).
        self._on_behalf_of = None

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def batch(self) -> Iterator[None]:
        """One transaction for every mutating call inside the block; see the module docstring."""
        if self._in_batch:
            raise StoreError("batches do not nest")
        with self._tx(write=True):
            self._in_batch = True
            try:
                yield
            finally:
                self._in_batch = False

    # --- helpers -------------------------------------------------------------------

    def _now(self) -> datetime:
        return self._clock()

    @contextmanager
    def _tx(self, *, write: bool) -> Iterator[None]:
        """One transaction, or a savepoint inside one, under the store's own authority.

        The outermost one of a write takes the writer lock first. A psycopg error leaving it
        becomes a StoreError naming only its type. The outermost one also reopens a
        connection an earlier call found broken (`_reopen_if_broken`) before it begins.
        """
        if self._depth == 0:
            self._reopen_if_broken()
        outermost = self._conn.info.transaction_status == pq.TransactionStatus.IDLE
        self._depth += 1
        try:
            with self._conn.transaction():
                if write and outermost:
                    self._conn.execute("SELECT pg_advisory_xact_lock(%s)", (HIVEWISE_WRITE_LOCK,))
                with self._scoped(None):
                    yield
        except psycopg.Error as exc:
            raise StoreError(f"postgres: {type(exc).__name__}") from None
        finally:
            self._depth -= 1

    def _reopen_if_broken(self) -> None:
        """Replace the connection when the server or the network broke it.

        A connection lost under a call fails that call with its StoreError, and nothing
        retries it: a write's fate is the caller's to learn. psycopg marks the connection
        broken then, and the next outermost transaction opens a new one with exactly the
        session settings the store first ran under: `open_connection`'s UTC zone and vector
        type, then `set_role`'s row-security check, search-path pin and SET ROLE to the
        store's role. A connection the store's owner closed is never broken, so a closed
        store stays closed. A failed reopen is that call's StoreError, and the next call
        tries again.
        """
        if not self._conn.broken:
            return
        conn = open_connection(self._dsn)
        try:
            set_role(conn, self._app_role)
        except BaseException:
            conn.close()
            raise
        self._conn = conn

    def _set_scopes(self, value: str) -> None:
        self._conn.execute("SELECT set_config('hivewise.scopes', %s, true)", (value,))

    @contextmanager
    def _scoped(self, reader: Reader | None) -> Iterator[None]:
        """Run the block with hivewise.scopes set for the reader, inside the open transaction.

        '*' for no reader or an unrestricted one, else the reader's scopes joined by chr(31).
        The previous value is restored afterwards, or '*' when there was none. In an aborted
        transaction the restore is left to the rollback that follows, which undoes the
        setting with everything else.
        """
        row = self._conn.execute(
            "SELECT current_setting('hivewise.scopes', true) AS scopes"
        ).fetchone()
        previous: str | None = None if row is None else row["scopes"]
        if reader is None or reader.scopes is None:
            self._set_scopes("*")
        else:
            self._set_scopes(_SCOPE_SEPARATOR.join(sorted(reader.scopes)))
        try:
            yield
        finally:
            if self._conn.info.transaction_status != pq.TransactionStatus.INERROR:
                self._set_scopes("*" if previous is None else previous)

    def _audit_event(
        self, actor: str, action: str, item_id: str | None, related_id: str | None = None
    ) -> AuditEvent:
        return self._stamped(
            AuditEvent(
                time=self._now(),
                actor=actor,
                on_behalf_of=None,
                action=action,
                item_id=item_id,
                related_id=related_id,
            )
        )

    def _audit_row(self, event: AuditEvent) -> None:
        """Write one audit row inside the caller's transaction."""
        self._conn.execute(
            "INSERT INTO audit(time, actor, on_behalf_of, action, item_id, related_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                event.time,
                event.actor,
                event.on_behalf_of,
                event.action,
                event.item_id,
                event.related_id,
            ),
        )

    def _audit_write(
        self, actor: str, action: str, item_id: str | None, related_id: str | None = None
    ) -> None:
        """Audit an action inside the caller's transaction."""
        self._audit_row(self._audit_event(actor, action, item_id, related_id))

    def _fetch(self, item_id: str) -> _Row | None:
        return self._conn.execute("SELECT * FROM items WHERE id = %s", (item_id,)).fetchone()

    def _require(self, item_id: str) -> _Row:
        row = self._fetch(item_id)
        if row is None:
            raise NotFound(item_id)
        return row

    def _links(self, item_id: str, reader: Reader | None) -> list[Link]:
        """Outgoing links whose other end exists and, given a reader, is readable by it."""
        rows = self._conn.execute(
            "SELECT l.type, l.to_id, i.scope FROM links l JOIN items i ON i.id = l.to_id "
            "WHERE l.from_id = %s ORDER BY l.seq",
            (item_id,),
        )
        return [
            Link(type=LinkType(r["type"]), to_id=r["to_id"])
            for r in rows
            if reader is None or reader.can_read(str(r["scope"]))
        ]

    @staticmethod
    def _merged_source(row: _Row) -> MergedSource:
        return MergedSource(
            entry_id=row["entry_id"],
            item_id=row["item_id"],
            author=Author.model_validate(row["author_json"]),
            content_hash=row["content_hash"],
            signer_key_id=row["signer_key_id"],
            ingested_at=row["ingested_at"],
            source=Source.model_validate(row["source_json"]),
        )

    def _merged(self, item_id: str) -> list[MergedSource]:
        rows = self._conn.execute(
            "SELECT * FROM merged_sources WHERE target_id = %s ORDER BY seq", (item_id,)
        )
        return [self._merged_source(r) for r in rows]

    @staticmethod
    def _corroboration(row: _Row) -> Corroboration:
        return Corroboration(
            entry_id=row["entry_id"],
            person_id=row["person_id"],
            signer_key_id=row["signer_key_id"],
            ingested_at=row["ingested_at"],
        )

    def _corroborations(self, item_id: str) -> list[Corroboration]:
        rows = self._conn.execute(
            "SELECT * FROM corroborations WHERE target_id = %s ORDER BY seq", (item_id,)
        )
        return [self._corroboration(r) for r in rows]

    def _scope_of(self, item_id: str) -> str | None:
        row = self._conn.execute("SELECT scope FROM items WHERE id = %s", (item_id,)).fetchone()
        return None if row is None else str(row["scope"])

    def _load(self, row: _Row, reader: Reader | None) -> Item:
        item_id = row["id"]
        return row_to_item(
            row, self._links(item_id, reader), self._merged(item_id), self._corroborations(item_id)
        )

    def _load_many(self, rows: Sequence[_Row], reader: Reader | None) -> list[Item]:
        """Each row as `_load` gives it, in the order given, with one query each for every
        row's links, merged sources and corroborations rather than three per row."""
        ids = [row["id"] for row in rows]
        if not ids:
            return []
        links: defaultdict[str, list[Link]] = defaultdict(list)
        for r in self._conn.execute(
            "SELECT l.from_id, l.type, l.to_id, i.scope FROM links l "
            "JOIN items i ON i.id = l.to_id "
            "WHERE l.from_id = ANY(%s::text[]) ORDER BY l.from_id, l.seq",
            (ids,),
        ):
            if reader is None or reader.can_read(str(r["scope"])):
                links[r["from_id"]].append(Link(type=LinkType(r["type"]), to_id=r["to_id"]))
        merged: defaultdict[str, list[MergedSource]] = defaultdict(list)
        for r in self._conn.execute(
            "SELECT * FROM merged_sources WHERE target_id = ANY(%s::text[]) "
            "ORDER BY target_id, seq",
            (ids,),
        ):
            merged[r["target_id"]].append(self._merged_source(r))
        corroborations: defaultdict[str, list[Corroboration]] = defaultdict(list)
        for r in self._conn.execute(
            "SELECT * FROM corroborations WHERE target_id = ANY(%s::text[]) "
            "ORDER BY target_id, seq",
            (ids,),
        ):
            corroborations[r["target_id"]].append(self._corroboration(r))
        return [
            row_to_item(row, links[row["id"]], merged[row["id"]], corroborations[row["id"]])
            for row in rows
        ]

    def _vectors(self, texts: Sequence[str]) -> list[Vector]:
        if not texts:
            return []
        return [Vector(list(v)) for v in self._embedder.embed(list(texts))]

    def _write(self, item: Item, vector: Vector | None = None) -> None:
        """Upsert the item row inside the caller's transaction; links live in their own table.

        The keyword index is the row's own search_tsv, so it follows the claim and topics.
        Pass the claim's vector whenever the claim or topics are new or changed, and the
        vector entry is replaced too. A managed-field update passes none and leaves it alone,
        so it never calls the embedder.
        """
        self._conn.execute(_INSERT_ITEM, item_to_params(item))
        if vector is None:
            return
        self._conn.execute(
            "INSERT INTO items_vec(id, embedding) VALUES (%s, %s) "
            "ON CONFLICT (id) DO UPDATE SET embedding = excluded.embedding",
            (item.core.id, vector),
        )

    def _delete_rows(self, item_id: str) -> None:
        """Remove the item, its vector (by the cascade), outgoing links, merge entries and votes."""
        self._conn.execute("DELETE FROM items WHERE id = %s", (item_id,))
        self._conn.execute("DELETE FROM links WHERE from_id = %s", (item_id,))
        self._conn.execute("DELETE FROM merged_sources WHERE target_id = %s", (item_id,))
        self._conn.execute("DELETE FROM corroborations WHERE target_id = %s", (item_id,))
        self._conn.execute("DELETE FROM votes WHERE item_id = %s", (item_id,))

    # --- candidates ----------------------------------------------------------------

    def put_candidate(self, item: Item) -> None:
        if item.status != Status.CANDIDATE or item.core.approval is not None:
            raise CandidateError("put_candidate takes an unapproved item with status candidate")
        refuse_managed_collections(item, "put_candidate")
        [vector] = self._vectors([item.core.claim])
        with self._tx(write=True):
            if self._fetch(item.core.id) is not None:
                raise CandidateError(f"{item.core.id} already exists")
            refuse_erased(self, persons_named(item))
            self._write(item, vector)
            self._audit_write(
                item.core.author.person_id or item.core.author.harvester_id,
                "put_candidate",
                item.core.id,
            )

    def _candidate(self, item_id: str) -> Item:
        item = self._load(self._require(item_id), None)
        if item.status != Status.CANDIDATE:
            raise CandidateError(f"{item_id} is not a candidate")
        return item

    def edit_candidate(self, item_id: str, core: SignedCore) -> Item:
        [vector] = self._vectors([core.claim])
        with self._tx(write=True):
            item = self._candidate(item_id)
            if item.core.approval is not None:
                raise CandidateError("only unapproved candidates can be edited")
            if core.id != item_id:
                raise CandidateError("edit_candidate cannot change the id")
            if core.approval is not None:
                raise CandidateError("edit_candidate cannot set an approval; use approve")
            refuse_erased(self, persons_named(core), persons_named(item.core))
            edited = item.model_copy(update={"core": core})
            self._write(edited, vector)
            self._audit_write(
                core.author.person_id or core.author.harvester_id, "edit_candidate", item_id
            )
        return edited

    def list_candidates(
        self,
        reviewer: str | None,
        *,
        harvester_ids: Sequence[str] = (),
        reader: Reader | None = None,
    ) -> list[Item]:
        listed: dict[str, Item] = {}
        with self._tx(write=False):
            if reviewer is not None:
                rows = self._conn.execute(
                    "SELECT * FROM items WHERE status = %s AND author_person_id = %s ORDER BY id",
                    (Status.CANDIDATE.value, reviewer),
                ).fetchall()
                listed.update((r["id"], self._load(r, None)) for r in rows)
            scopes = self._candidate_scopes(reader)
            if harvester_ids and scopes != []:
                where = "status = %s AND core_json -> 'author' ->> 'harvester_id' = ANY(%s::text[])"
                params: list[Any] = [Status.CANDIDATE.value, list(harvester_ids)]
                if scopes is not None:
                    where += " AND scope = ANY(%s::text[])"
                    params.append(scopes)
                # Under the reader's scope setting, so row-level security keeps its scopes a
                # second time; the clause above is the first.
                with self._scoped(reader):
                    rows = self._conn.execute(
                        f"SELECT * FROM items WHERE {where} ORDER BY id", params
                    ).fetchall()
                    for r in rows:
                        if r["id"] not in listed:
                            listed[r["id"]] = self._load(r, reader)
        return [listed[item_id] for item_id in sorted(listed)]

    def _candidate_scopes(self, reader: Reader | None) -> list[str] | None:
        """The scopes list_candidates' harvester_ids branch, list_expired, list_needs_review
        and list_items keep, in SQL: the restricted reader's, sorted, or None for no clause
        (no reader, or an unrestricted one)."""
        return None if reader is None or reader.scopes is None else sorted(reader.scopes)

    def list_expired(
        self, harvester_ids: Sequence[str], *, reader: Reader | None = None
    ) -> list[Item]:
        scopes = self._candidate_scopes(reader)
        # A restricted reader with no scopes reads nothing.
        if not harvester_ids or scopes == []:
            return []
        where = "status = %s AND core_json -> 'author' ->> 'harvester_id' = ANY(%s::text[])"
        params: list[Any] = [Status.EXPIRED.value, list(harvester_ids)]
        if scopes is not None:
            where += " AND scope = ANY(%s::text[])"
            params.append(scopes)
        # Under the reader's scope setting, so row-level security keeps its scopes a second
        # time; the clause above is the first.
        with self._tx(write=False), self._scoped(reader):
            rows = self._conn.execute(
                f"SELECT * FROM items WHERE {where} ORDER BY id", params
            ).fetchall()
            return [self._load(r, reader) for r in rows]

    def discard_candidate(self, item_id: str, *, actor: str) -> None:
        with self._tx(write=True):
            self._candidate(item_id)
            self._delete_rows(item_id)
            self._audit_write(actor, "discard_candidate", item_id)

    def approve(self, item_id: str, approver: str) -> Item:
        with self._tx(write=True):
            item = self._candidate(item_id)
            if item.core.approval is not None:
                raise CandidateError("approve takes an unapproved candidate")
            refuse_erased(self, [approver])
            core = item.core.model_copy(
                update={"approval": Approval(approver=approver, approved_at=self._now())}
            )
            approved = item.model_copy(update={"core": core})
            self._write(approved)
            self._audit_write(approver, "approve", item_id)
        return approved

    # --- insert --------------------------------------------------------------------

    def insert(self, items: Sequence[Item], *, actor: str) -> list[InsertResult]:
        for item in items:
            if item.status == Status.CANDIDATE:
                raise CandidateError("insert takes items whose status ingest already decided")
        now = self._now()
        # A planning pass in a read transaction, outside the writer lock, embeds the claims it
        # would create, so the embedder (an HTTP call for a real model) never runs while the
        # lock is held. The pass under the lock decides. It embeds only an item it creates and
        # the first pass did not, which happens when another writer removes a row in between.
        with self._tx(write=False):
            planned = self._plan_insert(items, now)
        vectors = self._vectors_by_id(planned.created)
        with self._tx(write=True):
            plan = self._plan_insert(items, now)
            refuse_erased(self, [p for i in plan.created.values() for p in persons_named(i)])
            for promoted in plan.promoted:
                # A promotion writes the incoming question state over the stored one.
                kept = self._load(self._require(promoted.core.id), None)
                refuse_erased(
                    self,
                    persons_named(promoted.question_state),
                    persons_named(kept.question_state),
                )
            missing = {k: item for k, item in plan.created.items() if k not in vectors}
            vectors |= self._vectors_by_id(missing)
            # Event validation runs before any write; a failure anywhere rolls the batch back.
            events = [self._audit_event(actor, action, item_id) for action, item_id in plan.actions]
            for item_id, created in plan.created.items():
                self._write(created, vectors[item_id])
            for promoted in plan.promoted:
                # Its canonical bytes equal the stored row's, so the claim and topics are
                # unchanged and the stored vector stays as it is.
                self._write(promoted)
            for event in events:
                self._audit_row(event)
        return plan.results

    def _plan_insert(self, items: Sequence[Item], now: datetime) -> _InsertPlan:
        """Each item's outcome against the stored rows. Reads only; never writes.

        A created item is always the first item in the batch with its id, so a vector keyed by
        id in one pass fits the same id in another.
        """
        plan = _InsertPlan()
        staged: dict[str, Item] = {}
        for item in items:
            outcome, reason = self._insert_outcome(item, staged)
            plan.results.append(InsertResult(id=item.core.id, outcome=outcome, reason=reason))
            if outcome == InsertOutcome.CREATED:
                refuse_managed_collections(item, "insert")
            if outcome in (InsertOutcome.CREATED, InsertOutcome.PROMOTED):
                # A promoted row keeps its stored collections: _write touches only the item
                # row, so the incoming copy's links, merges and corroborations are ignored.
                stamped = item.model_copy(update={"ingested_at": now})
                staged[item.core.id] = stamped
                if outcome == InsertOutcome.CREATED:
                    plan.created[item.core.id] = stamped
                else:
                    plan.promoted.append(stamped)
                plan.actions.append(("insert", item.core.id))
            elif outcome == InsertOutcome.REJECTED:
                plan.actions.append((f"reject_{reason}", item.core.id))
        return plan

    def _vectors_by_id(self, items: dict[str, Item]) -> dict[str, Vector]:
        return dict(zip(items, self._vectors([i.core.claim for i in items.values()]), strict=True))

    def _insert_outcome(
        self, item: Item, staged: dict[str, Item]
    ) -> tuple[InsertOutcome, str | None]:
        earlier = staged.get(item.core.id)
        # An earlier item of the batch decides whatever is stored, so the row is not read then.
        row = None if earlier is not None else self._fetch(item.core.id)
        stored = None if row is None else self._load(row, None)
        return insert_outcome(stored, item, earlier=earlier)

    # --- links and state -----------------------------------------------------------

    def link(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        with self._tx(write=True):
            self._require(from_id)
            self._require(to_id)
            if from_id == to_id:
                raise StoreError("an item cannot link to itself")
            cursor = self._conn.execute(
                "INSERT INTO links(from_id, type, to_id) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (from_id, type.value, to_id),
            )
            if cursor.rowcount:
                self._audit_write(actor, f"link:{type}", from_id, related_id=to_id)

    def unlink(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        with self._tx(write=True):
            self._require(from_id)
            cursor = self._conn.execute(
                "DELETE FROM links WHERE from_id = %s AND type = %s AND to_id = %s",
                (from_id, type.value, to_id),
            )
            if cursor.rowcount:
                self._audit_write(actor, f"unlink:{type}", from_id, related_id=to_id)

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
    ) -> Item:
        update: dict[str, object] = {}
        if status is not None:
            update["status"] = status
        if valid_to == "clear":
            update["valid_to"] = None
        elif valid_to is not None:
            update["valid_to"] = valid_to
        if trust is not None:
            update["trust"] = trust
        if flags is not None:
            update["flags"] = list(flags)
        with self._tx(write=True):
            item = self._load(self._require(item_id), None)
            changed = item.replace(**update)
            self._write(changed)
            self._audit_write(actor, audit_action, item_id)
        return changed

    def update_question(self, item_id: str, state: QuestionState, *, actor: str) -> Item:
        with self._tx(write=True):
            item = self._load(self._require(item_id), None)
            if item.core.kind is not Kind.OPEN_QUESTION:
                raise StoreError("update_question takes an open_question item")
            refuse_erased(self, persons_named(state), persons_named(item.question_state))
            changed = item.replace(question_state=state)
            self._write(changed)
            self._audit_write(actor, "update_question", item_id)
        return changed

    # --- reads ---------------------------------------------------------------------

    def get(self, item_id: str, reader: Reader) -> Item | None:
        with self._tx(write=False), self._scoped(reader):
            row = self._fetch(item_id)
            if row is None or not reader.can_read(str(row["scope"])):
                return None
            return self._load(row, reader)

    def list_items(
        self, reader: Reader, *, statuses: Collection[Status], scopes: Collection[str] | None = None
    ) -> list[Item]:
        refuse_review_queue(reader, statuses)
        wanted = sorted({Status(s).value for s in statuses})
        if not wanted or (scopes is not None and not scopes):
            return []
        where = "status = ANY(%s::text[])"
        params: list[Any] = [wanted]
        reader_scopes = self._candidate_scopes(reader)
        if reader_scopes is not None:
            where += " AND scope = ANY(%s::text[])"
            params.append(reader_scopes)
        if scopes is not None:
            where += " AND scope = ANY(%s::text[])"
            params.append(sorted(set(scopes)))
        # Under the reader's scope setting, so row-level security keeps its scopes a second
        # time; the clauses above are the first.
        with self._tx(write=False), self._scoped(reader):
            rows = self._conn.execute(
                f"SELECT * FROM items WHERE {where} ORDER BY id", params
            ).fetchall()
            return self._load_many(rows, reader)

    def _filtered(self, query: SearchQuery, reader: Reader) -> list[_Row]:
        """Every row the query's filters and the reader's scopes allow, in browse order."""
        statuses = query.statuses
        if statuses is None:
            statuses = set(SERVABLE_STATUSES) | ({Status.SUPERSEDED} if query.as_of else set())
        where: list[str] = ["status = ANY(%s::text[])"]
        params: list[Any] = [sorted(s.value for s in statuses)]
        scopes: set[str] | None = None
        if reader.scopes is not None:
            scopes = set(reader.scopes)
        if query.scopes is not None:
            scopes = set(query.scopes) if scopes is None else scopes & set(query.scopes)
        if scopes is not None:
            if not scopes:
                return []
            where.append("scope = ANY(%s::text[])")
            params.append(sorted(scopes))
        if query.kinds is not None:
            where.append("kind = ANY(%s::text[])")
            params.append(sorted(k.value for k in query.kinds))
        if query.project is not None:
            where.append("project = %s")
            params.append(query.project)
        if query.topics is not None:
            where.append("topics_json ?| %s::text[]")
            params.append(sorted(query.topics))
        if query.valid_from is not None:
            where.append("valid_from >= %s")
            params.append(query.valid_from)
        if query.valid_to is not None:
            where.append("valid_from <= %s")
            params.append(query.valid_to)
        if query.ingested_from is not None:
            where.append("ingested_at IS NOT NULL AND ingested_at >= %s")
            params.append(query.ingested_from)
        if query.ingested_to is not None:
            where.append("ingested_at IS NOT NULL AND ingested_at <= %s")
            params.append(query.ingested_to)
        if query.as_of is not None:
            where.append("valid_from <= %s AND (valid_to IS NULL OR valid_to > %s)")
            params.extend([query.as_of, query.as_of])
        # SQLite sorts a NULL ingested_at last in DESC order; Postgres would sort it first.
        statement = (
            f"SELECT id, trust, ingested_at FROM items WHERE {' AND '.join(where)} "
            "ORDER BY ingested_at DESC NULLS LAST, id"
        )
        return self._conn.execute(statement, params).fetchall()

    def _keyword_ranking(self, text: str, allowed: dict[str, _Row]) -> list[str]:
        # One phrase per query word, in the words the index holds (rows.search_text), so the
        # parser sees plain words only.
        phrases = [" ".join(phrase) for phrase in search_phrases(text)]
        if not phrases:
            return []
        # Any phrase matches, as SQLite's OR of quoted words does: phraseto_tsquery needs a
        # punctuated word's tokens as a contiguous run. The OR of the per-phrase queries sits
        # in parentheses wherever it is used: @@ and || share one precedence and associate
        # left, so a bare `search_tsv @@ a || b` would parse as (search_tsv @@ a) || b. Each
        # phrase is a bound parameter, never sql.Literal, which does not double a %.
        # Normalisation 2 divides the rank by the document's length, as bm25 and the memory
        # store's overlap ratio weigh it: without it, a short exact match ties a longer row
        # that holds the same words, and the tie falls to the lower id.
        match = sql.SQL(" || ").join(sql.SQL("phraseto_tsquery('simple', %s)") for _ in phrases)
        statement = sql.SQL(
            "SELECT id FROM items WHERE id = ANY(%s::text[]) AND search_tsv @@ ({match}) "
            "ORDER BY ts_rank_cd(search_tsv, ({match}), 2) DESC, id"
        ).format(match=match)
        rows = self._conn.execute(statement, [list(allowed), *phrases, *phrases])
        return [r["id"] for r in rows]

    def _vector_ranking(self, vector: Sequence[float], allowed: dict[str, _Row]) -> list[str]:
        """Rank only the allowed ids by cosine distance, each scored exactly as SQLite scores
        it; nothing outside the filter is scored and no approximate index is consulted."""
        rows = self._conn.execute(
            "SELECT id, embedding <=> %s AS d FROM items_vec WHERE id = ANY(%s::text[]) "
            "ORDER BY d, id",
            (Vector(list(vector)), list(allowed)),
        )
        # Cosine distance is 1 - cosine, so d < 1.0 keeps exactly the positively similar rows.
        # A zero-norm vector has no cosine: pgvector reports NaN (d != d), and, like a zero
        # cosine, it is no hit.
        return [r["id"] for r in rows if r["d"] is not None and r["d"] == r["d"] and r["d"] < 1.0]

    def _hits(
        self,
        ordered: list[tuple[float, str]],
        keyword: list[str],
        vec: list[str],
        reader: Reader | None,
        k: int,
    ) -> list[SearchHit]:
        """Load up to k hits in the given (score, id) order."""
        keyword_rank = {item_id: rank for rank, item_id in enumerate(keyword, start=1)}
        vector_rank = {item_id: rank for rank, item_id in enumerate(vec, start=1)}
        hits: list[SearchHit] = []
        for score, item_id in ordered:
            if len(hits) == k:
                break
            row = self._fetch(item_id)
            if row is None:  # erased by another connection since the filter ran
                continue
            hits.append(
                SearchHit(
                    item=self._load(row, reader),
                    score=score,
                    keyword_rank=keyword_rank.get(item_id),
                    vector_rank=vector_rank.get(item_id),
                )
            )
        return hits

    def _rank(
        self,
        candidates: list[_Row],
        text: str | None,
        vector: Sequence[float] | None,
        k: int,
        reader: Reader | None,
    ) -> list[SearchHit]:
        if not candidates:
            return []
        if text is None and vector is None:
            # Browse order in every adapter: newest ingested_at first, then ascending id.
            return self._hits([(0.0, r["id"]) for r in candidates], [], [], reader, k)
        allowed = {r["id"]: r for r in candidates}
        keyword = self._keyword_ranking(text, allowed) if text is not None else []
        query_vector = vector if vector is not None else self._embedder.embed([text or ""])[0]
        vec = self._vector_ranking(query_vector, allowed)
        now = self._now()
        scored = sorted(
            (
                (
                    boost(
                        score,
                        trust=allowed[item_id]["trust"],
                        ingested_at=allowed[item_id]["ingested_at"],
                        now=now,
                    ),
                    item_id,
                )
                for item_id, score in reciprocal_rank_fusion([keyword, vec]).items()
            ),
            key=lambda s: (-s[0], s[1]),
        )
        return self._hits(scored, keyword, vec, reader, k)

    def search(self, query: SearchQuery, reader: Reader) -> list[SearchHit]:
        with self._tx(write=False), self._scoped(reader):
            return self._rank(
                self._filtered(query, reader), query.text, query.vector, query.k, reader
            )

    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
        if not scopes:
            return []
        statuses = sorted(s.value for s in LIVE_STATUSES)
        vector = self._embedder.embed([item.core.claim])[0]
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT id, trust, ingested_at FROM items WHERE id <> %s "
                "AND status = ANY(%s::text[]) AND scope = ANY(%s::text[]) "
                "AND kind <> 'open_question' ORDER BY ingested_at DESC NULLS LAST, id",
                (item.core.id, statuses, list(scopes)),
            ).fetchall()
            # Ingest-internal and never served, so the reader is unrestricted.
            return self._rank(rows, item.core.claim, vector, k, None)

    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]:
        with self._tx(write=False), self._scoped(reader):
            row = self._require(item_id)
            if not reader.can_read(str(row["scope"])):
                raise NotFound(item_id)
            own_time: datetime = row["ingested_at"] or row["valid_from"]
            entries: list[HistoryEntry] = [
                HistoryEntry(time=own_time, kind=SUPERSEDE_CHAIN[link.type][0], item_id=link.to_id)
                for link in self._links(item_id, reader)
                if link.type in SUPERSEDE_CHAIN
            ]
            for link_type, (_, received) in SUPERSEDE_CHAIN.items():
                holders = self._conn.execute(
                    "SELECT i.id, i.ingested_at, i.valid_from, i.scope FROM links l JOIN items i "
                    "ON i.id = l.from_id WHERE l.to_id = %s AND l.type = %s ORDER BY l.seq",
                    (item_id, link_type.value),
                )
                for s in holders:
                    if reader.can_read(str(s["scope"])):
                        when: datetime = s["ingested_at"] or s["valid_from"]
                        entries.append(HistoryEntry(time=when, kind=received, item_id=s["id"]))
            # Never the public query_audit: its _tx() would set '*' inside this restricted read.
            for event in self._query_audit(item_id=item_id):
                if event.related_id is not None:
                    # A link event must not reveal an other end the reader cannot read.
                    scope = self._scope_of(event.related_id)
                    if scope is None or not reader.can_read(scope):
                        continue
                entries.append(
                    HistoryEntry(
                        time=event.time, kind="audit", item_id=item_id, action=event.action
                    )
                )
        entries.sort(key=lambda e: (e.time, e.kind))
        return entries

    # --- merge -----------------------------------------------------------------------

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
    ) -> list[str]:
        now = self._now()
        entry_ids: list[str] = []
        with self._tx(write=True):
            self._require(target_id)
            already = self._conn.execute(
                "SELECT 1 FROM merged_sources WHERE target_id = %s AND item_id = %s",
                (target_id, item_id),
            ).fetchone()
            if already:
                return []
            refuse_erased(self, [corroborator, author.person_id])
            for source in sources:
                entry_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO merged_sources(entry_id, target_id, item_id, author_json, "
                    "content_hash, signer_key_id, ingested_at, source_json) "
                    "VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb)",
                    (
                        entry_id,
                        target_id,
                        item_id,
                        author.model_dump_json(),
                        content_hash,
                        signer_key_id,
                        now,
                        source.model_dump_json(),
                    ),
                )
                entry_ids.append(entry_id)
            if corroborator is not None:
                entry_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO corroborations(entry_id, target_id, person_id, signer_key_id, "
                    "ingested_at) VALUES (%s, %s, %s, %s, %s)",
                    (entry_id, target_id, corroborator, signer_key_id, now),
                )
                entry_ids.append(entry_id)
            self._audit_write(actor, "merge", target_id)
        return entry_ids

    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None:
        with self._tx(write=True):
            self._require(target_id)
            if entry_ids:
                for table in ("merged_sources", "corroborations"):
                    self._conn.execute(
                        f"DELETE FROM {table} WHERE target_id = %s AND entry_id = ANY(%s::text[])",
                        (target_id, list(entry_ids)),
                    )
            self._audit_write(actor, "unmerge", target_id)

    # --- erasure -------------------------------------------------------------------

    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport:
        restored: list[str] = []
        with self._tx(write=True):
            item = self._load(self._require(item_id), None)
            predecessors = superseded_predecessors(self, item)
            keys = forget_keys(item.core.author, everyone=everyone)
            outgoing = self._conn.execute("DELETE FROM links WHERE from_id = %s", (item_id,))
            incoming = self._conn.execute("DELETE FROM links WHERE to_id = %s", (item_id,))
            unlinked = outgoing.rowcount + incoming.rowcount
            self._delete_rows(item_id)
            for predecessor_id in predecessors:
                row = self._fetch(predecessor_id)
                if row is None or row["status"] != Status.SUPERSEDED.value:
                    continue
                if not still_superseded(self, predecessor_id):
                    predecessor = self._load(row, None).replace(status=Status.ACTIVE, valid_to=None)
                    self._write(predecessor)
                    restored.append(predecessor_id)
            secret = self._secret()
            for key in keys:
                self._put_tombstone_row(
                    item_id, keyed_hash(secret, item.content_hash, key), TombstoneKind.FORGET
                )
            self._audit_write(actor, "forget", item_id)
        return ErasureReport(
            item_id=item_id,
            removed=True,
            tombstones=len(keys),
            unlinked=unlinked,
            restored=restored,
            co_contributors=sorted({c.person_id for c in item.corroborated_by}),
        )

    # --- supporting records ----------------------------------------------------------

    def get_cursor(self, connector: str, scope: str) -> ConnectorState | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT * FROM cursors WHERE connector = %s AND scope = %s", (connector, scope)
            ).fetchone()
        if row is None:
            return None
        return ConnectorState(
            connector=row["connector"],
            scope=row["scope"],
            cursor=row["cursor"],
            updated_at=row["updated_at"],
        )

    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState:
        state = ConnectorState(
            connector=connector, scope=scope, cursor=cursor, updated_at=self._now()
        )
        with self._tx(write=True):
            self._conn.execute(
                "INSERT INTO cursors(connector, scope, cursor, updated_at) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (connector, scope) DO UPDATE SET cursor = excluded.cursor, "
                "updated_at = excluded.updated_at",
                (connector, scope, cursor, state.updated_at),
            )
        return state

    def append_audit(self, event: AuditEvent) -> None:
        stamped = self._stamped(event)
        with self._tx(write=True):
            self._audit_row(stamped)

    def _query_audit(
        self,
        *,
        item_id: str | None = None,
        since: datetime | None = None,
        related_id: str | None = None,
    ) -> list[AuditEvent]:
        """The audit rows, in the caller's transaction and under its scope setting."""
        where: list[str] = ["1 = 1"]
        params: list[Any] = []
        if item_id is not None:
            where.append("item_id = %s")
            params.append(item_id)
        if since is not None:
            where.append("time >= %s")
            params.append(since)
        if related_id is not None:
            where.append("related_id = %s")
            params.append(related_id)
        rows = self._conn.execute(
            f"SELECT * FROM audit WHERE {' AND '.join(where)} ORDER BY seq", params
        )
        return [
            AuditEvent(
                time=r["time"],
                actor=r["actor"],
                on_behalf_of=r["on_behalf_of"],
                action=r["action"],
                item_id=r["item_id"],
                related_id=r["related_id"],
            )
            for r in rows
        ]

    def query_audit(
        self,
        *,
        item_id: str | None = None,
        since: datetime | None = None,
        related_id: str | None = None,
    ) -> list[AuditEvent]:
        with self._tx(write=False):
            return self._query_audit(item_id=item_id, since=since, related_id=related_id)

    def _put_tombstone_row(self, item_id: str, hashed: str, kind: TombstoneKind) -> Tombstone:
        """Upsert one tombstone inside the caller's transaction."""
        stone = Tombstone(item_id=item_id, keyed_hash=hashed, kind=kind, time=self._now())
        self._conn.execute(
            "INSERT INTO tombstones(keyed_hash, item_id, kind, time) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (keyed_hash) DO UPDATE SET item_id = excluded.item_id, "
            "kind = excluded.kind, time = excluded.time",
            (hashed, item_id, kind.value, stone.time),
        )
        return stone

    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone:
        with self._tx(write=True):
            return self._put_tombstone_row(item_id, keyed_hash, kind)

    @staticmethod
    def _tombstone(row: _Row) -> Tombstone:
        return Tombstone(
            item_id=row["item_id"],
            keyed_hash=row["keyed_hash"],
            kind=TombstoneKind(row["kind"]),
            time=row["time"],
        )

    def has_tombstone(self, keyed_hash: str) -> Tombstone | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT * FROM tombstones WHERE keyed_hash = %s", (keyed_hash,)
            ).fetchone()
        return None if row is None else self._tombstone(row)

    def tombstones_since(self, since: datetime) -> list[Tombstone]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT * FROM tombstones WHERE time >= %s ORDER BY time, keyed_hash", (since,)
            ).fetchall()
        return [self._tombstone(r) for r in rows]

    def _secret(self) -> str:
        """The KB secret, read from the meta row each time it is used, so a store opened
        before a restore keys every tombstone under the restored secret. Inside a write it
        reads in that write's transaction."""
        with self._tx(write=False):
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'secret'").fetchone()
        if row is None:
            raise StoreError("the knowledge base holds no secret")
        return str(row["value"])

    def get_meta(self) -> KBMeta:
        return self._meta.replace(secret=self._secret())

    def _holds_records(self) -> bool:
        """Whether the schema holds anything but key records and audit rows, in the caller's
        transaction."""
        row = self._conn.execute(_HOLDS_RECORDS).fetchone()
        return row is not None and bool(row["held"])

    def _insert_many(self, statement: str, rows: Sequence[Sequence[Any]]) -> None:
        """Run the statement once per row, in order, inside the caller's transaction."""
        if rows:
            with self._conn.cursor() as cursor:
                cursor.executemany(statement, rows)

    def restore(self, snapshot: StoreSnapshot, *, actor: str, secret: str | None = None) -> None:
        if self._in_batch:
            raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
        # A fail-fast check before the embedding; the one that counts runs under the lock.
        with self._tx(write=False):
            held = self._holds_records()
        if held:
            raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
        restore_checks(snapshot, secret)
        vectors = self._vectors([item.core.claim for item in snapshot.items])
        merged, corroborations = merged_in_order(snapshot)
        # Under the writer lock, as the store's own authority.
        with self._tx(write=True):
            # After pg_advisory_xact_lock, so no write another connection commits slips past.
            if self._holds_records():
                raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
            # Tombstones before any item, each with its exported time, not
            # _put_tombstone_row's clock.
            self._insert_many(
                "INSERT INTO tombstones(keyed_hash, item_id, kind, time) VALUES (%s, %s, %s, %s)",
                [(t.keyed_hash, t.item_id, t.kind.value, t.time) for t in snapshot.tombstones],
            )
            for item, vector in zip(snapshot.items, vectors, strict=True):
                self._write(item, vector)
            # The seq columns follow insertion order: links in list order, the merged
            # sources and corroborations in merged_in_order.
            self._insert_many(
                "INSERT INTO links(from_id, type, to_id) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                [
                    (item.core.id, link.type.value, link.to_id)
                    for item in snapshot.items
                    for link in item.links
                ],
            )
            self._insert_many(
                "INSERT INTO merged_sources(entry_id, target_id, item_id, author_json, "
                "content_hash, signer_key_id, ingested_at, source_json) "
                "VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb)",
                [
                    (
                        entry.entry_id,
                        target_id,
                        entry.item_id,
                        entry.author.model_dump_json(),
                        entry.content_hash,
                        entry.signer_key_id,
                        entry.ingested_at,
                        entry.source.model_dump_json(),
                    )
                    for target_id, entry in merged
                ],
            )
            self._insert_many(
                "INSERT INTO corroborations(entry_id, target_id, person_id, signer_key_id, "
                "ingested_at) VALUES (%s, %s, %s, %s, %s)",
                [
                    (
                        entry.entry_id,
                        target_id,
                        entry.person_id,
                        entry.signer_key_id,
                        entry.ingested_at,
                    )
                    for target_id, entry in corroborations
                ],
            )
            self._insert_many(
                "INSERT INTO votes(item_id, principal_id, record_json) VALUES (%s, %s, %s::jsonb)",
                [(v.item_id, v.principal.id, v.model_dump_json()) for v in snapshot.votes],
            )
            self._insert_many(
                "INSERT INTO cursors(connector, scope, cursor, updated_at) VALUES (%s, %s, %s, %s)",
                [(c.connector, c.scope, c.cursor, c.updated_at) for c in snapshot.cursors],
            )
            self._insert_many(
                "INSERT INTO persons(person_id, record_json) VALUES (%s, %s::jsonb)",
                [(p.person_id, p.model_dump_json()) for p in snapshot.persons],
            )
            # An upsert: a key the store holds under one of these ids is replaced.
            for key in snapshot.keys:
                self._write_key(key)
            for token in snapshot.tokens:
                self._write_token(token)
            for dispute in snapshot.disputes:
                self._write_dispute(dispute)
            for notice in snapshot.notices:
                self._write_notice(notice)
            self._insert_many(
                "INSERT INTO source_states(name, record_json) VALUES (%s, %s::jsonb)",
                [(s.name, s.model_dump_json()) for s in snapshot.source_states],
            )
            self._insert_many(
                "INSERT INTO outbox(id, state, created_at, sent_at, record_json) "
                "VALUES (%s, %s, %s, %s, %s::jsonb)",
                [
                    (m.id, m.state.value, m.created_at, m.sent_at, m.model_dump_json())
                    for m in snapshot.messages
                ],
            )
            self._insert_many(
                "INSERT INTO needs_review(id, source, scope, created_at, record_json) "
                "VALUES (%s, %s, %s, %s, %s::jsonb)",
                [
                    (c.id, c.source, c.scope, c.created_at, c.model_dump_json())
                    for c in snapshot.needs_review
                ],
            )
            # As given, after the rows the store holds: not through _stamped.
            for event in snapshot.audit:
                self._audit_row(event)
            # Last, so no erased-person guard runs on the records the erasure kept.
            self._insert_many(
                "INSERT INTO erased_persons(person_id) VALUES (%s)",
                [(person_id,) for person_id in snapshot.erased],
            )
            # The one place the secret changes; the app role's grant on every table covers it.
            if secret is not None:
                self._conn.execute("UPDATE meta SET value = %s WHERE key = 'secret'", (secret,))
            # The clock is read once, here, after every other record is written.
            self._audit_write(actor, "restore", None)

    def snapshot(self) -> StoreSnapshot:
        # A write transaction that writes nothing: its outermost one takes the writer lock,
        # which every writer takes, so no write commits between its reads, where READ
        # COMMITTED alone would give each SELECT its own view. It reads as the store's own
        # authority, one field at a time, in StoreSnapshot's field order.
        with self._tx(write=True):
            return StoreSnapshot(
                items=self._snapshot_items(),
                merged_order=self._snapshot_merged_order(),
                corroboration_order=self._snapshot_corroboration_order(),
                votes=self._snapshot_votes(),
                audit=self._snapshot_audit(),
                tombstones=self._snapshot_tombstones(),
                cursors=self._snapshot_cursors(),
                persons=self._snapshot_persons(),
                keys=self._snapshot_keys(),
                tokens=self._snapshot_tokens(),
                disputes=self._snapshot_disputes(),
                notices=self._snapshot_notices(),
                source_states=self._snapshot_source_states(),
                messages=self._snapshot_messages(),
                needs_review=self._snapshot_needs_review(),
                erased=self._snapshot_erased(),
            )

    # Each _snapshot_ reader runs in snapshot's transaction, under the store's own authority.

    def _records(self, table: str) -> list[Any]:
        """Every row's record_json of a team-record table, parsed by the driver."""
        rows = self._conn.execute(f"SELECT record_json FROM {table}").fetchall()
        return [r["record_json"] for r in rows]

    def _snapshot_items(self) -> list[Item]:
        rows = self._conn.execute("SELECT * FROM items ORDER BY id").fetchall()
        return self._load_many(rows, None)

    def _entry_order(self, table: str) -> list[str]:
        """The table's entry ids by seq: the order merge appended them across every target,
        as merged_entries_by_key reads it."""
        rows = self._conn.execute(f"SELECT entry_id FROM {table} ORDER BY seq").fetchall()
        return [str(r["entry_id"]) for r in rows]

    def _snapshot_merged_order(self) -> list[str]:
        return self._entry_order("merged_sources")

    def _snapshot_corroboration_order(self) -> list[str]:
        return self._entry_order("corroborations")

    def _snapshot_votes(self) -> list[Vote]:
        return sorted(
            (Vote.model_validate(r) for r in self._records("votes")),
            key=lambda v: (v.item_id, v.principal.id),
        )

    def _snapshot_audit(self) -> list[AuditEvent]:
        return self._query_audit()

    def _snapshot_tombstones(self) -> list[Tombstone]:
        rows = self._conn.execute("SELECT * FROM tombstones").fetchall()
        return sorted((self._tombstone(r) for r in rows), key=lambda t: (t.time, t.keyed_hash))

    def _snapshot_cursors(self) -> list[ConnectorState]:
        rows = self._conn.execute("SELECT * FROM cursors").fetchall()
        return sorted(
            (
                ConnectorState(
                    connector=r["connector"],
                    scope=r["scope"],
                    cursor=r["cursor"],
                    updated_at=r["updated_at"],
                )
                for r in rows
            ),
            key=lambda c: (c.connector, c.scope),
        )

    def _snapshot_persons(self) -> list[Person]:
        return sorted(
            (Person.model_validate(r) for r in self._records("persons")),
            key=lambda p: p.person_id,
        )

    def _snapshot_keys(self) -> list[KeyRecord]:
        return sorted(
            (KeyRecord.model_validate(r) for r in self._records("keys")), key=lambda k: k.key_id
        )

    def _snapshot_tokens(self) -> list[TokenRecord]:
        return sorted(
            (TokenRecord.model_validate(r) for r in self._records("tokens")),
            key=lambda t: t.token_id,
        )

    def _snapshot_disputes(self) -> list[Dispute]:
        return sorted(
            (Dispute.model_validate(r) for r in self._records("disputes")),
            key=lambda d: (d.opened_at, d.id),
        )

    def _snapshot_notices(self) -> list[Notice]:
        return sorted(
            (Notice.model_validate(r) for r in self._records("notices")),
            key=lambda n: (n.created_at, n.id),
        )

    def _snapshot_source_states(self) -> list[SourceState]:
        return sorted(
            (SourceState.model_validate(r) for r in self._records("source_states")),
            key=lambda s: s.name,
        )

    def _snapshot_messages(self) -> list[OutboxMessage]:
        return in_message_order(OutboxMessage.model_validate(r) for r in self._records("outbox"))

    def _snapshot_needs_review(self) -> list[NeedsReviewChunk]:
        return in_chunk_order(
            NeedsReviewChunk.model_validate(r) for r in self._records("needs_review")
        )

    def _snapshot_erased(self) -> list[str]:
        rows = self._conn.execute("SELECT person_id FROM erased_persons").fetchall()
        return sorted(str(r["person_id"]) for r in rows)

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(vector_search=True, row_level_security=True, history_rewrite=False)

    def counts_by_status(self, reader: Reader | None = None) -> dict[str, int]:
        where = ""
        params: list[Any] = []
        if reader is not None:
            where = "WHERE status NOT IN ('candidate', 'expired') "
            if reader.scopes is not None:
                if not reader.scopes:
                    return {}
                where += "AND scope = ANY(%s::text[]) "
                params.append(sorted(reader.scopes))
        # Inside the reader's scope setting, so row-level security counts its scopes again.
        with self._tx(write=False), self._scoped(reader):
            rows = self._conn.execute(
                f"SELECT status, count(*) AS n FROM items {where}GROUP BY status ORDER BY status",
                params,
            ).fetchall()
        return {str(r["status"]): int(r["n"]) for r in rows}

    def find_by_content_hash(self, content_hash: str, scope: str) -> list[Item]:
        """Live items in `scope` whose content_hash matches, ascending id."""
        live = sorted(s.value for s in LIVE_STATUSES)
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT * FROM items WHERE content_hash = %s AND scope = %s "
                "AND status = ANY(%s::text[]) ORDER BY id",
                (content_hash, scope, live),
            ).fetchall()
            return [self._load(r, None) for r in rows]

    def list_questions(
        self,
        *,
        scopes: Sequence[str] | None,
        statuses: Collection[Status] = frozenset({Status.ACTIVE}),
    ) -> list[Item]:
        wanted = sorted(s.value for s in statuses)
        if not wanted or (scopes is not None and not scopes):
            return []
        where = "kind = %s AND status = ANY(%s::text[])"
        params: list[Any] = [Kind.OPEN_QUESTION.value, wanted]
        if scopes is not None:
            where += " AND scope = ANY(%s::text[])"
            params.append(sorted(set(scopes)))
        with self._tx(write=False):
            rows = self._conn.execute(
                f"SELECT * FROM items WHERE {where} ORDER BY id", params
            ).fetchall()
            return [self._load(r, None) for r in rows]

    # --- persons and keys ------------------------------------------------------------------

    def put_person(self, person: Person, *, actor: str, recreate: bool = False) -> None:
        problem = person_id_problem(person.person_id)
        if problem is not None:
            raise StoreError(problem)
        with self._tx(write=True):
            if self.is_erased(person.person_id):
                if not recreate:
                    raise ErasedPerson("the write names an erased person")
                self._conn.execute(
                    "DELETE FROM erased_persons WHERE person_id = %s", (person.person_id,)
                )
            self._conn.execute(
                "INSERT INTO persons(person_id, record_json) VALUES (%s, %s::jsonb) "
                "ON CONFLICT (person_id) DO UPDATE SET record_json = excluded.record_json",
                (person.person_id, person.model_dump_json()),
            )
            self._audit_write(actor, "put_person", None)

    def get_person(self, person_id: str) -> Person | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT record_json FROM persons WHERE person_id = %s", (person_id,)
            ).fetchone()
        return None if row is None else Person.model_validate(row["record_json"])

    def list_persons(self) -> list[Person]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT record_json FROM persons ORDER BY person_id"
            ).fetchall()
        return [Person.model_validate(r["record_json"]) for r in rows]

    def _write_key(self, key: KeyRecord) -> None:
        """Upsert one key record inside the caller's transaction."""
        self._conn.execute(
            "INSERT INTO keys(key_id, person_id, revoked_at, record_json) "
            "VALUES (%s, %s, %s, %s::jsonb) "
            "ON CONFLICT (key_id) DO UPDATE SET person_id = excluded.person_id, "
            "revoked_at = excluded.revoked_at, record_json = excluded.record_json",
            (key.key_id, key.person_id, key.revoked_at, key.model_dump_json()),
        )

    def put_key(self, key: KeyRecord, *, actor: str) -> None:
        with self._tx(write=True):
            stored = self.get_key(key.key_id)
            refuse_erased(self, persons_named(key), persons_named(stored))
            self._write_key(upserted_key(stored, key))
            self._audit_write(actor, "put_key", None, related_id=key.key_id)

    def get_key(self, key_id: str) -> KeyRecord | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT record_json FROM keys WHERE key_id = %s", (key_id,)
            ).fetchone()
        return None if row is None else KeyRecord.model_validate(row["record_json"])

    def list_keys(self, person_id: str) -> list[KeyRecord]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT record_json FROM keys WHERE person_id = %s", (person_id,)
            ).fetchall()
        return sorted(
            (KeyRecord.model_validate(r["record_json"]) for r in rows),
            key=lambda k: (k.enrolled_at, k.key_id),
        )

    def revoke_key(
        self,
        key_id: str,
        *,
        revoked_at: datetime,
        compromised_since: datetime | None = None,
        reason: str | None = None,
        actor: str,
    ) -> KeyRecord:
        with self._tx(write=True):
            stored = self.get_key(key_id)
            if stored is None:
                raise NotFound(key_id)
            revoked = revoked_key(
                stored, revoked_at=revoked_at, compromised_since=compromised_since, reason=reason
            )
            self._write_key(revoked)
            self._audit_write(actor, "revoke_key", None, related_id=key_id)
        return revoked

    # --- tokens ----------------------------------------------------------------------------

    def _write_token(self, token: TokenRecord) -> None:
        """Upsert one token record inside the caller's transaction."""
        self._conn.execute(
            "INSERT INTO tokens(token_id, person_id, owner, revoked_at, record_json) "
            "VALUES (%s, %s, %s, %s, %s::jsonb) "
            "ON CONFLICT (token_id) DO UPDATE SET person_id = excluded.person_id, "
            "owner = excluded.owner, revoked_at = excluded.revoked_at, "
            "record_json = excluded.record_json",
            (
                token.token_id,
                token.person_id,
                token.owner,
                token.revoked_at,
                token.model_dump_json(),
            ),
        )

    def put_token(self, token: TokenRecord, *, actor: str) -> None:
        with self._tx(write=True):
            stored = self.get_token(token.token_id)
            refuse_erased(self, persons_named(token), persons_named(stored))
            self._write_token(upserted_token(stored, token))
            self._audit_write(actor, "put_token", None, related_id=token.token_id)

    def get_token(self, token_id: str) -> TokenRecord | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT record_json FROM tokens WHERE token_id = %s", (token_id,)
            ).fetchone()
        return None if row is None else TokenRecord.model_validate(row["record_json"])

    def list_tokens(self, person_id: str) -> list[TokenRecord]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT record_json FROM tokens WHERE owner = %s OR person_id = %s",
                (person_id, person_id),
            ).fetchall()
        return sorted(
            (TokenRecord.model_validate(r["record_json"]) for r in rows),
            key=lambda t: (t.issued_at, t.token_id),
        )

    def revoke_token(self, token_id: str, *, revoked_at: datetime, actor: str) -> TokenRecord:
        with self._tx(write=True):
            stored = self.get_token(token_id)
            if stored is None:
                raise NotFound(token_id)
            revoked = revoked_token(stored, revoked_at=revoked_at)
            self._write_token(revoked)
            self._audit_write(actor, "revoke_token", None, related_id=token_id)
        return revoked

    # --- disputes ------------------------------------------------------------------------

    def _write_dispute(self, dispute: Dispute) -> None:
        """Upsert one dispute and replace its item index inside the caller's transaction."""
        self._conn.execute(
            "INSERT INTO disputes(id, scope, closed_at, record_json) "
            "VALUES (%s, %s, %s, %s::jsonb) "
            "ON CONFLICT (id) DO UPDATE SET scope = excluded.scope, "
            "closed_at = excluded.closed_at, record_json = excluded.record_json",
            (dispute.id, dispute.scope, dispute.closed_at, dispute.model_dump_json()),
        )
        self._conn.execute("DELETE FROM dispute_items WHERE dispute_id = %s", (dispute.id,))
        self._conn.execute(
            "INSERT INTO dispute_items(dispute_id, item_id) "
            "SELECT %s, unnest(%s::text[]) ON CONFLICT DO NOTHING",
            (dispute.id, list(dispute.item_ids)),
        )

    def _require_dispute(self, dispute_id: str) -> Dispute:
        dispute = self.get_dispute(dispute_id)
        if dispute is None:
            raise NotFound(dispute_id)
        return dispute

    def open_dispute(self, dispute: Dispute, *, actor: str) -> None:
        with self._tx(write=True):
            if self.get_dispute(dispute.id) is not None:
                raise StoreError(f"dispute {dispute.id} already exists")
            refuse_erased(self, persons_named(dispute))
            self._write_dispute(dispute)
            self._audit_write(actor, "open_dispute", None)

    def update_dispute(
        self,
        dispute_id: str,
        *,
        item_ids: Sequence[str] | None = None,
        owner: str | None | Literal["clear"] = None,
        actor: str,
    ) -> Dispute:
        with self._tx(write=True):
            stored = self._require_dispute(dispute_id)
            refuse_erased(self, [None if owner == "clear" else owner], persons_named(stored))
            updated = updated_dispute(stored, item_ids=item_ids, owner=owner)
            self._write_dispute(updated)
            self._audit_write(actor, "update_dispute", None)
        return updated

    def close_dispute(
        self, dispute_id: str, *, closed_at: datetime, ruling_id: str | None, actor: str
    ) -> Dispute:
        with self._tx(write=True):
            closed = closed_dispute(
                self._require_dispute(dispute_id), closed_at=closed_at, ruling_id=ruling_id
            )
            self._write_dispute(closed)
            self._audit_write(actor, "close_dispute", None)
        return closed

    def get_dispute(self, dispute_id: str) -> Dispute | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT record_json FROM disputes WHERE id = %s", (dispute_id,)
            ).fetchone()
        return None if row is None else Dispute.model_validate(row["record_json"])

    def list_disputes(
        self,
        *,
        scopes: Sequence[str] | None = None,
        item_id: str | None = None,
        open_only: bool = True,
    ) -> list[Dispute]:
        where: list[str] = ["1 = 1"]
        params: list[Any] = []
        if scopes is not None:
            wanted = sorted(set(scopes))
            if not wanted:
                return []
            where.append("d.scope = ANY(%s::text[])")
            params.append(wanted)
        if item_id is not None:
            where.append(
                "EXISTS (SELECT 1 FROM dispute_items di "
                "WHERE di.dispute_id = d.id AND di.item_id = %s)"
            )
            params.append(item_id)
        if open_only:
            where.append("d.closed_at IS NULL")
        with self._tx(write=False):
            rows = self._conn.execute(
                f"SELECT d.record_json FROM disputes d WHERE {' AND '.join(where)}", params
            ).fetchall()
        return sorted(
            (Dispute.model_validate(r["record_json"]) for r in rows),
            key=lambda d: (d.opened_at, d.id),
        )

    # --- votes ---------------------------------------------------------------------------

    def record_vote(
        self,
        item_id: str,
        principal: Principal,
        value: Literal["helpful", "wrong"],
        note: str | None = None,
        *,
        flags: Sequence[str] = (),
        actor: str,
    ) -> Vote:
        vote = Vote.build(
            item_id=item_id,
            principal=principal,
            value=value,
            note=note,
            flags=list(flags),
            time=self._now(),
        )
        with self._tx(write=True):
            self._require(item_id)
            refuse_erased(
                self, [principal.person_id], persons_named(self._vote(item_id, principal.id))
            )
            self._conn.execute(
                "INSERT INTO votes(item_id, principal_id, record_json) VALUES (%s, %s, %s::jsonb) "
                "ON CONFLICT (item_id, principal_id) DO UPDATE SET "
                "record_json = excluded.record_json",
                (item_id, principal.id, vote.model_dump_json()),
            )
            self._audit_write(actor, "record_vote", item_id)
        return vote

    def _vote(self, item_id: str, principal_id: str) -> Vote | None:
        """The principal's stored vote on the item, inside the caller's transaction."""
        row = self._conn.execute(
            "SELECT record_json FROM votes WHERE item_id = %s AND principal_id = %s",
            (item_id, principal_id),
        ).fetchone()
        return None if row is None else Vote.model_validate(row["record_json"])

    def clear_votes(self, item_id: str, *, actor: str) -> None:
        with self._tx(write=True):
            self._conn.execute("DELETE FROM votes WHERE item_id = %s", (item_id,))
            self._audit_write(actor, "clear_votes", item_id)

    def list_votes(self, item_id: str) -> list[Vote]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT record_json FROM votes WHERE item_id = %s", (item_id,)
            ).fetchall()
        return sorted(
            (Vote.model_validate(r["record_json"]) for r in rows),
            key=lambda v: (v.time, v.principal.id),
        )

    def flagged_votes(self, scopes: Sequence[str] | None) -> list[Vote]:
        if scopes is not None and not scopes:
            return []
        live = sorted(s.value for s in LIVE_STATUSES)
        where = ["i.status = ANY(%s::text[])", "(v.record_json -> 'flags') ? %s"]
        params: list[Any] = [live, INJECTION_SUSPECT]
        if scopes is not None:
            where.append("i.scope = ANY(%s::text[])")
            params.append(list(scopes))
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT v.record_json FROM votes v JOIN items i ON i.id = v.item_id "
                f"WHERE {' AND '.join(where)} ORDER BY v.item_id, v.principal_id",
                params,
            ).fetchall()
        return [Vote.model_validate(r["record_json"]) for r in rows]

    # --- notices -------------------------------------------------------------------------

    def _write_notice(self, notice: Notice) -> None:
        """Upsert one notice inside the caller's transaction."""
        self._conn.execute(
            "INSERT INTO notices(id, recipient, dismissed_at, record_json) "
            "VALUES (%s, %s, %s, %s::jsonb) "
            "ON CONFLICT (id) DO UPDATE SET recipient = excluded.recipient, "
            "dismissed_at = excluded.dismissed_at, record_json = excluded.record_json",
            (notice.id, notice.recipient, notice.dismissed_at, notice.model_dump_json()),
        )

    def put_notice(self, notice: Notice, *, actor: str) -> None:
        with self._tx(write=True):
            refuse_erased(self, persons_named(notice), persons_named(self.get_notice(notice.id)))
            self._write_notice(notice)
            self._audit_write(actor, "put_notice", notice.item_id)

    def get_notice(self, notice_id: str) -> Notice | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT record_json FROM notices WHERE id = %s", (notice_id,)
            ).fetchone()
        return None if row is None else Notice.model_validate(row["record_json"])

    def list_notices(self, recipient: str, *, include_dismissed: bool = False) -> list[Notice]:
        statement = "SELECT record_json FROM notices WHERE recipient = %s"
        if not include_dismissed:
            statement += " AND dismissed_at IS NULL"
        with self._tx(write=False):
            rows = self._conn.execute(statement, (recipient,)).fetchall()
        return _in_notice_order(rows)

    def notices_for(self, item_id: str) -> list[Notice]:
        with self._tx(write=False):
            rows = self._conn.execute(
                f"SELECT record_json FROM notices WHERE {_NOTICE_NAMES_ITEM}", (item_id,)
            ).fetchall()
        return _in_notice_order(rows)

    def dismiss_notice(self, notice_id: str, *, dismissed_at: datetime, actor: str) -> Notice:
        with self._tx(write=True):
            stored = self.get_notice(notice_id)
            if stored is None:
                raise NotFound(notice_id)
            dismissed = stored.replace(dismissed_at=dismissed_at)
            self._write_notice(dismissed)
            self._audit_write(actor, "dismiss_notice", stored.item_id)
        return dismissed

    def delete_notices_for(self, item_id: str, *, actor: str) -> int:
        with self._tx(write=True):
            cursor = self._conn.execute(
                f"DELETE FROM notices WHERE {_NOTICE_NAMES_ITEM}", (item_id,)
            )
            self._audit_write(actor, "delete_notices_for", item_id)
        return cursor.rowcount

    # --- team sources, the outbox and the needs-review bucket ----------------------------

    def put_source_state(self, state: SourceState, *, actor: str) -> None:
        with self._tx(write=True):
            refuse_erased(
                self, persons_named(state), persons_named(self.get_source_state(state.name))
            )
            self._conn.execute(
                "INSERT INTO source_states(name, record_json) VALUES (%s, %s::jsonb) "
                "ON CONFLICT (name) DO UPDATE SET record_json = excluded.record_json",
                (state.name, state.model_dump_json()),
            )
            self._audit_write(actor, "put_source_state", None)

    def get_source_state(self, name: str) -> SourceState | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT record_json FROM source_states WHERE name = %s", (name,)
            ).fetchone()
        return None if row is None else SourceState.model_validate(row["record_json"])

    def list_source_states(self) -> list[SourceState]:
        with self._tx(write=False):
            rows = self._conn.execute("SELECT record_json FROM source_states").fetchall()
        # Sorted in Python, by code point as SQLite's ORDER BY name sorts.
        return sorted(
            (SourceState.model_validate(r["record_json"]) for r in rows), key=lambda s: s.name
        )

    def put_message(self, message: OutboxMessage, *, actor: str) -> None:
        with self._tx(write=True):
            refuse_erased(self, persons_named(message), persons_named(self.get_message(message.id)))
            self._conn.execute(
                "INSERT INTO outbox(id, state, created_at, sent_at, record_json) "
                "VALUES (%s, %s, %s, %s, %s::jsonb) "
                "ON CONFLICT (id) DO UPDATE SET state = excluded.state, "
                "created_at = excluded.created_at, sent_at = excluded.sent_at, "
                "record_json = excluded.record_json",
                (
                    message.id,
                    message.state.value,
                    message.created_at,
                    message.sent_at,
                    message.model_dump_json(),
                ),
            )
            self._audit_write(actor, "put_message", message.item_id, message.id)

    def get_message(self, message_id: str) -> OutboxMessage | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT record_json FROM outbox WHERE id = %s", (message_id,)
            ).fetchone()
        return None if row is None else OutboxMessage.model_validate(row["record_json"])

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
        # Every filter is a clause of the query, each an equality or a jsonb `?` over a whole
        # value, so a row that no filter keeps is never parsed.
        where: list[str] = []
        params: list[Any] = []
        if states is not None:
            if not states:
                return []
            where.append("state = ANY(%s::text[])")
            params.append(sorted(MessageState(s).value for s in states))
        if kind is not None:
            where.append("record_json->>'kind' = %s")
            params.append(MessageKind(kind).value)
        if recipient is not None:
            where.append("record_json->'recipients' ? %s")
            params.append(recipient)
        if names_item is not None:
            where.append("(record_json->>'item_id' = %s OR record_json->'included' ? %s)")
            params.extend([names_item, names_item])
        keyed = {"notice_id": notice_id, "dispute_id": dispute_id, "source": source}
        for key, value in keyed.items():
            if value is not None:
                where.append(f"record_json->>'{key}' = %s")
                params.append(value)
        if sent_since is not None:
            where.append("sent_at >= %s")
            params.append(sent_since)
        statement = "SELECT record_json FROM outbox"
        if where:
            statement += " WHERE " + " AND ".join(where)
        with self._tx(write=False):
            rows = self._conn.execute(statement, params).fetchall()
        return in_message_order(OutboxMessage.model_validate(r["record_json"]) for r in rows)

    def count_messages(self) -> dict[MessageState, int]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT state, count(*) AS n FROM outbox GROUP BY state"
            ).fetchall()
        return {MessageState(r["state"]): r["n"] for r in rows}

    def count_message_errors(self) -> dict[str, int]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT record_json->>'error' AS error, count(*) AS n FROM outbox "
                "WHERE record_json->>'error' IS NOT NULL GROUP BY record_json->>'error'"
            ).fetchall()
        return {r["error"]: r["n"] for r in rows}

    def put_needs_review(self, chunk: NeedsReviewChunk, *, actor: str) -> None:
        with self._tx(write=True):
            self._conn.execute(
                "INSERT INTO needs_review(id, source, scope, created_at, record_json) "
                "VALUES (%s, %s, %s, %s, %s::jsonb) "
                "ON CONFLICT (id) DO UPDATE SET source = excluded.source, "
                "scope = excluded.scope, created_at = excluded.created_at, "
                "record_json = excluded.record_json",
                (chunk.id, chunk.source, chunk.scope, chunk.created_at, chunk.model_dump_json()),
            )
            self._audit_write(actor, "put_needs_review", None, chunk.id)

    def list_needs_review(
        self, source: str, *, reader: Reader | None = None
    ) -> list[NeedsReviewChunk]:
        scopes = self._candidate_scopes(reader)
        # A restricted reader with no scopes reads nothing.
        if scopes == []:
            return []
        statement = "SELECT record_json FROM needs_review WHERE source = %s"
        params: list[Any] = [source]
        if scopes is not None:
            statement += " AND scope = ANY(%s::text[])"
            params.append(scopes)
        # Under the reader's scope setting, so row-level security keeps its scopes a second
        # time; the clause above is the first.
        with self._tx(write=False), self._scoped(reader):
            rows = self._conn.execute(statement, params).fetchall()
        return in_chunk_order(NeedsReviewChunk.model_validate(r["record_json"]) for r in rows)

    def delete_needs_review(self, chunk_id: str, *, actor: str) -> bool:
        with self._tx(write=True):
            cursor = self._conn.execute("DELETE FROM needs_review WHERE id = %s", (chunk_id,))
            removed = cursor.rowcount > 0
            if removed:
                self._audit_write(actor, "delete_needs_review", None, chunk_id)
        return removed

    # --- withdrawal ----------------------------------------------------------------------

    def links_to(self, item_id: str) -> list[tuple[str, LinkType]]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT from_id, type FROM links WHERE to_id = %s ORDER BY from_id, type",
                (item_id,),
            ).fetchall()
        return [(r["from_id"], LinkType(r["type"])) for r in rows]

    def delete_item(self, item_id: str, *, actor: str) -> None:
        with self._tx(write=True):
            self._require(item_id)
            self._conn.execute("DELETE FROM links WHERE to_id = %s", (item_id,))
            self._delete_rows(item_id)
            self._audit_write(actor, "delete_item", item_id)

    def items_signed_by(self, key_id: str, *, ingested_after: datetime | None = None) -> list[Item]:
        statement = "SELECT * FROM items WHERE signer_key_id = %s"
        params: list[Any] = [key_id]
        if ingested_after is not None:
            statement += " AND ingested_at > %s"
            params.append(ingested_after)
        with self._tx(write=False):
            rows = self._conn.execute(statement + " ORDER BY id", params).fetchall()
            return [self._load(r, None) for r in rows]

    def live_items_flagged(self, flag: str) -> list[Item]:
        live = sorted(s.value for s in LIVE_STATUSES)
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT * FROM items WHERE status = ANY(%s::text[]) AND flags_json ? %s "
                "ORDER BY id",
                (live, flag),
            ).fetchall()
            return [self._load(r, None) for r in rows]

    def merged_entries_by_key(
        self, key_id: str, *, ingested_after: datetime | None = None
    ) -> list[tuple[str, str]]:
        where = "signer_key_id = %s"
        params: list[Any] = [key_id]
        if ingested_after is not None:
            where += " AND ingested_at > %s"
            params.append(ingested_after)
        entries: list[tuple[str, str]] = []
        with self._tx(write=False):
            for table in ("merged_sources", "corroborations"):
                rows = self._conn.execute(
                    f"SELECT target_id, entry_id FROM {table} WHERE {where} ORDER BY seq", params
                )
                entries.extend((r["target_id"], r["entry_id"]) for r in rows)
        return entries

    def merged_entry(self, item_id: str) -> tuple[str, MergedSource] | None:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT * FROM merged_sources WHERE item_id = %s ORDER BY seq LIMIT 1", (item_id,)
            ).fetchone()
        return None if row is None else (row["target_id"], self._merged_source(row))

    # --- erasing a person ----------------------------------------------------------------

    def items_of_person(self, person_id: str, *, names: Collection[str] = ()) -> list[Item]:
        # The linked and own-scope rows are selected in the query; an unlinked row (no
        # author_person_id) only when there are names, and authored_by decides each in Python,
        # since its key is normalise_claim's.
        wanted = normalised_names(names)
        own = f"person:{person_id}"
        where = "author_person_id = %s OR scope = %s"
        if wanted:
            where += " OR author_person_id IS NULL"
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT *, core_json -> 'author' AS author_obj FROM items "
                f"WHERE {where} ORDER BY id",
                (person_id, own),
            ).fetchall()
            return [
                self._load(r, None)
                for r in rows
                if r["scope"] == own
                or authored_by(Author.model_validate(r["author_obj"]), person_id, wanted)
            ]

    def merged_sources_of_person(
        self, person_id: str, *, names: Collection[str] = ()
    ) -> list[tuple[str, MergedSource]]:
        wanted = normalised_names(names)
        where = "author_json ->> 'person_id' = %s"
        if wanted:
            where += " OR author_json ->> 'person_id' IS NULL"
        with self._tx(write=False):
            rows = self._conn.execute(
                f"SELECT * FROM merged_sources WHERE {where} ORDER BY seq", (person_id,)
            ).fetchall()
        found: list[tuple[str, MergedSource]] = []
        for r in rows:
            entry = self._merged_source(r)
            if authored_by(entry.author, person_id, wanted):
                found.append((r["target_id"], entry))
        return found

    def corroborations_of_person(self, person_id: str) -> list[tuple[str, str]]:
        with self._tx(write=False):
            rows = self._conn.execute(
                "SELECT target_id, entry_id FROM corroborations WHERE person_id = %s ORDER BY seq",
                (person_id,),
            ).fetchall()
        return [(r["target_id"], r["entry_id"]) for r in rows]

    def votes_of(
        self, principal_ids: Collection[str], *, person_id: str | None = None
    ) -> list[Vote]:
        ids = sorted(set(principal_ids))
        clauses: list[str] = []
        params: list[Any] = []
        if ids:
            clauses.append("principal_id = ANY(%s::text[])")
            params.append(ids)
        if person_id is not None:
            clauses.append("record_json -> 'principal' ->> 'person_id' = %s")
            params.append(person_id)
        if not clauses:
            return []
        with self._tx(write=False):
            rows = self._conn.execute(
                f"SELECT record_json FROM votes WHERE {' OR '.join(clauses)}", params
            ).fetchall()
        return sorted(
            (Vote.model_validate(r["record_json"]) for r in rows),
            key=lambda v: (v.item_id, v.principal.id),
        )

    def delete_vote(self, item_id: str, principal_id: str, *, actor: str) -> bool:
        with self._tx(write=True):
            cursor = self._conn.execute(
                "DELETE FROM votes WHERE item_id = %s AND principal_id = %s",
                (item_id, principal_id),
            )
            removed = cursor.rowcount > 0
            if removed:
                self._audit_write(actor, "delete_vote", item_id)
        return removed

    def delete_notices_to(self, recipient: str, *, actor: str) -> int:
        with self._tx(write=True):
            cursor = self._conn.execute("DELETE FROM notices WHERE recipient = %s", (recipient,))
            if cursor.rowcount > 0:
                self._audit_write(actor, "delete_notices_to", None, recipient)
        return cursor.rowcount

    def delete_person(self, person_id: str, *, actor: str) -> bool:
        with self._tx(write=True):
            cursor = self._conn.execute("DELETE FROM persons WHERE person_id = %s", (person_id,))
            removed = cursor.rowcount > 0
            if removed:
                self._conn.execute(
                    "INSERT INTO erased_persons(person_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (person_id,),
                )
                self._audit_write(actor, "delete_person", None, person_id)
        return removed

    def is_erased(self, person_id: str) -> bool:
        with self._tx(write=False):
            row = self._conn.execute(
                "SELECT 1 FROM erased_persons WHERE person_id = %s", (person_id,)
            ).fetchone()
        return row is not None

    def erased_person_ids(self) -> list[str]:
        with self._tx(write=False):
            rows = self._conn.execute("SELECT person_id FROM erased_persons").fetchall()
        return sorted(str(r["person_id"]) for r in rows)

    def mark_erased(self, person_ids: Collection[str], *, actor: str) -> int:
        ids = erasable_ids(person_ids)
        added = 0
        with self._tx(write=True):
            for person_id in ids:
                if self.is_erased(person_id) or self.get_person(person_id) is not None:
                    continue
                self._conn.execute(
                    "INSERT INTO erased_persons(person_id) VALUES (%s)", (person_id,)
                )
                self._audit_write(actor, "mark_erased", None, person_id)
                added += 1
        return added

    def delete_key(self, key_id: str, *, actor: str) -> bool:
        with self._tx(write=True):
            cursor = self._conn.execute("DELETE FROM keys WHERE key_id = %s", (key_id,))
            removed = cursor.rowcount > 0
            if removed:
                self._audit_write(actor, "delete_key", None, key_id)
        return removed


if TYPE_CHECKING:
    _conforms: type[Store] = PgStore
