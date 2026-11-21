"""The six tools and the review of the server's queue, as the resolved caller: the one set of
handlers the MCP tools at /mcp and the JSON routes both call.

Every function takes the context and the caller first and returns the serving model. It runs
inside the one `caller.acting(ctx.store)` block its route or tool entered, never enters one
itself (acting_for does not nest) and awaits nothing. Its arguments are a pydantic model, so
both transports validate alike.

Review is a human step: the queue holds claims and excerpts no person has reviewed yet,
injection-suspect ones among them, so listing, accepting and rejecting need the person in
person. The server reviews only `kb_add` candidates, flagged `kb_ask` questions and team-source
candidates, in scopes the reviewer reads now; any other candidate on the team store is
reviewed through the CLI that holds its author's key. A flagged question is reviewed only by
its reviewer, and a team source's candidate only by the source's owner and delegate, while
both its stored opt-in and the current `[[sources]]` name them and they read its scope
(`reviewed_sources`, `reviewable`); a linked speaker is a candidate's author, never its
reviewer. The expired ones a person lists and requeues are only their own `kb_add`
candidates, the expired flagged questions they review and the expired candidates of the
sources they review (`mine`).

The owner of a source in `[[sources]]` opts it in and out here (`source_opt_in`,
`source_opt_out`); its owner and delegate, and an admin, see its status (`sources_list`).
The people who review a source read and dismiss its needs-review chunks
(`needs_review_list`, `needs_review_dismiss`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from hivewise_core import serving
from hivewise_core.config import SourceConfig
from hivewise_core.errors import NotFound
from hivewise_core.feedback import FeedbackResult, kb_feedback
from hivewise_core.ingest_context import (
    KB_ASK_HARVESTER_ID,
    is_kb_add,
    is_kb_ask,
    source_harvester_id,
)
from hivewise_core.questions import TOPIC_MAX, TOPICS_MAX, AskResult, kb_ask
from hivewise_core.records import NeedsReviewChunk, Principal, SourceState
from hivewise_core.review import (
    AcceptReport,
    QueueDocument,
    accept,
    expired_documents,
    queue,
    reject,
    requeue,
)
from hivewise_core.schema import ITEM_ID_PATTERN, Author, Item, Kind, Scope
from hivewise_core.serving import ANSWER_K_MAX, AddResult, Answer, Brief, Citation
from hivewise_core.sources import (
    dismiss_needs_review,
    needs_review_for,
    opt_in,
    opt_out,
    reviews_candidate,
    source_digest,
    source_ready,
    sources_reviewed_by,
)
from hivewise_core.store import SEARCH_MAX
from hivewise_core.tool_args import utc
from hivewise_core.wire import REMOVED_CONNECTOR, REPLACED_CONNECTOR, SourceStatus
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
        default=None, max_length=TOPICS_MAX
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


class AnswerRefArgs(_Args):
    """The proposed answer a confirm or reject names, by id."""

    answer: str = Field(pattern=ITEM_ID_PATTERN)


class SourceRefArgs(_Args):
    """The source an opt-in or opt-out names, and, for an opt-in, the digest of the source
    the owner read (`SourceStatus.digest`), which must still be the source's."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ChunkRefArgs(_Args):
    """The needs-review chunk a dismiss names, by id."""

    chunk: str = Field(pattern=ITEM_ID_PATTERN)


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
        scope = _bot_scope(caller) if caller.is_bot else f"person:{caller.person_id}"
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

    A given scope is used as it is. Without one: a bot's one bound scope (`_bot_scope`, as
    `_add_scope` takes it; several are a `ValueError`); a person's one team, `team:<t>`; a
    person in no team or in several is a `ValueError`. A scope the caller cannot read, or a
    bot with no bound scope, is `Forbidden("forbidden_scope")`, audited `refused_ask`.
    """
    if scope is None:
        if caller.is_bot:
            scope = _bot_scope(caller)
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


def _bot_scope(caller: Caller) -> str | None:
    """A bot's one bound scope, for a kb_add or kb_ask that names none; None when it has
    none to read, and `ValueError` when it is bound to several.

    A bot's reader holds its bound scopes (those its on-behalf-of person reads).
    """
    bound = sorted(caller.reader.scopes or ())
    if len(bound) > 1:
        raise ValueError("scope is required for a bot bound to several scopes")
    return bound[0] if bound else None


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


def _reviews_question(caller: Caller, item: Item) -> bool:
    """Whether the caller is the reviewer of a flagged kb_ask question: its
    `question_state.assigned_expert`, or, when it has none, an admin who did not ask it.

    In a team or org scope the reviewer kb_ask chose is never the asker, so there a person
    never reviews their own flagged question, whatever role they hold; with no reviewer and
    no other admin it waits. The asker is its reviewer only where kb_ask chose them: in their
    own `person:<id>` scope, where they are its only reader, and for a bot's question, whose
    reviewer is the bot token's owner.
    """
    if not is_kb_ask(item) or item.core.question is None:
        return False
    state = item.question_state
    expert = None if state is None else state.assigned_expert
    if expert is not None:
        return expert == caller.person_id
    return caller.admin and caller.person_id != item.core.question.asked_by


def reviewed_sources(ctx: ServerContext, caller: Caller) -> list[SourceState]:
    """The opted-in sources whose candidates the caller reviews, by name: none unless the
    caller is a person in person; else those both the stored state and the current
    `[[sources]]` name them in as owner or delegate, while they read the source's scope
    (`sources_reviewed_by`). So review rights follow the config the server runs with."""
    if not caller.is_human or caller.person_id is None:
        return []
    return sources_reviewed_by(
        ctx.store, caller.person_id, configs=ctx.config.sources, graph=ctx.graph()
    )


def _queue_ids(sources: Sequence[SourceState]) -> list[str]:
    """The kb_ask harvester id, then each of `sources`' harvester ids."""
    return [KB_ASK_HARVESTER_ID, *(source_harvester_id(state.name) for state in sources)]


