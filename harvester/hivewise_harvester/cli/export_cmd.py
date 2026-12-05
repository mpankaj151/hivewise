"""`kb export`: the operator archive of the whole local store (user decision U-1), or, with
`--plain`, the plain-file export of what the `[solo]` person reads (spec D10).

The archive holds every scope's text and every person's record, MACed under the KB secret,
never the secret itself. With `--secret-out` the secret alone goes to a separate file only
its owner reads, created new, for the operator to hand to the target's `kb import --restore`
as the variable `[store] secret_env` names. Only counts and paths are printed, each path one
safe line: never a claim, a name, a source link or the secret.

The plain-file export holds servable items only, under `solo.reader`, regenerated in place.
Every agent able to read it reads every scope it holds (ruling M5b-R4-1b), so `--scope` must
name only scopes every such agent may read.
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
from hivewise_core.portable.fallback import FallbackReport, write_fallback
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Scope
from hivewise_harvester import team
from hivewise_harvester.cli._common import DirOption, JsonOption, _with_solo
from hivewise_harvester.solo import Solo, store_blocked

_SENSITIVE = (
    "this archive holds every scope's text and every person's record: keep it as you keep the store"
)
_SECRET_EXISTS = "--secret-out exists; kb export never overwrites a file"
_SECRET_INSIDE = "--secret-out lies inside --out; the KB secret never enters the archive"
_PLAIN_SECRET = "--plain writes no KB secret; leave out --secret-out"
# A blocked git store re-creates no `[solo]` person (ruling M5b2b-R8-1), so one erased there
# cannot export: the export stops before it writes anything, a refusal row included.
BLOCKED_EXPORT = (
    "kb export: this read-only clone holds no admin [solo] person to export as; run kb store "
    "reclone --discard-unpushed, then make the forget again"
)
_PLAIN_READERS = (
    "every agent that can read this export reads every scope it holds: "
    "export only scopes every such agent may read"
)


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


def _discard(fd: int | None, path: Path, reserved: os.stat_result | None) -> None:
    """Remove the file `_reserve` created and close `fd` (when given), best-effort.

    `reserved` is `os.fstat` of that file, taken right after `_reserve`. `path` is removed
    only while it is still that file (the same device and inode), never a file swapped in at
    it since; with no `reserved`, nothing is removed. The check runs before `fd` is closed,
    so the reserved inode cannot be freed and its number reused in between."""
    with contextlib.suppress(OSError):
        if reserved is not None:
            now = os.lstat(path)
            if (now.st_dev, now.st_ino) == (reserved.st_dev, reserved.st_ino):
                os.unlink(path)
    if fd is not None:
        with contextlib.suppress(OSError):
            os.close(fd)


def _write_secret(fd: int, secret: str) -> None:
    """The secret and a newline, into the reserved file; `fd` is closed."""
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(secret + "\n")


def export_command(
    out: Annotated[
        Path,
        typer.Option(
            "--out",
            help="The new directory to write the archive to; with --plain, the export's directory",
        ),
    ],
    plain: Annotated[
        bool,
        typer.Option(
            "--plain",
            help="Write the plain-file export of what you read, for agents without the server",
        ),
    ] = False,
    scope: Annotated[
        list[str] | None,
        typer.Option(
            "--scope",
            help="With --plain, a scope to export (repeatable); every scope you read by default",
        ),
    ] = None,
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
    secret: --secret-out writes that alone, to a separate file the target needs.

    With --plain, write the plain-file export instead: the servable items you read, in the
    scopes --scope names (every scope you read by default), one file each, for agents that
    cannot call the server. Running it again replaces the export, or leaves it as it is when
    nothing changed. Every agent able to read it reads every scope it holds, so export only
    scopes every such agent may read."""
    if _no_parent(out):
        _usage("--out's parent directory does not exist")
    if plain:
        if secret_out is not None:
            _usage(_PLAIN_SECRET)
        scopes = None if scope is None else [_scope(text) for text in scope]
        _export_plain(out, scopes, as_json=as_json, directory=directory)
        return
    if scope is not None:
        _usage("--scope needs --plain")
    if secret_out is not None:
        if os.path.lexists(secret_out):
            _usage(_SECRET_EXISTS)
        if _inside(secret_out, out):
            _usage(_SECRET_INSIDE)
        if _no_parent(secret_out):
            _usage("--secret-out's parent directory does not exist")

    def body(solo: Solo) -> int:
        graph = team.graph_for(solo)
        if store_blocked(solo.store) and not graph.is_admin(solo.person_id):
            # Before the secret file is reserved and before export_store, which would try a
            # refused_export row the blocked store refuses: nothing is written.
            typer.echo(BLOCKED_EXPORT, err=True)
            return 1
        # The secret file is reserved before the archive is written, so a --secret-out that
        # cannot be created leaves no archive behind, and a failed export leaves no file.
        fd: int | None = None
        reserved: os.stat_result | None = None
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
            # Which file was reserved, so a failure removes that file and no other.
            with contextlib.suppress(OSError):
                reserved = os.fstat(fd)
        try:
            report = export_store(
                solo.store, out, runner=solo.person_id, graph=graph, now=datetime.now(UTC)
            )
        except BaseException as exc:
            if fd is not None and secret_out is not None:
                _discard(fd, secret_out, reserved)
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
                _discard(None, secret_out, reserved)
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


def _scope(text: str) -> str:
    """`text` as a scope, or a usage error naming no input."""
    try:
        return str(Scope.parse(text))
    except ValueError:
        _usage("--scope is not a scope")


def _export_plain(out: Path, scopes: list[str] | None, *, as_json: bool, directory: Path) -> None:
    """The plain-file export of what the `[solo]` person reads, at `out`."""

    def body(solo: Solo) -> int:
        try:
            report = write_fallback(
                solo.store, out, reader=solo.reader, scopes=scopes, now=datetime.now(UTC)
            )
        except OSError as exc:  # the directory went, or cannot be written
            typer.echo(f"kb export: the export was not written ({type(exc).__name__})", err=True)
            return 1
        _plain_report(report, out, as_json=as_json)
        typer.echo(_PLAIN_READERS, err=True)
        return 0

    _with_solo(directory, body, unjoined_ok=True)


def _plain_report(report: FallbackReport, out: Path, *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps({"path": str(out), **report.model_dump(mode="json")}))
        return
    if not report.changed:
        typer.echo(f"unchanged: {one_line_safe(str(out))}")
        return
    typer.echo(
        f"wrote {sum(report.scopes.values())} items of {len(report.scopes)} scopes to "
        f"{one_line_safe(str(out))}"
    )


def _report(report: ExportReport, *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json")))
        return
    typer.echo(
        f"exported {report.items} items and {report.records} records to "
        f"{one_line_safe(report.path)}"
    )
