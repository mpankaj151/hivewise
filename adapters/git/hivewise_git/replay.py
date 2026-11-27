"""The rebase's pure half: a whole-file merge of two sides over their base, and the six rules
a merged state is checked against before the rebase commits it (decisions 25 and 26).

`merge_files` never merges a file's lines: a path both sides changed, each its own way, is a
`Conflict` (decision 25). `violations` reads three snapshots, the merged state and each side's
own, and names each rule the merged state breaks, so a record one side contributed cannot
bring back what the other side erased, forgot, tombstoned, revoked or narrowed. No git runs
here, and no error carries a record's text.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import blocks
from hivewise_core.records import (
    KeyRecord,
    Person,
    Tombstone,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import Author, Item, Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import StoreSnapshot, persons_named
from hivewise_git.repos import blob_id

Breach = Literal[
    "approver", "duplicate_id", "erased_person", "forgotten_item", "revoked_key", "tombstone"
]

# A record's key in each snapshot field `violations` compares: two sides hold a record "equal
# under the same key" when the key finds an equal record on both.
_KEYED: dict[str, Callable[[Any], object]] = {
    "items": lambda record: record.core.id,
    "keys": lambda record: record.key_id,
    "tokens": lambda record: record.token_id,
    "disputes": lambda record: record.id,
    "votes": lambda record: (record.item_id, record.principal.id),
    "notices": lambda record: record.id,
    "messages": lambda record: record.id,
    "source_states": lambda record: record.name,
}
_NOT_LIVE = frozenset({Status.CANDIDATE, Status.EXPIRED, Status.HELD})
_WAITING = frozenset({Status.CANDIDATE, Status.HELD})


class Conflict(Exception):
    """Both sides changed one path, each its own way. It carries nothing."""


@dataclass(frozen=True)
class Merged:
    files: dict[str, str]  # tree path -> text, after the merge
    ours: frozenset[str]  # the paths ours changed since the base
    theirs: frozenset[str]


def _id(text: str | None) -> str | None:
    return None if text is None else blob_id(text.encode("utf-8"))


def merge_files(
    base: Mapping[str, str], ours: Mapping[str, str], theirs: Mapping[str, str]
) -> Merged:
    """The whole-file merge of `ours` and `theirs` (tree path -> text) over `base` (tree path
    -> blob id): for each path, with b, o and t its blob id on each side (None when absent),
    o == t keeps it, o == b takes theirs, t == b takes ours, and anything else raises
    `Conflict`. A path whose result is absent is left out."""
    files: dict[str, str] = {}
    changed_ours: set[str] = set()
    changed_theirs: set[str] = set()
    for path in sorted({*base, *ours, *theirs}):
        b, o, t = base.get(path), _id(ours.get(path)), _id(theirs.get(path))
        if o != b:
            changed_ours.add(path)
        if t != b:
            changed_theirs.add(path)
        if o == t or t == b:
            kept = ours.get(path)
        elif o == b:
            kept = theirs.get(path)
        else:
            raise Conflict
        if kept is not None:
            files[path] = kept
    return Merged(files, frozenset(changed_ours), frozenset(changed_theirs))


# --- violations -----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Side:
    """What side A contributed to the merged state, read against side B."""

    contributed: dict[str, list[Any]]  # snapshot field -> records B does not hold equal
    new_items: list[Item]  # contributed items whose id B holds no item for
    brought: list[Item]  # new items, and promotions or re-ingests of an item B holds
    entries: list[Any]  # new MergedSource entries of contributed items
    corroborations: list[Any]
    links: list[Any]
    answers: list[str]  # new proposed answers


def _by_key(records: Iterable[Any], key: Callable[[Any], object]) -> dict[object, Any]:
    return {key(record): record for record in records}


def _side(merged: StoreSnapshot, a: StoreSnapshot, b: StoreSnapshot) -> _Side:
    contributed: dict[str, list[Any]] = {}
    for field, key in _KEYED.items():
        held = _by_key(getattr(b, field), key)
        contributed[field] = [r for r in getattr(merged, field) if held.get(key(r)) != r]
    theirs = {item.core.id: item for item in b.items}
    mine = {item.core.id: item for item in a.items}
    new_items: list[Item] = []
    brought: list[Item] = []
    entries: list[Any] = []
    corroborations: list[Any] = []
    links: list[Any] = []
    answers: list[str] = []
    for item in contributed["items"]:
        other = theirs.get(item.core.id)
        if other is None:
            new_items.append(item)
            brought.append(item)
        else:
            own = mine.get(item.core.id, item)
            if own.status not in _NOT_LIVE and (
                other.status in _WAITING
                or other.ingested_at != item.ingested_at
                or other.core.approval != item.core.approval
            ):
                brought.append(item)
        held_entries = set() if other is None else {m.entry_id for m in other.merged_sources}
        held_corroborations = (
            set() if other is None else {c.entry_id for c in other.corroborated_by}
        )
        held_links = [] if other is None else other.links
        held_state = None if other is None else other.question_state
        held_answers = set() if held_state is None else set(held_state.proposed_answers)
        entries += [m for m in item.merged_sources if m.entry_id not in held_entries]
        corroborations += [c for c in item.corroborated_by if c.entry_id not in held_corroborations]
        links += [link for link in item.links if link not in held_links]
        if item.question_state is not None:
            answers += [x for x in item.question_state.proposed_answers if x not in held_answers]
    return _Side(contributed, new_items, brought, entries, corroborations, links, answers)


def _keys_of(author: Author) -> list[str | None]:
    return [*author_keys(author), None]


def _stones(
    secret: str, content: str, author: Author, unknown: Mapping[str, Tombstone]
) -> Iterator[Tombstone]:
    """Each stone of `unknown` (keyed_hash -> stone) under one of the author's keys."""
    for key in _keys_of(author):
        stone = unknown.get(keyed_hash(secret, content, key))
        if stone is not None:
            yield stone