def queue_ids(ctx: ServerContext, caller: Caller) -> list[str]:
    """The harvester ids the caller's server queue reaches beyond their own candidates: the
    flagged questions', then each reviewed source's (`reviewed_sources`)."""
    return _queue_ids(reviewed_sources(ctx, caller))


def reviewable(caller: Caller, *, sources: Sequence[SourceState] = ()) -> Callable[[Item], bool]:
    """Whether a candidate is one the caller reviews on the server, in a scope the caller
    reads now: a kb_add candidate (the queue reaches only the caller's own), a flagged
    kb_ask question the caller reviews (`_reviews_question`), or a candidate of one of
    `sources`, the sources the caller reviews, in that source's opted-in scope
    (`reviews_candidate`). A kb_ask candidate passes only the second branch, and a team
    source's candidate only the third, so a linked speaker, its author, never reviews it.
    Read access is checked when the queue is read, since it can be lost after the candidate
    was queued; such a candidate is answered as an absent one."""

    def passes(item: Item) -> bool:
        if not caller.reader.can_read(item.core.scope):
            return False
        if is_kb_add(item) or _reviews_question(caller, item):
            return True
        return reviews_candidate(item, sources)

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


def reviewable_queue(ctx: ServerContext, caller: Caller, person: str) -> list[QueueDocument]:
    """The caller's reviewable queue as `person`, one entry per document, oldest first: their
    own candidates, and the flagged questions and the candidates of the sources they review
    in the scopes their reader reads (the store's reader-scoped query keeps only those),
    each kept by `reviewable`."""
    sources = reviewed_sources(ctx, caller)
    return queue(
        ctx.store,
        reviewer=person,
        only=reviewable(caller, sources=sources),
        harvester_ids=_queue_ids(sources),
        reader=caller.reader,
    )


def review_list(ctx: ServerContext, caller: Caller) -> list[QueueDocument]:
    """The caller's reviewable candidates, one entry per document, oldest first."""
    reviewer = _reviewer(ctx, caller, "review_list")
    return reviewable_queue(ctx, caller, reviewer)


def review_accept(ctx: ServerContext, caller: Caller, args: AcceptArgs) -> AcceptReport:
    """Approve, as the reviewer, and write what each target names in the caller's reviewable
    queue. A kb_add candidate, a flagged question and a team-source candidate are verified by
    their approval (ingest step 1 checks a question's approver is its reviewer, and a team
    source's is its owner or delegate), so nothing is signed; a target outside that queue is
    listed in `not_found`, as an absent one is, and a team-source candidate whose opt-in no
    longer stands in `not_current`."""
    reviewer = _reviewer(ctx, caller, "review_accept")
    sources = reviewed_sources(ctx, caller)
    return accept(
        ctx.store,
        args.targets,
        reviewer=reviewer,
        approver=reviewer,
        actor=caller.actor,
        include_flagged=args.include_flagged,
        context=ctx.ingest_context(),
        signer=None,
        only=reviewable(caller, sources=sources),
        harvester_ids=_queue_ids(sources),
        reader=caller.reader,
    )


