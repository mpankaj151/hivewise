"""The models `kb server`'s routes answer in and the member CLI reads them as: one definition
both sides import, so a field the server adds or renames fails the CLI's validation rather
than vanishing from its output.
"""

from __future__ import annotations

from pydantic import BaseModel

from hivewise_core.serving import Citation


class DisputeMember(BaseModel):
    """One member of a dispute as a reader of its scope sees it: its citation, None when the
    member has no row (forgotten through `store.forget`, which leaves the dispute naming it),
    and whether its valid-from date was stated."""

    id: str
    citation: Citation | None
    valid_from_explicit: bool = False


class DisputeView(BaseModel):
    """An open dispute as GET /v1/disputes lists it: its scope, its stored owner (None when no
    one is eligible) and its members in the dispute's order."""

    id: str
    scope: str
    owner: str | None
    members: list[DisputeMember]


class WithdrawalSummary(BaseModel):
    """What one forget or retract did, as POST /v1/items/{item_id}/forget and /retract answer
    it: ids and counts only.

    `merged` is true for an id with no row erased from the item it was merged into, which
    `merged_into` names only when the caller reads that item. `restored` lists, and
    `rechecked` and `deferred` count, only the ids whose rows the caller reads. `notified`
    counts every co-contributor sent a notice, each of whom reads the item's scope."""

    item_id: str
    merged: bool
    merged_into: str | None
    tombstones: int
    unlinked: int
    restored: list[str]
    rechecked: int
    notified: int
    deferred: int
