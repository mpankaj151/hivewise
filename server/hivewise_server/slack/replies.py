"""The Slack app's fixed texts, its replies, and the private post of one.

A fixed text quotes no user text. `{command}` is `[slack] command` and `{url}` the server's
public URL; every text sent passes `slack_escape` and goes as a `plain_text` section, with the
escaped text as its fallback, so nothing in it renders as markup, a mention or a link. Every
message is sent with `mrkdwn=false` and `parse=none`, never unfurled.

An answer shows each citation as its claim, its first source's type and date, and its id,
never a source link (a link can be a local path); a citation flagged `UNSENDABLE_FLAGS` is
shown by id alone, and an answer citing one is replaced by FLAGGED_ANSWER, since the answer
model may quote it.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import BaseModel, ConfigDict
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse

from hivewise_core.notifier import UNSENDABLE_FLAGS
from hivewise_core.questions import QUESTION_MAX
from hivewise_core.serving import Answer, Citation
from hivewise_core.slack import SlackError, slack_escape
from hivewise_server.context import ServerContext
from hivewise_server.slack.app import SlackApp
from hivewise_server.transports.slack import TEXT_LIMIT, text_section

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
NOT_OPEN = "That question is no longer open."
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
# The block id and action id of the "Ask the team" button.
ASK_BLOCK_ID = "hw:ask:a0"
ASK_ACTION_ID = "hw_ask"
# The citations an answer shows, and audits: the first five.
SHOWN_CITATIONS = 5
# The longest scope an "Ask the team" value carries: a team or org id holds up to 80
# characters (`routes/persons.py` TEXT_LIMIT), and `[slack.channels]` takes no longer value.
ASK_SCOPE_MAX = 96
_ASK_KEYS = frozenset({"k", "t", "s"})

logger = logging.getLogger("hivewise_server")


class SlackMessage(BaseModel):
    """A reply: its escaped text (the fallback Slack shows in notifications), and its blocks,
    always at least that text's `plain_text` section."""

    model_config = ConfigDict(frozen=True)

    text: str
    blocks: list[dict[str, Any]]


class AskButton(BaseModel):
    """What an "Ask the team" button asks: the question, and the scope to ask in (None: the
    presser's own team)."""

    model_config = ConfigDict(frozen=True)

    question: str
    scope: str | None


class Sent(BaseModel):
    """A reply Slack took: `post` is the `<channel>:<ts>` of a message Slack keeps (a direct
    message), None for an ephemeral one, which Slack keeps for no one else."""

    model_config = ConfigDict(frozen=True)

    post: str | None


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


def ephemeral(text: str, *, background: BackgroundTask | None = None) -> JSONResponse:
    """The HTTP answer that shows `text` to the one person who typed the command: escaped,
    as a `plain_text` section with the same text as its fallback; `background` runs after it
    is sent."""
    escaped = slack_escape(text)
    return JSONResponse(
        {
            "response_type": "ephemeral",
            "text": escaped,
            "blocks": [text_section(REPLY_BLOCK_ID, escaped)],
        },
        background=background,
    )


def plain(text: str) -> SlackMessage:
    """`text` as a reply: escaped, and its one `plain_text` section."""
    escaped = slack_escape(text, limit=TEXT_LIMIT)
    return SlackMessage(text=escaped, blocks=[text_section(REPLY_BLOCK_ID, escaped)])


def params(message: SlackMessage) -> dict[str, str]:
    """The arguments that send `message` literal and never unfurled, beside `channel`."""
    return {
        "text": message.text,
        "mrkdwn": "false",
        "parse": "none",
        "unfurl_links": "false",
        "unfurl_media": "false",
        "blocks": json.dumps(message.blocks),
    }


def ask_value(question: str, scope: str | None) -> str:
    """An "Ask the team" button's value: the question and its scope ("" for none), as
    compact JSON."""
    return json.dumps(
        {"k": "ask", "t": question, "s": scope or ""}, separators=(",", ":"), ensure_ascii=False
    )


def read_ask(value: str) -> AskButton | None:
    """What a button's value asks; None for any value `ask_value` does not make: not a JSON
    object of exactly the keys k, t and s each a string, k not "ask", t not 1 to
    QUESTION_MAX characters, or s longer than ASK_SCOPE_MAX. An empty s is no scope."""
    try:
        data: Any = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != _ASK_KEYS:
        return None
    kind, question, scope = data["k"], data["t"], data["s"]
    if not all(isinstance(field, str) for field in (kind, question, scope)):
        return None
    if kind != "ask" or not 1 <= len(question) <= QUESTION_MAX or len(scope) > ASK_SCOPE_MAX:
        return None
    return AskButton(question=question, scope=scope or None)


