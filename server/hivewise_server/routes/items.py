"""Governance acts on one item over HTTP: POST /v1/items/{item_id}/confirm, the topic owner's
confirmation of a contested item (spec Data flows > Feedback), and POST
/v1/items/{item_id}/forget and /retract, its erasure (spec Erasure).

Each is an act a person answers for, so only a person in person runs one
(`run_path_handler`). Core checks the read before the status and the status before the
owner: an item the caller cannot read, or does not own, answers exactly as an absent one
(404), and only a reader learns that an item is not contested (409 `StoreError`). An erasure's
authority is core's `can_erase`; anyone else's forget or retract is audited and answers as an
absent id would. A withdrawal's answer names only ids the caller reads.
"""

from __future__ import annotations

from collections.abc import Sequence

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import serving
from hivewise_core.feedback import confirm
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.serving import Citation
from hivewise_core.wire import WithdrawalSummary
from hivewise_core.withdrawal import WithdrawalReport, forget_item, retract
from hivewise_server.context import ServerContext
from hivewise_server.handlers import EmptyArgs, ForgetArgs
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_path_handler


def _confirm(
    ctx: ServerContext, caller: Caller, person: str, item_id: str, args: EmptyArgs
) -> Citation:
    """Confirm the item as `person`; its citation as written, active again."""
    confirmed = confirm(
        ctx.store, item_id, person_id=person, context=ctx.ingest_context(), actor=caller.actor
    )
    return serving._citation(confirmed)


async def confirm_item(request: Request) -> Response:
    """POST /v1/items/{item_id}/confirm, body `{}`: `{"data": Citation}`."""
    return await run_path_handler(
        request, EmptyArgs, _confirm, param="item_id", human_action="confirm"
    )


def _merge_target(ctx: ServerContext, caller: Caller, item_id: str) -> tuple[bool, str | None]:
    """(merged, merged_into) for an erasure of `item_id`, read before it runs, since neither
    report carries the target and the erasure removes the entry: whether the id has no row
    but a merged entry, and the item it was merged into when the caller reads that item,
    else None. An author who left the target's scope, or an admin, may erase an entry merged
    into a scope they do not read."""
    if ctx.store.get(item_id, INGEST_READER) is not None:
        return False, None
    found = ctx.store.merged_entry(item_id)
    if found is None:
        return False, None
    target_id = found[0]
    return True, target_id if ctx.store.get(target_id, caller.reader) is not None else None


def _summary(
    ctx: ServerContext,
    caller: Caller,
    report: WithdrawalReport,
    *,
    merge_target: tuple[bool, str | None],
    tombstones: int,
    unlinked: int,
) -> WithdrawalSummary:
    """The answer to a withdrawal: `restored` lists, and `rechecked` and `deferred` count,
    only the ids whose rows the caller reads; every co-contributor notified reads the item's
    scope (`post_notice`), so their count names nothing the caller cannot see."""

    def readable(ids: Sequence[str]) -> list[str]:
        return [each for each in ids if ctx.store.get(each, caller.reader) is not None]

    merged, merged_into = merge_target
    return WithdrawalSummary(
        item_id=report.item_id,
        merged=merged,
        merged_into=merged_into,
        tombstones=tombstones,
        unlinked=unlinked,
        restored=readable(report.restored),
        rechecked=len(readable(report.rechecked)),
        notified=len(report.notified),
        deferred=len(readable(report.deferred)),
    )


def _forget(
    ctx: ServerContext, caller: Caller, person: str, item_id: str, args: ForgetArgs
) -> WithdrawalSummary:
    """Forget the item as `person` (for every author with `everyone`). The stones and links
    come from the erasure: the store call drops the links itself, so the withdrawal's
    `unlinked` is always 0."""
    merge_target = _merge_target(ctx, caller, item_id)
    erasure, report = forget_item(
        ctx.store,
        item_id,
        person_id=person,
        everyone=args.everyone,
        context=ctx.ingest_context(),
        actor=caller.actor,
    )
    return _summary(
        ctx,
        caller,
        report,
        merge_target=merge_target,
        tombstones=erasure.tombstones,
        unlinked=erasure.unlinked,
    )


async def forget(request: Request) -> Response:
    """POST /v1/items/{item_id}/forget, body `{"everyone": bool}` (false by default):
    `{"data": WithdrawalSummary}`."""
    return await run_path_handler(
        request, ForgetArgs, _forget, param="item_id", human_action="forget"
    )


def _retract(
    ctx: ServerContext, caller: Caller, person: str, item_id: str, args: EmptyArgs
) -> WithdrawalSummary:
    """Retract the item as `person`."""
    merge_target = _merge_target(ctx, caller, item_id)
    report = retract(
        ctx.store, item_id, person_id=person, context=ctx.ingest_context(), actor=caller.actor
    )
    return _summary(
        ctx,
        caller,
        report,
        merge_target=merge_target,
        tombstones=report.tombstones,
        unlinked=report.unlinked,
    )


async def retract_item(request: Request) -> Response:
    """POST /v1/items/{item_id}/retract, body `{}`: `{"data": WithdrawalSummary}`. An item
    that is not live answers 409 `StoreError`, only after the authority check."""
    return await run_path_handler(
        request, EmptyArgs, _retract, param="item_id", human_action="retract"
    )


ROUTES: list[RouteSpec] = [
    ("/v1/items/{item_id}/confirm", ["POST"], confirm_item),
    ("/v1/items/{item_id}/forget", ["POST"], forget),
    ("/v1/items/{item_id}/retract", ["POST"], retract_item),
]
