"""Reference in-memory Store. The contract suite is developed against this adapter."""

from __future__ import annotations

import copy
import secrets
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from hivewise_core.errors import CandidateError, NotFound, StoreError
from hivewise_core.models import Embedder
from hivewise_core.ranking import boost, cosine, reciprocal_rank_fusion
from hivewise_core.records import (
    AuditEvent,
    ConnectorState,
    KBMeta,
    Tombstone,
    TombstoneKind,
    author_keys,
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
    Link,
    LinkType,
    MergedSource,
    SignedCore,
    Source,
    Status,
    canonical_signed_json,
    normalise_claim,
)
from hivewise_core.store import (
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
    refuse_managed_collections,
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
        self._in_batch = False

    @contextmanager
    def batch(self) -> Iterator[None]:
        """One transaction for every mutating call inside the block.

        Writes apply as they are made, so reads inside see them. The state is deep-copied on
        entry and restored when an exception leaves the block. Batches do not nest.
        """
        if self._in_batch:
            raise StoreError("batches do not nest")
        # Every attribute that holds store state; one added later joins the snapshot.
        saved = copy.deepcopy((self._rows, self._audit, self._tombstones, self._cursors))
        self._in_batch = True
        try:
            yield
        except BaseException:
            self._rows, self._audit, self._tombstones, self._cursors = saved
            raise
        finally:
            self._in_batch = False

    # --- helpers -------------------------------------------------------------------

    def _embed(self, item: Item) -> list[float]:
        return self._embedder.embed([item.core.claim])[0]

    def _audit_event(
        self, actor: str, action: str, item_id: str | None, related_id: str | None = None
    ) -> AuditEvent:
        return AuditEvent(
            time=self._clock(),
            actor=actor,
            on_behalf_of=None,
            action=action,
            item_id=item_id,
            related_id=related_id,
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

    # --- candidates ----------------------------------------------------------------

    def put_candidate(self, item: Item) -> None:
        if item.status != Status.CANDIDATE or item.core.approval is not None:
            raise CandidateError("put_candidate takes an unapproved item with status candidate")
        refuse_managed_collections(item, "put_candidate")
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
        if core.approval is not None:
            raise CandidateError("edit_candidate cannot set an approval; use approve")
        edited = row.item.model_copy(update={"core": core})
        vector = self._embed(edited)
        row.item, row.vector = edited, vector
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
        now = self._clock()
        staged: dict[str, Item] = {}
        results: list[InsertResult] = []
        actions: list[tuple[str, str]] = []
        for item in items:
            outcome, reason = self._insert_outcome(item, staged)
            results.append(InsertResult(id=item.core.id, outcome=outcome, reason=reason))
            if outcome == InsertOutcome.CREATED:
                refuse_managed_collections(item, "insert")
                staged[item.core.id] = item.model_copy(update={"ingested_at": now})
                actions.append(("insert", item.core.id))
            elif outcome == InsertOutcome.PROMOTED:
                # The stored row's collections stand; the incoming copy's are ignored.
                kept = self._rows[item.core.id].item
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
        incoming = canonical_signed_json(item.core)
        earlier = staged.get(item.core.id)
        if earlier is not None:
            if canonical_signed_json(earlier.core) == incoming:
                return InsertOutcome.NOOP, None
            return InsertOutcome.REJECTED, "id_conflict"
        existing = self._rows.get(item.core.id)
        if existing is None:
            return InsertOutcome.CREATED, None
        if canonical_signed_json(existing.item.core) != incoming:
            return InsertOutcome.REJECTED, "id_conflict"
        if existing.item.status != Status.CANDIDATE:
            return InsertOutcome.NOOP, None
        if existing.item.core.approval is None:
            return InsertOutcome.REJECTED, "unapproved_candidate"
        return InsertOutcome.PROMOTED, None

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
            tokens = set(normalise_claim(text).split())
            scored: list[tuple[float, int, str]] = []
            for row in rows:
                words = set(normalise_claim(row.item.core.claim).split()) | {
                    normalise_claim(t) for t in row.item.core.topics
                }
                overlap = len(tokens & words)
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
            and str(r.item.core.scope) in wanted
        ]
        vector = self._embedder.embed([item.core.claim])[0]
        return self._rank(rows, item.core.claim, vector, k, Reader(person_id="ingest", scopes=None))

    def find_by_content_hash(self, content_hash: str, scope: str) -> list[Item]:
        unrestricted = Reader(person_id="ingest", scopes=None)
        return [
            self._visible(r.item, unrestricted)
            for r in sorted(self._rows.values(), key=lambda r: r.item.core.id)
            if r.item.status in LIVE_STATUSES
            and str(r.item.core.scope) == scope
            and r.item.content_hash == content_hash
        ]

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

    # --- history -------------------------------------------------------------------

    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]:
        row = self._row(item_id)
        if not reader.can_read(row.item.core.scope):
            raise NotFound(item_id)
        entries: list[HistoryEntry] = []
        own_time = row.item.ingested_at or row.item.core.valid_from
        for link in row.item.links:
            if link.type != LinkType.SUPERSEDES:
                continue
            target = self._rows.get(link.to_id)
            if target is not None and reader.can_read(target.item.core.scope):
                entries.append(HistoryEntry(time=own_time, kind="supersedes", item_id=link.to_id))
        for other in self._rows.values():
            if other.item.core.id == item_id or not reader.can_read(other.item.core.scope):
                continue
            if any(
                link.type == LinkType.SUPERSEDES and link.to_id == item_id
                for link in other.item.links
            ):
                entries.append(
                    HistoryEntry(
                        time=other.item.ingested_at or other.item.core.valid_from,
                        kind="superseded_by",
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
        self._audit_write(actor, "merge", target_id)
        return [m.entry_id for m in new_sources] + [c.entry_id for c in new_corroborations]

    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None:
        row = self._row(target_id)
        drop = set(entry_ids)
        row.item = row.item.replace(
            merged_sources=[m for m in row.item.merged_sources if m.entry_id not in drop],
            corroborated_by=[c for c in row.item.corroborated_by if c.entry_id not in drop],
        )
        self._audit_write(actor, "unmerge", target_id)

    # --- erasure -------------------------------------------------------------------

    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport:
        row = self._row(item_id)
        item = row.item
        unlinked = len(item.links)
        predecessors = [link.to_id for link in item.links if link.type == LinkType.SUPERSEDES]
        for other in self._rows.values():
            if other.item.core.id == item_id:
                continue
            kept = [link for link in other.item.links if link.to_id != item_id]
            if len(kept) != len(other.item.links):
                unlinked += len(other.item.links) - len(kept)
                other.item = other.item.replace(links=kept)
        del self._rows[item_id]
        restored: list[str] = []
        for predecessor_id in predecessors:
            predecessor = self._rows.get(predecessor_id)
            if predecessor is None or predecessor.item.status != Status.SUPERSEDED:
                continue
            still_superseded = any(
                r.item.status in LIVE_STATUSES
                and any(
                    link.type == LinkType.SUPERSEDES and link.to_id == predecessor_id
                    for link in r.item.links
                )
                for r in self._rows.values()
            )
            if not still_superseded:
                predecessor.item = predecessor.item.replace(status=Status.ACTIVE, valid_to=None)
                restored.append(predecessor_id)
        keys: list[str | None] = [*author_keys(item.core.author)]
        if everyone:
            keys.append(None)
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


if TYPE_CHECKING:
    _conforms: type[Store] = MemoryStore
