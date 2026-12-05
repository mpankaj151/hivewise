"""`kb store sync`, `kb store reclone` and `kb store join`: a git store's remote, run by hand,
and the `git remote:` line `kb status` and `kb store sync` print.

The commands need `[store] adapter = "git"` and a `[store] remote`. The `git` extra stays
optional: `hivewise_git` is imported inside each call. The line names one fixed word for each
state, never a path, a secret or a check. All three run on a clone the `[solo]` person has
not joined (`team.unjoined`); only `kb store join` writes there, the `[solo]` person.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from hivewise_core.sanitize import one_line_safe
from hivewise_harvester import team
from hivewise_harvester.cli._common import DirOption, _with_solo
from hivewise_harvester.solo import Solo, store_blocked

if TYPE_CHECKING:
    from hivewise_git.store import GitStore

NEEDS_A_REMOTE = 'kb store needs [store] adapter = "git" and a [store] remote'
RECLONED = "re-cloned from the git remote"
DISCARDED = "unpushed local changes were discarded; make them again, a forget among them"
JOINED = "joined the shared store as {person_id}"
ALREADY_JOINED = "already a person of this store"
_SEED_HINT = "; if [store] remote is a new, empty directory, run kb store sync --seed"
_SECRET = (
    "git remote: secret; the remote's KB secret is not this clone's: if [store] remote names "
    "another store's remote, point it back at this store's; if a restore on another clone "
    "replaced the secret, kb export --out ARCHIVE, clone again into a new directory with the "
    "new secret, then kb import ARCHIVE there"
)

store_app = typer.Typer(help="The git store's remote.", no_args_is_help=True)


def _git_store(solo: Solo) -> GitStore | None:
    """The install's store when it is a git store with a remote; else None."""
    try:
        from hivewise_git.store import GitStore
    except ImportError:
        return None
    store = solo.store
    if isinstance(store, GitStore) and store.sync_state() is not None:
        return store
    return None


def remote_report(solo: Solo) -> tuple[str, dict[str, Any]] | None:
    """The `git remote:` line and its `--json` value, for a git store with a remote; None for
    any other store. The line is the first that applies: blocked (diverged or stale, and the
    way out); the remote's check not this clone's secret's; unpushed, with the seed hint when
    the remote cannot be reached and the store has never landed a push or a pull (ruling
    M5b2b-R13-2); the last sync's word when it is not "ok"; else synced. Only `blocked` names
    `kb store reclone`: no remote error does (Review Focus 1)."""
    store = _git_store(solo)
    if store is None:
        return None
    from hivewise_git.sync import read_sync

    state = store.sync_state()
    assert state is not None
    hint = False
    if state.blocked is not None:
        line = f"git remote: diverged ({state.blocked}); run kb store reclone"
    elif state.last == "secret":
        line = _SECRET
    elif state.unpushed:
        line = f"git remote: unpushed ({state.last})"
        if state.last == "unreachable":
            hint = read_sync(solo.directory / solo.config.store.path).base is None
            if hint:
                line += _SEED_HINT
    elif state.last != "ok":
        line = f"git remote: {state.last}"
    else:
        line = "git remote: synced"
    value = {
        "unpushed": state.unpushed,
        "blocked": state.blocked,
        "last": state.last,
        "seed_hint": hint,
    }
    return line, value


@store_app.command(name="sync")
def sync_command(
    seed: Annotated[
        bool,
        typer.Option(
            "--seed",
            help="Seed [store] remote when it is a new, empty directory (a rebuilt remote)",
        ),
    ] = False,
    directory: DirOption = Path("."),
) -> None:
    """Synchronise the git store with its remote now, and print where it stands. Exits 1
    when the store is blocked or the sync did not reach the remote."""

    def body(solo: Solo) -> int:
        store = _git_store(solo)
        if store is None:
            typer.echo(NEEDS_A_REMOTE, err=True)
            return 1
        state = store.sync(seed=seed)
        report = remote_report(solo)
        assert state is not None and report is not None
        typer.echo(report[0])
        return 1 if state.blocked is not None or state.last != "ok" else 0

    _with_solo(directory, body, unjoined_ok=True)


@store_app.command(name="reclone")
def reclone_command(
    discard_unpushed: Annotated[
        bool,
        typer.Option(
            "--discard-unpushed",
            help="Drop the local changes the remote lacks (kb export them first)",
        ),
    ] = False,
    directory: DirOption = Path("."),
) -> None:
    """Make the git store the remote's again, in place: the way out of a blocked store, and
    how a store adopts a rebuilt remote. Local changes the remote lacks are refused unless
    --discard-unpushed drops them."""

    def body(solo: Solo) -> int:
        store = _git_store(solo)
        if store is None:
            typer.echo(NEEDS_A_REMOTE, err=True)
            return 1
        before = store.sync_state()
        assert before is not None
        store.reclone(discard_unpushed=discard_unpushed)
        typer.echo(RECLONED)
        if discard_unpushed and before.unpushed:
            typer.echo(DISCARDED)
        return 0

    _with_solo(directory, body, unjoined_ok=True)


@store_app.command(name="join")
def join_command(directory: DirOption = Path(".")) -> None:
    """Join a shared git store as the \\[solo] person: create their person record there, as an
    admin, which every clone then holds. A clone of a store that already holds people
    creates no person until this runs (or until kb.toml's \\[solo] is copied from a machine
    whose person the store holds). Exits 1 on a blocked store, writing nothing."""

    def body(solo: Solo) -> int:
        if _git_store(solo) is None:
            typer.echo(NEEDS_A_REMOTE, err=True)
            return 1
        if store_blocked(solo.store):  # nothing is written (ruling M5b2b-R8-1)
            report = remote_report(solo)
            assert report is not None
            typer.echo(report[0], err=True)
            return 1
        if solo.store.get_person(solo.person_id) is not None:
            typer.echo(ALREADY_JOINED)
            return 0
        person = team.ensure_person(solo, join=True)
        typer.echo(JOINED.format(person_id=one_line_safe(person.person_id)))
        return 0

    _with_solo(directory, body, unjoined_ok=True)
