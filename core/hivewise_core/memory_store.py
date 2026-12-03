"""Reference in-memory Store. The contract suite is developed against this adapter."""

from __future__ import annotations

import copy
import secrets
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from hivewise_core.errors import CandidateError, ErasedPerson, NotFound, StoreError
from hivewise_core.models import Embedder
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.ranking import boost, cosine, reciprocal_rank_fusion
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
    SCHEMA_VERSION,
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
    search_tokens,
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
    message_matches,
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

# Attributes that configure the store rather than hold its state. batch() snapshots every
# other attribute, so a container added later is covered without being listed.
_NOT_STATE = frozenset({"_embedder", "_clock", "_meta", "_in_batch"})


def _holds(words: Sequence[str], phrase: Sequence[str]) -> bool:
    """Whether `phrase` occurs in `words` as a contiguous run."""
    size = len(phrase)
    return any(
        tuple(words[start : start + size]) == tuple(phrase)
        for start in range(len(words) - size + 1)
    )


def _in_notice_order(notices: Iterable[Notice]) -> list[Notice]:
    """By created_at, then id: the order every notice listing returns."""
    return sorted(notices, key=lambda n: (n.created_at, n.id))


@dataclass
class _Row:
    item: Item
    vector: list[float]


def _state_of(snapshot: StoreSnapshot, vector_of: Mapping[str, list[float]]) -> dict[str, object]:
    """Every state attribute a snapshot fills, by attribute name, as restore and load_state
    assign them: all but _on_behalf_of and the configuration (_NOT_STATE). Each item with its
    merged sources and corroborations in `merged_in_order`'s order and the vector `vector_of`
    gives its id; the keys and audit rows the snapshot holds, and nothing the store held.
    restore replaces _keys and _audit with its merged ones; nothing else differs."""
    merged, corroborations = merged_in_order(snapshot)
    merged_of: dict[str, list[MergedSource]] = {}
    for target_id, merged_source in merged:
        merged_of.setdefault(target_id, []).append(merged_source)
    corroborations_of: dict[str, list[Corroboration]] = {}
    for target_id, corroboration in corroborations:
        corroborations_of.setdefault(target_id, []).append(corroboration)
    rows = {
        item.core.id: _Row(
            item=item.model_copy(
                update={
                    "merged_sources": merged_of.get(item.core.id, []),
                    "corroborated_by": corroborations_of.get(item.core.id, []),
                }
            ),
            vector=vector_of[item.core.id],
        )
        for item in snapshot.items
    }
    votes: dict[str, dict[str, Vote]] = {}
    for vote in snapshot.votes:
        votes.setdefault(vote.item_id, {})[vote.principal.id] = vote
    merge_order = [entry.entry_id for _, entry in merged] + [
        entry.entry_id for _, entry in corroborations
    ]
    return {
        "_rows": rows,
        "_merge_order": merge_order,
        "_votes": votes,
        "_tombstones": {stone.keyed_hash: stone for stone in snapshot.tombstones},
        "_cursors": {(c.connector, c.scope): c for c in snapshot.cursors},
        "_persons": {person.person_id: person for person in snapshot.persons},
        "_keys": {key.key_id: key for key in snapshot.keys},
        "_tokens": {token.token_id: token for token in snapshot.tokens},
        "_disputes": {dispute.id: dispute for dispute in snapshot.disputes},
        "_notices": {notice.id: notice for notice in snapshot.notices},
        "_source_states": {state.name: state for state in snapshot.source_states},
        "_outbox": {message.id: message for message in snapshot.messages},
        "_needs_review": {chunk.id: chunk for chunk in snapshot.needs_review},
        "_erased": set(snapshot.erased),
        "_audit": list(snapshot.audit),
    }


