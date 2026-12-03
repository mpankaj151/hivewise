"""Hivewise store adapter for git repositories."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from hivewise_core.config import Config, build_embedder
from hivewise_core.errors import ConfigError, StoreError
from hivewise_core.sanitize import one_line_safe

if TYPE_CHECKING:
    from hivewise_git.store import GitStore

__all__ = ["open_git_store", "remote_of"]


def _posix() -> bool:
    """Whether this system is POSIX: the git store's lock is `fcntl.flock` (decision 11). A
    seam, so a test refuses the store without patching `os.name`."""
    return os.name == "posix"


def remote_of(config: Config, directory: Path) -> Path | None:
    """`[store] remote` as a path: as written when absolute, else against `directory`, the
    kb directory (Task 2); None with no remote. Never resolved, so a link stays a link."""
    remote = config.store.remote
    if remote is None:
        return None
    path = Path(remote)
    return path if path.is_absolute() else directory / path


def _unbound(root: Path) -> bool:
    """Whether the store at `root` had bound no remote: no `local/sync.json` naming one and no
    `local/secret` (Task 9 rule 7). A sync file that cannot be read counts as bound."""
    from hivewise_git.repos import SECRET
    from hivewise_git.sync import read_sync

    try:
        bound = read_sync(root).remote is not None
    except StoreError:
        bound = True
    return not bound and not os.path.lexists(root / SECRET)


def _holds_no_store(remote: Path) -> bool:
    """Whether the remote directory holds neither an `id` file nor a `root` entry: one the
    seed hint may name as a new, empty directory (M-1). Asked after the open failed, so a
    remote that holds a store but was locked or damaged at the open never gets the hint. A
    path that cannot be looked at counts as holding nothing (`os.path.lexists`), so a
    directory that is not there still gets it."""
    from hivewise_git.remote import ID, ROOT

    return not os.path.lexists(remote / ID) and not os.path.lexists(remote / ROOT)


def open_git_store(config: Config, directory: Path, *, clone: bool = True) -> GitStore:
    """The git store at `[store] path` in `directory`, embedding with `[models.embed]`, with
    its remote (`remote_of`) when `[store] remote` is set.

    ConfigError, with a fixed line: on a system that is not POSIX, checked before the store's
    module (which needs `fcntl`) is imported; and when the path exists and is not a directory.
    Each open makes its own `Git`, since a `Git` serves one open store (ruling T8-3).

    With a remote and `clone`, the KB secret a clone needs is read from the variable `[store]
    secret_env` names, stripped (an empty or blank value is not set); `GitStore` uses it only
    when it must clone. `clone=False` (`kb import --restore`, ruling PF-2) passes none, so an
    empty remote seeds. An open that needs the secret, or that refused an empty remote because
    the variable was set, raises ConfigError naming the variable and the next step, never a
    value: the seed hint goes only to a store that had bound no remote, and only when, after
    the failure, the remote directory holds neither an `id` nor a `root` (`_holds_no_store`).
    """
    if not _posix():
        raise ConfigError("the git store needs a POSIX system")
    path = directory / config.store.path
    # os.path's tests take every OSError as "no": a path that cannot be looked at is left
    # to the store's open, whose refusal is a fixed phrase too.
    if os.path.exists(path) and not os.path.isdir(path):
        raise ConfigError(f"{path}: [store] path is not a directory")
    from hivewise_git.remote import REMOTE_UNREACHABLE
    from hivewise_git.store import SECRET_NEEDED, GitStore

    remote = remote_of(config, directory)
    variable = one_line_safe(config.store.secret_env)
    clone_secret: str | None = None
    if remote is not None and clone:
        clone_secret = (os.environ.get(config.store.secret_env) or "").strip() or None
    unbound = clone_secret is not None and _unbound(Path(os.path.abspath(path)))
    try:
        return GitStore(
            path, build_embedder(config.models.embed), remote=remote, clone_secret=clone_secret
        )
    except StoreError as error:
        phrase = str(error)
        if phrase == SECRET_NEEDED and clone:
            raise ConfigError(
                f"{SECRET_NEEDED}; set {variable} and run kb status in this directory"
            ) from None
        # The remote is looked at only now, after the failure (M-1).
        if phrase == REMOTE_UNREACHABLE and unbound and remote and _holds_no_store(remote):
            raise ConfigError(
                f"{REMOTE_UNREACHABLE}; to seed a new remote, unset {variable} and run kb "
                "status in this directory"
            ) from None
        raise
