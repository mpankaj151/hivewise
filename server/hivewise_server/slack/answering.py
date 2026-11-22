"""What a Slack request does after its acknowledgement: a question answered as the person the
asker's Slack id is linked to, and each cited answer audited once it was posted.

Each job acts through `person_caller`, never an admin, and calls the same `handlers.answer`
the HTTP routes and MCP tools use, inside the one acting block, with no Slack call in it.

A mention is answered in its thread only by an answer from its own `kb_answer` call, scoped
to the channel's mapped scope and read as that scope alone, and only when `thread_scope`
finds the channel private, shared with no one, and every member a linked reader of the scope,
checked again right before the reply is sent. Anything else is answered privately.

A pressed button (`act`) acts for the person the presser's Slack id is linked to at press
time: a confirm or reject through the notifier's own `apply_action`, "Ask the team" through
`handlers.ask`, each in the one acting block, and what it did told to the presser alone.
"""

from __future__ import annotations

import re

from hivewise_connectors.slack_channel import slack_plain
from hivewise_core.errors import HivewiseError, NotAuthorised, NotFound, QuestionNotOpen
from hivewise_core.identities import person_for_slack_user
from hivewise_core.ingest_context import (
    SLACK_ANSWER,
    SLACK_DISPUTED,
    SLACK_FLAGGED,
    SLACK_SHOWN,
    audit,
    recall_withdrawn_citations,
)
from hivewise_core.notifier import Action, apply_action
from hivewise_core.questions import QUESTION_MAX
from hivewise_core.sanitize import one_line_safe
from hivewise_core.scopes import ScopeGraph
from hivewise_core.serving import Answer
from hivewise_core.slack import SlackError
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerArgs, AskArgs
from hivewise_server.principals import Caller, Forbidden, person_caller
from hivewise_server.slack.app import SlackApp
from hivewise_server.slack.link import Codes, codes_in, redeem_codes, redeemed_text
from hivewise_server.slack.payloads import BlockAction, Mention
from hivewise_server.slack.replies import (
    ASK_BLOCKED,
    ASK_DUPLICATE,
    ASK_FORBIDDEN,
    ASK_QUEUED,
    ASK_SCOPE,
    ASKED,
    CONFIRMED,
    NOT_FOUND,
    NOT_OPEN,
    REFUSED,
    REJECTED,
    SHOWN_CITATIONS,
    TOO_LONG,
    UNUSABLE,
    AskButton,
    Sent,
    SlackMessage,
    answer_message,
    code_seen,
    flagged,
    mention_link,
    not_linked,
    plain,
    post_private,
    post_thread,
    read_ask,
    usage,
)
from hivewise_server.transports.slack import read_action

# The sharing flags `conversations.info` must show, each exactly False, for a thread reply.
SHARING_FLAGS = ("is_shared", "is_ext_shared", "is_org_shared", "is_pending_ext_shared")
# How many pages of MEMBERS_PER_PAGE ids a channel's member list may take: a channel of more
# than 1,000 members is never answered in a thread.
MEMBER_PAGES = 5
MEMBERS_PER_PAGE = 200
# A user mention, `<@U…>` or `<@U…|label>`: the id, then an optional label holding no `<`,
# `>` or `|`. Used with `.sub`; linear, no nested quantifier (ruling R7-1).
BOT_MENTION = re.compile(r"<@([UW][A-Z0-9]{1,20})(?:\|[^<>|]*)?>")

_RECORDED = {"answered": SLACK_ANSWER, "disputed": SLACK_DISPUTED}


