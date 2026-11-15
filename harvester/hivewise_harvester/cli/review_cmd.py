"""The kb review sub-app: list, show, accept, reject, edit, requeue and dismiss; and held,
reapprove and decline for the items a compromised key signed. In remote mode held,
reapprove, decline and dismiss, and the notes and notices of list, go to the team server."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

import typer

from hivewise_core import review
from hivewise_core.config import build_classifier
from hivewise_core.feedback import flagged_notes
from hivewise_core.ingest import WriteOutcome, WriteResult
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


def _expire(solo: Solo) -> None:
    window = timedelta(days=solo.config.harvest.review_expiry_days)
    expired = review.expire_candidates(
        solo.store,
        reviewer=solo.reader.person_id,
        now=datetime.now(UTC),
        window=window,
        actor="review",
    )
    if expired:
        typer.echo(f"expired {len(expired)} candidates", err=True)


def _header(doc: review.QueueDocument) -> str:
    # The link is source text, or a kb_add caller's: each text field prints as one safe line.
    return (
        f"{one_line_safe(doc.key)}  {len(doc.items)} candidates  {len(doc.flagged)} flagged  "
        f"{len(doc.pending_write)} pending write  {one_line_safe(doc.source_type)}  "
        f"{one_line_safe(doc.link)}"
    )


def write_line(result: WriteResult) -> str:
    """The line `kb review accept` prints for one write; `queued <id>` for one a team-mode
    accept queued for kb push."""
    match result.outcome:
        case WriteOutcome.MERGED:
            return f"merged {result.id} into {result.target_id}"
        case WriteOutcome.REJECTED:
            return f"rejected {result.id}: {result.reason}"
        case WriteOutcome.QUEUED:
            return f"queued {result.id}"
        case _:
            return f"{result.outcome} {result.id}"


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


def _remote_sections(solo: Solo) -> int:
    """The server's sections of a remote `kb review list`: the flagged notes and the notices
    the team server holds for you, printed as the local ones are; the exit code.

    With no session.json there is no server part: nothing is printed and the exit is 0.
    The first other RemoteError ends the server part, with no further request: its
    `_remote_failure` line goes to stderr and the exit is that line's code.
    """
    try:
        with open_remote(solo) as remote:
            notes = models(remote.get("/v1/review/notes"), FlaggedNote)
            _echo_notes([(n.item_id, n.principal_id, n.value, n.note) for n in notes])
            _echo_notices(models(remote.get("/v1/notices"), Notice))
    except RemoteError as exc:
        if exc.code == "not_signed_in":
            return 0
        line, code = _remote_failure(exc, solo.config.team.server_url or "", not_found=None)
        typer.echo(line, err=True)
        return code
    return 0


@review_app.command(name="list")
def review_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """Expire stale candidates, then list the queue, one line per document, then the expired
    documents, the feedback notes the screen flagged and the notices waiting for you, each
    section only when it has a line. In remote mode the notes and notices are the team
    server's, read through your kb login session, and signed out only this machine's
    sections are listed. --json lists this machine's documents alone."""

    def body(solo: Solo) -> int:
        _expire(solo)
        documents = review.queue(solo.store, reviewer=solo.reader.person_id)
        if as_json:
            typer.echo(json.dumps([doc.model_dump(mode="json") for doc in documents], indent=2))
            return 0
        for doc in documents:
            typer.echo(_header(doc))
        expired = review.expired_documents(solo.store, reader=solo.reader, only=team.own_rows(solo))
        if expired:
            typer.echo(f"expired documents: {len(expired)} (kb review requeue KEY)")
        for doc in expired:
            typer.echo(f"  {_header(doc)}")
        if remote_mode(solo.config):
            return _remote_sections(solo)
        notes = flagged_notes(solo.store, reader=solo.reader)
        _echo_notes(
            [(item.core.id, vote.principal.id, vote.value, vote.note) for item, vote in notes]
        )
        _echo_notices(solo.store.list_notices(solo.person_id))
        return 0

    _with_solo(directory, body)


def _dismissed_line(notice_id: str) -> str:
    """The line `kb review dismiss` prints, locally and in remote mode."""
    return f"dismissed {one_line_safe(notice_id)}"


