"""The MCP server `kb serve` runs: kb_search, kb_answer, kb_brief, kb_add, kb_ask and
kb_feedback, solo only. In team mode (`[team] server_url` set) kb_add and kb_ask refuse: each
is the team server's.

A thin layer over `hivewise_core.serving`: each tool passes its JSON arguments to one
serving function and returns that function's model, which the SDK serves as structured
content (a list as `{"result": [...]}`). `mcp` is the optional `serve` extra, imported
only inside `build_server`, so the harvester imports without it.

Every tool is `async def` and calls its synchronous serving function inline. The SDK runs
a sync tool on a worker thread, and the SQLite connection works only on the thread that
opened it; an async tool runs on the event-loop thread, which is the thread `kb serve`
opened the store on.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field

from hivewise_core import questions, serving
from hivewise_core.config import Config, build_answerer, build_classifier, build_completer
from hivewise_core.errors import HivewiseError
from hivewise_core.ingest_context import IngestContext
from hivewise_core.models import TokenBudget
from hivewise_core.project import project_for_cwd
from hivewise_core.questions import AskResult
from hivewise_core.records import Principal
from hivewise_core.schema import Kind
from hivewise_core.serving import (
    ANSWER_K_MAX,
    AddResult,
    Answer,
    Brief,
    Citation,
    FeedbackResult,
)
from hivewise_core.store import SEARCH_MAX
from hivewise_core.tool_args import INSTRUCTIONS, AsOfArg, ProjectArg, ScopeArg, utc
from hivewise_harvester import team
from hivewise_harvester.solo import Solo

if TYPE_CHECKING:
    from mcp.server import MCPServer


def screen_budget(config: Config) -> TokenBudget:
    """A fresh screen budget, by the rule `build_roles` uses for a run: unlimited for the
    offline completer, which costs nothing, else `[harvest.budget_tokens] screen`."""
    limit = config.harvest.budget_tokens.screen
    return TokenBudget("screen", None if config.models.screen.provider == "fake" else limit)


def build_server(solo: Solo) -> MCPServer:
    """An MCP server serving `solo`'s store as `solo`'s reader and author.

    The answer and screen completers are built once, here, from `solo.config`. The ingest
    context kb_feedback needs is built on its first call and kept for the server's life:
    building it upserts the `[solo]` person, and serving changes nothing on disk until a
    write is asked for. kb_ask builds its own context, with a fresh classify budget, on each
    call, since its duplicate check calls the classify role: a context kept for the
    server's life would spend one budget until restart.
    """
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    store, reader, config = solo.store, solo.reader, solo.config
    answerer = build_answerer(config)
    screener = build_completer(config.models.screen)
    # One screen budget for the server's life; kb_add and kb_ask refuse once it is spent.
    # Its spend is not saved to harvest-status.json: serving is interactive, like the answer
    # role, and `kb status` names the screen model's host as egress.
    screening = screen_budget(config)
    # kb_feedback votes as the person's agent, never as the person.
    agent = Principal(id=f"agent:{solo.person_id}", person_id=solo.person_id, kind="agent")
    contexts: list[IngestContext] = []  # the one context, once kb_feedback has built it

    def feedback_context() -> IngestContext:
        if not contexts:
            contexts.append(team.ingest_context(solo, build_classifier(config)))
        return contexts[0]

    server = MCPServer("hivewise", instructions=INSTRUCTIONS)

    @contextmanager
    def refusals() -> Iterator[None]:
        """Report a refused argument or a Hivewise failure to the caller in one line."""
        try:
            yield
        except (ValueError, HivewiseError) as exc:
            raise ToolError(str(exc)) from exc

    # Never `await` in a tool body: that keeps every store call on the thread that opened it.

    @server.tool()
    async def kb_search(
        query: Annotated[str, Field(description="What to search for, in words")],
        scope: ScopeArg = None,
        kinds: Annotated[list[Kind] | None, Field(description="Only items of these kinds")] = None,
        project: ProjectArg = None,
        topics: Annotated[
            list[str] | None, Field(description="Only items tagged with these topics")
        ] = None,
        as_of: AsOfArg = None,
        k: Annotated[int, Field(ge=1, le=SEARCH_MAX, description="How many items")] = 10,
    ) -> list[Citation]:
        """Search the knowledge base by keyword and meaning: matching items, best first."""
        with refusals():
            return serving.kb_search(
                store,
                reader=reader,
                query=query,
                scope=scope,
                kinds=kinds,
                project=project,
                topics=topics,
                as_of=utc(as_of),
                k=k,
                blocklist=config.privacy.blocklist,
            )

    @server.tool()
    async def kb_answer(
        question: Annotated[str, Field(description="The question to answer")],
        scope: ScopeArg = None,
        as_of: AsOfArg = None,
        k: Annotated[
            int, Field(ge=1, le=ANSWER_K_MAX, description="How many items to answer from")
        ] = 5,
    ) -> Answer:
        """Answer a question from the knowledge base, citing the items it rests on."""
        # kb_answer reports an outage in its result and never raises one.
        return serving.kb_answer(
            store,
            reader=reader,
            question=question,
            answer_completer=answerer,
            scope=scope,
            as_of=utc(as_of),
            k=k,
            blocklist=config.privacy.blocklist,
            source_authority=config.ingest.source_authority,
        )

    @server.tool()
    async def kb_brief(
        project: ProjectArg = None,
        scope: ScopeArg = None,
        since: Annotated[
            datetime | None,
            Field(
                description="List decisions ingested since this ISO 8601 time, one without a "
                "zone read as UTC; 14 days ago by default"
            ),
        ] = None,
    ) -> Brief:
        """Recent decisions and active disputes, newest first."""
        with refusals():
            return serving.kb_brief(
                store,
                reader=reader,
                project=project,
                scope=scope,
                since=utc(since),
                source_authority=config.ingest.source_authority,
            )

    @server.tool()
    async def kb_add(
        claim: Annotated[str, Field(description="One self-contained claim to remember")],
        source_link: Annotated[
            str, Field(description="Where the claim came from: a URL, file or session")
        ],
        kind: Annotated[
            Kind, Field(description="fact, decision, how-to or preference")
        ] = Kind.FACT,
        project: Annotated[
            str | None,
            Field(
                description="The project the claim is about: a normalised git remote URL or "
                "folder name; the server's working directory's by default"
            ),
        ] = None,
    ) -> AddResult:
        """Queue a claim for its owner to review; it is not served until accepted.

        Without a project, the claim is about the project of the directory the server runs
        in: Claude Code starts a stdio server in the project's directory, so a session's
        claims land in that project's brief. In team mode it is the team server's tool.
        """
        server_url = config.team.server_url
        if server_url is not None:
            # A kb_add candidate is server-side in team mode: a push refuses its marker, so
            # one queued here could never reach the team.
            raise ToolError(f"kb_add is server-side in team mode; use {server_url.rstrip('/')}/mcp")
        with refusals():
            return serving.kb_add(
                store,
                claim=claim,
                kind=kind,
                source_link=source_link,
                scope=solo.scope,
                author=solo.author,
                screen_completer=screener,
                screen_budget=screening,
                blocklist=config.privacy.blocklist,
                project=project_for_cwd(os.getcwd()) if project is None else project,
            )

    @server.tool()
    async def kb_ask(
        question: Annotated[str, Field(description="The question, at most 500 characters")],
        where: Annotated[
            str, Field(description="Where it was asked: a URL, a session or a channel")
        ],
        topics: Annotated[
            list[str] | None,
            Field(description="Up to 8 tags that route it to an expert; inferred when left out"),
        ] = None,
    ) -> AskResult:
        """Ask the team an open question; it stays open until someone confirms an answer."""
        server_url = config.team.server_url
        if server_url is not None:
            # In team mode a question is the team server's: a push refuses the kind.
            raise ToolError(f"kb_ask is server-side in team mode; use {server_url.rstrip('/')}/mcp")
        with refusals():
            return questions.kb_ask(
                store,
                question=question,
                where=where,
                scope=solo.scope,
                topics=topics,
                asker=solo.author.model_copy(update={"person_id": solo.person_id}),
                reader=reader,
                screen_completer=screener,
                screen_budget=screening,
                blocklist=config.privacy.blocklist,
                # A fresh context, and so a fresh classify budget, for each question.
                context=team.ingest_context(solo, build_classifier(config)),
                actor=solo.person_id,
                # A solo install has one author, who reviews their own flagged question.
                reviewer=None if solo.on_team_store else solo.person_id,
            )

    @server.tool()
    async def kb_feedback(
        item_id: Annotated[str, Field(description="The id of the item the vote is on")],
        value: Annotated[
            Literal["helpful", "wrong"], Field(description="Whether the item helped or is wrong")
        ],
        note: Annotated[
            str | None, Field(description="Why, in a sentence; stored redacted with the vote")
        ] = None,
    ) -> FeedbackResult:
        """Vote an item helpful or wrong; a later vote on the same item replaces this one.

        The vote moves the item's trust. An agent's vote never makes an item contested.
        """
        with refusals():
            return serving.kb_feedback(
                store,
                item_id=item_id,
                principal=agent,
                value=value,
                note=note,
                reader=reader,
                screen_completer=screener,
                screen_budget=screening,
                blocklist=config.privacy.blocklist,
                context=feedback_context(),
                actor=agent.id,
            )

    return server