def _revoked(a: StoreSnapshot, b: StoreSnapshot) -> dict[str, KeyRecord]:
    """The keys B holds revoked that A does not hold revoked, by key id."""
    revoked_on_a = {key.key_id for key in a.keys if key.revoked_at is not None}
    return {
        key.key_id: key
        for key in b.keys
        if key.revoked_at is not None and key.key_id not in revoked_on_a
    }


def _after(key: KeyRecord, at: datetime | None) -> bool:
    """Whether a record ingested at `at` is at or after the key's revocation, or after its
    compromise time when that is set."""
    if at is None or key.revoked_at is None:
        return False
    if at >= key.revoked_at:
        return True
    return key.compromised_since is not None and at > key.compromised_since


def _persons(snapshot: StoreSnapshot) -> dict[str, Person]:
    return {person.person_id: person for person in snapshot.persons}


def violations(
    merged: StoreSnapshot, ours: StoreSnapshot, theirs: StoreSnapshot, *, secret: str
) -> list[Breach]:
    """The rules of decision 26 the merged state breaks, sorted, each word once; [] when it
    breaks none. Each rule is read for (A, B) in ((ours, theirs), (theirs, ours)): whether a
    record A contributed (one of `merged` that B does not hold equal under the same key)
    brings back what B erased, tombstoned, forgot, revoked or narrowed. Audit rows and
    needs-review chunks are never read (ruling M5b2b-R4-2)."""
    found: set[Breach] = set()
    graph: ScopeGraph | None = None
    try:
        graph = ScopeGraph.from_persons(merged.persons)
    except ConfigError:
        found.add("approver")  # the merged persons put one team in two orgs
    sides = {
        "ours": _side(merged, ours, theirs),
        "theirs": _side(merged, theirs, ours),
    }
    for (name, a, b), other in (
        (("ours", ours, theirs), "theirs"),
        (("theirs", theirs, ours), "ours"),
    ):
        side = sides[name]
        found |= _breaches(side, sides[other], a, b, graph, secret)
    return sorted(found)


def _breaches(
    side: _Side,
    other: _Side,
    a: StoreSnapshot,
    b: StoreSnapshot,
    graph: ScopeGraph | None,
    secret: str,
) -> set[Breach]:
    found: set[Breach] = set()
    contributed = side.contributed

    # erased_person: a record A contributed names an id B erased and A did not.
    erased = set(b.erased) - set(a.erased)
    if erased and any(
        persons_named(record) & erased for records in contributed.values() for record in records
    ):
        found.add("erased_person")

    # tombstone: B's stones A lacks, against what A brought in and A's new entries.
    known = {stone.keyed_hash for stone in a.tombstones}
    unknown = {stone.keyed_hash: stone for stone in b.tombstones if stone.keyed_hash not in known}
    if any(
        blocks(stone, item)
        for item in side.brought
        for stone in _stones(secret, item.content_hash, item.core.author, unknown)
    ) or any(
        stone.kind is TombstoneKind.FORGET or entry.source.captured_at < stone.time
        for entry in side.entries
        for stone in _stones(secret, entry.content_hash, entry.author, unknown)
    ):
        found.add("tombstone")

    # revoked_key: signed by a key B revoked and A did not, at or after its revocation.
    revoked = _revoked(a, b)
    signed = [
        (item.signer_key_id, item.ingested_at)
        for item in side.brought
        if item.status is not Status.HELD
    ]
    signed += [(entry.signer_key_id, entry.ingested_at) for entry in side.entries]
    signed += [(c.signer_key_id, c.ingested_at) for c in side.corroborations]
    if any(
        key_id is not None and key_id in revoked and _after(revoked[key_id], at)
        for key_id, at in signed
    ):
        found.add("revoked_key")

    # approver: approved by a person whose record B changed or lacks, who no longer reads
    # the item's scope.
    if graph is not None:
        mine, theirs = _persons(a), _persons(b)
        changed = {pid for pid in mine.keys() | theirs.keys() if mine.get(pid) != theirs.get(pid)}
        if any(
            item.core.approval is not None
            and item.core.approval.approver in changed
            and not graph.can_read(item.core.approval.approver, str(item.core.scope))
            for item in side.brought
        ):
            found.add("approver")

    # duplicate_id: a new item of A whose id is the item id of a new entry of B.
    merged_ids = {entry.item_id for entry in other.entries}
    if any(item.core.id in merged_ids for item in side.new_items):
        found.add("duplicate_id")

    # forgotten_item (ruling M5b2b-R4-1): a record A contributed naming an item B forgot.
    forgotten = {stone.item_id for stone in unknown.values()}
    named: list[str | None] = []
    named += [vote.item_id for vote in contributed["votes"]]
    for dispute in contributed["disputes"]:
        named += [*dispute.item_ids, dispute.ruling_id]
    named += [notice.item_id for notice in contributed["notices"]]
    for message in contributed["messages"]:
        named += [message.item_id, *message.included]
    named += [entry.item_id for entry in side.entries]
    named += [link.to_id for link in side.links]
    named += side.answers
    if forgotten.intersection(named):
        found.add("forgotten_item")
    return found
