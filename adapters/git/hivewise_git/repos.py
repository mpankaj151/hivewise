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

A batch can also land tips fetched from a remote (`onto`): a clone, a pull, a reclone or a
rebase's commit. Step 2 then first fetches each such repository's `main` into its staging ref,
writes and deletes onto the fetched tree, and the batch is finished from its `moving` journal
as `recover` finishes one (`_roll_forward`), which also removes each dropped repository and
writes the sync record the journal carries (ruling M5b2b-R15-1).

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
from hivewise_git.git import IDENTITY_EMAIL, IDENTITY_NAME, LOCAL_STAGED, ZERO, Git

LOCAL = "local"
JOURNAL = "local/journal.json"
GENERATION = "local/generation"
SECRET = "local/secret"
SECRET_NEXT = "local/secret.next"
SYNC = "local/sync.json"  # the journal writes it (ruling M5b2b-R15-1), and sync.py reads it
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
_REWRITE = re.compile(rf"rewrite {layout.BATCH_NAME}")  # a removing batch's root commit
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
    """A file or directory a check refuses; never raised out of this package. For the store's
    own files `_reading` raises it as `StoreError(DAMAGED)`. For what a remote holds it is
    `StoreError(REMOTE_DAMAGED)`: `check_blobs` and `RepoSet._fetch` turn it so here, and
    `hivewise_git.remote`, which raises it too (its walk, `_value` and the push journal's
    parse), turns it so through `_remote_reading`."""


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


def check_blobs(
    git: Git,
    directory: Path,
    files: Mapping[str, str],
    *,
    bare: bool,
    file_check: Callable[[Mapping[str, str]], None] | None,
) -> dict[str, str]:
    """The text of each blob of `files` (tree path -> blob id) in the repository at `directory`
    (bare when `bare`), by tree path, once it is one `read()` and `recover()` take (ruling
    T7-1: what a remote holds is untrusted): a blob of at most `layout.MAX_FILE_BYTES` (read
    from the module at each call; the size is checked by one `cat-file --batch-check` before
    any content is read), of UTF-8; then `file_check` (the per-file rules of the layer above,
    `layout.check_files` for the store's load) over those texts by tree path. The one check of
    both a fetched tip (`RepoSet._fetch`) and the files a rebase reads at the remote.
    StoreError(REMOTE_DAMAGED), raised outside every handler so it quotes nothing, for any
    refusal; a `GitError` passes."""
    if not files:
        return {}
    texts: dict[str, str] | None = None
    with contextlib.suppress(_Damaged, ValueError, RecursionError):
        texts = _checked_blobs(git, directory, files, bare, file_check)
    if texts is None:
        raise StoreError(REMOTE_DAMAGED)
    return texts


def _checked_blobs(
    git: Git,
    directory: Path,
    files: Mapping[str, str],
    bare: bool,
    file_check: Callable[[Mapping[str, str]], None] | None,
) -> dict[str, str]:
    oids = sorted(set(files.values()))
    stdin = "".join(f"{oid}\n" for oid in oids).encode("ascii")
    out = git.run(directory, "cat-file", "--batch-check", stdin=stdin, bare=bare).stdout
    lines = out.decode("ascii").split("\n")
    if len(lines) != len(oids) + 1 or lines[-1] != "":
        raise _Damaged
    for oid, line in zip(oids, lines, strict=False):
        header = line.split(" ")
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            raise _Damaged
        if not header[2].isdigit() or int(header[2]) > layout.MAX_FILE_BYTES:
            raise _Damaged
    texts = blobs_of(git, directory, oids, bare=bare)
    found = {path: texts[oid] for path, oid in files.items()}
    if file_check is not None:
        file_check(found)
    return found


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


def _scopes_first(repo: str) -> tuple[bool, str]:
    return repo == "", repo


def _relink(
    after: Mapping[str, str | None], pinned: Mapping[str, str], dropped: Collection[str]
) -> tuple[dict[str, str], set[str]]:
    """The root's links for a batch: each scope repository whose tip after the batch differs
    from its pin in the root's parent (`pinned`), and the pin of each dropped one to delete."""
    links = {
        scope: tip
        for scope, tip in after.items()
        if scope not in dropped and tip is not None and tip != pinned.get(scope)
    }
    return links, {scope for scope in pinned if scope in dropped}


