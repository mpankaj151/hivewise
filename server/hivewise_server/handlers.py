"""The six tools and the review of the kb_add queue, as the resolved caller: the one set of
handlers the MCP tools at /mcp and the JSON routes both call.

Every function takes the context and the caller first and returns the serving model. It runs
inside the one `caller.acting(ctx.store)` block its route or tool entered, never enters one
itself (acting_for does not nest) and awaits nothing. Its arguments are a pydantic model, so
both transports validate alike.

Review is a human step: the queue holds claims and excerpts no person has reviewed yet,
injection-suspect ones among them, so listing, accepting and rejecting need the person in
person. The server reviews only `kb_add` candidates in scopes the reviewer reads now; any
other candidate on the team store is reviewed through the CLI that holds its author's key.
The expired ones a person lists and requeues are only their own `kb_add` candidates (`mine`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from hivewise_core import serving
from hivewise_core.feedback import FeedbackResult, kb_feedback
from hivewise_core.ingest_context import is_kb_add
from hivewise_core.questions import TOPIC_MAX, AskResult, kb_ask
from hivewise_core.records import Principal
from hivewise_core.review import (
    AcceptReport,
    QueueDocument,
    accept,
    expired_documents,
    queue,
    reject,
    requeue,
)
from hivewise_core.schema import Author, Item, Kind, Scope
from hivewise_core.serving import ANSWER_K_MAX, AddResult, Answer, Brief, Citation
from hivewise_core.store import SEARCH_MAX
from hivewise_core.tool_args import utc
from hivewise_server.context import ServerContext
from hivewise_server.principals import Caller, Unauthenticated, forbid

# The harvester id of a kb_add candidate's author, until kb_add marks it as one.
SERVER_HARVESTER_ID = "server"


class _Args(BaseModel):
    """A handler's arguments: a body naming any other field is refused."""

    model_config = ConfigDict(extra="forbid")


class SearchArgs(_Args):
    query: str
    scope: str | None = None
    kinds: list[Kind] | None = None
    project: str | None = None
    topics: list[str] | None = None
    as_of: datetime | None = None
    k: int = Field(10, ge=1, le=SEARCH_MAX)


class AnswerArgs(_Args):
    question: str
    scope: str | None = None
    as_of: datetime | None = None
    k: int = Field(5, ge=1, le=ANSWER_K_MAX)


class BriefArgs(_Args):
    project: str | None = None
    scope: str | None = None
    since: datetime | None = None


class AddArgs(_Args):
    claim: str
    source_link: str
    kind: Kind = Kind.FACT
    project: str | None = None
    scope: str | None = None


class AskArgs(_Args):
    question: str
    where: str
    scope: str | None = None
    topics: list[Annotated[str, Field(max_length=TOPIC_MAX)]] | None = Field(
        default=None, max_length=8
    )


class FeedbackArgs(_Args):
    item_id: str
    value: Literal["helpful", "wrong"]
    note: str | None = None


class AcceptArgs(_Args):
    targets: list[str]
    include_flagged: bool = False


class RejectArgs(_Args):
    item_ids: list[str]


class RequeueArgs(_Args):
    """What to requeue: an expired item id, a document key or a document link."""

    target: str


class EmptyArgs(_Args):
    """No arguments: the body of a POST whose path names everything it acts on is `{}`."""


class ForgetArgs(_Args):
    """A forget's one option: also block the claim for every author (`kb forget
    --everyone`)."""

    everyone: bool = False


class RuleArgs(_Args):
    """A ruling's one outcome: the member to keep, or the claim that replaces every member, or
    the claim on which the members hold in different contexts."""

    keep: str | None = None
    replace: str | None = None
    contexts: str | None = None


def holds_nul(texts: Iterable[str | None]) -> bool:
    """Whether any text holds U+0000, which Postgres TEXT and JSONB can neither store nor
    query with. Every route and tool refuses such caller text before it reaches the store."""
    return any(text is not None and "\x00" in text for text in texts)


