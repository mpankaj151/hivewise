"""The kb review sub-app: list, show, accept, reject, edit, requeue and dismiss; and held,
reapprove and decline for the items a compromised key signed; and web, the local review page
(`review_web`), over the same local queue, accept and reject (`local_queue`, `local_accept`,
`local_reject`). The local queue is the `[solo]` person's candidates and the flagged kb_ask
questions they review (`team.reviewable_here` on the team store); an accepted question is
written where it is stored, never pushed. In remote mode held, reapprove, decline and dismiss,
the server sections of list (the server's kb_add queue, its expired documents, the notes and
the notices), and show, accept, reject and requeue with --server go to the team server."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from hivewise_core import review
from hivewise_core.config import build_classifier
from hivewise_core.errors import NotFound
from hivewise_core.feedback import flagged_notes
from hivewise_core.ingest import WriteOutcome, WriteResult
from hivewise_core.ingest_context import KB_ASK_HARVESTER_ID, notice_visible, visible_notices
from hivewise_core.records import Notice
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Kind, Status
from hivewise_core.wire import FlaggedNote, HeldOutcome, HeldView
from hivewise_core.withdrawal import (
    WithdrawalReport,
    decline,
    dismiss,
    orphaned_held,
    reapprove,
)
from hivewise_harvester import team
from hivewise_harvester.cli._common import (
    DirOption,
    JsonOption,
    _check_person_input,
    _classifier,
    _not_enrolled,
    _push_after_accept,
    _remote_failure,
    _with_remote,
    _with_solo,
    _withdrawal_classifier,
)
from hivewise_harvester.keys import ensure_device_key
from hivewise_harvester.push import queue_sink, team_mode
from hivewise_harvester.remote import (
    Remote,
    RemoteError,
    model,
    models,
    open_remote,
    remote_mode,
    segment,
)
from hivewise_harvester.solo import Solo

review_app = typer.Typer(
    help="Review harvested candidates one document at a time.", no_args_is_help=True
)


# The harvester id whose candidates, flagged questions, the local queue reaches beyond the
# reviewer's own: on the team store `team.reviewable_here` keeps those the `[solo]` person
# reviews, and off it every one is the solo person's, authored under `solo.person_id` while
# the queue is listed under `solo.reader.person_id` (they differ under an empty `[solo]
# person_id`). A candidate reached both ways is listed once.
_QUESTIONS = [KB_ASK_HARVESTER_ID]


def _expire(solo: Solo) -> None:
    """Expire the stale candidates in the local queue. Off the team store that includes the
    solo person's flagged questions; on it the server's sweep expires flagged questions, so
    only the operator's own candidates are expired here, as before, and never a team
    source's candidate naming them as its linked speaker (`team.mine_here`)."""
    window = timedelta(days=solo.config.harvest.review_expiry_days)
    questions = not solo.on_team_store
    expired = review.expire_candidates(
        solo.store,
        reviewer=solo.reader.person_id,
        now=datetime.now(UTC),
        window=window,
        actor="review",
        only=team.mine_here(solo),
        harvester_ids=_QUESTIONS if questions else (),
        reader=solo.reader if questions else None,
    )
    if expired:
        typer.echo(f"expired {len(expired)} candidates", err=True)


def local_queue(solo: Solo) -> list[review.QueueDocument]:
    """Expire the stale candidates, then the local queue `kb review list` lists: the `[solo]`
    person's candidates and the flagged questions they review (`team.reviewable_here`)."""
    _expire(solo)
    return review.queue(
        solo.store,
        reviewer=solo.reader.person_id,
        only=team.reviewable_here(solo),
        harvester_ids=_QUESTIONS,
        reader=solo.reader,
    )


