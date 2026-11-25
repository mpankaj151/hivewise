"""Hivewise store adapter for git repositories."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from hivewise_core.config import Config, build_embedder
from hivewise_core.errors import ConfigError

if TYPE_CHECKING:
    from hivewise_git.store import GitStore

__all__ = ["open_git_store"]


def _posix() -> bool:
    """Whether this system is POSIX: the git store's lock is `fcntl.flock` (decision 11). A
    seam, so a test refuses the store without patching `os.name`."""
    return os.name == "posix"


def open_git_store(config: Config, directory: Path) -> GitStore:
    """The git store at `[store] path` in `directory`, embedding with `[models.embed]`.

    ConfigError, with a fixed line: on a system that is not POSIX, checked before the store's
    module (which needs `fcntl`) is imported; and when the path exists and is not a directory.
    Each open makes its own `Git`, since a `Git` serves one open store (ruling T8-3).
    """
    if not _posix():
        raise ConfigError("the git store needs a POSIX system")
    path = directory / config.store.path
    # os.path's tests take every OSError as "no": a path that cannot be looked at is left
    # to the store's open, whose refusal is a fixed phrase too.
    if os.path.exists(path) and not os.path.isdir(path):
        raise ConfigError(f"{path}: [store] path is not a directory")
    from hivewise_git.store import GitStore

    return GitStore(path, build_embedder(config.models.embed))
