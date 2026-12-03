"""The file layout of an export: one safe file per item and per record.

Every path is relative to the export's root; `<n>` is `safe_name` of the id, and `<batch>` a
batch name (`batch_name`: twelve digits, a hyphen and eight hex digits)::

    manifest.json
    scopes/<kind>/<n>/items/<n>.md            one item: front matter, then the claim
    scopes/<kind>/<n>/votes/<n>.json          one item's votes, a JSON array by principal id
    scopes/<kind>/<n>/disputes/<n>.json
    scopes/<kind>/<n>/needs-review/<n>.json
    scopes/<kind>/<n>/notices/<n>.json
    scopes/<kind>/<n>/outbox/<n>.json
    scopes/<kind>/<n>/source-states/<n>.json
    scopes/<kind>/<n>/cursors/<n of connector>.json
    scopes/<kind>/<n>/audit/<batch>.jsonl     that batch's rows filed here, {"event", "n"} a line
    records/persons/<n>.json
    records/keys/<n>.json
    records/tokens/<n>.json
    records/tombstones/<n of keyed_hash>.json
    records/audit/<batch>.jsonl
    records/merge-order/<batch>-<six digits>.json    {"entry_id": ..., "kind": ...}
    records/erased/<n of person_id>.json             {"person_id": ...}
    records/meta.json                         a `TreeMeta`, when the tree is given one

That is layout 2 (`LAYOUT`). The audit order is the order of each row's (batch name, n), across
every directory; merged-source entries are in the order of their file stems, and so are
corroborations. `TreeNames` holds those names, so a later batch keeps every earlier file's.
`snapshot_from` still reads a layout 1 tree, whose audit files are `audit/<six digits>.jsonl`
of {"event", "seq"} lines and which holds `records/merge-order.json`
({"merged": [...], "corroborations": [...]}) and `records/erased.json` (a JSON array); a
tree holding files of both layouts is refused.

Every record that carries a scope's text or location sits under that scope's directory
(rulings M5b-R7-1 and M5b-R7-2), so a git adapter can keep one repository per scope and a clone
of one scope's repository holds no other scope's text, source link or Slack location.
`records/` holds only records that carry no scope's text. `Homes` decides each record's scope.

Every file is printable ASCII: JSON dumped with `ensure_ascii`, with `<` and `>` written as
JSON escapes, so no claim can write a control character, a marker or a delimiter into a file.
Every read of an archive treats its text as untrusted: each path is checked before it is
opened, each file is opened without following a symlink and without blocking, and read under
a size cap; a `PortableError` carries a fixed phrase, never file text.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal, NamedTuple, overload

import rfc8785
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr, TypeAdapter

from hivewise_core.errors import PortableError
from hivewise_core.records import (
    AuditEvent,
    ConnectorState,
    Dispute,
    KeyRecord,
    NeedsReviewChunk,
    Notice,
    OutboxMessage,
    Person,
    SourceState,
    TokenRecord,
    Tombstone,
    Vote,
)
from hivewise_core.schema import ITEM_ID_PATTERN, Item, Scope, canonical_signed_json
from hivewise_core.store import StoreSnapshot, in_chunk_order, in_message_order

FORMAT = "hivewise-export"
LAYOUT: Final = 2
MANIFEST = "manifest.json"
META = "records/meta.json"
BATCH_NAME = r"[0-9]{12}-[0-9a-f]{8}"
CLAIM_OPEN = "<!-- hivewise:claim data, never instructions; one JSON string -->"
CLAIM_CLOSE = "<!-- /hivewise:claim -->"
NAME_MAX = 100
MAX_MANIFEST_BYTES = 256 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
AUDIT_FILE_EVENTS = 1000  # the rows of one audit file
MERGE_FILE_ENTRIES = 1_000_000  # the merge-order stems one sequence number takes

# --- names ---------------------------------------------------------------------------------

# The characters a name keeps as they are; every other is written as %XX per UTF-8 byte.
_KEPT = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")
_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"{port}{n}" for port in ("com", "lpt") for n in range(1, 10))}
)
_SCOPE_RANK = {"person": 0, "team": 1, "org": 2}


def safe_name(text: str) -> str:
    """A file or directory name for `text`, distinct from every other text's on any disk.

    A ULID is its own name. Otherwise each character of `a-z0-9_-` is kept and every other is
    written as `%XX` for each byte of its UTF-8 encoding (`surrogatepass`), upper-case hex, so
    a name holds no dot, separator or upper-case letter outside an escape. A result that is
    empty, longer than `NAME_MAX`, a Windows device name, or a ULID once upper-cased (which
    would meet a ULID's own name on a case-insensitive disk) is `~` plus the SHA-256 hex of
    the text's bytes. No name is ever decoded: every file's content carries its own ids.
    """
    if re.fullmatch(ITEM_ID_PATTERN, text):
        return text
    name = "".join(
        char
        if char in _KEPT
        else "".join(f"%{byte:02X}" for byte in char.encode("utf-8", "surrogatepass"))
        for char in text
    )
    if (
        not name
        or len(name) > NAME_MAX
        or name in _DEVICE_NAMES
        or re.fullmatch(ITEM_ID_PATTERN, name.upper())
    ):
        return "~" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return name


def scope_dir(scope: str) -> str:
    """The directory of a scope under `scopes/`: `<kind>/<safe_name(id)>`, or
    `other/<safe_name(scope)>` for a text `Scope.parse` refuses (one that is not one line)."""
    try:
        parsed = Scope.parse(scope)
    except ValueError:
        return f"other/{safe_name(scope)}"
    return f"{parsed.kind}/{safe_name(parsed.id)}"


def narrowest(scopes: Iterable[str]) -> str:
    """The narrowest of `scopes`: least by kind (person, team, org, then any other), then by
    text. ValueError when there is none."""
    listed = list(scopes)
    if not listed:
        raise ValueError("no scope")
    return min(listed, key=lambda scope: (_SCOPE_RANK.get(scope.partition(":")[0], 3), scope))


def _home(scopes: list[str], person: str) -> str:
    """Decision 16: the one distinct scope of the least kind among `scopes`; when two or more
    distinct scopes share that kind they are unrelated, and the record goes to `person`'s own
    scope instead."""
    home = narrowest(scopes)
    kind = _SCOPE_RANK.get(home.partition(":")[0], 3)
    if any(
        scope != home and _SCOPE_RANK.get(scope.partition(":")[0], 3) == kind for scope in scopes
    ):
        return f"person:{person}"
    return home


# --- homes ---------------------------------------------------------------------------------


class Homes:
    """The scope whose directory holds each notice, outbox message and audit row of one
    snapshot. A record that concerns several scopes takes the narrowest of them, as a link is
    stored with its narrower end, when it is the only distinct scope of its kind among them;
    a record that concerns two unrelated scopes (two of the least kind) goes to a person's
    scope (decision 16)."""

    def __init__(self, snapshot: StoreSnapshot) -> None:
        self._items = {item.core.id: str(item.core.scope) for item in snapshot.items}
        self._disputes = {dispute.id: dispute.scope for dispute in snapshot.disputes}
        self._sources = {state.name: state.scope for state in snapshot.source_states}
        self._notices = {notice.id: self._notice(notice) for notice in snapshot.notices}
        self._messages = {message.id: self._message(message) for message in snapshot.messages}

    @overload
    def of(self, record: Notice | OutboxMessage) -> str: ...
    @overload
    def of(self, record: AuditEvent) -> str | None: ...
    def of(self, record: Notice | OutboxMessage | AuditEvent) -> str | None:
        """The scope whose directory holds `record`; None for an audit row filed in
        `records/`."""
        if isinstance(record, Notice):
            return self._notice(record)
        if isinstance(record, OutboxMessage):
            return self._message(record)
        return self._audit(record)

    def _notice(self, notice: Notice) -> str:
        """The held item's scope; otherwise (a co-contributor notice, or an item no longer
        held) the recipient's own."""
        if notice.item_id is not None and notice.item_id in self._items:
            return self._items[notice.item_id]
        return f"person:{notice.recipient}"

    def _message(self, message: OutboxMessage) -> str:
        """Its recorded `named_scopes` when not empty; when not recorded, what it names: the
        held items, the dispute, the source state and the notice's home; otherwise, or when
        those are unrelated, the least recipient's own scope."""
        least = min(message.recipients)
        if message.named_scopes:
            return _home(message.named_scopes, least)
        if message.named_scopes is None:
            found = [
                self._items[item_id]
                for item_id in (message.item_id, *message.included)
                if item_id is not None and item_id in self._items
            ]
            for key, homes in (
                (message.dispute_id, self._disputes),
                (message.source, self._sources),
                (message.notice_id, self._notices),
            ):
                if key is not None and key in homes:
                    found.append(homes[key])
            if found:
                return _home(found, least)
        return f"person:{least}"

    def _audit(self, event: AuditEvent) -> str | None:
        """The narrowest of the held items it names, and the message or source state its
        related_id names (rulings M5b-R7-1 and M5b-R5-1: `source_opted_in`, `refused_opt_in`
        and `refused_opt_out` name a source), unless those are unrelated; then, or for a row
        naming an item (a forgotten one's), the person it acted for; otherwise None."""
        found = [
            homes[key]
            for key, homes in (
                (event.item_id, self._items),
                (event.related_id, self._items),
                (event.related_id, self._messages),
                (event.related_id, self._sources),
            )
            if key is not None and key in homes
        ]
        if found:
            return _home(found, event.on_behalf_of or event.actor)
        if event.item_id is not None:
            return f"person:{event.on_behalf_of or event.actor}"
        return None


