"""What ingest needs to know about the team, and the helpers every ingest-side module shares.

A leaf module: `ingest`, `disputes`, `serving`, the harvester and the CLI import these names
from here, and it imports nothing from `ingest`, `disputes` or `serving`, so the modules that
`ingest` imports can use them without a cycle.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from pydantic import BaseModel

from hivewise_core.classify import ClassifyRole
from hivewise_core.config import ModelsConfig, SourceConfig
from hivewise_core.errors import NotFound, failure_type
from hivewise_core.owners import OwnersFile, Routing
from hivewise_core.records import (
    AuditEvent,
    MessageState,
    Notice,
    NoticeKind,
    OutboxMessage,
    Tombstone,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import SERVABLE_STATUSES, Item, Kind, Source, Status, new_item_id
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
# The author harvester_id that marks an open question the kb_ask tool or `kb ask` opened.
KB_ASK_HARVESTER_ID = "kb-ask"
# The prefix of the author harvester_id that marks a team source's candidate:
# `source:<name>`, the name its `[[sources]]` table gives it.
SOURCE_PREFIX = "source:"

# The M2b flag on both sides of a contradiction, linked `related` both ways. M3a writes it no
# more: it is read for a legacy pair not yet adopted as a dispute, and removed on adoption.
DISAGREEMENT = "disagreement"

WIDER_CONFLICT = "wider_conflict"  # the flag on the narrower item of a cross-scope conflict


class WriteOutcome(StrEnum):
    WRITTEN = "written"
    MERGED = "merged"
    BLOCKED = "blocked"
    REJECTED = "rejected"
    NOOP = "noop"
    QUEUED = "queued"  # a team-mode accept's sink queued it for kb push; nothing written here


class WriteResult(BaseModel):
    id: str
    outcome: WriteOutcome
    target_id: str | None = None
    reason: str | None = None


def is_kb_add(item: Item) -> bool:
    """Whether the item is a candidate the MCP kb_add tool queued, by its author's marker."""
    return item.core.author.harvester_id == KB_ADD_HARVESTER_ID


def is_kb_rule(item: Item) -> bool:
    """Whether the item is a ruling, by its author's marker."""
    return item.core.author.harvester_id == KB_RULE_HARVESTER_ID


def is_kb_ask(item: Item) -> bool:
    """Whether the item is an open question kb_ask opened, by its author's marker and its kind.

    The marker alone is not enough: before M4a `[solo] harvester_id = "kb-ask"` was allowed,
    so a store can hold a harvested fact candidate with that id.
    """
    return (
        item.core.author.harvester_id == KB_ASK_HARVESTER_ID
        and item.core.kind is Kind.OPEN_QUESTION
    )


def source_harvester_id(name: str) -> str:
    """The author harvester_id of the candidates the team source `name` queues."""
    return f"{SOURCE_PREFIX}{name}"


def source_name(item: Item) -> str | None:
    """The team source an item came from, by its author's marker; None for any other item."""
    harvester_id = item.core.author.harvester_id
    if not harvester_id.startswith(SOURCE_PREFIX):
        return None
    return harvester_id.removeprefix(SOURCE_PREFIX)


def is_team_source(item: Item) -> bool:
    """Whether the item came from a team source, by its author's marker."""
    return source_name(item) is not None


def knowledge_holders(store: Store, content_hash: str, scope: str) -> list[Item]:
    """The live items in `scope` whose content hash is `content_hash`, ascending id, less every
    open question: the one answer to "does a live item already hold this claim".

    A question is never a merge target (spec Ingest), so a claim a question shares its text
    with is still new.
    """
    return [
        item
        for item in store.find_by_content_hash(content_hash, scope)
        if item.core.kind is not Kind.OPEN_QUESTION
    ]