def record_answer(ctx: ServerContext, answer: Answer, *, person_id: str, sent: Sent) -> None:
    """One audit row, ids only, per citation the reply showed (the first SHOWN_CITATIONS):
    the citation's id, the asker as actor, and `sent.post` as the related id. Written outside
    any acting block or batch.

    An answered or disputed reply writes SLACK_ANSWER or SLACK_DISPUTED, or SLACK_FLAGGED
    when its answer was replaced by FLAGGED_ANSWER. Any other (`unknown` or `unavailable`)
    still listed its citations' claims, flagged or not, so a reply Slack keeps (`sent.post`
    set) writes SLACK_SHOWN, and an ephemeral one nothing. Then, for a kept reply, whatever
    its status, every citation withdrawn since the answer was read has the reply recalled
    (`recall_withdrawn_citations`): a withdrawal that committed before these rows found
    nothing to recall, and one that committed between two of them recalled the reply over
    the citations recorded by then, so its row is widened to them all.
    """
    shown = answer.citations[:SHOWN_CITATIONS]
    action = _RECORDED.get(answer.status)
    if action is not None and flagged(answer):
        action = SLACK_FLAGGED
    if action is None and sent.post is not None:
        action = SLACK_SHOWN
    if action is not None:
        for citation in shown:
            audit(
                ctx.store,
                action=action,
                item_id=citation.id,
                actor=person_id,
                related_id=sent.post,
                now=ctx.clock(),
            )
    if sent.post is not None:
        recall_withdrawn_citations(
            ctx.store,
            {c.id: c.scope for c in shown},
            now=ctx.clock(),
            actor=person_id,
            post=sent.post,
        )


def answer_privately(
    ctx: ServerContext,
    app: SlackApp,
    *,
    person_id: str,
    slack_user: str,
    channel: str,
    question: str,
) -> None:
    """`question` answered from what `person_id` can read and shown to `slack_user` alone;
    audited only when Slack took the reply."""
    caller = person_caller(ctx, person_id)
    with caller.acting(ctx.store):
        # model_validate keeps AnswerArgs' own default k; mypy reads Field(5, ...) as required.
        args = AnswerArgs.model_validate({"question": question})
        answer = handlers.answer(ctx, caller, args)
    message = answer_message(answer, question=question, ask_scope=None)
    sent = post_private(app, user=slack_user, channel=channel, message=message)
    if sent is not None:
        record_answer(ctx, answer, person_id=person_id, sent=sent)


def answer_command(
    ctx: ServerContext, app: SlackApp, *, slack_user: str, channel: str, question: str
) -> None:
    """A slash command's question, answered privately (`answer_privately`) as the person
    `slack_user` is linked to when the job runs, read again here as a button press does
    (ruling T7-2): a link changed since the acknowledgement answers as the new person, and a
    typist linked to no one by then is told how to link, and nothing else."""
    person = person_for_slack_user(ctx.store.list_persons(), slack_user)
    if person is None:
        post_private(app, user=slack_user, channel=channel, message=plain(not_linked(ctx, app)))
        return
    answer_privately(
        ctx,
        app,
        person_id=person.person_id,
        slack_user=slack_user,
        channel=channel,
        question=question,
    )


def mention_question(text: str, *, bot_user: str) -> str:
    """A mention's question: `text` with every mention of `bot_user` removed, then as people
    read it (`slack_plain`: any other mention is `[REDACTED:name]`, entities unescaped), then
    one line (`one_line_safe`)."""
    stripped = BOT_MENTION.sub(
        lambda match: "" if match.group(1) == bot_user else match.group(0), text
    )
    return one_line_safe(slack_plain(stripped))


def _private_and_unshared(app: SlackApp, channel: str) -> bool:
    """Whether `conversations.info` shows `channel` private (`is_private` present and exactly
    True: a public channel is read by the whole workspace; ruling R5-1) and shared with no
    one (each of SHARING_FLAGS present and exactly False). A SlackError is False."""
    try:
        answer = app.client.call("conversations.info", channel=channel)
    except SlackError:
        return False
    info = answer.get("channel")
    if not isinstance(info, dict) or info.get("is_private") is not True:
        return False
    return all(flag in info and info[flag] is False for flag in SHARING_FLAGS)


