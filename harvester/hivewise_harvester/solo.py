"""Solo mode: one person, one SQLite file, no auth."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from hivewise_core.config import CONFIG_FILENAME, Config, build_embedder, load_config
from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import KB_ADD_HARVESTER_ID, KB_RULE_HARVESTER_ID
from hivewise_core.schema import Author, Scope
from hivewise_core.store import Reader
from hivewise_sqlite.store import SqliteStore

# Marker harvester ids: a device using one would pass its items off as kb_add candidates or
# rulings.
_RESERVED_HARVESTER_IDS = frozenset({KB_ADD_HARVESTER_ID, KB_RULE_HARVESTER_ID})


@dataclass
class Solo:
    config: Config
    store: SqliteStore
    reader: Reader
    author: Author
    scope: Scope
    directory: Path  # holds kb.toml, the harvest status and the needs-review records

    @property
    def person_id(self) -> str:
        """The `[solo]` person: `[solo] person_id`, or the harvester id when that is empty.

        The one identity for the approver `kb add` and `kb review accept` write, the person
        the device key is enrolled for and the person record, so ingest's step 1 finds the
        key's person to be the approver.
        """
        return self.author.person_id or self.author.harvester_id


def open_solo(directory: Path) -> Solo:
    """The solo install in `directory`, its store open.

    An M2b store's legacy disagreement pairs are adopted as disputes first, so every command
    on an upgraded store sees them as disputes. A failure doing so closes the store again.
    """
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
    if author.harvester_id in _RESERVED_HARVESTER_IDS:
        raise ConfigError(f"{path}: [solo].harvester_id is reserved")
    embedder = build_embedder(config.models.embed)
    store = SqliteStore(directory / config.store.path, embedder)
    opened = Solo(
        config=config,
        store=store,
        reader=Reader(person_id=solo.person_id, scopes=None),
        author=author,
        scope=scope,
        directory=directory,
    )
    from hivewise_harvester import team  # team imports this module

    try:
        team.adopt_legacy_pairs(opened)
    except BaseException:
        store.close()
        raise
    return opened
