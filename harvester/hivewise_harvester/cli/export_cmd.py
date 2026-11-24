"""`kb export`: the operator archive of the whole local store (user decision U-1).

The archive holds every scope's text and every person's record, MACed under the KB secret,
never the secret itself. With `--secret-out` the secret alone goes to a separate file only
its owner reads, created new, for the operator to hand to the target's `kb import --restore`
as the variable `[store] secret_env` names. Only counts and paths are printed, each path one
safe line: never a claim, a name, a source link or the secret.
"""

from __future__ import annotations

import contextlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from hivewise_core.portable.archive import ExportReport, export_store
from hivewise_core.sanitize import one_line_safe
from hivewise_harvester import team
from hivewise_harvester.cli._common import DirOption, JsonOption, _with_solo
from hivewise_harvester.solo import Solo

_SENSITIVE = (
    "this archive holds every scope's text and every person's record: keep it as you keep the store"
)
_SECRET_EXISTS = "--secret-out exists; kb export never overwrites a file"
_SECRET_INSIDE = "--secret-out lies inside --out; the KB secret never enters the archive"


def _usage(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(2)


def _inside(path: Path, root: Path) -> bool:
    """Whether `path` is `root` or lies under it, each resolved as far as it exists."""
    resolved, top = path.resolve(), root.resolve()
    return resolved == top or top in resolved.parents


def _no_parent(path: Path) -> bool:
    return not path.absolute().parent.is_dir()


def _reserve(path: Path) -> int:
    """A new, empty file at `path` only its owner reads (0600, O_EXCL), opened to write."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def _discard(fd: int | None, path: Path) -> None:
    """Close (when `fd` is given) and remove the file `_reserve` created, best-effort."""
    if fd is not None:
        with contextlib.suppress(OSError):
            os.close(fd)
    with contextlib.suppress(OSError):
        os.unlink(path)


def _write_secret(fd: int, secret: str) -> None:
    """The secret and a newline, into the reserved file; `fd` is closed."""
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(secret + "\n")


def export_command(
    out: Annotated[Path, typer.Option("--out", help="The new directory to write the archive to")],
    secret_out: Annotated[
        Path | None,
        typer.Option(
            "--secret-out",
            help="A new file, outside --out, to write the KB secret to, readable by you alone",
        ),
    ] = None,
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Write the whole local store to a new operator archive at --out, for kb import
    --restore. Only an admin exports. The archive holds every scope's text, never the KB
    secret: --secret-out writes that alone, to a separate file the target needs."""
    if _no_parent(out):
        _usage("--out's parent directory does not exist")
    if secret_out is not None:
        if os.path.lexists(secret_out):
            _usage(_SECRET_EXISTS)
        if _inside(secret_out, out):
            _usage(_SECRET_INSIDE)
        if _no_parent(secret_out):
            _usage("--secret-out's parent directory does not exist")

    def body(solo: Solo) -> int:
        graph = team.graph_for(solo)
        # The secret file is reserved before the archive is written, so a --secret-out that
        # cannot be created leaves no archive behind, and a failed export leaves no file.
        fd: int | None = None
        if secret_out is not None:
            try:
                fd = _reserve(secret_out)
            except OSError as exc:
                typer.echo(
                    f"kb export: the KB secret file was not created ({type(exc).__name__}); "
                    "nothing was written",
                    err=True,
                )
                return 1
        try:
            report = export_store(
                solo.store, out, runner=solo.person_id, graph=graph, now=datetime.now(UTC)
            )
        except BaseException as exc:
            if fd is not None and secret_out is not None:
                _discard(fd, secret_out)
            if isinstance(exc, OSError):  # the directory went, or cannot be written
                typer.echo(
                    f"kb export: the archive was not written ({type(exc).__name__})", err=True
                )
                return 1
            raise
        if fd is not None and secret_out is not None:
            try:
                _write_secret(fd, solo.store.get_meta().secret)
            except OSError as exc:
                _discard(None, secret_out)
                typer.echo(
                    f"kb export: the KB secret was not written ({type(exc).__name__}); "
                    f"delete the archive at {one_line_safe(report.path)}",
                    err=True,
                )
                return 1
        _report(report, as_json=as_json)
        typer.echo(_SENSITIVE, err=True)
        if secret_out is not None:
            typer.echo(
                f"the KB secret is in {one_line_safe(str(secret_out))}, readable by you alone: "
                f"give it to the target as {one_line_safe(solo.config.store.secret_env)}, "
                "then delete it",
                err=True,
            )
        return 0

    _with_solo(directory, body)


def _report(report: ExportReport, *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json")))
        return
    typer.echo(
        f"exported {report.items} items and {report.records} records to "
        f"{one_line_safe(report.path)}"
    )