def local_accept(
    solo: Solo,
    targets: Sequence[str],
    *,
    include_flagged: bool,
    notify: Callable[[str], None],
    on_report: Callable[[review.AcceptReport], None] = lambda _: None,
) -> review.AcceptReport | None:
    """Approve, sign with this device's key and write `targets`' candidates in the local
    queue, as `kb review accept` does; in team mode queue them instead and push the queue.
    The device key's notices go to `notify`. None when team mode's enrolment check fails,
    before anything is approved, signed, queued or discarded. `on_report` gets the report
    right after the accept and before the push, so a caller prints it in that order."""
    signer = ensure_device_key(solo, notify=notify)
    in_team = team_mode(solo)
    if in_team and _not_enrolled(solo, signer[1].key_id):
        return None
    with _classifier(solo) as classifier:
        report = review.accept(
            solo.store,
            targets,
            reviewer=solo.reader.person_id,
            approver=solo.person_id,  # the person the device key is enrolled for
            actor=solo.config.solo.person_id,
            include_flagged=include_flagged,
            # graph_for upserts the [solo] person: the first accept after an upgrade
            # writes it.
            context=team.ingest_context(solo, classifier),
            signer=signer,
            sink=queue_sink(solo, signer[1].key_id) if in_team else None,
            only=team.reviewable_here(solo),
            harvester_ids=_QUESTIONS,
            reader=solo.reader,
        )
    on_report(report)
    if any(result.outcome is WriteOutcome.QUEUED for result in report.written):
        _push_after_accept(solo, signer)
    return report


def local_reject(solo: Solo, item_ids: Sequence[str]) -> list[str]:
    """Discard `item_ids` from the local queue, as `kb review reject` does; the ids
    discarded."""
    return review.reject(
        solo.store,
        item_ids,
        reviewer=solo.reader.person_id,  # the id the queue is listed under
        actor=solo.config.solo.person_id,
        only=team.reviewable_here(solo),
        harvester_ids=_QUESTIONS,
        reader=solo.reader,
    )


def _header(doc: review.QueueDocument) -> str:
    # The link is source text, or a kb_add caller's: each text field prints as one safe line.
    return (
        f"{one_line_safe(doc.key)}  {len(doc.items)} candidates  {len(doc.flagged)} flagged  "
        f"{len(doc.pending_write)} pending write  {one_line_safe(doc.source_type)}  "
        f"{one_line_safe(doc.link)}"
    )


def write_line(result: WriteResult) -> str:
    """The line `kb review accept` prints for one write; `queued <id>` for one a team-mode
    accept queued for kb push. With --server the ids and the reason are the server's text, so
    each prints as one safe line."""
    item_id = one_line_safe(result.id)
    match result.outcome:
        case WriteOutcome.MERGED:
            return f"merged {item_id} into {one_line_safe(str(result.target_id))}"
        case WriteOutcome.REJECTED:
            return f"rejected {item_id}: {one_line_safe(str(result.reason))}"
        case WriteOutcome.QUEUED:
            return f"queued {item_id}"
        case _:
            return f"{result.outcome.value} {item_id}"


def _note_line(item_id: str, principal_id: str, value: str, note: str | None) -> str:
    """One flagged feedback note as `kb review list` prints it, locally and in remote mode.
    The note was redacted when the vote was cast; it prints as one safe line."""
    return (
        f"  {one_line_safe(item_id)}  {one_line_safe(principal_id)}  {value}  "
        f"{one_line_safe(note or '')}"
    )


def _notice_line(notice: Notice) -> str:
    """One notice as `kb review list` prints it, locally and in remote mode. A notice naming
    an item names its id, which its recipient can read and pass to kb confirm or kb review
    reapprove. The link is source text: one safe line."""
    named = "" if notice.item_id is None else f"item {one_line_safe(notice.item_id)}  "
    link = "(no link)" if notice.source_link is None else one_line_safe(notice.source_link)
    captured = "-" if notice.captured_at is None else notice.captured_at.isoformat()
    return f"  {one_line_safe(notice.id)}  {notice.kind.value}  {named}{link}  {captured}"


def _echo_notes(notes: Sequence[tuple[str, str, str, str | None]]) -> None:
    """The flagged feedback notes section, each note (item id, principal id, value, note);
    nothing without a note."""
    if notes:
        typer.echo("flagged feedback notes:")
    for note in notes:
        typer.echo(_note_line(*note))


def _echo_notices(notices: Sequence[Notice]) -> None:
    """The notices section; nothing without a notice."""
    if notices:
        typer.echo("notices:")
    for notice in notices:
        typer.echo(_notice_line(notice))


