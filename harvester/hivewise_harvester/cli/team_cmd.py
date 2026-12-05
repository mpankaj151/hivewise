"""The kb team commands: key list and revoke, disputes, rule, feedback, confirm and retract,
the withdrawal lines kb forget and kb retract share, and the erasure report's lines kb
forget and kb erasure print."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from hivewise_core import serving
from hivewise_core.config import build_classifier, build_completer
from hivewise_core.disputes import RulingOutcome, RulingResult, reroute_open_disputes, rule
from hivewise_core.errors import RulingBlocked
from hivewise_core.feedback import FeedbackResult, confirm
from hivewise_core.models import TokenBudget
from hivewise_core.portable.layout import converts_to_utc
from hivewise_core.privacy.redact import redact_line, redact_text
from hivewise_core.records import Dispute, KeyRecord, Principal
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Item, Status
from hivewise_core.serving import Citation
from hivewise_core.wire import (
    DisputeMember,
    DisputeView,
    ErasedItemView,
    ErasureReportView,
    MessageLine,
    PersonRecordsView,
    WithdrawalSummary,
)
from hivewise_core.withdrawal import CompromiseReport, compromise_key, retract
from hivewise_harvester import team
from hivewise_harvester.cli._common import (
    DirOption,
    JsonOption,
    _classifier,
    _erase_remote_or_local,
    _merged_target,
    _with_remote,
    _with_solo,
    _withdrawal_classifier,
)
from hivewise_harvester.keys import enrolled_key_id, ensure_device_key
from hivewise_harvester.remote import Remote, model, models, segment
from hivewise_harvester.solo import Solo

key_app = typer.Typer(help="Your device signing keys.", no_args_is_help=True)

_NEEDS_OFFSET = "--compromised-since needs a time with a UTC offset, e.g. 2026-10-27T09:00:00+00:00"


def _when(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _key_dict(key: KeyRecord) -> dict[str, str | None]:
    # Never the public key or the device.key file: the id names the key.
    return {
        "key_id": key.key_id,
        "device_label": key.device_label,
        "enrolled_at": key.enrolled_at.isoformat(),
        "revoked_at": _when(key.revoked_at),
        "compromised_since": _when(key.compromised_since),
    }


def _key_line(key: KeyRecord) -> str:
    """One key as `kb key list` prints it, locally and in remote mode."""
    return (
        f"{one_line_safe(key.key_id)}  {one_line_safe(key.device_label)}  "
        f"enrolled {key.enrolled_at.isoformat()}  "
        f"revoked {_when(key.revoked_at) or '-'}  "
        f"compromised-since {_when(key.compromised_since) or '-'}"
    )


def _echo_keys(keys: list[KeyRecord], *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps([_key_dict(key) for key in keys], indent=2))
        return
    for key in keys:
        typer.echo(_key_line(key))


@key_app.command(name="list")
def key_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """List your keys: id, device label, enrolled, revoked and compromised-since. This
    device's key is created and enrolled first when it needs one. In remote mode the team
    server lists your keys there, and nothing is created."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        _echo_keys(models(remote.get("/v1/keys"), KeyRecord), as_json=as_json)
        return 0

    if _with_remote(directory, remote_body):
        return

    def body(solo: Solo) -> int:
        ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
        person = team.ensure_person(solo)
        _echo_keys(solo.store.list_keys(person.person_id), as_json=as_json)
        return 0

    _with_solo(directory, body)


