"""The git store's repositories: a batch is one staged commit in every repository it touches.

The store's root is the repository of `records/`, and each scope's repository is nested at
`scopes/<kind>/<n>/`. The root pins each scope's commit as a git link at `scopes/<kind>/<n>`
(U2-1), so it joins every batch that touches a scope, and any batch while a pin is stale; after
every batch and every recovery, `pins()` is every scope repository's `tip`. A batch is committed
in order, under the store's exclusive lock:

0. every touched repository the set has not seen is checked to be one the store made
   (`unborn`);
1. a `staging` journal (`local/journal.json`) names the touched repositories;
2. each repository gets a commit on `refs/hivewise/staged` from one `fast-import`, every scope
   first and then the root, whose commit links each scope at its new tip;
3. the batch's objects, and a new KB secret beside them, are made durable;
4. the journal says `moving`: from here the batch stands;
5. one `update-ref` transaction a repository moves `main` and drops the staging ref;
6. the working tree is written; 7. the new secret is renamed in; 8. the generation rises and
   the journal goes; 9. a repository holding too many packs is repacked, and a repack that
   fails is left for the next batch (ruling FW-3).

A batch that removes something is a rewrite: in each repository it touches, step 2 also makes a
root commit of the staged tree, and between steps 7 and 8 the rewrite clean-up deletes every
ref but `main` and prunes every other object, so nothing it removed survives anywhere in git.

A failure before step 4 undoes the batch; one after it finishes the batch (`recover`). Every
repository is reached only through the walk: each directory from the root to it is a real
directory (no link), and its `.git` holds only what the store itself makes (`_check_git`). The
one sync is `durable`, and every error names a fixed phrase, never a path or a text.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from hivewise_core.errors import StoreError
from hivewise_core.portable import layout
from hivewise_git.git import IDENTITY_EMAIL, IDENTITY_NAME, ZERO, Git

LOCAL = "local"
JOURNAL = "local/journal.json"
GENERATION = "local/generation"
SECRET = "local/secret"
SECRET_NEXT = "local/secret.next"
MAIN = "refs/heads/main"
STAGED = "refs/hivewise/staged"
DAMAGED = "the git store is damaged"
REMOTE_DAMAGED = "the git store's remote is damaged"
CANNOT_WRITE = "the git store could not write its files"
# The .git allowlist (ruling M5b2-R10-1); every pattern is matched with fullmatch
HEAD_TEXT = b"ref: refs/heads/main\n"
GIT_ENTRIES: Mapping[str, bool] = {
    "HEAD": False,
    "config": False,
    "packed-refs": False,
    "objects": True,
    "refs": True,
}  # name -> is a directory
REF_DIRS = frozenset({"refs", "refs/heads", "refs/tags", "refs/hivewise"})
PACK_FILE = re.compile(r"pack-[0-9a-f]{40}\.(pack|idx|rev)")
_CORE_SETTING = r"(filemode|logallrefupdates|ignorecase|precomposeunicode|symlinks) = (true|false)"
CONFIG_LINE = re.compile(rf"\[core\]|\t(repositoryformatversion = 0|bare = false|{_CORE_SETTING})")
LEFTOVER = re.compile(
    r".+\.lock|gc\.pid|hivewise-marks|fast_import_crash_[0-9]+"
    r"|pack-[0-9a-f]{40}\.keep|tmp_.+|\.tmp-.+"
)
TOP_LEFTOVER = re.compile(
    r"packed-refs\.new"
)  # at the top of .git only: git's packed-refs tempfile
PACK_LIMIT = 50  # packs a repository may hold after a batch (ruling M5b2-R18-1); read at each call
LINK_MODE = "160000"  # a git link: the root's pin of a scope's commit (U2-1)

_SEGMENT = re.compile(r"[A-Za-z0-9_%~-][A-Za-z0-9_%~.-]*")
_OID = re.compile(r"[0-9a-f]{40}")
_LOOSE = re.compile(r"[0-9a-f]{2}")
_REF_TEXT = re.compile(rb"[0-9a-f]{40}\n")
_PACKED_REF = re.compile(r"([0-9a-f]{40}) (\S+)")
_MARKS = re.compile(rb":1 ([0-9a-f]{40})\n")
_GENERATION = re.compile(rb"[0-9]{1,18}\n")
_REQUIRED = frozenset({"HEAD", "config", "objects", "refs"})
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_READ_DIR = _READ | os.O_DIRECTORY
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_SMALL = 4096  # the size cap of a ref, a marks file and the generation

Phase = Literal["staging", "moving"]


@dataclass(frozen=True)
class Rules:
    """What one kind of repository may hold within `GIT_ENTRIES` (ruling M5b2-R10-1): a local
    repository's `.git`, or a remote's bare repository. Each pattern is matched with
    fullmatch."""

    config_line: re.Pattern[str]  # each line of `config`
    ref_dirs: frozenset[str]  # every directory under `refs/`, `refs` itself among them
    ref_file: re.Pattern[str]  # each ref's name, loose or packed


LOCAL_RULES = Rules(CONFIG_LINE, REF_DIRS, re.compile(f"{MAIN}|{STAGED}"))
# A remote's repository is bare, and a fetch run in it lands in `refs/hivewise/staged/<40 hex>`.
BARE_RULES = Rules(
    re.compile(rf"\[core\]|\t(repositoryformatversion = 0|bare = true|{_CORE_SETTING})"),
    REF_DIRS | {STAGED},
    re.compile(f"{MAIN}|{STAGED}/[0-9a-f]{{40}}"),
)


class _Damaged(Exception):
    """A file or directory a check refuses; always raised as `StoreError(DAMAGED)`."""


def _is_scope(path: str) -> bool:
    """Whether `path` names a scope repository, `scopes/<kind>/<n>`, each segment by `_SEGMENT`."""
    parts = path.split("/")
    return len(parts) == 3 and parts[0] == "scopes" and all(map(_SEGMENT.fullmatch, parts))


def repo_of(path: str) -> str:
    """The repository that holds a tree path: "" for `records/...`, `scopes/<kind>/<n>` for a
    path under one. ValueError for any other path, or a segment outside
    `[A-Za-z0-9_%~-][A-Za-z0-9_%~.-]*`."""
    parts = path.split("/")
    if all(_SEGMENT.fullmatch(part) for part in parts):
        if parts[0] == "records" and len(parts) >= 2:
            return ""
        if parts[0] == "scopes" and len(parts) >= 4:
            return "/".join(parts[:3])
    raise ValueError("not a path of the store's tree")


def durable(target: int | Path, *, follow: bool = False) -> None:
    """Make a file or directory durable: the one sync of the git store (ruling M5b2-R12-1).

    `target` is an open descriptor (left open), or a path opened `O_RDONLY | O_NOFOLLOW`, or
    `O_RDONLY | O_DIRECTORY` with `follow=True` (only the store's root and its parent, and a
    remote's root, each of which may be a link; every directory below a remote's root is
    synced without it), and closed after. It flushes the drive with `F_FULLFSYNC` where
    `fcntl` has it (macOS, where `os.fsync` does not), else with `os.fsync`."""
    if isinstance(target, int):
        _flush(target)
        return
    fd = os.open(target, os.O_RDONLY | (os.O_DIRECTORY if follow else os.O_NOFOLLOW))
    try:
        _flush(fd)
    finally:
        os.close(fd)


def _flush(fd: int) -> None:
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        fcntl.fcntl(fd, full)
    else:
        os.fsync(fd)


def _reading[T](action: Callable[..., T], *args: object) -> T:
    """`action(*args)`; StoreError(DAMAGED), raised outside every handler, for an `OSError`,
    a refusal or a text that does not decode or parse."""
    with contextlib.suppress(OSError, ValueError, RecursionError, _Damaged):
        return action(*args)
    raise StoreError(DAMAGED)


def _writing[T](action: Callable[..., T], *args: object) -> T:
    """`action(*args)`; StoreError(CANNOT_WRITE), raised outside every handler, for an
    `OSError`."""
    with contextlib.suppress(OSError):
        return action(*args)
    raise StoreError(CANNOT_WRITE)


def _public(error: Exception) -> Exception:
    """The error a caller sees: an `OSError` (which quotes a path) as CANNOT_WRITE."""
    return StoreError(CANNOT_WRITE) if isinstance(error, OSError) else error


def _mode(path: Path) -> int | None:
    """The `lstat` mode of `path`; None when it is missing."""
    try:
        return os.lstat(path).st_mode
    except FileNotFoundError:
        return None


def _is_dir(path: Path) -> bool:
    mode = _mode(path)
    return mode is not None and stat.S_ISDIR(mode)


def _is_file(path: Path) -> bool:
    mode = _mode(path)
    return mode is not None and stat.S_ISREG(mode)


def _read_fd(fd: int, limit: int) -> bytes:
    """The bytes of a regular file of one name and at most `limit` bytes."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise _Damaged
    chunks: list[bytes] = []
    size = 0
    while size <= limit:
        chunk = os.read(fd, min(1024 * 1024, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        raise _Damaged
    return b"".join(chunks)


def _read_file(path: Path, limit: int) -> bytes:
    """A regular file, opened without following a link or blocking."""
    fd = os.open(path, _READ)
    try:
        return _read_fd(fd, limit)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _write_new(path: Path, data: bytes) -> None:
    """A new file (0600, never through a link), durable on its descriptor before it closes."""
    fd = os.open(path, _CREATE, _FILE_MODE)
    try:
        os.fchmod(fd, _FILE_MODE)
        _write_all(fd, data)
        durable(fd)
    finally:
        os.close(fd)


def _gather(top: Path, prefix: str, *, skip_git: bool) -> dict[str, bytes]:
    """Every file under the directory `top` by tree path (`prefix/...`), opened one segment at
    a time as `layout._read_at` opens one: a link, a FIFO or any other non-regular entry, a
    name outside the segment rule or a file over `layout.MAX_FILE_BYTES` is refused."""
    files: dict[str, bytes] = {}
    fd = os.open(top, _READ_DIR)
    try:
        _gather_at(fd, prefix, files, skip_git, layout.MAX_FILE_BYTES)
    finally:
        os.close(fd)
    return files


def _gather_at(
    directory: int, prefix: str, files: dict[str, bytes], skip_git: bool, limit: int
) -> None:
    for name in sorted(os.listdir(directory)):
        if skip_git and name == ".git":
            continue
        if not _SEGMENT.fullmatch(name):
            raise _Damaged
        path = f"{prefix}/{name}"
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            child = os.open(name, _READ_DIR, dir_fd=directory)
            try:
                _gather_at(child, path, files, False, limit)
            finally:
                os.close(child)
        elif stat.S_ISREG(mode):
            fd = os.open(name, _READ, dir_fd=directory)
            try:
                files[path] = _read_fd(fd, limit)
            finally:
                os.close(fd)
        else:
            raise _Damaged


def allowed(git: Path, rules: Rules = LOCAL_RULES) -> None:
    """Refuse (`_Damaged`) a `.git`, or a bare repository's own directory, that holds anything
    the allowlist and `rules` do not name. No git call."""
    if not _is_dir(git):
        raise _Damaged
    names = os.listdir(git)
    for name in names:
        mode = os.lstat(git / name).st_mode
        is_dir = GIT_ENTRIES.get(name)
        if is_dir is not None:
            fits = stat.S_ISDIR(mode) if is_dir else stat.S_ISREG(mode)
        else:
            leftover = LEFTOVER.fullmatch(name) or TOP_LEFTOVER.fullmatch(name)
            fits = stat.S_ISREG(mode) and leftover is not None
        if not fits:
            raise _Damaged
    if not set(names) >= _REQUIRED:
        raise _Damaged
    limit = layout.MAX_FILE_BYTES
    if _read_file(git / "HEAD", limit) != HEAD_TEXT:
        raise _Damaged
    config = _read_file(git / "config", limit).decode("ascii")
    if not config.endswith("\n"):
        raise _Damaged
    if not all(rules.config_line.fullmatch(line) for line in config[:-1].split("\n")):
        raise _Damaged
    if "packed-refs" in names:
        _check_packed(_read_file(git / "packed-refs", limit).decode("ascii"), rules)
    _check_refs(git, rules)
    _check_objects(git)


def _check_packed(text: str, rules: Rules) -> None:
    if not text.endswith("\n"):
        raise _Damaged
    first, *lines = text[:-1].split("\n")
    if not first.startswith("# pack-refs with:"):
        raise _Damaged
    for line in lines:
        found = _PACKED_REF.fullmatch(line)
        if found is None or rules.ref_file.fullmatch(found.group(2)) is None:
            raise _Damaged


def _check_refs(git: Path, rules: Rules) -> None:
    pending = ["refs"]
    while pending:
        directory = pending.pop()
        if directory not in rules.ref_dirs:
            raise _Damaged
        for name in os.listdir(git / directory):
            path = f"{directory}/{name}"
            mode = os.lstat(git / path).st_mode
            if stat.S_ISDIR(mode):
                pending.append(path)
            elif stat.S_ISREG(mode) and rules.ref_file.fullmatch(path):
                if not _REF_TEXT.fullmatch(_read_file(git / path, _SMALL)):
                    raise _Damaged
            elif not (stat.S_ISREG(mode) and LEFTOVER.fullmatch(name)):
                raise _Damaged


def _check_objects(git: Path) -> None:
    objects = git / "objects"
    for name in os.listdir(objects):
        if not _is_dir(objects / name):
            raise _Damaged
        if _LOOSE.fullmatch(name):
            continue
        if name == "info":
            if os.listdir(objects / name):
                raise _Damaged
        elif name == "pack":
            for entry in os.listdir(objects / name):
                fits = PACK_FILE.fullmatch(entry) or LEFTOVER.fullmatch(entry)
                if not (fits and _is_file(objects / name / entry)):
                    raise _Damaged
        else:
            raise _Damaged


def sync_git_dir(git: Path) -> None:
    """Make durable, in order, in a `.git` or a bare repository's directory: `objects/pack`,
    every two-hex loose-object directory, `objects`, every directory under `refs`, then the
    directory itself (git syncs no directory). `objects/info` stays empty and is not synced;
    none is opened through a link."""
    objects = git / "objects"
    if _is_dir(objects / "pack"):
        durable(objects / "pack")
    for name in sorted(os.listdir(objects)):
        if _LOOSE.fullmatch(name) and _is_dir(objects / name):
            durable(objects / name)
    durable(objects)
    for directory, _, _ in os.walk(git / "refs", followlinks=False):
        durable(Path(directory))
    durable(git)


def clear_leftovers(git: Path, rules: Rules = LOCAL_RULES) -> None:
    """Delete what a killed git leaves where the allowlist allows it, in a `.git` or a bare
    repository's directory: every `LEFTOVER` at its top, in a `rules.ref_dirs` directory and in
    `objects/pack`, a `TOP_LEFTOVER` at the top, and every pack or reverse index with no `.idx`
    beside it. Only regular files; no link is followed."""
    for name in sorted(os.listdir(git)):
        leftover = LEFTOVER.fullmatch(name) or TOP_LEFTOVER.fullmatch(name)
        if leftover and _is_file(git / name):
            os.unlink(git / name)
    for directory in sorted(rules.ref_dirs):
        if not _is_dir(git / directory):
            continue
        for name in sorted(os.listdir(git / directory)):
            if LEFTOVER.fullmatch(name) and _is_file(git / directory / name):
                os.unlink(git / directory / name)
    pack = git / "objects" / "pack"
    if not _is_dir(pack):
        return
    names = set(os.listdir(pack))
    for name in sorted(names):
        found = PACK_FILE.fullmatch(name)
        orphan = found is not None and found.group(1) != "idx" and f"{name[:45]}.idx" not in names
        if (orphan or LEFTOVER.fullmatch(name)) and _is_file(pack / name):
            os.unlink(pack / name)


def remove_ref_dirs(git: Path, rules: Rules = LOCAL_RULES) -> None:
    """Remove every empty directory under `refs` (of a `.git` or a bare repository's
    directory) that `rules.ref_dirs` does not name, deepest first; each `lstat`-checked as a
    real directory, no link followed. (`update-ref -d` spares every `refs/<x>/` it empties,
    which the walk would then refuse.)"""
    found: list[str] = []
    pending = ["refs"]
    while pending:
        directory = pending.pop()
        for name in os.listdir(git / directory):
            path = f"{directory}/{name}"
            if _is_dir(git / path):
                found.append(path)
                pending.append(path)
    for path in sorted(found, key=lambda path: (-path.count("/"), path)):
        if path not in rules.ref_dirs and _is_dir(git / path) and not os.listdir(git / path):
            os.rmdir(git / path)


def tree_of(
    git: Git, directory: Path, name: str, rev: str, *, bare: bool = False
) -> tuple[dict[str, str], dict[str, str]]:
    """The files of `rev`'s tree in the repository `name` (at `directory`, bare when `bare`) by
    tree path, each its blob id, and, in the root, its git links by path, each its commit.
    `_Damaged` for any entry but a `100644` blob of the repository's own paths or, in the root
    only, a `160000` commit at `scopes/<kind>/<n>`."""
    out = git.run(directory, "ls-tree", "-r", "-z", rev, bare=bare).stdout
    tree: dict[str, str] = {}
    links: dict[str, str] = {}
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, _, local = record.partition(b"\t")
        mode, kind, oid = meta.decode("ascii").split(" ")
        path = local.decode("utf-8") if name == "" else f"{name}/{local.decode('utf-8')}"
        if not _OID.fullmatch(oid):
            raise _Damaged
        if (mode, kind) == (LINK_MODE, "commit") and name == "" and _is_scope(path):
            links[path] = oid
            continue
        if mode != "100644" or kind != "blob" or repo_of(path) != name:
            raise _Damaged
        tree[path] = oid
    return tree, links


def blobs_of(
    git: Git, directory: Path, oids: Sequence[str], *, bare: bool = False
) -> dict[str, str]:
    """The text of each blob in the repository at `directory` (bare when `bare`), through one
    `cat-file --batch`; `_Damaged` for an object that is missing or not a blob."""
    stdin = "".join(f"{oid}\n" for oid in oids).encode("ascii")
    out = git.run(directory, "cat-file", "--batch", stdin=stdin, bare=bare).stdout
    texts: dict[str, str] = {}
    at = 0
    for oid in oids:
        end = out.index(b"\n", at)
        header = out[at:end].decode("ascii").split(" ")
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            raise _Damaged
        size = int(header[2])
        texts[oid] = out[end + 1 : end + 1 + size].decode("utf-8")
        at = end + 1 + size + 1
    return texts


def _stream(
    name: str,
    at: datetime,
    old: str | None,
    writes: Mapping[str, bytes],
    deletes: Collection[str],
    prefix: str,
    links: Mapping[str, str] | None = None,
) -> bytes:
    """The `fast-import` stream of one repository's staged commit: each write, then a git link
    to each commit of `links` (by path; only the root holds links), then each delete."""
    message = f"batch {name}\n".encode()
    when = max(0, int(at.timestamp()))
    parts = [
        f"commit {STAGED}\n".encode(),
        b"mark :1\n",
        f"committer {IDENTITY_NAME} <{IDENTITY_EMAIL}> {when} +0000\n".encode(),
        b"data %d\n" % len(message),
        message,
    ]
    if old is not None:
        parts.append(f"from {old}\n".encode())
    cut = len(prefix) + 1 if prefix else 0
    for path in sorted(writes):
        data = writes[path]
        parts += [f"M 100644 inline {path[cut:]}\n".encode(), b"data %d\n" % len(data), data]
        parts.append(b"\n")
    for path, commit in sorted((links or {}).items()):
        if not _OID.fullmatch(commit):
            raise ValueError("not a commit id")
        parts.append(f"M {LINK_MODE} {commit} {path[cut:]}\n".encode())
    parts += [f"D {path[cut:]}\n".encode() for path in sorted(deletes)]
    parts.append(b"done\n")
    return b"".join(parts)


def _move(new: str, old: str | None) -> bytes:
    """Step 5's `update-ref --stdin` transaction: `main` to `new`, the staging ref deleted."""
    return (
        f"start\nupdate {MAIN} {new} {old or ZERO}\noption no-deref\n"
        f"delete {STAGED}\nprepare\ncommit\n"
    ).encode()


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@dataclass(frozen=True)
class _Entry:
    """A repository the journal names: its branch before and after, and whether the batch
    made its `.git`."""

    old: str | None
    new: str | None
    made: bool


@dataclass(frozen=True)
class _Journal:
    phase: Phase
    batch: str
    entries: dict[str, _Entry]
    rewrite: bool


def _journal(
    phase: Phase, name: str, entries: Mapping[str, _Entry], rewrite: bool
) -> dict[str, object]:
    repos = {
        repo: {"old": entry.old, "new": entry.new, "made": entry.made}
        for repo, entry in entries.items()
    }
    return {"phase": phase, "batch": name, "repos": repos, "rewrite": rewrite}


def _oid_or_none(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and _OID.fullmatch(value):
        return value
    raise _Damaged


def _parse_journal(data: bytes) -> _Journal:
    journal = json.loads(data)
    # Every key is required: a journal that lost `rewrite` would finish a removal unpruned.
    if not isinstance(journal, dict) or set(journal) != {"phase", "batch", "repos", "rewrite"}:
        raise _Damaged
    phase, batch, repos = journal["phase"], journal["batch"], journal["repos"]
    rewrite = journal["rewrite"]
    if phase not in ("staging", "moving") or not isinstance(rewrite, bool):
        raise _Damaged
    if not isinstance(batch, str) or not re.fullmatch(layout.BATCH_NAME, batch):
        raise _Damaged
    if not isinstance(repos, dict):
        raise _Damaged
    entries: dict[str, _Entry] = {}
    for repo, value in repos.items():
        parts = repo.split("/")
        shaped = repo == "" or (
            len(parts) == 3
            and parts[0] == "scopes"
            and all(_SEGMENT.fullmatch(part) for part in parts)
        )
        if not shaped or not isinstance(value, dict) or set(value) != {"old", "new", "made"}:
            raise _Damaged
        made = value["made"]
        if not isinstance(made, bool):
            raise _Damaged
        entries[repo] = _Entry(_oid_or_none(value["old"]), _oid_or_none(value["new"]), made)
    return _Journal("staging" if phase == "staging" else "moving", batch, entries, rewrite)


class RepoSet:
    """The store's repositories under `root`: the root's own and every `scopes/<kind>/<n>`."""

    def __init__(self, root: Path, git: Git) -> None:
        self.root = Path(os.path.abspath(root))
        self.git = git
        # The branch tip of each repository this set committed in, so step 0 runs once.
        self._tips: dict[str, str | None] = {}
        # Directories changed since the last `_sync_dirty`: renamed into, deleted from, or the
        # parent of one made or removed.
        self._dirty: set[Path] = set()

    # --- the walk ------------------------------------------------------------------------

    def _dir(self, repo: str) -> Path:
        return self.root if repo == "" else self.root / repo

    def _relative(self, directory: Path) -> str:
        """The repository name ("" or `scopes/<kind>/<n>`) of a repository directory."""
        if directory == self.root:
            return ""
        parts = directory.relative_to(self.root).parts
        if len(parts) != 3 or parts[0] != "scopes":
            raise _Damaged
        return "/".join(parts)

    def _walk(self, directory: Path) -> bool:
        """The walk (ruling M5b2-R10-1): every directory from the root to the repository is a
        real directory, and its `.git`, when there is one, is a real directory holding only
        the allowlist. Whether it has a `.git`; StoreError(DAMAGED) otherwise."""
        return _reading(self._walked, directory)

    def _walked(self, directory: Path) -> bool:
        repo = self._relative(directory)
        if repo == "":
            records = _mode(self.root / "records")
            if records is not None and not stat.S_ISDIR(records):
                raise _Damaged
        else:
            if not all(_SEGMENT.fullmatch(part) for part in repo.split("/")):
                raise _Damaged
            segment = self.root
            for part in repo.split("/"):
                segment = segment / part
                mode = _mode(segment)
                if mode is None:
                    return False
                if not stat.S_ISDIR(mode):
                    raise _Damaged
        mode = _mode(directory / ".git")
        if mode is None:
            return False
        if not stat.S_ISDIR(mode):
            raise _Damaged
        self._check_git(directory)
        return True

    def _passes(self, directory: Path) -> bool:
        """Whether the repository has a `.git` and passes the walk."""
        try:
            return self._walk(directory)
        except StoreError:
            return False

    def _check_git(self, repo: Path) -> None:
        """StoreError(DAMAGED) unless `repo/.git` holds only the allowlist; no git call."""
        _reading(allowed, repo / ".git", LOCAL_RULES)

    def _all(self) -> list[tuple[Path, bool]]:
        """Every repository directory, walked, with whether it has a `.git`: the root, then
        every `scopes/<kind>/<n>`, sorted."""
        found = [(self.root, self._walk(self.root))]
        scopes = self.root / "scopes"
        mode = _mode(scopes)
        if mode is None:
            return found
        if not stat.S_ISDIR(mode):
            raise _Damaged
        for kind in sorted(os.listdir(scopes)):
            if not (_SEGMENT.fullmatch(kind) and _is_dir(scopes / kind)):
                raise _Damaged
            for name in sorted(os.listdir(scopes / kind)):
                if not (_SEGMENT.fullmatch(name) and _is_dir(scopes / kind / name)):
                    raise _Damaged
                found.append((scopes / kind / name, self._walk(scopes / kind / name)))
        return found

    def repositories(self) -> list[Path]:
        """The root when it holds a `.git`, then every `scopes/<kind>/<n>` that does, sorted."""
        return [directory for directory, has_git in _reading(self._all) if has_git]

    def _files_of(self, repo: str) -> dict[str, bytes]:
        """The files of one repository by tree path: `records/**` for the root, the scope
        directory's files (less its `.git`) for a scope."""
        if repo == "":
            if _mode(self.root / "records") is None:
                return {}
            return _gather(self.root / "records", "records", skip_git=False)
        return _gather(self.root / repo, repo, skip_git=True)

    def _read(self) -> dict[str, str]:
        files: dict[str, str] = {}
        for directory, has_git in self._all():
            found = self._files_of(self._relative(directory))
            if found and not has_git:
                raise _Damaged
            files.update((path, data.decode("utf-8")) for path, data in found.items())
        return files

    def read(self) -> dict[str, str]:
        """Every file under `records/` and `scopes/`, by tree path. StoreError(DAMAGED) for a
        link anywhere, a file that is not regular, over `layout.MAX_FILE_BYTES` or not UTF-8,
        a repository holding files and no `.git`, or a `.git` the walk refuses."""
        self._tips.clear()
        return _reading(self._read)

    def generation(self) -> int:
        """The store's generation, raised by every batch; 0 when the file is missing."""
        return _reading(self._generation)

    def _generation(self) -> int:
        try:
            data = _read_file(self.root / GENERATION, _SMALL)
        except FileNotFoundError:
            return 0
        if not _GENERATION.fullmatch(data):
            raise _Damaged
        return int(data)

    def _branch(self, directory: Path) -> str | None:
        """The repository's `refs/heads/main`; None when the branch is unborn."""
        done = self.git.run(directory, "rev-parse", "-q", "--verify", MAIN, ok=(0, 1))
        if done.returncode == 1:
            return None
        tip = done.stdout.decode("ascii").strip()
        if not _OID.fullmatch(tip):
            raise StoreError(DAMAGED)
        return tip

    def unborn(self, repo: str) -> bool:
        """Whether `repo` (as `repo_of` gives it) has no commit: True with no `.git`, or with
        an unborn `main` beside no ref and no object; False when `main` is born.
        StoreError(DAMAGED) for an unborn `main` beside a ref or an object (a repository the
        store did not make), or a walk that refuses. Read-only git commands only."""
        directory = self._dir(repo)
        if not self._walk(directory):
            return True
        if self._branch(directory) is not None:
            return False
        refs = self.git.run(directory, "for-each-ref").stdout
        objects = self.git.run(directory, "cat-file", "--batch-all-objects", "--batch-check")
        if refs or objects.stdout:
            raise StoreError(DAMAGED)
        return True

    # --- files ---------------------------------------------------------------------------

    def _sync_dir(self, directory: Path) -> None:
        durable(directory, follow=directory in (self.root, self.root.parent))

    def _sync_dirty(self) -> None:
        """Make durable every directory changed since the last call, deepest first."""
        dirty = sorted(self._dirty, key=lambda path: (-len(path.parts), str(path)))
        self._dirty.clear()
        for directory in dirty:
            if _is_dir(directory) or directory in (self.root, self.root.parent):
                self._sync_dir(directory)

    def _write_file(self, path: str, text: str) -> None:
        """Write one working-tree file: its directories checked as real directories (a missing
        one made 0700), a temporary `<name>.tmp-<8 hex>` beside it written 0600 and made
        durable, then renamed in. The directories to sync are left for `_sync_dirty`."""
        repo_of(path)
        *parts, name = path.split("/")
        directory = self.root
        for part in parts:
            directory = directory / part
            mode = _mode(directory)
            if mode is None:
                os.mkdir(directory, _DIR_MODE)
                os.chmod(directory, _DIR_MODE)
                self._dirty.add(directory.parent)
            elif not stat.S_ISDIR(mode):
                raise StoreError(DAMAGED)
        temporary = directory / f"{name}.tmp-{secrets.token_hex(4)}"
        _write_new(temporary, text.encode("utf-8"))
        os.replace(temporary, directory / name)
        self._dirty.add(directory)

    def _delete_file(self, path: str) -> None:
        """Delete one working-tree file and every directory that leaves empty, up to its
        repository's directory; never through a link, never a `.git`."""
        top = self._dir(repo_of(path))
        *parts, name = path.split("/")
        directory = self.root
        for part in parts:
            directory = directory / part
            mode = _mode(directory)
            if mode is None:
                return
            if not stat.S_ISDIR(mode):
                raise StoreError(DAMAGED)
        mode = _mode(directory / name)
        if mode is None:
            return
        if stat.S_ISDIR(mode):
            raise StoreError(DAMAGED)
        os.unlink(directory / name)
        self._dirty.add(directory)
        while directory != top and not os.listdir(directory):
            os.rmdir(directory)
            self._dirty.discard(directory)
            self._dirty.add(directory.parent)
            directory = directory.parent

    def _write_journal(self, journal: Mapping[str, object]) -> None:
        """The one writer of the journal: a temporary file in `local/`, durable, renamed over
        `local/journal.json`, then `local/` durable, before it returns."""
        local = self.root / LOCAL
        temporary = local / f"journal.json.tmp-{secrets.token_hex(4)}"
        _write_new(temporary, json.dumps(journal, sort_keys=True).encode("ascii"))
        os.replace(temporary, self.root / JOURNAL)
        durable(local)

    def _read_journal(self) -> _Journal | None:
        """The journal; None when there is none. StoreError(DAMAGED) for one that does not
        parse."""
        return _reading(self._load_journal)

    def _load_journal(self) -> _Journal | None:
        try:
            data = _read_file(self.root / JOURNAL, layout.MAX_FILE_BYTES)
        except FileNotFoundError:
            return None
        return _parse_journal(data)

    def _raise_generation(self) -> None:
        """Step 8's first half: the generation plus one, renamed in, then `local/` durable."""
        local = self.root / LOCAL
        following = self.generation() + 1
        temporary = local / f"generation.tmp-{secrets.token_hex(4)}"
        _write_new(temporary, f"{following}\n".encode("ascii"))
        os.replace(temporary, self.root / GENERATION)
        durable(local)

    def _remove_journal(self) -> None:
        """The journal removed, then `local/` durable, so a journal gone from disk means its
        batch was finished or undone."""
        if _mode(self.root / JOURNAL) is not None:
            os.unlink(self.root / JOURNAL)
        durable(self.root / LOCAL)

    def _promote_secret(self) -> None:
        """Step 7: `local/secret.next` renamed over `local/secret` when it exists."""
        if _mode(self.root / SECRET_NEXT) is not None:
            os.replace(self.root / SECRET_NEXT, self.root / SECRET)

    def _finish_batch(self, rewritten: Collection[Path] = ()) -> None:
        """Step 7, then the rewrite clean-up of each repository in `rewritten`, then step 8:
        a crash in a clean-up leaves the journal, and the next `recover()` runs it again."""
        self._promote_secret()
        for directory in rewritten:
            self._clean_rewrite(directory)
        self._raise_generation()
        self._remove_journal()

    # --- git -----------------------------------------------------------------------------

    def _sync_git(self, repo: Path) -> None:
        """Make durable, in order: `.git/objects/pack`, every two-hex loose-object directory,
        `.git/objects`, every directory under `.git/refs`, then `.git` (git syncs no
        directory). `objects/info` stays empty and is not synced."""
        sync_git_dir(repo / ".git")

    def _clear_leftovers(self, repo: Path) -> None:
        """Delete what a killed git leaves where the allowlist allows it: every `LEFTOVER` at
        the top of `.git`, in a `REF_DIRS` directory and in `objects/pack`, a `TOP_LEFTOVER`
        at the top, and every pack or reverse index with no `.idx` beside it. Only regular
        files; no link is followed."""
        clear_leftovers(repo / ".git", LOCAL_RULES)

    def _clean_rewrite(self, repo: Path) -> None:
        """The rewrite clean-up: the walk (so nothing the allowlist does not name, which gc
        would take as a root, survives into the prune), `_clear_leftovers`, every ref but
        `main` deleted (a ref written after the walk among them), every empty directory under
        `.git/refs` outside `REF_DIRS` removed, then every reflog expired, `gc --prune=now`,
        `_sync_git`, and `_check_git` again (ruling T5-1)."""
        if not self._walk(repo):
            raise StoreError(DAMAGED)
        self._clear_leftovers(repo)
        listed = self.git.run(repo, "for-each-ref", "--format=%(refname)").stdout
        for ref in listed.split(b"\n"):
            if ref and ref != MAIN.encode():
                self.git.run(repo, "update-ref", "--no-deref", "-d", os.fsdecode(ref))
        self._remove_ref_dirs(repo)
        self.git.run(repo, "reflog", "expire", "--expire=all", "--expire-unreachable=all", "--all")
        self.git.run(repo, "gc", "--prune=now", "--quiet")
        self._sync_git(repo)
        # Ruling T5-1: a root gc honours that is no ref (an index, a detached HEAD, a reflog),
        # written after the walk, may have kept what the batch removed. Refused here, before
        # step 8, the journal stays and the next `recover()` prunes again. No git call.
        self._check_git(repo)

    def _remove_ref_dirs(self, repo: Path) -> None:
        """Remove every empty directory under `.git/refs` that `REF_DIRS` does not name,
        deepest first; each `lstat`-checked as a real directory, no link followed. (`update-ref
        -d` spares every `refs/<x>/` it empties, which the walk would then refuse.)"""
        remove_ref_dirs(repo / ".git", LOCAL_RULES)

    def _match_tip(self, repo: Path) -> bool:
        """Make the repository's files equal its branch tip's tree (empty when unborn): write
        each file that differs, delete each the tree lacks and every directory that leaves
        empty, then sync each directory changed. Whether it wrote or deleted a file."""
        name = _reading(self._relative, repo)
        on_disk = _reading(self._files_of, name)
        tree = _reading(self._tree, repo, name)
        differ = sorted(
            path
            for path, oid in tree.items()
            if on_disk.get(path) is None or _blob_id(on_disk[path]) != oid
        )
        texts = _reading(self._blobs, repo, [tree[path] for path in differ]) if differ else {}
        for path in differ:
            self._write_file(path, texts[tree[path]])
        removed = sorted(set(on_disk) - set(tree))
        for path in removed:
            self._delete_file(path)
        self._sync_dirty()
        return bool(differ or removed)

    def _tree(self, repo: Path, name: str) -> dict[str, str]:
        """The branch tip's files by tree path, each its blob id; {} when unborn. The root's
        git links are left out (`_listing`)."""
        if self._branch(repo) is None:
            return {}
        return tree_of(self.git, repo, name, MAIN, bare=False)[0]

    # --- pins ----------------------------------------------------------------------------

    def pins(self, rev: str = MAIN) -> dict[str, str]:
        """The root's git links at `rev`: `scopes/<kind>/<n>` -> the commit it pins. {} when
        the root has no `.git`, or `rev` is `MAIN` and unborn. StoreError(DAMAGED) for a tree
        `tree_of` refuses."""
        if not self._walk(self.root):
            return {}
        if rev == MAIN and self._branch(self.root) is None:
            return {}
        return _reading(tree_of, self.git, self.root, "", rev)[1]

    def tip(self, repo: str) -> str | None:
        """A repository's `main` (`repo` as `repo_of` gives it): the walk, then the branch;
        None with no `.git` or an unborn `main`."""
        directory = self._dir(repo)
        if not self._walk(directory):
            return None
        return self._branch(directory)

    def descends(self, repo: str, old: str, new: str) -> bool:
        """Whether `old` is `new` or an ancestor of it in the repository: `merge-base
        --is-ancestor`, where a commit the repository lacks (exit 128) is no ancestor."""
        if not (_OID.fullmatch(old) and _OID.fullmatch(new)):
            raise ValueError("not a commit id")
        directory = self._dir(repo)
        if not self._walk(directory):
            return False
        done = self.git.run(directory, "merge-base", "--is-ancestor", old, new, ok=(0, 1, 128))
        return done.returncode == 0

    def _scope_tips(self) -> dict[str, str | None]:
        """Every scope repository (one holding a `.git`) by name, each with its `main`."""
        return {
            _reading(self._relative, directory): self._branch(directory)
            for directory, has_git in _reading(self._all)[1:]
            if has_git
        }

    def _blobs(self, repo: Path, oids: list[str]) -> dict[str, str]:
        """The text of each blob, through one `cat-file --batch`."""
        return blobs_of(self.git, repo, oids, bare=False)

    def _compact(self, repo: Path) -> bool:
        """Commit step 9 (ruling M5b2-R18-1): the walk; when `.git/objects/pack` holds more
        than `PACK_LIMIT` packs, `_clear_leftovers`, a plain `repack -a -d -q`, then
        `_sync_git`. Whether it repacked."""
        if not self._walk(repo):
            raise StoreError(DAMAGED)
        names = os.listdir(repo / ".git" / "objects" / "pack")
        packs = [name for name in names if PACK_FILE.fullmatch(name) and name.endswith(".pack")]
        if len(packs) <= PACK_LIMIT:
            return False
        self._clear_leftovers(repo)
        self.git.run(repo, "repack", "-a", "-d", "-q")
        self._sync_git(repo)
        return True

    # --- the commit ----------------------------------------------------------------------

    def commit(
        self,
        name: str,
        writes: Mapping[str, str],
        deletes: Collection[str],
        *,
        at: datetime,
        secret: str | None = None,
        rewrite: bool = False,
    ) -> bool:
        """Commit one batch in every repository it touches (the caller holds the store's
        exclusive lock). False, doing nothing, when there is no write, no delete and no
        secret and every scope repository's tip is its pin; True when the batch stands (a
        batch with none of those commits the root's links alone). ValueError, before anything
        is written, for a name that is not a batch name or a path outside the tree;
        StoreError(DAMAGED), before anything is written, while a journal is on disk
        (`recover()` comes first).

        With `rewrite`, and always when `deletes` is not empty, each repository the batch
        touches is left with one root commit, `rewrite <name>`, and no other ref or object:
        what the batch removed is in no object afterwards."""
        if not re.fullmatch(layout.BATCH_NAME, name):
            raise ValueError("not a batch name")
        removed = set(deletes)
        groups: dict[str, tuple[dict[str, bytes], set[str]]] = {}
        for path in sorted({*writes, *removed}):
            groups.setdefault(repo_of(path), ({}, set()))
        if removed & set(writes):
            raise ValueError("a path is both written and deleted")
        encoded: dict[str, bytes] = {}
        unencodable = False
        for path, text in writes.items():
            try:
                encoded[path] = text.encode("utf-8")
            except UnicodeEncodeError:
                unencodable = True
        if unencodable:
            raise ValueError("a file's text is not UTF-8")
        for path, data in encoded.items():
            groups[repo_of(path)][0][path] = data
        for path in removed:
            groups[repo_of(path)][1].add(path)
        # U2-1: the root pins every scope repository at its tip. It joins every batch that
        # touches a scope, and any batch while a pin is stale (a store M5b-2a made has none).
        tips = self._scope_tips()
        pinned = self.pins()
        stale = any(tip is not None and tip != pinned.get(repo) for repo, tip in tips.items())
        if not groups and secret is None and not stale:
            return False
        if groups or stale:
            groups.setdefault("", ({}, set()))
        # Ruling T5-3: a batch that removes a path always rewrites, whatever the caller says.
        rewrite = rewrite or bool(removed)
        # Ruling T7-2: a journal on disk is a batch only `recover()` may finish or undo; step 1
        # never writes over it, so a `moving` batch is never lost behind a later one.
        if _reading(_mode, self.root / JOURNAL) is not None:
            raise StoreError(DAMAGED)
        touched = sorted(groups)
        for repo in touched:  # step 0
            if repo not in self._tips:
                self.unborn(repo)
        entries = {
            repo: _Entry(None, None, _reading(_mode, self._dir(repo) / ".git") is None)
            for repo in touched
        }
        error: Exception | None = None
        try:
            entries = self._stage(name, at, secret, groups, entries, rewrite, tips, pinned)
        except Exception as caught:
            error = caught
        if error is not None:
            self._tips.clear()
            _writing(self._unstage, entries, False)
            raise _public(error)
        try:
            self._finish(groups, entries, rewrite)
        except Exception as caught:
            error = caught
        if error is not None:
            if self._recover() == "moving":
                return True
            raise _public(error)
        for repo in touched:
            self._tips[repo] = entries[repo].new
        for repo in touched:  # step 9
            # Ruling FW-3: the batch already stands. A repack that fails (a GitError, which is a
            # StoreError, or any other StoreError) leaves only states ruling M5b2-R18-1 calls
            # valid, so it is ignored and the next batch in that repository tries again.
            with contextlib.suppress(StoreError):
                _writing(self._compact, self._dir(repo))
        return True

    def _stage(
        self,
        name: str,
        at: datetime,
        secret: str | None,
        groups: Mapping[str, tuple[dict[str, bytes], set[str]]],
        entries: dict[str, _Entry],
        rewrite: bool,
        tips: Mapping[str, str | None],
        pinned: Mapping[str, str],
    ) -> dict[str, _Entry]:
        """Steps 1 to 4; the journal's entries with each repository's `old` and `new`. With
        `rewrite`, `new` is a root commit of the staged commit's tree.

        Step 2 stages every scope first, sorted, then the root, whose commit links each scope
        repository whose tip after the batch (`tips`, or the scope's `new`) differs from its
        pin in the root's parent (`pinned`)."""
        self._write_journal(_journal("staging", name, entries, rewrite))  # step 1
        made: list[Path] = []
        for repo in sorted(groups, key=lambda repo: (repo == "", repo)):  # step 2
            links: dict[str, str] = {}
            if repo == "":
                after = {**tips, **{scope: entries[scope].new for scope in groups if scope}}
                links = {
                    scope: tip
                    for scope, tip in after.items()
                    if tip is not None and tip != pinned.get(scope)
                }
            directory = self._dir(repo)
            made += self._make_dirs(repo)
            if not self._walk(directory):
                if _reading(self._files_of, repo):
                    raise StoreError(DAMAGED)
                self._init(directory)
            old = self._branch(directory)
            writes, deletes = groups[repo]
            marks = directory / ".git" / "hivewise-marks"
            self.git.run(
                directory,
                "fast-import",
                "--quiet",
                "--done",
                "--force",
                f"--export-marks={marks}",
                stdin=_stream(name, at, old, writes, deletes, repo, links),
            )
            found = _MARKS.fullmatch(_reading(_read_file, marks, _SMALL))
            os.unlink(marks)
            if found is None:
                raise StoreError(DAMAGED)
            new = found[1].decode()
            if rewrite:
                new = self._root_commit(directory, name, at, new)
            entries = {**entries, repo: replace(entries[repo], old=old, new=new)}
        if secret is not None:  # step 3
            _write_new(self.root / SECRET_NEXT, secret.encode("utf-8"))
            durable(self.root / LOCAL)
        for repo in sorted(groups):
            self._sync_git(self._dir(repo))
        for directory in made:
            self._sync_dir(directory)
            self._sync_dir(directory.parent)
        self._write_journal(_journal("moving", name, entries, rewrite))  # step 4
        return entries

    def _root_commit(self, directory: Path, name: str, at: datetime, staged: str) -> str:
        """A commit of the staged commit's tree with no parent, `rewrite <name>`."""
        done = self.git.run(
            directory, "commit-tree", f"{staged}^{{tree}}", "-m", f"rewrite {name}", at=at
        )
        tip = done.stdout.decode("ascii").strip()
        if not _OID.fullmatch(tip):
            raise StoreError(DAMAGED)
        return tip

    def _make_dirs(self, repo: str) -> list[Path]:
        """A scope repository's directory and parents, each made 0700 when missing and
        otherwise a real directory; the directories made."""
        made: list[Path] = []
        if repo == "":
            return made
        segment = self.root
        for part in repo.split("/"):
            segment = segment / part
            mode = _mode(segment)
            if mode is None:
                os.mkdir(segment, _DIR_MODE)
                os.chmod(segment, _DIR_MODE)
                made.append(segment)
            elif not stat.S_ISDIR(mode):
                raise StoreError(DAMAGED)
        return made

    def _init(self, directory: Path) -> None:
        """A new repository: no template, the files ref format, `main`; its `HEAD`, `config`,
        `.git` and directory durable before its `fast-import`."""
        self.git.run(
            directory,
            "init",
            "-q",
            "--template=",
            "--ref-format=files",
            "--initial-branch=main",
            "--object-format=sha1",
        )
        git = directory / ".git"
        durable(git / "HEAD")
        durable(git / "config")
        durable(git)
        self._sync_dir(directory)

    def _finish(
        self,
        groups: Mapping[str, tuple[dict[str, bytes], set[str]]],
        entries: dict[str, _Entry],
        rewrite: bool,
    ) -> None:
        """Steps 5 to 8, with the rewrite clean-up between steps 7 and 8."""
        for repo in sorted(entries):  # step 5
            entry = entries[repo]
            if entry.new is None:
                raise StoreError(DAMAGED)
            self.git.run(
                self._dir(repo), "update-ref", "--stdin", stdin=_move(entry.new, entry.old)
            )
        for repo in sorted(entries):
            self._sync_git(self._dir(repo))
        for repo in sorted(groups):  # step 6
            if not self._walk(self._dir(repo)):
                raise StoreError(DAMAGED)
        for repo in sorted(groups):
            for path, data in sorted(groups[repo][0].items()):
                self._write_file(path, data.decode("utf-8"))
        for repo in sorted(groups):
            for path in sorted(groups[repo][1]):
                self._delete_file(path)
        self._sync_dirty()
        rewritten = [self._dir(repo) for repo in sorted(entries)] if rewrite else []
        self._finish_batch(rewritten)  # steps 7 and 8

    def _unstage(self, entries: Mapping[str, _Entry], match: bool) -> None:
        """Undo a batch whose refs never moved: every `.git` it made removed with the
        directories that leaves empty; in every other repository it lists that passes the
        walk, the leftovers, the staging ref and every unreachable object removed; with
        `match` (recovery), the files made equal to each such branch tip and the generation
        raised. Then the next secret goes, durably, and then the journal."""
        for repo in sorted(entries):
            if entries[repo].made:
                self._remove_made(repo)
        cleaned: list[Path] = []
        for repo in sorted(entries):
            directory = self._dir(repo)
            if entries[repo].made or not self._passes(directory):
                continue
            self._clear_leftovers(directory)
            self.git.run(directory, "update-ref", "--no-deref", "-d", STAGED)
            self.git.run(
                directory, "reflog", "expire", "--expire=all", "--expire-unreachable=all", "--all"
            )
            self.git.run(directory, "gc", "--prune=now", "--quiet")
            self._sync_git(directory)
            cleaned.append(directory)
        if match and cleaned:
            for directory in cleaned:
                self._match_tip(directory)
            # Raised whether or not this run changed a file (ruling T4-2): a run killed after
            # its match and before this bump changes nothing when it runs again, and a reader
            # that kept its view would never see the files the first run changed.
            self._raise_generation()
        if _mode(self.root / SECRET_NEXT) is not None:
            # Durable before the journal goes (ruling T4-1): a journal gone beside a
            # secret.next that survived would let a later batch promote a rolled-back secret.
            os.unlink(self.root / SECRET_NEXT)
            durable(self.root / LOCAL)
        self._remove_journal()

    def _remove_made(self, repo: str) -> None:
        """Remove the `.git` a batch made (no `_check_git`: an `init` cut short leaves a part
        of one), then its directory and each parent below the root that this leaves empty.
        Nothing is removed through a link."""
        directory = self._dir(repo)
        if repo != "":
            segment = self.root
            for part in repo.split("/"):
                segment = segment / part
                if not _is_dir(segment):
                    return
        git = directory / ".git"
        mode = _mode(git)
        if mode is not None:
            if not stat.S_ISDIR(mode):
                return
            shutil.rmtree(git)
            self._sync_dir(directory)
        while directory != self.root and not os.listdir(directory):
            os.rmdir(directory)
            directory = directory.parent
            self._sync_dir(directory)

    # --- recovery ------------------------------------------------------------------------

    def recover(self) -> bool:
        """Finish or undo an interrupted commit; whether there was one."""
        return self._recover() is not None

    def _recover(self) -> Phase | None:
        """`recover`'s body: the phase of the journal it found, None when there was none.
        `staging` is undone (and the files matched to each tip); `moving` is finished."""
        self._tips.clear()
        journal = self._read_journal()
        if journal is None:
            return None
        if journal.phase == "staging":
            _writing(self._unstage, journal.entries, True)
            return "staging"
        _writing(self._roll_forward, journal.entries, journal.rewrite)
        return "moving"

    def _roll_forward(self, entries: Mapping[str, _Entry], rewrite: bool) -> None:
        """Finish a batch whose refs may have moved: each branch moved to `new` (a staging
        ref beside one already there deleted), the files made equal to each tip, then step 7,
        the rewrite clean-up when the journal says `rewrite`, and step 8."""
        directories = {repo: self._dir(repo) for repo in sorted(entries)}
        for directory in directories.values():
            if not self._walk(directory):
                raise StoreError(DAMAGED)
            self._clear_leftovers(directory)
        for repo, directory in directories.items():
            entry = entries[repo]
            branch = self._branch(directory)
            if entry.new is None or branch not in (entry.new, entry.old):
                raise StoreError(DAMAGED)
            if branch != entry.new:
                self.git.run(directory, "update-ref", "--stdin", stdin=_move(entry.new, entry.old))
            else:
                self.git.run(directory, "update-ref", "--no-deref", "-d", STAGED)
        for directory in directories.values():
            self._sync_git(directory)
        for directory in directories.values():
            self._match_tip(directory)
        self._finish_batch(list(directories.values()) if rewrite else [])