def _echo_expired(documents: Sequence[review.QueueDocument], *, server: bool) -> None:
    """The expired documents section, this machine's or (with `server`) the team server's,
    each document's header indented; nothing without a document."""
    if not documents:
        return
    if server:
        typer.echo(f"server expired documents: {len(documents)} (kb review requeue --server KEY)")
    else:
        typer.echo(f"expired documents: {len(documents)} (kb review requeue KEY)")
    for doc in documents:
        typer.echo(f"  {_header(doc)}")


def _remote_sections(solo: Solo) -> int:
    """The server's sections of a remote `kb review list`, printed as the local ones are: the
    kb_add queue the team server holds for you (`server queue:`), your expired documents
    there, then the flagged notes and the notices; the exit code.

    The server part is read whole before any of it prints. With no session.json there is no
    server part: nothing is printed and the exit is 0. The first other RemoteError ends the
    server part, with no further request and none of it printed: its `_remote_failure` line
    goes to stderr and the exit is that line's code.
    """
    try:
        with open_remote(solo) as remote:
            notes = models(remote.get("/v1/review/notes"), FlaggedNote)
            notices = models(remote.get("/v1/notices"), Notice)
            documents = models(remote.get("/v1/review"), review.QueueDocument)
            expired = models(remote.get("/v1/review/expired"), review.QueueDocument)
    except RemoteError as exc:
        if exc.code == "not_signed_in":
            return 0
        line, code = _remote_failure(exc, solo.config.team.server_url or "", not_found=None)
        typer.echo(line, err=True)
        return code
    if documents:
        typer.echo("server queue:")
    for doc in documents:
        typer.echo(_header(doc))
    _echo_expired(expired, server=True)
    _echo_notes([(n.item_id, n.principal_id, n.value, n.note) for n in notes])
    _echo_notices(notices)
    return 0


def _on_server(
    directory: Path, remote_body: Callable[[Solo, Remote], int], *, not_found: str | None = None
) -> None:
    """Run a `--server` command's `remote_body` against the team server (`_with_remote`);
    outside remote mode it is a usage error, exit 2, with nothing sent."""
    if not _with_remote(directory, remote_body, not_found=not_found):
        typer.echo("--server needs [team] server_url", err=True)
        raise typer.Exit(2)


def _ids(data: Any) -> list[str]:
    """A server answer that is a list of ids; RemoteError `bad_response` for anything else."""
    if not isinstance(data, list) or not all(isinstance(each, str) for each in data):
        raise RemoteError("bad_response")
    return data


# The option that sends show, accept, reject and requeue to the team server's kb_add queue.
ServerOption = Annotated[
    bool,
    typer.Option(
        "--server",
        help="Act on the team server's kb_add queue, through your kb login session",
    ),
]


@review_app.command(name="list")
def review_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """Expire stale candidates, then list the queue, one line per document, then the expired
    documents, the feedback notes the screen flagged and the notices waiting for you, each
    section only when it has a line. The queue holds your candidates and the flagged
    questions you review: on the team store never your own one, which another person
    reviews, nor one in a scope you no longer read. In remote mode the team server's kb_add
    queue and your expired documents there follow this machine's sections, and the notes
    and notices are the server's, all read through your kb login session; signed out only
    this machine's sections are listed. --json lists this machine's documents alone."""

    def body(solo: Solo) -> int:
        documents = local_queue(solo)
        if as_json:
            typer.echo(json.dumps([doc.model_dump(mode="json") for doc in documents], indent=2))
            return 0
        for doc in documents:
            typer.echo(_header(doc))
        expired = review.expired_documents(
            solo.store, reader=solo.reader, only=team.mine_here(solo)
        )
        _echo_expired(expired, server=False)
        if remote_mode(solo.config):
            return _remote_sections(solo)
        notes = flagged_notes(solo.store, reader=solo.reader)
        _echo_notes(
            [(item.core.id, vote.principal.id, vote.value, vote.note) for item, vote in notes]
        )
        _echo_notices(visible_notices(solo.store, solo.person_id, reader=solo.reader))
        return 0

    _with_solo(directory, body)


