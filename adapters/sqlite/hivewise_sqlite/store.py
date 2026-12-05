"""SQLite implementation of the Hivewise Store: FTS5 keywords, sqlite-vec vectors, RRF fusion.

Transactions: each public mutating method runs in exactly one `with self._tx():` block, which
issues BEGIN IMMEDIATE, commits on a clean exit and rolls back on any exception. BEGIN
IMMEDIATE takes the database's write lock before the block's first read, so a mutator's
existence checks (`_fetch`, `_require`, `_candidate`, insert's deciding outcome pass) run
inside the block and no other connection can write between the check and the write. Another
process waits on the connection's busy_timeout instead of racing; if the wait runs out, the
BEGIN fails and `_tx()` raises StoreError naming only the exception type. Every write goes
through a helper (`_write`, `_delete_rows`, `_audit_row`, `_put_tombstone_row`, and for the
team records `_write_key`, `_write_token`, `_write_dispute`, `_write_notice`) or a statement
inside the mutator's own `_tx()`, and none of them commits on its own.

Batches: `batch()` holds one real `_tx()` for its whole block and sets `_in_batch`, and while
it is set `_tx()` yields without BEGIN or COMMIT, so every mutator called inside the block
joins the batch's transaction. A failure inside a nested `_tx()` propagates untouched, and the
batch's own `_tx()` rolls back every write of the batch. `batch()` inside a batch raises
StoreError.

The connection keeps sqlite3's legacy transaction control (isolation_level DEFERRED), under
which the module opens a transaction implicitly only before an INSERT, UPDATE, DELETE or
REPLACE that runs while none is open. Inside `_tx()` one is always open, so the module adds
no BEGIN of its own, and `commit()` and `rollback()` end the transaction `_tx()` began.
Outside a batch `_tx()` blocks do not nest, and a write outside one would leave an implicit
transaction open, so the next `_tx()`'s BEGIN fails (sqlite3's "cannot start a transaction
within a transaction", chained under the StoreError) rather than let the write go unnoticed.

The embedder never runs while the write lock is held on the common path. `put_candidate`,
`edit_candidate` and `restore` embed before `_tx()`, since the vector depends only on the
arguments.
`insert` plans its batch once outside `_tx()` to embed the claims it would create, then
plans again inside to decide; only an item created by the second pass and not the first
(another writer removed its row in between) is embedded under the lock. A promoted row is
never re-embedded: its canonical bytes equal the stored ones, so its vector still fits.
The one exception is a batch, which holds the lock for its whole block: `insert`'s planning
pass then runs inside it, so a claim it creates is embedded under the lock. Ingest's batches
embed nothing else; its shortlist (`neighbours`) and classify calls run outside any batch.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import sqlite_vec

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
    normalise_claim,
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
from hivewise_sqlite.connection import apply_migrations, ensure_meta, open_connection
from hivewise_sqlite.rows import dt_to_s, item_to_params, row_to_item, s_to_dt

# Ids per IN list: with the query vector's parameter this stays under the 999-variable limit
# of older SQLite builds.
_IN_CHUNK = 900

_INSERT_ITEM = """
INSERT INTO items (id, core_json, canonical, content_hash, signature, signer_key_id, status, kind,
  scope, project, claim, topics_json, author_person_id, valid_from, valid_to, trust, flags_json,
  ingested_at, question_state_json)
VALUES (:id, :core_json, :canonical, :content_hash, :signature, :signer_key_id, :status, :kind,
  :scope, :project, :claim, :topics_json, :author_person_id, :valid_from, :valid_to, :trust,
  :flags_json, :ingested_at, :question_state_json)
ON CONFLICT(id) DO UPDATE SET
  core_json = excluded.core_json, canonical = excluded.canonical,
  content_hash = excluded.content_hash, signature = excluded.signature,
  signer_key_id = excluded.signer_key_id, status = excluded.status, kind = excluded.kind,
  scope = excluded.scope, project = excluded.project, claim = excluded.claim,
  topics_json = excluded.topics_json, author_person_id = excluded.author_person_id,
  valid_from = excluded.valid_from, valid_to = excluded.valid_to, trust = excluded.trust,
  flags_json = excluded.flags_json, ingested_at = excluded.ingested_at,
  question_state_json = excluded.question_state_json
"""


# The notices naming one item, for notices_for and delete_notices_for alike. item_id is not a
# column; a co-contributor notice's is JSON null and never matches.
_NOTICE_NAMES_ITEM = "json_extract(record_json, '$.item_id') = ?"

# Every table restore needs empty: all but meta, keys and audit (what `kb init` leaves), and
# the derived indexes, which follow items.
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


def _marks(count: int) -> str:
    return ",".join("?" * count)


def _in_notice_order(rows: Iterable[sqlite3.Row]) -> list[Notice]:
    """The rows' notices by created_at, then id: the order every notice listing returns."""
    return sorted(
        (Notice.model_validate_json(r["record_json"]) for r in rows),
        key=lambda n: (n.created_at, n.id),
    )


@dataclass
class _InsertPlan:
    """What one pass of insert decided for its batch, before anything is written."""

    results: list[InsertResult] = field(default_factory=list)
    created: dict[str, Item] = field(default_factory=dict)
    promoted: list[Item] = field(default_factory=list)
    actions: list[tuple[str, str]] = field(default_factory=list)