def refuse_nul(what: str, texts: Iterable[str | None]) -> None:
    """ValueError(`<what> must not contain U+0000`) when `holds_nul(texts)`."""
    if holds_nul(texts):
        raise ValueError(f"{what} must not contain U+0000")


def search(ctx: ServerContext, caller: Caller, args: SearchArgs) -> list[Citation]:
    """The items matching the query that the caller can read, best first; text holding
    U+0000 is refused first (`ValueError`)."""
    texts = (args.query, args.scope, args.project, *(args.topics or ()))
    refuse_nul("kb_search text", texts)
    return serving.kb_search(
        ctx.store,
        reader=caller.reader,
        query=args.query,
        scope=args.scope,
        kinds=args.kinds,
        project=args.project,
        topics=args.topics,
        as_of=utc(args.as_of),
        k=args.k,
        blocklist=ctx.config.privacy.blocklist,
    )


def answer(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
    """An answer from the items the caller can read; an outage is reported, never raised.
    Text holding U+0000 is refused first (`ValueError`)."""
    refuse_nul("kb_answer text", (args.question, args.scope))
    return serving.kb_answer(
        ctx.store,
        reader=caller.reader,
        question=args.question,
        answer_completer=ctx.answerer,
        scope=args.scope,
        as_of=utc(args.as_of),
        k=args.k,
        blocklist=ctx.config.privacy.blocklist,
        source_authority=ctx.config.ingest.source_authority,
    )


def brief(ctx: ServerContext, caller: Caller, args: BriefArgs) -> Brief:
    """The caller's brief as of the server's clock. A scope the caller cannot read (a bot's
    outside its binding among them) is simply empty: no error, so no oracle. Text holding
    U+0000 is refused first (`ValueError`)."""
    refuse_nul("kb_brief text", (args.project, args.scope))
    return serving.kb_brief(
        ctx.store,
        reader=caller.reader,
        project=args.project,
        scope=args.scope,
        since=utc(args.since),
        now=ctx.clock(),
        source_authority=ctx.config.ingest.source_authority,
    )


def add(ctx: ServerContext, caller: Caller, args: AddArgs) -> AddResult:
    """Queue the claim in the review queue of the person behind the caller.

    Text holding U+0000 is refused first (`ValueError`): Postgres TEXT and JSONB cannot store
    it. The scope is the one given, else a bot's one bound scope (several are a `ValueError`),
    else the caller's person scope; one the caller cannot read, or a bot with no bound scope
    to read, is `Forbidden("forbidden_scope")`, audited `refused_add`. The candidate waits for
    a bot's owner under the bot's label, else for the person the caller is, is bound to or
    acts for. The project is as given: the server has no working directory.
    """
    refuse_nul("kb_add text", (args.claim, args.source_link, args.project, args.scope))
    scope = _add_scope(ctx, caller, args.scope)
    return serving.kb_add(
        ctx.store,
        claim=args.claim,
        kind=args.kind,
        source_link=args.source_link,
        scope=Scope.parse(scope),
        author=_author(ctx, caller),
        screen_completer=ctx.screener,
        screen_budget=ctx.screen_budget,
        blocklist=ctx.config.privacy.blocklist,
        project=args.project,
    )


def _add_scope(ctx: ServerContext, caller: Caller, scope: str | None) -> str:
    """The scope a kb_add queues into; see `add`."""
    if scope is None:
        if caller.is_bot:
            # A bot's reader holds its bound scopes (those its on-behalf-of person reads).
            bound = sorted(caller.reader.scopes or ())
            if len(bound) > 1:
                raise ValueError("scope is required for a bot bound to several scopes")
            scope = bound[0] if bound else None
        else:
            scope = f"person:{caller.person_id}"
    if scope is None or not caller.reader.can_read(scope):
        forbid(ctx, caller, "forbidden_scope", action="add")
    return scope


def ask(ctx: ServerContext, caller: Caller, args: AskArgs) -> AskResult:
    """Open the caller's question; any caller may ask: a person, an agent or a bot (D25).

    Text holding U+0000 is refused first (`ValueError`). The scope is `_ask_scope`'s. The
    asker is the person behind the caller, as `_author` names a kb_add candidate's: a bot's
    owner under the bot's label. A bot's flagged question waits for the bot token's owner;
    any other's reviewer is `kb_ask`'s to choose. `kb_ask` caps, redacts and screens the
    question, `where` and the topics, and refuses a scope the asker does not read.
    """
    refuse_nul("kb_ask text", (args.question, args.where, args.scope, *(args.topics or ())))
    scope = _ask_scope(ctx, caller, args.scope)
    token = caller.token
    reviewer = token.owner if caller.is_bot and token is not None else None
    return kb_ask(
        ctx.store,
        question=args.question,
        where=args.where,
        scope=Scope.parse(scope),
        topics=args.topics,
        asker=_author(ctx, caller),
        reader=caller.reader,
        reviewer=reviewer,
        screen_completer=ctx.screener,
        screen_budget=ctx.screen_budget,
        blocklist=ctx.config.privacy.blocklist,
        context=ctx.ingest_context(),
        actor=caller.actor,
    )


def _ask_scope(ctx: ServerContext, caller: Caller, scope: str | None) -> str:
    """The scope a kb_ask opens its question in.

    A given scope is used as it is. Without one: a bot's one bound scope, as `_add_scope`
    takes it (several are a `ValueError`); a person's one team, `team:<t>`; a person in no
    team or in several is a `ValueError`. A scope the caller cannot read, or a bot with no
    bound scope, is `Forbidden("forbidden_scope")`, audited `refused_ask`.
    """
    if scope is None:
        if caller.is_bot:
            bound = sorted(caller.reader.scopes or ())
            if len(bound) > 1:
                raise ValueError("scope is required for a bot bound to several scopes")
            scope = bound[0] if bound else None
        else:
            if caller.person_id is None:  # only a bot has no person
                raise Unauthenticated()
            teams = ctx.person(caller.person_id).teams
            if len(teams) != 1:
                raise ValueError("scope is required: you belong to no team or to several")
            scope = f"team:{teams[0]}"
    if scope is None or not caller.reader.can_read(scope):
        forbid(ctx, caller, "forbidden_scope", action="ask")
    return scope


def _author(ctx: ServerContext, caller: Caller) -> Author:
    """The candidate's author, whose queue it waits in; kb_add marks it as its own. It is
    also a kb_ask question's asker, which kb_ask marks as its own."""
    token = caller.token
    if caller.is_bot and token is not None:
        return Author(
            person_id=token.owner, display_name=token.label, harvester_id=SERVER_HARVESTER_ID
        )
    if caller.person_id is None:  # only a bot has no person, and a bot was answered above
        raise Unauthenticated()
    person = ctx.person(caller.person_id)
    return Author(
        person_id=person.person_id,
        display_name=person.display_name,
        harvester_id=SERVER_HARVESTER_ID,
    )


def feedback(
    ctx: ServerContext, caller: Caller, args: FeedbackArgs, *, as_agent: bool = False
) -> FeedbackResult:
    """Record the caller's vote. With `as_agent`, a person in person votes as their agent
    (`agent:<person>`), whose vote never counts toward the contested threshold: the MCP
    tool passes it, since whatever calls /mcp is an agent client. Agents and bots vote as
    themselves either way. Text holding U+0000 is refused first (`ValueError`), before the
    note's screen spends anything."""
    refuse_nul("kb_feedback text", (args.item_id, args.note))
    principal = caller.principal
    if as_agent and caller.is_human:
        principal = Principal(
            id=f"agent:{caller.person_id}", person_id=caller.person_id, kind="agent"
        )
    return kb_feedback(
        ctx.store,
        item_id=args.item_id,
        principal=principal,
        value=args.value,
        note=args.note,
        reader=caller.reader,
        screen_completer=ctx.screener,
        screen_budget=ctx.screen_budget,
        blocklist=ctx.config.privacy.blocklist,
        context=ctx.ingest_context(),
        actor=caller.actor,
    )


def reviewable(caller: Caller) -> Callable[[Item], bool]:
    """Whether a candidate is one the caller reviews on the server: a kb_add candidate in a
    scope the caller reads now. Read access is checked when the queue is read, since it can
    be lost after the candidate was queued; such a candidate is answered as an absent one."""

    def passes(item: Item) -> bool:
        return is_kb_add(item) and caller.reader.can_read(item.core.scope)

    return passes


def human_person(
    ctx: ServerContext, caller: Caller, action: str, *, related_id: str | None = None
) -> str:
    """The person the caller is in person, else `humans_only`, audited `refused_<action>`
    with `related_id`, before anything is read or written. A human-only route calls it first,
    in its own acting block (`run_path_handler`, `run_handler`'s `human_action`)."""
    if not caller.is_human or caller.person_id is None:
        forbid(ctx, caller, "humans_only", action=action, related_id=related_id)
    return caller.person_id


def _reviewer(
    ctx: ServerContext,
    caller: Caller,
    action: Literal["review_list", "review_accept", "review_reject"],
) -> str:
    """The person reviewing: the caller in person, else `humans_only`, audited
    `refused_<action>`, with nothing listed, approved or discarded."""
    return human_person(ctx, caller, action)


def review_list(ctx: ServerContext, caller: Caller) -> list[QueueDocument]:
    """The caller's reviewable candidates, one entry per document, oldest first."""
    reviewer = _reviewer(ctx, caller, "review_list")
    return queue(ctx.store, reviewer=reviewer, only=reviewable(caller))


def review_accept(ctx: ServerContext, caller: Caller, args: AcceptArgs) -> AcceptReport:
    """Approve and write what each target names in the caller's reviewable queue. A kb_add
    candidate is verified by its approval, so nothing is signed; a target outside that queue
    is listed in `not_found`, as an absent one is."""
    reviewer = _reviewer(ctx, caller, "review_accept")
    return accept(
        ctx.store,
        args.targets,
        reviewer=reviewer,
        approver=reviewer,
        actor=caller.actor,
        include_flagged=args.include_flagged,
        context=ctx.ingest_context(),
        signer=None,
        only=reviewable(caller),
    )


def review_reject(ctx: ServerContext, caller: Caller, args: RejectArgs) -> list[str]:
    """Discard each named candidate in the caller's reviewable queue; the ids discarded. Any
    other id is skipped, as an absent one is."""
    reviewer = _reviewer(ctx, caller, "review_reject")
    return reject(
        ctx.store, args.item_ids, reviewer=reviewer, actor=caller.actor, only=reviewable(caller)
    )


def mine(caller: Caller) -> Callable[[Item], bool]:
    """Whether an item is one of the caller's own kb_add candidates, in a scope the caller
    reads now: the expired items the caller lists and requeues on the server. Another
    person's, in a scope both read, is answered as an absent one."""

    def passes(item: Item) -> bool:
        return (
            is_kb_add(item)
            and item.core.author.person_id == caller.person_id
            and caller.reader.can_read(item.core.scope)
        )

    return passes


def review_expired(ctx: ServerContext, caller: Caller) -> list[QueueDocument]:
    """The caller's own expired kb_add candidates (`mine`), grouped as the queue is. Its
    route refuses anyone but a person in person first (action `review_expired`)."""
    return expired_documents(ctx.store, reader=caller.reader, only=mine(caller))


def review_requeue(ctx: ServerContext, caller: Caller, args: RequeueArgs) -> list[str]:
    """Move the caller's own expired kb_add candidates the target names back into their
    queue; the ids moved. A target naming none of them is `NotFound`, another person's
    included; text holding U+0000 is refused first (`ValueError`). Its route refuses anyone
    but a person in person before the body is read (action `review_requeue`)."""
    refuse_nul("requeue target", (args.target,))
    return requeue(
        ctx.store, args.target, reader=caller.reader, actor=caller.actor, only=mine(caller)
    )
