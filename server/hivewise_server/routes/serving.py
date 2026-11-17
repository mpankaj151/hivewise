"""The six tools over HTTP: POST /v1/search, /v1/answer, /v1/brief, /v1/add, /v1/ask and
/v1/feedback, each answering its serving model inside the `data` envelope.

Each runs its handler as the caller, through `run_handler`. A vote here is the caller's own,
so an OIDC bearer or a session votes as a human; over /mcp the same person votes as their
agent.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from hivewise_server import handlers
from hivewise_server.handlers import (
    AddArgs,
    AnswerArgs,
    AskArgs,
    BriefArgs,
    FeedbackArgs,
    SearchArgs,
)
from hivewise_server.routes import RouteSpec, run_handler


async def search(request: Request) -> Response:
    """POST /v1/search: `{"data": [Citation...]}`."""
    return await run_handler(request, SearchArgs, handlers.search)


async def answer(request: Request) -> Response:
    """POST /v1/answer: `{"data": Answer}`."""
    return await run_handler(request, AnswerArgs, handlers.answer)


async def brief(request: Request) -> Response:
    """POST /v1/brief: `{"data": Brief}`."""
    return await run_handler(request, BriefArgs, handlers.brief)


async def add(request: Request) -> Response:
    """POST /v1/add: 201 `{"data": AddResult}`; the candidate waits for review."""
    return await run_handler(request, AddArgs, handlers.add, status_code=201)


async def ask(request: Request) -> Response:
    """POST /v1/ask: 201 `{"data": AskResult}`; any caller may ask (D25)."""
    return await run_handler(request, AskArgs, handlers.ask, status_code=201)


async def feedback(request: Request) -> Response:
    """POST /v1/feedback: `{"data": FeedbackResult}`."""
    return await run_handler(request, FeedbackArgs, handlers.feedback)


ROUTES: list[RouteSpec] = [
    ("/v1/search", ["POST"], search),
    ("/v1/answer", ["POST"], answer),
    ("/v1/brief", ["POST"], brief),
    ("/v1/add", ["POST"], add),
    ("/v1/ask", ["POST"], ask),
    ("/v1/feedback", ["POST"], feedback),
]