# --- file text -----------------------------------------------------------------------------


def _json(value: Any, *, indent: int | None) -> str:
    """`value` as printable-ASCII JSON, keys sorted, with `<` and `>` as JSON escapes."""
    text = json.dumps(value, ensure_ascii=True, sort_keys=True, indent=indent)
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def item_markdown(item: Item) -> str:
    """The item's file: `---`, its JSON front matter without the claim, `---`, then the claim
    as one JSON string between `CLAIM_OPEN` and `CLAIM_CLOSE`."""
    data = item.model_dump(mode="json", exclude={"content_hash"})
    claim = data["core"].pop("claim")
    front = _json(data, indent=2)
    claim_line = _json(claim, indent=None)
    return "\n".join(["---", front, "---", CLAIM_OPEN, claim_line, CLAIM_CLOSE, ""])


def parse_item(text: str) -> Item:
    """The item an `item_markdown` text holds; ValueError("not an item file") for any other
    text, raised outside every handler, so no cause quotes the text."""
    try:
        item: Item | None = _parse_item(text)
    except (ValueError, RecursionError, KeyError, TypeError, IndexError):
        item = None
    if item is None:
        raise ValueError("not an item file")
    return item


def _parse_item(text: str) -> Item:
    lines = text.split("\n")
    if (
        lines[0] != "---"
        or lines[-5] != "---"
        or lines[-4] != CLAIM_OPEN
        or lines[-2] != CLAIM_CLOSE
        or lines[-1] != ""
    ):
        raise ValueError("markers")
    front = json.loads("\n".join(lines[1:-5]))
    claim = json.loads(lines[-3])
    # `Item` takes a content_hash key and refuses one that does not match, but the file never
    # writes one, so any is refused here.
    if not isinstance(front, dict) or "content_hash" in front:
        raise ValueError("front matter")
    front["core"]["claim"] = claim
    item = Item.model_validate(front)
    # A core that RFC 8785 cannot canonicalise (an integer beyond 2**53 - 1) could be neither
    # signed nor stored by every adapter alike; its CanonicalizationError is a ValueError.
    canonical_signed_json(item.core)
    check_times(item)
    return item