def review_reject(ctx: ServerContext, caller: Caller, args: RejectArgs) -> list[str]:
    """Discard each named candidate in the caller's reviewable queue; the ids discarded. Any
    other id is skipped, as an absent one is."""
    reviewer = _reviewer(ctx, caller, "review_reject")
    sources = reviewed_sources(ctx, caller)
    return reject(
        ctx.store,
        args.item_ids,
        reviewer=reviewer,
        actor=caller.actor,
        only=reviewable(caller, sources=sources),
        harvester_ids=_queue_ids(sources),
        reader=caller.reader,
    )


def mine(caller: Caller, *, sources: Sequence[SourceState] = ()) -> Callable[[Item], bool]:
    """Whether an item, in a scope the caller reads now, is one of the caller's own kb_add
    candidates, a flagged question the caller reviews (`_reviews_question`), or an item of
    one of `sources`, the sources the caller reviews, in its opted-in scope
    (`reviews_candidate`): the expired items the caller lists and requeues on the server.
    Another person's kb_add candidate in a scope both read, a flagged question someone else
    reviews (its asker's included), and a team-source item of a source the caller does not
    review, are answered as absent ones."""

    def passes(item: Item) -> bool:
        if not caller.reader.can_read(item.core.scope):
            return False
        if is_kb_add(item):
            return item.core.author.person_id == caller.person_id
        return _reviews_question(caller, item) or reviews_candidate(item, sources)

    return passes


def review_expired(ctx: ServerContext, caller: Caller) -> list[QueueDocument]:
    """The caller's own expired kb_add candidates, the expired flagged questions they review
    and the expired candidates of the sources they review (`mine`), grouped as the queue is;
    those of the queue's harvester ids are read past the search cap (`queue_ids`). Its route
    refuses anyone but a person in person first (action `review_expired`)."""
    sources = reviewed_sources(ctx, caller)
    return expired_documents(
        ctx.store,
        reader=caller.reader,
        only=mine(caller, sources=sources),
        harvester_ids=_queue_ids(sources),
    )


def review_requeue(ctx: ServerContext, caller: Caller, args: RequeueArgs) -> list[str]:
    """Move the caller's own expired kb_add candidates, the expired flagged questions they
    review and the expired candidates of the sources they review, that the target names, back
    into the queue; the ids moved. A target naming none of them is `NotFound`, another
    person's included; text holding U+0000 is refused first (`ValueError`). Its route
    refuses anyone but a person in person before the body is read (action `review_requeue`)."""
    refuse_nul("requeue target", (args.target,))
    sources = reviewed_sources(ctx, caller)
    return requeue(
        ctx.store,
        args.target,
        reader=caller.reader,
        actor=caller.actor,
        only=mine(caller, sources=sources),
        harvester_ids=_queue_ids(sources),
    )


def visible_sources(ctx: ServerContext, caller: Caller) -> list[SourceConfig]:
    """The configured sources whose owner or delegate is the caller's person, every one for
    an admin; in config order."""
    if caller.admin:
        return list(ctx.config.sources)
    person = caller.person_id
    if person is None:
        return []
    return [config for config in ctx.config.sources if person in (config.owner, config.delegate)]