def thread_scope(ctx: ServerContext, app: SlackApp, *, channel: str, asker: str) -> str | None:
    """The scope a reply in `channel`'s threads may show, or None: the reply is private.

    None unless `[slack.channels]` maps `channel`, `conversations.info` shows it private and
    shared with no one, and its whole member list (at most MEMBER_PAGES pages of
    MEMBERS_PER_PAGE ids; any SlackError, `too_many_pages` included, is None) reads, from
    the persons as stored now, read once after the list: every listed id but the app's own is
    the one person `person_for_slack_user` links it to, who can read the mapped scope, and so
    can `asker` (a person id). Nothing is cached: every reply asks again."""
    scope = app.config.channels.get(channel)
    if scope is None or not _private_and_unshared(app, channel):
        return None
    try:
        own = app.client.identity().user_id
        members = list(
            app.client.strings(
                "conversations.members",
                "members",
                channel=channel,
                limit=MEMBERS_PER_PAGE,
                max_pages=MEMBER_PAGES,
            )
        )
    except SlackError:
        return None
    persons = ctx.store.list_persons()
    graph = ScopeGraph.from_persons(persons)
    if not graph.can_read(asker, scope):
        return None
    for member in members:
        if member == own:
            continue
        person = person_for_slack_user(persons, member)
        if person is None or not graph.can_read(person.person_id, scope):
            return None
    return scope


def _private(app: SlackApp, mention: Mention, message: SlackMessage) -> Sent | None:
    return post_private(app, user=mention.user, channel=mention.channel, message=message)


def _spend_in_mention(ctx: ServerContext, app: SlackApp, mention: Mention, found: Codes) -> None:
    """Codes typed in a mention, in any position, among any words and whatever is glued to
    them: every one spent at once for the mentioner (rulings R2-1, T8-2 and FR-1), so no one
    else in the channel, which saw them, can redeem one; what that did is told privately with
    CODE_SEEN. The mention is never asked."""
    redeemed = redeem_codes(ctx, found, mention.user)
    _private(app, mention, plain(redeemed_text(ctx, redeemed) + " " + code_seen(ctx, app)))


def answer_mention(ctx: ServerContext, app: SlackApp, mention: Mention) -> None:
    """A mention of the app, answered as the person the mentioner's Slack id is linked to.

    In this order: the app's own mention is ignored; raw text or a question
    (`mention_question`) holding a sealed value's MAC anywhere (`codes_in`) spends every code
    in it for the mentioner and is never asked, whoever typed it; text holding U+0000 is
    UNUSABLE; a question whose first word, casefolded, is `link` shows how to link,
    redeeming nothing; a mentioner linked to no one is told how to link and nothing else; no
    question or `help` shows the usage, and a question past QUESTION_MAX is TOO_LONG. Then,
    when `thread_scope` names a scope, the answer comes from a `kb_answer` call scoped to it,
    read as that scope alone; an answered or disputed one goes in the thread only when
    `thread_scope` names the same scope again right before it is sent, and privately
    otherwise. With no thread scope the question is answered privately from what the person
    can read. Each reply Slack took is audited (`record_answer`).
    """
    if mention.user == app.client.identity().user_id:
        return
    question = mention_question(mention.text, bot_user=app.client.identity().user_id)
    found = codes_in(ctx, mention.text, question)
    if found.seen:
        _spend_in_mention(ctx, app, mention, found)
        return
    if "\x00" in mention.text:
        _private(app, mention, plain(UNUSABLE))
        return
    first = question.split(" ")[0].casefold()
    if first == "link":
        _private(app, mention, plain(mention_link(ctx, app)))
        return
    person = person_for_slack_user(ctx.store.list_persons(), mention.user)
    if person is None:
        _private(app, mention, plain(not_linked(ctx, app)))
        return
    if not question or first == "help":
        _private(app, mention, plain(usage(ctx, app)))
        return
    if len(question) > QUESTION_MAX:
        _private(app, mention, plain(TOO_LONG))
        return
    person_id = person.person_id
    scope = thread_scope(ctx, app, channel=mention.channel, asker=person_id)
    if scope is None:
        answer_privately(
            ctx,
            app,
            person_id=person_id,
            slack_user=mention.user,
            channel=mention.channel,
            question=question,
        )
        return
    caller = person_caller(ctx, person_id, only_scope=scope)
    with caller.acting(ctx.store):
        args = AnswerArgs.model_validate({"question": question, "scope": scope})
        answer = handlers.answer(ctx, caller, args)
    message = answer_message(answer, question=question, ask_scope=scope)
    if answer.status not in _RECORDED:
        shown = _private(app, mention, message)
        if shown is not None:
            record_answer(ctx, answer, person_id=person_id, sent=shown)
        return
    sent = None
    if thread_scope(ctx, app, channel=mention.channel, asker=person_id) == scope:
        sent = post_thread(
            app,
            channel=mention.channel,
            thread_ts=mention.thread_ts or mention.ts,
            message=message,
        )
    if sent is None:
        sent = _private(app, mention, message)
    if sent is not None:
        record_answer(ctx, answer, person_id=person_id, sent=sent)