def _unsendable(citation: Citation) -> bool:
    return not UNSENDABLE_FLAGS.isdisjoint(citation.flags)


def flagged(answer: Answer) -> bool:
    """Whether any citation the reply shows (the first SHOWN_CITATIONS) is flagged
    UNSENDABLE_FLAGS, so the reply's answer is FLAGGED_ANSWER."""
    return any(_unsendable(citation) for citation in answer.citations[:SHOWN_CITATIONS])


def _source_line(n: int, citation: Citation) -> str:
    if _unsendable(citation):
        return f"[{n}] flagged; find it with kb search. ({citation.id})"
    source = citation.sources[0]
    return f"[{n}] {citation.claim} ({source.type}, {source.captured_at:%Y-%m-%d}, {citation.id})"


def answer_message(answer: Answer, *, question: str, ask_scope: str | None) -> SlackMessage:
    """The reply showing `answer`: FLAGGED_ANSWER when any shown citation is flagged; else
    the answer when answered, UNKNOWN when unknown with no citation, else the suggestion.
    Then the first SHOWN_CITATIONS citations under "Sources:". An unknown answer adds the
    "Ask the team" button, asking `question` in `ask_scope`."""
    shown = answer.citations[:SHOWN_CITATIONS]
    if flagged(answer):
        head = FLAGGED_ANSWER
    elif answer.status == "answered":
        head = answer.answer or ""
    elif answer.status == "unknown" and not shown:
        head = UNKNOWN
    else:
        head = answer.suggestion or ""
    lines = [head]
    if shown:
        lines.append("Sources:")
        lines += [_source_line(n, citation) for n, citation in enumerate(shown, start=1)]
    text = slack_escape("\n".join(lines), limit=TEXT_LIMIT)
    blocks: list[dict[str, Any]] = [text_section(REPLY_BLOCK_ID, text)]
    if answer.status == "unknown":
        button = {
            "type": "button",
            "action_id": ASK_ACTION_ID,
            "text": {"type": "plain_text", "text": ASK_LABEL},
            "value": ask_value(question, ask_scope),
        }
        blocks.append({"type": "actions", "block_id": ASK_BLOCK_ID, "elements": [button]})
    return SlackMessage(text=text, blocks=blocks)


def _kept(posted: dict[str, Any]) -> Sent | None:
    """The `<channel>:<ts>` of a message `chat.postMessage` answered it kept; None, logged,
    for an answer in a shape Slack never sends."""
    kept, ts = posted.get("channel"), posted.get("ts")
    if not isinstance(kept, str) or not isinstance(ts, str):
        logger.warning("slack chat.postMessage: bad_response")
        return None
    return Sent(post=f"{kept}:{ts}")


def _direct(app: SlackApp, *, user: str, message: SlackMessage) -> Sent | None:
    """`message` as a direct message from the app to `user`; None, logged by its method and
    word, when Slack took nothing or answered in a shape it never sends."""
    try:
        opened = app.client.call("conversations.open", users=user)
        conversation = opened.get("channel")
        channel = conversation.get("id") if isinstance(conversation, dict) else None
        if not isinstance(channel, str):
            logger.warning("slack conversations.open: bad_response")
            return None
        posted = app.client.call("chat.postMessage", channel=channel, **params(message))
    except SlackError as exc:
        logger.warning("slack %s: %s", exc.method, exc.error)
        return None
    return _kept(posted)


def post_private(app: SlackApp, *, user: str, channel: str, message: SlackMessage) -> Sent | None:
    """`message` shown to `user` alone: ephemeral in `channel`, or, when Slack refuses that
    (logged by its method and word, before the fallback) or `channel` is already a direct
    message, a direct message from the app. None when Slack took nothing. Never raises."""
    if not channel.startswith("D"):
        try:
            app.client.call("chat.postEphemeral", channel=channel, user=user, **params(message))
        except SlackError as exc:
            logger.warning("slack %s: %s", exc.method, exc.error)
        else:
            return Sent(post=None)
    return _direct(app, user=user, message=message)


def post_thread(
    app: SlackApp, *, channel: str, thread_ts: str, message: SlackMessage
) -> Sent | None:
    """`message` as a reply in the thread `thread_ts` of `channel`, which everyone in the
    channel reads. None, logged by its method and word, when Slack took nothing or answered
    in a shape it never sends. Never raises."""
    try:
        posted = app.client.call(
            "chat.postMessage", channel=channel, thread_ts=thread_ts, **params(message)
        )
    except SlackError as exc:
        logger.warning("slack %s: %s", exc.method, exc.error)
        return None
    return _kept(posted)