@review_app.command(name="dismiss")
def review_dismiss(notice_id: str, directory: DirOption = Path(".")) -> None:
    """Dismiss a notice addressed to you; it leaves kb review list and kb status. In remote
    mode the team server dismisses it, as you."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        path = "/v1/notices/" + segment(notice_id) + "/dismiss"
        typer.echo(_dismissed_line(model(remote.post(path, {}), Notice).id))
        return 0

    if _with_remote(directory, remote_body, not_found=notice_id):
        return

    def body(solo: Solo) -> int:
        # Dismissing classifies nothing, so the context has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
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


@review_app.command(name="show")
def review_show(
    target: Annotated[str, typer.Argument(help="Document key, document link or item id")],
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Show one document's candidates with their flags, excerpts, topics, project and
    valid_from; an expired document too."""

    def body(solo: Solo) -> int:
        doc = review.find_document(
            solo.store,
            target,
            reviewer=solo.reader.person_id,
            reader=solo.reader,
            only=team.own_rows(solo),
        )
        if as_json:
            typer.echo(doc.model_dump_json(indent=2))
            return 0
        typer.echo(_header(doc))
        for item in doc.items:
            core = item.core
            flags = f"  flags: {', '.join(item.flags)}" if item.flags else ""
            typer.echo(f"  {core.id}  [{core.kind}]  {one_line_safe(core.claim)}{flags}")
            # The excerpts are what a reviewer checks the claim against (R43).
            for source in core.sources:
                typer.echo(f"    excerpt: {one_line_safe(source.excerpt or '') or 'none'}")
            if core.topics:
                typer.echo(f"    topics: {', '.join(one_line_safe(t) for t in core.topics)}")
            if core.project:
                typer.echo(f"    project: {one_line_safe(core.project)}")
            typer.echo(f"    valid_from: {core.valid_from.isoformat()}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="accept")
def review_accept(
    targets: Annotated[list[str], typer.Argument(help="Document keys, links or item ids")],
    include_flagged: Annotated[
        bool, typer.Option("--include-flagged", help="Also accept injection-suspect candidates")
    ] = False,
    directory: DirOption = Path("."),
) -> None:
    """Approve, sign with this device's key and write each target's candidates;
    injection-suspect ones need a flag. A rejected candidate prints `rejected ID: REASON`.
    In team mode ([team] server_url set) each one is queued instead (`queued ID`) and the
    queue pushed to the server, which needs this device's key enrolled there (kb enrol)."""

    def body(solo: Solo) -> int:
        signer = ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
        in_team = team_mode(solo)
        if in_team and _not_enrolled(solo, signer[1].key_id):
            return 1  # before anything is approved, signed, queued or discarded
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
            )
        for result in report.written:
            typer.echo(write_line(result))
        skipped = report.skipped_flagged
        if skipped:
            typer.echo(
                f"skipped {len(skipped)} injection-suspect candidates: {', '.join(skipped)}; "
                "pass --include-flagged to accept them deliberately"
            )
        if report.stopped is not None:
            typer.echo(f"stopped: {report.stopped}")
        for missing in report.not_found:
            typer.echo(f"not found: {missing}", err=True)
        if any(result.outcome is WriteOutcome.QUEUED for result in report.written):
            _push_after_accept(solo, signer)
        return 1 if report.not_found and not (report.written or skipped or report.stopped) else 0

    _with_solo(directory, body)


@review_app.command(name="reject")
def review_reject(
    item_ids: Annotated[list[str], typer.Argument(help="Candidate ids")],
    directory: DirOption = Path("."),
) -> None:
    """Discard candidates in your queue."""

    def body(solo: Solo) -> int:
        rejected = review.reject(
            solo.store,
            item_ids,
            reviewer=solo.reader.person_id,  # the id the queue is listed under
            actor=solo.config.solo.person_id,
        )
        for item_id in rejected:
            typer.echo(f"rejected {item_id}")
        for item_id in item_ids:
            if item_id not in rejected:
                typer.echo(f"not found: {item_id}", err=True)
        return 0 if rejected else 1

    _with_solo(directory, body)


@review_app.command(name="edit")
def review_edit(
    item_id: str,
    claim: Annotated[str | None, typer.Option(help="The new claim")] = None,
    kind: Annotated[Kind | None, typer.Option(help="fact, decision, how-to or preference")] = None,
    topic: Annotated[list[str] | None, typer.Option(help="Repeatable; replaces the topics")] = None,
    directory: DirOption = Path("."),
) -> None:
    """Rewrite an unapproved candidate's claim, kind or topics in your queue."""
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
        )
        typer.echo(f"edited {edited.core.id}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="requeue")
def review_requeue(
    target: Annotated[str, typer.Argument(help="Document key, document link or item id")],
    directory: DirOption = Path("."),
) -> None:
    """Move a document's expired candidates back into the queue."""

    def body(solo: Solo) -> int:
        ids = review.requeue(
            solo.store,
            target,
            reader=solo.reader,
            actor=solo.config.solo.person_id,
            only=team.own_rows(solo),
        )
        typer.echo(f"requeued {len(ids)} candidates")
        return 0

    _with_solo(directory, body)
