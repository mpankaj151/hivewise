"""`kb ask`, which opens an open question, and the kb questions sub-app: list, confirm and
reject (spec Open questions > Asking and Confirmation).

In remote mode each goes to the team server, as the signed-in person: `kb ask` sends its
question, `--where` link and topics as deterministic redaction leaves them on this machine.
Otherwise each runs on this machine's store, as every M3 command does: a solo person asks
and confirms on their own store, and an operator on the team store runs the core functions
directly. Every field printed, from the server or the store, is one safe line.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import typer

from hivewise_core.config import build_classifier, build_completer
from hivewise_core.errors import NotAuthorised, NotFound
from hivewise_core.privacy.redact import redact_text
from hivewise_core.questions import (
    AskResult,
    confirm_answer,
    escalate_due,
    kb_ask,
    questions_for,
    reject_answer,
    reroute_open_questions,
)
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import ITEM_ID_PATTERN, Scope
from hivewise_core.serving import Citation
from hivewise_core.wire import QuestionView
from hivewise_harvester import team
from hivewise_harvester.cli._common import (
    DirOption,
    JsonOption,
    _classifier,
    _with_remote,
    _with_solo,
)
from hivewise_harvester.mcp_server import screen_budget
from hivewise_harvester.remote import Remote, model, models, segment
from hivewise_harvester.solo import Solo

questions_app = typer.Typer(
    help="The open questions you asked or are the expert on.", no_args_is_help=True
)

_BLOCKED_QUESTION = "blocked: this question was forgotten and cannot be re-asked by this author"
# What a malformed answer id prints locally: the line the server's 400 prints in remote mode.
_MALFORMED_ANSWER = "ValidationError"


def _asked_line(result: AskResult) -> str:
    """The line `kb ask` prints for a question it opened, linked or queued. In remote mode
    the ids are the server's text: each prints as one safe line."""
    asked = f"asked {one_line_safe(result.id or '')}: "
    if result.outcome == "duplicate":
        return asked + f"duplicate of {one_line_safe(result.duplicate_of or '')}"
    if result.outcome == "queued":
        return asked + "flagged, waits for review"
    expert = result.assigned_expert
    return asked + ("no eligible expert" if expert is None else f"expert {one_line_safe(expert)}")


def _report_ask(result: AskResult, *, as_json: bool) -> int:
    """Print what `kb ask` did, locally and in remote mode: the AskResult with `as_json`,
    else its line, or the blocked line on stderr; the exit code, 2 for a blocked question."""
    blocked = result.outcome == "blocked"
    if as_json:
        # As kb questions list --json prints: json.dumps escapes every non-ASCII character,
        # so a control or bidi character in the server's text never reaches the terminal.
        typer.echo(json.dumps(result.model_dump(mode="json"), indent=2))
    elif blocked:
        typer.echo(_BLOCKED_QUESTION, err=True)
    else:
        typer.echo(_asked_line(result))
    return 2 if blocked else 0


