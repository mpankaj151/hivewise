"""The kb team commands: key list and revoke, disputes, rule, feedback, confirm and retract."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from hivewise_core import serving
from hivewise_core.config import build_classifier, build_completer, load_config
from hivewise_core.disputes import RulingOutcome, RulingResult, reroute_open_disputes, rule
from hivewise_core.errors import HivewiseError, RulingBlocked
from hivewise_core.feedback import FeedbackResult, confirm
from hivewise_core.models import TokenBudget
from hivewise_core.privacy.redact import redact_text
from hivewise_core.records import Dispute, KeyRecord, Principal
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Item, Status
from hivewise_core.serving import Citation
from hivewise_core.wire import DisputeMember, DisputeView
from hivewise_core.withdrawal import compromise_key, retract
from hivewise_harvester import team
from hivewise_harvester.cli._common import (
    DirOption,
    JsonOption,
    _merged_target,
    _with_remote,
    _with_solo,
    _withdrawal_classifier,
)
from hivewise_harvester.keys import ensure_device_key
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


@key_app.command(name="list")
def key_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """List your keys: id, device label, enrolled, revoked and compromised-since. This
    device's key is created and enrolled first when it needs one."""

    def body(solo: Solo) -> int:
        ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
        person = team.ensure_person(solo)
        keys = solo.store.list_keys(person.person_id)
        if as_json:
            typer.echo(json.dumps([_key_dict(key) for key in keys], indent=2))
            return 0
        for key in keys:
            typer.echo(
                f"{key.key_id}  {one_line_safe(key.device_label)}  "
                f"enrolled {key.enrolled_at.isoformat()}  "
                f"revoked {_when(key.revoked_at) or '-'}  "
                f"compromised-since {_when(key.compromised_since) or '-'}"
            )
        return 0

    _with_solo(directory, body)


def _revoke_on_the_server(server_url: str, key_id: str) -> str:
    """Why kb key revoke refuses on a member machine in team mode, and the two ways to revoke
    the key where it is live: the server (the remote kb key revoke is M3b-2)."""
    url, key = server_url.rstrip("/"), one_line_safe(key_id)
    return (
        f"kb key revoke does not reach {url} from this machine: sign in and call POST "
        f"{url}/v1/keys/{key}/revoke (with compromised_since when the device was "
        f"compromised), or ask an admin to run kb key revoke {key} [--compromised-since TIME] "
        'on the team store ([store] adapter = "postgres"); then run kb enrol'
    )


def _compromise_time(text: str) -> datetime | None:
    """The time `text` gives in ISO 8601 with a UTC offset; None for any other text, since a
    key-compromise time is never given an assumed zone."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return None if moment.utcoffset() is None else moment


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
    machine in team mode ([team] server_url set, the store not Postgres) it refuses and
    changes nothing; revoke the key on the server instead."""
    since: datetime | None = None
    if compromised_since is not None:
        since = _compromise_time(compromised_since)
        if since is None:  # refused before the store is opened, so nothing is written
            typer.echo(_NEEDS_OFFSET, err=True)
            raise typer.Exit(2)
    try:
        config = load_config(directory)
    except HivewiseError as exc:  # as _with_solo reports it
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    server_url = config.team.server_url
    if server_url is not None and config.store.adapter != "postgres":
        # A local revoke would report success while the key stays live on the server, and the
        # next kb add would mint and enrol a fresh key beside it. No store is opened.
        typer.echo(_revoke_on_the_server(server_url, key_id), err=True)
        raise typer.Exit(1)

    def body(solo: Solo) -> int:
        cleaned = None
        if reason is not None:
            redacted = redact_text(reason, blocklist=solo.config.privacy.blocklist).text
            cleaned = one_line_safe(redacted) or None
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
        typer.echo(
            f"revoked {key_id}; held {len(report.held)} items, "
            f"removed {len(report.unmerged)} merged entries"
        )
        if report.deferred:
            typer.echo(f"deferred re-checks: {len(report.deferred)}")
        return 0

    _with_solo(directory, body)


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
        # A ruling classifies nothing, so the context has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        # A dispute whose stored owner is no longer eligible is ruled by the owner routed now.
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
            # Exit 2, as kb add's block does. A ValueError (a keep outside the dispute, an
            # empty claim) is no HivewiseError, so _with_solo would let it escape.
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
    entry's author counting as its author."""

    def body(solo: Solo) -> int:
        target_id = _merged_target(solo, item_id)
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            report = retract(
                solo.store, item_id, person_id=solo.person_id, context=context, actor=solo.person_id
            )
        if target_id is not None:
            typer.echo(
                f"retracted {item_id} (merged into {target_id}): {report.tombstones} tombstones"
            )
            return 0
        typer.echo(
            f"retracted {item_id}: {report.unlinked} links removed, "
            f"restored {report.restored or 'nothing'}, rechecked {len(report.rechecked)}, "
            f"notified {len(report.notified)}"
        )
        if report.deferred:
            typer.echo(f"deferred re-checks: {len(report.deferred)}")
        return 0

    _with_solo(directory, body)
