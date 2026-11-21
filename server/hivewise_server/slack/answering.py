"""What a Slack request does after its acknowledgement: a question answered as the person the
asker's Slack id is linked to, and each cited answer audited once it was posted.

Each job acts through `person_caller`, never an admin, and calls the same `handlers.answer`
the HTTP routes and MCP tools use, inside the one acting block, with no Slack call in it.
"""

from __future__ import annotations

from hivewise_core.ingest_context import audit
from hivewise_core.serving import Answer
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerArgs
from hivewise_server.principals import person_caller
from hivewise_server.slack.app import SlackApp
from hivewise_server.slack.replies import SHOWN_CITATIONS, Sent, answer_message, post_private

SLACK_ANSWER = "slack_answer"
SLACK_DISPUTED = "slack_disputed"

_RECORDED = {"answered": SLACK_ANSWER, "disputed": SLACK_DISPUTED}


def record_answer(ctx: ServerContext, answer: Answer, *, person_id: str, sent: Sent) -> None:
    """One audit row, ids only, per citation an answered or disputed reply showed (the first
    SHOWN_CITATIONS): SLACK_ANSWER or SLACK_DISPUTED, the citation's id, the asker as actor,
    and `sent.post` as the related id. Written outside any acting block or batch."""
    action = _RECORDED.get(answer.status)
    if action is None:
        return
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