def kb_ask_command(
    question: Annotated[str, typer.Argument(help="The question, at most 500 characters")],
    scope: Annotated[
        str | None,
        typer.Option(
            help="The scope to open it in, of the form kind:id; [team] default_scope in remote "
            "mode, else [solo] scope, by default"
        ),
    ] = None,
    topic: Annotated[
        list[str] | None,
        typer.Option(help="Repeatable; tags that route it to an expert, inferred when left out"),
    ] = None,
    where: Annotated[
        str, typer.Option(help="Where it was asked: a URL, a session or a channel")
    ] = "kb ask",
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Ask an open question; it stays open until someone confirms an answer. A question the
    screen flags waits for its reviewer in kb review. The question, its link and its topics
    are stored as the deterministic redaction rules and \\[privacy] blocklist leave them; a
    forgotten question is refused, exit 2. In a solo install you review your own flagged
    question; on the team store an asker never does. In remote mode the team server opens
    it, as you, each text redacted here first."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        # A RedactionError stops the question before anything is sent; a 400 (an empty or
        # over-long question, a scope you must name) exits 2 with its reason.
        blocklist = solo.config.privacy.blocklist
        sent = {
            "question": redact_text(question, blocklist=blocklist).text,
            "where": redact_text(where, blocklist=blocklist).text,
            "scope": scope if scope is not None else solo.config.team.default_scope,
            "topics": [redact_text(each, blocklist=blocklist).text for each in topic]
            if topic
            else None,
        }
        return _report_ask(model(remote.post("/v1/ask", sent), AskResult), as_json=as_json)

    if _with_remote(directory, remote_body):
        return

    def body(solo: Solo) -> int:
        try:
            asked_in = solo.scope if scope is None else Scope.parse(scope)
        except ValueError:  # pydantic's ValidationError is one too: its text is not shown
            typer.echo(f"not a scope: {one_line_safe(scope or '')}", err=True)
            return 2
        # The duplicate check classifies, so the classify spend is added to
        # harvest-status.json.
        with _classifier(solo) as classifier:
            try:
                result = kb_ask(
                    solo.store,
                    question=question,
                    where=where,
                    scope=asked_in,
                    topics=topic,
                    asker=solo.author.model_copy(update={"person_id": solo.person_id}),
                    reader=solo.reader,
                    screen_completer=build_completer(solo.config.models.screen),
                    screen_budget=screen_budget(solo.config),
                    blocklist=solo.config.privacy.blocklist,
                    # graph_for upserts the [solo] person.
                    context=team.ingest_context(solo, classifier),
                    actor=solo.person_id,
                    # A solo install has one author, who reviews their own flagged question,
                    # as a bot's owner reviews the bot's. On the team store the asker never
                    # does: with no other eligible person, it waits.
                    reviewer=None if solo.on_team_store else solo.person_id,
                )
            except ValueError as exc:
                typer.echo(one_line_safe(str(exc)), err=True)
                return 2
        return _report_ask(result, as_json=as_json)

    _with_solo(directory, body)


def _view_lines(view: QuestionView, person_id: str) -> list[str]:
    """One open question as `kb questions list` prints it: the question, your role, its
    expert and its text, then each proposal, marked when it is yours to confirm now. In
    remote mode every field is the server's text: each prints as one safe line."""
    role = "asked" if view.asked_by == person_id else "assigned"
    expert = view.assigned_expert
    named = "(none eligible)" if expert is None else one_line_safe(expert)
    lines = [
        f"{one_line_safe(view.question.id)}  {role}  expert {named}  "
        f"{one_line_safe(view.question.claim)}"
    ]
    for proposal in view.proposals:
        yours = "  (yours to confirm)" if proposal.id in view.confirmable else ""
        lines.append(
            f"  proposed {one_line_safe(proposal.id)}  {one_line_safe(proposal.claim)}{yours}"
        )
    return lines


def _echo_views(views: Sequence[QuestionView], person_id: str, *, as_json: bool) -> int:
    """`kb questions list`'s output, locally and in remote mode; the exit code."""
    if as_json:
        typer.echo(json.dumps([view.model_dump(mode="json") for view in views], indent=2))
        return 0
    if not views:
        typer.echo("no open questions")
    for view in views:
        for line in _view_lines(view, person_id):
            typer.echo(line)
    return 0


@questions_app.command(name="list")
def questions_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """List the open questions you asked or are the expert on, each with the answers
    proposed for it that you read; one you may confirm now is marked. Off the team store
    each question is first routed again when its expert is none or can no longer read it,
    and escalated when it has waited past \\[questions] escalate_days; on the team store the
    server's sweep does that. In remote mode the team server lists yours there."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        views = models(remote.get("/v1/questions"), QuestionView)
        return _echo_views(views, solo.person_id, as_json=as_json)

    if _with_remote(directory, remote_body):
        return

    def body(solo: Solo) -> int:
        # Routing and listing classify nothing, so the context has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        if not solo.on_team_store:
            # The local CLI has no server hook: it runs the sweeps itself, as the solo person.
            reroute_open_questions(solo.store, context=context, actor=solo.person_id)
            escalate_due(solo.store, context=context, actor=solo.person_id)
        views = questions_for(
            solo.store, person_id=solo.person_id, reader=solo.reader, context=context
        )
        return _echo_views(views, solo.person_id, as_json=as_json)

    _with_solo(directory, body)


QuestionArg = Annotated[str, typer.Argument(help="The question's id")]
AnswerArg = Annotated[str, typer.Argument(help="The proposed answer's item id")]


def _settle(action: str, question: str, answer: str, directory: Path, line: str) -> None:
    """`kb questions confirm` or `reject` (`action`) of `answer` for `question`, printing
    `line` once it is done. A question you may not settle, or cannot read, answers as an
    absent one. A malformed answer id is refused alike in both modes: the server's 400
    prints `ValidationError` and exits 2, and locally the same line and code come before
    the store is read."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        path = "/v1/questions/" + segment(question) + "/" + action
        model(remote.post(path, {"answer": answer}), Citation)
        typer.echo(line)
        return 0

    if _with_remote(directory, remote_body, not_found=question):
        return

    settle = confirm_answer if action == "confirm" else reject_answer

    def body(solo: Solo) -> int:
        if re.fullmatch(ITEM_ID_PATTERN, answer) is None:  # as the server's AnswerRefArgs
            typer.echo(_MALFORMED_ANSWER, err=True)
            return 2
        # Settling a proposal classifies nothing, so the context has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        try:
            settle(
                solo.store,
                question,
                answer,
                person_id=solo.person_id,
                context=context,
                actor=solo.person_id,
            )
        except NotFound as exc:
            typer.echo(f"not found: {one_line_safe(str(exc))}", err=True)
            return 1
        except NotAuthorised:  # answered exactly as the server answers it: an absent question
            typer.echo(f"not found: {one_line_safe(question)}", err=True)
            return 1
        typer.echo(line)
        return 0

    _with_solo(directory, body)


@questions_app.command(name="confirm")
def questions_confirm(
    question: QuestionArg, answer: AnswerArg, directory: DirOption = Path(".")
) -> None:
    """Confirm a proposed answer to a question, which closes it and every duplicate of it.
    The asker may confirm at once; the assigned expert once \\[questions] escalate_days have
    passed since it was proposed. In remote mode the team server confirms it, as you."""
    line = f"answered {one_line_safe(question)} with {one_line_safe(answer)}"
    _settle("confirm", question, answer, directory, line)


@questions_app.command(name="reject")
def questions_reject(
    question: QuestionArg, answer: AnswerArg, directory: DirOption = Path(".")
) -> None:
    """Reject a proposed answer to a question, which stays open; who may reject is who may
    confirm. In remote mode the team server rejects it, as you."""
    line = f"rejected {one_line_safe(answer)} for {one_line_safe(question)}"
    _settle("reject", question, answer, directory, line)