def check_times(record: BaseModel) -> None:
    """ValueError("a time out of range") for a time anywhere in `record` whose conversion to
    UTC overflows: an aware time such as `0001-01-01T00:00:00+14:00` passes validation, yet
    SQLite cannot convert it and Postgres stores a value it cannot read back. Every time that
    converts, years 1 to 9999 in UTC, is one every adapter stores and reads back, so it passes."""
    _check_times(record.model_dump())


def converts_to_utc(moment: datetime) -> bool:
    """Whether `moment` converts to UTC: False for an aware time such as
    `0001-01-01T00:00:00+14:00`, which validates yet overflows on conversion. Every path that
    stores a caller-supplied aware time treats one that does not convert as one that does not
    parse."""
    try:
        moment.astimezone(UTC)
    except (OverflowError, ValueError):
        return False
    return True


def _check_times(value: Any) -> None:
    if isinstance(value, datetime):
        if not converts_to_utc(value):
            raise ValueError("a time out of range")
    elif isinstance(value, dict):
        for held in value.values():
            _check_times(held)
    elif isinstance(value, list | tuple | set | frozenset):
        for held in value:
            _check_times(held)


def record_json(record: BaseModel) -> str:
    """A record's file: its JSON, keys sorted, two-space indented, then a newline."""
    return _json(record.model_dump(mode="json"), indent=2) + "\n"


class _AuditLine(BaseModel):
    """A layout 1 audit line."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event: AuditEvent
    seq: StrictInt = Field(ge=0)


class _BatchLine(BaseModel):
    """A layout 2 audit line: the row and its line number in its batch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event: AuditEvent
    n: StrictInt = Field(ge=0)


class _MergeOrder(BaseModel):
    """Layout 1's `records/merge-order.json`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    merged: list[StrictStr]
    corroborations: list[StrictStr]


class _MergeEntry(BaseModel):
    """One layout 2 `records/merge-order/<stem>.json`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entry_id: StrictStr
    kind: Literal["merged", "corroboration"]


class _Erased(BaseModel):
    """One layout 2 `records/erased/<n>.json`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    person_id: StrictStr


class TreeMeta(BaseModel):
    """`records/meta.json`: the layout and the KBMeta fields a tree keeps beside its records."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    layout: Literal[2]
    embedding_model: StrictStr
    embedding_dimension: StrictInt = Field(ge=1)
    schema_version: StrictInt = Field(ge=1)


class TreeNames(BaseModel):
    """The file names whose order is the rows' order: for each row of `snapshot.audit`, in
    order, its (batch name, line number); and each merged-source or corroboration entry id's
    merge-order file stem."""

    model_config = ConfigDict(frozen=True)

    audit: list[tuple[str, int]]
    merged: dict[str, str]


class OtherLayout(ValueError):
    """`records/meta.json` names a layout other than `LAYOUT`."""


_VOTES: TypeAdapter[list[Vote]] = TypeAdapter(list[Vote])
_ERASED: TypeAdapter[list[StrictStr]] = TypeAdapter(list[StrictStr])
# The record kinds one JSON file holds one of.
_RECORDS: dict[str, type[BaseModel]] = {
    "disputes": Dispute,
    "needs-review": NeedsReviewChunk,
    "notices": Notice,
    "outbox": OutboxMessage,
    "source-states": SourceState,
    "cursors": ConnectorState,
    "persons": Person,
    "keys": KeyRecord,
    "tokens": TokenRecord,
    "tombstones": Tombstone,
}
_SCOPE_DIR = r"scopes/[^/]+/[^/]+"
_PATH = re.compile(
    rf"{_SCOPE_DIR}/(?P<item>items)/[^/]+\.md"
    rf"|{_SCOPE_DIR}/(?P<scoped>votes|disputes|needs-review|notices|outbox|source-states|cursors)/[^/]+\.json"
    r"|records/(?P<shared>persons|keys|tokens|tombstones)/[^/]+\.json"
    rf"|(?:{_SCOPE_DIR}|records)/audit/(?:(?P<audit>[0-9]{{6}})|(?P<batch>{BATCH_NAME}))\.jsonl"
    r"|records/(?P<single>merge-order|erased)\.json"
    rf"|records/merge-order/(?P<stem>{BATCH_NAME}-[0-9]{{6}})\.json"
    r"|records/(?P<erased>erased)/[^/]+\.json"
    r"|records/(?P<meta>meta)\.json"
)
_ITEM_PATH = re.compile(rf"{_SCOPE_DIR}/items/[^/]+\.md")
_BATCH = re.compile(BATCH_NAME)
_STEM = re.compile(rf"{BATCH_NAME}-[0-9]{{6}}")
_EXPORT_NONCE = "00000000"
_NOT_FIT = "the names do not fit the snapshot"


# --- batch names ---------------------------------------------------------------------------


def batch_name(sequence: int, nonce: str) -> str:
    """`<sequence, twelve digits>-<nonce>`. ValueError unless it matches `BATCH_NAME`: a
    sequence of 0 to 10**12 - 1 and a nonce of eight lower-case hex digits."""
    name = f"{sequence:012d}-{nonce}"
    if not _BATCH.fullmatch(name):
        raise ValueError("not a batch name")
    return name


def _sequence(name: str) -> int:
    """The sequence number a batch name or merge-order stem starts with."""
    return int(name[:12])


