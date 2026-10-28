"""owners.toml and topic-owner routing (spec Topic owners)."""

from __future__ import annotations

import tomllib
from collections import Counter
from collections.abc import Sequence
from fnmatch import fnmatchcase
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hivewise_core.errors import ConfigError
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import SEARCH_MAX, Reader, SearchQuery, Store


class OwnersEntry(BaseModel):
    """One `[[owners]]` table: a topic glob pattern and its experts, in order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    topic: str
    experts: list[str]

    def matches(self, topic: str) -> bool:
        return fnmatchcase(topic.casefold(), self.topic.casefold())


class _OwnersToml(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owners: list[OwnersEntry] = Field(default_factory=list)


class OwnersFile(BaseModel):
    """Topic patterns mapped to ordered lists of experts. An absent file lists no experts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: list[OwnersEntry]

    @classmethod
    def empty(cls) -> OwnersFile:
        return cls(entries=[])

    @classmethod
    def load(cls, path: Path) -> OwnersFile:
        """The file at `path`; ConfigError naming only the path and error type if malformed."""
        if not path.exists():
            return cls.empty()
        try:
            data = _OwnersToml.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValidationError) as exc:
            # Never echo the file's contents: an error message reaches logs and terminals.
            raise ConfigError(f"{path}: {type(exc).__name__}") from None
        return cls(entries=data.owners)

    def experts_for(self, topics: Sequence[str]) -> list[str]:
        """The experts of every entry matching any of `topics`, in entry order, each once."""
        experts: dict[str, None] = {}
        for entry in self.entries:
            if any(entry.matches(topic) for topic in topics):
                experts.update(dict.fromkeys(entry.experts))
        return list(experts)


class Routing(BaseModel):
    """Who owns a dispute or question, and the listed experts skipped as ineligible."""

    owner: str | None
    skipped: list[str]


def route(
    *,
    topics: Sequence[str],
    scope: str,
    item_scopes: Sequence[str],
    owners: OwnersFile,
    graph: ScopeGraph,
    store: Store,
) -> Routing:
    """The owner for a dispute or question on `topics` in `scope`, over items in `item_scopes`.

    In a person scope, the person when they read it, else its sole reader, else no one. In any
    other scope, the first listed expert who reads every item scope; else the scope's sole
    reader; else the reader with the most live items in the scope on any of `topics` (ties by
    person id); else no one. Routing grants no erasure authority.
    """
    readers = graph.readers_of(scope)
    kind, _, ident = scope.partition(":")
    if kind == "person":
        return Routing(owner=ident if ident in readers else _sole(readers), skipped=[])
    skipped: list[str] = []
    for expert in owners.experts_for(topics):
        if all(graph.can_read(expert, s) for s in item_scopes):
            return Routing(owner=expert, skipped=skipped)
        skipped.append(expert)
    owner = _sole(readers)
    if owner is None:
        owner = _top_author(topics, scope, readers, store)
    return Routing(owner=owner, skipped=skipped)


def _sole(readers: frozenset[str]) -> str | None:
    return next(iter(readers)) if len(readers) == 1 else None


def _top_author(
    topics: Sequence[str], scope: str, readers: frozenset[str], store: Store
) -> str | None:
    """The reader with the most live on-topic items in `scope`, ties by person id."""
    if not topics:
        return None  # no item is on an empty topic list
    hits = store.search(
        SearchQuery(scopes={scope}, topics=set(topics), k=SEARCH_MAX),
        Reader(person_id="route", scopes=frozenset({scope})),
    )
    authors = (hit.item.core.author.person_id for hit in hits)
    counts = Counter(pid for pid in authors if pid in readers)
    if not counts:
        return None
    return min(counts, key=lambda pid: (-counts[pid], pid))
