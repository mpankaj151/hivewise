"""Solo mode: one person, one SQLite file, no auth."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from hivewise_core.config import Config, build_embedder, load_config
from hivewise_core.schema import Author, Scope
from hivewise_core.store import Reader
from hivewise_sqlite.store import SqliteStore


@dataclass
class Solo:
    config: Config
    store: SqliteStore
    reader: Reader
    author: Author
    scope: Scope


def open_solo(directory: Path) -> Solo:
    config = load_config(directory)
    embedder = build_embedder(config.models.embed)
    store = SqliteStore(directory / config.store.path, embedder)
    solo = config.solo
    return Solo(
        config=config,
        store=store,
        reader=Reader(person_id=solo.person_id, scopes=None),
        author=Author(
            person_id=solo.person_id, display_name=solo.display_name, harvester_id=solo.harvester_id
        ),
        scope=Scope.parse(solo.scope),
    )