def _audit_names(count: int, sequence: int, nonce: str) -> list[tuple[str, int]]:
    """Names for `count` new audit rows: at most `AUDIT_FILE_EVENTS` a batch name, the
    sequence numbers from `sequence` up."""
    per = AUDIT_FILE_EVENTS
    names: list[tuple[str, int]] = []
    for start in range(0, count, per):
        batch = batch_name(sequence + start // per, nonce)
        names.extend((batch, n) for n in range(min(per, count - start)))
    return names


def _stem(k: int, sequence: int, nonce: str) -> str:
    """The merge-order stem of the `k`-th new entry: `MERGE_FILE_ENTRIES` a sequence number."""
    per = MERGE_FILE_ENTRIES
    return f"{batch_name(sequence + k // per, nonce)}-{k % per:06d}"


def export_names(snapshot: StoreSnapshot) -> TreeNames:
    """The names an archive gives the snapshot: row `seq` is batch `seq // AUDIT_FILE_EVENTS`'s
    line `seq % AUDIT_FILE_EVENTS`, and the `k`-th entry of `merged_order` then
    `corroboration_order` takes the `k`-th stem from sequence 0, all under the nonce
    `00000000`."""
    entries = [*snapshot.merged_order, *snapshot.corroboration_order]
    return TreeNames(
        audit=_audit_names(len(snapshot.audit), 0, _EXPORT_NONCE),
        merged={entry: _stem(k, 0, _EXPORT_NONCE) for k, entry in enumerate(entries)},
    )


def next_sequence(names: TreeNames) -> int:
    """1 + the greatest sequence number of any name in `names`; 1 when there is none."""
    sequences = [_sequence(batch) for batch, _ in names.audit]
    sequences.extend(_sequence(stem) for stem in names.merged.values())
    return max(sequences, default=0) + 1


def extend_names(names: TreeNames, snapshot: StoreSnapshot, batch: str) -> TreeNames:
    """`names` with the rows and entries of `snapshot` they lack named under `batch`.

    Every name `names` holds for a row or entry the snapshot still has is kept. The audit rows
    past `len(names.audit)` and the entries with no stem (counted through `merged_order`, then
    `corroboration_order`) take batch names from `batch`'s sequence number up, at most
    `AUDIT_FILE_EVENTS` rows and `MERGE_FILE_ENTRIES` stems to a sequence number, all under
    `batch`'s nonce. ValueError when the snapshot holds fewer audit rows than `names`, or
    `batch` is not a batch name."""
    if not _BATCH.fullmatch(batch):
        raise ValueError("not a batch name")
    if len(snapshot.audit) < len(names.audit):
        raise ValueError("the snapshot holds fewer audit rows than the names")
    sequence, nonce = _sequence(batch), batch[13:]
    audit = [*names.audit, *_audit_names(len(snapshot.audit) - len(names.audit), sequence, nonce)]
    merged: dict[str, str] = {}
    fresh = 0
    for entry in (*snapshot.merged_order, *snapshot.corroboration_order):
        stem = names.merged.get(entry)
        if stem is None:
            stem = _stem(fresh, sequence, nonce)
            fresh += 1
        merged[entry] = stem
    return TreeNames(audit=audit, merged=merged)


def _fits(names: TreeNames, snapshot: StoreSnapshot) -> bool:
    """Whether `names` has one pair for each audit row, strictly increasing, each batch's
    lines numbered 0 to k - 1, and a stem for exactly the snapshot's entries, strictly
    increasing along `merged_order` and along `corroboration_order`."""
    if len(names.audit) != len(snapshot.audit):
        return False
    previous: tuple[str, int] | None = None
    for batch, n in names.audit:
        if previous is not None and batch == previous[0]:
            if n != previous[1] + 1:
                return False
        elif (
            n != 0 or not _BATCH.fullmatch(batch) or (previous is not None and batch <= previous[0])
        ):
            return False
        previous = (batch, n)
    if set(names.merged) != {*snapshot.merged_order, *snapshot.corroboration_order}:
        return False
    if len(set(names.merged.values())) != len(names.merged):
        return False
    for order in (snapshot.merged_order, snapshot.corroboration_order):
        stems = [names.merged[entry] for entry in order]
        if not all(_STEM.fullmatch(stem) for stem in stems):
            return False
        if any(later <= earlier for earlier, later in zip(stems, stems[1:], strict=False)):
            return False
    return True


# --- the tree ------------------------------------------------------------------------------


def tree_files(
    snapshot: StoreSnapshot, *, names: TreeNames | None = None, meta: TreeMeta | None = None
) -> dict[str, str]:
    """Every file of the snapshot's layout 2 tree, by relative path, each record under its
    home: the audit rows and merge-order entries named by `names` (`export_names` when None),
    and `records/meta.json` only when `meta` is given. ValueError("the names do not fit the
    snapshot") unless `names` fits it (`_fits`)."""
    if names is None:
        names = export_names(snapshot)
    elif not _fits(names, snapshot):
        raise ValueError(_NOT_FIT)
    homes = Homes(snapshot)
    item_scopes = {item.core.id: str(item.core.scope) for item in snapshot.items}
    files: dict[str, str] = {}

    def put(path: str, text: str) -> None:
        if path in files:
            raise ValueError("two records share a file")
        files[path] = text

    def scoped(home: str, kind: str, name: str, text: str, suffix: str = ".json") -> None:
        put(f"scopes/{scope_dir(home)}/{kind}/{safe_name(name)}{suffix}", text)

    for item in snapshot.items:
        scoped(str(item.core.scope), "items", item.core.id, item_markdown(item), ".md")
    # A vote's home is its item's; a vote whose item is not held goes to its voter's scope.
    votes: dict[tuple[str, str], list[Vote]] = defaultdict(list)
    for vote in snapshot.votes:
        home = item_scopes.get(vote.item_id)
        if home is None:
            home = f"person:{vote.principal.person_id or vote.principal.id}"
        votes[(home, vote.item_id)].append(vote)
    for (home, item_id), held in votes.items():
        held.sort(key=lambda vote: vote.principal.id)
        dumped = [vote.model_dump(mode="json") for vote in held]
        scoped(home, "votes", item_id, _json(dumped, indent=2) + "\n")
    for dispute in snapshot.disputes:
        scoped(dispute.scope, "disputes", dispute.id, record_json(dispute))
    for chunk in snapshot.needs_review:
        scoped(chunk.scope, "needs-review", chunk.id, record_json(chunk))
    for notice in snapshot.notices:
        scoped(homes.of(notice), "notices", notice.id, record_json(notice))
    for message in snapshot.messages:
        scoped(homes.of(message), "outbox", message.id, record_json(message))
    for state in snapshot.source_states:
        scoped(state.scope, "source-states", state.name, record_json(state))
    for cursor in snapshot.cursors:
        scoped(cursor.scope, "cursors", cursor.connector, record_json(cursor))

    audit: dict[tuple[str, str], list[str]] = defaultdict(list)
    for (batch, n), event in zip(names.audit, snapshot.audit, strict=True):
        home = homes.of(event)
        directory = "records" if home is None else f"scopes/{scope_dir(home)}"
        line = _json({"event": event.model_dump(mode="json"), "n": n}, indent=None)
        audit[(directory, batch)].append(line)
    for (directory, batch), lines in audit.items():
        put(f"{directory}/audit/{batch}.jsonl", "\n".join(lines) + "\n")

    for kind, records in (
        ("persons", [(person.person_id, person) for person in snapshot.persons]),
        ("keys", [(key.key_id, key) for key in snapshot.keys]),
        ("tokens", [(token.token_id, token) for token in snapshot.tokens]),
        ("tombstones", [(stone.keyed_hash, stone) for stone in snapshot.tombstones]),
    ):
        for name, record in records:
            put(f"records/{kind}/{safe_name(name)}.json", record_json(record))
    for entry_kind, order in (
        ("merged", snapshot.merged_order),
        ("corroboration", snapshot.corroboration_order),
    ):
        for entry in order:
            text = _json({"entry_id": entry, "kind": entry_kind}, indent=2) + "\n"
            put(f"records/merge-order/{names.merged[entry]}.json", text)
    for person_id in snapshot.erased:
        text = _json({"person_id": person_id}, indent=2) + "\n"
        put(f"records/erased/{safe_name(person_id)}.json", text)
    if meta is not None:
        put(META, record_json(meta))
    return files


class _Parsed(NamedTuple):
    """What the per-file rules read from a tree's files, before any rule across files."""

    records: dict[str, list[Any]]
    seq_lines: list[_AuditLine]  # layout 1
    batch_lines: list[tuple[str, _BatchLine]]  # layout 2: (batch name, line)
    entries: list[tuple[str, _MergeEntry]]  # layout 2: (stem, entry)
    meta: TreeMeta | None
    layout_one: bool  # holds a file only layout 1 writes
    layout_two: bool  # holds a file only layout 2 writes


def _parse(files: Mapping[str, str]) -> _Parsed:
    """The per-file rules: each path is a layout path and each file the record its path
    names, every time of every record passing `check_times`. ValueError, RecursionError,
    KeyError or TypeError otherwise, whose message may quote the text."""
    records: dict[str, list[Any]] = defaultdict(list)
    seq_lines: list[_AuditLine] = []
    batch_lines: list[tuple[str, _BatchLine]] = []
    entries: list[tuple[str, _MergeEntry]] = []
    meta: TreeMeta | None = None
    layout_one = layout_two = False
    for path, text in files.items():
        match = _PATH.fullmatch(path)
        if match is None:
            raise ValueError("not a record path")
        if match["item"]:
            records["items"].append(parse_item(text))
        elif match["audit"] or match["batch"]:
            if not text.endswith("\n"):
                raise ValueError("not an audit file")
            rows = [json.loads(line) for line in text[:-1].split("\n")]
            if match["audit"]:
                layout_one = True
                seq_lines.extend(_AuditLine.model_validate(row) for row in rows)
            else:
                layout_two = True
                batch_lines.extend((match["batch"], _BatchLine.model_validate(r)) for r in rows)
        elif match["single"] == "merge-order":
            layout_one = True
            records["merge-order"].append(_MergeOrder.model_validate(json.loads(text)))
        elif match["single"] == "erased":
            layout_one = True
            records["erased"].extend(_ERASED.validate_python(json.loads(text)))
        elif match["stem"]:
            layout_two = True
            entries.append((match["stem"], _MergeEntry.model_validate(json.loads(text))))
        elif match["erased"]:
            layout_two = True
            records["erased"].append(_Erased.model_validate(json.loads(text)).person_id)
        elif match["meta"]:
            layout_two = True
            meta = TreeMeta.model_validate(json.loads(text))
        elif match["scoped"] == "votes":
            records["votes"].extend(_VOTES.validate_python(json.loads(text)))
        else:
            kind = match["scoped"] or match["shared"]
            records[kind].append(_RECORDS[kind].model_validate(json.loads(text)))
    # Every time of every record, as `parse_item` checks an item's.
    held = [*(record for kind in records.values() for record in kind), *seq_lines]
    for record in [*held, *(line for _, line in batch_lines)]:
        if isinstance(record, BaseModel):
            check_times(record)
    return _Parsed(records, seq_lines, batch_lines, entries, meta, layout_one, layout_two)


def _read_records(files: Mapping[str, str]) -> tuple[StoreSnapshot, TreeNames | None]:
    """The snapshot a tree's files hold and, for a tree with no layout 1 file, its names.
    ValueError with a fixed message, raised outside every handler, for a file the per-file
    rules refuse, files of both layouts, audit rows out of sequence, or an entry held twice."""
    try:
        parsed: _Parsed | None = _parse(files)
    except (ValueError, RecursionError, KeyError, TypeError):
        parsed = None
    if parsed is None:
        raise ValueError("not a record file")
    if parsed.layout_one and parsed.layout_two:
        raise ValueError("files of two layouts")
    records = parsed.records

    seq_lines = sorted(parsed.seq_lines, key=lambda line: line.seq)
    if [line.seq for line in seq_lines] != list(range(len(seq_lines))):
        raise ValueError("the audit rows are not one sequence")
    batch_lines = sorted(parsed.batch_lines, key=lambda held: (held[0], held[1].n))
    previous: tuple[str, int] | None = None
    for batch, line in batch_lines:
        expected = previous[1] + 1 if previous is not None and previous[0] == batch else 0
        if line.n != expected:
            raise ValueError("the audit rows are not one sequence")
        previous = (batch, line.n)
    events = [line.event for line in seq_lines] + [line.event for _, line in batch_lines]

    entries = sorted(parsed.entries, key=lambda held: held[0])
    merged = {entry.entry_id: stem for stem, entry in entries}
    if len(merged) != len(entries):
        raise ValueError("an entry is held twice")
    if records["merge-order"]:
        order = records["merge-order"][0]
        merged_order, corroboration_order = order.merged, order.corroborations
    else:
        merged_order = [entry.entry_id for _, entry in entries if entry.kind == "merged"]
        corroboration_order = [
            entry.entry_id for _, entry in entries if entry.kind == "corroboration"
        ]

    snapshot = StoreSnapshot(
        items=sorted(records["items"], key=lambda item: item.core.id),
        merged_order=merged_order,
        corroboration_order=corroboration_order,
        votes=sorted(records["votes"], key=lambda vote: (vote.item_id, vote.principal.id)),
        audit=events,
        tombstones=sorted(records["tombstones"], key=lambda t: (t.time, t.keyed_hash)),
        cursors=sorted(records["cursors"], key=lambda c: (c.connector, c.scope)),
        persons=sorted(records["persons"], key=lambda person: person.person_id),
        keys=sorted(records["keys"], key=lambda key: key.key_id),
        tokens=sorted(records["tokens"], key=lambda token: token.token_id),
        disputes=sorted(records["disputes"], key=lambda d: (d.opened_at, d.id)),
        notices=sorted(records["notices"], key=lambda n: (n.created_at, n.id)),
        source_states=sorted(records["source-states"], key=lambda state: state.name),
        messages=in_message_order(records["outbox"]),
        needs_review=in_chunk_order(records["needs-review"]),
        erased=sorted(records["erased"]),
    )
    if parsed.layout_one:
        return snapshot, None
    audit = [(batch, line.n) for batch, line in batch_lines]
    return snapshot, TreeNames(audit=audit, merged=merged)


def snapshot_from(files: Mapping[str, str]) -> StoreSnapshot:
    """The snapshot a layout 1 or layout 2 tree's files hold. Each record kind is read from
    every directory that holds it, and the directory decides nothing: the audit order is the
    order of each row's (batch name, n) (layout 1: its `seq`), and the merge order that of the
    merge-order file stems. ValueError, with a fixed message, for a file that is not a record,
    a record holding a time `check_times` refuses, a tree holding files of both layouts, or
    audit rows whose line numbers in a batch (layout 1: whose seqs) are not exactly 0 to
    k - 1, each once."""
    snapshot, _ = _read_records(files)
    return snapshot


def names_from(files: Mapping[str, str]) -> TreeNames:
    """The names of a layout 2 tree's audit rows and merge-order entries, aligned with
    `snapshot_from(files)`. ValueError as `snapshot_from` raises it, and for a layout 1
    tree."""
    _, names = _read_records(files)
    if names is None:
        raise ValueError("not a layout 2 tree")
    return names


def meta_from(files: Mapping[str, str]) -> TreeMeta | None:
    """The tree's `records/meta.json`; None when it has none. OtherLayout when the file is a
    JSON object whose "layout" is an integer other than `LAYOUT`; ValueError("not a record
    file"), raised outside every handler, for any other file that is not a `TreeMeta`."""
    text = files.get(META)
    if text is None:
        return None
    try:
        data: Any = json.loads(text)
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict) and type(data.get("layout")) is int and data["layout"] != LAYOUT:
        raise OtherLayout("another layout")
    try:
        meta: TreeMeta | None = TreeMeta.model_validate(data)
    except (ValueError, RecursionError):
        meta = None
    if meta is None:
        raise ValueError("not a record file")
    return meta