def _dismissed_line(notice_id: str) -> str:
    """The line `kb review dismiss` prints, locally and in remote mode."""
    return f"dismissed {one_line_safe(notice_id)}"


@review_app.command(name="dismiss")
def review_dismiss(notice_id: str, directory: DirOption = Path(".")) -> None:
    """Dismiss a notice addressed to you; it leaves kb review list and kb status. A notice
    you may no longer see (its item is in a scope you have left, or gone) answers `not
    found`, as an absent one does, and stays undismissed. In remote mode the team server
    dismisses it, as you."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        path = "/v1/notices/" + segment(notice_id) + "/dismiss"
        typer.echo(_dismissed_line(model(remote.post(path, {}), Notice).id))
        return 0

    if _with_remote(directory, remote_body, not_found=notice_id):
        return

    def body(solo: Solo) -> int:
        # Dismissing classifies nothing, so the context has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        # As the server answers it (ruling T13-2): a notice the operator is not shown is
        # answered as an absent id, and nothing is dismissed.
        notice = solo.store.get_notice(notice_id)
        if notice is not None and not notice_visible(solo.store, notice, reader=solo.reader):
            raise NotFound(notice_id)
        dismiss(
            solo.store, notice_id, person_id=solo.person_id, context=context, actor=solo.person_id
        )
        typer.echo(_dismissed_line(notice_id))
        return 0

    _with_solo(directory, body)


def _held_line(item_id: str, claim: str) -> str:
    """One held item as `kb review held` lists it: its id and claim, each one safe line."""
    return f"{one_line_safe(item_id)}  {one_line_safe(claim)}"


def _echo_held(held: Sequence[tuple[str, str]], orphaned: Sequence[tuple[str, str]]) -> None:
    """`kb review held`'s lines, locally and in remote mode: each held item (id, claim), then
    the section of the held items no key's person can settle, when there are any."""
    for item_id, claim in held:
        typer.echo(_held_line(item_id, claim))
    if orphaned:
        typer.echo("held whose key's person cannot read them:")
    for item_id, claim in orphaned:
        typer.echo(f"  {_held_line(item_id, claim)}")


@review_app.command(name="held")
def review_held(directory: DirOption = Path(".")) -> None:
    """List the held items your keys signed: a key revoked with --compromised-since holds
    what it signed after that time, until you re-approve or decline each. An admin also
    sees the held items they read whose key's person cannot read them, which only an admin
    may decline. In remote mode the team server lists the ones you read there."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        view = model(remote.get("/v1/review/held"), HeldView)
        _echo_held(
            [(each.id, each.claim) for each in view.held],
            [(each.id, each.claim) for each in view.orphaned],
        )
        return 0

    if _with_remote(directory, remote_body):
        return

    def body(solo: Solo) -> int:
        held = review.held(solo.store, person_id=solo.person_id, reader=solo.reader)
        graph = team.graph_for(solo)
        orphans = (
            orphaned_held(solo.store, graph=graph, reader=solo.reader)
            if graph.is_admin(solo.person_id)
            else []
        )
        _echo_held(
            [(item.core.id, item.core.claim) for item in held],
            [(item.core.id, item.core.claim) for item in orphans],
        )
        return 0

    _with_solo(directory, body)


def _held_lines(
    outcome: Literal["reapproved", "declined"],
    item_id: str,
    *,
    status: Status | None,
    reason: str | None,
    notified: int,
    deferred: int,
) -> list[str]:
    """The lines `kb review reapprove` and `decline` print, locally and in remote mode: the
    item re-approved with its status, or declined (with the reason a failed re-approval
    gives) and the co-contributors notified; then the deferred re-checks, when any."""
    shown = one_line_safe(item_id)
    if outcome == "reapproved":
        lines = [f"reapproved {shown}: {'-' if status is None else status.value}"]
    elif reason is not None:
        lines = [f"declined {shown} ({one_line_safe(reason)}): notified {notified}"]
    else:
        lines = [f"declined {shown}: notified {notified}"]
    if deferred:
        lines.append(f"deferred re-checks: {deferred}")
    return lines


def _held_remote(
    action: Literal["reapprove", "decline"], item_id: str
) -> Callable[[Solo, Remote], int]:
    """The remote body of `kb review reapprove` or `decline` on `item_id`: `_held_lines` for
    the team server's answer."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        path = "/v1/review/held/" + segment(item_id) + "/" + action
        outcome = model(remote.post(path, {}), HeldOutcome)
        lines = _held_lines(
            outcome.outcome,
            outcome.item_id,
            status=outcome.status,
            reason=outcome.reason,
            notified=outcome.notified,
            deferred=outcome.deferred,
        )
        for line in lines:
            typer.echo(line)
        return 0

    return remote_body


