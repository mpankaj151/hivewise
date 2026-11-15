"""Disputes over HTTP: GET /v1/disputes lists the open disputes the caller reads, and POST
/v1/disputes/{dispute_id}/rule is the topic owner's ruling (spec Disputes and rulings).

The listing is a read for any caller, as kb_brief's disputes are: a bot sees only its bound
scopes. It reads the stored owner and writes nothing: routing already runs where eligibility
changes (an owners.toml reload, a membership change), so no route reroutes a dispute. A
ruling is an approval, so only a person in person rules (`run_path_handler`); core refuses
anyone but the dispute's owner `NotAuthorised`, answered exactly as an absent dispute.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import serving
from hivewise_core.disputes import RulingOutcome, RulingResult, rule
from hivewise_core.wire import DisputeMember, DisputeView
from hivewise_server.context import ServerContext
from hivewise_server.handlers import RuleArgs, refuse_nul
from hivewise_server.principals import Caller, resolve_caller
from hivewise_server.routes import RouteSpec, ctx_of, envelope, run_path_handler


def _views(ctx: ServerContext, caller: Caller) -> list[DisputeView]:
    """The open disputes in the scopes the caller reads, by opened_at, each member read as
    the caller (one with no row shows with no citation)."""
    reader = caller.reader
    scopes = None if reader.scopes is None else sorted(reader.scopes)
    views: list[DisputeView] = []
    for dispute in ctx.store.list_disputes(scopes=scopes):
        members: list[DisputeMember] = []
        for member_id in dispute.item_ids:
            item = ctx.store.get(member_id, reader)
            if item is None:
                members.append(DisputeMember(id=member_id, citation=None))
                continue
            members.append(
                DisputeMember(
                    id=member_id,
                    citation=serving._citation(item),
                    valid_from_explicit=item.core.valid_from_explicit,
                )
            )
        views.append(
            DisputeView(id=dispute.id, scope=dispute.scope, owner=dispute.owner, members=members)
        )
    return views


async def list_disputes(request: Request) -> Response:
    """GET /v1/disputes: `{"data": [DisputeView...]}`. It has no body, so nothing is
    awaited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    with caller.acting(ctx.store):
        views = _views(ctx, caller)
    return envelope(views)


def _rule(
    ctx: ServerContext, caller: Caller, person: str, dispute_id: str, args: RuleArgs
) -> RulingResult:
    """Rule on the dispute as `person` with the one outcome `args` sets; a claim is stored as
    the server's redaction rules and blocklist leave it (`rule`)."""
    given = [
        (outcome, value)
        for outcome, value in (
            (RulingOutcome.KEEP, args.keep),
            (RulingOutcome.REPLACE, args.replace),
            (RulingOutcome.CONTEXTS, args.contexts),
        )
        if value is not None
    ]
    if len(given) != 1:
        raise ValueError("give exactly one of keep, replace or contexts")
    refuse_nul("kb rule text", (args.keep, args.replace, args.contexts))
    [(outcome, value)] = given
    keeps = outcome is RulingOutcome.KEEP
    return rule(
        ctx.store,
        dispute_id,
        outcome=outcome,
        owner=person,
        claim=None if keeps else value,
        keep_id=value if keeps else None,
        context=ctx.ingest_context(),
        blocklist=ctx.config.privacy.blocklist,
        actor=caller.actor,
    )


async def rule_dispute(request: Request) -> Response:
    """POST /v1/disputes/{dispute_id}/rule: `{"data": RulingResult}`. Not exactly one
    outcome, and a tombstoned claim (`RulingBlocked`), answer 400 with the reason; a dispute
    that is absent, closed or not the caller's answers 404."""
    return await run_path_handler(request, RuleArgs, _rule, param="dispute_id", human_action="rule")


ROUTES: list[RouteSpec] = [
    ("/v1/disputes", ["GET"], list_disputes),
    ("/v1/disputes/{dispute_id}/rule", ["POST"], rule_dispute),
]