def source_status(ctx: ServerContext, caller: Caller, config: SourceConfig) -> SourceStatus:
    """The configured source as the caller sees it (see `SourceStatus`).

    Its readiness is `source_ready` against the config and `[models]` the server runs with.
    The waiting counts are of the candidates of the stored opt-in's scope that the caller
    reads: the queue of its harvester id through the caller's reader, kept to that scope
    (`reviews_candidate`), so a caller who does not read the scope counts none and a
    candidate outside the opted-in scope is not counted. They are not tied to who reviews
    them: an admin, or a person a new config names before the owner opts in again, counts
    candidates their own review list does not show. `needs_review` counts the chunks the
    caller reads whose scope is both the stored state's and the config's. With no stored
    state all are zero.
    """
    models = ctx.config.models
    state = ctx.store.get_source_state(config.name)
    documents = candidates = needs_review = 0
    if state is not None:
        stored = [state]
        waiting = queue(
            ctx.store,
            reviewer=None,
            harvester_ids=[source_harvester_id(config.name)],
            reader=caller.reader,
            only=lambda item: reviews_candidate(item, stored),
        )
        documents = len(waiting)
        candidates = sum(len(document.items) for document in waiting)
        chunks = ctx.store.list_needs_review(config.name, reader=caller.reader)
        needs_review = sum(
            1 for chunk in chunks if chunk.scope == state.scope and chunk.scope == config.scope
        )
    return SourceStatus(
        name=config.name,
        scope=config.scope,
        connector=config.connector,
        owner=config.owner,
        delegate=config.delegate,
        options=dict(config.options),
        excerpts=config.excerpts,
        digest=source_digest(config, models),
        opted_in=state is not None and state.opted_in_at is not None,
        ready=source_ready(config, state, models=models, graph=ctx.graph()),
        paused=None if state is None else state.paused,
        last_ok=None if state is None else state.last_ok,
        next_run=None if state is None else state.next_run,
        documents_waiting=documents,
        candidates_waiting=candidates,
        spend={} if state is None else dict(state.spend),
        needs_review=needs_review,
        dropped_chunks=0 if state is None else state.dropped_chunks,
        flagged_chunks=0 if state is None else state.flagged_chunks,
        last_ignored=0 if state is None else state.last_ignored,
        last_retrying=0 if state is None else state.last_retrying,
    )


def removed_source_status(
    ctx: ServerContext,
    caller: Caller,
    state: SourceState,
    *,
    replaced: bool = False,
) -> SourceStatus:
    """A source whose state is stored but that no config names, as its stored owner or an
    admin sees it: its name, scope, owner and delegate as stored, connector "(removed)", no
    options or digest, `ready` "not_configured", and its runs' health. Nothing waiting is
    computed: no one reviews a removed source, and its owner's only act is the opt-out, which
    discards its queue and every chunk.

    With `replaced`, the source is configured but its config names another owner, and the
    caller is the owner the stored state names: shown the same way, with connector
    "(owner replaced)" and `ready` "owner_replaced". Its stored owner's only act is again the
    opt-out; review rights follow the current config."""
    return SourceStatus(
        name=state.name,
        scope=state.scope,
        connector=REPLACED_CONNECTOR if replaced else REMOVED_CONNECTOR,
        owner=state.owner,
        delegate=state.delegate,
        options={},
        digest="",
        opted_in=state.opted_in_at is not None,
        ready="owner_replaced" if replaced else "not_configured",
        paused=state.paused,
        last_ok=state.last_ok,
        next_run=state.next_run,
        documents_waiting=0,
        candidates_waiting=0,
        spend=dict(state.spend),
        needs_review=0,
        dropped_chunks=state.dropped_chunks,
        flagged_chunks=state.flagged_chunks,
        last_ignored=state.last_ignored,
        last_retrying=state.last_retrying,
    )


def _owns_stored(caller: Caller, state: SourceState) -> bool:
    """Whether the caller is the state's stored owner, or an admin."""
    return caller.admin or (caller.person_id is not None and state.owner == caller.person_id)


def _replaced_owner(caller: Caller, state: SourceState, config: SourceConfig) -> bool:
    """Whether the caller is a person, not an admin, whom the state names as its stored owner
    while the source's config names neither them as owner nor as delegate: an owner the
    operator replaced, who may still withdraw the opt-in the state records."""
    person = caller.person_id
    return (
        not caller.admin
        and person is not None
        and state.owner == person
        and person not in (config.owner, config.delegate)
    )


def sources_list(ctx: ServerContext, caller: Caller) -> list[SourceStatus]:
    """The status of each source the caller sees (`visible_sources`), in config order; then,
    by name, each opted-in source whose stored owner is the caller and that either no config
    names (every one for an admin) or whose config names someone else as owner and does not
    name the caller (a replaced owner), so its stored owner can opt it out. Neither gives a
    review right. A delegate the config no longer names does not see it."""
    listed = [source_status(ctx, caller, config) for config in visible_sources(ctx, caller)]
    configs = {config.name: config for config in ctx.config.sources}
    for state in ctx.store.list_source_states():
        if state.opted_in_at is None:
            continue
        config = configs.get(state.name)
        if config is None:
            if _owns_stored(caller, state):
                listed.append(removed_source_status(ctx, caller, state))
        elif _replaced_owner(caller, state, config):
            listed.append(removed_source_status(ctx, caller, state, replaced=True))
    return listed