@review_app.command(name="reapprove")
def review_reapprove(item_id: str, directory: DirOption = Path(".")) -> None:
    """Re-approve a held item your key signed: it is live again, re-checked against its
    neighbours, and the line shows its status after that. If you can no longer read its
    scope, or its claim was forgotten since, it is declined instead and the line says why.
    In remote mode the team server re-approves it, as you."""
    if _with_remote(directory, _held_remote("reapprove", item_id), not_found=item_id):
        return

    def body(solo: Solo) -> int:
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            result = reapprove(
                solo.store, item_id, person_id=solo.person_id, context=context, actor=solo.person_id
            )
        if isinstance(result, WithdrawalReport):
            lines = _held_lines(
                "declined",
                item_id,
                status=None,
                reason=result.reject_reason,
                notified=len(result.notified),
                deferred=len(result.deferred),
            )
        else:
            lines = _held_lines(
                "reapproved",
                item_id,
                status=result.item.status,
                reason=None,
                notified=0,
                deferred=len(result.deferred),
            )
        for line in lines:
            typer.echo(line)
        return 0

    _with_solo(directory, body)


@review_app.command(name="decline")
def review_decline(item_id: str, directory: DirOption = Path(".")) -> None:
    """Decline a held item your key signed, or, as an admin who reads it, one whose key's
    person cannot read it: it is removed, with no tombstone, and co-contributors who read
    it are notified. In remote mode the team server declines it, as you."""
    if _with_remote(directory, _held_remote("decline", item_id), not_found=item_id):
        return

    def body(solo: Solo) -> int:
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            report = decline(
                solo.store, item_id, person_id=solo.person_id, context=context, actor=solo.person_id
            )
        lines = _held_lines(
            "declined",
            item_id,
            status=None,
            reason=None,
            notified=len(report.notified),
            deferred=len(report.deferred),
        )
        for line in lines:
            typer.echo(line)
        return 0

    _with_solo(directory, body)


def _show_document(doc: review.QueueDocument, *, as_json: bool) -> None:
    """Print one document as `kb review show` does, locally and with --server: its header,
    then each candidate with its flags, excerpts, topics, project and valid_from; or, with
    `as_json`, the document as JSON."""
    if as_json:
        typer.echo(doc.model_dump_json(indent=2))
        return
    typer.echo(_header(doc))
    for item in doc.items:
        core = item.core
        # With --server the item is the server's text: its id and flags print as safe lines.
        shown = ", ".join(one_line_safe(flag) for flag in item.flags)
        flags = f"  flags: {shown}" if item.flags else ""
        typer.echo(f"  {one_line_safe(core.id)}  [{core.kind}]  {one_line_safe(core.claim)}{flags}")
        # The excerpts are what a reviewer checks the claim against (R43).
        for source in core.sources:
            typer.echo(f"    excerpt: {one_line_safe(source.excerpt or '') or 'none'}")
        if core.topics:
            typer.echo(f"    topics: {', '.join(one_line_safe(t) for t in core.topics)}")
        if core.project:
            typer.echo(f"    project: {one_line_safe(core.project)}")
        typer.echo(f"    valid_from: {core.valid_from.isoformat()}")


