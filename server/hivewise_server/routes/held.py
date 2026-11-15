"""Held items and flagged notes over HTTP: GET /v1/review/held lists the held items the
caller's keys signed, POST /v1/review/held/{item_id}/reapprove and /decline settle one (spec
Withdrawal: a held item goes back to its key's person), and GET /v1/review/notes lists the
feedback notes the screen flagged (spec Privacy pipeline: shown only in review and `kb
status`).

Each is a private read or an approval, so only a person in person runs one. Core's
`_check_signer` refuses anyone but the key's person, and for a decline an admin who reads a
held item no key's person can settle (`orphaned_held`), audited `refused_<action>`; the
refusal answers exactly as an absent id (404). An answer names only items the caller reads,
and counts only those.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import review, serving
from hivewise_core.feedback import flagged_notes
from hivewise_core.wire import FlaggedNote, HeldOutcome, HeldView
from hivewise_core.withdrawal import WithdrawalReport, decline, orphaned_held, reapprove
from hivewise_server.context import ServerContext
from hivewise_server.handlers import EmptyArgs
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_path_handler, run_read_handler


def _held(ctx: ServerContext, caller: Caller, person: str) -> HeldView:
    """The held items the person's keys signed that the caller reads, and for an admin the
    held items they read that no key's person can settle."""
    held = review.held(ctx.store, person_id=person, reader=caller.reader)
    orphans = (
        orphaned_held(ctx.store, graph=ctx.graph(), reader=caller.reader) if caller.admin else []
    )
    return HeldView(
        held=[serving._citation(item) for item in held],
        orphaned=[serving._citation(item) for item in orphans],
    )


async def list_held(request: Request) -> Response:
    """GET /v1/review/held: `{"data": HeldView}`."""
    return await run_read_handler(request, _held, human_action="review_held")


def _readable_count(ctx: ServerContext, caller: Caller, ids: list[str]) -> int:
    """How many of `ids` have rows the caller reads, as `WithdrawalSummary.deferred` counts."""
    return sum(1 for each in ids if ctx.store.get(each, caller.reader) is not None)


def _declined(ctx: ServerContext, caller: Caller, report: WithdrawalReport) -> HeldOutcome:
    """A decline's answer: every co-contributor notified reads the item's scope
    (`post_notice`), so their count names nothing the caller cannot see."""
    return HeldOutcome(
        item_id=report.item_id,
        outcome="declined",
        status=None,
        reason=report.reject_reason,
        notified=len(report.notified),
        deferred=_readable_count(ctx, caller, report.deferred),
    )


def _reapprove(
    ctx: ServerContext, caller: Caller, person: str, item_id: str, args: EmptyArgs
) -> HeldOutcome:
    """Re-approve the held item as `person`: its status after the re-check, or, when the
    re-approval failed its checks, the decline it became with the reason."""
    result = reapprove(
        ctx.store, item_id, person_id=person, context=ctx.ingest_context(), actor=caller.actor
    )
    if isinstance(result, WithdrawalReport):
        return _declined(ctx, caller, result)
    return HeldOutcome(
        item_id=result.item.core.id,
        outcome="reapproved",
        status=result.item.status,
        reason=None,
        notified=0,
        deferred=_readable_count(ctx, caller, result.deferred),
    )


async def reapprove_held(request: Request) -> Response:
    """POST /v1/review/held/{item_id}/reapprove, body `{}`: `{"data": HeldOutcome}`. An item
    the caller reads that is not held answers 409 `StoreError`, only after the read check."""
    return await run_path_handler(
        request, EmptyArgs, _reapprove, param="item_id", human_action="reapprove"
    )


def _decline(
    ctx: ServerContext, caller: Caller, person: str, item_id: str, args: EmptyArgs
) -> HeldOutcome:
    """Decline the held item as `person`."""
    report = decline(
        ctx.store, item_id, person_id=person, context=ctx.ingest_context(), actor=caller.actor
    )
    return _declined(ctx, caller, report)


async def decline_held(request: Request) -> Response:
    """POST /v1/review/held/{item_id}/decline, body `{}`: `{"data": HeldOutcome}`."""
    return await run_path_handler(
        request, EmptyArgs, _decline, param="item_id", human_action="decline"
    )


def _notes(ctx: ServerContext, caller: Caller, person: str) -> list[FlaggedNote]:
    """The flagged notes on live items the caller reads, by item id and then principal id."""
    return [
        FlaggedNote(
            item_id=item.core.id,
            principal_id=vote.principal.id,
            value=vote.value,
            note=vote.note,
        )
        for item, vote in flagged_notes(ctx.store, reader=caller.reader)
    ]


async def list_notes(request: Request) -> Response:
    """GET /v1/review/notes: `{"data": [FlaggedNote...]}`."""
    return await run_read_handler(request, _notes, human_action="review_notes")


ROUTES: list[RouteSpec] = [
    ("/v1/review/held", ["GET"], list_held),
    ("/v1/review/held/{item_id}/reapprove", ["POST"], reapprove_held),
    ("/v1/review/held/{item_id}/decline", ["POST"], decline_held),
    ("/v1/review/notes", ["GET"], list_notes),
]
