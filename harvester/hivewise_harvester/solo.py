"""Solo mode: one person's kb CLI, on their own SQLite file or on the team's Postgres store,
and the rewrite of its `[solo]` identity to the person a team server minted."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from hivewise_core.config import CONFIG_FILENAME, Config, build_embedder, load_config
from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import (
    KB_ADD_HARVESTER_ID,
    KB_ASK_HARVESTER_ID,
    KB_RULE_HARVESTER_ID,
    SOURCE_PREFIX,
)
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import ITEM_ID_PATTERN, Author, Scope
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader, Store
from hivewise_sqlite.store import SqliteStore

# Marker harvester ids: a device using one would pass its items off as kb_add candidates,
# questions or rulings; and any id under SOURCE_PREFIX, as a team source's candidates.
_RESERVED_HARVESTER_IDS = frozenset(
    {KB_ADD_HARVESTER_ID, KB_ASK_HARVESTER_ID, KB_RULE_HARVESTER_ID}
)

_NO_POSTGRES_EXTRA = (
    '[store] adapter = "postgres" needs the postgres extra: '
    "uv sync --package hivewise-harvester --extra postgres"
)
_NO_GIT_EXTRA = (
    '[store] adapter = "git" needs the git extra: uv sync --package hivewise-harvester --extra git'
)
NOT_A_TEAM_PERSON = "[solo] person_id is not a person on the team store; sign in to kb server first"
_EMPTY_ON_TEAM_STORE = (
    "[solo] person_id is empty; on the team store it must be your person id, as kb server's "
    "/me shows it"
)
# The batches a member's kb push has yet to send, beside kb.toml.
PUSH_QUEUE_DIR = "push-queue"
# The longest display name `rewrite_solo_identity` writes, as sign-in cuts one.
DISPLAY_NAME_LIMIT = 80
# A TOML table header (`[name]` or `[[name]]`), a `key =` line and a commented-out one, each
# with its indent and its key.
_TABLE = re.compile(r"\s*\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(?:#.*)?")
_KEY = re.compile(r"(\s*)([A-Za-z0-9_-]+)\s*=")
_COMMENTED_KEY = re.compile(r"(\s*)#\s*([A-Za-z0-9_-]+)\s*=")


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


def open_store(config: Config, directory: Path, *, clone: bool = True) -> Store:
    """The store `[store]` names: the SQLite file at `path` in `directory`, the git store in
    the directory at `path` there (hivewise_git.open_git_store), or the Postgres store on the
    DSN in the variable `dsn_env` names (hivewise_postgres.open_pg_store).

    It reads no `[solo]` and needs no person on the store: `open_solo` calls it, and so does
    `kb import --restore`, whose target holds no person yet. `clone=False` opens a git store
    with a remote without the clone's KB secret, so an empty remote seeds (ruling PF-2: the
    restore's variable is the clone's too)."""
    if config.store.adapter == "sqlite":
        return SqliteStore(directory / config.store.path, build_embedder(config.models.embed))
    if config.store.adapter == "git":
        try:
            from hivewise_git import open_git_store
        except ImportError:
            raise ConfigError(_NO_GIT_EXTRA) from None
        return open_git_store(config, directory, clone=clone)
    try:
        from hivewise_postgres import open_pg_store
    except ImportError:
        raise ConfigError(_NO_POSTGRES_EXTRA) from None
    return open_pg_store(config)


def store_blocked(store: Store) -> bool:
    """Whether `store` is a git store whose remote has blocked it (`sync_state().blocked`:
    diverged or stale, until `kb store reclone`); False for any other store, and when the git
    extra is not installed. It takes no lock. While it holds, the way-out commands make no
    preparatory write (ruling M5b2b-R8-1)."""
    try:
        from hivewise_git.store import GitStore
    except ImportError:
        return False
    if not isinstance(store, GitStore):
        return False
    state = store.sync_state()
    return state is not None and state.blocked is not None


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

    On the team store the `[solo]` person is one of its persons, reading as one, and an empty
    `[solo] person_id` is refused; on SQLite they read without restriction. An M2b store's
    legacy disagreement pairs are adopted as disputes first, so every command on an upgraded
    store sees them as disputes. A failure after the store opens closes it again.
    """
    config = load_config(directory)
    solo = config.solo
    path = directory / CONFIG_FILENAME
    # Validate [solo] before opening the store, and never echo the offending values.
    if config.store.adapter == "postgres" and not solo.person_id:
        # Candidates would be authored under "" while the reader is a stored person, so the
        # queue would list none of them.
        raise ConfigError(f"{path}: {_EMPTY_ON_TEAM_STORE}")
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
    reserved = author.harvester_id in _RESERVED_HARVESTER_IDS
    if reserved or author.harvester_id.startswith(SOURCE_PREFIX):
        raise ConfigError(f"{path}: [solo].harvester_id is reserved")
    store = open_store(config, directory)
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


