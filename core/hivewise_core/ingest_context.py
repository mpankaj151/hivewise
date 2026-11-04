"""What ingest needs to know about the team, and the helpers every ingest-side module shares.

A leaf module: `ingest`, `disputes`, `serving`, the harvester and the CLI import these names
from here, and it imports nothing from `ingest`, `disputes` or `serving`, so the modules that
`ingest` imports can use them without a cycle.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from hivewise_core.classify import ClassifyRole
from hivewise_core.owners import OwnersFile, Routing
from hivewise_core.records import (
    AuditEvent,
    Notice,
    NoticeKind,
    Tombstone,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import SERVABLE_STATUSES, Item, Source, Status, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader, Store
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY

# Ingest reads back the items it acts on, whatever their scope: its checks are its own.
INGEST_READER = Reader(person_id="ingest", scopes=None)

# The author harvester_id that marks a candidate the MCP kb_add tool queued. Ingest verifies
# such a candidate by its approval rather than a signature.
KB_ADD_HARVESTER_ID = "kb-add"
# The author harvester_id that marks a ruling's item.
KB_RULE_HARVESTER_ID = "kb-rule"

# The M2b flag on both sides of a contradiction, linked `related` both ways. M3a writes it no
# more: it is read for a legacy pair not yet adopted as a dispute, and removed on adoption.
DISAGREEMENT = "disagreement"


def is_kb_add(item: Item) -> bool:
    """Whether the item is a candidate the MCP kb_add tool queued, by its author's marker."""
    return item.core.author.harvester_id == KB_ADD_HARVESTER_ID


def is_kb_rule(item: Item) -> bool:
    """Whether the item is a ruling, by its author's marker."""
    return item.core.author.harvester_id == KB_RULE_HARVESTER_ID


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class IngestContext:
    """The classify role, the team's scope graph and owners file, and the clock ingest runs on.

    `server_side` marks an approval made on the server (a ruling, a held re-approval): it
    needs no signature. `source_authority` gives the trust a written item starts at, by its
    first source's type. `now` stamps every audit event core appends itself.
    """

    classifier: ClassifyRole
    shortlist_k: int
    graph: ScopeGraph
    owners: OwnersFile
    server_side: bool = False
    contested_threshold: int = 3
    source_authority: Mapping[str, float] = field(
        default_factory=lambda: dict(DEFAULT_SOURCE_AUTHORITY)
    )
    now: Callable[[], datetime] = _utc_now


def audit(
    store: Store,
    *,
    action: str,
    item_id: str | None,
    actor: str,
    now: datetime,
    related_id: str | None = None,
    on_behalf_of: str | None = None,
) -> None:
    """Append one audit event that a core function writes itself (ids only, never text).

    Inside a store.acting_for block, an event that names no on_behalf_of takes the block's.
    """
    store.append_audit(
        AuditEvent(
            time=now,
            actor=actor,
            on_behalf_of=on_behalf_of,
            action=action,
            item_id=item_id,
            related_id=related_id,
        )
    )


def audit_skipped(store: Store, routing: Routing, *, context: IngestContext, actor: str) -> None:
    """Audit `expert_skipped` once for each expert the routing skipped, as it is applied."""
    for expert in routing.skipped:
        audit(
            store,
            action="expert_skipped",
            item_id=None,
            related_id=expert,
            actor=actor,
            now=context.now(),
        )


def _blocks(stone: Tombstone, item: Item) -> bool:
    """A forget tombstone blocks the claim; a retraction blocks only a copy whose every source
    was captured before it, so a source captured since (a fresh ruling's) passes."""
    if stone.kind is TombstoneKind.FORGET:
        return True
    return all(source.captured_at < stone.time for source in item.core.sources)


def tombstoned(store: Store, item: Item) -> bool:
    """Whether a tombstone blocks this claim for this author, or for every author."""
    secret = store.get_meta().secret
    keys: list[str | None] = [*author_keys(item.core.author), None]
    for key in keys:
        stone = store.has_tombstone(keyed_hash(secret, item.content_hash, key))
        if stone is not None and _blocks(stone, item):
            return True
    return False


def servable(item: Item, *, scope: str | None, as_of: datetime | None) -> bool:
    """Whether a search in `scope` as of `as_of` could return `item`; see `kb_search`.

    Statuses follow the store's rule: servable items, and superseded ones too when `as_of` is
    set, each only while valid at `as_of`.
    """
    if scope is not None and str(item.core.scope) != scope:
        return False
    if as_of is None:
        return item.status in SERVABLE_STATUSES
    if item.status not in SERVABLE_STATUSES and item.status != Status.SUPERSEDED:
        return False
    return item.core.valid_from <= as_of and (item.valid_to is None or item.valid_to > as_of)


def notice_for_source(
    source: Source | None,
    *,
    kind: NoticeKind,
    recipient: str,
    item_id: str | None,
    now: datetime,
) -> Notice:
    """A `kind` notice for `recipient` naming `item_id`, created at `now`: the one place a
    notice is built.

    It carries the source's link, excerpt and captured_at (each None without a source),
    never a claim. A co-contributor notice passes the recipient's own merged entry's source
    and names no item.
    """
    return Notice(
        id=new_item_id(),
        kind=kind,
        recipient=recipient,
        item_id=item_id,
        source_link=None if source is None else source.link,
        excerpt=None if source is None else source.excerpt,
        captured_at=None if source is None else source.captured_at,
        created_at=now,
    )


def notice_for_item(item: Item, *, kind: NoticeKind, recipient: str, now: datetime) -> Notice:
    """A `kind` notice for `recipient` about the item, created at `now`.

    It carries the item's first source's link, excerpt and captured_at, never its claim.
    """
    return notice_for_source(
        item.core.sources[0], kind=kind, recipient=recipient, item_id=item.core.id, now=now
    )


def post_notice(store: Store, notice: Notice, *, graph: ScopeGraph, scope: str, actor: str) -> bool:
    """Write the notice when its recipient reads `scope`, the scope of the item it is about;
    whether it was written.

    The one reader guard: a notice names only items its recipient can read, so every notice
    core writes goes through here and none of its writers checks `can_read` itself.
    """
    if not graph.can_read(notice.recipient, scope):
        return False
    store.put_notice(notice, actor=actor)
    return True


def _open_notices(
    store: Store, item_id: str, kind: NoticeKind, recipient: str | None = None
) -> list[Notice]:
    """The undismissed `kind` notices about the item, to `recipient` (to anyone when None),
    in notice order."""
    return [
        notice
        for notice in store.notices_for(item_id)
        if notice.kind is kind
        and notice.dismissed_at is None
        and (recipient is None or notice.recipient == recipient)
    ]


def has_open_notice(
    store: Store, item_id: str, kind: NoticeKind, *, recipient: str | None = None
) -> bool:
    """Whether an undismissed `kind` notice about the item waits for `recipient`, or for
    anyone when `recipient` is None."""
    return bool(_open_notices(store, item_id, kind, recipient))


def dismiss_item_notices(
    store: Store, item_id: str, kind: NoticeKind, *, now: datetime, actor: str
) -> int:
    """Dismiss, at `now`, every undismissed `kind` notice about the item, whoever it is
    addressed to; how many. The notices are kept, dismissed. It opens no batch."""
    waiting = _open_notices(store, item_id, kind)
    for notice in waiting:
        store.dismiss_notice(notice.id, dismissed_at=now, actor=actor)
    return len(waiting)
