"""Where a clone stands against its remote, and its pull and push.

`local/sync.json` (`repos.SYNC`) records the store's binding (`remote`, the identity of the
remote it is bound to, ruling M5b2b-R13-1), the root commit it and that remote last both held
(`base`), the remote's check at that time, a blocked outcome and the last sync's word; and,
while the store's own seed has bound an identity it drew and has not yet landed, that identity
(`seeded`), so that a seed cut short is the only binding a later seed reuses.
`read_sync` reads it strictly, and `write_sync` is the journal's own writer
(`repos.write_sync_record`), the one writer of the file.

`Sync.standing()` decides the binding rule's rows before anything settles, fetches or writes
in the remote; only when the store is bound to the directory's identity does it settle the
remote and compare the local root's `main` (L), the remote root's (R) and `base`. `pull` lands
R through the batch journal, its sync record riding in that journal (ruling M5b2b-R15-1);
`push` lands L through the remote's compare-and-swap (`RemoteSet.receive`). Every method is
called with `remote.held()` entered and the store's exclusive lock held.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from hivewise_core.errors import StoreError
from hivewise_git import remote as remotes
from hivewise_git import repos
from hivewise_git.remote import Push, RemoteSet
from hivewise_git.repos import REMOTE_DAMAGED, SYNC, Fetched, RepoSet

PUSH_TRIES = 3  # pushes a sync tries, taking the standing again after each `Moved` (Task 9)

Blocked = Literal["stale", "conflict", "rules"]
Last = Literal["ok", "unreachable", "locked", "damaged", "secret", "failed"]
Standing = Literal["seed", "clone", "missing", "synced", "ahead", "behind", "diverged", "stale"]

_ID = re.compile(r"[0-9a-f]{32}")


class SyncFile(BaseModel):
    """`local/sync.json`: every key optional on write, none other allowed."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    base: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    check: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    remote: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    blocked: Blocked | None = None
    last: Last = "ok"
    seeded: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    @model_serializer(mode="wrap")
    def _dumped(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        """Every key, but `seeded` only while it is set: a file with no seed in flight keeps
        the five keys a store before `seeded` reads."""
        data: dict[str, object] = handler(self)
        if data.get("seeded") is None:
            data.pop("seeded", None)
        return data


def _load(path: Path) -> SyncFile:
    try:
        data = repos._read_file(path, repos._SMALL)
    except FileNotFoundError:
        return SyncFile()
    return SyncFile.model_validate_json(data)


def read_sync(root: Path) -> SyncFile:
    """The store's sync file; `SyncFile()` when there is none. StoreError(DAMAGED), quoting
    nothing, for a link, a file over 4096 bytes, bytes that are not JSON, another key, or a
    value outside its form."""
    return repos._reading(_load, Path(root) / SYNC)


def write_sync(root: Path, state: SyncFile) -> None:
    """`state` as the store's sync file, durable before it returns (`write_sync_record`);
    StoreError(CANNOT_WRITE) for an `OSError`."""
    repos._writing(repos.write_sync_record, Path(root), state.model_dump())


class Sync:
    """A store's repositories against its remote's."""

    def __init__(self, repos: RepoSet, remote: RemoteSet) -> None:
        self.repos = repos
        self.remote = remote

    def current(self) -> SyncFile:
        """The sync file, with `base` and `check` None when its `remote` and the directory's
        identity are both set and differ: against another remote nothing of this store's
        history is shared. Writes nothing."""
        state = read_sync(self.repos.root)
        if state.remote is not None:
            identity = self.remote.identity()
            if identity is not None and identity != state.remote:
                return state.model_copy(update={"base": None, "check": None})
        return state

    def bind(self, remote_id: str, *, seeded: bool = False) -> None:
        """Bind the store to the remote identity `remote_id` (32 hex digits; ValueError for
        any other): the sync file with that `remote`, `base` and `check` None, `blocked` and
        `last` kept, durable before it returns. With `seeded` (the store's own seed, which drew
        `remote_id`), `seeded` records that identity in the same write; without it, `seeded` is
        None, so any other binding (a clone's, a reclone's) ends a seed's record."""
        if not (isinstance(remote_id, str) and _ID.fullmatch(remote_id)):
            raise ValueError("not a remote identity")
        kept = read_sync(self.repos.root)
        write_sync(
            self.repos.root,
            SyncFile(
                remote=remote_id,
                blocked=kept.blocked,
                last=kept.last,
                seeded=remote_id if seeded else None,
            ),
        )

    def standing(self) -> Standing:
        """Where the store stands against the remote.

        The binding rule's rows first, none of which settles, fetches or writes anything: a
        directory no longer there inside the block is REMOTE_UNREACHABLE; a binding and an
        identity that differ are `stale`; a binding with no identity is `missing`; with no
        binding and no identity, a `root/` is REMOTE_DAMAGED, else `seed` for a store with no
        commit and `missing` for one with commits; with no binding and an identity, `clone`
        for a store with no commit, else `stale`.

        Bound to the identity, the remote is settled first, then: no R is `missing`, no L
        `clone`, L == R `synced`, R == base `ahead`, L == base `behind`, L an ancestor of R at
        the remote `behind`, base an ancestor of R there `diverged`, otherwise `stale`."""
        self._reachable()
        bound = read_sync(self.repos.root).remote
        identity = self.remote.identity()
        mine = self.repos.tip("")
        if bound is not None and identity is not None and bound != identity:
            return "stale"
        if bound is not None and identity is None:
            return "missing"
        if bound is None:
            if identity is None:
                if remotes._remote_reading(self._has_root):
                    raise StoreError(REMOTE_DAMAGED)
                return "seed" if mine is None else "missing"
            return "clone" if mine is None else "stale"
        self.remote.settle()
        theirs = self.remote.tip("")
        base = self.current().base
        if theirs is None:
            return "missing"
        if mine is None:
            return "clone"
        if mine == theirs:
            return "synced"
        if theirs == base:
            return "ahead"
        if mine == base:
            return "behind"
        if self.remote.descends("", mine, theirs):
            return "behind"
        if base is not None and self.remote.descends("", base, theirs):
            return "diverged"
        return "stale"

    def _reachable(self) -> None:
        """StoreError(REMOTE_UNREACHABLE) when the remote's directory is no longer there
        inside the block (Review Focus 1): `standing`, `pull` and `push` each ask it first, so
        a remote that vanishes mid-block is the remote's error, never a standing or a
        ValueError, and nothing is written."""
        if not self.remote.reachable():
            raise StoreError(remotes.REMOTE_UNREACHABLE)

    def _has_root(self) -> bool:
        return repos._mode(self.remote.directory("")) is not None

    def _bound(self) -> str:
        """The store's binding, which must be the directory's identity; ValueError, before any
        git call, otherwise (the binding rule)."""
        bound = read_sync(self.repos.root).remote
        if bound is None or bound != self.remote.identity():
            raise ValueError("the store is not bound to this remote")
        return bound

    def pull(self, name: str, *, at: datetime) -> None:
        """Land the remote root's `main` (R) as batch `name`, for a `clone` or `behind`
        standing (ValueError for any other, and before any git call for a store not bound to
        the directory's identity). Each repository the commit fetches from (the root, and each
        scope R pins whose local tip differs) is walked at the remote and must be at its pin,
        else StoreError(REMOTE_DAMAGED) before any fetch. The commit is a rewrite when the
        base is set and is not an ancestor of R at the remote. Its journal carries the new
        sync record (`base` R, `remote` the identity, `seeded` None, the rest kept), which the
        commit or `recover()` writes (ruling M5b2b-R15-1). A remote no longer there is
        REMOTE_UNREACHABLE, asked first. The standing is taken again here, whatever the caller
        took: that second `standing()` settles the remote and walks its root again, which
        costs a few more git calls in the remote on every pull."""
        self._reachable()
        self._bound()
        standing = self.standing()
        if standing not in ("clone", "behind"):
            raise ValueError("nothing to pull")
        theirs = self.remote.tip("")
        if theirs is None:
            raise StoreError(REMOTE_DAMAGED)
        onto = {"": Fetched(self.remote.directory(""), theirs)}
        for scope, pin in sorted(self.remote.pins(theirs).items()):
            if self.repos.tip(scope) != pin:
                onto[scope] = Fetched(self.remote.directory(scope), pin)
        for repo, fetched in onto.items():
            if self.remote.tip(repo) != fetched.tip:
                raise StoreError(REMOTE_DAMAGED)
        base = self.current().base
        rewrite = base is not None and not self.remote.descends("", base, theirs)
        record = read_sync(self.repos.root).model_copy(
            update={"base": theirs, "remote": self.remote.identity(), "seeded": None}
        )
        self.repos.commit(
            name, {}, (), at=at, rewrite=rewrite, onto=onto, sync_record=record.model_dump()
        )

    def push(self, check: str, *, seed: bool = False) -> None:
        """Land the local root's `main` (L) and every local repository's tip at the remote,
        with `check` to stand there, then record `base` L, that check, the identity, `last`
        "ok" and `seeded` None, `blocked` kept. ValueError before `receive` unless the store is
        bound and, without `seed`, the directory's identity is its binding, or, with `seed`,
        the remote has no root `main` and its identity is None or the binding. `Moved` passes
        to the caller. A remote no longer there is REMOTE_UNREACHABLE, asked first."""
        self._reachable()
        state = read_sync(self.repos.root)
        bound = state.remote
        if bound is None:
            raise ValueError("the store is not bound to a remote")
        identity = self.remote.identity()
        if seed:
            if identity is not None and identity != bound:
                raise ValueError("the store is not bound to this remote")
            if self.remote.tip("") is not None:
                raise ValueError("the remote already holds a root")
        elif identity != bound:
            raise ValueError("the store is not bound to this remote")
        mine = self.repos.tip("")
        if mine is None:
            raise ValueError("nothing to push")
        tips = {
            scope: tip for scope, tip in sorted(self.repos._scope_tips().items()) if tip is not None
        }
        tips[""] = mine
        self.remote.receive(
            self.repos,
            Push(root=mine, base=self.current().base, tips=tips, check=check, id=bound),
        )
        write_sync(
            self.repos.root,
            state.model_copy(
                update={
                    "base": mine,
                    "check": check,
                    "remote": self.remote.identity(),
                    "last": "ok",
                    "seeded": None,
                }
            ),
        )
