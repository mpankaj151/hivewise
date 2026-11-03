"""Solo mode: one person's kb CLI, on their own SQLite file or on the team's Postgres store."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from hivewise_core.config import CONFIG_FILENAME, Config, build_embedder, load_config
from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import KB_ADD_HARVESTER_ID, KB_RULE_HARVESTER_ID
from hivewise_core.schema import Author, Scope
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader, Store
from hivewise_sqlite.store import SqliteStore

# Marker harvester ids: a device using one would pass its items off as kb_add candidates or
# rulings.
_RESERVED_HARVESTER_IDS = frozenset({KB_ADD_HARVESTER_ID, KB_RULE_HARVESTER_ID})

_NO_POSTGRES_EXTRA = (
    '[store] adapter = "postgres" needs the postgres extra: '
    "uv pip install 'hivewise-harvester[postgres]'"
)
NOT_A_TEAM_PERSON = "[solo] person_id is not a person on the team store; sign in to kb server first"


@dataclass
class Solo:
    config: Config
    store: Store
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

    @property
    def on_team_store(self) -> bool:
        """Whether the store is the team's Postgres store, many people's (`[store] adapter =
        "postgres"`), rather than this person's own SQLite file."""
        return self.config.store.adapter == "postgres"


def _open_store(config: Config, directory: Path) -> Store:
    """The store `[store]` names: the SQLite file at `path` in `directory`, or the Postgres
    store on the DSN in the variable `dsn_env` names (hivewise_postgres.open_pg_store)."""
    if config.store.adapter == "sqlite":
        return SqliteStore(directory / config.store.path, build_embedder(config.models.embed))
    try:
        from hivewise_postgres import open_pg_store
    except ImportError:
        raise ConfigError(_NO_POSTGRES_EXTRA) from None
    return open_pg_store(config)


def _team_reader(store: Store, person_id: str) -> Reader:
    """The `[solo]` person's reader on the team store, from the stored persons (D28): their
    own person scope, their teams and their org, and nothing else.

    ConfigError when the person is not on the store: someone signs in to kb server first.
    """
    if store.get_person(person_id) is None:
        raise ConfigError(NOT_A_TEAM_PERSON)
    return ScopeGraph.from_persons(store.list_persons()).reader(person_id)


def open_solo(directory: Path) -> Solo:
    """The solo install in `directory`, its store open.

    On the team store the `[solo]` person is one of its persons, reading as one; on SQLite
    they read without restriction. An M2b store's legacy disagreement pairs are adopted as
    disputes first, so every command on an upgraded store sees them as disputes. A failure
    after the store opens closes it again.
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
    store = _open_store(config, directory)
    from hivewise_harvester import team  # team imports this module

    try:
        opened = Solo(
            config=config,
            store=store,
            reader=Reader(person_id=solo.person_id, scopes=None),
            author=author,
            scope=scope,
            directory=directory,
        )
        if opened.on_team_store:  # before anything reads through the Solo
            opened.reader = _team_reader(store, opened.person_id)
        team.adopt_legacy_pairs(opened)
    except BaseException:
        store.close()
        raise
    return opened