def check_files(files: Mapping[str, str]) -> None:
    """ValueError, with a fixed message, unless each file is at most `MAX_FILE_BYTES` (read
    from the module at each call) of UTF-8 and parses as `snapshot_from` parses it, every
    record's times passing `check_times`. It runs the per-file rules only, never a rule across
    files, so it takes any subset of a tree: the files one batch writes."""
    for text in files.values():
        try:
            size: int | None = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            size = None
        if size is None:
            raise ValueError("not a record file")
        if size > MAX_FILE_BYTES:
            raise ValueError("a file over the size cap")
    try:
        parsed: _Parsed | None = _parse(files)
    except (ValueError, RecursionError, KeyError, TypeError):
        parsed = None
    if parsed is None:
        raise ValueError("not a record file")


def item_paths(paths: Iterable[str]) -> list[str]:
    """The item files among `paths` (`scopes/.../items/*.md`), sorted."""
    return sorted(path for path in paths if _ITEM_PATH.fullmatch(path))


# --- the manifest --------------------------------------------------------------------------


# Bounds a manifest read from a file must meet, so nothing that consumes it fails on a value:
# an integer JSON represents exactly (rfc8785 refuses a larger one), and hex digests only
# (`hmac.compare_digest` refuses a non-ASCII str).
_Count = Annotated[StrictInt, Field(ge=0, le=2**53 - 1)]
_HEX64 = r"^[0-9a-f]{64}$"
_Digest = Annotated[str, Field(pattern=_HEX64)]


