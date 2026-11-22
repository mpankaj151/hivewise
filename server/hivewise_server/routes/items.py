"""Governance acts on one item over HTTP: POST /v1/items/{item_id}/confirm, the topic owner's
confirmation of a contested item (spec Data flows > Feedback); POST
/v1/items/{item_id}/forget and /retract, its erasure (spec Erasure); and GET
/v1/items/{item_id}/erasure, the messages of its erasure read again later (decision 11).

Each is an act a person answers for, so only a person in person runs one
(`run_path_handler`, `run_path_read_handler`). Core checks the read before the status and the
status before the owner: an item the caller cannot read, or does not own, answers exactly as
an absent one (404), and only a reader learns that an item is not contested (409
`StoreError`). An erasure's authority is core's (`can_erase`, `erasure_status`); anyone
else's forget, retract or later read is audited and answers as an absent id would. A forget
answers the erasure report (`forget_reported`) and a retract its summary
(`withdrawal_summary`), each as the caller's reader may see it.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import serving
from hivewise_core.erasure import erasure_status, forget_reported, merge_target, withdrawal_summary
from hivewise_core.feedback import confirm
from hivewise_core.serving import Citation
from hivewise_core.wire import ErasureReportView, MessageLine, WithdrawalSummary
from hivewise_core.withdrawal import retract
from hivewise_server.context import ServerContext
from hivewise_server.handlers import EmptyArgs, ForgetArgs
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_path_handler, run_path_read_handler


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


def _forget(
    ctx: ServerContext, caller: Caller, person: str, item_id: str, args: ForgetArgs
) -> ErasureReportView:
    """Forget the item as `person` (for every author with `everyone`): the report, as the
    caller's reader may see it."""
    return forget_reported(
        ctx.store,
        item_id,
        person_id=person,
        everyone=args.everyone,
        reader=caller.reader,
        context=ctx.ingest_context(),
        actor=caller.actor,
    )


async def forget(request: Request) -> Response:
    """POST /v1/items/{item_id}/forget, body `{"everyone": bool}` (false by default):
    `{"data": ErasureReportView}`, whose `summary` is the item's `WithdrawalSummary`."""
    return await run_path_handler(
        request, ForgetArgs, _forget, param="item_id", human_action="forget"
    )


def _retract(
    ctx: ServerContext, caller: Caller, person: str, item_id: str, args: EmptyArgs
) -> WithdrawalSummary:
    """Retract the item as `person`. The merge target is read before the retraction, which
    removes a merged entry."""
    merge = merge_target(ctx.store, item_id, caller.reader)
    report = retract(
        ctx.store, item_id, person_id=person, context=ctx.ingest_context(), actor=caller.actor
    )
    return withdrawal_summary(
        ctx.store,
        report,
        reader=caller.reader,
        merge=merge,
        tombstones=report.tombstones,
        unlinked=report.unlinked,
    )


async def retract_item(request: Request) -> Response:
    """POST /v1/items/{item_id}/retract, body `{}`: `{"data": WithdrawalSummary}`. An item
    that is not live answers 409 `StoreError`, only after the authority check."""
    return await run_path_handler(
        request, EmptyArgs, _retract, param="item_id", human_action="retract"
    )


def _erasure(ctx: ServerContext, caller: Caller, person: str, item_id: str) -> list[MessageLine]:
    """The messages that named the item, for the person who erased it or an admin."""
    return erasure_status(
        ctx.store,
        item_ids=[item_id],
        person_id=person,
        reader=caller.reader,
        context=ctx.ingest_context(),
        actor=caller.actor,
    )


async def item_erasure(request: Request) -> Response:
    """GET /v1/items/{item_id}/erasure: `{"data": [MessageLine, ...]}`, each message that
    named the erased item as the caller's reader may see it. Anyone but its eraser or an
    admin is audited `refused_erasure_status` and answered as an absent id is."""
    return await run_path_read_handler(
        request, _erasure, param="item_id", human_action="erasure_status"
    )


ROUTES: list[RouteSpec] = [
    ("/v1/items/{item_id}/confirm", ["POST"], confirm_item),
    ("/v1/items/{item_id}/forget", ["POST"], forget),
    ("/v1/items/{item_id}/retract", ["POST"], retract_item),
    ("/v1/items/{item_id}/erasure", ["GET"], item_erasure),
]