def _settled(ctx: ServerContext, caller: Caller, action: Action, *, person_id: str) -> str:
    """What `action` did for `person_id`, the caller's person, through the notifier's own
    `apply_action` in the acting block: CONFIRMED or REJECTED; NOT_FOUND for NotFound and
    NotAuthorised alike, so a presser who may not settle the question learns nothing of it;
    NOT_OPEN for a question that is not active (a second press: QuestionNotOpen, raised only
    after the presser is found to read the question); REFUSED with the type of any other
    HivewiseError or ValueError."""
    try:
        with caller.acting(ctx.store):
            apply_action(
                ctx.store,
                action,
                person_id=person_id,
                context=ctx.ingest_context(),
                actor=person_id,
            )
    except (NotFound, NotAuthorised):
        return NOT_FOUND
    except QuestionNotOpen:
        return NOT_OPEN
    except (HivewiseError, ValueError) as exc:
        return REFUSED.format(type=type(exc).__name__)
    done = CONFIRMED if action.kind == "confirm_answer" else REJECTED
    return done.format(question_id=action.question_id, answer_id=action.answer_id)


def _asked(
    ctx: ServerContext,
    app: SlackApp,
    caller: Caller,
    button: AskButton,
    *,
    person_id: str,
    channel: str,
) -> str:
    """What "Ask the team" did for `person_id`, the caller's person: with no scope, a person
    in no team or in several is ASK_SCOPE, and nothing is asked; else `handlers.ask` in the
    acting block, which caps, redacts and screens the question as for any caller, `where`
    naming the workspace and `channel`. ASKED, ASK_DUPLICATE, ASK_QUEUED or ASK_BLOCKED by
    its outcome; ASK_FORBIDDEN for a scope the person cannot read, and alike for
    NotAuthorised and NotFound, so no refusal says more than another; REFUSED with the type
    of any other HivewiseError or ValueError."""
    if button.scope is None and len(ctx.person(person_id).teams) != 1:
        return ASK_SCOPE
    where = f"{app.client.identity().url} channel {channel}"
    try:
        with caller.acting(ctx.store):
            args = AskArgs(question=button.question, where=where, scope=button.scope)
            result = handlers.ask(ctx, caller, args)
    except (Forbidden, NotAuthorised, NotFound):
        return ASK_FORBIDDEN
    except (HivewiseError, ValueError) as exc:
        return REFUSED.format(type=type(exc).__name__)
    if result.outcome == "opened":
        return ASKED.format(id=result.id)
    if result.outcome == "duplicate":
        return ASK_DUPLICATE.format(duplicate_of=result.duplicate_of)
    if result.outcome == "queued":
        return ASK_QUEUED
    return ASK_BLOCKED


def _pressed_value(value: str) -> Action | AskButton | None:
    """What a button's value asks for: a confirm or reject (`read_action`), "Ask the team"
    (`read_ask`), or None for a value the app did not make."""
    return read_action(value) or read_ask(value)


def act(ctx: ServerContext, app: SlackApp, pressed: BlockAction) -> None:
    """A pressed button, acted on for the person the presser's Slack id is linked to now.

    A value the app did not make does nothing: no call and no reply. A presser linked to no
    one is told how to link, and nothing else. Otherwise that person, never an admin
    (`person_caller`), confirms or rejects the proposal, or asks the team, and what that
    did is told to the presser alone (`post_private`)."""
    wanted = _pressed_value(pressed.value)
    if wanted is None:
        return
    person = person_for_slack_user(ctx.store.list_persons(), pressed.user)
    if person is None:
        text = not_linked(ctx, app)
    else:
        person_id = person.person_id
        caller = person_caller(ctx, person_id)
        if isinstance(wanted, Action):
            text = _settled(ctx, caller, wanted, person_id=person_id)
        else:
            text = _asked(ctx, app, caller, wanted, person_id=person_id, channel=pressed.channel)
    post_private(app, user=pressed.user, channel=pressed.channel, message=plain(text))
