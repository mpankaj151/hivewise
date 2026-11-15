"""The erasures a member's machine must apply: GET /v1/tombstones (spec Erasure, the
"Member-local queues and caches" row: removed on the next harvester sync through
tombstones).

A member's machine never holds the per-KB secret, so it cannot match keyed hashes; it removes
every local copy carrying a forgotten item's own id instead. So the page names ids, never a
keyed hash, and it names an id only to a person whose own audit rows record a copy of it they
hold: their own written push (`insert`), or their own forget or retraction of it, merged ids
included (`withdrawal._erase_merged` audits the merged id itself). No other row counts: a
`supersede` row names the item another person's push superseded, a `reject_<reason>` row the
id a pusher chose, which names a stored item only when it collided with one, and a
`refused_*` row an item the caller could not read. So no other scope's erasures leak.

It is a private read, so only a person in person runs it (`run_read_handler`), refused before
`since` is parsed. The page ends TOMBSTONE_SYNC_LAG before the server's now, so a stone
written but not yet committed is never skipped by the next sync, which asks from `until`.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.store import Store
from hivewise_core.wire import TombstoneEntry, TombstonePage
from hivewise_server.context import ServerContext
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_read_handler

# How far before the server's now a page ends, so a stone whose transaction has not yet
# committed when the page is read is still on the next one.
TOMBSTONE_SYNC_LAG = timedelta(minutes=5)
# The audit actions that record a copy of the id that their actor holds.
_HELD_COPY_ACTIONS = frozenset({"insert", "forget", "retract", "forget_merged", "retract_merged"})
# The one answer to a `since` that is missing, does not parse or has no offset: never the
# parser's own message, which quotes the input.
_NEEDS_OFFSET = "since needs a time with a UTC offset"


def _since(text: str | None) -> datetime:
    """The time `text` gives with a UTC offset; the fixed ValueError for anything else."""
    if text is None:
        raise ValueError(_NEEDS_OFFSET)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(_NEEDS_OFFSET) from None
    if moment.utcoffset() is None:
        raise ValueError(_NEEDS_OFFSET)
    return moment


def _holds_a_copy(store: Store, person: str, item_id: str) -> bool:
    """Whether one of `person`'s own audit rows on `item_id` records a copy they hold."""
    return any(
        event.actor == person and event.action in _HELD_COPY_ACTIONS
        for event in store.query_audit(item_id=item_id)
    )


def _page(ctx: ServerContext, person: str, since_text: str | None) -> TombstonePage:
    """The stones from `since` to `until` whose ids `person` holds a copy of: the earliest
    of each id, by time."""
    since = _since(since_text)
    until = max(since, ctx.clock() - TOMBSTONE_SYNC_LAG)
    entries: dict[str, TombstoneEntry] = {}
    judged: dict[str, bool] = {}
    for stone in ctx.store.tombstones_since(since):  # by time, so the first is the earliest
        if stone.time >= until or stone.item_id in entries:
            continue
        if stone.item_id not in judged:
            judged[stone.item_id] = _holds_a_copy(ctx.store, person, stone.item_id)
        if judged[stone.item_id]:
            entries[stone.item_id] = TombstoneEntry(
                item_id=stone.item_id, kind=stone.kind, time=stone.time
            )
    ordered = sorted(entries.values(), key=lambda entry: entry.time)
    return TombstonePage(tombstones=ordered, until=until)


async def list_tombstones(request: Request) -> Response:
    """GET /v1/tombstones?since=<ISO 8601 with offset>: `{"data": TombstonePage}`. The query
    text is only parsed after the caller is known to be a person in person."""
    since_text = request.query_params.get("since")

    def handler(ctx: ServerContext, caller: Caller, person: str) -> TombstonePage:
        return _page(ctx, person, since_text)

    return await run_read_handler(request, handler, human_action="tombstones")


ROUTES: list[RouteSpec] = [
    ("/v1/tombstones", ["GET"], list_tombstones),
]
