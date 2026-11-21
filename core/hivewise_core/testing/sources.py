"""Test helpers every team-source test module shares: a team document, a completer that
records its prompts, the three model roles, the stored persons with a confirmed speaker name,
a check for a secret that reached a prompt JSON-escaped, the standing source's config and its
owner's opt-in, and a stored person given proven addresses.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from hivewise_core.config import ModelsConfig, SourceConfig
from hivewise_core.connectors import Document, FetchResult, Segment
from hivewise_core.errors import NotFound
from hivewise_core.identities import link_slack
from hivewise_core.ingest_context import notice_for_item, post_notice
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completer, Completion, FakeEmbedder, OfflineCompleter, TokenBudget
from hivewise_core.privacy.pipeline import Roles
from hivewise_core.records import Identities, Notice, NoticeKind, Person, SourceState
from hivewise_core.schema import Item
from hivewise_core.scopes import ScopeGraph
from hivewise_core.sources import opt_in
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, TEAM_PERSONS, FakeClock


def meeting(
    *segments: tuple[str | None, str],
    link: str = "meeting://standup/2026-10-01",
    kind: Literal["meeting", "slack"] = "meeting",
    captured_at: datetime = T0,
) -> Document:
    """A team document from the fake connector: one segment per (speaker, text) pair."""
    return Document(
        connector="fake",
        link=link,
        kind=kind,
        text="",
        segments=[Segment(speaker=speaker, text=text) for speaker, text in segments],
        captured_at=captured_at,
    )


class RecordingCompleter:
    """Wraps a completer and keeps every prompt it is sent, in order."""

    def __init__(self, inner: Completer) -> None:
        self._inner = inner
        self.model_id: str = inner.model_id
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        self.prompts.append(prompt)
        return self._inner.complete_json(prompt, schema)


def team_roles(
    *,
    extract: Completer | None = None,
    redact: Completer | None = None,
    screen: Completer | None = None,
    limits: Mapping[str, int | None] | None = None,
) -> Roles:
    """The three roles, each an `OfflineCompleter` unless given, each budget `limits[role]`
    (unlimited when absent)."""
    given = limits or {}
    return Roles(
        extract=OfflineCompleter() if extract is None else extract,
        redact=OfflineCompleter() if redact is None else redact,
        screen=OfflineCompleter() if screen is None else screen,
        budgets={
            role: TokenBudget(role, given.get(role)) for role in ("extract", "redact", "screen")
        },
    )


def speaker_persons() -> list[Person]:
    """`TEAM_PERSONS`, with p3 (Carol) holding the confirmed speaker name "Carol C."."""
    return [
        person.replace(identities=Identities(speaker_names=["Carol C."]))
        if person.person_id == "p3"
        else person
        for person in TEAM_PERSONS
    ]


def team_store(clock: FakeClock) -> MemoryStore:
    """A memory store on `clock` holding `speaker_persons()`."""
    store = MemoryStore(FakeEmbedder(16), clock=clock)
    for person in speaker_persons():
        store.put_person(person, actor="seed")
    return store


def graph_of(store: Store) -> ScopeGraph:
    """The scope graph of the store's persons, read when called."""
    return ScopeGraph.from_persons(store.list_persons())


def leaks(secret: str, text: str) -> bool:
    """Whether `secret` is in `text` as typed or JSON-escaped, as a team prompt carries it."""
    return secret in text or json.dumps(secret, ensure_ascii=False)[1:-1] in text


# The model roles every core test passes as `models`: each one `fake`, the default.
MODELS = ModelsConfig()


def source_config(name: str = "standup", **overrides: Any) -> SourceConfig:
    """The standing source: connector "fake", scope team:platform, owner p1, delegate p3,
    with `overrides` laid over it."""
    fields: dict[str, Any] = {
        "name": name,
        "connector": "fake",
        "scope": "team:platform",
        "owner": "p1",
        "delegate": "p3",
    }
    return SourceConfig(**(fields | overrides))


def opted_in(
    store: Store,
    config: SourceConfig | None = None,
    *,
    models: ModelsConfig = MODELS,
    now: datetime = T0,
) -> SourceState:
    """`opt_in` of `config` (the standing source when None) with `models`, by its owner, in
    the graph of the store's persons; the state as stored."""
    source = config or source_config()
    return opt_in(
        store,
        source,
        models=models,
        person_id=source.owner,
        graph=ScopeGraph.from_persons(store.list_persons()),
        now=now,
        actor=source.owner,
    )


class FakeConnector:
    """A connector serving `documents` in order; its cursor is the decimal index of the next.

    `calls` holds each fetch's cursor. `fail`, when set, is raised by every fetch; a test may
    set or clear it. A `stuck` connector never moves its cursor.
    """

    name = "fake"

    def __init__(
        self, documents: Sequence[Document], *, fail: Exception | None = None, stuck: bool = False
    ) -> None:
        self.documents = list(documents)
        self.fail = fail
        self.stuck = stuck
        self.calls: list[str | None] = []

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        self.calls.append(cursor)
        if self.fail is not None:
            raise self.fail
        if cursor is None:
            index = 0
        elif cursor.isascii() and cursor.isdecimal():
            index = int(cursor)
        else:
            raise ValueError("the cursor is not a decimal index")
        served = self.documents[index : index + limit]
        moved = served and not self.stuck
        return FetchResult(
            documents=served, next_cursor=str(index + len(served)) if moved else cursor
        )


def addressed(
    store: Store,
    person_id: str,
    *,
    slack: str | None = None,
    email: str | None = None,
    now: datetime = T0,
) -> Person:
    """The stored person with `slack` linked at `now` (through `link_slack`, each other
    person it clears stored too) and `notify_email` set to `email`, each only when given;
    stored by actor "seed" and returned."""
    person = store.get_person(person_id)
    if person is None:
        raise NotFound("person")
    if slack is not None:
        others = [p for p in store.list_persons() if p.person_id != person_id]
        person, cleared = link_slack(person, others, slack, now=now)
        for other in cleared:
            store.put_person(other, actor="seed")
    if email is not None:
        person = person.replace(identities=person.identities.replace(notify_email=email))
    store.put_person(person, actor="seed")
    return person


def notify(
    store: Store, item: Item, kind: NoticeKind, recipient: str, *, now: datetime = T0
) -> Notice:
    """A `kind` notice about the item for `recipient` at `now`, written through `post_notice`
    in the graph of the store's persons and the item's scope; the notice. It asserts the
    notice was written."""
    notice = notice_for_item(item, kind=kind, recipient=recipient, now=now)
    written = post_notice(
        store, notice, graph=graph_of(store), scope=str(item.core.scope), actor="test"
    )
    assert written, "the recipient does not read the item's scope"
    return notice