def _compromise_time(text: str) -> datetime | None:
    """The time `text` gives in ISO 8601 with a UTC offset; None for any other text, since a
    key-compromise time is never given an assumed zone, and for a time that overflows on
    conversion to UTC, which no store holds."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.utcoffset() is None or not converts_to_utc(moment):
        return None
    return moment


@key_app.command(name="revoke")
def key_revoke(
    key_id: str,
    compromised_since: Annotated[
        str | None,
        typer.Option(
            "--compromised-since",
            metavar="TIME",
            help="When the key was compromised, with a UTC offset, e.g. 2026-10-27T09:00:00+00:00",
        ),
    ] = None,
    reason: Annotated[
        str | None, typer.Option("--reason", metavar="TEXT", help="Why, stored redacted")
    ] = None,
    directory: DirOption = Path("."),
) -> None:
    """Revoke a key of yours (an admin may revoke anyone's): ingest refuses what it signs
    from now on. With --compromised-since, every item it signed that was ingested after that
    time, or after an earlier one given before, is held, out of serving until you re-approve
    or decline it in kb review, and its merged entries since then are removed. A rerun
    completes holds an earlier run left undone. A reason is stored as the deterministic
    redaction rules and kb.toml's privacy blocklist leave it, as one line. On a member
    machine in remote mode (\\[team] server_url set, the store not Postgres) it revokes the
    key on the server through your kb login session; kb enrol then replaces this device's
    key if it was the one revoked."""
    since: datetime | None = None
    if compromised_since is not None:
        since = _compromise_time(compromised_since)
        if since is None:  # refused before the store is opened, so nothing is written
            typer.echo(_NEEDS_OFFSET, err=True)
            raise typer.Exit(2)

    def remote_body(solo: Solo, remote: Remote) -> int:
        # The reason leaves the machine redacted; a RedactionError stops the revoke before
        # anything is sent. No local key row is written: kb enrol retires a key the server
        # reports revoked.
        sent = {
            "compromised_since": _when(since),
            "reason": redact_line(reason, blocklist=solo.config.privacy.blocklist),
        }
        path = "/v1/keys/" + segment(key_id) + "/revoke"
        report = model(remote.post(path, sent), CompromiseReport)
        for line in _revoked_lines(key_id, report):
            typer.echo(line)
        if key_id == enrolled_key_id(solo):
            typer.echo("this device's key is revoked; run kb enrol")
        return 0

    if _with_remote(directory, remote_body, not_found=key_id):
        return

    def body(solo: Solo) -> int:
        cleaned = redact_line(reason, blocklist=solo.config.privacy.blocklist)
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            report = compromise_key(
                solo.store,
                key_id,
                compromised_since=since,
                reason=cleaned,
                person_id=solo.person_id,
                context=context,
                actor=solo.person_id,
            )
        for line in _revoked_lines(key_id, report):
            typer.echo(line)
        return 0

    _with_solo(directory, body)


def _revoked_lines(key_id: str, report: CompromiseReport) -> list[str]:
    """The lines `kb key revoke` prints for a key revoked, locally and in remote mode."""
    lines = [
        f"revoked {one_line_safe(key_id)}; held {len(report.held)} items, "
        f"removed {len(report.unmerged)} merged entries"
    ]
    if report.deferred:
        lines.append(f"deferred re-checks: {len(report.deferred)}")
    return lines


def _member_line(
    item_id: str,
    status: Status,
    valid_from: datetime,
    explicit: bool,
    source_type: str,
    source_link: str,
    claim: str,
) -> str:
    """One dispute member: id, status, valid_from date (` explicit` when stated), and its
    first source's type and link, then its claim, each text field one safe line. The local
    and the remote `kb disputes` both print it."""
    stated = " explicit" if explicit else ""
    return (
        f"  {one_line_safe(item_id)}  {status.value}  {valid_from.date().isoformat()}{stated}  "
        f"{one_line_safe(source_type)}  {one_line_safe(source_link)}  {one_line_safe(claim)}"
    )


def _item_member_line(member: Item) -> str:
    """`_member_line` for a member the local store holds."""
    core = member.core
    source = core.sources[0]
    return _member_line(
        core.id,
        member.status,
        core.valid_from,
        core.valid_from_explicit,
        source.type,
        source.link,
        core.claim,
    )


def _view_member_line(member: DisputeMember) -> str:
    """`_member_line` for a member as GET /v1/disputes shows it; `(missing)` with no row."""
    citation = member.citation
    if citation is None:
        return _missing_line(member.id)
    source = citation.sources[0]
    return _member_line(
        citation.id,
        citation.status,
        citation.valid_from,
        member.valid_from_explicit,
        source.type,
        source.link,
        citation.claim,
    )


def _missing_line(member_id: str) -> str:
    """A dispute member no longer stored."""
    return f"  {one_line_safe(member_id)}  (missing)"


def _dispute_line(dispute_id: str, scope: str, owner: str | None) -> str:
    """The line each dispute `kb disputes` lists starts with."""
    shown = "(none eligible)" if owner is None else one_line_safe(owner)
    return f"dispute {one_line_safe(dispute_id)}  scope {one_line_safe(scope)}  owner {shown}"


def _dispute_dict(solo: Solo, dispute: Dispute) -> dict[str, Any]:
    members: list[dict[str, Any]] = []
    for member_id in dispute.item_ids:
        member = solo.store.get(member_id, solo.reader)
        if member is None:
            members.append({"id": member_id, "missing": True})
        else:  # every source, with its captured_at
            members.append(serving._citation(member).model_dump(mode="json"))
    return {"id": dispute.id, "scope": dispute.scope, "owner": dispute.owner, "members": members}


def disputes(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """List the open disputes you can read: each one's scope and owner, then each member's
    status, valid-from date, source and claim; a member no longer stored shows as missing.
    Routing runs again first for a dispute whose owner is no longer eligible. In remote mode
    the team server lists the ones you read there, with their stored owners."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        views = models(remote.get("/v1/disputes"), DisputeView)
        if as_json:
            typer.echo(json.dumps([view.model_dump(mode="json") for view in views], indent=2))
            return 0
        for view in views:
            typer.echo(_dispute_line(view.id, view.scope, view.owner))
            for member in view.members:
                typer.echo(_view_member_line(member))
        return 0

    if _with_remote(directory, remote_body):
        return

    def body(solo: Solo) -> int:
        # The context classifies nothing, so it has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        reroute_open_disputes(solo.store, context=context, actor=solo.person_id)
        found = team.readable_disputes(solo)
        if as_json:
            typer.echo(json.dumps([_dispute_dict(solo, dispute) for dispute in found], indent=2))
            return 0
        for dispute in found:
            typer.echo(_dispute_line(dispute.id, dispute.scope, dispute.owner))
            for member_id in dispute.item_ids:
                member = solo.store.get(member_id, solo.reader)
                typer.echo(
                    _missing_line(member_id) if member is None else _item_member_line(member)
                )
        return 0

    _with_solo(directory, body)


def kb_rule(
    ctx: typer.Context,
    dispute_id: str,
    keep: Annotated[
        str | None,
        typer.Option(
            "--keep", metavar="ITEM_ID", help="Keep this member's claim; every member is superseded"
        ),
    ] = None,
    replace: Annotated[
        str | None,
        typer.Option("--replace", metavar="CLAIM", help="Supersede every member with this claim"),
    ] = None,
    contexts: Annotated[
        str | None,
        typer.Option(
            "--contexts",
            metavar="CLAIM",
            help="The members hold in different contexts, as this claim says; each stays",
        ),
    ] = None,
    directory: DirOption = Path("."),
) -> None:
    """Settle a dispute you own with one outcome: --keep one member, --replace them all, or
    --contexts. The ruling is a decision item you write and approve, and a claim you give is
    stored as the deterministic redaction rules and kb.toml's privacy blocklist leave it.
    Routing runs again first for a dispute whose owner is no longer eligible. A tombstoned
    claim is refused with the reason, exit 2. In remote mode the team server rules, as you,
    the claim redacted here first."""
    given = [
        (outcome, value)
        for outcome, value in (
            (RulingOutcome.KEEP, keep),
            (RulingOutcome.REPLACE, replace),
            (RulingOutcome.CONTEXTS, contexts),
        )
        if value is not None
    ]
    if len(given) != 1:
        ctx.fail("give exactly one of --keep, --replace or --contexts")
    [(outcome, value)] = given
    keeps = outcome is RulingOutcome.KEEP

    def remote_body(solo: Solo, remote: Remote) -> int:
        # A RedactionError stops the ruling before anything is sent; a 400 (a tombstoned
        # claim, a keep outside the dispute, an empty claim) exits 2 with its reason.
        sent = value if keeps else redact_text(value, blocklist=solo.config.privacy.blocklist).text
        path = "/v1/disputes/" + segment(dispute_id) + "/rule"
        result = model(remote.post(path, {outcome.value: sent}), RulingResult)
        typer.echo(_ruled_line(result))
        return 0

    if _with_remote(directory, remote_body, not_found=dispute_id):
        return

    def body(solo: Solo) -> int:
        # Step 7 may classify the ruling against open questions, so the classify spend is
        # added to harvest-status.json.
        with _classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            # A dispute whose stored owner is no longer eligible is ruled by the owner routed
            # now.
            reroute_open_disputes(solo.store, context=context, actor=solo.person_id)
            try:
                result = rule(
                    solo.store,
                    dispute_id,
                    outcome=outcome,
                    owner=solo.person_id,
                    claim=None if keeps else value,
                    keep_id=value if keeps else None,
                    context=context,
                    blocklist=solo.config.privacy.blocklist,
                    actor=solo.person_id,
                )
            except (RulingBlocked, ValueError) as exc:
                # Exit 2, as kb add's block does. A ValueError (a keep outside the dispute,
                # an empty claim) is no HivewiseError, so _with_solo would let it escape.
                typer.echo(str(exc), err=True)
                return 2
        typer.echo(_ruled_line(result))
        return 0

    _with_solo(directory, body)


def _ruled_line(result: RulingResult) -> str:
    """The line `kb rule` prints for a ruling made."""
    return (
        f"ruled {one_line_safe(result.dispute_id)}: {result.outcome.value}, "
        f"ruling {one_line_safe(result.ruling_id)}, superseded {len(result.superseded)}"
    )


def kb_feedback(
    item_id: str,
    value: Annotated[
        Literal["helpful", "wrong"], typer.Argument(help="Whether the item helped or is wrong")
    ],
    note: Annotated[
        str | None,
        typer.Option(
            "--note", metavar="TEXT", help="Why; stored redacted, cut to 500 characters, screened"
        ),
    ] = None,
    directory: DirOption = Path("."),
) -> None:
    """Vote an item helpful or wrong as yourself; a later vote replaces this one. The vote
    moves the item's trust, and enough people's wrong votes make it contested, which asks
    its topic owner to confirm it. A note is stored as the deterministic redaction rules and
    kb.toml's privacy blocklist leave it, then screened; a flagged one shows in kb review
    list and kb status, and the vote still counts. In remote mode the vote is cast on the
    team server, as yourself, the note redacted here first."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        # A RedactionError stops the vote before anything is sent.
        blocklist = solo.config.privacy.blocklist
        redacted = None if note is None else redact_text(note, blocklist=blocklist).text
        sent = {"item_id": item_id, "value": value, "note": redacted}
        result = model(remote.post("/v1/feedback", sent), FeedbackResult)
        typer.echo(_vote_line(result.item_id, value, result.trust, result.status))
        return 0

    if _with_remote(directory, remote_body, not_found=item_id):
        return

    def body(solo: Solo) -> int:
        config = solo.config
        screen = config.models.screen
        # The rule build_server uses: a fake screen is never capped.
        limit = None if screen.provider == "fake" else config.harvest.budget_tokens.screen
        person_id = solo.person_id
        result = serving.kb_feedback(
            solo.store,
            item_id=item_id,
            principal=Principal(id=person_id, person_id=person_id, kind="human"),
            value=value,
            note=note,
            reader=solo.reader,
            screen_completer=build_completer(screen),
            screen_budget=TokenBudget("screen", limit),
            blocklist=config.privacy.blocklist,
            # Feedback classifies nothing, so the context has no spend to keep.
            context=team.ingest_context(solo, build_classifier(config)),
            actor=person_id,
        )
        typer.echo(_vote_line(result.item_id, value, result.trust, result.status))
        return 0

    _with_solo(directory, body)


def _vote_line(item_id: str, value: str, trust: float, status: Status) -> str:
    """The line `kb feedback` prints for a vote cast."""
    return f"voted {one_line_safe(item_id)}: {value}, trust {trust}, {status.value}"


def kb_confirm(item_id: str, directory: DirOption = Path(".")) -> None:
    """Confirm a contested item you are the topic owner of: it returns to active and its
    votes reset. In remote mode the team server confirms it, as you."""

    def remote_body(solo: Solo, remote: Remote) -> int:
        path = "/v1/items/" + segment(item_id) + "/confirm"
        confirmed = model(remote.post(path, {}), Citation)
        typer.echo(_confirmed_line(confirmed.id))
        return 0

    if _with_remote(directory, remote_body, not_found=item_id):
        return

    def body(solo: Solo) -> int:
        # Confirming classifies nothing, so the context has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        confirmed = confirm(
            solo.store, item_id, person_id=solo.person_id, context=context, actor=solo.person_id
        )
        typer.echo(_confirmed_line(confirmed.core.id))
        return 0

    _with_solo(directory, body)


def _confirmed_line(item_id: str) -> str:
    """The line `kb confirm` prints for an item confirmed."""
    return f"confirmed {one_line_safe(item_id)}"


def kb_retract(item_id: str, directory: DirOption = Path(".")) -> None:
    """Retract a live item: it is no longer served, and its author's copies captured before
    now cannot be added again. You may if you wrote it, are a listed expert for its topics
    who reads its scope, are the person of its person scope, or are an admin. What it
    superseded is restored, what it was linked to is re-checked, and co-contributors who
    read it are notified. An item merged into another is retracted from it, its merged
    entry's author counting as its author. In remote mode the team server retracts it, as
    you; an id it does not hold that this machine's store does (an item from before you
    joined the team) is retracted here, as without a server."""

    def body(solo: Solo) -> int:
        target_id = _merged_target(solo, item_id)
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            report = retract(
                solo.store, item_id, person_id=solo.person_id, context=context, actor=solo.person_id
            )
        lines = _withdrawal_lines(
            "retracted",
            item_id,
            merged=target_id is not None,
            merged_into=target_id,
            tombstones=report.tombstones,
            unlinked=report.unlinked,
            restored=report.restored,
            rechecked=len(report.rechecked),
            notified=len(report.notified),
            deferred=len(report.deferred),
        )
        for line in lines:
            typer.echo(line)
        return 0

    def remote_body(solo: Solo, remote: Remote) -> int:
        def on_server() -> int:
            path = "/v1/items/" + segment(item_id) + "/retract"
            _echo_summary("retracted", model(remote.post(path, {}), WithdrawalSummary))
            return 0

        return _erase_remote_or_local(solo, item_id, on_server, body, verb="retracted")

    if _with_remote(directory, remote_body, not_found=item_id):
        return
    _with_solo(directory, body)


def _withdrawal_lines(
    verb: Literal["forgot", "retracted"],
    item_id: str,
    *,
    merged: bool,
    merged_into: str | None,
    tombstones: int,
    unlinked: int,
    restored: Sequence[str],
    rechecked: int,
    notified: int,
    deferred: int,
) -> list[str]:
    """The lines `kb forget` (`verb` "forgot") and `kb retract` ("retracted") print, locally
    and in remote mode.

    An id erased from the item it was merged into prints its stones, naming that item when
    `merged_into` does (the server names it only to a reader of its scope). Otherwise the
    withdrawal's counts follow, a forget's stones first (a retraction's own stones on a row
    are not counted), then a line of deferred re-checks when there were any.
    """
    shown = one_line_safe(item_id)
    if merged:
        into = (
            "merged entry" if merged_into is None else f"merged into {one_line_safe(merged_into)}"
        )
        return [f"{verb} {shown} ({into}): {tombstones} tombstones"]
    stones = f"{tombstones} tombstones, " if verb == "forgot" else ""
    ids = [one_line_safe(each) for each in restored]
    lines = [
        f"{verb} {shown}: {stones}{unlinked} links removed, restored {ids or 'nothing'}, "
        f"rechecked {rechecked}, notified {notified}"
    ]
    if deferred:
        lines.append(f"deferred re-checks: {deferred}")
    return lines


def _echo_summary(verb: Literal["forgot", "retracted"], summary: WithdrawalSummary) -> None:
    """Print `_withdrawal_lines` for a withdrawal the team server answered."""
    lines = _withdrawal_lines(
        verb,
        summary.item_id,
        merged=summary.merged,
        merged_into=summary.merged_into,
        tombstones=summary.tombstones,
        unlinked=summary.unlinked,
        restored=summary.restored,
        rechecked=summary.rechecked,
        notified=summary.notified,
        deferred=summary.deferred,
    )
    for line in lines:
        typer.echo(line)


def _quoted(text: str) -> str:
    """A free text a report prints: one safe line, then a JSON string, so it is quoted and
    can never start a line or pass for one of the report's own."""
    return json.dumps(one_line_safe(text), ensure_ascii=False)