def rewrite_solo_identity(directory: Path, person_id: str, display_name: str) -> None:
    """Make `[solo]` name the person a team server minted, so the member's approvals, key and
    pushed items name that person.

    kb.toml's `[solo]` `person_id` and `display_name` lines are rewritten in place (the name
    one safe line of at most 80 characters, as a TOML basic string), and its `scope` line to
    `person:<person_id>` only when it is the current person's own person scope (`kb init`'s
    `person:solo` included): a team or org scope stays as written, since team-mode `kb add`
    and `kb harvest` write into it. Every other line is kept as written.

    ConfigError, naming the option only, with kb.toml unchanged: for a person id that is not
    the 26 Crockford base32 characters sign-in mints; for a display name that cleans to
    nothing; and, when the person changes, while candidates are queued for the current one
    (they are keyed on the old author id, so `kb review` would stop listing them) or batches
    wait in the push queue (their approvals are signed for the old person, so the server would
    reject every item). kb.toml is written as `_write_table` writes it, which refuses a
    `[solo]` it cannot rewrite in place, naming the table and keys.
    """
    if re.fullmatch(ITEM_ID_PATTERN, person_id) is None:
        raise ConfigError("--person-id is not a person id")
    name = one_line_safe(display_name, limit=DISPLAY_NAME_LIMIT)
    if not name:
        raise ConfigError("--display-name is empty")
    config = load_config(directory)
    current = config.solo.person_id or config.solo.harvester_id  # Solo.person_id's rule
    if person_id != current:
        _refuse_pending(directory, current)
    values = {"person_id": person_id, "display_name": name}
    if config.solo.scope == f"person:{current}":
        values["scope"] = f"person:{person_id}"
    _write_table(directory, "solo", values)


def set_team_server_url(directory: Path, server_url: str) -> None:
    """Make kb.toml's `[team] server_url` the given URL: its line, else the commented
    `# server_url = ...` line `kb init` writes, is rewritten in place, and a kb.toml with no
    `[team]` table gets one; never a second. ConfigError as `rewrite_solo_identity` raises it,
    kb.toml unchanged."""
    _write_table(directory, "team", {"server_url": server_url})


def _write_table(directory: Path, table: str, values: dict[str, str]) -> None:
    """Rewrite kb.toml's `[table]` so each key in `values` holds that string, every other
    line kept as written, through a temporary file renamed over kb.toml.

    The new text must parse as TOML and differ from the old only in those values: the line
    rewrite does not read a quoted key or a key inside a multi-line value as TOML does, so
    any other result is a ConfigError naming the table and keys, and kb.toml is unchanged.
    """
    from hivewise_harvester.harvest import _write_atomically  # harvest imports this module

    path = directory / CONFIG_FILENAME
    text = path.read_bytes().decode("utf-8")
    updated = _rewrite_table(text, table, {key: _toml_string(v) for key, v in values.items()})
    refusal = ConfigError(
        f"{path}: [{table}] cannot be rewritten in place; set {', '.join(values)} by hand"
    )
    try:
        before, after = tomllib.loads(text), tomllib.loads(updated)
    except tomllib.TOMLDecodeError:
        raise refusal from None
    section = before.get(table, {})
    if not isinstance(section, dict) or after != {**before, table: {**section, **values}}:
        raise refusal
    _write_atomically(path, updated)


def _refuse_pending(directory: Path, current: str) -> None:
    """ConfigError while candidates are queued for, or batches wait in the push queue of,
    `current`, the install's person. The install is closed before anything is written."""
    solo = open_solo(directory)
    try:
        # The id the queue is listed under, as `kb review` lists it: "" under an empty
        # [solo] person_id, whose candidates are authored so.
        queued = len(solo.store.list_candidates(solo.reader.person_id))
    finally:
        solo.store.close()
    if queued:
        raise ConfigError(
            f"--person-id: {queued} candidates are queued for {current}; "
            "accept or reject them first"
        )
    batches = sum(1 for batch in (directory / PUSH_QUEUE_DIR).glob("*.json") if batch.is_file())
    if batches:
        raise ConfigError(
            f"--person-id: {batches} batches wait in push-queue for {current}; run kb push first"
        )


def _toml_string(value: str) -> str:
    """`value` as a TOML basic string; it holds no control character."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _rewrite_table(text: str, table: str, values: dict[str, str]) -> str:
    """`text` with the line of `[table]` setting each key `values` names, else the first
    commented-out `# key = ...` line there, replaced by `key = <its TOML value>`; each key
    with neither added after the header, or in a new table at the end when there is none;
    and every other line exactly as it was. `_write_table` checks the result."""
    lines = text.splitlines(keepends=True)
    current: str | None = None
    header: int | None = None
    live: dict[str, int] = {}
    commented: dict[str, int] = {}
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        heading = _TABLE.fullmatch(body)
        if heading is not None:
            current = heading.group(1)
            if current == table and header is None:
                header = index
            continue
        if current != table:
            continue
        for pattern, found in ((_KEY, live), (_COMMENTED_KEY, commented)):
            match = pattern.match(body)
            if match is not None and match.group(2) in values:
                found.setdefault(match.group(2), index)
    added: list[str] = []
    for name, value in values.items():
        at = live.get(name, commented.get(name))
        if at is None:
            added.append(f"{name} = {value}\n")
            continue
        line = lines[at]
        body = line.rstrip("\r\n")
        indent = body[: len(body) - len(body.lstrip())]
        lines[at] = f"{indent}{name} = {value}{line[len(body) :]}"
    if not added:
        return "".join(lines)
    if header is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        return "".join([*lines, f"\n[{table}]\n", *added])
    return "".join([*lines[: header + 1], *added, *lines[header + 1 :]])