def _checked_onto(
    onto: Mapping[str, Fetched],
    drop: Collection[str],
    sync_record: Mapping[str, object] | None,
    groups: Mapping[str, object],
) -> list[str]:
    """The repositories to drop, sorted; ValueError for a repository of `onto` that is not
    the root or a scope, a tip that is not a commit id or a source that is not an absolute
    path, a dropped repository that is not a scope, is in `onto` or is written to, or a sync
    record that is not a JSON object."""
    for repo, fetched in onto.items():
        if not (repo == "" or (isinstance(repo, str) and _is_scope(repo))):
            raise ValueError("not a repository of the store")
        if not isinstance(fetched, Fetched) or not isinstance(fetched.tip, str):
            raise ValueError("not a fetched tip")
        if not _OID.fullmatch(fetched.tip) or not fetched.source.is_absolute():
            raise ValueError("not a fetched tip")
    dropped = sorted(set(drop))
    for repo in dropped:
        if not (isinstance(repo, str) and _is_scope(repo)) or repo in onto or repo in groups:
            raise ValueError("not a repository to drop")
    if sync_record is not None:
        encodes = True
        try:
            json.dumps(dict(sync_record), sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            encodes = False
        if not encodes:
            raise ValueError("the sync record is not a JSON object")
    return dropped


def blob_id(data: bytes) -> str:
    """Git's id of a blob holding `data`."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


_blob_id = blob_id  # ruling PF-3: the name the earlier tasks use


def write_sync_record(root: Path, record: Mapping[str, object]) -> None:
    """The one writer of `local/sync.json`: `record` as sorted JSON to a temporary file in
    `local/`, durable, renamed over `local/sync.json`, then `local/` durable, before it
    returns."""
    local = root / LOCAL
    temporary = local / f"sync.json.tmp-{secrets.token_hex(4)}"
    _write_new(temporary, json.dumps(dict(record), sort_keys=True).encode("ascii"))
    os.replace(temporary, root / SYNC)
    durable(local)


@dataclass(frozen=True)
class Fetched:
    """A repository's tip at a remote, for `RepoSet.commit(onto=...)`."""

    source: Path  # the bare repository the tip is fetched from
    tip: str  # the commit its main must be at


@dataclass(frozen=True)
class _Entry:
    """A repository the journal names: its branch before and after, whether the batch made its
    `.git`, and whether the batch removes it (`drop`, whose `new` is None; ruling PF-4)."""

    old: str | None
    new: str | None
    made: bool
    drop: bool = False


@dataclass(frozen=True)
class _Journal:
    phase: Phase
    batch: str
    entries: dict[str, _Entry]
    rewrite: bool
    sync: dict[str, object] | None = None  # the batch's new local/sync.json (M5b2b-R15-1)


_JOURNAL_KEYS = frozenset({"phase", "batch", "repos", "rewrite"})  # M5b-2a's four
_ENTRY_KEYS = frozenset({"old", "new", "made"})  # M5b-2a's three


def _journal(
    phase: Phase,
    name: str,
    entries: Mapping[str, _Entry],
    rewrite: bool,
    sync: Mapping[str, object] | None = None,
) -> dict[str, object]:
    repos = {
        repo: {"old": entry.old, "new": entry.new, "made": entry.made, "drop": entry.drop}
        for repo, entry in entries.items()
    }
    record = None if sync is None else dict(sync)
    return {"phase": phase, "batch": name, "repos": repos, "rewrite": rewrite, "sync": record}


def _oid_or_none(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and _OID.fullmatch(value):
        return value
    raise _Damaged


def _parse_journal(data: bytes) -> _Journal:
    journal = json.loads(data)
    # Every key is required: a journal that lost `rewrite` would finish a removal unpruned.
    # M5b-2a's journal has no `sync`, and reads as one whose `sync` is null.
    if not isinstance(journal, dict) or set(journal) not in (
        _JOURNAL_KEYS,
        _JOURNAL_KEYS | {"sync"},
    ):
        raise _Damaged
    phase, batch, repos = journal["phase"], journal["batch"], journal["repos"]
    rewrite, sync = journal["rewrite"], journal.get("sync")
    if phase not in ("staging", "moving") or not isinstance(rewrite, bool):
        raise _Damaged
    if sync is not None and not isinstance(sync, dict):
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
        if not shaped or not isinstance(value, dict):
            raise _Damaged
        if set(value) not in (_ENTRY_KEYS, _ENTRY_KEYS | {"drop"}):
            raise _Damaged
        made, drop = value["made"], value.get("drop", False)
        if not isinstance(made, bool) or not isinstance(drop, bool):
            raise _Damaged
        entry = _Entry(_oid_or_none(value["old"]), _oid_or_none(value["new"]), made, drop)
        # Ruling PF-4: only an explicit `drop` removes a repository, so a moving entry that
        # lost its `new` is damage, never a drop; and a drop names a scope the batch kept.
        if drop and (repo == "" or made or entry.new is not None):
            raise _Damaged
        if phase == "moving" and not drop and entry.new is None:
            raise _Damaged
        entries[repo] = entry
    found: Phase = "staging" if phase == "staging" else "moving"
    return _Journal(found, batch, entries, rewrite, sync)


class RepoSet:
    """The store's repositories under `root`: the root's own and every `scopes/<kind>/<n>`.

    `file_check`, when given, is the per-file rule of the layer above (ValueError for a file
    it refuses; the store passes `layout.check_files`), run on each file a fetched tip brings
    before it can land (ruling T7-1)."""

    def __init__(
        self,
        root: Path,
        git: Git,
        *,
        file_check: Callable[[Mapping[str, str]], None] | None = None,
    ) -> None:
        self.root = Path(os.path.abspath(root))
        self.git = git
        self.file_check = file_check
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

    def _finish_batch(
        self,
        rewritten: Collection[Path] = (),
        sync: Mapping[str, object] | None = None,
        dropped: Collection[str] = (),
    ) -> None:
        """Step 7, then the rewrite clean-up of each repository in `rewritten`, then each
        repository in `dropped` removed, then the sync record written (ruling M5b2b-R15-1),
        then step 8: a crash in any of them leaves the journal, and the next `recover()` runs
        it again."""
        self._promote_secret()
        for directory in rewritten:
            self._clean_rewrite(directory)
        for repo in sorted(dropped):
            self._remove_dropped(repo)
        if sync is not None:
            write_sync_record(self.root, sync)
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
        git links are left out (`tree_of`'s files only)."""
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

    def rewrote_since(self, base: str) -> bool:
        """Whether the root's history since `base` holds a removing batch (decision 28): one
        `rev-list --first-parent --parents --format=%s` of the root's `main`, read from its tip
        back. False on reaching `base` first; True at a commit whose subject is `rewrite
        <batch name>` (a removing batch's root commit, which has no parent: decision 35), and
        at any other commit with no parent (the history never held `base`).
        StoreError(DAMAGED) for an answer of another shape."""
        if not _OID.fullmatch(base):
            raise ValueError("not a commit id")
        if not self._walk(self.root):
            raise StoreError(DAMAGED)
        out = self.git.run(
            self.root, "rev-list", "--first-parent", "--parents", "--format=%s", MAIN
        ).stdout
        lines = out.decode("ascii", "replace").split("\n")
        if len(lines) % 2 != 1 or lines[-1] != "":
            raise StoreError(DAMAGED)
        for header, subject in zip(lines[:-1:2], lines[1:-1:2], strict=True):
            words = header.split(" ")
            if len(words) < 2 or words[0] != "commit":
                raise StoreError(DAMAGED)
            if not all(_OID.fullmatch(word) for word in words[1:]):
                raise StoreError(DAMAGED)
            if words[1] == base:
                return False
            if _REWRITE.fullmatch(subject) or len(words) == 2:
                return True
        raise StoreError(DAMAGED)  # the walk ends only at a commit with no parent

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
        onto: Mapping[str, Fetched] | None = None,
        drop: Collection[str] = (),
        sync_record: Mapping[str, object] | None = None,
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
        what the batch removed is in no object afterwards.

        With `onto` (repository -> its `Fetched` tip at a remote), each such repository whose
        `main` is not already that tip has it fetched into its staging ref first (a `.git`
        made for it when it has none), StoreError(REMOTE_DAMAGED) unless the ref is then at
        `tip`; its writes and deletes apply to the fetched tree, and with none it lands the
        tip as it is (no root commit, even with `rewrite`). The root links every scope whose
        tip after the batch differs from its pin in the root's parent (the fetched root tip
        when `""` is in `onto`). Each repository in `drop` is removed with its files, and its
        link with it. `sync_record` is the new `local/sync.json`, written as the batch lands
        (and alone, when nothing lands: False). ValueError, before anything is written, for
        `drop` or `sync_record` without `onto`, or a dropped repository that is `""`, in
        `onto`, or written to."""
        if not re.fullmatch(layout.BATCH_NAME, name):
            raise ValueError("not a batch name")
        if onto is None and (drop or sync_record is not None):
            raise ValueError("drop and sync_record need onto")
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
        if onto is not None:
            dropped = _checked_onto(onto, drop, sync_record, groups)
            return self._commit_onto(
                name, groups, rewrite or bool(removed), at, secret, onto, dropped, sync_record
            )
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
            made += self._ready(repo)
            old = self._branch(self._dir(repo))
            writes, deletes = groups[repo]
            new = self._import(repo, name, at, old, writes, deletes, links, rewrite)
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

    # --- a commit onto fetched tips ------------------------------------------------------

    def _commit_onto(
        self,
        name: str,
        groups: Mapping[str, tuple[dict[str, bytes], set[str]]],
        rewrite: bool,
        at: datetime,
        secret: str | None,
        onto: Mapping[str, Fetched],
        dropped: Sequence[str],
        sync_record: Mapping[str, object] | None,
    ) -> bool:
        """`commit` with `onto`. A repository whose `main` is already its fetched tip is not
        fetched. With nothing to fetch, write, drop or link and no secret, it writes the sync
        record alone and returns False. Otherwise steps 1 to 4 (`_stage_onto`), then the
        batch is finished as `recover` finishes a `moving` journal (`_roll_forward`), then
        step 9 in every repository the journal lists with a `new`."""
        if _reading(_mode, self.root / JOURNAL) is not None:  # ruling T7-2
            raise StoreError(DAMAGED)
        tips = self._scope_tips()
        olds: dict[str, str | None] = {**tips, "": self.tip("")}
        fetching = sorted(
            (repo for repo, fetched in onto.items() if olds.get(repo) != fetched.tip),
            key=_scopes_first,
        )
        dropping = [
            repo for repo in dropped if repo in tips or _reading(_mode, self._dir(repo)) is not None
        ]
        if not groups and not fetching and not dropping:
            links, _ = _relink(tips, self.pins(), ())
            if not links and secret is None:
                if sync_record is not None:
                    _writing(write_sync_record, self.root, sync_record)
                return False
        candidates = sorted({"", *groups, *fetching})
        for repo in [*candidates, *dropping]:  # step 0
            if repo not in self._tips:
                self.unborn(repo)
        entries = {
            repo: _Entry(None, None, _reading(_mode, self._dir(repo) / ".git") is None)
            for repo in candidates
        }
        entries.update({repo: _Entry(olds.get(repo), None, False, True) for repo in dropping})
        error: Exception | None = None
        try:
            entries = self._stage_onto(
                name, at, secret, groups, entries, rewrite, onto, fetching, olds, sync_record
            )
        except Exception as caught:
            error = caught
        if error is not None:
            self._tips.clear()
            _writing(self._unstage, entries, False)
            raise _public(error)
        try:
            self._roll_forward(entries, rewrite, sync_record)
        except Exception as caught:
            error = caught
        if error is not None:
            if self._recover() == "moving":
                return True
            raise _public(error)
        for repo, entry in entries.items():
            if entry.drop:
                self._tips.pop(repo, None)
            else:
                self._tips[repo] = entry.new
        for repo in sorted(entries):  # step 9 (ruling M5b2-R18-1), fetched or written
            if not entries[repo].drop:
                with contextlib.suppress(StoreError):  # ruling FW-3
                    _writing(self._compact, self._dir(repo))
        return True

    def _stage_onto(
        self,
        name: str,
        at: datetime,
        secret: str | None,
        groups: Mapping[str, tuple[dict[str, bytes], set[str]]],
        entries: dict[str, _Entry],
        rewrite: bool,
        onto: Mapping[str, Fetched],
        fetching: Sequence[str],
        olds: Mapping[str, str | None],
        sync: Mapping[str, object] | None,
    ) -> dict[str, _Entry]:
        """Steps 1 to 4 of a commit onto fetched tips; the `moving` journal's entries: each
        repository whose `new` differs from its `old`, and each dropped one.

        Step 2 first fetches every repository of `fetching` (every scope first). Then each
        scope with writes or deletes gets a commit `from` its fetched tip (or its own
        `main`), and each other scope of `onto` takes its fetched tip as it is. The root
        then gets a commit `from` its parent (its fetched tip, or its own `main`) when it has
        writes or deletes, or a scope's tip after the batch differs from its pin in that
        parent, or the parent pins a dropped scope; otherwise it takes its parent as it is."""
        self._write_journal(_journal("staging", name, entries, rewrite, sync))  # step 1
        made: list[Path] = []
        pinned: dict[str, str] | None = None
        for repo in fetching:  # step 2
            made += self._ready(repo)
            links = self._fetch(repo, onto[repo])
            if repo == "":
                pinned = links
        news: dict[str, str | None] = {}
        for repo in sorted({*groups, *onto} - {""}):
            if repo not in groups:
                news[repo] = onto[repo].tip
                continue
            made += self._ready(repo)
            base = onto[repo].tip if repo in onto else olds.get(repo)
            writes, deletes = groups[repo]
            news[repo] = self._import(repo, name, at, base, writes, deletes, {}, rewrite)
        dropped = {repo for repo, entry in entries.items() if entry.drop}
        parent = onto[""].tip if "" in onto else olds.get("")
        if pinned is None:  # the parent is the root's own main
            pinned = self.pins()
        after = {**{repo: olds.get(repo) for repo in olds if repo}, **news}
        links, unlinks = _relink(after, pinned, dropped)
        if "" in groups or links or unlinks:
            made += self._ready("")
            writes, deletes = groups.get("", ({}, set()))
            news[""] = self._import(
                "", name, at, parent, writes, {*deletes, *unlinks}, links, rewrite
            )
        else:
            news[""] = parent
        moving: dict[str, _Entry] = {}
        for repo, entry in entries.items():
            old, new = olds.get(repo), news.get(repo)
            if entry.drop:
                moving[repo] = entry
            elif new is not None and new != old:
                moving[repo] = replace(entry, old=old, new=new)
        if secret is not None:  # step 3
            _write_new(self.root / SECRET_NEXT, secret.encode("utf-8"))
            durable(self.root / LOCAL)
        for repo in sorted(moving):
            if not moving[repo].drop:
                self._sync_git(self._dir(repo))
        for directory in made:
            self._sync_dir(directory)
            self._sync_dir(directory.parent)
        self._write_journal(_journal("moving", name, moving, rewrite, sync))  # step 4
        return moving

    def _fetch(self, repo: str, fetched: Fetched) -> dict[str, str]:
        """One repository's fetch: the remote's `main` into the staging ref, which must then
        be at `fetched.tip`, a commit whose tree `tree_of` takes and each of whose files the
        local tip does not hold at that path passes `check_blobs` (ruling T7-1: what a remote
        holds is untrusted). The tree's git links (the root's pins); StoreError(REMOTE_DAMAGED)
        otherwise, before anything moves."""
        directory = self._dir(repo)
        local = _reading(self._tree, directory, repo)
        self.git.fetch(directory, fetched.source, LOCAL_STAGED)
        done = self.git.run(
            directory, "rev-parse", "-q", "--verify", f"{STAGED}^{{commit}}", ok=(0, 1)
        )
        if done.stdout.decode("ascii", "replace").strip() != fetched.tip:
            raise StoreError(REMOTE_DAMAGED)
        parsed: tuple[dict[str, str], dict[str, str]] | None = None
        with contextlib.suppress(_Damaged, ValueError, RecursionError):
            parsed = tree_of(self.git, directory, repo, fetched.tip)
        if parsed is None:
            raise StoreError(REMOTE_DAMAGED)
        tree, links = parsed
        brought = {path: oid for path, oid in tree.items() if local.get(path) != oid}
        check_blobs(self.git, directory, brought, bare=False, file_check=self.file_check)
        return links

    def _ready(self, repo: str) -> list[Path]:
        """The repository's directories made (`_make_dirs`), and its `.git` made (`_init`)
        when it has none, which a directory holding files refuses; the directories made."""
        made = self._make_dirs(repo)
        directory = self._dir(repo)
        if not self._walk(directory):
            if _reading(self._files_of, repo):
                raise StoreError(DAMAGED)
            self._init(directory)
        return made

    def _import(
        self,
        repo: str,
        name: str,
        at: datetime,
        base: str | None,
        writes: Mapping[str, bytes],
        deletes: Collection[str],
        links: Mapping[str, str],
        rewrite: bool,
    ) -> str:
        """Step 2 in one repository: one `fast-import` of a commit on the staging ref, `from`
        `base` (none when None); with `rewrite`, a root commit of its tree. The new commit."""
        directory = self._dir(repo)
        marks = directory / ".git" / "hivewise-marks"
        self.git.run(
            directory,
            "fast-import",
            "--quiet",
            "--done",
            "--force",
            f"--export-marks={marks}",
            stdin=_stream(name, at, base, writes, deletes, repo, links),
        )
        found = _MARKS.fullmatch(_reading(_read_file, marks, _SMALL))
        os.unlink(marks)
        if found is None:
            raise StoreError(DAMAGED)
        new = found[1].decode()
        if rewrite:
            new = self._root_commit(directory, name, at, new)
        return new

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
        raised. Then the next secret goes, durably, and then the journal. A repository the
        batch would have dropped is left as it is."""
        kept = {repo: entry for repo, entry in entries.items() if not entry.drop}
        for repo in sorted(kept):
            if kept[repo].made:
                self._remove_made(repo)
        cleaned: list[Path] = []
        for repo in sorted(kept):
            directory = self._dir(repo)
            if kept[repo].made or not self._passes(directory):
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
        _writing(self._roll_forward, journal.entries, journal.rewrite, journal.sync)
        return "moving"

    def _roll_forward(
        self,
        entries: Mapping[str, _Entry],
        rewrite: bool,
        sync: Mapping[str, object] | None = None,
    ) -> None:
        """Finish a batch whose refs may have moved: each branch moved to `new` (a staging
        ref beside one already there deleted), the files made equal to each tip, then step 7,
        the rewrite clean-up when the journal says `rewrite`, each dropped repository removed
        (after every other entry's git calls), the sync record written, and step 8."""
        dropped = [repo for repo in sorted(entries) if entries[repo].drop]
        directories = {repo: self._dir(repo) for repo in sorted(entries) if repo not in dropped}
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
        self._finish_batch(list(directories.values()) if rewrite else [], sync, dropped)

    def _remove_dropped(self, repo: str) -> None:
        """Remove a dropped scope repository: each of its files and every directory that
        leaves empty, then its `.git`, then its directory and each parent below the root that
        this leaves empty, each parent durable. Nothing is removed through a link. What an
        earlier, killed run left (its `.git` already gone, say) is removed, and a repository
        already gone counts as done."""
        directory = self._dir(repo)
        segment = self.root
        for part in repo.split("/"):
            segment = segment / part
            mode = _mode(segment)
            if mode is None:
                return
            if not stat.S_ISDIR(mode):
                raise StoreError(DAMAGED)
        for path in sorted(_reading(self._files_of, repo)):
            self._delete_file(path)
        git = directory / ".git"
        mode = _mode(git)
        if mode is not None:
            if not stat.S_ISDIR(mode):
                raise StoreError(DAMAGED)
            shutil.rmtree(git)
            self._dirty.add(directory)
        # A killed run may leave an empty directory `_delete_file` would have removed.
        for top, _, _ in os.walk(directory, topdown=False, followlinks=False):
            inner = Path(top)
            if inner != directory and _is_dir(inner) and not os.listdir(inner):
                os.rmdir(inner)
                self._dirty.discard(inner)
                self._dirty.add(inner.parent)
        while directory != self.root and not os.listdir(directory):
            os.rmdir(directory)
            self._dirty.discard(directory)
            directory = directory.parent
            self._dirty.add(directory)
        self._sync_dirty()
