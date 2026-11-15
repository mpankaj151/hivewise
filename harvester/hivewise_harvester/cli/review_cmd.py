"""The kb review sub-app: list, show, accept, reject, edit, requeue and dismiss; and held,
reapprove and decline for the items a compromised key signed."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer

from hivewise_core import review
from hivewise_core.config import build_classifier
from hivewise_core.feedback import flagged_notes
from hivewise_core.ingest import WriteOutcome, WriteResult
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Kind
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
    _with_solo,
    _withdrawal_classifier,
)
from hivewise_harvester.keys import ensure_device_key
from hivewise_harvester.push import queue_sink, team_mode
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


@review_app.command(name="list")
def review_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """Expire stale candidates, then list the queue, one line per document, then the expired
    documents, the feedback notes the screen flagged and the notices waiting for you, each
    section only when it has a line."""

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
        notes = flagged_notes(solo.store, reader=solo.reader)
        if notes:
            typer.echo("flagged feedback notes:")
        for item, vote in notes:
            # The note was redacted when the vote was cast; it prints as one safe line.
            typer.echo(
                f"  {item.core.id}  {one_line_safe(vote.principal.id)}  {vote.value}  "
                f"{one_line_safe(vote.note or '')}"
            )
        notices = solo.store.list_notices(solo.person_id)
        if notices:
            typer.echo("notices:")
        for notice in notices:
            # A notice naming an item names its id, which its recipient can read and pass to
            # kb confirm or kb review reapprove. The link is source text: one safe line.
            named = "" if notice.item_id is None else f"item {one_line_safe(notice.item_id)}  "
            link = "(no link)" if notice.source_link is None else one_line_safe(notice.source_link)
            captured = "-" if notice.captured_at is None else notice.captured_at.isoformat()
            typer.echo(f"  {notice.id}  {notice.kind.value}  {named}{link}  {captured}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="dismiss")
def review_dismiss(notice_id: str, directory: DirOption = Path(".")) -> None:
    """Dismiss a notice addressed to you; it leaves kb review list and kb status."""

    def body(solo: Solo) -> int:
        # Dismissing classifies nothing, so the context has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        dismiss(
            solo.store, notice_id, person_id=solo.person_id, context=context, actor=solo.person_id
        )
        typer.echo(f"dismissed {notice_id}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="held")
def review_held(directory: DirOption = Path(".")) -> None:
    """List the held items your keys signed: a key revoked with --compromised-since holds
    what it signed after that time, until you re-approve or decline each. An admin also
    sees the held items they read whose key's person cannot read them, which only an admin
    may decline."""

    def body(solo: Solo) -> int:
        for item in review.held(solo.store, person_id=solo.person_id, reader=solo.reader):
            typer.echo(f"{item.core.id}  {one_line_safe(item.core.claim)}")
        # Listing classifies nothing, so the context has no spend to keep.
        graph = team.ingest_context(solo, build_classifier(solo.config)).graph
        if not graph.is_admin(solo.person_id):
            return 0
        orphans = orphaned_held(solo.store, graph=graph, reader=solo.reader)
        if orphans:
            typer.echo("held whose key's person cannot read them:")
        for item in orphans:
            typer.echo(f"  {item.core.id}  {one_line_safe(item.core.claim)}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="reapprove")
def review_reapprove(item_id: str, directory: DirOption = Path(".")) -> None:
    """Re-approve a held item your key signed: it is live again, re-checked against its
    neighbours, and the line shows its status after that. If you can no longer read its
    scope, or its claim was forgotten since, it is declined instead and the line says why."""

    def body(solo: Solo) -> int:
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            result = reapprove(
                solo.store, item_id, person_id=solo.person_id, context=context, actor=solo.person_id
            )
        if isinstance(result, WithdrawalReport):
            typer.echo(
                f"declined {item_id} ({result.reject_reason}): notified {len(result.notified)}"
            )
        else:
            typer.echo(f"reapproved {item_id}: {result.item.status.value}")
        if result.deferred:
            typer.echo(f"deferred re-checks: {len(result.deferred)}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="decline")
def review_decline(item_id: str, directory: DirOption = Path(".")) -> None:
    """Decline a held item your key signed, or, as an admin who reads it, one whose key's
    person cannot read it: it is removed, with no tombstone, and co-contributors who read
    it are notified."""

    def body(solo: Solo) -> int:
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            report = decline(
                solo.store, item_id, person_id=solo.person_id, context=context, actor=solo.person_id
            )
        typer.echo(f"declined {item_id}: notified {len(report.notified)}")
        if report.deferred:
            typer.echo(f"deferred re-checks: {len(report.deferred)}")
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