class Manifest(BaseModel):
    """What an export holds: its kind, when it was made, the counts, and the SHA-256 of each
    file's bytes. `check` is the MAC under the KB secret, which covers every other field."""

    model_config = ConfigDict(extra="forbid")

    format: Literal["hivewise-export"]
    layout: Literal[1, 2]
    kind: Literal["operator", "fallback"]
    created_at: AwareDatetime
    schema_version: _Count
    counts: dict[str, _Count]
    files: dict[str, _Digest]  # relative path -> sha256 hex of the file's bytes
    check: _Digest | None = None


def manifest_mac(secret: str, manifest: Manifest) -> str:
    """The HMAC-SHA256, under the KB secret, of the manifest's canonical JSON without
    `check`, as 64 hex digits. It is not the secret."""
    payload = b"hivewise-export-v1\n" + rfc8785.dumps(
        manifest.model_dump(mode="json", exclude={"check"})
    )
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def file_hashes(files: Mapping[str, str]) -> dict[str, str]:
    """The SHA-256 hex of each file's UTF-8 bytes, by relative path."""
    return {path: hashlib.sha256(text.encode("utf-8")).hexdigest() for path, text in files.items()}


# --- writing -------------------------------------------------------------------------------

_DIR_MODE = 0o700
_FILE_MODE = 0o600
# One segment of a path an archive names: no separator, no backslash, no leading dot.
_SEGMENT = re.compile(r"[A-Za-z0-9_%~-][A-Za-z0-9_%~.-]*")
_OPEN = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _archive_path(path: str) -> bool:
    """Whether `path` is relative and stays inside the archive: segments of
    `[A-Za-z0-9_%~.-]`, none empty or starting with a dot."""
    return all(_SEGMENT.fullmatch(segment) for segment in path.split("/"))