def _person_lines(report: ErasureReportView, person: PersonRecordsView) -> list[str]:
    """The lines of a person's erasure, before its items: their records counted."""
    restored = [one_line_safe(each) for each in person.restored]
    lines = [
        f"forgot person {one_line_safe(report.subject)}: {len(report.items)} items, "
        f"{person.tombstones} tombstones, restored {restored or 'nothing'}, "
        f"rechecked {person.rechecked}, notified {person.notified}",
        f"removed {person.keys} keys, revoked {person.tokens} tokens, deleted {person.votes} "
        f"votes and {person.notices} notices; rerouted {person.questions_rerouted} questions "
        f"and {person.disputes_rerouted} disputes",
    ]
    if person.deferred:
        lines.append(f"deferred re-checks: {person.deferred}")
    if person.sources_owned:
        names = ", ".join(_quoted(name) for name in person.sources_owned)
        lines.append(f"team sources still naming them: {names}")
    if person.reroute_deferred:
        lines.append("rerouting deferred: their open questions and disputes still name them")
    return lines


def _item_lines(view: ErasedItemView) -> list[str]:
    """One erased row, merged entry or queue row: its claim, sources and co-contributors'
    names when shown; otherwise its id and counts."""
    item_id = one_line_safe(view.item_id)
    if not view.shown:
        more = f", {view.co_contributor_count} co-contributors" if view.co_contributor_count else ""
        return [f"  {item_id} erased: not readable here{more}"]
    how = one_line_safe(view.how)
    scope = one_line_safe(view.scope or "")
    if view.how == "merged_entry":
        into = one_line_safe(view.merged_into or "")
        lines = [f"  {item_id} {how} in {scope}, merged into {into}"]
    else:
        lines = [f"  {item_id} {how} in {scope}: {_quoted(view.claim or '')}"]
    lines += [
        f"    source {one_line_safe(source.type)} {_quoted(source.link)}" for source in view.sources
    ]
    if view.co_contributors:
        lines.append("    with " + ", ".join(_quoted(name) for name in view.co_contributors))
    return lines


