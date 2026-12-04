"""`kb import`: an archive's live claims queued for your review, or, with `--restore`, an
operator archive restored into the local store, which holds nothing yet (user decisions U-1
and U-2).

`kb import --pre-team` takes no path: a member's pre-team local items go back to their review
queue, to be approved, signed and pushed (`preteam.requeue_pre_team`). `--restore`, `--scope`
and `--pre-team` do not combine.

`kb import PATH` reads any archive as untrusted text (`portable.claims.import_claims`): its live
knowledge claims become your unapproved, redacted and screened candidates in `--scope` or
`[solo] scope`, for `kb review`. For `--restore` the KB secret comes only from the variable
`[store] secret_env` names, never an argument or a file the command opens, and is never
printed; the restore opens no Solo, since on an empty team store `open_solo` needs a person
the store does not hold yet. Only counts are printed, never a claim.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from hivewise_core.config import build_roles, load_config
from hivewise_core.errors import HivewiseError
from hivewise_core.portable.archive import RestoreReport, restore_store
from hivewise_core.portable.claims import ClaimImport, import_claims
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Scope
from hivewise_harvester.cli._common import DirOption, JsonOption, _with_solo
from hivewise_harvester.preteam import PreTeam, requeue_pre_team
from hivewise_harvester.solo import Solo, open_store

_RESTARTS = "you may start kb server, kb worker and kb serve on this store again"
_DO_NOT_COMBINE = "kb import: --restore, --scope and --pre-team do not combine"


def _usage(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(2)


def _fail(exc: HivewiseError) -> NoReturn:
    typer.echo(str(exc), err=True)
    raise typer.Exit(1) from exc


def import_command(
    path: Annotated[
        Path | None, typer.Argument(help="The archive kb export wrote", show_default=False)
    ] = None,
    restore: Annotated[
        bool,
        typer.Option(
            "--restore", help="Restore an operator archive into this store, which holds nothing"
        ),
    ] = False,
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help="The scope to queue the claims in, one you read; kb.toml's solo scope by default",
            show_default=False,
        ),
    ] = None,
    pre_team: Annotated[
        bool,
        typer.Option(
            "--pre-team",
            help="Put your pre-team local items back into review, to be signed and pushed",
        ),
    ] = False,
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Queue the live claims of the archive at PATH, which anyone's kb export may have
    written, for your review (kb review): each becomes your unapproved candidate in --scope,
    redacted and screened, with nothing else of the archive kept. A claim forgotten here, or
    already held, is not queued.

    With --restore, restore the operator archive at PATH into this install's store, as
    exported, under the KB secret in the variable kb.toml's store secret_env names
    (HIVEWISE_KB_SECRET by default). Stop every kb server, kb worker and kb serve on the
    target first. The target must hold nothing yet: a fresh kb init, or an empty team schema.

    With --pre-team and no PATH, in team mode on this install's own store, put each live
    item you wrote before joining the team back into your review queue, under your \\[solo]
    person and unapproved, so your approval signs it and kb push carries it. Rulings and
    items of other source types stay on this machine."""
    if sum((restore, scope is not None, pre_team)) > 1:
        _usage(_DO_NOT_COMBINE)
    if pre_team:
        if path is not None:
            _usage("kb import --pre-team takes no path")
        _pre_team(as_json=as_json, directory=directory)
        return
    if restore:
        _restore(path, as_json=as_json, directory=directory)
        return
    if path is None:
        _usage("kb import takes a path, or --pre-team")
    target: Scope | None = None
    if scope is not None:
        try:
            target = Scope.parse(scope)
        except ValueError:
            _usage("--scope is not a scope")
    archive = path

    def body(solo: Solo) -> int:
        roles = build_roles(solo.config)
        report = import_claims(
            solo.store,
            archive,
            scope=target or solo.scope,
            author=solo.author,
            reader=solo.reader,
            screen_completer=roles.screen,
            screen_budget=roles.budgets["screen"],
            blocklist=solo.config.privacy.blocklist,
            now=datetime.now(UTC),
        )
        _claims_report(report, as_json=as_json)
        return 0

    _with_solo(directory, body)


def _pre_team(*, as_json: bool, directory: Path) -> None:
    def body(solo: Solo) -> int:
        _pre_team_report(requeue_pre_team(solo), as_json=as_json)
        return 0

    _with_solo(directory, body)


def _pre_team_report(report: PreTeam, *, as_json: bool) -> None:
    """Counts and ids only: no claim."""
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json")))
        return
    typer.echo(
        f"requeued {len(report.requeued)} local items for review; "
        f"{report.kept} stay on this machine"
    )
    if report.requeued:
        typer.echo("run kb review")


def _claims_report(report: ClaimImport, *, as_json: bool) -> None:
    """Counts and ids only: no claim, name or link of the archive."""
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json")))
        return
    typer.echo(
        f"queued {len(report.queued)} for review ({report.flagged} flagged); "
        f"{report.present} already present, {report.blocked} blocked, "
        f"{report.skipped} not importable, {report.refused} refused"
    )
    if report.stopped is not None:
        typer.echo(f"stopped: {report.stopped}; run kb import again")
    if report.queued:
        typer.echo("run kb review")


def _restore(path: Path | None, *, as_json: bool, directory: Path) -> None:
    if path is None:
        _usage("kb import --restore takes a path")
    try:
        config = load_config(directory)
    except HivewiseError as exc:
        _fail(exc)
    secret_env = one_line_safe(config.store.secret_env)
    secret = (os.environ.get(config.store.secret_env) or "").strip()
    if not secret:
        typer.echo(f"{secret_env} is not set", err=True)
        raise typer.Exit(1)
    actor = config.solo.person_id or config.solo.harvester_id
    try:
        # Ruling PF-2: never the clone's secret, so an empty remote seeds the target.
        store = open_store(config, directory, clone=False)
    except HivewiseError as exc:
        _fail(exc)
    try:
        report = restore_store(store, path, secret=secret, actor=actor)
    except HivewiseError as exc:
        _fail(exc)
    finally:
        store.close()
    _report(report, as_json=as_json)
    typer.echo(f"unset {secret_env} and delete the secret file", err=True)
    typer.echo(_RESTARTS, err=True)


def _report(report: RestoreReport, *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json")))
        return
    typer.echo(f"restored {report.items} items and {report.records} records")
    if report.stone_matches:
        typer.echo(
            f"{report.stone_matches} restored items match a restored tombstone; "
            "the source store held them too"
        )
