"""The Slack app's fixed texts, and the HTTP answer that shows one privately.

A fixed text quotes no user text. `{command}` is `[slack] command` and `{url}` the server's
public URL; every text sent passes `slack_escape` and goes as a `plain_text` section, with the
escaped text as its fallback, so nothing in it renders as markup, a mention or a link.
"""

from __future__ import annotations

from starlette.responses import JSONResponse

from hivewise_core.slack import slack_escape
from hivewise_server.context import ServerContext
from hivewise_server.slack.app import SlackApp
from hivewise_server.transports.slack import text_section

USAGE = (
    "Ask a question: {command} <your question>. Link your account: {command} link <code>, "
    "with the code from {url}/slack/link."
)
NOT_LINKED = (
    "Your Slack account is not linked to Hivewise. Open {url}/slack/link signed in, then type "
    "{command} link <code> here."
)
LOOKING = "Looking in the knowledge base…"
TOO_LONG = "Ask in at most 500 characters."
UNUSABLE = "That text cannot be used."
LINKED = "Linked. Hivewise now answers this Slack account as person {person_id}."
CODE_REFUSED = "That code was not accepted. Open {url}/slack/link for a new one."
LINKED_ELSEWHERE = "This Slack account is linked to another person; an admin can change that."
UNKNOWN = "Nothing in the knowledge base answers this."
FLAGGED_ANSWER = "The answer rests on a flagged item; read it with kb search."
ASK_LABEL = "Ask the team"
FAILED = "Something went wrong; nothing was changed."
NOT_FOUND = "That question or answer was not found."
REFUSED = "That could not be done ({type})."
CONFIRMED = "Confirmed: question {question_id} is answered by {answer_id}."
REJECTED = "Rejected: {answer_id} does not answer question {question_id}."
ASKED = "Asked the team: question {id} is open."
ASK_DUPLICATE = "Already asked: see question {duplicate_of}."
ASK_QUEUED = "Your question waits for a reviewer."
ASK_BLOCKED = "That question cannot be asked."
ASK_SCOPE = "You belong to no team or to several; ask from your terminal with kb ask --scope."
ASK_FORBIDDEN = "You cannot ask in that scope."
MENTION_LINK = (
    "Link your account: type {command} link <code>, with the code from {url}/slack/link. A "
    "code typed in a mention is seen by everyone in the channel."
)
CODE_SEEN = (
    "That code was visible to everyone in this channel; next time, type {command} link <code> "
    "instead."
)
# The block id of a reply's one text section.
REPLY_BLOCK_ID = "hw:reply:text"


def _formatted(text: str, ctx: ServerContext, app: SlackApp) -> str:
    return text.format(command=app.config.command, url=ctx.public_url)


def usage(ctx: ServerContext, app: SlackApp) -> str:
    """USAGE, formatted."""
    return _formatted(USAGE, ctx, app)


def not_linked(ctx: ServerContext, app: SlackApp) -> str:
    """NOT_LINKED, formatted."""
    return _formatted(NOT_LINKED, ctx, app)


def mention_link(ctx: ServerContext, app: SlackApp) -> str:
    """MENTION_LINK, formatted."""
    return _formatted(MENTION_LINK, ctx, app)


def code_seen(ctx: ServerContext, app: SlackApp) -> str:
    """CODE_SEEN, formatted."""
    return _formatted(CODE_SEEN, ctx, app)


def ephemeral(text: str) -> JSONResponse:
    """The HTTP answer that shows `text` to the one person who typed the command: escaped,
    as a `plain_text` section with the same text as its fallback."""
    escaped = slack_escape(text)
    return JSONResponse(
        {
            "response_type": "ephemeral",
            "text": escaped,
            "blocks": [text_section(REPLY_BLOCK_ID, escaped)],
        }
    )