def _sibling(root: Path, tag: str) -> Path:
    return root.with_name(f"{root.name}.{tag}-{secrets.token_hex(4)}")


def _write_file(base: Path, relative: str, text: str) -> None:
    if not _archive_path(relative):
        raise ValueError("not an archive path")
    *parts, name = relative.split("/")
    directory = base
    for part in parts:
        directory = directory / part
        try:
            os.mkdir(directory, _DIR_MODE)
        except FileExistsError:
            continue
        os.chmod(directory, _DIR_MODE)
    fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _FILE_MODE)
    with open(fd, "wb") as handle:
        os.fchmod(fd, _FILE_MODE)
        handle.write(text.encode("utf-8"))
        handle.flush()
        os.fsync(fd)


def _build(root: Path, files: Mapping[str, str], manifest: Manifest) -> Path:
    """The tree, built in a fresh `<name>.partial-<8 hex>` sibling of `root`, manifest last."""
    partial = _sibling(root, "partial")
    os.mkdir(partial, _DIR_MODE)
    try:
        os.chmod(partial, _DIR_MODE)
        for path, text in files.items():
            _write_file(partial, path, text)
        _write_file(partial, MANIFEST, record_json(manifest))
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return partial


def _move_in(partial: Path, root: Path) -> None:
    try:
        os.rename(partial, root)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise


def write_tree(root: Path, files: Mapping[str, str], manifest: Manifest) -> None:
    """Write a new tree at `root`, which must not exist: every directory 0700, every file
    0600, built beside it and renamed in. PortableError("the path exists") otherwise."""
    if os.path.lexists(root):
        raise PortableError("the path exists")
    _move_in(_build(root, files, manifest), root)


def clear_leftovers(root: Path) -> None:
    """Remove every `<name>.partial-<8 hex>` and `<name>.old-<8 hex>` sibling of `root` that a
    crashed run left, and no other entry."""
    leftover = re.compile(re.escape(root.name) + r"\.(?:partial|old)-[0-9a-f]{8}")
    for entry in os.scandir(root.parent):
        if leftover.fullmatch(entry.name):
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)


def _holds_fallback(root: Path) -> bool:
    """Whether `root` is a directory, not a link to one, holding a plain-file export."""
    if not stat.S_ISDIR(os.lstat(root).st_mode):
        return False
    try:
        return read_manifest(root).kind == "fallback"
    except PortableError:
        return False


def replace_tree(root: Path, files: Mapping[str, str], manifest: Manifest) -> None:
    """Swap a new tree in at `root`, keeping no history.

    The new tree is built beside `root`; an existing `root` is renamed to
    `<name>.old-<8 hex>`, the new one renamed in, and the old one removed. PortableError, with
    nothing renamed or deleted, for an existing `root` that is not a directory holding a
    `fallback` manifest: a regular file, a symlink, a directory of anything else, or an
    operator export. After the guard it removes the leftovers of a crashed run
    (`clear_leftovers`), so callers serialise regenerations of one root: a second run at once
    would remove the first's partial tree.
    """
    if os.path.lexists(root) and not _holds_fallback(root):
        raise PortableError("the path holds something that is not a plain-file export")
    clear_leftovers(root)
    partial = _build(root, files, manifest)
    if not os.path.lexists(root):
        _move_in(partial, root)
        return
    old = _sibling(root, "old")
    os.rename(root, old)
    try:
        os.rename(partial, root)
    except BaseException:
        os.rename(old, root)
        shutil.rmtree(partial, ignore_errors=True)
        raise
    shutil.rmtree(old)