def _visible(ctx: ServerContext, caller: Caller, name: str) -> SourceConfig | None:
    """The source named `name` among those the caller sees, else None."""
    return next((config for config in visible_sources(ctx, caller) if config.name == name), None)


def source_opt_in(ctx: ServerContext, caller: Caller, args: SourceRefArgs) -> SourceStatus:
    """Opt the named source in as its owner, who names the digest they read; its status.

    A name no source the caller sees has is `NotFound`; anyone but the owner reading the
    scope is refused by `opt_in` (`NotAuthorised`, audited `refused_opt_in`), which the
    route answers as `NotFound`, with or without a digest in the body, so every refused
    attempt is audited. The owner's opt-in without a digest is `ValueError`, and a digest
    that is no longer the source's is `StoreError`, with nothing written."""
    config = _visible(ctx, caller, args.name)
    if config is None or caller.person_id is None:
        raise NotFound("not found")
    graph = ctx.graph()
    owner = caller.person_id == config.owner and caller.person_id in graph.readers_of(config.scope)
    if args.digest is None and owner:
        raise ValueError("digest is required")
    # Anyone else reaches `opt_in` to be refused and audited there. Without a digest it is
    # given "", which no source's digest is, so even then nothing is opted in unread.
    opt_in(
        ctx.store,
        config,
        models=ctx.config.models,
        person_id=caller.person_id,
        graph=graph,
        now=ctx.clock(),
        actor=caller.actor,
        digest="" if args.digest is None else args.digest,
    )
    return source_status(ctx, caller, config)


def source_opt_out(ctx: ServerContext, caller: Caller, args: SourceRefArgs) -> SourceStatus:
    """Withdraw the named source's opt-in as its stored owner or an admin; its status.

    The source is one the caller sees; or one whose stored state names the caller as owner
    while no config names it (any such one for an admin) or its config names someone else
    as owner and not the caller (a replaced owner); the check reads the stored state. Those
    two are answered as `removed_source_status`. Any other name is `NotFound`; anyone but
    the stored owner or an admin is refused by `opt_out` (`NotAuthorised`, audited
    `refused_opt_out`), which the route answers as `NotFound`. The opt-out discards the
    source's queue, expired items and needs-review chunks; items already accepted stay
    served."""
    if caller.person_id is None:
        raise NotFound("not found")
    config = _visible(ctx, caller, args.name)
    replaced = False
    if config is None:
        configured = next((each for each in ctx.config.sources if each.name == args.name), None)
        stored = ctx.store.get_source_state(args.name)
        if stored is None:
            raise NotFound("not found")
        if configured is None:
            allowed = _owns_stored(caller, stored)
        else:
            allowed = replaced = _replaced_owner(caller, stored, configured)
        if not allowed:
            raise NotFound("not found")
    state = opt_out(
        ctx.store,
        args.name,
        person_id=caller.person_id,
        graph=ctx.graph(),
        now=ctx.clock(),
        actor=caller.actor,
    )
    if config is None:
        return removed_source_status(ctx, caller, state, replaced=replaced)
    return source_status(ctx, caller, config)


def needs_review_list(ctx: ServerContext, caller: Caller) -> list[NeedsReviewChunk]:
    """The needs-review chunks the caller reviews (`needs_review_for`): none unless the
    caller is a person in person."""
    if not caller.is_human or caller.person_id is None:
        return []
    return needs_review_for(
        ctx.store, caller.person_id, configs=ctx.config.sources, graph=ctx.graph()
    )


def needs_review_dismiss(ctx: ServerContext, caller: Caller, args: ChunkRefArgs) -> bool:
    """Dismiss a needs-review chunk the caller reviews and True (`dismiss_needs_review`);
    False, with nothing written, for any other id or a caller who is not a person in
    person."""
    if not caller.is_human or caller.person_id is None:
        return False
    return dismiss_needs_review(
        ctx.store,
        args.chunk,
        person_id=caller.person_id,
        configs=ctx.config.sources,
        graph=ctx.graph(),
        actor=caller.actor,
    )
