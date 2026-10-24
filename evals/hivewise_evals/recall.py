"""Seed fixture loading and recall@k over any Store."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Kind,
    Scope,
    SignedCore,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import Reader, SearchQuery, Store
from hivewise_sqlite.store import SqliteStore

SEED_DIR = Path(__file__).parent / "seed"
_T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
_AUTHOR = Author(person_id="seed", display_name="Seed", harvester_id="evals")
_READER = Reader(person_id="seed", scopes=None)


class SeedItem(BaseModel):
    claim: str
    kind: Kind
    topics: list[str]
    project: str | None


class SeedQuery(BaseModel):
    query: str
    expect_claim: str


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_seed(directory: Path = SEED_DIR) -> tuple[list[SeedItem], list[SeedQuery]]:
    items = [SeedItem.model_validate(row) for row in _lines(directory / "items.jsonl")]
    queries = [SeedQuery.model_validate(row) for row in _lines(directory / "queries.jsonl")]
    return items, queries


def seed_store(store: Store, items: Sequence[SeedItem]) -> dict[str, str]:
    built: list[Item] = []
    for seed in items:
        core = SignedCore(
            id=new_item_id(),
            kind=seed.kind,
            claim=seed.claim,
            topics=seed.topics,
            project=seed.project,
            scope=Scope(kind="team", id="platform"),
            author=_AUTHOR,
            valid_from=_T0,
            valid_from_explicit=False,
            sources=[Source(type="seed", link="seed://items.jsonl", excerpt=None, captured_at=_T0)],
            extraction_confidence=1.0,
            approval=Approval(approver="seed", approved_at=_T0),
        )
        built.append(Item(core=core, status=Status.ACTIVE))
    store.insert(built, actor="evals")
    return {item.core.claim: item.core.id for item in built}


def recall_at_k(
    store: Store, queries: Sequence[SeedQuery], ids_by_claim: Mapping[str, str], k: int = 5
) -> float:
    if not queries:
        return 0.0
    found = 0
    for query in queries:
        hits = store.search(SearchQuery(text=query.query, k=k), _READER)
        if ids_by_claim[query.expect_claim] in {h.item.core.id for h in hits}:
            found += 1
    return found / len(queries)


def run(adapter: Literal["memory", "sqlite"], k: int = 5) -> dict[str, object]:
    items, queries = load_seed()
    embedder = FakeEmbedder(64)
    store: Store = (
        MemoryStore(embedder) if adapter == "memory" else SqliteStore(":memory:", embedder)
    )
    ids = seed_store(store, items)
    return {
        "adapter": adapter,
        "k": k,
        "n": len(queries),
        "recall": recall_at_k(store, queries, ids, k=k),
    }
