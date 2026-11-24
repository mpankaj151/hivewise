"""`kb import PATH --restore`: an operator archive restored into the local store, which holds
nothing yet (user decisions U-1 and U-2).

The KB secret comes only from the variable `[store] secret_env` names, never an argument or a
file the command opens, and is never printed. The restore opens no Solo: on an empty team
store `open_solo` needs a person the store does not hold yet. Only counts are printed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from hivewise_core.config import load_config
from hivewise_core.errors import HivewiseError
from hivewise_core.portable.archive import RestoreReport, restore_store
from hivewise_core.sanitize import one_line_safe
from hivewise_harvester.cli._common import DirOption, JsonOption
from hivewise_harvester.solo import open_store

_RESTARTS = "you may start kb server, kb worker and kb serve on this store again"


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
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Restore the operator archive at PATH into this install's store, as exported, under
    the KB secret in the variable kb.toml's store secret_env names (HIVEWISE_KB_SECRET by
    default).

    Stop every kb server, kb worker and kb serve on the target before kb import --restore.
    The target must hold nothing yet: a fresh kb init, or an empty team schema."""
    if not restore:
        _usage("kb import needs --restore")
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
        store = open_store(config, directory)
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
