"""Governance acts on one item over HTTP: POST /v1/items/{item_id}/confirm, the topic owner's
confirmation of a contested item (spec Data flows > Feedback).

A confirmation is an act a person answers for, so only a person in person confirms
(`run_path_handler`). Core checks the read before the status and the status before the
owner: an item the caller cannot read, or does not own, answers exactly as an absent one
(404), and only a reader learns that an item is not contested (409 `StoreError`).
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import serving
from hivewise_core.feedback import confirm
from hivewise_core.serving import Citation
from hivewise_server.context import ServerContext
from hivewise_server.handlers import EmptyArgs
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


ROUTES: list[RouteSpec] = [
    ("/v1/items/{item_id}/confirm", ["POST"], confirm_item),
]
