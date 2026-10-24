"""Reference in-memory Store. The contract suite is developed against this adapter."""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal  # noqa: F401

from hivewise_core.errors import CandidateError, NotFound
from hivewise_core.models import Embedder
from hivewise_core.ranking import boost, cosine, reciprocal_rank_fusion
from hivewise_core.records import AuditEvent, ConnectorState, KBMeta, Tombstone, TombstoneKind  # noqa: F401
from hivewise_core.schema import (  # noqa: F401
    SCHEMA_VERSION,
    SERVABLE_STATUSES,
    Approval,
    Author,
    Item,
    LinkType,
    SignedCore,
    Source,
    Status,
    canonical_signed_json,
    normalise_claim,
)
from hivewise_core.store import (  # noqa: F401
    Capabilities,
    Clock,
    ErasureReport,
    HistoryEntry,
    InsertOutcome,
    InsertResult,
    Reader,
    SearchHit,
    SearchQuery,
)


@dataclass
class _Row:
    item: Item
    vector: list[float]


class MemoryStore:
    def __init__(self, embedder: Embedder, *, clock: Clock | None = None) -> None:
        self._embedder = embedder
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self._rows: dict[str, _Row] = {}
        self._audit: list[AuditEvent] = []
        self._tombstones: dict[str, Tombstone] = {}
        self._cursors: dict[tuple[str, str], ConnectorState] = {}
        self._meta = KBMeta(
            embedding_model=embedder.model_id,
            embedding_dimension=embedder.dimension,
            schema_version=SCHEMA_VERSION,
            secret=secrets.token_hex(32),
        )

    # --- helpers -------------------------------------------------------------------

    def _embed(self, item: Item) -> list[float]:
        return self._embedder.embed([item.core.claim])[0]

    def _audit_write(self, actor: str, action: str, item_id: str | None) -> None:
        self._audit.append(
            AuditEvent(
                time=self._clock(), actor=actor, on_behalf_of=None, action=action, item_id=item_id
            )
        )

    def _row(self, item_id: str) -> _Row:
        try:
            return self._rows[item_id]
        except KeyError as exc:
            raise NotFound(item_id) from exc

    # --- candidates ----------------------------------------------------------------

    def put_candidate(self, item: Item) -> None:
        if item.status != Status.CANDIDATE or item.core.approval is not None:
            raise CandidateError("put_candidate takes an unapproved item with status candidate")
        if item.core.id in self._rows:
            raise CandidateError(f"{item.core.id} already exists")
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
        row.item = row.item.model_copy(update={"core": core})
        row.vector = self._embed(row.item)
        self._audit_write(
            core.author.person_id or core.author.harvester_id, "edit_candidate", item_id
        )
        return row.item

    def list_candidates(self, reviewer: str) -> list[Item]:
        return [
            r.item
            for r in self._rows.values()
            if r.item.status == Status.CANDIDATE and r.item.core.author.person_id == reviewer
        ]

    def discard_candidate(self, item_id: str, *, actor: str) -> None:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE:
            raise CandidateError("discard_candidate takes a candidate")
        del self._rows[item_id]
        self._audit_write(actor, "discard_candidate", item_id)

    def approve(self, item_id: str, approver: str) -> Item:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE or row.item.core.approval is not None:
            raise CandidateError("approve takes an unapproved candidate")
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
        staged: list[tuple[Item, InsertOutcome]] = []
        results: list[InsertResult] = []
        for item in items:
            existing = self._rows.get(item.core.id)
            if existing is None:
                staged.append((item, InsertOutcome.CREATED))
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.CREATED))
                continue
            same = canonical_signed_json(existing.item.core) == canonical_signed_json(item.core)
            if existing.item.status == Status.CANDIDATE and same:
                staged.append((item, InsertOutcome.PROMOTED))
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.PROMOTED))
            elif same:
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.NOOP))
            else:
                results.append(
                    InsertResult(
                        id=item.core.id, outcome=InsertOutcome.REJECTED, reason="id_conflict"
                    )
                )
                self._audit_write(actor, "reject_id_conflict", item.core.id)
        now = self._clock()
        for item, _outcome in staged:
            written = item.model_copy(update={"ingested_at": now})
            self._rows[item.core.id] = _Row(item=written, vector=self._embed(written))
            self._audit_write(actor, "insert", item.core.id)
        return results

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
            ordered = sorted(
                rows,
                key=lambda r: r.item.ingested_at or datetime.min.replace(tzinfo=UTC),
                reverse=True,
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
            tokens = set(normalise_claim(text).split())
            scored = []
            for row in rows:
                words = set(normalise_claim(row.item.core.claim).split()) | {
                    normalise_claim(t) for t in row.item.core.topics
                }
                overlap = len(tokens & words)
                if overlap:
                    scored.append((overlap / max(len(words), 1), overlap, row.item.core.id))
            keyword = [i for _, _, i in sorted(scored, reverse=True)]
        vec: list[str] = []
        if text is not None or vector is not None:
            q = vector if vector is not None else self._embedder.embed([text or ""])[0]
            sims = sorted(((cosine(q, r.vector), r.item.core.id) for r in rows), reverse=True)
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

    # --- supporting records (Task 7 adds the rest) -----------------------------------

    def append_audit(self, event: AuditEvent) -> None:
        self._audit.append(event)

    def query_audit(
        self, *, item_id: str | None = None, since: datetime | None = None
    ) -> list[AuditEvent]:
        return [
            e
            for e in self._audit
            if (item_id is None or e.item_id == item_id) and (since is None or e.time >= since)
        ]

    def get_meta(self) -> KBMeta:
        return self._meta

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(vector_search=True, row_level_security=False, history_rewrite=False)
