"""Solo mode: one person, one SQLite file, no auth."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from hivewise_core.config import CONFIG_FILENAME, Config, build_embedder, load_config
from hivewise_core.errors import ConfigError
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
    directory: Path  # holds kb.toml, the harvest status and the needs-review records


def open_solo(directory: Path) -> Solo:
    config = load_config(directory)
    solo = config.solo
    path = directory / CONFIG_FILENAME
    # Validate [solo] before opening the store, and never echo the offending values.
    try:
        scope = Scope.parse(solo.scope)
    except ValueError as exc:  # pydantic's ValidationError is a ValueError too
        raise ConfigError(f"{path}: [solo].scope is not a scope of the form kind:id") from exc
    try:
        author = Author(
            person_id=solo.person_id, display_name=solo.display_name, harvester_id=solo.harvester_id
        )
    except ValidationError as exc:
        problems = "; ".join(
            f"[solo].{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False)
        )
        raise ConfigError(f"{path}: {problems}") from exc
    embedder = build_embedder(config.models.embed)
    store = SqliteStore(directory / config.store.path, embedder)
    return Solo(
        config=config,
        store=store,
        reader=Reader(person_id=solo.person_id, scopes=None),
        author=author,
        scope=scope,
        directory=directory,
    )
