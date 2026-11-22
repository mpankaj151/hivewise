"""Test helpers every erasure test module shares (spec Erasure > `kb forget --person <id>`).

Carol (`CAROL`, p3, the person `speaker_persons()` gives the speaker name "Carol C.") is the
one erased. `SPOKEN` is an unlinked speaker recorded under that speaker name by a team
source, so an item of theirs is Carol's too (decision 2). `kept` stores an item as kept,
`blocked` asks whether a tombstone now blocks a claim for an author, and `context` is the
server-side context over the store's persons.
"""

from __future__ import annotations

from hivewise_core.ingest_context import IngestContext, tombstoned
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