class MemoryStore(ActingFor):
    def __init__(self, embedder: Embedder, *, clock: Clock | None = None) -> None:
        self._embedder = embedder
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self._rows: dict[str, _Row] = {}
        self._audit: list[AuditEvent] = []
        self._tombstones: dict[str, Tombstone] = {}
        self._cursors: dict[tuple[str, str], ConnectorState] = {}
        self._persons: dict[str, Person] = {}
        self._keys: dict[str, KeyRecord] = {}
        self._tokens: dict[str, TokenRecord] = {}
        self._disputes: dict[str, Dispute] = {}
        self._votes: dict[str, dict[str, Vote]] = {}  # item_id -> principal id -> vote
        self._notices: dict[str, Notice] = {}
        self._source_states: dict[str, SourceState] = {}
        self._outbox: dict[str, OutboxMessage] = {}
        self._needs_review: dict[str, NeedsReviewChunk] = {}
        # The erased-persons set (see Store.is_erased): delete_person adds an id, a put_person
        # with recreate takes it out.
        self._erased: set[str] = set()
        # Every stored merged-source and corroboration entry id, in the order merge appended
        # it across all targets: SQLite's rowid order, which per-row lists cannot give.
        self._merge_order: list[str] = []
        self._meta = KBMeta(
            embedding_model=embedder.model_id,
            embedding_dimension=embedder.dimension,
            schema_version=SCHEMA_VERSION,
            secret=secrets.token_hex(32),
        )
        self._in_batch = False
        # The person an acting_for block acts for (see ActingFor). Store state: batch()
        # snapshots it with the rest.
        self._on_behalf_of = None

    def close(self) -> None:
        """Nothing to release."""

    @contextmanager
    def batch(self) -> Iterator[None]:
        """One transaction for every mutating call inside the block.

        Writes apply as they are made, so reads inside see them. Every state attribute (all but
        _NOT_STATE) is deep-copied on entry and restored when an exception leaves the block.
        Batches do not nest.

        Each row is copied but its vector is shared (ruling FW-1): the store never changes a
        vector in place, only puts a new list in a row or a new row in `_rows`, so a rolled-back
        row's vector is the one it had. Copying every vector cost most of a write at 10,000
        items of 1,536 dimensions.
        """
        if self._in_batch:
            raise StoreError("batches do not nest")
        shared: dict[int, object] = {id(row.vector): row.vector for row in self._rows.values()}
        saved = copy.deepcopy({k: v for k, v in vars(self).items() if k not in _NOT_STATE}, shared)
        self._in_batch = True
        try:
            yield
        except BaseException:
            vars(self).update(saved)
            raise
        finally:
            self._in_batch = False

    # --- helpers -------------------------------------------------------------------

    def _embed(self, item: Item) -> list[float]:
        return self._embedder.embed([item.core.claim])[0]

    def _audit_event(
        self, actor: str, action: str, item_id: str | None, related_id: str | None = None
    ) -> AuditEvent:
        return self._stamped(
            AuditEvent(
                time=self._clock(),
                actor=actor,
                on_behalf_of=None,
                action=action,
                item_id=item_id,
                related_id=related_id,
            )
        )

    def _audit_write(
        self, actor: str, action: str, item_id: str | None, related_id: str | None = None
    ) -> None:
        self._audit.append(self._audit_event(actor, action, item_id, related_id))

    def _row(self, item_id: str) -> _Row:
        try:
            return self._rows[item_id]
        except KeyError as exc:
            raise NotFound(item_id) from exc

    def _drop_row(self, item_id: str) -> None:
        """Remove the row with its merge entries and its votes. Links into it are the caller's."""
        row = self._rows.pop(item_id)
        self._votes.pop(item_id, None)
        self._drop_merge_order(
            {m.entry_id for m in row.item.merged_sources}
            | {c.entry_id for c in row.item.corroborated_by}
        )

    def _drop_merge_order(self, entry_ids: set[str]) -> None:
        if entry_ids:
            self._merge_order = [e for e in self._merge_order if e not in entry_ids]

    def _unlink_incoming(self, item_id: str) -> int:
        """Remove every other row's links to the item; return how many went."""
        removed = 0
        for other in self._rows.values():
            if other.item.core.id == item_id:
                continue
            kept = [link for link in other.item.links if link.to_id != item_id]
            if len(kept) != len(other.item.links):
                removed += len(other.item.links) - len(kept)
                other.item = other.item.replace(links=kept)
        return removed

    # --- candidates ----------------------------------------------------------------

    def put_candidate(self, item: Item) -> None:
        if item.status != Status.CANDIDATE or item.core.approval is not None:
            raise CandidateError("put_candidate takes an unapproved item with status candidate")
        refuse_managed_collections(item, "put_candidate")
        if item.core.id in self._rows:
            raise CandidateError(f"{item.core.id} already exists")
        refuse_erased(self, persons_named(item))
        self._rows[item.core.id] = _Row(item=item, vector=self._embed(item))
        self._audit_write(
            item.core.author.person_id or item.core.author.harvester_id,
            "put_candidate",
            item.core.id,
        )

    def edit_candidate(self, item_id: str, core: SignedCore) -> Item:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE or row.item.core.approval is not None:
            raise CandidateError("only unapproved candidates can be edited")
        if core.id != item_id:
            raise CandidateError("edit_candidate cannot change the id")
        if core.approval is not None:
            raise CandidateError("edit_candidate cannot set an approval; use approve")
        refuse_erased(self, persons_named(core), persons_named(row.item.core))
        edited = row.item.model_copy(update={"core": core})
        vector = self._embed(edited)
        row.item, row.vector = edited, vector
        self._audit_write(
            core.author.person_id or core.author.harvester_id, "edit_candidate", item_id
        )
        return row.item

    def list_candidates(
        self,
        reviewer: str | None,
        *,
        harvester_ids: Sequence[str] = (),
        reader: Reader | None = None,
    ) -> list[Item]:
        harvesters = set(harvester_ids)
        listed: list[Item] = []
        for row in sorted(self._rows.values(), key=lambda r: r.item.core.id):
            item = row.item
            if item.status != Status.CANDIDATE:
                continue
            if reviewer is not None and item.core.author.person_id == reviewer:
                listed.append(item)
            elif item.core.author.harvester_id in harvesters and (
                reader is None or reader.can_read(item.core.scope)
            ):
                listed.append(item if reader is None else self._visible(item, reader))
        return listed

    def list_expired(
        self, harvester_ids: Sequence[str], *, reader: Reader | None = None
    ) -> list[Item]:
        harvesters = set(harvester_ids)
        listed: list[Item] = []
        for row in sorted(self._rows.values(), key=lambda r: r.item.core.id):
            item = row.item
            if item.status != Status.EXPIRED or item.core.author.harvester_id not in harvesters:
                continue
            if reader is None:
                listed.append(item)
            elif reader.can_read(item.core.scope):
                listed.append(self._visible(item, reader))
        return listed

    def discard_candidate(self, item_id: str, *, actor: str) -> None:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE:
            raise CandidateError("discard_candidate takes a candidate")
        self._drop_row(item_id)
        self._audit_write(actor, "discard_candidate", item_id)

    def approve(self, item_id: str, approver: str) -> Item:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE or row.item.core.approval is not None:
            raise CandidateError("approve takes an unapproved candidate")
        refuse_erased(self, [approver])
        core = row.item.core.model_copy(
            update={"approval": Approval(approver=approver, approved_at=self._clock())}
        )
        row.item = row.item.model_copy(update={"core": core})
        self._audit_write(approver, "approve", item_id)
        return row.item

    # --- insert --------------------------------------------------------------------

    def insert(self, items: Sequence[Item], *, actor: str) -> list[InsertResult]:
        for item in items:
            if item.status == Status.CANDIDATE:
                raise CandidateError("insert takes items whose status ingest already decided")
        now = self._clock()
        staged: dict[str, Item] = {}
        results: list[InsertResult] = []
        actions: list[tuple[str, str]] = []
        for item in items:
            outcome, reason = self._insert_outcome(item, staged)
            results.append(InsertResult(id=item.core.id, outcome=outcome, reason=reason))
            if outcome == InsertOutcome.CREATED:
                refuse_managed_collections(item, "insert")
                refuse_erased(self, persons_named(item))
                staged[item.core.id] = item.model_copy(update={"ingested_at": now})
                actions.append(("insert", item.core.id))
            elif outcome == InsertOutcome.PROMOTED:
                # The stored row's collections stand; the incoming copy's are ignored.
                kept = self._rows[item.core.id].item
                refuse_erased(
                    self, persons_named(item.question_state), persons_named(kept.question_state)
                )
                staged[item.core.id] = item.model_copy(
                    update={
                        "ingested_at": now,
                        "links": kept.links,
                        "merged_sources": kept.merged_sources,
                        "corroborated_by": kept.corroborated_by,
                    }
                )
                actions.append(("insert", item.core.id))
            elif outcome == InsertOutcome.REJECTED:
                actions.append((f"reject_{reason}", item.core.id))
        # Everything that can fail (managed collections, embedding, event validation) runs
        # before any write.
        rows = {
            item_id: _Row(item=item, vector=self._embed(item)) for item_id, item in staged.items()
        }
        events = [self._audit_event(actor, action, item_id) for action, item_id in actions]
        self._rows.update(rows)
        self._audit.extend(events)
        return results

    def _insert_outcome(
        self, item: Item, staged: dict[str, Item]
    ) -> tuple[InsertOutcome, str | None]:
        existing = self._rows.get(item.core.id)
        return insert_outcome(
            None if existing is None else existing.item, item, earlier=staged.get(item.core.id)
        )

    # --- reads ---------------------------------------------------------------------

    def get(self, item_id: str, reader: Reader) -> Item | None:
        row = self._rows.get(item_id)
        if row is None or not reader.can_read(row.item.core.scope):
            return None
        return self._visible(row.item, reader)

    def _visible(self, item: Item, reader: Reader) -> Item:
        links = [
            link
            for link in item.links
            if link.to_id in self._rows and reader.can_read(self._rows[link.to_id].item.core.scope)
        ]
        return item if links == item.links else item.model_copy(update={"links": links})

    def _candidates_for_search(self, query: SearchQuery, reader: Reader) -> list[_Row]:
        statuses = query.statuses
        if statuses is None:
            statuses = set(SERVABLE_STATUSES) | ({Status.SUPERSEDED} if query.as_of else set())
        rows: list[_Row] = []
        for row in self._rows.values():
            item = row.item
            if item.status not in statuses or not reader.can_read(item.core.scope):
                continue
            if query.scopes is not None and str(item.core.scope) not in query.scopes:
                continue
            if query.kinds is not None and item.core.kind not in query.kinds:
                continue
            if query.project is not None and item.core.project != query.project:
                continue
            if query.topics is not None and not (set(item.core.topics) & query.topics):
                continue
            if query.valid_from is not None and item.core.valid_from < query.valid_from:
                continue
            if query.valid_to is not None and item.core.valid_from > query.valid_to:
                continue
            if query.ingested_from is not None and (
                item.ingested_at is None or item.ingested_at < query.ingested_from
            ):
                continue
            if query.ingested_to is not None and (
                item.ingested_at is None or item.ingested_at > query.ingested_to
            ):
                continue
            if query.as_of is not None:
                if item.core.valid_from > query.as_of:
                    continue
                if item.valid_to is not None and item.valid_to <= query.as_of:
                    continue
            rows.append(row)
        return rows

    def search(self, query: SearchQuery, reader: Reader) -> list[SearchHit]:
        rows = self._candidates_for_search(query, reader)
        return self._rank(rows, query.text, query.vector, query.k, reader)

    def _rank(
        self, rows: list[_Row], text: str | None, vector: list[float] | None, k: int, reader: Reader
    ) -> list[SearchHit]:
        if text is None and vector is None:
            never = datetime.min.replace(tzinfo=UTC)
            # Browse order in every adapter: newest ingested_at first, then ascending id.
            ordered = sorted(
                rows, key=lambda r: (never - (r.item.ingested_at or never), r.item.core.id)
            )
            return [
                SearchHit(
                    item=self._visible(r.item, reader),
                    score=0.0,
                    keyword_rank=None,
                    vector_rank=None,
                )
                for r in ordered[:k]
            ]
        keyword: list[str] = []
        if text is not None:
            # Any phrase matches, as a contiguous run of the claim's or of one topic's words.
            phrases = {tuple(phrase) for phrase in search_phrases(text)}
            scored: list[tuple[float, int, str]] = []
            for row in rows:
                runs = [search_tokens(row.item.core.claim)]
                runs.extend(search_tokens(topic) for topic in row.item.core.topics)
                words = {word for run in runs for word in run}
                overlap = sum(1 for phrase in phrases if any(_holds(run, phrase) for run in runs))
                if overlap:
                    scored.append((overlap / max(len(words), 1), overlap, row.item.core.id))
            # Best first; exact ties fall back to ascending id, matching the final hit order.
            scored.sort(key=lambda s: (-s[0], -s[1], s[2]))
            keyword = [i for _, _, i in scored]
        vec: list[str] = []
        if text is not None or vector is not None:
            q = vector if vector is not None else self._embedder.embed([text or ""])[0]
            sims = sorted(
                ((cosine(q, r.vector), r.item.core.id) for r in rows), key=lambda s: (-s[0], s[1])
            )
            vec = [i for s, i in sims if s > 0.0]
        fused = reciprocal_rank_fusion([keyword, vec])
        now = self._clock()
        hits: list[SearchHit] = []
        for item_id, score in fused.items():
            item = self._rows[item_id].item
            hits.append(
                SearchHit(
                    item=self._visible(item, reader),
                    score=boost(score, trust=item.trust, ingested_at=item.ingested_at, now=now),
                    keyword_rank=keyword.index(item_id) + 1 if item_id in keyword else None,
                    vector_rank=vec.index(item_id) + 1 if item_id in vec else None,
                )
            )
        hits.sort(key=lambda h: (-h.score, h.item.core.id))
        return hits[:k]

    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
        wanted = set(scopes)
        rows = [
            r
            for r in self._rows.values()
            if r.item.core.id != item.core.id
            and r.item.status in LIVE_STATUSES
            and r.item.core.kind is not Kind.OPEN_QUESTION
            and str(r.item.core.scope) in wanted
        ]
        vector = self._embedder.embed([item.core.claim])[0]
        return self._rank(rows, item.core.claim, vector, k, Reader(person_id="ingest", scopes=None))

    def _ingest_view(self, keep: Callable[[Item], bool]) -> list[Item]:
        """Every item keep accepts, by id, as an unrestricted ingest-internal read."""
        unrestricted = Reader(person_id="ingest", scopes=None)
        return [
            self._visible(r.item, unrestricted)
            for r in sorted(self._rows.values(), key=lambda r: r.item.core.id)
            if keep(r.item)
        ]

    def list_items(
        self, reader: Reader, *, statuses: Collection[Status], scopes: Collection[str] | None = None
    ) -> list[Item]:
        refuse_review_queue(reader, statuses)
        wanted_statuses = set(statuses)
        wanted = None if scopes is None else set(scopes)
        return [
            self._visible(r.item, reader)
            for r in sorted(self._rows.values(), key=lambda r: r.item.core.id)
            if r.item.status in wanted_statuses
            and reader.can_read(r.item.core.scope)
            and (wanted is None or str(r.item.core.scope) in wanted)
        ]

    def find_by_content_hash(self, content_hash: str, scope: str) -> list[Item]:
        return self._ingest_view(
            lambda item: (
                item.status in LIVE_STATUSES
                and str(item.core.scope) == scope
                and item.content_hash == content_hash
            )
        )

    def list_questions(
        self,
        *,
        scopes: Sequence[str] | None,
        statuses: Collection[Status] = frozenset({Status.ACTIVE}),
    ) -> list[Item]:
        wanted = None if scopes is None else set(scopes)
        return self._ingest_view(
            lambda item: (
                item.core.kind is Kind.OPEN_QUESTION
                and item.status in statuses
                and (wanted is None or str(item.core.scope) in wanted)
            )
        )

    # --- links and state -----------------------------------------------------------

    def link(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        source = self._row(from_id)
        self._row(to_id)
        if from_id == to_id:
            raise StoreError("an item cannot link to itself")
        new = Link(type=type, to_id=to_id)
        if new in source.item.links:
            return
        source.item = source.item.replace(links=[*source.item.links, new])
        self._audit_write(actor, f"link:{type}", from_id, related_id=to_id)

    def unlink(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        source = self._row(from_id)
        target = Link(type=type, to_id=to_id)
        if target not in source.item.links:
            return
        source.item = source.item.replace(
            links=[link for link in source.item.links if link != target]
        )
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
        row = self._row(item_id)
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
        row.item = row.item.replace(**update)
        self._audit_write(actor, audit_action, item_id)
        return row.item

    def update_question(self, item_id: str, state: QuestionState, *, actor: str) -> Item:
        row = self._row(item_id)
        if row.item.core.kind is not Kind.OPEN_QUESTION:
            raise StoreError("update_question takes an open_question item")
        refuse_erased(self, persons_named(state), persons_named(row.item.question_state))
        row.item = row.item.replace(question_state=state)
        self._audit_write(actor, "update_question", item_id)
        return row.item

    # --- history -------------------------------------------------------------------

    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]:
        row = self._row(item_id)
        if not reader.can_read(row.item.core.scope):
            raise NotFound(item_id)
        entries: list[HistoryEntry] = []
        own_time = row.item.ingested_at or row.item.core.valid_from
        for link in row.item.links:
            if link.type not in SUPERSEDE_CHAIN:
                continue
            target = self._rows.get(link.to_id)
            if target is not None and reader.can_read(target.item.core.scope):
                held, _ = SUPERSEDE_CHAIN[link.type]
                entries.append(HistoryEntry(time=own_time, kind=held, item_id=link.to_id))
        for other in self._rows.values():
            if other.item.core.id == item_id or not reader.can_read(other.item.core.scope):
                continue
            for link in other.item.links:
                if link.to_id == item_id and link.type in SUPERSEDE_CHAIN:
                    _, received = SUPERSEDE_CHAIN[link.type]
                    entries.append(
                        HistoryEntry(
                            time=other.item.ingested_at or other.item.core.valid_from,
                            kind=received,
                            item_id=other.item.core.id,
                        )
                    )
        for event in self._audit:
            if event.item_id != item_id:
                continue
            if event.related_id is not None:
                # A link event must not reveal an other end the reader cannot read.
                related = self._rows.get(event.related_id)
                if related is None or not reader.can_read(related.item.core.scope):
                    continue
            entries.append(
                HistoryEntry(time=event.time, kind="audit", item_id=item_id, action=event.action)
            )
        entries.sort(key=lambda e: (e.time, e.kind))
        return entries

    # --- supporting records --------------------------------------------------------

    def append_audit(self, event: AuditEvent) -> None:
        self._audit.append(self._stamped(event))

    def query_audit(
        self,
        *,
        item_id: str | None = None,
        since: datetime | None = None,
        related_id: str | None = None,
    ) -> list[AuditEvent]:
        return [
            e
            for e in self._audit
            if (item_id is None or e.item_id == item_id)
            and (since is None or e.time >= since)
            and (related_id is None or e.related_id == related_id)
        ]

    def get_meta(self) -> KBMeta:
        return self._meta

    def snapshot(self) -> StoreSnapshot:
        rows = self._rows.values()
        merged = {m.entry_id for r in rows for m in r.item.merged_sources}
        corroborations = {c.entry_id for r in rows for c in r.item.corroborated_by}
        return StoreSnapshot(
            items=self._ingest_view(lambda item: True),
            merged_order=[e for e in self._merge_order if e in merged],
            corroboration_order=[e for e in self._merge_order if e in corroborations],
            votes=sorted(
                (vote for by_principal in self._votes.values() for vote in by_principal.values()),
                key=lambda v: (v.item_id, v.principal.id),
            ),
            audit=list(self._audit),
            tombstones=sorted(self._tombstones.values(), key=lambda t: (t.time, t.keyed_hash)),
            cursors=[self._cursors[key] for key in sorted(self._cursors)],
            persons=self.list_persons(),
            keys=[self._keys[key_id] for key_id in sorted(self._keys)],
            tokens=[self._tokens[token_id] for token_id in sorted(self._tokens)],
            disputes=sorted(self._disputes.values(), key=lambda d: (d.opened_at, d.id)),
            notices=_in_notice_order(self._notices.values()),
            source_states=self.list_source_states(),
            messages=in_message_order(self._outbox.values()),
            needs_review=in_chunk_order(self._needs_review.values()),
            erased=self.erased_person_ids(),
        )

    def _holds_records(self) -> bool:
        """Whether the store holds anything but key records and audit rows."""
        return any(
            (
                self._rows,
                self._persons,
                self._tokens,
                self._disputes,
                any(self._votes.values()),
                self._notices,
                self._source_states,
                self._outbox,
                self._needs_review,
                self._tombstones,
                self._cursors,
                self._erased,
            )
        )

    def restore(self, snapshot: StoreSnapshot, *, actor: str, secret: str | None = None) -> None:
        # The new state is built in local variables and assigned at once, after the emptiness
        # check runs again; a failure before then leaves every attribute, _meta included, alone.
        if self._in_batch or self._holds_records():
            raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
        restore_checks(snapshot, secret)
        claims = [item.core.claim for item in snapshot.items]
        vectors = self._embedder.embed(claims) if claims else []
        state = _state_of(
            snapshot,
            {item.core.id: vector for item, vector in zip(snapshot.items, vectors, strict=True)},
        )
        # Restore keeps the key records and audit rows an empty store may already hold.
        state["_keys"] = {**self._keys, **{key.key_id: key for key in snapshot.keys}}
        audit = [*self._audit, *snapshot.audit]
        if self._holds_records():
            raise StoreError(RESTORE_NEEDS_AN_EMPTY_STORE)
        # The clock is read once, for the restore row, after every other record is built.
        audit.append(self._audit_event(actor, "restore", None))
        state["_audit"] = audit
        meta = self._meta if secret is None else self._meta.replace(secret=secret)
        vars(self).update(state)
        self._meta = meta

    def load_state(
        self,
        snapshot: StoreSnapshot,
        *,
        meta: KBMeta,
        vectors: Mapping[str, Sequence[float]],
    ) -> list[str]:
        """Replace everything the store holds with `snapshot`'s records, as given, and its
        KBMeta with `meta`; the ids of the items whose claims were embedded, sorted.

        It audits nothing and reads no clock. It checks nothing but `restore_checks` with the
        erased ids left out, and then, of the erased ids, only that none is listed twice and
        none has a Person: `erasable_ids` is not run, since `delete_person` erases any id a
        Person had. An item's vector is `vectors[id]` when given; the claims of the others
        are embedded in one `embed` call. The person an `acting_for` block acts for is kept.
        Refused inside a batch. A failure changes nothing: the new state is built in local
        variables and assigned at the end.
        """
        if self._in_batch:
            raise StoreError("load_state does not run inside a batch")
        restore_checks(snapshot.model_copy(update={"erased": []}), None)
        if len(set(snapshot.erased)) != len(snapshot.erased):
            raise StoreError("restore refuses two records under one id")
        if not {person.person_id for person in snapshot.persons}.isdisjoint(snapshot.erased):
            raise StoreError("restore refuses an erased id that has a person record")
        missing = [item for item in snapshot.items if item.core.id not in vectors]
        made = self._embedder.embed([item.core.claim for item in missing]) if missing else []
        vector_of = {item_id: list(vector) for item_id, vector in vectors.items()}
        vector_of.update((item.core.id, vector) for item, vector in zip(missing, made, strict=True))
        # Every state attribute but _on_behalf_of, keys and audit rows the snapshot's alone.
        vars(self).update(_state_of(snapshot, vector_of))
        self._meta = meta
        return sorted(item.core.id for item in missing)

    def vectors(self) -> dict[str, list[float]]:
        """Every item's vector, by item id."""
        return {item_id: list(row.vector) for item_id, row in self._rows.items()}

    def counts_by_status(self, reader: Reader | None = None) -> dict[str, int]:
        items = [row.item for row in self._rows.values()]
        if reader is not None:
            items = [
                item
                for item in items
                if item.status not in (Status.CANDIDATE, Status.EXPIRED)
                and reader.can_read(item.core.scope)
            ]
        counts = Counter(item.status.value for item in items)
        return dict(sorted(counts.items()))

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(vector_search=True, row_level_security=False, history_rewrite=False)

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
        row = self._row(target_id)
        if any(m.item_id == item_id for m in row.item.merged_sources):
            return []
        refuse_erased(self, [corroborator, author.person_id])
        now = self._clock()
        new_sources = [
            MergedSource(
                entry_id=uuid.uuid4().hex,
                item_id=item_id,
                author=author,
                content_hash=content_hash,
                signer_key_id=signer_key_id,
                ingested_at=now,
                source=source,
            )
            for source in sources
        ]
        new_corroborations = (
            [
                Corroboration(
                    entry_id=uuid.uuid4().hex,
                    person_id=corroborator,
                    signer_key_id=signer_key_id,
                    ingested_at=now,
                )
            ]
            if corroborator is not None
            else []
        )
        row.item = row.item.replace(
            merged_sources=[*row.item.merged_sources, *new_sources],
            corroborated_by=[*row.item.corroborated_by, *new_corroborations],
        )
        entry_ids = [m.entry_id for m in new_sources] + [c.entry_id for c in new_corroborations]
        self._merge_order.extend(entry_ids)
        self._audit_write(actor, "merge", target_id)
        return entry_ids

    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None:
        row = self._row(target_id)
        present = {m.entry_id for m in row.item.merged_sources} | {
            c.entry_id for c in row.item.corroborated_by
        }
        drop = set(entry_ids) & present
        row.item = row.item.replace(
            merged_sources=[m for m in row.item.merged_sources if m.entry_id not in drop],
            corroborated_by=[c for c in row.item.corroborated_by if c.entry_id not in drop],
        )
        self._drop_merge_order(drop)
        self._audit_write(actor, "unmerge", target_id)

    # --- erasure -------------------------------------------------------------------

    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport:
        row = self._row(item_id)
        item = row.item
        predecessors = superseded_predecessors(self, item)
        unlinked = len(item.links) + self._unlink_incoming(item_id)
        self._drop_row(item_id)
        restored: list[str] = []
        for predecessor_id in predecessors:
            predecessor = self._rows.get(predecessor_id)
            if predecessor is None or predecessor.item.status != Status.SUPERSEDED:
                continue
            if not still_superseded(self, predecessor_id):
                predecessor.item = predecessor.item.replace(status=Status.ACTIVE, valid_to=None)
                restored.append(predecessor_id)
        keys = forget_keys(item.core.author, everyone=everyone)
        for key in keys:
            self.put_tombstone(
                item_id, keyed_hash(self._meta.secret, item.content_hash, key), TombstoneKind.FORGET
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

    # --- cursors and tombstones --------------------------------------------------------

    def get_cursor(self, connector: str, scope: str) -> ConnectorState | None:
        return self._cursors.get((connector, scope))

    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState:
        state = ConnectorState(
            connector=connector, scope=scope, cursor=cursor, updated_at=self._clock()
        )
        self._cursors[(connector, scope)] = state
        return state

    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone:
        stone = Tombstone(item_id=item_id, keyed_hash=keyed_hash, kind=kind, time=self._clock())
        self._tombstones[keyed_hash] = stone
        return stone

    def has_tombstone(self, keyed_hash: str) -> Tombstone | None:
        return self._tombstones.get(keyed_hash)

    def tombstones_since(self, since: datetime) -> list[Tombstone]:
        return sorted(
            (t for t in self._tombstones.values() if t.time >= since), key=lambda t: t.time
        )

    # --- persons and keys ----------------------------------------------------------------

    def put_person(self, person: Person, *, actor: str, recreate: bool = False) -> None:
        problem = person_id_problem(person.person_id)
        if problem is not None:
            raise StoreError(problem)
        if person.person_id in self._erased:
            if not recreate:
                raise ErasedPerson("the write names an erased person")
            self._erased.discard(person.person_id)
        self._persons[person.person_id] = person
        self._audit_write(actor, "put_person", None)

    def get_person(self, person_id: str) -> Person | None:
        return self._persons.get(person_id)

    def list_persons(self) -> list[Person]:
        return [self._persons[person_id] for person_id in sorted(self._persons)]

    def put_key(self, key: KeyRecord, *, actor: str) -> None:
        stored = self._keys.get(key.key_id)
        refuse_erased(self, persons_named(key), persons_named(stored))
        self._keys[key.key_id] = upserted_key(stored, key)
        self._audit_write(actor, "put_key", None, related_id=key.key_id)

    def get_key(self, key_id: str) -> KeyRecord | None:
        return self._keys.get(key_id)

    def list_keys(self, person_id: str) -> list[KeyRecord]:
        return sorted(
            (k for k in self._keys.values() if k.person_id == person_id),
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
        stored = self._keys.get(key_id)
        if stored is None:
            raise NotFound(key_id)
        revoked = revoked_key(
            stored, revoked_at=revoked_at, compromised_since=compromised_since, reason=reason
        )
        self._keys[key_id] = revoked
        self._audit_write(actor, "revoke_key", None, related_id=key_id)
        return revoked

    # --- tokens --------------------------------------------------------------------------

    def put_token(self, token: TokenRecord, *, actor: str) -> None:
        stored = self._tokens.get(token.token_id)
        refuse_erased(self, persons_named(token), persons_named(stored))
        self._tokens[token.token_id] = upserted_token(stored, token)
        self._audit_write(actor, "put_token", None, related_id=token.token_id)

    def get_token(self, token_id: str) -> TokenRecord | None:
        return self._tokens.get(token_id)

    def list_tokens(self, person_id: str) -> list[TokenRecord]:
        return sorted(
            (t for t in self._tokens.values() if person_id in (t.owner, t.person_id)),
            key=lambda t: (t.issued_at, t.token_id),
        )

    def revoke_token(self, token_id: str, *, revoked_at: datetime, actor: str) -> TokenRecord:
        stored = self._tokens.get(token_id)
        if stored is None:
            raise NotFound(token_id)
        revoked = revoked_token(stored, revoked_at=revoked_at)
        self._tokens[token_id] = revoked
        self._audit_write(actor, "revoke_token", None, related_id=token_id)
        return revoked

    # --- disputes ------------------------------------------------------------------------

    def _dispute(self, dispute_id: str) -> Dispute:
        try:
            return self._disputes[dispute_id]
        except KeyError as exc:
            raise NotFound(dispute_id) from exc

    def open_dispute(self, dispute: Dispute, *, actor: str) -> None:
        if dispute.id in self._disputes:
            raise StoreError(f"dispute {dispute.id} already exists")
        refuse_erased(self, persons_named(dispute))
        self._disputes[dispute.id] = dispute
        self._audit_write(actor, "open_dispute", None)

    def update_dispute(
        self,
        dispute_id: str,
        *,
        item_ids: Sequence[str] | None = None,
        owner: str | None | Literal["clear"] = None,
        actor: str,
    ) -> Dispute:
        stored = self._dispute(dispute_id)
        refuse_erased(self, [None if owner == "clear" else owner], persons_named(stored))
        updated = updated_dispute(stored, item_ids=item_ids, owner=owner)
        self._disputes[dispute_id] = updated
        self._audit_write(actor, "update_dispute", None)
        return updated

    def close_dispute(
        self, dispute_id: str, *, closed_at: datetime, ruling_id: str | None, actor: str
    ) -> Dispute:
        closed = closed_dispute(self._dispute(dispute_id), closed_at=closed_at, ruling_id=ruling_id)
        self._disputes[dispute_id] = closed
        self._audit_write(actor, "close_dispute", None)
        return closed

    def get_dispute(self, dispute_id: str) -> Dispute | None:
        return self._disputes.get(dispute_id)

    def list_disputes(
        self,
        *,
        scopes: Sequence[str] | None = None,
        item_id: str | None = None,
        open_only: bool = True,
    ) -> list[Dispute]:
        wanted = None if scopes is None else set(scopes)
        return sorted(
            (
                d
                for d in self._disputes.values()
                if (wanted is None or d.scope in wanted)
                and (item_id is None or item_id in d.item_ids)
                and (not open_only or d.closed_at is None)
            ),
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
        self._row(item_id)
        refuse_erased(
            self,
            [principal.person_id],
            persons_named(self._votes.get(item_id, {}).get(principal.id)),
        )
        vote = Vote.build(
            item_id=item_id,
            principal=principal,
            value=value,
            note=note,
            flags=list(flags),
            time=self._clock(),
        )
        self._votes.setdefault(item_id, {})[principal.id] = vote
        self._audit_write(actor, "record_vote", item_id)
        return vote

    def clear_votes(self, item_id: str, *, actor: str) -> None:
        self._votes.pop(item_id, None)
        self._audit_write(actor, "clear_votes", item_id)

    def list_votes(self, item_id: str) -> list[Vote]:
        return sorted(self._votes.get(item_id, {}).values(), key=lambda v: (v.time, v.principal.id))

    def flagged_votes(self, scopes: Sequence[str] | None) -> list[Vote]:
        allowed = None if scopes is None else set(scopes)
        found: list[Vote] = []
        for item_id, by_principal in self._votes.items():
            row = self._rows.get(item_id)
            if row is None or row.item.status not in LIVE_STATUSES:
                continue
            if allowed is not None and str(row.item.core.scope) not in allowed:
                continue
            found.extend(vote for vote in by_principal.values() if INJECTION_SUSPECT in vote.flags)
        return sorted(found, key=lambda v: (v.item_id, v.principal.id))

    # --- notices -------------------------------------------------------------------------

    def put_notice(self, notice: Notice, *, actor: str) -> None:
        refuse_erased(self, persons_named(notice), persons_named(self._notices.get(notice.id)))
        self._notices[notice.id] = notice
        self._audit_write(actor, "put_notice", notice.item_id)

    def get_notice(self, notice_id: str) -> Notice | None:
        return self._notices.get(notice_id)

    def list_notices(self, recipient: str, *, include_dismissed: bool = False) -> list[Notice]:
        return _in_notice_order(
            n
            for n in self._notices.values()
            if n.recipient == recipient and (include_dismissed or n.dismissed_at is None)
        )

    def notices_for(self, item_id: str) -> list[Notice]:
        return _in_notice_order(n for n in self._notices.values() if n.item_id == item_id)

    def dismiss_notice(self, notice_id: str, *, dismissed_at: datetime, actor: str) -> Notice:
        stored = self._notices.get(notice_id)
        if stored is None:
            raise NotFound(notice_id)
        dismissed = stored.replace(dismissed_at=dismissed_at)
        self._notices[notice_id] = dismissed
        self._audit_write(actor, "dismiss_notice", stored.item_id)
        return dismissed

    def delete_notices_for(self, item_id: str, *, actor: str) -> int:
        doomed = [n.id for n in self.notices_for(item_id)]
        for notice_id in doomed:
            del self._notices[notice_id]
        self._audit_write(actor, "delete_notices_for", item_id)
        return len(doomed)

    # --- team sources, the outbox and the needs-review bucket ----------------------------

    def put_source_state(self, state: SourceState, *, actor: str) -> None:
        refuse_erased(
            self, persons_named(state), persons_named(self._source_states.get(state.name))
        )
        self._source_states[state.name] = state
        self._audit_write(actor, "put_source_state", None)

    def get_source_state(self, name: str) -> SourceState | None:
        return self._source_states.get(name)

    def list_source_states(self) -> list[SourceState]:
        return [self._source_states[name] for name in sorted(self._source_states)]

    def put_message(self, message: OutboxMessage, *, actor: str) -> None:
        refuse_erased(self, persons_named(message), persons_named(self._outbox.get(message.id)))
        self._outbox[message.id] = message
        self._audit_write(actor, "put_message", message.item_id, message.id)

    def get_message(self, message_id: str) -> OutboxMessage | None:
        return self._outbox.get(message_id)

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
        return in_message_order(
            m
            for m in self._outbox.values()
            if message_matches(
                m,
                states=states,
                kind=kind,
                recipient=recipient,
                names_item=names_item,
                notice_id=notice_id,
                dispute_id=dispute_id,
                source=source,
                sent_since=sent_since,
            )
        )

    def count_messages(self) -> dict[MessageState, int]:
        return dict(Counter(m.state for m in self._outbox.values()))

    def count_message_errors(self) -> dict[str, int]:
        return dict(Counter(m.error for m in self._outbox.values() if m.error is not None))

    def put_needs_review(self, chunk: NeedsReviewChunk, *, actor: str) -> None:
        self._needs_review[chunk.id] = chunk
        self._audit_write(actor, "put_needs_review", None, chunk.id)

    def list_needs_review(
        self, source: str, *, reader: Reader | None = None
    ) -> list[NeedsReviewChunk]:
        return in_chunk_order(
            c
            for c in self._needs_review.values()
            if c.source == source and (reader is None or reader.can_read(c.scope))
        )

    def delete_needs_review(self, chunk_id: str, *, actor: str) -> bool:
        if self._needs_review.pop(chunk_id, None) is None:
            return False
        self._audit_write(actor, "delete_needs_review", None, chunk_id)
        return True

    # --- withdrawal ----------------------------------------------------------------------

    def links_to(self, item_id: str) -> list[tuple[str, LinkType]]:
        return sorted(
            (r.item.core.id, link.type)
            for r in self._rows.values()
            for link in r.item.links
            if link.to_id == item_id
        )

    def delete_item(self, item_id: str, *, actor: str) -> None:
        self._row(item_id)
        self._unlink_incoming(item_id)
        self._drop_row(item_id)
        self._audit_write(actor, "delete_item", item_id)

    def items_signed_by(self, key_id: str, *, ingested_after: datetime | None = None) -> list[Item]:
        return self._ingest_view(
            lambda item: (
                item.signer_key_id == key_id
                and (
                    ingested_after is None
                    or (item.ingested_at is not None and item.ingested_at > ingested_after)
                )
            )
        )

    def live_items_flagged(self, flag: str) -> list[Item]:
        return self._ingest_view(lambda item: item.status in LIVE_STATUSES and flag in item.flags)

    def merged_entries_by_key(
        self, key_id: str, *, ingested_after: datetime | None = None
    ) -> list[tuple[str, str]]:
        position = {entry_id: n for n, entry_id in enumerate(self._merge_order)}

        def wanted(signer_key_id: str | None, ingested_at: datetime) -> bool:
            return signer_key_id == key_id and (
                ingested_after is None or ingested_at > ingested_after
            )

        rows = self._rows.values()
        merged = sorted(
            (position[m.entry_id], r.item.core.id, m.entry_id)
            for r in rows
            for m in r.item.merged_sources
            if wanted(m.signer_key_id, m.ingested_at)
        )
        corroborated = sorted(
            (position[c.entry_id], r.item.core.id, c.entry_id)
            for r in rows
            for c in r.item.corroborated_by
            if wanted(c.signer_key_id, c.ingested_at)
        )
        return [(target_id, entry_id) for _, target_id, entry_id in [*merged, *corroborated]]

    def merged_entry(self, item_id: str) -> tuple[str, MergedSource] | None:
        position = {entry_id: n for n, entry_id in enumerate(self._merge_order)}
        found = [
            (position[m.entry_id], r.item.core.id, m)
            for r in self._rows.values()
            for m in r.item.merged_sources
            if m.item_id == item_id
        ]
        if not found:
            return None
        _, target_id, entry = min(found, key=lambda f: f[0])
        return target_id, entry

    # --- erasing a person ----------------------------------------------------------------

    def items_of_person(self, person_id: str, *, names: Collection[str] = ()) -> list[Item]:
        wanted = normalised_names(names)
        own = f"person:{person_id}"
        return self._ingest_view(
            lambda item: (
                authored_by(item.core.author, person_id, wanted) or str(item.core.scope) == own
            )
        )

    def merged_sources_of_person(
        self, person_id: str, *, names: Collection[str] = ()
    ) -> list[tuple[str, MergedSource]]:
        wanted = normalised_names(names)
        position = {entry_id: n for n, entry_id in enumerate(self._merge_order)}
        found = sorted(
            (position[m.entry_id], r.item.core.id, m)
            for r in self._rows.values()
            for m in r.item.merged_sources
            if authored_by(m.author, person_id, wanted)
        )
        return [(target_id, entry) for _, target_id, entry in found]

    def corroborations_of_person(self, person_id: str) -> list[tuple[str, str]]:
        position = {entry_id: n for n, entry_id in enumerate(self._merge_order)}
        found = sorted(
            (position[c.entry_id], r.item.core.id, c.entry_id)
            for r in self._rows.values()
            for c in r.item.corroborated_by
            if c.person_id == person_id
        )
        return [(target_id, entry_id) for _, target_id, entry_id in found]

    def votes_of(
        self, principal_ids: Collection[str], *, person_id: str | None = None
    ) -> list[Vote]:
        ids = set(principal_ids)
        return sorted(
            (
                vote
                for by_principal in self._votes.values()
                for vote in by_principal.values()
                if vote.principal.id in ids
                or (person_id is not None and vote.principal.person_id == person_id)
            ),
            key=lambda v: (v.item_id, v.principal.id),
        )

    def delete_vote(self, item_id: str, principal_id: str, *, actor: str) -> bool:
        if self._votes.get(item_id, {}).pop(principal_id, None) is None:
            return False
        self._audit_write(actor, "delete_vote", item_id)
        return True

    def delete_notices_to(self, recipient: str, *, actor: str) -> int:
        doomed = [n.id for n in self._notices.values() if n.recipient == recipient]
        for notice_id in doomed:
            del self._notices[notice_id]
        if doomed:
            self._audit_write(actor, "delete_notices_to", None, recipient)
        return len(doomed)

    def delete_person(self, person_id: str, *, actor: str) -> bool:
        if self._persons.pop(person_id, None) is None:
            return False
        self._erased.add(person_id)
        self._audit_write(actor, "delete_person", None, person_id)
        return True

    def is_erased(self, person_id: str) -> bool:
        return person_id in self._erased

    def erased_person_ids(self) -> list[str]:
        return sorted(self._erased)

    def mark_erased(self, person_ids: Collection[str], *, actor: str) -> int:
        added = [
            person_id
            for person_id in erasable_ids(person_ids)
            if person_id not in self._erased and person_id not in self._persons
        ]
        events = [self._audit_event(actor, "mark_erased", None, p) for p in added]
        self._erased.update(added)
        self._audit.extend(events)
        return len(added)

    def delete_key(self, key_id: str, *, actor: str) -> bool:
        if self._keys.pop(key_id, None) is None:
            return False
        self._audit_write(actor, "delete_key", None, key_id)
        return True


if TYPE_CHECKING:
    _conforms: type[Store] = MemoryStore