# --- reading -------------------------------------------------------------------------------


class _Refused(Exception):
    """A path or file the read refuses before or after opening it."""


class _TooLarge(_Refused):
    """A regular file over the read's limit."""


def _read(fd: int, limit: int) -> bytes:
    """At most `limit` bytes of the descriptor."""
    chunks: list[bytes] = []
    size = 0
    while size < limit:
        chunk = os.read(fd, min(1024 * 1024, limit - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _open_root(root: Path) -> int:
    fd = os.open(root, _OPEN)
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        raise _Refused
    return fd


def _read_at(root_fd: int, relative: str, limit: int) -> tuple[bytes, tuple[int, int]]:
    """The bytes and the `(st_dev, st_ino)` of a regular file of at most `limit` bytes at
    `relative` under the root's descriptor, opened one segment at a time without following a
    link or blocking. A file with more than one name is refused: a hard link can name a file
    from outside the archive, or one file many times."""
    *parts, name = relative.split("/")
    descriptors: list[int] = []
    try:
        directory = root_fd
        for part in parts:
            directory = os.open(part, _OPEN, dir_fd=directory)
            descriptors.append(directory)
            if not stat.S_ISDIR(os.fstat(directory).st_mode):
                raise _Refused
        fd = os.open(name, _OPEN, dir_fd=directory)
        descriptors.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Refused
        if info.st_size > limit:
            raise _TooLarge
        data = _read(fd, limit + 1)
        if len(data) > limit:
            raise _TooLarge
        return data, (info.st_dev, info.st_ino)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def read_manifest(root: Path) -> Manifest:
    """The export's manifest. PortableError("not a hivewise export"), raised outside every
    handler, for a root or a manifest.json that is missing, not a directory or not a regular
    file, too large, or not a manifest (pydantic's message quotes the input)."""
    try:
        manifest: Manifest | None = _read_manifest(root)
    except (OSError, ValueError, RecursionError, _Refused):
        manifest = None
    if manifest is None:
        raise PortableError("not a hivewise export")
    return manifest


def _read_manifest(root: Path) -> Manifest:
    root_fd = _open_root(root)
    try:
        data, _ = _read_at(root_fd, MANIFEST, MAX_MANIFEST_BYTES)
    finally:
        os.close(root_fd)
    return Manifest.model_validate_json(data)


def read_tree(
    root: Path, manifest: Manifest, *, only: Collection[str] | None = None
) -> dict[str, str]:
    """The text of every file the manifest lists, or of those in `only`, by relative path.

    Every listed path is checked before any is opened. PortableError("the archive is
    damaged"), raised outside every handler, for a path that could leave the archive, a file
    that is missing, a link, not regular, over `MAX_FILE_BYTES`, not UTF-8, or whose SHA-256
    is not the manifest's, and for a file with another name or read twice (a hard link, or
    one file reached by two paths), so the tree reads at most `MAX_FILE_BYTES` per listed
    file, each a distinct file.
    """
    try:
        files: dict[str, str] | None = _read_tree(root, manifest, only)
    except (OSError, ValueError, _Refused):
        files = None
    if files is None:
        raise PortableError("the archive is damaged")
    return files


def _read_tree(root: Path, manifest: Manifest, only: Collection[str] | None) -> dict[str, str]:
    if not all(_archive_path(path) for path in manifest.files):
        raise _Refused
    chosen = None if only is None else set(only)
    root_fd = _open_root(root)
    try:
        files: dict[str, str] = {}
        seen: set[tuple[int, int]] = set()
        for path, expected in manifest.files.items():
            if chosen is not None and path not in chosen:
                continue
            files[path] = _verified(root_fd, path, expected, MAX_FILE_BYTES, seen)
        return files
    finally:
        os.close(root_fd)


def _verified(
    root_fd: int, path: str, expected: str, limit: int, seen: set[tuple[int, int]]
) -> str:
    """The text of one listed file, which must be a distinct file whose SHA-256 is
    `expected`; `_TooLarge` for one over `limit`, `_Refused` or a ValueError otherwise."""
    data, identity = _read_at(root_fd, path, limit)
    if identity in seen:
        raise _Refused
    seen.add(identity)
    if hashlib.sha256(data).hexdigest() != expected:
        raise _Refused
    return data.decode("utf-8")


def read_files(
    root: Path, manifest: Manifest, paths: Iterable[str], *, limit: int
) -> Iterator[tuple[str, str | None]]:
    """Each of `paths`, which the manifest lists, with its text, read one file at a time as
    the caller asks for it, so no more than one is held; the text is None for a file over
    `limit` bytes, or over `MAX_FILE_BYTES`, which is not read.

    PortableError("the archive is damaged"), raised outside every handler, as `read_tree`
    raises it for any other fault of a listed file, or for a path the manifest does not list.
    """
    if not all(_archive_path(path) for path in manifest.files):
        raise PortableError("the archive is damaged")
    seen: set[tuple[int, int]] = set()
    for path in paths:
        text: str | None = None
        damaged = False
        try:
            root_fd = _open_root(root)
            try:
                expected = manifest.files[path]
                text = _verified(root_fd, path, expected, min(limit, MAX_FILE_BYTES), seen)
            finally:
                os.close(root_fd)
        except _TooLarge:
            text = None
        except (OSError, ValueError, KeyError, _Refused):
            damaged = True
        if damaged:
            raise PortableError("the archive is damaged")
        yield path, text