def _message_line(message: MessageLine) -> str:
    """One outbox message of an erasure, as `kb forget` and `kb erasure` print it."""
    line = (
        f"  message {one_line_safe(message.id)} {one_line_safe(message.kind.value)} "
        f"{one_line_safe(message.state.value)}"
    )
    if message.pending:
        line += " pending"
    if message.ref is not None:
        line += f" {_quoted(message.ref)}"
    if message.error is not None:
        line += f" ({one_line_safe(message.error)})"
    return line


def _report_lines(report: ErasureReportView) -> list[str]:
    """The lines `kb forget` prints for an erasure report, locally and in remote mode.

    Every text in it is one safe line (`one_line_safe`), ids included, whatever the server
    sent; each free text (a claim, a source link, a co-contributor's or team source's name,
    a message's ref) is then written as a JSON string, so it is quoted and can never start
    a line. In order: the summary (an item's `_withdrawal_lines`, or a person's records),
    the --everyone line, each item, each message, the sources Hivewise does not own, and
    each surface's state.
    """
    lines: list[str] = []
    if report.summary is not None:
        summary = report.summary
        lines += _withdrawal_lines(
            "forgot",
            summary.item_id,
            merged=summary.merged,
            merged_into=summary.merged_into,
            tombstones=summary.tombstones,
            unlinked=summary.unlinked,
            restored=summary.restored,
            rechecked=summary.rechecked,
            notified=summary.notified,
            deferred=summary.deferred,
        )
    if report.person is not None:
        lines += _person_lines(report, report.person)
    if report.command == "forget_everyone":
        lines.append("this claim is blocked for every author in its scope")
    for view in report.items:
        lines += _item_lines(view)
    lines += [_message_line(message) for message in report.messages]
    if report.not_owned or report.not_owned_hidden:
        lines.append("not owned by Hivewise, still holding this text:")
        lines += [f"  {_quoted(link)}" for link in report.not_owned]
        if report.not_owned_hidden:
            lines.append(f"  and {report.not_owned_hidden} more in scopes not readable here")
    lines += [
        f"{one_line_safe(surface)}: {one_line_safe(state)}"
        for surface, state in report.surfaces.items()
    ]
    return lines


def _echo_report(report: ErasureReportView, *, as_json: bool) -> None:
    """Print an erasure report: its JSON alone with `as_json`, else `_report_lines`."""
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
        return
    for line in _report_lines(report):
        typer.echo(line)