@review_app.command(name="show")
def review_show(
    target: Annotated[str, typer.Argument(help="Document key, document link or item id")],
    as_json: JsonOption = False,
    server: ServerOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Show one document's candidates with their flags, excerpts, topics, project and
    valid_from; an expired document too. With --server, a document in the team server's
    kb_add queue, or one of your expired ones there."""
    if server:

        def remote_body(solo: Solo, remote: Remote) -> int:
            documents = models(remote.get("/v1/review"), review.QueueDocument)
            doc = review.resolve(documents, target)
            if doc is None:
                expired = models(remote.get("/v1/review/expired"), review.QueueDocument)
                doc = review.resolve(expired, target)
            if doc is None:
                typer.echo(f"not found: {one_line_safe(target)}", err=True)
                return 1
            _show_document(doc, as_json=as_json)
            return 0

        _on_server(directory, remote_body)
        return

    def body(solo: Solo) -> int:
        doc = review.find_document(
            solo.store,
            target,
            reviewer=solo.reader.person_id,
            reader=solo.reader,
            only=team.mine_here(solo),  # the expired lookup: the items the operator revives
            harvester_ids=_QUESTIONS,
            queue_only=team.reviewable_here(solo),
        )
        _show_document(doc, as_json=as_json)
        return 0

    _with_solo(directory, body)


def _accept_lines(report: review.AcceptReport) -> tuple[list[str], list[str], int]:
    """What `kb review accept` prints for `report`, locally and with --server: the stdout
    lines (each write, the injection-suspect candidates skipped, a stop), the stderr lines
    (each target not found, then each candidate whose source's opt-in no longer stands, as
    one safe line), and the exit code, 1 when targets were not found or not current and
    nothing else happened."""
    out = [write_line(result) for result in report.written]
    skipped = report.skipped_flagged
    if skipped:
        # With --server these ids and the stop are the server's text: each prints as one
        # safe line.
        ids = ", ".join(one_line_safe(item_id) for item_id in skipped)
        out.append(
            f"skipped {len(skipped)} injection-suspect candidates: {ids}; "
            "pass --include-flagged to accept them deliberately"
        )
    if report.stopped is not None:
        out.append(f"stopped: {one_line_safe(report.stopped)}")
    err = [f"not found: {one_line_safe(missing)}" for missing in report.not_found]
    err += [f"opt-in no longer current: {one_line_safe(stale)}" for stale in report.not_current]
    refused = report.not_found or report.not_current
    code = 1 if refused and not (report.written or skipped or report.stopped) else 0
    return out, err, code


def _echo_lines(out: Sequence[str], err: Sequence[str]) -> None:
    """`out` on stdout, then `err` on stderr, a line each."""
    for line in out:
        typer.echo(line)
    for line in err:
        typer.echo(line, err=True)


@review_app.command(name="accept")
def review_accept(
    targets: Annotated[list[str], typer.Argument(help="Document keys, links or item ids")],
    include_flagged: Annotated[
        bool, typer.Option("--include-flagged", help="Also accept injection-suspect candidates")
    ] = False,
    server: ServerOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Approve, sign with this device's key and write each target's candidates;
    injection-suspect ones need a flag. A rejected candidate prints `rejected ID: REASON`.
    In team mode (\\[team] server_url set) each one is queued instead (`queued ID`) and the
    queue pushed to the server, which needs this device's key enrolled there (kb enrol).
    With --server, the team server approves and writes each target's candidates in its
    kb_add queue, as you: no device key, since a kb_add candidate is verified by its
    approval."""
    if server:

        def remote_body(solo: Solo, remote: Remote) -> int:
            sent = {"targets": list(targets), "include_flagged": include_flagged}
            report = model(remote.post("/v1/review/accept", sent), review.AcceptReport)
            out, err, code = _accept_lines(report)
            _echo_lines(out, err)
            return code

        _on_server(directory, remote_body)
        return

    def body(solo: Solo) -> int:
        code = 0

        def echo_report(report: review.AcceptReport) -> None:
            # Before the push line, so `queued <id>` prints first.
            nonlocal code
            out, err, code = _accept_lines(report)
            _echo_lines(out, err)

        report = local_accept(
            solo,
            targets,
            include_flagged=include_flagged,
            notify=lambda line: typer.echo(line, err=True),
            on_report=echo_report,
        )
        return 1 if report is None else code

    _with_solo(directory, body)


def _reject_lines(
    item_ids: Sequence[str], rejected: Sequence[str]
) -> tuple[list[str], list[str], int]:
    """What `kb review reject` prints, locally and with --server: a `rejected` line per id
    discarded, a `not found` line on stderr for each other id asked for, each id one safe
    line, and the exit code, 1 when nothing was discarded."""
    out = [f"rejected {one_line_safe(item_id)}" for item_id in rejected]
    err = [f"not found: {one_line_safe(each)}" for each in item_ids if each not in rejected]
    return out, err, 0 if rejected else 1


@review_app.command(name="reject")
def review_reject(
    item_ids: Annotated[list[str], typer.Argument(help="Candidate ids")],
    server: ServerOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Discard candidates in your queue. With --server, candidates in the team server's
    kb_add queue, as you."""
    if server:

        def remote_body(solo: Solo, remote: Remote) -> int:
            rejected = _ids(remote.post("/v1/review/reject", {"item_ids": list(item_ids)}))
            out, err, code = _reject_lines(item_ids, rejected)
            _echo_lines(out, err)
            return code

        _on_server(directory, remote_body)
        return

    def body(solo: Solo) -> int:
        rejected = local_reject(solo, item_ids)
        out, err, code = _reject_lines(item_ids, rejected)
        _echo_lines(out, err)
        return code

    _with_solo(directory, body)


@review_app.command(name="web")
def review_web_command(
    port: Annotated[
        int,
        typer.Option(
            "--port", min=0, max=65535, help="The port to listen on; 0 lets the system pick one"
        ),
    ] = 0,
    directory: DirOption = Path("."),
) -> None:
    """Serve the local queue as a web page on 127.0.0.1, at a URL holding a one-time token
    that this command prints; accept and reject there as kb review accept and reject do.
    Press Ctrl-C to stop. Device-key notices and the type of any error go to stderr, as kb
    review accept prints them; a port already in use exits 1 with one line."""
    from hivewise_harvester import review_web

    def body(solo: Solo) -> int:
        review_web.serve(
            solo, port=port, echo=typer.echo, notify=lambda line: typer.echo(line, err=True)
        )
        return 0

    _with_solo(directory, body)


@review_app.command(name="edit")
def review_edit(
    item_id: str,
    claim: Annotated[str | None, typer.Option(help="The new claim")] = None,
    kind: Annotated[Kind | None, typer.Option(help="fact, decision, how-to or preference")] = None,
    topic: Annotated[list[str] | None, typer.Option(help="Repeatable; replaces the topics")] = None,
    directory: DirOption = Path("."),
) -> None:
    """Rewrite an unapproved candidate's claim, kind or topics in your queue. A question
    cannot be edited: reject it, and its asker asks again."""
    _check_person_input(claim, kind)

    def body(solo: Solo) -> int:
        edited = review.edit(
            solo.store,
            item_id,
            reviewer=solo.reader.person_id,  # the id the queue is listed under
            claim=claim,
            kind=kind,
            topics=topic,
            blocklist=solo.config.privacy.blocklist,
            # An asker never rewrites their own flagged question while it waits for another
            # reviewer.
            only=team.reviewable_here(solo),
            harvester_ids=_QUESTIONS,
            reader=solo.reader,
        )
        typer.echo(f"edited {edited.core.id}")
        return 0

    _with_solo(directory, body)


def _requeued_line(count: int) -> str:
    """The line `kb review requeue` prints, locally and with --server."""
    return f"requeued {count} candidates"


@review_app.command(name="requeue")
def review_requeue(
    target: Annotated[str, typer.Argument(help="Document key, document link or item id")],
    server: ServerOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Move a document's expired candidates back into the queue. With --server, your expired
    candidates in the team server's kb_add queue, which its sweep expires after \\[harvest]
    review_expiry_days."""
    if server:

        def remote_body(solo: Solo, remote: Remote) -> int:
            ids = _ids(remote.post("/v1/review/requeue", {"target": target}))
            typer.echo(_requeued_line(len(ids)))
            return 0

        _on_server(directory, remote_body, not_found=target)
        return

    def body(solo: Solo) -> int:
        ids = review.requeue(
            solo.store,
            target,
            reader=solo.reader,
            actor=solo.config.solo.person_id,
            only=team.mine_here(solo),
        )
        typer.echo(_requeued_line(len(ids)))
        return 0

    _with_solo(directory, body)
