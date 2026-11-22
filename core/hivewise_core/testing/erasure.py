"""Test helpers every erasure test module shares (spec Erasure > `kb forget --person <id>`).

Carol (`CAROL`, p3, the person `speaker_persons()` gives the speaker name "Carol C.") is the
one erased. `SPOKEN` is an unlinked speaker recorded under that speaker name by a team
source, so an item of theirs is Carol's too (decision 2). `kept` stores an item as kept,
`blocked` asks whether a tombstone now blocks a claim for an author, and `context` is the
server-side context over the store's persons. `snapshot` is what an erasure of Carol that
fails must leave as it was. `ErasingCompleter` runs an erasure in place of a path's model
call, between its first read and its write, and `Contradicting` is a classify completer that
calls every pair a contradiction.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from hivewise_core.ingest_context import IngestContext, tombstoned
from hivewise_core.models import Completer, Completion, Usage
from hivewise_core.owners import OwnersFile
from hivewise_core.schema import Author, Item, Scope, Status
from hivewise_core.store import Store
from hivewise_core.testing.factories import SOLO, FakeClock, make_item
from hivewise_core.testing.questions import question_context

# Carol is defined once, by the scope-leak contract; it is re-exported here for the erasure
# tests, never redefined.
from hivewise_core.testing.scope_leaks import CAROL as CAROL
from hivewise_core.testing.scope_leaks import PLATFORM
from hivewise_core.testing.sources import graph_of

# An unlinked speaker whose name normalises to Carol's confirmed speaker name "Carol C.".
SPOKEN = Author(person_id=None, display_name="carol c.", harvester_id="source:standup")


def context(store: Store, clock: FakeClock, owners: OwnersFile | None = None) -> IngestContext:
    """The server-side question context on `clock` over the store's persons, read now."""
    return question_context(clock, graph=graph_of(store), owners=owners)


def kept(
    store: Store,
    claim: str,
    *,
    author: Author = CAROL,
    scope: Scope = PLATFORM,
    status: Status = Status.ACTIVE,
) -> Item:
    """The author's item with `claim` in `scope`, stored at `status` (a candidate through
    `put_candidate`, every other status through `insert`); the item as stored."""
    item = make_item(status, claim=claim, author=author, scope=scope)
    if status is Status.CANDIDATE:
        store.put_candidate(item)
    else:
        store.insert([item], actor="seed")
    stored = store.get(item.core.id, SOLO)
    assert stored is not None
    return stored


def blocked(store: Store, claim: str, author: Author, scope: Scope = PLATFORM) -> bool:
    """Whether a tombstone blocks `claim` in `scope` for `author` (or for every author)."""
    return tombstoned(store, make_item(claim=claim, author=author, scope=scope))


def snapshot(store: Store) -> object:
    """What an erasure of Carol touches, as the store holds it now: each of her items' id and
    status, her Person record and whether she is erased, her keys, each of her tokens'
    `revoked_at`, the votes on her items and every vote of hers, her notices (dismissed
    included), every message addressed to her, in every state, and whether a tombstone
    blocks each of her claims."""
    person_id = "p3"
    items = sorted(
        store.items_of_person(person_id, names=["Carol C."]), key=lambda item: item.core.id
    )
    tokens = store.list_tokens(person_id)
    principals = [
        person_id,
        f"agent:{person_id}",
        *(f"{prefix}:{token.token_id}" for token in tokens for prefix in ("agent", "bot")),
    ]
    return (
        [(item.core.id, item.status) for item in items],
        store.get_person(person_id),
        store.is_erased(person_id),
        store.list_keys(person_id),
        [(token.token_id, token.revoked_at) for token in tokens],
        [store.list_votes(item.core.id) for item in items],
        store.votes_of(principals, person_id=person_id),
        store.list_notices(person_id, include_dismissed=True),
        store.list_messages(recipient=person_id),
        [blocked(store, item.core.claim, item.core.author, item.core.scope) for item in items],
    )


class ErasingCompleter:
    """`inner`, except that its first `complete_json` calls `erase()` once before answering.

    It stands in for a path's model call, which runs outside any batch, so `erase` (a
    `forget_person`) lands between the path's first read and its write."""

    def __init__(self, inner: Completer, erase: Callable[[], object]) -> None:
        self._inner = inner
        self._erase = erase
        self._erased = False
        self.model_id: str = inner.model_id

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if not self._erased:
            self._erased = True
            self._erase()
        return self._inner.complete_json(prompt, schema)


class Contradicting:
    """A classify completer: every `Classification` is a contradiction, and no item answers a
    `QuestionMatch`, each with no usage. Any other schema is a test error."""

    model_id = "erasure-contradicting"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        title = schema.get("title")
        if title == "Classification":
            return Completion(data={"label": "contradicts"}, usage=Usage())
        if title == "QuestionMatch":
            return Completion(data={"answers": False, "confidence": 0.0}, usage=Usage())
        raise AssertionError(f"Contradicting answers no {title} schema")