def ingestion_order(item: Item) -> tuple[datetime, str]:
    """When the item was ingested, ties by id. insert stamps every row's ingested_at."""
    return item.ingested_at or item.core.valid_from, item.core.id


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class IngestContext:
    """The classify role, the team's scope graph and owners file, and the clock ingest runs on.

    `server_side` marks an approval made on the server (a ruling, a held re-approval): it
    needs no signature. `source_authority` gives the trust a written item starts at, by its
    first source's type. `now` stamps every audit event core appends itself.
    `escalate_after` is how long an open question waits with its expert before it goes to the
    next one, and `auto_close_confidence` the match confidence at or above which a question
    closes with no confirmation (None: never).
    `sources` and `models` are the server's `[[sources]]` and `[models]`: a team-source item
    is written only while its source's opt-in stands against them, so with no sources every
    one is refused.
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
    escalate_after: timedelta = timedelta(days=3)
    auto_close_confidence: float | None = None
    sources: Sequence[SourceConfig] = ()
    models: ModelsConfig = field(default_factory=ModelsConfig)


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


def in_scope(item: Item, scope: str | None) -> bool:
    """Whether a call held to `scope` may name `item`: any item when `scope` is None, else
    only one whose own scope is exactly `scope`. Every scoped serving result shares this rule."""
    return scope is None or str(item.core.scope) == scope


def servable(item: Item, *, scope: str | None, as_of: datetime | None) -> bool:
    """Whether a search in `scope` as of `as_of` could return `item`; see `kb_search`.

    Statuses follow the store's rule: servable items, and superseded ones too when `as_of` is
    set, each only while valid at `as_of`.
    """
    if not in_scope(item, scope):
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


def notice_visible(store: Store, notice: Notice, *, reader: Reader) -> bool:
    """Whether the notice may still be shown to its recipient reading as `reader` (ruling
    T13-1); `visible_notices` keeps exactly these.

    `post_notice` checks the recipient only when it writes. A delivered notice is no
    snapshot, so it is checked again whenever it is read or acted on:

    - A notice naming an item is shown only while `store.get(item_id, reader)` finds the
      item. A recipient who has left its scope no longer sees it, and regaining the scope
      shows it again. A notice about an item since erased (forgotten) is hidden too: the
      rule fails closed, and such a notice names nothing its recipient can act on.
    - A notice naming no item is shown only when it is a co-contributor notice, which
      carries only the recipient's own merged entry's source. Any other kind with no item
      is hidden, so a notice that should name an item and does not never gets through.
    """
    if notice.item_id is None:
        return notice.kind is NoticeKind.CO_CONTRIBUTOR
    return store.get(notice.item_id, reader) is not None


def visible_notices(
    store: Store, person_id: str, *, reader: Reader, include_dismissed: bool = False
) -> list[Notice]:
    """The person's notices, in the store's order, that they may still see now
    (`notice_visible`): every place that shows or counts a person's notices reads them
    through here (ruling T13-1).

    `reader` is the person's own reader: on the server their caller's, in a local install
    the `[solo]` one. It writes and dismisses nothing.
    """
    return [
        notice
        for notice in store.list_notices(person_id, include_dismissed=include_dismissed)
        if notice_visible(store, notice, reader=reader)
    ]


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


# The type of the error a send that reached no address records, whatever fixed word follows
# it: on a first attempt, such a message was never delivered (a transport raises it only when
# no recipient received anything).
_UNREACHABLE = "RecipientUnreachable"


def retire_message(
    store: Store, message: OutboxMessage, *, now: datetime, actor: str
) -> MessageState | None:
    """Withdraw the message: the one step every write that withdraws a message goes
    through, and the only writer of CANCELLED. The state written, or None.

    It runs inside the caller's batch, on the stored copy the caller has just read, and
    takes no transport; `recall_due` deletes a confirmed send outside any batch.

    - SENT: written RECALL, its transport_ref kept, so `recall_due` deletes it.
    - PENDING and never attempted: written CANCELLED, audited `message_cancelled`.
    - PENDING after an attempt, or FAILED after one, unless its only attempt failed with
      RecipientUnreachable: it may have been delivered and holds no ref to delete by, so it
      is written UNDELETABLE, audited `message_undeletable`. A RecipientUnreachable after
      more than one attempt counts too (ruling T13-1): an earlier attempt that ended in a
      retried TransportError may have delivered it.
    - Any other row (FAILED by RecipientUnreachable on its one attempt; CANCELLED, RECALL,
      DELETED or UNDELETABLE already) is left as stored.

    Each audit row names the message's item_id and its id as related_id, at `now`.
    """
    state = message.state
    action: str | None = None
    if state is MessageState.SENT:
        written = MessageState.RECALL
    elif state is MessageState.PENDING and message.attempts == 0:
        written, action = MessageState.CANCELLED, "message_cancelled"
    elif message.attempts > 0 and (
        state is MessageState.PENDING
        or (
            state is MessageState.FAILED
            and (failure_type(message.error) != _UNREACHABLE or message.attempts > 1)
        )
    ):
        written, action = MessageState.UNDELETABLE, "message_undeletable"
    else:
        return None
    store.put_message(message.replace(state=written), actor=actor)
    if action is not None:
        audit(
            store,
            action=action,
            item_id=message.item_id,
            related_id=message.id,
            actor=actor,
            now=now,
        )
    return written


# The states a recall reaches: what may still be sent, or was sent or tried.
_RECALLABLE = frozenset({MessageState.PENDING, MessageState.SENT, MessageState.FAILED})


def recall_for_item(store: Store, item_id: str, *, now: datetime, actor: str) -> int:
    """Retire every message that names the item, by item_id or in what an attempt carried
    (`included`), and is PENDING, SENT or FAILED: each through `retire_message`, inside the
    caller's batch; how many were written.

    A SENT one becomes RECALL, for `recall_due` to delete; a PENDING one never attempted,
    CANCELLED; one that may have been delivered and holds no ref, UNDELETABLE, for the
    erasure report; a FAILED one by RecipientUnreachable, never delivered, is left as stored.
    """
    written = 0
    for message in store.list_messages(names_item=item_id, states=_RECALLABLE):
        if retire_message(store, message, now=now, actor=actor) is not None:
            written += 1
    return written


def add_flag(store: Store, item_id: str, flag: str, *, actor: str) -> None:
    """Add `flag` to the item's current flags, keeping the rest; once only.

    `update_state(flags=...)` replaces the whole list, so the current one is read first.
    """
    item = store.get(item_id, INGEST_READER)
    if item is None:
        raise NotFound(item_id)
    if flag not in item.flags:
        store.update_state(item_id, flags=[*item.flags, flag], actor=actor)


def notify_wider_conflict(store: Store, item: Item, *, context: IngestContext, actor: str) -> None:
    """Ask the narrower item's author, by one notice, to share a wider-scoped copy.

    Only an author who reads the item's scope is asked (`post_notice`): notices go only to
    readers of the item they change, and a linked author of a team item need not be one.
    None is written while an undismissed one about the item waits.
    """
    person_id = item.core.author.person_id
    if person_id is None or has_open_notice(store, item.core.id, NoticeKind.WIDER_CONFLICT):
        return
    notice = notice_for_item(
        item, kind=NoticeKind.WIDER_CONFLICT, recipient=person_id, now=context.now()
    )
    post_notice(store, notice, graph=context.graph, scope=str(item.core.scope), actor=actor)
