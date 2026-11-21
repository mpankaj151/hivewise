"""What a Slack request does after its acknowledgement: a question answered as the person the
asker's Slack id is linked to, and each cited answer audited once it was posted.

Each job acts through `person_caller`, never an admin, and calls the same `handlers.answer`
the HTTP routes and MCP tools use, inside the one acting block, with no Slack call in it.

A mention is answered in its thread only by an answer from its own `kb_answer` call, scoped
to the channel's mapped scope and read as that scope alone, and only when `thread_scope`
finds the channel private, shared with no one, and every member a linked reader of the scope,
checked again right before the reply is sent. Anything else is answered privately.
"""

from __future__ import annotations

import re

from hivewise_connectors.slack_channel import slack_plain
from hivewise_core.identities import person_for_slack_user
from hivewise_core.ingest_context import audit
from hivewise_core.questions import QUESTION_MAX
from hivewise_core.sanitize import one_line_safe
from hivewise_core.scopes import ScopeGraph
from hivewise_core.serving import Answer
from hivewise_core.slack import SlackError
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerArgs
from hivewise_server.principals import person_caller
from hivewise_server.slack.app import SlackApp
from hivewise_server.slack.link import redeem_code, redeemed_text
from hivewise_server.slack.payloads import Mention
from hivewise_server.slack.replies import (
    SHOWN_CITATIONS,
    TOO_LONG,
    UNUSABLE,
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
    usage,
)

SLACK_ANSWER = "slack_answer"
SLACK_DISPUTED = "slack_disputed"
# A reply whose answer was replaced by FLAGGED_ANSWER: no cited answer (ruling T7-1).
SLACK_FLAGGED = "slack_flagged"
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
    """One audit row, ids only, per citation an answered or disputed reply showed (the first
    SHOWN_CITATIONS): SLACK_ANSWER or SLACK_DISPUTED, or SLACK_FLAGGED when the reply's
    answer was replaced by FLAGGED_ANSWER; the citation's id, the asker as actor, and
    `sent.post` as the related id. Written outside any acting block or batch."""
    action = _RECORDED.get(answer.status)
    if action is None:
        return
    if flagged(answer):
        action = SLACK_FLAGGED
    for citation in answer.citations[:SHOWN_CITATIONS]:
        audit(
            ctx.store,
            action=action,
            item_id=citation.id,
            actor=person_id,
            related_id=sent.post,
            now=ctx.clock(),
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


def _link_in_mention(ctx: ServerContext, app: SlackApp, mention: Mention, words: list[str]) -> None:
    """`link <code>` typed in a mention: the code spent at once for the mentioner (ruling
    R2-1), what that did told privately with CODE_SEEN, since the channel saw the code. Any
    other number of words shows how to link, redeeming and auditing nothing."""
    if len(words) == 2:
        redeemed = redeem_code(ctx, words[1], mention.user)
        text = redeemed_text(ctx, redeemed) + " " + code_seen(ctx, app)
    else:
        text = mention_link(ctx, app)
    _private(app, mention, plain(text))


def answer_mention(ctx: ServerContext, app: SlackApp, mention: Mention) -> None:
    """A mention of the app, answered as the person the mentioner's Slack id is linked to.

    In this order: the app's own mention is ignored; text holding U+0000 is UNUSABLE; a
    question (`mention_question`) whose first word, casefolded, is `link` is a link command
    and never asked, whoever typed it; a mentioner linked to no one is told how to link and
    nothing else; no question or `help` shows the usage, and a question past QUESTION_MAX is
    TOO_LONG. Then, when `thread_scope` names a scope, the answer comes from a `kb_answer`
    call scoped to it, read as that scope alone; an answered or disputed one goes in the
    thread only when `thread_scope` names the same scope again right before it is sent, and
    privately otherwise. With no thread scope the question is answered privately from what
    the person can read. Each reply Slack took of an answered or disputed answer is audited.
    """
    if mention.user == app.client.identity().user_id:
        return
    if "\x00" in mention.text:
        _private(app, mention, plain(UNUSABLE))
        return
    question = mention_question(mention.text, bot_user=app.client.identity().user_id)
    words = question.split(" ")
    first = words[0].casefold()
    if first == "link":
        _link_in_mention(ctx, app, mention, words)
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
        _private(app, mention, message)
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
