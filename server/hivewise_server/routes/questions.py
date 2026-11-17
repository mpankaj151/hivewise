"""Open questions over HTTP: GET /v1/questions lists the open questions the caller asked or is
the expert on, and POST /v1/questions/{question_id}/confirm and /reject settle a proposed
answer (spec Open questions > Confirmation: "The asker confirms through a notifier button or
`kb questions`").

Every route here is human-only: a confirmation is an act a person answers for, and core's
confirm and reject take the person's reach from the scope graph, not from a token-bound
reader, so an agent, a bot and an on-behalf-of caller are refused `humans_only` before any
path id, query or body is read. The listing reads each question and proposal through the
caller's reader and writes nothing. A question that is absent, unreadable, flagged or not the
caller's to settle answers 404, exactly as an absent one; a question already closed answers
409 `StoreError` to a reader of it; a malformed answer id is 400 `ValidationError`.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_core import serving
from hivewise_core.questions import confirm_answer, questions_for, reject_answer
from hivewise_core.serving import Citation
from hivewise_core.wire import QuestionView
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerRefArgs
from hivewise_server.principals import Caller
from hivewise_server.routes import RouteSpec, run_path_handler, run_read_handler


def _listed(ctx: ServerContext, caller: Caller, person: str) -> list[QuestionView]:
    """The open questions `person` asked or is assigned, as their reader sees them."""
    return questions_for(
        ctx.store, person_id=person, reader=caller.reader, context=ctx.ingest_context()
    )


async def list_questions(request: Request) -> Response:
    """GET /v1/questions: `{"data": [QuestionView...]}`, by question id."""
    return await run_read_handler(request, _listed, human_action="questions")


def _confirm(
    ctx: ServerContext, caller: Caller, person: str, question_id: str, args: AnswerRefArgs
) -> Citation:
    """Confirm `args.answer` for the question as `person`; the question's citation as
    closed."""
    closed = confirm_answer(
        ctx.store,
        question_id,
        args.answer,
        person_id=person,
        context=ctx.ingest_context(),
        actor=caller.actor,
    )
    return serving._citation(closed)


async def confirm(request: Request) -> Response:
    """POST /v1/questions/{question_id}/confirm, body `{"answer": <item id>}`:
    `{"data": Citation}` of the question, its status `answered`."""
    return await run_path_handler(
        request, AnswerRefArgs, _confirm, param="question_id", human_action="confirm_answer"
    )


def _reject(
    ctx: ServerContext, caller: Caller, person: str, question_id: str, args: AnswerRefArgs
) -> Citation:
    """Reject `args.answer` for the question as `person`; the question's citation, still
    active."""
    stored = reject_answer(
        ctx.store,
        question_id,
        args.answer,
        person_id=person,
        context=ctx.ingest_context(),
        actor=caller.actor,
    )
    return serving._citation(stored)


async def reject(request: Request) -> Response:
    """POST /v1/questions/{question_id}/reject, body `{"answer": <item id>}`:
    `{"data": Citation}` of the question, still open."""
    return await run_path_handler(
        request, AnswerRefArgs, _reject, param="question_id", human_action="reject_answer"
    )


ROUTES: list[RouteSpec] = [
    ("/v1/questions", ["GET"], list_questions),
    ("/v1/questions/{question_id}/confirm", ["POST"], confirm),
    ("/v1/questions/{question_id}/reject", ["POST"], reject),
]