class SqliteStore(ActingFor):
    def __init__(self, path: str | Path, embedder: Embedder, *, clock: Clock | None = None) -> None:
        self._conn = open_connection(path)
        apply_migrations(self._conn)
        self._meta = ensure_meta(self._conn, embedder)
        self._embedder = embedder
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self._in_batch = False
        # The person an acting_for block acts for (see ActingFor).
        self._on_behalf_of = None

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def batch(self) -> Iterator[None]:
        """One transaction for every mutating call inside the block; see the module docstring."""
        if self._in_batch:
            raise StoreError("batches do not nest")
        with self._tx():
            self._in_batch = True
            try:
                yield
            finally:
                self._in_batch = False

    # --- helpers -------------------------------------------------------------------

    def _now(self) -> datetime:
        return self._clock()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """One write transaction: BEGIN IMMEDIATE, commit on exit, roll back on any error.

        Inside a batch it joins the batch's transaction: no BEGIN, no COMMIT, and an error
        propagates for the batch to roll back.
        """
        if self._in_batch:
            yield
            return
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            # Chiefly a lock wait that outlasted busy_timeout. Callers handle StoreError, not
            # the driver's exception, and the message carries no SQL.
            raise StoreError(f"knowledge base is busy: {type(exc).__name__}") from exc
        try:
            yield
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()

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
        """Write one audit row. Never commits."""
        self._conn.execute(
            "INSERT INTO audit(time, actor, on_behalf_of, action, item_id, related_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                dt_to_s(event.time),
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
        """Audit an action inside the caller's transaction. Never commits."""
        self._audit_row(self._audit_event(actor, action, item_id, related_id))

    def _fetch(self, item_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._conn.execute(
            "SELECT * FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        return row

    def _require(self, item_id: str) -> sqlite3.Row:
        row = self._fetch(item_id)
        if row is None:
            raise NotFound(item_id)
        return row

    def _links(self, item_id: str, reader: Reader | None) -> list[Link]:
        """Outgoing links whose other end exists and, given a reader, is readable by it."""
        rows = self._conn.execute(
            "SELECT l.type, l.to_id, i.scope FROM links l JOIN items i ON i.id = l.to_id "
            "WHERE l.from_id = ? ORDER BY l.rowid",
            (item_id,),
        )
        return [
            Link(type=LinkType(r["type"]), to_id=r["to_id"])
            for r in rows
            if reader is None or reader.can_read(str(r["scope"]))
        ]

    @staticmethod
    def _merged_source(row: sqlite3.Row) -> MergedSource:
        return MergedSource(
            entry_id=row["entry_id"],
            item_id=row["item_id"],
            author=Author.model_validate_json(row["author_json"]),
            content_hash=row["content_hash"],
            signer_key_id=row["signer_key_id"],
            ingested_at=datetime.fromisoformat(row["ingested_at"]),
            source=Source.model_validate_json(row["source_json"]),
        )

    def _merged(self, item_id: str) -> list[MergedSource]:
        rows = self._conn.execute(
            "SELECT * FROM merged_sources WHERE target_id = ? ORDER BY rowid", (item_id,)
        )
        return [self._merged_source(r) for r in rows]

    def _corroborations(self, item_id: str) -> list[Corroboration]:
        rows = self._conn.execute(
            "SELECT * FROM corroborations WHERE target_id = ? ORDER BY rowid", (item_id,)
        )
        return [
            Corroboration(
                entry_id=r["entry_id"],
                person_id=r["person_id"],
                signer_key_id=r["signer_key_id"],
                ingested_at=datetime.fromisoformat(r["ingested_at"]),
            )
            for r in rows
        ]

    def _scope_of(self, item_id: str) -> str | None:
        row = self._conn.execute("SELECT scope FROM items WHERE id = ?", (item_id,)).fetchone()
        return None if row is None else str(row["scope"])

    def _load(self, row: sqlite3.Row, reader: Reader | None) -> Item:
        item_id = row["id"]
        return row_to_item(
            row, self._links(item_id, reader), self._merged(item_id), self._corroborations(item_id)
        )

    def _vectors(self, texts: Sequence[str]) -> list[bytes]:
        if not texts:
            return []
        return [bytes(sqlite_vec.serialize_float32(v)) for v in self._embedder.embed(list(texts))]

    def _write(self, item: Item, vector: bytes | None = None) -> None:
        """Upsert the item row. Never commits; links live in their own table.

        Pass the claim's vector whenever the claim or topics are new or changed, and the FTS
        and vector entries are replaced too. A managed-field update passes none and leaves
        both indexes alone, so it never calls the embedder.
        """
        self._conn.execute(_INSERT_ITEM, item_to_params(item))
        if vector is None:
            return
        # Indexed text goes through the same normalise_claim as query text, so characters NFKC
        # or casefold rewrite (a ligature, "ß") match on both sides.
        self._conn.execute("DELETE FROM items_fts WHERE id = ?", (item.core.id,))
        self._conn.execute(
            "INSERT INTO items_fts(id, claim, topics) VALUES (?, ?, ?)",
            (
                item.core.id,
                normalise_claim(item.core.claim),
                " ".join(normalise_claim(t) for t in item.core.topics),
            ),
        )
        self._conn.execute("DELETE FROM items_vec WHERE id = ?", (item.core.id,))
        self._conn.execute(
            "INSERT INTO items_vec(id, embedding) VALUES (?, ?)", (item.core.id, vector)
        )

    def _delete_rows(self, item_id: str) -> None:
        """Remove the item, its index entries, outgoing links, merge entries and votes.

        Never commits.
        """
        for table in ("items_fts", "items_vec", "items"):
            self._conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,))
        self._conn.execute("DELETE FROM links WHERE from_id = ?", (item_id,))
        self._conn.execute("DELETE FROM merged_sources WHERE target_id = ?", (item_id,))
        self._conn.execute("DELETE FROM corroborations WHERE target_id = ?", (item_id,))
        self._conn.execute("DELETE FROM votes WHERE item_id = ?", (item_id,))

    # --- candidates ----------------------------------------------------------------

    def put_candidate(self, item: Item) -> None:
        if item.status != Status.CANDIDATE or item.core.approval is not None:
            raise CandidateError("put_candidate takes an unapproved item with status candidate")
        refuse_managed_collections(item, "put_candidate")
        [vector] = self._vectors([item.core.claim])
        with self._tx():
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
        with self._tx():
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
        branches: list[str] = []
        params: list[Any] = [Status.CANDIDATE.value]
        if reviewer is not None:
            branches.append("author_person_id = ?")
            params.append(reviewer)
        scopes = None if reader is None or reader.scopes is None else sorted(reader.scopes)
        # A restricted reader with no scopes reads nothing by harvester id.
        if harvester_ids and scopes != []:
            marks = _marks(len(harvester_ids))
            branch = f"json_extract(core_json, '$.author.harvester_id') IN ({marks})"
            params.extend(harvester_ids)
            if scopes is not None:
                branch += f" AND scope IN ({_marks(len(scopes))})"
                params.extend(scopes)
            branches.append(f"({branch})")
        if not branches:
            return []
        rows = self._conn.execute(
            f"SELECT * FROM items WHERE status = ? AND ({' OR '.join(branches)}) ORDER BY id",
            params,
        ).fetchall()
        # A row the reviewer branch lists keeps every link, as before. One reached only by
        # harvester id is loaded for the reader, so it names no link end the reader cannot read.
        listed: list[Item] = []
        for r in rows:
            by_reviewer = reviewer is not None and r["author_person_id"] == reviewer
            listed.append(self._load(r, None if by_reviewer else reader))
        return listed

    def list_expired(
        self, harvester_ids: Sequence[str], *, reader: Reader | None = None
    ) -> list[Item]:
        scopes = None if reader is None or reader.scopes is None else sorted(reader.scopes)
        # A restricted reader with no scopes reads nothing.
        if not harvester_ids or scopes == []:
            return []
        where = (
            "status = ? AND json_extract(core_json, '$.author.harvester_id') "
            f"IN ({_marks(len(harvester_ids))})"
        )
        params: list[Any] = [Status.EXPIRED.value, *harvester_ids]
        if scopes is not None:
            where += f" AND scope IN ({_marks(len(scopes))})"
            params.extend(scopes)
        rows = self._conn.execute(
            f"SELECT * FROM items WHERE {where} ORDER BY id", params
        ).fetchall()
        return [self._load(r, reader) for r in rows]

    def discard_candidate(self, item_id: str, *, actor: str) -> None:
        with self._tx():
            self._candidate(item_id)
            self._delete_rows(item_id)
            self._audit_write(actor, "discard_candidate", item_id)

    def approve(self, item_id: str, approver: str) -> Item:
        with self._tx():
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
        # A planning pass outside the write lock embeds the claims it would create, so the
        # embedder (an HTTP call for a real model) never runs while the lock is held. The pass
        # inside _tx() decides. It embeds only an item it creates and the first pass did not,
        # which happens when another writer removes a row in between.
        vectors = self._vectors_by_id(self._plan_insert(items, now).created)
        with self._tx():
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
                # unchanged and the stored FTS and vector entries stay as they are.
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

    def _vectors_by_id(self, items: dict[str, Item]) -> dict[str, bytes]:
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
        with self._tx():
            self._require(from_id)
            self._require(to_id)
            if from_id == to_id:
                raise StoreError("an item cannot link to itself")
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO links(from_id, type, to_id) VALUES (?, ?, ?)",
                (from_id, type.value, to_id),
            )
            if cursor.rowcount:
                self._audit_write(actor, f"link:{type}", from_id, related_id=to_id)

    def unlink(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        with self._tx():
            self._require(from_id)
            cursor = self._conn.execute(
                "DELETE FROM links WHERE from_id = ? AND type = ? AND to_id = ?",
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
        with self._tx():
            item = self._load(self._require(item_id), None)
            changed = item.replace(**update)
            self._write(changed)
            self._audit_write(actor, audit_action, item_id)
        return changed

    def update_question(self, item_id: str, state: QuestionState, *, actor: str) -> Item:
        with self._tx():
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
        row = self._fetch(item_id)
        if row is None or not reader.can_read(str(row["scope"])):
            return None
        return self._load(row, reader)

    def list_items(
        self, reader: Reader, *, statuses: Collection[Status], scopes: Collection[str] | None = None
    ) -> list[Item]:
        refuse_review_queue(reader, statuses)
        wanted = sorted({Status(s).value for s in statuses})
        allowed: set[str] | None = None if reader.scopes is None else set(reader.scopes)
        if scopes is not None:
            allowed = set(scopes) if allowed is None else allowed & set(scopes)
        if not wanted or allowed == set():
            return []
        where = f"status IN ({_marks(len(wanted))})"
        params: list[Any] = list(wanted)
        if allowed is not None:
            where += f" AND scope IN ({_marks(len(allowed))})"
            params.extend(sorted(allowed))
        rows = self._conn.execute(
            f"SELECT * FROM items WHERE {where} ORDER BY id", params
        ).fetchall()
        return [self._load(r, reader) for r in rows]

    def _filtered(self, query: SearchQuery, reader: Reader) -> list[sqlite3.Row]:
        """Every row the query's filters and the reader's scopes allow, in browse order."""
        statuses = query.statuses
        if statuses is None:
            statuses = set(SERVABLE_STATUSES) | ({Status.SUPERSEDED} if query.as_of else set())
        where: list[str] = [f"status IN ({_marks(len(statuses))})"]
        params: list[Any] = sorted(s.value for s in statuses)
        scopes: set[str] | None = None
        if reader.scopes is not None:
            scopes = set(reader.scopes)
        if query.scopes is not None:
            scopes = set(query.scopes) if scopes is None else scopes & set(query.scopes)
        if scopes is not None:
            if not scopes:
                return []
            where.append(f"scope IN ({_marks(len(scopes))})")
            params.extend(sorted(scopes))
        if query.kinds is not None:
            where.append(f"kind IN ({_marks(len(query.kinds))})")
            params.extend(sorted(k.value for k in query.kinds))
        if query.project is not None:
            where.append("project = ?")
            params.append(query.project)
        if query.topics is not None:
            where.append(
                "EXISTS (SELECT 1 FROM json_each(items.topics_json) "
                f"WHERE value IN ({_marks(len(query.topics))}))"
            )
            params.extend(sorted(query.topics))
        if query.valid_from is not None:
            where.append("valid_from >= ?")
            params.append(dt_to_s(query.valid_from))
        if query.valid_to is not None:
            where.append("valid_from <= ?")
            params.append(dt_to_s(query.valid_to))
        if query.ingested_from is not None:
            where.append("ingested_at IS NOT NULL AND ingested_at >= ?")
            params.append(dt_to_s(query.ingested_from))
        if query.ingested_to is not None:
            where.append("ingested_at IS NOT NULL AND ingested_at <= ?")
            params.append(dt_to_s(query.ingested_to))
        if query.as_of is not None:
            as_of = dt_to_s(query.as_of)
            where.append("valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)")
            params.extend([as_of, as_of])
        sql = (
            f"SELECT id, trust, ingested_at FROM items WHERE {' AND '.join(where)} "
            "ORDER BY ingested_at DESC, id"
        )
        return self._conn.execute(sql, params).fetchall()

    def _keyword_ranking(self, text: str, allowed: dict[str, sqlite3.Row]) -> list[str]:
        tokens = [t.replace('"', "") for t in normalise_claim(text).split()]
        tokens = [t for t in tokens if t]
        if not tokens:
            return []
        match = " OR ".join(f'"{t}"' for t in tokens)
        rows = self._conn.execute(
            "SELECT id FROM items_fts WHERE items_fts MATCH ? ORDER BY bm25(items_fts), id",
            (match,),
        )
        return [r["id"] for r in rows if r["id"] in allowed]

    def _vector_ranking(
        self, vector: Sequence[float], allowed: dict[str, sqlite3.Row]
    ) -> list[str]:
        """Rank only the allowed ids by cosine distance; nothing outside the filter is scored."""
        blob = bytes(sqlite_vec.serialize_float32(list(vector)))
        ids = list(allowed)
        scored: list[tuple[float, str]] = []
        for start in range(0, len(ids), _IN_CHUNK):
            chunk = ids[start : start + _IN_CHUNK]
            rows = self._conn.execute(
                "SELECT id, vec_distance_cosine(embedding, ?) AS d FROM items_vec "
                f"WHERE id IN ({_marks(len(chunk))})",
                (blob, *chunk),
            )
            # Cosine distance is 1 - cosine, so d < 1.0 keeps exactly the positively similar
            # rows. A zero-norm query has no cosine and d is NULL; like a zero cosine, no hit.
            scored.extend((r["d"], r["id"]) for r in rows if r["d"] is not None and r["d"] < 1.0)
        # One sort over every chunk gives the (distance, id) order that ORDER BY d, id gives
        # within a single chunk.
        scored.sort()
        return [item_id for _, item_id in scored]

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
        candidates: list[sqlite3.Row],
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
                        ingested_at=s_to_dt(allowed[item_id]["ingested_at"]),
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
        return self._rank(self._filtered(query, reader), query.text, query.vector, query.k, reader)

    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
        if not scopes:
            return []
        statuses = sorted(s.value for s in LIVE_STATUSES)
        rows = self._conn.execute(
            "SELECT id, trust, ingested_at FROM items WHERE id != ? "
            f"AND status IN ({_marks(len(statuses))}) AND scope IN ({_marks(len(scopes))}) "
            "AND kind <> 'open_question' ORDER BY ingested_at DESC, id",
            [item.core.id, *statuses, *scopes],
        ).fetchall()
        vector = self._embedder.embed([item.core.claim])[0]
        # Ingest-internal and never served, so the reader is unrestricted.
        return self._rank(rows, item.core.claim, vector, k, None)

    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]:
        row = self._require(item_id)
        if not reader.can_read(str(row["scope"])):
            raise NotFound(item_id)
        own_time = s_to_dt(row["ingested_at"]) or datetime.fromisoformat(row["valid_from"])
        entries: list[HistoryEntry] = [
            HistoryEntry(time=own_time, kind=SUPERSEDE_CHAIN[link.type][0], item_id=link.to_id)
            for link in self._links(item_id, reader)
            if link.type in SUPERSEDE_CHAIN
        ]
        for link_type, (_, received) in SUPERSEDE_CHAIN.items():
            holders = self._conn.execute(
                "SELECT i.id, i.ingested_at, i.valid_from, i.scope FROM links l JOIN items i "
                "ON i.id = l.from_id WHERE l.to_id = ? AND l.type = ? ORDER BY i.rowid",
                (item_id, link_type.value),
            )
            for s in holders:
                if reader.can_read(str(s["scope"])):
                    when = s_to_dt(s["ingested_at"]) or datetime.fromisoformat(s["valid_from"])
                    entries.append(HistoryEntry(time=when, kind=received, item_id=s["id"]))
        for event in self.query_audit(item_id=item_id):
            if event.related_id is not None:
                # A link event must not reveal an other end the reader cannot read.
                scope = self._scope_of(event.related_id)
                if scope is None or not reader.can_read(scope):
                    continue
            entries.append(
                HistoryEntry(time=event.time, kind="audit", item_id=item_id, action=event.action)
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
        now = dt_to_s(self._now())
        entry_ids: list[str] = []
        with self._tx():
            self._require(target_id)
            already = self._conn.execute(
                "SELECT 1 FROM merged_sources WHERE target_id = ? AND item_id = ?",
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
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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
                    "ingested_at) VALUES (?, ?, ?, ?, ?)",
                    (entry_id, target_id, corroborator, signer_key_id, now),
                )
                entry_ids.append(entry_id)
            self._audit_write(actor, "merge", target_id)
        return entry_ids

    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None:
        marks = _marks(len(entry_ids))
        with self._tx():
            self._require(target_id)
            if entry_ids:
                self._conn.execute(
                    f"DELETE FROM merged_sources WHERE target_id = ? AND entry_id IN ({marks})",
                    (target_id, *entry_ids),
                )
                self._conn.execute(
                    f"DELETE FROM corroborations WHERE target_id = ? AND entry_id IN ({marks})",
                    (target_id, *entry_ids),
                )
            self._audit_write(actor, "unmerge", target_id)

    # --- erasure -------------------------------------------------------------------

    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport:
        restored: list[str] = []
        with self._tx():
            item = self._load(self._require(item_id), None)
            predecessors = superseded_predecessors(self, item)
            keys = forget_keys(item.core.author, everyone=everyone)
            outgoing = self._conn.execute("DELETE FROM links WHERE from_id = ?", (item_id,))
            incoming = self._conn.execute("DELETE FROM links WHERE to_id = ?", (item_id,))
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
        row = self._conn.execute(
            "SELECT * FROM cursors WHERE connector = ? AND scope = ?", (connector, scope)
        ).fetchone()
        if row is None:
            return None
        return ConnectorState(
            connector=row["connector"],
            scope=row["scope"],
            cursor=row["cursor"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState:
        state = ConnectorState(
            connector=connector, scope=scope, cursor=cursor, updated_at=self._now()
        )
        with self._tx():
            self._conn.execute(
                "INSERT INTO cursors(connector, scope, cursor, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(connector, scope) DO UPDATE SET cursor = excluded.cursor, "
                "updated_at = excluded.updated_at",
                (connector, scope, cursor, dt_to_s(state.updated_at)),
            )
        return state

    def append_audit(self, event: AuditEvent) -> None:
        stamped = self._stamped(event)
        with self._tx():
            self._audit_row(stamped)

    def query_audit(
        self,
        *,
        item_id: str | None = None,
        since: datetime | None = None,
        related_id: str | None = None,
    ) -> list[AuditEvent]:
        where: list[str] = ["1 = 1"]
        params: list[Any] = []
        if item_id is not None:
            where.append("item_id = ?")
            params.append(item_id)
        if since is not None:
            where.append("time >= ?")
            params.append(dt_to_s(since))
        if related_id is not None:
            where.append("related_id = ?")
            params.append(related_id)
        rows = self._conn.execute(
            f"SELECT * FROM audit WHERE {' AND '.join(where)} ORDER BY seq", params
        )
        return [
            AuditEvent(
                time=datetime.fromisoformat(r["time"]),
                actor=r["actor"],
                on_behalf_of=r["on_behalf_of"],
                action=r["action"],
                item_id=r["item_id"],
                related_id=r["related_id"],
            )
            for r in rows
        ]

    def _put_tombstone_row(self, item_id: str, hashed: str, kind: TombstoneKind) -> Tombstone:
        """Upsert one tombstone. Never commits."""
        stone = Tombstone(item_id=item_id, keyed_hash=hashed, kind=kind, time=self._now())
        self._conn.execute(
            "INSERT INTO tombstones(keyed_hash, item_id, kind, time) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(keyed_hash) DO UPDATE SET item_id = excluded.item_id, "
            "kind = excluded.kind, time = excluded.time",
            (hashed, item_id, kind.value, dt_to_s(stone.time)),
        )
        return stone

    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone:
        with self._tx():
            return self._put_tombstone_row(item_id, keyed_hash, kind)

    @staticmethod
    def _tombstone(row: sqlite3.Row) -> Tombstone:
        return Tombstone(
            item_id=row["item_id"],
            keyed_hash=row["keyed_hash"],
            kind=TombstoneKind(row["kind"]),
            time=datetime.fromisoformat(row["time"]),
        )

    def has_tombstone(self, keyed_hash: str) -> Tombstone | None:
        row = self._conn.execute(
            "SELECT * FROM tombstones WHERE keyed_hash = ?", (keyed_hash,)
        ).fetchone()
        return None if row is None else self._tombstone(row)

    def tombstones_since(self, since: datetime) -> list[Tombstone]:
        rows = self._conn.execute(
            "SELECT * FROM tombstones WHERE time >= ? ORDER BY time, keyed_hash",
            (dt_to_s(since),),
        )
        return [self._tombstone(r) for r in rows]

    def _secret(self) -> str:
        """The KB secret, read from the file each time it is used, so a store opened before a
        restore keys every tombstone under the restored secret."""
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'secret'").fetchone()
        if row is None:
            raise StoreError("the knowledge base holds no secret")
        return str(row["value"])

    def get_meta(self) -> KBMeta:
        return self._meta.replace(secret=self._secret())

    def _holds_records(self) -> bool:
        """Whether the file holds anything but key records and audit rows."""
        row = self._conn.execute(_HOLDS_RECORDS).fetchone()
        return bool(row["held"])

    def restore(self, snapshot: StoreSnapshot, *, actor: str, secret: str | None = None) -> None:
        # A fail-fast check before the embedding; the one that counts is the first statement
        # of the write transaction.
        if self._in_batch or self._holds_records():
            raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
        restore_checks(snapshot, secret)
        vectors = self._vectors([item.core.claim for item in snapshot.items])
        merged, corroborations = merged_in_order(snapshot)
        with self._tx():
            # After BEGIN IMMEDIATE, so no write another connection commits slips past it.
            if self._holds_records():
                raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
            # Tombstones before any item, each with its exported time, not
            # _put_tombstone_row's clock.
            self._conn.executemany(
                "INSERT INTO tombstones(keyed_hash, item_id, kind, time) VALUES (?, ?, ?, ?)",
                [
                    (t.keyed_hash, t.item_id, t.kind.value, dt_to_s(t.time))
                    for t in snapshot.tombstones
                ],
            )
            # The item writer writes each row's FTS and vector entries too.
            for item, vector in zip(snapshot.items, vectors, strict=True):
                self._write(item, vector)
            self._conn.executemany(
                "INSERT OR IGNORE INTO links(from_id, type, to_id) VALUES (?, ?, ?)",
                [
                    (item.core.id, link.type.value, link.to_id)
                    for item in snapshot.items
                    for link in item.links
                ],
            )
            # In merged_in_order, so each table's rowids follow it.
            self._conn.executemany(
                "INSERT INTO merged_sources(entry_id, target_id, item_id, author_json, "
                "content_hash, signer_key_id, ingested_at, source_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        entry.entry_id,
                        target_id,
                        entry.item_id,
                        entry.author.model_dump_json(),
                        entry.content_hash,
                        entry.signer_key_id,
                        dt_to_s(entry.ingested_at),
                        entry.source.model_dump_json(),
                    )
                    for target_id, entry in merged
                ],
            )
            self._conn.executemany(
                "INSERT INTO corroborations(entry_id, target_id, person_id, signer_key_id, "
                "ingested_at) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        entry.entry_id,
                        target_id,
                        entry.person_id,
                        entry.signer_key_id,
                        dt_to_s(entry.ingested_at),
                    )
                    for target_id, entry in corroborations
                ],
            )
            self._conn.executemany(
                "INSERT INTO votes(item_id, principal_id, record_json) VALUES (?, ?, ?)",
                [(v.item_id, v.principal.id, v.model_dump_json()) for v in snapshot.votes],
            )
            self._conn.executemany(
                "INSERT INTO cursors(connector, scope, cursor, updated_at) VALUES (?, ?, ?, ?)",
                [(c.connector, c.scope, c.cursor, dt_to_s(c.updated_at)) for c in snapshot.cursors],
            )
            self._conn.executemany(
                "INSERT INTO persons(person_id, record_json) VALUES (?, ?)",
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
            self._conn.executemany(
                "INSERT INTO source_states(name, record_json) VALUES (?, ?)",
                [(s.name, s.model_dump_json()) for s in snapshot.source_states],
            )
            self._conn.executemany(
                "INSERT INTO outbox(id, state, created_at, sent_at, record_json) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        m.id,
                        m.state.value,
                        dt_to_s(m.created_at),
                        dt_to_s(m.sent_at),
                        m.model_dump_json(),
                    )
                    for m in snapshot.messages
                ],
            )
            self._conn.executemany(
                "INSERT INTO needs_review(id, source, scope, created_at, record_json) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (c.id, c.source, c.scope, dt_to_s(c.created_at), c.model_dump_json())
                    for c in snapshot.needs_review
                ],
            )
            # As given, after the rows the store holds: not through _stamped.
            for event in snapshot.audit:
                self._audit_row(event)
            # Last, so no erased-person guard runs on the records the erasure kept.
            self._conn.executemany(
                "INSERT INTO erased_persons(person_id) VALUES (?)",
                [(person_id,) for person_id in snapshot.erased],
            )
            # No attribute holds the secret, so a rollback leaves the old one.
            if secret is not None:
                self._conn.execute("UPDATE meta SET value = ? WHERE key = 'secret'", (secret,))
            # The clock is read once, here, after every other record is written.
            self._audit_write(actor, "restore", None)

    def _entry_order(self, table: str) -> list[str]:
        """The table's entry ids by rowid: the order merge appended them across every target,
        as merged_entries_by_key reads it."""
        rows = self._conn.execute(f"SELECT entry_id FROM {table} ORDER BY rowid")
        return [str(r["entry_id"]) for r in rows]

    def snapshot(self) -> StoreSnapshot:
        # One BEGIN IMMEDIATE transaction: it holds the write lock, so no write commits between
        # its reads, and it writes nothing.
        with self._tx():
            items = [
                self._load(r, None)
                for r in self._conn.execute("SELECT * FROM items ORDER BY id").fetchall()
            ]
            merged_order = self._entry_order("merged_sources")
            corroboration_order = self._entry_order("corroborations")
            votes = sorted(
                (
                    Vote.model_validate_json(r["record_json"])
                    for r in self._conn.execute("SELECT record_json FROM votes")
                ),
                key=lambda v: (v.item_id, v.principal.id),
            )
            audit = self.query_audit()
            tombstones = sorted(
                (self._tombstone(r) for r in self._conn.execute("SELECT * FROM tombstones")),
                key=lambda t: (t.time, t.keyed_hash),
            )
            cursors = sorted(
                (
                    ConnectorState(
                        connector=r["connector"],
                        scope=r["scope"],
                        cursor=r["cursor"],
                        updated_at=datetime.fromisoformat(r["updated_at"]),
                    )
                    for r in self._conn.execute("SELECT * FROM cursors")
                ),
                key=lambda c: (c.connector, c.scope),
            )
            persons = self.list_persons()
            keys = sorted(
                (
                    KeyRecord.model_validate_json(r["record_json"])
                    for r in self._conn.execute("SELECT record_json FROM keys")
                ),
                key=lambda k: k.key_id,
            )
            tokens = sorted(
                (
                    TokenRecord.model_validate_json(r["record_json"])
                    for r in self._conn.execute("SELECT record_json FROM tokens")
                ),
                key=lambda t: t.token_id,
            )
            disputes = self.list_disputes(open_only=False)
            notices = _in_notice_order(self._conn.execute("SELECT record_json FROM notices"))
            source_states = self.list_source_states()
            messages = self.list_messages()
            needs_review = in_chunk_order(
                NeedsReviewChunk.model_validate_json(r["record_json"])
                for r in self._conn.execute("SELECT record_json FROM needs_review")
            )
            erased = self.erased_person_ids()
        return StoreSnapshot(
            items=items,
            merged_order=merged_order,
            corroboration_order=corroboration_order,
            votes=votes,
            audit=audit,
            tombstones=tombstones,
            cursors=cursors,
            persons=persons,
            keys=keys,
            tokens=tokens,
            disputes=disputes,
            notices=notices,
            source_states=source_states,
            messages=messages,
            needs_review=needs_review,
            erased=erased,
        )

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(vector_search=True, row_level_security=False, history_rewrite=False)

    def counts_by_status(self, reader: Reader | None = None) -> dict[str, int]:
        where = ""
        params: list[str] = []
        if reader is not None:
            where = "WHERE status NOT IN ('candidate', 'expired') "
            if reader.scopes is not None:
                if not reader.scopes:
                    return {}
                scopes = sorted(reader.scopes)
                where += f"AND scope IN ({_marks(len(scopes))}) "
                params.extend(scopes)
        rows = self._conn.execute(
            f"SELECT status, count(*) AS n FROM items {where}GROUP BY status ORDER BY status",
            params,
        )
        return {str(r["status"]): int(r["n"]) for r in rows}

    def find_by_content_hash(self, content_hash: str, scope: str) -> list[Item]:
        """Live items in `scope` whose content_hash matches, ascending id."""
        live = sorted(s.value for s in LIVE_STATUSES)
        rows = self._conn.execute(
            "SELECT * FROM items WHERE content_hash = ? AND scope = ? "
            f"AND status IN ({_marks(len(live))}) ORDER BY id",
            (content_hash, scope, *live),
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
        where = f"kind = ? AND status IN ({_marks(len(wanted))})"
        params: list[Any] = [Kind.OPEN_QUESTION.value, *wanted]
        if scopes is not None:
            in_scopes = sorted(set(scopes))
            where += f" AND scope IN ({_marks(len(in_scopes))})"
            params.extend(in_scopes)
        rows = self._conn.execute(f"SELECT * FROM items WHERE {where} ORDER BY id", params)
        return [self._load(r, None) for r in rows.fetchall()]

    # --- persons and keys ------------------------------------------------------------------

    def put_person(self, person: Person, *, actor: str, recreate: bool = False) -> None:
        problem = person_id_problem(person.person_id)
        if problem is not None:
            raise StoreError(problem)
        with self._tx():
            if self.is_erased(person.person_id):
                if not recreate:
                    raise ErasedPerson("the write names an erased person")
                self._conn.execute(
                    "DELETE FROM erased_persons WHERE person_id = ?", (person.person_id,)
                )
            self._conn.execute(
                "INSERT INTO persons(person_id, record_json) VALUES (?, ?) "
                "ON CONFLICT(person_id) DO UPDATE SET record_json = excluded.record_json",
                (person.person_id, person.model_dump_json()),
            )
            self._audit_write(actor, "put_person", None)

    def get_person(self, person_id: str) -> Person | None:
        row = self._conn.execute(
            "SELECT record_json FROM persons WHERE person_id = ?", (person_id,)
        ).fetchone()
        return None if row is None else Person.model_validate_json(row["record_json"])

    def list_persons(self) -> list[Person]:
        rows = self._conn.execute("SELECT record_json FROM persons ORDER BY person_id")
        return [Person.model_validate_json(r["record_json"]) for r in rows]

    def _write_key(self, key: KeyRecord) -> None:
        """Upsert one key record. Never commits."""
        self._conn.execute(
            "INSERT INTO keys(key_id, person_id, revoked_at, record_json) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key_id) DO UPDATE SET person_id = excluded.person_id, "
            "revoked_at = excluded.revoked_at, record_json = excluded.record_json",
            (key.key_id, key.person_id, dt_to_s(key.revoked_at), key.model_dump_json()),
        )

    def put_key(self, key: KeyRecord, *, actor: str) -> None:
        with self._tx():
            stored = self.get_key(key.key_id)
            refuse_erased(self, persons_named(key), persons_named(stored))
            self._write_key(upserted_key(stored, key))
            self._audit_write(actor, "put_key", None, related_id=key.key_id)

    def get_key(self, key_id: str) -> KeyRecord | None:
        row = self._conn.execute(
            "SELECT record_json FROM keys WHERE key_id = ?", (key_id,)
        ).fetchone()
        return None if row is None else KeyRecord.model_validate_json(row["record_json"])

    def list_keys(self, person_id: str) -> list[KeyRecord]:
        rows = self._conn.execute("SELECT record_json FROM keys WHERE person_id = ?", (person_id,))
        return sorted(
            (KeyRecord.model_validate_json(r["record_json"]) for r in rows),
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
        with self._tx():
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
        """Upsert one token record. Never commits."""
        self._conn.execute(
            "INSERT INTO tokens(token_id, person_id, owner, revoked_at, record_json) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(token_id) DO UPDATE SET person_id = excluded.person_id, "
            "owner = excluded.owner, revoked_at = excluded.revoked_at, "
            "record_json = excluded.record_json",
            (
                token.token_id,
                token.person_id,
                token.owner,
                dt_to_s(token.revoked_at),
                token.model_dump_json(),
            ),
        )

    def put_token(self, token: TokenRecord, *, actor: str) -> None:
        with self._tx():
            stored = self.get_token(token.token_id)
            refuse_erased(self, persons_named(token), persons_named(stored))
            self._write_token(upserted_token(stored, token))
            self._audit_write(actor, "put_token", None, related_id=token.token_id)

    def get_token(self, token_id: str) -> TokenRecord | None:
        row = self._conn.execute(
            "SELECT record_json FROM tokens WHERE token_id = ?", (token_id,)
        ).fetchone()
        return None if row is None else TokenRecord.model_validate_json(row["record_json"])

    def list_tokens(self, person_id: str) -> list[TokenRecord]:
        rows = self._conn.execute(
            "SELECT record_json FROM tokens WHERE owner = ? OR person_id = ?",
            (person_id, person_id),
        )
        return sorted(
            (TokenRecord.model_validate_json(r["record_json"]) for r in rows),
            key=lambda t: (t.issued_at, t.token_id),
        )

    def revoke_token(self, token_id: str, *, revoked_at: datetime, actor: str) -> TokenRecord:
        with self._tx():
            stored = self.get_token(token_id)
            if stored is None:
                raise NotFound(token_id)
            revoked = revoked_token(stored, revoked_at=revoked_at)
            self._write_token(revoked)
            self._audit_write(actor, "revoke_token", None, related_id=token_id)
        return revoked

    # --- disputes ------------------------------------------------------------------------

    def _write_dispute(self, dispute: Dispute) -> None:
        """Upsert one dispute and replace its item index. Never commits."""
        self._conn.execute(
            "INSERT INTO disputes(id, scope, closed_at, record_json) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET scope = excluded.scope, "
            "closed_at = excluded.closed_at, record_json = excluded.record_json",
            (dispute.id, dispute.scope, dt_to_s(dispute.closed_at), dispute.model_dump_json()),
        )
        self._conn.execute("DELETE FROM dispute_items WHERE dispute_id = ?", (dispute.id,))
        self._conn.executemany(
            "INSERT OR IGNORE INTO dispute_items(dispute_id, item_id) VALUES (?, ?)",
            [(dispute.id, item_id) for item_id in dispute.item_ids],
        )

    def _require_dispute(self, dispute_id: str) -> Dispute:
        dispute = self.get_dispute(dispute_id)
        if dispute is None:
            raise NotFound(dispute_id)
        return dispute

    def open_dispute(self, dispute: Dispute, *, actor: str) -> None:
        with self._tx():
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
        with self._tx():
            stored = self._require_dispute(dispute_id)
            refuse_erased(self, [None if owner == "clear" else owner], persons_named(stored))
            updated = updated_dispute(stored, item_ids=item_ids, owner=owner)
            self._write_dispute(updated)
            self._audit_write(actor, "update_dispute", None)
        return updated

    def close_dispute(
        self, dispute_id: str, *, closed_at: datetime, ruling_id: str | None, actor: str
    ) -> Dispute:
        with self._tx():
            closed = closed_dispute(
                self._require_dispute(dispute_id), closed_at=closed_at, ruling_id=ruling_id
            )
            self._write_dispute(closed)
            self._audit_write(actor, "close_dispute", None)
        return closed

    def get_dispute(self, dispute_id: str) -> Dispute | None:
        row = self._conn.execute(
            "SELECT record_json FROM disputes WHERE id = ?", (dispute_id,)
        ).fetchone()
        return None if row is None else Dispute.model_validate_json(row["record_json"])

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
            where.append(f"d.scope IN ({_marks(len(wanted))})")
            params.extend(wanted)
        if item_id is not None:
            where.append(
                "EXISTS (SELECT 1 FROM dispute_items di "
                "WHERE di.dispute_id = d.id AND di.item_id = ?)"
            )
            params.append(item_id)
        if open_only:
            where.append("d.closed_at IS NULL")
        rows = self._conn.execute(
            f"SELECT d.record_json FROM disputes d WHERE {' AND '.join(where)}", params
        )
        return sorted(
            (Dispute.model_validate_json(r["record_json"]) for r in rows),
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
        with self._tx():
            self._require(item_id)
            refuse_erased(
                self, [principal.person_id], persons_named(self._vote(item_id, principal.id))
            )
            self._conn.execute(
                "INSERT INTO votes(item_id, principal_id, record_json) VALUES (?, ?, ?) "
                "ON CONFLICT(item_id, principal_id) DO UPDATE SET "
                "record_json = excluded.record_json",
                (item_id, principal.id, vote.model_dump_json()),
            )
            self._audit_write(actor, "record_vote", item_id)
        return vote

    def _vote(self, item_id: str, principal_id: str) -> Vote | None:
        row = self._conn.execute(
            "SELECT record_json FROM votes WHERE item_id = ? AND principal_id = ?",
            (item_id, principal_id),
        ).fetchone()
        return None if row is None else Vote.model_validate_json(row["record_json"])

    def clear_votes(self, item_id: str, *, actor: str) -> None:
        with self._tx():
            self._conn.execute("DELETE FROM votes WHERE item_id = ?", (item_id,))
            self._audit_write(actor, "clear_votes", item_id)

    def list_votes(self, item_id: str) -> list[Vote]:
        rows = self._conn.execute("SELECT record_json FROM votes WHERE item_id = ?", (item_id,))
        return sorted(
            (Vote.model_validate_json(r["record_json"]) for r in rows),
            key=lambda v: (v.time, v.principal.id),
        )

    def flagged_votes(self, scopes: Sequence[str] | None) -> list[Vote]:
        if scopes is not None and not scopes:
            return []
        live = sorted(s.value for s in LIVE_STATUSES)
        where = [
            f"i.status IN ({_marks(len(live))})",
            "EXISTS (SELECT 1 FROM json_each(v.record_json, '$.flags') WHERE value = ?)",
        ]
        params: list[Any] = [*live, INJECTION_SUSPECT]
        if scopes is not None:
            where.append(f"i.scope IN ({_marks(len(scopes))})")
            params.extend(scopes)
        rows = self._conn.execute(
            "SELECT v.record_json FROM votes v JOIN items i ON i.id = v.item_id "
            f"WHERE {' AND '.join(where)} ORDER BY v.item_id, v.principal_id",
            params,
        )
        return [Vote.model_validate_json(r["record_json"]) for r in rows]

    # --- notices -------------------------------------------------------------------------

    def _write_notice(self, notice: Notice) -> None:
        """Upsert one notice. Never commits."""
        self._conn.execute(
            "INSERT INTO notices(id, recipient, dismissed_at, record_json) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET recipient = excluded.recipient, "
            "dismissed_at = excluded.dismissed_at, record_json = excluded.record_json",
            (notice.id, notice.recipient, dt_to_s(notice.dismissed_at), notice.model_dump_json()),
        )

    def put_notice(self, notice: Notice, *, actor: str) -> None:
        with self._tx():
            refuse_erased(self, persons_named(notice), persons_named(self.get_notice(notice.id)))
            self._write_notice(notice)
            self._audit_write(actor, "put_notice", notice.item_id)

    def get_notice(self, notice_id: str) -> Notice | None:
        row = self._conn.execute(
            "SELECT record_json FROM notices WHERE id = ?", (notice_id,)
        ).fetchone()
        return None if row is None else Notice.model_validate_json(row["record_json"])

    def list_notices(self, recipient: str, *, include_dismissed: bool = False) -> list[Notice]:
        sql = "SELECT record_json FROM notices WHERE recipient = ?"
        if not include_dismissed:
            sql += " AND dismissed_at IS NULL"
        return _in_notice_order(self._conn.execute(sql, (recipient,)))

    def notices_for(self, item_id: str) -> list[Notice]:
        rows = self._conn.execute(
            f"SELECT record_json FROM notices WHERE {_NOTICE_NAMES_ITEM}", (item_id,)
        )
        return _in_notice_order(rows)

    def dismiss_notice(self, notice_id: str, *, dismissed_at: datetime, actor: str) -> Notice:
        with self._tx():
            stored = self.get_notice(notice_id)
            if stored is None:
                raise NotFound(notice_id)
            dismissed = stored.replace(dismissed_at=dismissed_at)
            self._write_notice(dismissed)
            self._audit_write(actor, "dismiss_notice", stored.item_id)
        return dismissed

    def delete_notices_for(self, item_id: str, *, actor: str) -> int:
        with self._tx():
            cursor = self._conn.execute(
                f"DELETE FROM notices WHERE {_NOTICE_NAMES_ITEM}", (item_id,)
            )
            self._audit_write(actor, "delete_notices_for", item_id)
        return cursor.rowcount

    # --- team sources, the outbox and the needs-review bucket ----------------------------

    def put_source_state(self, state: SourceState, *, actor: str) -> None:
        with self._tx():
            refuse_erased(
                self, persons_named(state), persons_named(self.get_source_state(state.name))
            )
            self._conn.execute(
                "INSERT INTO source_states(name, record_json) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET record_json = excluded.record_json",
                (state.name, state.model_dump_json()),
            )
            self._audit_write(actor, "put_source_state", None)

    def get_source_state(self, name: str) -> SourceState | None:
        row = self._conn.execute(
            "SELECT record_json FROM source_states WHERE name = ?", (name,)
        ).fetchone()
        return None if row is None else SourceState.model_validate_json(row["record_json"])

    def list_source_states(self) -> list[SourceState]:
        rows = self._conn.execute("SELECT record_json FROM source_states ORDER BY name")
        return [SourceState.model_validate_json(r["record_json"]) for r in rows]

    def put_message(self, message: OutboxMessage, *, actor: str) -> None:
        with self._tx():
            refuse_erased(self, persons_named(message), persons_named(self.get_message(message.id)))
            self._conn.execute(
                "INSERT INTO outbox(id, state, created_at, sent_at, record_json) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET state = excluded.state, "
                "created_at = excluded.created_at, sent_at = excluded.sent_at, "
                "record_json = excluded.record_json",
                (
                    message.id,
                    message.state.value,
                    dt_to_s(message.created_at),
                    dt_to_s(message.sent_at),
                    message.model_dump_json(),
                ),
            )
            self._audit_write(actor, "put_message", message.item_id, message.id)

    def get_message(self, message_id: str) -> OutboxMessage | None:
        row = self._conn.execute(
            "SELECT record_json FROM outbox WHERE id = ?", (message_id,)
        ).fetchone()
        return None if row is None else OutboxMessage.model_validate_json(row["record_json"])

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
        # Every filter is a clause of the query, each an equality over a whole value, so a
        # row that no filter keeps is never parsed.
        where: list[str] = []
        params: list[Any] = []
        if states is not None:
            if not states:
                return []
            values = sorted(MessageState(s).value for s in states)
            where.append(f"state IN ({_marks(len(values))})")
            params.extend(values)
        if kind is not None:
            where.append("json_extract(record_json, '$.kind') = ?")
            params.append(MessageKind(kind).value)
        if recipient is not None:
            where.append(
                "EXISTS (SELECT 1 FROM json_each(outbox.record_json, '$.recipients') "
                "WHERE value = ?)"
            )
            params.append(recipient)
        if names_item is not None:
            where.append(
                "(json_extract(record_json, '$.item_id') = ? OR EXISTS (SELECT 1 FROM "
                "json_each(outbox.record_json, '$.included') WHERE value = ?))"
            )
            params.extend([names_item, names_item])
        keyed = {"notice_id": notice_id, "dispute_id": dispute_id, "source": source}
        for key, value in keyed.items():
            if value is not None:
                where.append(f"json_extract(record_json, '$.{key}') = ?")
                params.append(value)
        if sent_since is not None:
            where.append("sent_at >= ?")
            params.append(dt_to_s(sent_since))
        sql = "SELECT record_json FROM outbox"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return in_message_order(
            OutboxMessage.model_validate_json(r["record_json"])
            for r in self._conn.execute(sql, params)
        )

    def count_messages(self) -> dict[MessageState, int]:
        rows = self._conn.execute("SELECT state, count(*) AS n FROM outbox GROUP BY state")
        return {MessageState(r["state"]): r["n"] for r in rows}

    def count_message_errors(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT json_extract(record_json, '$.error') AS error, count(*) AS n FROM outbox "
            "WHERE json_extract(record_json, '$.error') IS NOT NULL GROUP BY error"
        )
        return {r["error"]: r["n"] for r in rows}

    def put_needs_review(self, chunk: NeedsReviewChunk, *, actor: str) -> None:
        with self._tx():
            self._conn.execute(
                "INSERT INTO needs_review(id, source, scope, created_at, record_json) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET source = excluded.source, "
                "scope = excluded.scope, created_at = excluded.created_at, "
                "record_json = excluded.record_json",
                (
                    chunk.id,
                    chunk.source,
                    chunk.scope,
                    dt_to_s(chunk.created_at),
                    chunk.model_dump_json(),
                ),
            )
            self._audit_write(actor, "put_needs_review", None, chunk.id)

    def list_needs_review(
        self, source: str, *, reader: Reader | None = None
    ) -> list[NeedsReviewChunk]:
        scopes = None if reader is None or reader.scopes is None else sorted(reader.scopes)
        # A restricted reader with no scopes reads nothing.
        if scopes == []:
            return []
        sql = "SELECT record_json FROM needs_review WHERE source = ?"
        params: list[Any] = [source]
        if scopes is not None:
            sql += f" AND scope IN ({_marks(len(scopes))})"
            params.extend(scopes)
        rows = self._conn.execute(sql, params)
        return in_chunk_order(NeedsReviewChunk.model_validate_json(r["record_json"]) for r in rows)

    def delete_needs_review(self, chunk_id: str, *, actor: str) -> bool:
        with self._tx():
            cursor = self._conn.execute("DELETE FROM needs_review WHERE id = ?", (chunk_id,))
            removed = cursor.rowcount > 0
            if removed:
                self._audit_write(actor, "delete_needs_review", None, chunk_id)
        return removed

    # --- withdrawal ----------------------------------------------------------------------

    def links_to(self, item_id: str) -> list[tuple[str, LinkType]]:
        rows = self._conn.execute(
            "SELECT from_id, type FROM links WHERE to_id = ? ORDER BY from_id, type", (item_id,)
        )
        return [(r["from_id"], LinkType(r["type"])) for r in rows]

    def delete_item(self, item_id: str, *, actor: str) -> None:
        with self._tx():
            self._require(item_id)
            self._conn.execute("DELETE FROM links WHERE to_id = ?", (item_id,))
            self._delete_rows(item_id)
            self._audit_write(actor, "delete_item", item_id)

    def items_signed_by(self, key_id: str, *, ingested_after: datetime | None = None) -> list[Item]:
        sql = "SELECT * FROM items WHERE signer_key_id = ?"
        params: list[Any] = [key_id]
        if ingested_after is not None:
            sql += " AND ingested_at > ?"
            params.append(dt_to_s(ingested_after))
        rows = self._conn.execute(sql + " ORDER BY id", params).fetchall()
        return [self._load(r, None) for r in rows]

    def live_items_flagged(self, flag: str) -> list[Item]:
        live = sorted(s.value for s in LIVE_STATUSES)
        rows = self._conn.execute(
            f"SELECT * FROM items WHERE status IN ({_marks(len(live))}) "
            "AND EXISTS (SELECT 1 FROM json_each(items.flags_json) WHERE value = ?) ORDER BY id",
            (*live, flag),
        ).fetchall()
        return [self._load(r, None) for r in rows]

    def merged_entries_by_key(
        self, key_id: str, *, ingested_after: datetime | None = None
    ) -> list[tuple[str, str]]:
        where = "signer_key_id = ?"
        params: list[Any] = [key_id]
        if ingested_after is not None:
            where += " AND ingested_at > ?"
            params.append(dt_to_s(ingested_after))
        entries: list[tuple[str, str]] = []
        for table in ("merged_sources", "corroborations"):
            rows = self._conn.execute(
                f"SELECT target_id, entry_id FROM {table} WHERE {where} ORDER BY rowid", params
            )
            entries.extend((r["target_id"], r["entry_id"]) for r in rows)
        return entries

    def merged_entry(self, item_id: str) -> tuple[str, MergedSource] | None:
        row = self._conn.execute(
            "SELECT * FROM merged_sources WHERE item_id = ? ORDER BY rowid LIMIT 1", (item_id,)
        ).fetchone()
        return None if row is None else (row["target_id"], self._merged_source(row))

    # --- erasing a person ----------------------------------------------------------------

    def items_of_person(self, person_id: str, *, names: Collection[str] = ()) -> list[Item]:
        # The linked and own-scope rows are selected in the query; an unlinked row (no
        # author_person_id) only when there are names, and authored_by decides each in Python,
        # since its key is normalise_claim's.
        wanted = normalised_names(names)
        own = f"person:{person_id}"
        where = "author_person_id = ? OR scope = ?"
        if wanted:
            where += " OR author_person_id IS NULL"
        rows = self._conn.execute(
            "SELECT *, json_extract(core_json, '$.author') AS author_obj FROM items "
            f"WHERE {where} ORDER BY id",
            (person_id, own),
        ).fetchall()
        return [
            self._load(r, None)
            for r in rows
            if r["scope"] == own
            or authored_by(Author.model_validate_json(r["author_obj"]), person_id, wanted)
        ]

    def merged_sources_of_person(
        self, person_id: str, *, names: Collection[str] = ()
    ) -> list[tuple[str, MergedSource]]:
        wanted = normalised_names(names)
        where = "json_extract(author_json, '$.person_id') = ?"
        if wanted:
            where += " OR json_extract(author_json, '$.person_id') IS NULL"
        rows = self._conn.execute(
            f"SELECT * FROM merged_sources WHERE {where} ORDER BY rowid", (person_id,)
        )
        found: list[tuple[str, MergedSource]] = []
        for r in rows:
            entry = self._merged_source(r)
            if authored_by(entry.author, person_id, wanted):
                found.append((r["target_id"], entry))
        return found

    def corroborations_of_person(self, person_id: str) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT target_id, entry_id FROM corroborations WHERE person_id = ? ORDER BY rowid",
            (person_id,),
        )
        return [(r["target_id"], r["entry_id"]) for r in rows]

    def votes_of(
        self, principal_ids: Collection[str], *, person_id: str | None = None
    ) -> list[Vote]:
        ids = sorted(set(principal_ids))
        clauses: list[str] = []
        params: list[Any] = []
        if ids:
            clauses.append(f"principal_id IN ({_marks(len(ids))})")
            params.extend(ids)
        if person_id is not None:
            clauses.append("json_extract(record_json, '$.principal.person_id') = ?")
            params.append(person_id)
        if not clauses:
            return []
        rows = self._conn.execute(
            f"SELECT record_json FROM votes WHERE {' OR '.join(clauses)}", params
        )
        return sorted(
            (Vote.model_validate_json(r["record_json"]) for r in rows),
            key=lambda v: (v.item_id, v.principal.id),
        )

    def delete_vote(self, item_id: str, principal_id: str, *, actor: str) -> bool:
        with self._tx():
            cursor = self._conn.execute(
                "DELETE FROM votes WHERE item_id = ? AND principal_id = ?",
                (item_id, principal_id),
            )
            removed = cursor.rowcount > 0
            if removed:
                self._audit_write(actor, "delete_vote", item_id)
        return removed

    def delete_notices_to(self, recipient: str, *, actor: str) -> int:
        with self._tx():
            cursor = self._conn.execute("DELETE FROM notices WHERE recipient = ?", (recipient,))
            if cursor.rowcount > 0:
                self._audit_write(actor, "delete_notices_to", None, recipient)
        return cursor.rowcount

    def delete_person(self, person_id: str, *, actor: str) -> bool:
        with self._tx():
            cursor = self._conn.execute("DELETE FROM persons WHERE person_id = ?", (person_id,))
            removed = cursor.rowcount > 0
            if removed:
                self._conn.execute(
                    "INSERT OR IGNORE INTO erased_persons(person_id) VALUES (?)", (person_id,)
                )
                self._audit_write(actor, "delete_person", None, person_id)
        return removed

    def is_erased(self, person_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM erased_persons WHERE person_id = ?", (person_id,)
        ).fetchone()
        return row is not None

    def erased_person_ids(self) -> list[str]:
        rows = self._conn.execute("SELECT person_id FROM erased_persons")
        return sorted(str(r["person_id"]) for r in rows)

    def mark_erased(self, person_ids: Collection[str], *, actor: str) -> int:
        ids = erasable_ids(person_ids)
        added = 0
        with self._tx():
            for person_id in ids:
                if self.is_erased(person_id) or self.get_person(person_id) is not None:
                    continue
                self._conn.execute("INSERT INTO erased_persons(person_id) VALUES (?)", (person_id,))
                self._audit_write(actor, "mark_erased", None, person_id)
                added += 1
        return added

    def delete_key(self, key_id: str, *, actor: str) -> bool:
        with self._tx():
            cursor = self._conn.execute("DELETE FROM keys WHERE key_id = ?", (key_id,))
            removed = cursor.rowcount > 0
            if removed:
                self._audit_write(actor, "delete_key", None, key_id)
        return removed


if TYPE_CHECKING:
    _conforms: type[Store] = SqliteStore
